"""Rate limiting, worker concurrency and geo caching."""

import asyncio
import json
import time
import urllib.parse

import httpx

from adscraper import youtube
from adscraper.pipeline import ScrapeConfig, Session, resolve_postcodes, run
from adscraper.ratelimit import RateLimiter

NOW = int(time.time())


def test_rate_limiter_spaces_requests_across_tasks():
    starts = []
    interval = 0.05

    async def go():
        limiter = RateLimiter(interval)

        async def request():
            await limiter.wait()
            starts.append(time.monotonic())

        t0 = time.monotonic()
        await asyncio.gather(*(request() for _ in range(5)))
        return t0

    t0 = asyncio.run(go())
    # The limiter fixes each slot at t0 + i * interval. Compare against the slot
    # rather than the gap to the previous start: one task waking a few ms late
    # (Windows timer resolution is ~15 ms) shrinks the next gap without any
    # request actually going out early.
    for i, start in enumerate(sorted(starts)):
        assert start - t0 >= i * interval - 0.016, (i, start - t0)


def test_rate_limiter_penalty_delays_everyone():
    async def go():
        limiter = RateLimiter(0)
        limiter.penalize(0.1)
        t = time.monotonic()
        await limiter.wait()
        return time.monotonic() - t

    assert asyncio.run(go()) >= 0.09


def test_geo_lookups_are_cached_and_shared():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"1": [{"2": "2000"}, {"2": "2001"}]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            s = Session(client=client, rpc=RateLimiter(0), cdn=RateLimiter(0), youtube=RateLimiter(0))
            same = await asyncio.gather(*(resolve_postcodes(s, ["1", "2"]) for _ in range(5)))
            other = await resolve_postcodes(s, ["3"])
            return same, other

    same, _ = asyncio.run(go())
    assert all(r == ["2000", "2001"] for r in same)
    assert len(calls) == 2  # one per distinct targeting list


def _slow_api(n_ads, latency, in_flight):
    listing = {"1": [
        {"1": "AR1", "2": f"CR{i}", "4": 1, "7": {"1": str(NOW)}, "12": "X"} for i in range(n_ads)
    ]}

    async def handler(request):
        in_flight["now"] += 1
        in_flight["max"] = max(in_flight["max"], in_flight["now"])
        await asyncio.sleep(latency)
        in_flight["now"] -= 1
        form = urllib.parse.parse_qs(request.content.decode())
        if request.url.path.endswith("SearchCreatives"):
            return httpx.Response(200, json=listing)
        assert "f.req" in form
        return httpx.Response(200, json={"1": {"3": {"1": str(NOW)}, "4": {"1": str(NOW)}}})

    return handler


def _timed_run(tmp_path, workers, monkeypatch):
    monkeypatch.setattr(youtube, "fetch_transcript_sync", lambda vid: dict(youtube.EMPTY_TRANSCRIPT))
    in_flight = {"now": 0, "max": 0}

    async def go():
        transport = httpx.MockTransport(_slow_api(12, 0.05, in_flight))
        async with httpx.AsyncClient(transport=transport) as client:
            t = time.monotonic()
            stats = await run(
                ScrapeConfig(output=str(tmp_path / f"w{workers}.json"), delay=0.01, workers=workers), client
            )
            return time.monotonic() - t, stats

    elapsed, stats = asyncio.run(go())
    records = json.loads((tmp_path / f"w{workers}.json").read_text(encoding="utf-8"))
    assert len(records) == 12 and stats["processed"] == 12
    return elapsed, in_flight["max"]


def test_workers_overlap_network_latency(tmp_path, monkeypatch):
    serial, serial_max = _timed_run(tmp_path, 1, monkeypatch)
    parallel, parallel_max = _timed_run(tmp_path, 4, monkeypatch)
    assert serial_max == 1
    assert parallel_max > 1
    # 12 details x 50 ms latency: ~0.6 s serial vs ~0.15 s with 4 workers.
    assert parallel < serial / 2
