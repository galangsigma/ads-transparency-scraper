"""Scrape pipeline: enumerate -> filter -> detail -> video ID -> transcript -> write."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from . import youtube
from .constants import (
    AD_FORMATS,
    DETAIL_ENDPOINT,
    DETAIL_WORKERS,
    GEO_ENDPOINT,
    MAX_PAGE_SIZE,
    REGION_CODES,
    SEARCH_ENDPOINT,
    TRANSCRIPT_CONCURRENCY,
)
from .logging_setup import log, log_response
from .output import IncrementalJsonWriter, load_previous
from .parsing import (
    compute_ran_for_days,
    filter_by_date,
    parse_impression_range,
    parse_spend_range,
    parse_targeting,
    parse_timestamp,
    source_url,
)
from .ratelimit import RateLimiter
from .rpc import RpcError, rpc_call

VIDEO_FORMAT = 3

# Failures that only affect one ad: record them and keep going.
PER_AD_ERRORS = (
    httpx.HTTPError,
    RpcError,
    json.JSONDecodeError,
    KeyError,
    ValueError,
    TypeError,
)


@dataclass
class ScrapeConfig:
    region: str = "AU"
    topic: str = "political"
    days: int = 33
    output: str = "ads.json"
    delay: float = 0.5
    since: str | None = None
    transcripts: bool = True
    limit: int | None = None
    workers: int = DETAIL_WORKERS
    transcript_delay: float = 1.0


@dataclass
class Session:
    """Everything the workers share during one run."""

    client: httpx.AsyncClient
    rpc: RateLimiter      # adstransparency.google.com
    cdn: RateLimiter      # displayads-formats.googleusercontent.com (content.js)
    youtube: RateLimiter  # transcript requests
    geo_cache: dict = field(default_factory=dict)


def build_search_payload(region_code: int, topic: str, token: str | None = None) -> dict:
    filters: dict = {"8": [region_code]}
    if topic == "political":
        filters["12"] = {"1": "", "2": True}
    payload = {
        "2": MAX_PAGE_SIZE,
        "3": filters,
        "6": {"1": 3, "2": True},          # sort by recency, descending
        "7": {"1": 2, "2": 0, "3": 1920},  # viewport/render config the SPA sends
    }
    if token:
        payload["4"] = token
    return payload


def last_shown_ts(ad: dict) -> int:
    return int(ad.get("7", {}).get("1", 0))


async def enumerate_ads(
    client: httpx.AsyncClient,
    region: str,
    topic: str,
    limiter: RateLimiter,
    cutoff_ts: float = 0,
    limit: int | None = None,
) -> list[dict]:
    """Page through SearchCreatives until the results fall outside the date window.

    The cursor goes out in request field "4" and comes back in response
    field "2" (response field "3" is the total match count across all time).
    Results are sorted by last_shown, newest first, so once a page ends with
    an ad older than `cutoff_ts`, every later page is older too and paging stops.
    """
    region_code = REGION_CODES.get(region.upper())
    if region_code is None:
        raise ValueError(f"Unknown region {region!r}. Supported: {', '.join(REGION_CODES)}")

    ads: list[dict] = []
    token = None
    page = 0
    while True:
        data = await rpc_call(client, SEARCH_ENDPOINT, build_search_payload(region_code, topic, token), limiter)
        batch = data.get("1", [])
        ads.extend(batch)
        page += 1
        token = data.get("2")
        log.info(
            "Enumerated page %d: %d ads (total %d of %s matches)", page, len(batch), len(ads), data.get("3", "?")
        )
        if not batch or not token:
            break
        if last_shown_ts(batch[-1]) < cutoff_ts:
            log.info("Page %d reaches past the date window; stopping pagination", page)
            break
        if limit and len(ads) >= limit:
            break
    return ads[:limit] if limit else ads


async def fetch_ad_detail(s: Session, advertiser_id: str, creative_id: str) -> dict:
    payload = {"1": advertiser_id, "2": creative_id, "5": {"1": 2, "2": 0, "3": 1920}}
    data = await rpc_call(s.client, DETAIL_ENDPOINT, payload, s.rpc)
    return data.get("1", {})


async def _lookup_geo(s: Session, criterion_ids: list) -> list[str]:
    data = await rpc_call(s.client, GEO_ENDPOINT, {"5": [int(c) for c in criterion_ids]}, s.rpc, param_name="__ar")
    return [loc["2"] for loc in data.get("1", []) if "2" in loc]


async def resolve_postcodes(s: Session, criterion_ids: list) -> list[str]:
    """Resolve geo criterion IDs (e.g. 9072229) to names (e.g. "2321") in one batch call.

    Ads from one advertiser usually share the exact same targeting list, so
    lookups are cached per list, and workers asking for the same list at the
    same time share one in-flight request. A failed lookup is evicted so a
    later ad can retry it.
    """
    if not criterion_ids:
        return []
    key = tuple(criterion_ids)
    task = s.geo_cache.get(key)
    if task is None:
        task = asyncio.ensure_future(_lookup_geo(s, criterion_ids))
        s.geo_cache[key] = task
    try:
        return list(await asyncio.shield(task))
    except PER_AD_ERRORS:
        s.geo_cache.pop(key, None)
        raise


async def build_record(s: Session, ad: dict) -> dict:
    """Fetch everything for one ad except its transcript."""
    advertiser_id = ad.get("1", "")
    creative_id = ad.get("2", "")
    format_code = ad.get("4", 0)

    detail = await fetch_ad_detail(s, advertiser_id, creative_id)
    first_shown = parse_timestamp(detail.get("3", {}))
    last_shown = parse_timestamp(detail.get("4", {}))
    targeting, geo_included, geo_excluded = parse_targeting(detail)
    targeting["targeting_postcodes_included"] = await resolve_postcodes(s, geo_included)
    targeting["targeting_postcodes_excluded"] = await resolve_postcodes(s, geo_excluded)

    video_id, method = None, "not_video"
    if format_code == VIDEO_FORMAT:
        video_id, method = await youtube.resolve_video_id(s.client, detail, s.cdn)

    return {
        "source_url": source_url(advertiser_id, creative_id),
        "advertiser_name": ad.get("12", ""),
        "advertiser_id": advertiser_id,
        "creative_id": creative_id,
        "spend_range": parse_spend_range(detail),
        "impression_range": parse_impression_range(detail),
        "first_shown": first_shown,
        "last_shown": last_shown,
        "ran_for_days": compute_ran_for_days(first_shown, last_shown),
        "ad_format": AD_FORMATS.get(format_code, f"Unknown ({format_code})"),
        "variations_count": detail.get("6", 1),
        **targeting,
        "youtube_url": f"https://www.youtube.com/watch?v={video_id}" if video_id else None,
        "video_id": video_id,
        "video_id_method": method,
        **youtube.EMPTY_TRANSCRIPT,
    }


async def run(config: ScrapeConfig, client: httpx.AsyncClient | None = None) -> dict:
    """Run a full scrape and return run statistics.

    A pool of `config.workers` workers processes ads concurrently. Pacing is
    done by one RateLimiter per host, not by the workers, so requests to each
    host stay at least `--delay` apart however many ads are in flight.
    Transcripts run in the background and each record is written as soon as
    it is complete.
    """
    started = time.monotonic()
    # Records that failed last time are dropped so those ads get retried.
    previous = [item for item in load_previous(config.since) if "error" not in item]
    seen_ids = {item["creative_id"] for item in previous if "creative_id" in item}
    stats = {"enumerated": 0, "in_window": 0, "new": 0, "processed": 0, "failed": 0}

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=True)
    client.event_hooks["response"].append(log_response)
    s = Session(
        client=client,
        rpc=RateLimiter(config.delay),
        cdn=RateLimiter(config.delay),
        youtube=RateLimiter(config.transcript_delay),
    )

    now = datetime.now(timezone.utc)
    cutoff_ts = (now - timedelta(days=config.days)).timestamp()

    try:
        raw_ads = await enumerate_ads(
            client, config.region, config.topic, s.rpc, cutoff_ts=cutoff_ts, limit=config.limit
        )
        in_window = filter_by_date(raw_ads, config.days, now=now)
        new_ads = [ad for ad in in_window if ad.get("2", "") not in seen_ids]
        stats.update(enumerated=len(raw_ads), in_window=len(in_window), new=len(new_ads))
        if seen_ids:
            log.info("Incremental: %d new, %d already seen", len(new_ads), len(in_window) - len(new_ads))
        del raw_ads, in_window

        with IncrementalJsonWriter(config.output) as writer:
            for item in previous:
                writer.write_item(item)
            del previous
            await _process_ads(s, config, new_ads, writer, stats)
    finally:
        if owns_client:
            await client.aclose()

    stats["geo_lookups"] = len(s.geo_cache)
    stats["seconds"] = round(time.monotonic() - started, 1)
    log.info("Done: %s -> %s", stats, config.output)
    return stats


async def _process_ads(
    s: Session,
    config: ScrapeConfig,
    new_ads: list[dict],
    writer: IncrementalJsonWriter,
    stats: dict,
) -> None:
    semaphore = asyncio.Semaphore(TRANSCRIPT_CONCURRENCY)
    pending: list[asyncio.Future] = []
    # One iterator shared by all workers. next() never awaits, so each ad is
    # handed to exactly one worker without any locking.
    queue = iter(new_ads)

    async def finish_with_transcript(record: dict) -> None:
        record.update(await youtube.fetch_transcript(record["video_id"], semaphore, s.youtube))
        writer.write_item(record)

    async def worker() -> None:
        for ad in queue:
            creative_id = ad.get("2", "")
            try:
                record = await build_record(s, ad)
            except PER_AD_ERRORS as exc:
                stats["failed"] += 1
                log.error("Failed to process %s: %s", creative_id, exc, exc_info=True)
                writer.write_item({
                    "source_url": source_url(ad.get("1", ""), creative_id),
                    "advertiser_name": ad.get("12", ""),
                    "advertiser_id": ad.get("1", ""),
                    "creative_id": creative_id,
                    "error": f"{type(exc).__name__}: {exc}",
                })
                continue

            stats["processed"] += 1
            log.info(
                "Processed %d/%d: %s (%s)",
                stats["processed"] + stats["failed"], len(new_ads), creative_id, record["video_id_method"],
            )
            if record["video_id"] and config.transcripts:
                pending.append(asyncio.ensure_future(finish_with_transcript(record)))
            else:
                writer.write_item(record)

    workers = [asyncio.ensure_future(worker()) for _ in range(max(1, config.workers))]
    try:
        await asyncio.gather(*workers)
        await asyncio.gather(*pending)
    except BaseException:
        for task in workers + pending:
            task.cancel()
        raise
