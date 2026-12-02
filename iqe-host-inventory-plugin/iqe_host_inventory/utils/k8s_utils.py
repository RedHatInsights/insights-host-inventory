from __future__ import annotations

import contextlib
import logging
import uuid

import yaml
from iqe.base.datafiles import get_data_path_for_plugin
from iqe.utils.k8s import apply_manifest
from iqe.utils.k8s import cluster_client
from iqe.utils.k8s import delete_job
from iqe.utils.k8s import wait_for_job
from iqe.utils.k8s import wait_for_rollout
from kubernetes.client import ApiClient
from kubernetes.client import AppsV1Api
from kubernetes.client import BatchV1Api
from kubernetes.client import V1DeleteOptions
from kubernetes.client import V1Preconditions
from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import NotFoundError
from wait_for import wait_for

logger = logging.getLogger(__name__)

CJI_JOB_DISCOVERY_TIMEOUT = 60
CJI_TIMEOUT = 180


def _find_invocation_job(
    api_client: ApiClient, namespace: str, label: str, uid: str
) -> str | None:
    """Return the Job Clowder created for an invocation (``clowdjob`` label + owner UID match)."""
    jobs = BatchV1Api(api_client).list_namespaced_job(
        namespace, label_selector=f"clowdjob={label}"
    )
    names = sorted(
        job.metadata.name
        for job in jobs.items
        if job.metadata is not None
        and job.metadata.name is not None
        and any(owner.uid == uid for owner in job.metadata.owner_references or [])
    )
    if names:
        return names[0]
    return None


def run_cji_from_file(manifest_file: str) -> None:
    """Apply a ClowdJobInvocation from plugin data, wait for its Job, then clean both up.

    The invocation gets a unique name per call, so concurrent or leftover invocations of the
    same manifest never collide and only the invocation created here is deleted. Clowder
    labels the Jobs of an invocation ``clowdjob=<label>``, where ``<label>`` is the
    manifest's own ``clowdjob`` label if set, else the invocation name; the Job is selected by
    that label and the invocation UID in its owner references. The Job gets
    ``CJI_TIMEOUT`` seconds to complete once found. Job and invocation are deleted in
    ``finally``; an already-absent object is fine, any other API error (e.g. 403) propagates.
    RBAC: clowdjobinvocations patch/create/delete + discovery, jobs list/get/delete.
    """
    data_path = get_data_path_for_plugin("host_inventory")
    assert data_path is not None
    path = data_path.joinpath(manifest_file)
    manifest = yaml.safe_load(path.read_text())
    metadata = manifest["metadata"]
    name = f"{metadata['name']}-{uuid.uuid4().hex[:8]}"
    metadata["name"] = name
    label = (metadata.get("labels") or {}).get("clowdjob", name)

    with cluster_client() as (api_client, ns):
        logger.info("Applying ClowdJobInvocation %s", name)
        invocation = apply_manifest(api_client, ns, manifest)
        uid = invocation["metadata"]["uid"]
        job_name: str | None = None
        try:
            logger.info("Getting the job of ClowdJobInvocation %s", name)
            job_name = wait_for(
                lambda: _find_invocation_job(api_client, ns, label, uid),
                timeout=CJI_JOB_DISCOVERY_TIMEOUT,
                delay=2,
                message=f"job of ClowdJobInvocation {ns}/{name}",
            ).out
            assert job_name is not None

            logger.info("Waiting for job %s to finish", job_name)
            wait_for_job(api_client, ns, job_name, timeout=CJI_TIMEOUT)
        finally:
            try:
                if job_name is not None:
                    logger.info("Deleting job %s", job_name)
                    delete_job(api_client, ns, job_name)
            finally:
                # the invocation must go even when the job delete failed or timed out
                logger.info("Deleting ClowdJobInvocation %s", name)
                resource = DynamicClient(api_client).resources.get(
                    api_version=manifest["apiVersion"], kind=manifest["kind"]
                )
                with contextlib.suppress(NotFoundError):
                    resource.delete(name=name, namespace=ns)


def delete_deployment(api_client: ApiClient, namespace: str, name: str) -> str | None:
    """Delete Deployment ``name`` and return the UID of the object that was deleted.

    The DELETE is preconditioned on that UID, so a Deployment recreated meanwhile is never
    removed. Pass the UID to ``wait_for_recreated_deployment``.
    """
    apps = AppsV1Api(api_client)
    deployment = apps.read_namespaced_deployment(name, namespace)
    uid = deployment.metadata.uid if deployment.metadata else None
    apps.delete_namespaced_deployment(
        name,
        namespace,
        body=V1DeleteOptions(
            propagation_policy="Background", preconditions=V1Preconditions(uid=uid)
        ),
    )
    return uid


def wait_for_recreated_deployment(
    api_client: ApiClient,
    namespace: str,
    name: str,
    deleted_uid: str | None,
    timeout: int = 300,
) -> None:
    """Wait for Clowder to recreate Deployment ``name`` (a UID other than ``deleted_uid``).

    Then wait for the replacement's rollout, so a still-visible deleted object is never
    mistaken for the recreated one.
    """
    apps = AppsV1Api(api_client)

    def recreated() -> bool:
        try:
            deployment = apps.read_namespaced_deployment(name, namespace)
        except ApiException as err:
            if err.status == 404:
                return False
            raise
        uid = deployment.metadata.uid if deployment.metadata else None
        return uid != deleted_uid

    wait_for(
        recreated, timeout=timeout, delay=2, message=f"deployment {namespace}/{name} recreated"
    )
    wait_for_rollout(api_client, namespace, name, timeout=timeout)
