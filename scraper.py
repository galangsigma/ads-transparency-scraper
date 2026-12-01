#!/usr/bin/env python3
"""
Australian Political Ads Scraper
=================================
Scrapes political ads from the Google Ads Transparency Center for Australia,
extracts YouTube video IDs from CDN URLs, and fetches transcripts.

Uses direct HTTP calls to Google's internal RPC endpoints — no browser required.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RPC_BASE = "https://adstransparency.google.com/anji/_/rpc"
SEARCH_ENDPOINT = f"{RPC_BASE}/SearchService/SearchCreatives"
DETAIL_ENDPOINT = f"{RPC_BASE}/LookupService/GetCreativeById"
GEO_ENDPOINT = f"{RPC_BASE}/GeoTargetService/GetLocationDataByCriterionIds"

# Region code mapping — Google Ads Transparency uses criterion IDs for countries
REGION_CODES = {"AU": 2036, "US": 2840, "GB": 2826, "CA": 2124, "NZ": 2554}

# Ad format mapping from the internal integer codes
AD_FORMATS = {1: "Text", 2: "Image", 3: "Video"}

# Age bracket mapping from internal codes
AGE_BRACKETS = {
    1: "18-24", 2: "25-34", 3: "35-44", 4: "45-54",
    5: "55-64", 6: "65+", 7: "Unknown age", 8: "18-17"  # 8 appears as a catch-all
}

# Gender mapping from internal codes
GENDER_MAP = {1: "Men", 2: "Women", 3: "Unknown gender"}

DEFAULT_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://adstransparency.google.com/",
    "Origin": "https://adstransparency.google.com",
}

MAX_PAGE_SIZE = 100  # API returns empty for sizes > ~110
TRANSCRIPT_CONCURRENCY = 10
MAX_RETRIES = 3

# ---------------------------------------------------------------------------
# Logging — structured JSON for Bugsink
# ---------------------------------------------------------------------------

class JsonFormatter(logging.Formatter):
    """Emit log records as single-line JSON objects."""

    def format(self, record):
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "message": record.getMessage(),
        }
        if hasattr(record, "url"):
            entry["url"] = record.url
        if hasattr(record, "status"):
            entry["status"] = record.status
        if record.exc_info and record.exc_info[0]:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def setup_logging():
    logger = logging.getLogger("scraper")
    logger.setLevel(logging.DEBUG)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    return logger


log = setup_logging()

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

async def rpc_call(
    client: httpx.AsyncClient,
    endpoint: str,
    payload: dict,
    param_name: str = "f.req",
    delay: float = 0.0,
) -> dict:
    """Make a POST RPC call to a Google Ads Transparency endpoint.

    Implements exponential backoff on 429/503. Logs every outbound request.
    """
    url = f"{endpoint}?authuser="
    encoded = urllib.parse.urlencode({param_name: json.dumps(payload)})

    for attempt in range(1, MAX_RETRIES + 1):
        if delay > 0:
            await asyncio.sleep(delay)

        ts = datetime.now(timezone.utc).isoformat()
        try:
            resp = await client.post(url, content=encoded, headers=DEFAULT_HEADERS)
            log.info(
                "HTTP %s %s", resp.status_code, endpoint.split("/")[-1],
                extra={"url": url, "status": resp.status_code},
            )
            if resp.status_code in (429, 503):
                wait = 2 ** attempt
                log.warning("Rate limited (%s), backing off %ss", resp.status_code, wait)
                await asyncio.sleep(wait)
                continue
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError:
            raise
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            # Transient network errors — worth retrying
            log.error("Request failed (attempt %s/%s): %s", attempt, MAX_RETRIES, exc)
            if attempt == MAX_RETRIES:
                raise
            await asyncio.sleep(2 ** attempt)

    return {}

# ---------------------------------------------------------------------------
# Ad enumeration
# ---------------------------------------------------------------------------

async def enumerate_ads(
    client: httpx.AsyncClient, region: str, delay: float
) -> list[dict]:
    """Discover and paginate all political ads for the given region.

    Uses the SearchService/SearchCreatives RPC endpoint. Pagination is handled
    via an opaque continuation token returned in field "4" of the response.
    The API supports a maximum page size of ~100 items.
    """
    region_code = REGION_CODES.get(region.upper())
    if not region_code:
        raise ValueError(f"Unknown region: {region}. Supported: {list(REGION_CODES)}")

    all_ads = []
    token = None
    page = 0

    while True:
        payload = {
            "2": MAX_PAGE_SIZE,
            "3": {
                "8": [region_code],
                "12": {"1": "", "2": True},  # political topic filter
            },
            "6": {"1": 3, "2": True},         # sort by recency descending
            "7": {"1": 2, "2": 0, "3": 1920}, # viewport/render config
        }
        if token:
            payload["4"] = token

        data = await rpc_call(client, SEARCH_ENDPOINT, payload, delay=delay)
        batch = data.get("1", [])
        all_ads.extend(batch)
        page += 1
        token = data.get("4")

        log.info("Enumerated page %d: %d ads (total %d)", page, len(batch), len(all_ads))

        if not batch or not token:
            break

    return all_ads

# ---------------------------------------------------------------------------
# Date filtering
# ---------------------------------------------------------------------------

def filter_by_date(ads: list[dict], days: int) -> list[dict]:
    """Keep only ads whose last_shown date falls within the window.

    We filter on last_shown (field "7") because an ad is considered active
    within the window if it was shown at any point during that period.
    The API sorts by recency but does not accept server-side date filters
    in a reliable way, so we filter client-side.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff_ts = cutoff.timestamp()
    filtered = []
    for ad in ads:
        last_shown_ts = int(ad.get("7", {}).get("1", 0))
        if last_shown_ts >= cutoff_ts:
            filtered.append(ad)
    log.info("Date filter: %d/%d ads within %d-day window", len(filtered), len(ads), days)
    return filtered

