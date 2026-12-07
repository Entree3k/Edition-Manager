"""HTTP requests with retry and exponential backoff.

Retries connection errors, timeouts, rate limiting (429) and server errors
(5xx). Other HTTP errors (401, 404, ...) are returned/raised immediately since
retrying them cannot help.
"""

from __future__ import annotations

import logging
import random
import socket
import time

import requests

logger = logging.getLogger(__name__)

RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4
BACKOFF_BASE = 1.0   # seconds; doubles each attempt: 1s, 2s, 4s
BACKOFF_MAX = 30.0


def _retry_after(resp: requests.Response | None) -> float | None:
    if resp is None:
        return None
    value = resp.headers.get("Retry-After", "")
    try:
        return max(0.0, min(BACKOFF_MAX, float(value)))
    except ValueError:
        return None


def _delay(attempt: int, resp: requests.Response | None = None) -> float:
    server_hint = _retry_after(resp)
    if server_hint is not None:
        return server_hint
    delay = min(BACKOFF_MAX, BACKOFF_BASE * 2 ** attempt)
    return delay + random.uniform(0, delay / 4)  # jitter so threads don't retry in lockstep


def request(method: str, url: str, *, session: requests.Session | None = None,
            attempts: int = MAX_ATTEMPTS, **kwargs) -> requests.Response:
    """Send a request, retrying transient failures. Returns the final response.

    The caller decides whether a non-retryable status is an error
    (e.g. via `raise_for_status()`). If every attempt fails with a network
    error, the last exception is raised.
    """
    sender = session or requests
    for attempt in range(attempts):
        last = attempt == attempts - 1
        try:
            resp = sender.request(method, url, **kwargs)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as err:
            if last:
                raise
            wait = _delay(attempt)
            logger.debug(f"{method} {url} failed ({err}); retrying in {wait:.1f}s")
            time.sleep(wait)
            continue
        if resp.status_code in RETRY_STATUSES and not last:
            wait = _delay(attempt, resp)
            logger.debug(f"{method} {url} returned {resp.status_code}; retrying in {wait:.1f}s")
            time.sleep(wait)
            continue
        return resp
    raise RuntimeError("unreachable")  # pragma: no cover


# ---- Webhook address helpers --------------------------------------------------

WEBHOOK_PATH = "/edition-manager"


def local_ip() -> str:
    """Best guess at this machine's LAN address, for showing the webhook URL."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; this only picks a route
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def webhook_url(cfg, host: str | None = None, include_secret: bool = True) -> str:
    """The URL to paste into Plex → Settings → Webhooks for this config."""
    url = f"http://{host or local_ip()}:{cfg.webhook_port}{WEBHOOK_PATH}"
    return f"{url}?token={cfg.webhook_secret}" if include_secret and cfg.webhook_secret else url
