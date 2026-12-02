from __future__ import annotations

import contextlib
import logging
import time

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
from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import NotFoundError
from wait_for import wait_for

logger = logging.getLogger(__name__)

CJI_TIMEOUT = 180


def _find_invocation_job(api_client: ApiClient, namespace: str, name: str, uid: str) -> str | None:
    """Return the Job Clowder created for invocation ``name`` (label + owner UID match)."""
    jobs = BatchV1Api(api_client).list_namespaced_job(namespace, label_selector=f"clowdjob={name}")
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

    The Job is selected by ``clowdjob=<invocation>`` label and the invocation UID in its
    owner references. Job and invocation are deleted in ``finally``; an already-absent
    object is fine, any other API error (e.g. 403) propagates.
    RBAC: clowdjobinvocations patch/create/delete + discovery, jobs list/get/delete.
    """
    data_path = get_data_path_for_plugin("host_inventory")
    assert data_path is not None
    path = data_path.joinpath(manifest_file)
    manifest = yaml.safe_load(path.read_text())
    name = manifest["metadata"]["name"]
    deadline = time.monotonic() + CJI_TIMEOUT

    with cluster_client() as (api_client, ns):
        job_name: str | None = None
        try:
            logger.info("Applying ClowdJobInvocation %s", name)
            invocation = apply_manifest(api_client, ns, manifest)
            uid = invocation["metadata"]["uid"]

            logger.info("Getting the job of ClowdJobInvocation %s", name)
            job_name = wait_for(
                lambda: _find_invocation_job(api_client, ns, name, uid),
                timeout=max(deadline - time.monotonic(), 1),
                delay=2,
                message=f"job of ClowdJobInvocation {ns}/{name}",
            ).out
            assert job_name is not None

            logger.info("Waiting for job %s to finish", job_name)
            wait_for_job(api_client, ns, job_name, timeout=max(deadline - time.monotonic(), 1))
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


def delete_deployment(api_client: ApiClient, namespace: str, name: str) -> None:
    AppsV1Api(api_client).delete_namespaced_deployment(
        name, namespace, propagation_policy="Background"
    )


def wait_for_recreated_deployment(
    api_client: ApiClient, namespace: str, name: str, timeout: int = 300
) -> None:
    """Wait for Clowder to recreate the deleted Deployment ``name``, then for its rollout."""
    apps = AppsV1Api(api_client)

    def exists() -> bool:
        try:
            apps.read_namespaced_deployment(name, namespace)
        except ApiException as err:
            if err.status == 404:
                return False
            raise
        return True

    wait_for(exists, timeout=timeout, delay=2, message=f"deployment {namespace}/{name} recreated")
    wait_for_rollout(api_client, namespace, name, timeout=timeout)