# ---------------------------------------------------------------------------
# Ad detail fetching
# ---------------------------------------------------------------------------

async def fetch_ad_detail(
    client: httpx.AsyncClient, advertiser_id: str, creative_id: str, delay: float
) -> dict:
    """Fetch full detail for a single ad via LookupService/GetCreativeById."""
    payload = {
        "1": advertiser_id,
        "2": creative_id,
        "5": {"1": 2, "2": 0, "3": 1920},
    }
    data = await rpc_call(client, DETAIL_ENDPOINT, payload, delay=delay)
    return data.get("1", {})

# ---------------------------------------------------------------------------
# Postcode resolution
# ---------------------------------------------------------------------------

async def resolve_postcodes(
    client: httpx.AsyncClient, criterion_ids: list[str], delay: float
) -> list[str]:
    """Resolve Google Ads criterion IDs to human-readable postcode strings.

    Uses GeoTargetService/GetLocationDataByCriterionIds. The response field "2"
    on each location entry contains the postcode string (e.g. "6162").
    """
    if not criterion_ids:
        return []

    int_ids = [int(c) for c in criterion_ids]
    data = await rpc_call(
        client, GEO_ENDPOINT, {"5": int_ids}, param_name="__ar", delay=delay
    )
    locations = data.get("1", [])
    return [loc["2"] for loc in locations if "2" in loc]

# ---------------------------------------------------------------------------
# YouTube ID resolution
# ---------------------------------------------------------------------------

def extract_youtube_id_from_cdn_url(url: str) -> str | None:
    """Decode a YouTube video ID from a googlevideo.com CDN delivery URL.

    The CDN URL contains an `id` parameter with a 16-character hex string.
    This hex string is the raw 8-byte representation of the YouTube video ID.
    Converting these 8 bytes to URL-safe base64 (without padding) yields the
    standard 11-character YouTube video ID.

    Example: id=9a7bae7a1df5a1d8 → bytes → base64url → "mnuueh31odg"
    """
    match = re.search(r'[&?]id[=\\x3d]([0-9a-fA-F]{16})', url)
    if not match:
        return None
    hex_id = match.group(1)
    raw_bytes = bytes.fromhex(hex_id)
    video_id = base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")
    return video_id


