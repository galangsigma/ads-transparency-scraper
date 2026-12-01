"""Scrape pipeline: enumerate -> filter -> detail -> video ID -> transcript -> write."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from . import youtube
from .constants import (
    AD_FORMATS,
    DETAIL_ENDPOINT,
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
    delay: float,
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
        data = await rpc_call(
            client, SEARCH_ENDPOINT, build_search_payload(region_code, topic, token), delay=delay
        )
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


async def fetch_ad_detail(
    client: httpx.AsyncClient, advertiser_id: str, creative_id: str, delay: float
) -> dict:
    payload = {"1": advertiser_id, "2": creative_id, "5": {"1": 2, "2": 0, "3": 1920}}
    data = await rpc_call(client, DETAIL_ENDPOINT, payload, delay=delay)
    return data.get("1", {})


async def resolve_postcodes(client: httpx.AsyncClient, criterion_ids: list, delay: float) -> list[str]:
    """Resolve geo criterion IDs (e.g. 9072229) to names (e.g. "2321") in one batch call."""
    if not criterion_ids:
        return []
    data = await rpc_call(
        client, GEO_ENDPOINT, {"5": [int(c) for c in criterion_ids]}, param_name="__ar", delay=delay
    )
    return [loc["2"] for loc in data.get("1", []) if "2" in loc]


async def build_record(client: httpx.AsyncClient, ad: dict, delay: float) -> dict:
    """Fetch everything for one ad except its transcript."""
    advertiser_id = ad.get("1", "")
    creative_id = ad.get("2", "")
    format_code = ad.get("4", 0)

    detail = await fetch_ad_detail(client, advertiser_id, creative_id, delay)
    first_shown = parse_timestamp(detail.get("3", {}))
    last_shown = parse_timestamp(detail.get("4", {}))
    targeting, geo_included, geo_excluded = parse_targeting(detail)
    targeting["targeting_postcodes_included"] = await resolve_postcodes(client, geo_included, delay)
    targeting["targeting_postcodes_excluded"] = await resolve_postcodes(client, geo_excluded, delay)

    video_id, method = None, "not_video"
    if format_code == VIDEO_FORMAT:
        video_id, method = await youtube.resolve_video_id(client, detail, delay)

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

    Ad details are fetched sequentially (to respect --delay), while transcripts
    are fetched concurrently in the background and each record is written as
    soon as its transcript arrives.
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

    now = datetime.now(timezone.utc)
    cutoff_ts = (now - timedelta(days=config.days)).timestamp()

    try:
        raw_ads = await enumerate_ads(
            client, config.region, config.topic, config.delay, cutoff_ts=cutoff_ts, limit=config.limit
        )
        in_window = filter_by_date(raw_ads, config.days, now=now)
        new_ads = [ad for ad in in_window if ad.get("2", "") not in seen_ids]
        stats.update(enumerated=len(raw_ads), in_window=len(in_window), new=len(new_ads))
        if seen_ids:
            log.info("Incremental: %d new, %d already seen", len(new_ads), len(in_window) - len(new_ads))

        with IncrementalJsonWriter(config.output) as writer:
            for item in previous:
                writer.write_item(item)
            await _process_ads(client, config, new_ads, writer, stats)
    finally:
        if owns_client:
            await client.aclose()

    stats["seconds"] = round(time.monotonic() - started, 1)
    log.info("Done: %s -> %s", stats, config.output)
    return stats


async def _process_ads(
    client: httpx.AsyncClient,
    config: ScrapeConfig,
    new_ads: list[dict],
    writer: IncrementalJsonWriter,
    stats: dict,
) -> None:
    semaphore = asyncio.Semaphore(TRANSCRIPT_CONCURRENCY)
    pending: list[asyncio.Future] = []

    async def finish_with_transcript(record: dict) -> None:
        record.update(await youtube.fetch_transcript(record["video_id"], semaphore))
        writer.write_item(record)

    try:
        for i, ad in enumerate(new_ads, 1):
            creative_id = ad.get("2", "")
            try:
                record = await build_record(client, ad, config.delay)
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
            log.info("Processed %d/%d: %s (%s)", i, len(new_ads), creative_id, record["video_id_method"])
            if record["video_id"] and config.transcripts:
                pending.append(asyncio.ensure_future(finish_with_transcript(record)))
            else:
                writer.write_item(record)

        await asyncio.gather(*pending)
    except BaseException:
        for task in pending:
            task.cancel()
        raise
