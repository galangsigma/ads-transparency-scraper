"""Shared per-host request pacing."""

from __future__ import annotations

import asyncio
import time


class RateLimiter:
    """Hand out request slots at least `interval` seconds apart.

    Shared by every worker talking to one host, so `--delay` stays a true
    minimum gap between requests no matter how many ads are in flight. Waiting
    for a response does not hold a slot, which is where the speedup over
    "sleep, request, wait for response, repeat" comes from.

    `penalize()` pushes the next slot back for everyone, so one 429 or CAPTCHA
    response slows the whole run down instead of each worker retrying on its own.
    """

    def __init__(self, interval: float):
        self.interval = interval
        self._next_slot = 0.0

    async def wait(self) -> None:
        # No await between reading and updating _next_slot, so this is atomic
        # under asyncio's single-threaded scheduling.
        now = time.monotonic()
        slot = max(now, self._next_slot)
        self._next_slot = slot + self.interval
        if slot > now:
            await asyncio.sleep(slot - now)

    def penalize(self, seconds: float) -> None:
        self._next_slot = max(self._next_slot, time.monotonic() + seconds)