def extract_youtube_id_from_content(content: str) -> str | None:
    """Fallback: extract YouTube ID from the ad preview content.js response.

    Searches for the hex ID in googlevideo.com CDN URLs embedded in the
    ad creative preview HTML/JS.
    """
    # Look for googlevideo CDN URLs with hex video ID
    match = re.search(
        r'googlevideo\.com/videoplayback.*?id(?:\\x3d|=)([0-9a-fA-F]{16})', content
    )
    if match:
        hex_id = match.group(1)
        raw_bytes = bytes.fromhex(hex_id)
        return base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")
    return None


async def resolve_video_id(
    client: httpx.AsyncClient, detail: dict, delay: float
) -> tuple[str | None, str]:
    """Resolve the YouTube video ID for a video ad.

    Primary method: fetch the ad preview content.js URL and extract the hex
    video ID from the embedded googlevideo.com CDN URL, then decode via
    hex-to-base64url conversion.

    Returns (video_id, method_name).
    """
    variations = detail.get("5", [])
    if not variations:
        return None, "no_variations"

    # Get the first variation's preview URL
    preview_url = variations[0].get("1", {}).get("4", "")
    if not preview_url:
        return None, "no_preview_url"

    try:
        if delay > 0:
            await asyncio.sleep(delay)
        resp = await client.get(preview_url, headers={
            "User-Agent": DEFAULT_HEADERS["User-Agent"],
            "Referer": DEFAULT_HEADERS["Referer"],
        }, timeout=20)
        log.info(
            "HTTP %s content.js", resp.status_code,
            extra={"url": preview_url[:100], "status": resp.status_code},
        )
        content = resp.text
        video_id = extract_youtube_id_from_content(content)
        if video_id:
            return video_id, "cdn_hex_decode"
    except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.NetworkError) as exc:
        # content.js fetch failed — video ID will remain unresolved for this ad
        log.warning("Failed to fetch content.js (%s): %s", type(exc).__name__, exc)

    return None, "failed"

# ---------------------------------------------------------------------------
# Transcript fetching
# ---------------------------------------------------------------------------

def fetch_transcript_sync(video_id: str) -> dict:
    """Fetch transcript for a YouTube video using the transcript API.

    Returns a dict with transcript text, entries, and language.
    Uses youtube_transcript_api — the only allowed method per requirements.
    """
    from youtube_transcript_api import YouTubeTranscriptApi
    from youtube_transcript_api._errors import (
        TranscriptsDisabled,
        NoTranscriptFound,
        VideoUnavailable,
        IpBlocked,
        RequestBlocked,
    )

    try:
        ytt_api = YouTubeTranscriptApi()
        transcript_list = ytt_api.list(video_id)

        # Prefer English, fall back to any available
        fetched = None
        lang = None
        try:
            fetched = transcript_list.find_transcript(["en", "en-AU", "en-US"])
        except NoTranscriptFound:
            # Take the first available transcript
            for t in transcript_list:
                fetched = t
                break

        if fetched is None:
            return {"transcript": None, "transcript_entries": [], "transcript_language": None,
                    "transcript_error": "no_transcript_available"}

        lang = fetched.language_code
        snippets = fetched.fetch()

        entries = []
        full_text_parts = []
        for s in snippets:
            # v1.x returns FetchedTranscriptSnippet objects with attributes
            start = getattr(s, 'start', 0)
            duration = getattr(s, 'duration', 0)
            text = getattr(s, 'text', '')
            entries.append({"start": start, "duration": duration, "text": text})
            full_text_parts.append(text)

        return {
            "transcript": " ".join(full_text_parts),
            "transcript_entries": entries,
            "transcript_language": lang,
        }
    except TranscriptsDisabled:
        return {"transcript": None, "transcript_entries": [], "transcript_language": None,
                "transcript_error": "transcripts_disabled"}
    except NoTranscriptFound:
        return {"transcript": None, "transcript_entries": [], "transcript_language": None,
                "transcript_error": "no_transcript_found"}
    except VideoUnavailable:
        return {"transcript": None, "transcript_entries": [], "transcript_language": None,
                "transcript_error": "video_unavailable"}
    except (IpBlocked, RequestBlocked) as exc:
        # YouTube is rate-limiting this IP — log clearly, do not abort the run
        log.warning("YouTube IP blocked for %s: %s", video_id, exc)
        return {"transcript": None, "transcript_entries": [], "transcript_language": None,
                "transcript_error": "ip_blocked"}


