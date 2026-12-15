import os
import time
from collections.abc import Callable, Mapping
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlsplit

import httpx

from ._core import BASE_URL, DEFAULT_TIMEOUT, MIN_POLL_INTERVAL, SERVICE_PREFIX, build_headers, job_path, parse_job, parse_jobs, parse_response
from .exceptions import JobTimeoutError, QCloudError, ValidationError
from .models import Job, JobSpec


class QCloudClient:
    """Synchronous connection to the QCloud service.

    Build a job spec, submit it, then wait for the result.
    Use the client as a context manager so the connection pool is closed for you::

        with QCloudClient(api_key="...") as client:
            cov = TNCovariance(nmodes=64, r_db=8, loss=0.5, basis="pi4")
            job = client.submit(cov)

            try:
                job = client.wait(job, timeout=300)
            except JobTimeoutError as e:
                print(e)
            else:
                if job.succeeded:
                    print(job.result)
                else:
                    print(job.error)

    Or keep one around for as long as you need it, and close it when you are done::

        client = QCloudClient(api_key="...")

        try:
            job = client.wait(job, timeout=300)
        except JobTimeoutError as e:
            print(e)
        finally:
            client.close()

    Every error raised by the client derives from :class:`QCloudError`.

    Args:
        api_key (str | None): API key used to authenticate with the QCloud service. If ``None``, the ``QCLOUD_API_KEY`` environment variable is used.
        base_url (str | None): Base URL for the QCloud service, for example a staging or development URL. If ``None``, the ``QCLOUD_BASE_URL`` environment variable is used if set, otherwise :data:`BASE_URL` from ``_core``. The service prefix is appended automatically.
        timeout (float): Timeout in seconds for HTTP requests. Default 30 seconds.
        headers (Mapping[str, str] | None): Optional extra HTTP headers.
    """

    def __init__(self, api_key: str | None = None, *, base_url: str | None = None, timeout: float = DEFAULT_TIMEOUT, headers: Mapping[str, str] | None = None) -> None:
        if api_key is None:
            api_key = os.getenv("QCLOUD_API_KEY")

        if not isinstance(api_key, str) or not api_key.strip():
            msg = "api_key must be a non-empty string (or set QCLOUD_API_KEY environment variable)"
            raise ValidationError(msg)

        if base_url is None:
            base_url = os.getenv("QCLOUD_BASE_URL") or BASE_URL

        if not isinstance(base_url, str) or not base_url.strip():
            msg = "base_url must be a non-empty string"
            raise ValidationError(msg)

        base_url = base_url.strip().rstrip("/")
        parsed = urlsplit(base_url)

        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            msg = "base_url must be a valid HTTP or HTTPS URL"
            raise ValidationError(msg)

        self._http = httpx.Client(
            base_url=base_url + SERVICE_PREFIX,
            headers=build_headers(api_key.strip(), headers),
            timeout=timeout,
        )

    def close(self) -> None:
        """Release the underlying connection pool."""
        self._http.close()

    def __enter__(self) -> Self:
        """Enter the context manager."""
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        """Close the client on exit."""
        self.close()

    def submit(self, spec: JobSpec) -> Job:
        """Submit a job to the QCloud service.

        The call returns as soon as the job is accepted, it does not wait for the job to run.
        Use :meth:`wait` to block until the job has finished::

            job = client.submit(TNCovariance(nmodes=64, r_db=8, loss=0.5, basis="pi4"))

        Args:
            spec (JobSpec): Job specification describing what to run, such as :class:`TNCovariance`.
        """
        if not isinstance(spec, JobSpec):
            msg = f"submit() needs a job spec such as TNCovariance(...), got {type(spec).__name__}"
            raise TypeError(msg)
        payload = {"job_type": spec.job_type, "params": spec.to_params()}
        return parse_job(self._request("POST", "/jobs", json=payload))

    def get(self, job: Job | str) -> Job:
        """Fetch the current state of a job."""
        return parse_job(self._request("GET", job_path(job)))

    def list_jobs(self) -> list[Job]:
        """Fetch all of your jobs."""
        return parse_jobs(self._request("GET", "/jobs"))

    def wait(self, job: Job | str, *, timeout: int, poll_interval: float = 2.0, max_poll_interval: float = 30.0, callback: Callable[[Job], None] | None = None) -> Job:
        """Block until a job has finished.

        The wait between polls starts at ``poll_interval`` and grows by a factor of 1.5 after each poll, up to ``max_poll_interval``.
        A job that finished with an error is still returned normally, so check :attr:`Job.succeeded` before using the result::

            job = client.wait(job, timeout=300)
            if job.succeeded:
                print(job.result)
            else:
                print(job.error)

        Args:
            job (Job | str): The job to wait for, or its job ID.
            timeout (int): Maximum time to wait in seconds. Must be a positive integer.
            poll_interval (float): Initial time in seconds between status checks. Must be at least ``MIN_POLL_INTERVAL`` and no larger than ``max_poll_interval``. Default 2 seconds.
            max_poll_interval (float): Upper limit in seconds for the time between status checks. Default 30 seconds.
            callback (Callable[[Job], None] | None): Optional function called with the latest :class:`Job` after each poll in which the job has not yet finished, for example to report progress.
        """
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
            msg = "timeout must be a positive integer"
            raise ValidationError(msg)

        if not MIN_POLL_INTERVAL <= poll_interval <= max_poll_interval:
            msg = f"poll_interval must be at least {MIN_POLL_INTERVAL}s and no larger than max_poll_interval"
            raise ValidationError(msg)

        deadline = time.monotonic() + timeout
        delay = poll_interval
        while True:
            started = time.monotonic()
            current = self.get(job)
            if current.finished:
                return current
            if callback:
                callback(current)
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                msg = f"Job {current.job_id} did not finish within {timeout}s (status: {current.status})"
                raise JobTimeoutError(msg)
            pause = min(max(started + delay - now, 0), remaining)
            time.sleep(pause)
            delay = min(delay * 1.5, max_poll_interval)
            job = current

    def update(self, job: Job | str, **params: Any) -> None:
        """Change parameters of a pending job."""
        if not params:
            msg = "update() needs at least one parameter to change"
            raise ValueError(msg)
        self._request("PATCH", job_path(job), json={"params": params})

    def delete(self, job: Job | str) -> None:
        """Delete a pending job."""
        self._request("DELETE", job_path(job))

    def _request(self, method: str, path: str, *, json: Any = None) -> Any:
        """Send a request and return its decoded body."""
        try:
            response = self._http.request(method, path, json=json)
        except httpx.HTTPError as exc:
            msg = f"{method} {path} failed: {exc}"
            raise QCloudError(msg) from exc
        return parse_response(response)
