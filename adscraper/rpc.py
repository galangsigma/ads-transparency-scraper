"""HTTP client helpers for the Ads Transparency Center RPC endpoints."""

from __future__ import annotations

import asyncio
import json
import urllib.parse

import httpx

from .constants import DEFAULT_HEADERS, MAX_RETRIES
from .logging_setup import log
from .ratelimit import RateLimiter

RETRYABLE_STATUS = (429, 503)


class RpcError(RuntimeError):
    """Raised when an RPC call still fails after all retries."""


async def rpc_call(
    client: httpx.AsyncClient,
    endpoint: str,
    payload: dict,
    limiter: RateLimiter,
    param_name: str = "f.req",
    backoff_base: float = 4.0,
) -> dict:
    """POST a JSON payload to an RPC endpoint and return the decoded response.

    Every attempt waits for a slot from `limiter`. On 429/503 or a CAPTCHA
    redirect the limiter is penalized with exponential backoff (4s, 16s, 64s),
    which slows every worker, not just this one.
    """
    url = f"{endpoint}?authuser="
    encoded = urllib.parse.urlencode({param_name: json.dumps(payload)})
    name = endpoint.rsplit("/", 1)[-1]

    for attempt in range(1, MAX_RETRIES + 1):
        await limiter.wait()
        wait = backoff_base ** attempt
        try:
            resp = await client.post(url, content=encoded, headers=DEFAULT_HEADERS, follow_redirects=False)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            log.warning("%s failed (attempt %d/%d): %s", name, attempt, MAX_RETRIES, exc)
            if attempt == MAX_RETRIES:
                raise
            await asyncio.sleep(wait)
            continue

        # Heavy traffic gets redirected to Google's CAPTCHA page ("/sorry/"):
        # treat it like a 429 and back off, never try to solve it.
        captcha = resp.is_redirect and "/sorry/" in resp.headers.get("location", "")
        if resp.status_code in RETRYABLE_STATUS or captcha:
            reason = "CAPTCHA redirect" if captcha else resp.status_code
            log.warning("%s rate limited (%s), backing off %.0fs", name, reason, wait)
            limiter.penalize(wait)
            continue
        resp.raise_for_status()
        return resp.json()

    raise RpcError(
        f"{name} still rate limited after {MAX_RETRIES} attempts; "
        "increase --delay or wait before re-running (completed ads are kept via --since)"
    )
