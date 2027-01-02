"""Shared HTTP request with throttle, retry, and exponential backoff."""

import hashlib
import logging
import random
import re
import time
from collections.abc import Callable, Collection

import requests

from .throttle import Throttle

logger = logging.getLogger(__name__)


def make_request(
    url: str,
    params: dict,
    *,
    throttle: Throttle,
    api_key: str,
    max_retries: int = 3,
    backoff_base: float = 2.0,
    non_retry_statuses: Collection[int] = (),
    non_retry_error: Callable[[requests.RequestException], bool] | None = None,
    on_attempt: Callable[[], None] | None = None,
    timeout: float = 30,
) -> requests.Response:
    """Make a throttled HTTP GET with retry and exponential backoff."""
    params = {**params, "OC": api_key}
    request_timeout = timeout

    for attempt in range(max_retries + 1):
        throttle.wait()
        try:
            if on_attempt is not None:
                on_attempt()
            resp = requests.get(url, params=params, timeout=request_timeout)
            resp.raise_for_status()
            if resp.status_code != 200:
                raise requests.HTTPError(f"Unexpected HTTP {resp.status_code}", response=resp)
            if params.get("type") == "XML" and re.match(
                br"\s*(?:<\?xml[^>]*>\s*)?(?:<!doctype\s+html\b|<html\b)",
                resp.content.lstrip(b"\xef\xbb\xbf"),
                re.IGNORECASE,
            ):
                raise requests.RequestException(
                    "Upstream API returned HTML instead of XML (possible service maintenance); "
                    f"sha256={hashlib.sha256(resp.content).hexdigest()}",
                    response=resp,
                )
            return resp
        except requests.RequestException as e:
            status = e.response.status_code if e.response is not None else None
            # Some HTTP and connection errors include the full URL, including the OC.
            if isinstance(e, requests.HTTPError):
                e.args = (str(e).partition(" for url:")[0],)
            elif "OC=" in str(e) or "://" in str(e):
                e.args = (type(e).__name__,)
            if (non_retry_error is not None and non_retry_error(e)) or status in non_retry_statuses:
                raise e from None
            if attempt == max_retries:
                raise e from None
            if isinstance(e, requests.ReadTimeout) and timeout < 60:
                # Some XML responses arrive just after 30s. Keep the connect limit fixed.
                request_timeout = (timeout, min(timeout * 2, 60))
            wait = backoff_base * (2 ** attempt) + random.uniform(0, backoff_base)
            if status == 429:
                retry_after = e.response.headers.get("Retry-After", "").strip()
                if retry_after.isdecimal():
                    if int(retry_after) > 300:
                        raise e from None
                    wait = max(wait, int(retry_after))
            reason = f"HTTP {status}" if isinstance(e, requests.HTTPError) and status is not None else e
            context = " ".join(f"{key}={params[key]}" for key in ("target", "ID", "MST", "LID", "page", "nw")
                               if key in params and re.fullmatch(r"[a-zA-Z0-9]+", str(params[key])))
            logger.warning("Request failed: %s. Retry %s/%s in %.2fs (%s)", reason, attempt + 1, max_retries, wait, context)
            time.sleep(wait)
