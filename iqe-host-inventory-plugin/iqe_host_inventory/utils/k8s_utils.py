from __future__ import annotations

import contextlib
import copy
import logging
import time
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
from urllib3.exceptions import HTTPError

logger = logging.getLogger(__name__)

CJI_JOB_DISCOVERY_TIMEOUT = 60
CJI_TIMEOUT = 180
POLL_DELAY = 2
MIN_REQUEST_TIMEOUT = 0.5
TRANSPORT_RETRIES = 3


def _poll[T](
    api_client: ApiClient,
    probe: Callable[[ApiClient, Callable[[], float]], T | None],
    timeout: float,
    what: str,
) -> T:
    """Call ``probe`` until it returns non-None; raise ``TimeoutError`` at the deadline.

    Mirrors iqe-core's (private) k8s poller. ``probe`` gets a client and a callable returning
    the seconds left (never below ``MIN_REQUEST_TIMEOUT``) to pass as ``_request_timeout`` to
    each API request: the kubernetes SDK sets no transport timeout, and its urllib3 retries
    restart the request timeout each time, so the client used here has retries disabled.
    Up to ``TRANSPORT_RETRIES`` consecutive transport errors are retried on the next poll; one
    more propagates. A transport error after the deadline is the request timing out.
    """
    deadline = time.monotonic() + timeout

    def request_timeout() -> float:
        return max(deadline - time.monotonic(), MIN_REQUEST_TIMEOUT)

    cfg = copy.copy(api_client.configuration)
    cfg.retries = 0
    client = ApiClient(configuration=cfg)
    failures = 0
    try:
        while True:
            try:
                result = probe(client, request_timeout)
            except HTTPError as err:
                failures += 1
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out after {timeout}s waiting for {what}") from err
                if failures > TRANSPORT_RETRIES:
                    raise
            else:
                failures = 0
                if result is not None:
                    return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"timed out after {timeout}s waiting for {what}")
            time.sleep(min(POLL_DELAY, remaining))
            if time.monotonic() >= deadline:
                # never start a probe after the deadline: its minimum request budget would
                # let it succeed late
                raise TimeoutError(f"timed out after {timeout}s waiting for {what}")
    finally:
        client.close()


def _find_invocation_job(
    api_client: ApiClient, namespace: str, label: str, uid: str, request_timeout: float
) -> str | None:
    """Return the Job Clowder created for an invocation (``clowdjob`` label + owner UID match)."""
    jobs = BatchV1Api(api_client).list_namespaced_job(
        namespace, label_selector=f"clowdjob={label}", _request_timeout=request_timeout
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
        job_name: str | None = None
        try:
            logger.info("Applying ClowdJobInvocation %s", name)
            invocation = apply_manifest(api_client, ns, manifest)
            uid = invocation["metadata"]["uid"]

            logger.info("Getting the job of ClowdJobInvocation %s", name)
            job_name = _poll(
                api_client,
                lambda client, request_timeout: _find_invocation_job(
                    client, ns, label, uid, request_timeout()
                ),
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
                # The invocation must go even when apply's response was lost, discovery
                # failed, or the job delete failed; its Jobs are owned by it and are
                # garbage-collected with it. The name is unique to this call.
                logger.info("Deleting ClowdJobInvocation %s", name)
                resource = DynamicClient(api_client).resources.get(
                    api_version=manifest["apiVersion"], kind=manifest["kind"]
                )
                with contextlib.suppress(NotFoundError):
                    resource.delete(name=name, namespace=ns)
