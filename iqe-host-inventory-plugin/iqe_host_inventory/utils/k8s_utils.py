from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Callable

import yaml
from iqe.base.datafiles import get_data_path_for_plugin
from iqe.utils.k8s import apply_manifest
from iqe.utils.k8s import cluster_client
from iqe.utils.k8s import delete_job
from iqe.utils.k8s import wait_for_job
from kubernetes.client import ApiClient
from kubernetes.client import BatchV1Api
from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import NotFoundError
from wait_for import TimedOutError
from wait_for import wait_for

logger = logging.getLogger(__name__)

CJI_JOB_DISCOVERY_TIMEOUT = 60
CJI_TIMEOUT = 180
# The kubernetes SDK sets no transport timeout, so a hung connection would outlive the
# polling deadline; bound every request made while polling.
REQUEST_TIMEOUT = 30
POLL_DELAY = 2


def _poll[T](probe: Callable[[], T | None], timeout: float, what: str) -> T:
    """Call ``probe`` until it returns non-None; raise ``TimeoutError`` after ``timeout`` seconds.

    Same contract as the iqe-core k8s waiters: ``TimeoutError`` on expiry, any other error
    from ``probe`` propagates.
    """
    try:
        out = wait_for(probe, fail_condition=None, timeout=timeout, delay=POLL_DELAY).out
    except TimedOutError as err:
        raise TimeoutError(f"timed out after {timeout}s waiting for {what}") from err
    assert out is not None
    return out


def _find_invocation_job(
    api_client: ApiClient, namespace: str, label: str, uid: str
) -> str | None:
    """Return the Job Clowder created for an invocation (``clowdjob`` label + owner UID match)."""
    jobs = BatchV1Api(api_client).list_namespaced_job(
        namespace, label_selector=f"clowdjob={label}", _request_timeout=REQUEST_TIMEOUT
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
            job_name = _poll(
                lambda: _find_invocation_job(api_client, ns, label, uid),
                CJI_JOB_DISCOVERY_TIMEOUT,
                f"job of ClowdJobInvocation {ns}/{name}",
            )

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
