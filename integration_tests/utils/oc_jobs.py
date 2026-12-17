import json
from collections.abc import Callable
from functools import partial
from math import inf
from time import monotonic
from time import sleep
from uuid import uuid4


def run_cronjob(cronjob: str, *, namespace: str, timeout: float = 180) -> None:
    """Run a deployed CronJob once in an ephemeral namespace and wait for success."""
    if not isinstance(namespace, str) or not namespace.strip():
        raise ValueError("An explicit ephemeral namespace is required")
    if not 0 < timeout < inf:
        raise ValueError("timeout must be a positive, finite number of seconds")

    from ocviapy import oc

    job_name = f"{cronjob}-{uuid4().hex[:8]}"
    job = f"job/{job_name}"
    # Use a single attempt so polling stays within the remaining wait budget.
    job_oc = partial(
        oc,
        "--namespace",
        namespace,
        "--request-timeout=30s",
        _ignore_immutable=False,
        _retry_conflicts=False,
        _retry_io_errors=False,
    )
    job_error: BaseException | None = None
    try:
        job_oc("create", "job", job_name, f"--from=cronjob/{cronjob}", _timeout=30)
        _wait_for_job(job_oc, job, namespace=namespace, timeout=timeout)
    except BaseException as error:
        job_error = error
        raise
    finally:
        # The API may have created the Job even if oc timed out.
        try:
            job_oc("delete", job, "--ignore-not-found", "--wait=false", _timeout=30)
        except Exception as error:
            if job_error is None:
                raise
            job_error.add_note(f"Could not delete {namespace}/{job}: {error}")


def _wait_for_job(job_oc: Callable[..., object], job: str, *, namespace: str, timeout: float) -> None:
    from ocviapy import TimeoutException

    deadline = monotonic() + timeout
    timeout_message = f"{namespace}/{job} did not complete within {timeout:g}s"
    try:
        while (remaining := deadline - monotonic()) > 0:
            output = job_oc("get", job, "-o", "json", _silent=True, _timeout=remaining)
            for condition in json.loads(str(output)).get("status", {}).get("conditions", []):
                if condition["status"] != "True":
                    continue
                if condition["type"] == "Complete":
                    return
                if condition["type"] in {"Failed", "FailureTarget"}:
                    detail = condition.get("message") or condition.get("reason", condition["type"])
                    raise RuntimeError(f"{namespace}/{job} failed: {detail}")
            sleep(min(2, max(0, deadline - monotonic())))
    except TimeoutException as error:
        raise TimeoutError(timeout_message) from error
    raise TimeoutError(timeout_message)