async def fetch_transcript(video_id: str, semaphore: asyncio.Semaphore) -> dict:
    """Async wrapper for transcript fetching with concurrency control."""
    async with semaphore:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, fetch_transcript_sync, video_id)

# ---------------------------------------------------------------------------
# Ad processing — transform raw API data to output schema
# ---------------------------------------------------------------------------

def parse_timestamp(ts_obj: dict) -> str | None:
    """Convert API timestamp {"1": "<unix_seconds>", "2": <nanos>} to ISO date."""
    seconds = ts_obj.get("1")
    if not seconds:
        return None
    dt = datetime.fromtimestamp(int(seconds), tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


def parse_spend_range(detail: dict) -> str:
    """Build 'AUD X – AUD Y' spend range string from detail fields."""
    spend_low = detail.get("11", {}).get("1", [])
    spend_high = detail.get("12", {}).get("1", [])

    def _fmt(entries):
        if not entries:
            return "AUD 0"
        e = entries[0]
        currency = e.get("1", "AUD")
        amount = e.get("2", "0")
        return f"{currency} {amount}"

    return f"{_fmt(spend_low)} – {_fmt(spend_high)}"


def parse_impression_range(detail: dict) -> str:
    """Build impression range string from detail fields."""
    low = detail.get("9", "0")
    high = detail.get("10", "0")
    return f"{int(low):,} – {int(high):,}"


def parse_targeting(detail: dict) -> dict:
    """Extract targeting info (age, gender, postcodes) from detail field 13."""
    targeting = detail.get("13", {})
    result = {
        "targeting_age_included": [],
        "targeting_age_excluded": [],
        "targeting_gender_included": [],
        "targeting_gender_excluded": [],
        "targeting_postcodes_included": [],
        "targeting_postcodes_excluded": [],
        "_postcode_criterion_ids": [],
    }

    # Age targeting — field 13.1
    age_data = targeting.get("1", {})
    for entry in age_data.get("1", []):  # included
        code = entry.get("1")
        result["targeting_age_included"].append(AGE_BRACKETS.get(code, f"unknown_{code}"))
    for entry in age_data.get("2", []):  # excluded
        code = entry.get("1")
        result["targeting_age_excluded"].append(AGE_BRACKETS.get(code, f"unknown_{code}"))

    # Gender targeting — field 13.2
    gender_data = targeting.get("2", {})
    for entry in gender_data.get("1", []):  # included
        code = entry.get("1")
        result["targeting_gender_included"].append(GENDER_MAP.get(code, f"unknown_{code}"))
    for entry in gender_data.get("2", []):  # excluded
        code = entry.get("1")
        result["targeting_gender_excluded"].append(GENDER_MAP.get(code, f"unknown_{code}"))

    # Postcode targeting — field 13.3 (criterion IDs, need resolution)
    geo_data = targeting.get("3", {})
    included_ids = geo_data.get("1", [])
    excluded_ids = geo_data.get("2", [])
    result["_postcode_criterion_ids"] = included_ids
    result["_postcode_excluded_ids"] = excluded_ids

    return result


def compute_ran_for_days(first_shown: str | None, last_shown: str | None) -> int | None:
    """Calculate number of days the ad ran."""
    if not first_shown or not last_shown:
        return None
    try:
        d1 = datetime.strptime(first_shown, "%Y-%m-%d")
        d2 = datetime.strptime(last_shown, "%Y-%m-%d")
        return max((d2 - d1).days, 1)
    except ValueError:
        return None

# ---------------------------------------------------------------------------
# Incremental output writer
# ---------------------------------------------------------------------------

class IncrementalJsonWriter:
    """Write JSON array items to disk one at a time, keeping memory low.

    Produces a valid JSON array file at all times (even mid-run).
    """

    def __init__(self, path: str):
        self.path = path
        self.count = 0
        self._file = open(path, "w", encoding="utf-8")
        self._file.write("[\n")
        self._file.flush()

    def write_item(self, item: dict):
        if self.count > 0:
            self._file.write(",\n")
        json.dump(item, self._file, ensure_ascii=False, indent=2)
        self._file.flush()
        self.count += 1

    def close(self):
        self._file.write("\n]\n")
        self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

# ---------------------------------------------------------------------------
# Incremental mode — --since FILE
# ---------------------------------------------------------------------------

def load_seen_ids(since_file: str | None) -> set[str]:
    """Load creative IDs from a previous run's output file."""
    if not since_file or not os.path.exists(since_file):
        return set()
    try:
        with open(since_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        seen = {item["creative_id"] for item in data if "creative_id" in item}
        log.info("Loaded %d seen creative IDs from %s", len(seen), since_file)
        return seen
    except (json.JSONDecodeError, KeyError) as exc:
        log.error("Failed to parse --since file: %s", exc)
        return set()


def merge_output(output_path: str, since_file: str, new_items: list[dict]):
    """Merge new items into the since file's data and write to output."""
    existing = []
    if os.path.exists(since_file):
        try:
            with open(since_file, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    # The new items are already written incrementally; if since_file != output,
    # we just wrote new items. If since_file == output, we need to merge.
    # This is handled by reading the since file first and writing all together.

# ---------------------------------------------------------------------------
# Main processing pipeline
# ---------------------------------------------------------------------------

async def process_ads(args):
    """Main async pipeline: enumerate → filter → detail → transcripts → write."""
    start_time = time.monotonic()
    seen_ids = load_seen_ids(args.since)

    # If --since file is the same as --output, read existing items first
    existing_items = []
    if args.since and os.path.abspath(args.since) == os.path.abspath(args.output):
        if os.path.exists(args.since):
            try:
                with open(args.since, "r", encoding="utf-8") as f:
                    existing_items = json.load(f)
            except Exception:
                pass

    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        # Step 1: Enumerate all ads
        log.info("Step 1: Enumerating ads for region=%s, topic=%s", args.region, args.topic)
        raw_ads = await enumerate_ads(client, args.region, args.delay)
        log.info("Enumerated %d total ads", len(raw_ads))

        # Step 2: Date filtering
        log.info("Step 2: Filtering by --days %d", args.days)
        filtered = filter_by_date(raw_ads, args.days)

        # Step 3: Skip already-seen ads (incremental mode)
        new_ads = []
        for ad in filtered:
            cid = ad.get("2", "")
            if cid not in seen_ids:
                new_ads.append(ad)
        if seen_ids:
            log.info("Incremental: %d new ads after skipping %d seen",
                     len(new_ads), len(filtered) - len(new_ads))

        # Step 4: Process each ad — fetch detail, resolve postcodes, extract video ID
        log.info("Step 3: Processing %d ads (detail + video ID + transcripts)", len(new_ads))

        with IncrementalJsonWriter(args.output + ".tmp") as writer:
            # Write existing items first (for incremental mode)
            for item in existing_items:
                writer.write_item(item)

            transcript_sem = asyncio.Semaphore(TRANSCRIPT_CONCURRENCY)
            processed = 0
            failed = 0

            for ad in new_ads:
                advertiser_id = ad.get("1", "")
                creative_id = ad.get("2", "")
                advertiser_name = ad.get("12", "")
                ad_format_code = ad.get("4", 0)
                ad_format = AD_FORMATS.get(ad_format_code, f"Unknown ({ad_format_code})")

                try:
                    # Fetch detail
                    detail = await fetch_ad_detail(
                        client, advertiser_id, creative_id, args.delay
                    )

                    first_shown = parse_timestamp(detail.get("3", {}))
                    last_shown = parse_timestamp(detail.get("4", {}))
                    variations_count = detail.get("6", 1)
                    regions = detail.get("7", [])
                    impression_range = parse_impression_range(detail)
                    spend_range = parse_spend_range(detail)
                    ran_for_days = compute_ran_for_days(first_shown, last_shown)

                    # Targeting
                    targeting = parse_targeting(detail)

                    # Resolve postcodes
                    postcode_ids = targeting.pop("_postcode_criterion_ids", [])
                    postcode_excluded_ids = targeting.pop("_postcode_excluded_ids", [])
                    if postcode_ids:
                        targeting["targeting_postcodes_included"] = await resolve_postcodes(
                            client, postcode_ids, args.delay
                        )
                    if postcode_excluded_ids:
                        targeting["targeting_postcodes_excluded"] = await resolve_postcodes(
                            client, postcode_excluded_ids, args.delay
                        )

                    # YouTube ID resolution (video ads only)
                    video_id = None
                    video_id_method = "not_video"
                    youtube_url = None
                    transcript_data = {
                        "transcript": None,
                        "transcript_entries": [],
                        "transcript_language": None,
                    }

                    if ad_format_code == 3:  # Video
                        video_id, video_id_method = await resolve_video_id(
                            client, detail, args.delay
                        )
                        if video_id:
                            youtube_url = f"https://www.youtube.com/watch?v={video_id}"
                            transcript_data = await fetch_transcript(
                                video_id, transcript_sem
                            )

                    # Build output record
                    source_url = (
                        f"https://adstransparency.google.com/advertiser/"
                        f"{advertiser_id}/creative/{creative_id}"
                    )

                    record = {
                        "source_url": source_url,
                        "advertiser_name": advertiser_name,
                        "advertiser_id": advertiser_id,
                        "creative_id": creative_id,
                        "spend_range": spend_range,
                        "impression_range": impression_range,
                        "first_shown": first_shown,
                        "last_shown": last_shown,
                        "ran_for_days": ran_for_days,
                        "ad_format": ad_format,
                        "variations_count": variations_count,
                        **targeting,
                        "youtube_url": youtube_url,
                        "video_id": video_id,
                        "video_id_method": video_id_method,
                        **transcript_data,
                    }

                    writer.write_item(record)
                    processed += 1
                    log.info(
                        "Processed %d/%d: %s (%s) — %s",
                        processed, len(new_ads), creative_id, ad_format,
                        video_id_method if ad_format_code == 3 else "n/a",
                    )

                except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.NetworkError,
                        httpx.RemoteProtocolError, json.JSONDecodeError, KeyError, ValueError) as exc:
                    # Known failure modes for a single ad — log and continue the run
                    failed += 1
                    log.error(
                        "Failed to process %s (%s): %s",
                        creative_id, type(exc).__name__, exc, exc_info=True,
                    )
                    # Write a partial record so the ad is not silently dropped
                    writer.write_item({
                        "source_url": f"https://adstransparency.google.com/advertiser/{advertiser_id}/creative/{creative_id}",
                        "advertiser_name": advertiser_name,
                        "advertiser_id": advertiser_id,
                        "creative_id": creative_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    })

        # Atomically rename temp file to final output
        final_path = args.output
        if os.path.exists(final_path):
            os.remove(final_path)
        os.rename(args.output + ".tmp", final_path)

        elapsed = time.monotonic() - start_time
        log.info(
            "Done. Processed %d ads (%d failed) in %.1fs. Output: %s",
            processed, failed, elapsed, final_path,
        )

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Scrape Australian political ads from Google Ads Transparency Center"
    )
    parser.add_argument("--region", default="AU", help="Country code (default: AU)")
    parser.add_argument("--topic", default="political", help="Topic filter (default: political)")
    parser.add_argument("--days", type=int, default=33, help="Number of days to look back (default: 33)")
    parser.add_argument("--output", default="ads.json", help="Output JSON file path (default: ads.json)")
    parser.add_argument("--delay", type=float, default=0.5, help="Min delay between requests in seconds (default: 0.5)")
    parser.add_argument("--browser", default="none", help="Browser engine (ignored — uses direct HTTP)")
    parser.add_argument("--since", default=None, help="Previous output file for incremental mode")

    args = parser.parse_args()
    asyncio.run(process_ads(args))


if __name__ == "__main__":
    main()
