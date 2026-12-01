"""YouTube video ID recovery and transcript fetching."""

from __future__ import annotations

import asyncio
import base64
import re

import httpx
import requests

from .constants import DEFAULT_HEADERS
from .logging_setup import log, log_requests_response
from .ratelimit import RateLimiter

# googlevideo.com CDN URLs carry the video as a 16-char hex `id` parameter.
# Inside content.js the URL is JS-escaped ("=" -> \x3d, "&" -> \x26 or &),
# so no separator is required before "id".
CDN_ID_RE = re.compile(r"googlevideo\.com/videoplayback.*?id(?:\\x3d|=)([0-9a-fA-F]{16})")

EMPTY_TRANSCRIPT = {"transcript": None, "transcript_entries": [], "transcript_language": None}


def hex_to_youtube_id(hex_id: str) -> str:
    """Decode the 8-byte hex ID from a CDN URL into an 11-char YouTube video ID.

    Example: "9a7bae7a1df5a1d8" -> "mnuueh31odg"
    """
    return base64.urlsafe_b64encode(bytes.fromhex(hex_id)).rstrip(b"=").decode("ascii")


def extract_youtube_id(content: str) -> str | None:
    """Find a googlevideo.com CDN URL in an ad's content.js and decode its video ID."""
    match = CDN_ID_RE.search(content)
    return hex_to_youtube_id(match.group(1)) if match else None


async def resolve_video_id(
    client: httpx.AsyncClient, detail: dict, limiter: RateLimiter
) -> tuple[str | None, str]:
    """Fetch the first variation's preview content.js and recover the video ID.

    Returns (video_id, method) where method is one of "cdn_hex_decode",
    "no_variations", "no_preview_url" or "failed".
    """
    variations = detail.get("5", [])
    if not variations:
        return None, "no_variations"
    preview_url = variations[0].get("1", {}).get("4", "")
    if not preview_url:
        return None, "no_preview_url"

    await limiter.wait()
    try:
        resp = await client.get(
            preview_url,
            headers={"User-Agent": DEFAULT_HEADERS["User-Agent"], "Referer": DEFAULT_HEADERS["Referer"]},
            timeout=20,
        )
        resp.raise_for_status()
    except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.NetworkError) as exc:
        log.warning("Failed to fetch content.js (%s): %s", type(exc).__name__, exc)
        return None, "failed"

    video_id = extract_youtube_id(resp.text)
    return (video_id, "cdn_hex_decode") if video_id else (None, "failed")


def fetch_transcript_sync(video_id: str) -> dict:
    """Fetch a transcript with youtube-transcript-api, preferring English."""
    from youtube_transcript_api import YouTubeTranscriptApi
    from youtube_transcript_api._errors import (
        CouldNotRetrieveTranscript,
        IpBlocked,
        NoTranscriptFound,
        RequestBlocked,
        TranscriptsDisabled,
        VideoUnavailable,
    )

    def _error(code: str) -> dict:
        return {**EMPTY_TRANSCRIPT, "transcript_error": code}

    session = requests.Session()
    session.hooks["response"].append(log_requests_response)
    try:
        transcript_list = YouTubeTranscriptApi(http_client=session).list(video_id)
        try:
            chosen = transcript_list.find_transcript(["en", "en-AU", "en-US", "id"])
        except NoTranscriptFound:
            chosen = next(iter(transcript_list), None)
        if chosen is None:
            return _error("no_transcript_available")

        entries = [
            {"start": s.start, "duration": s.duration, "text": s.text}
            for s in chosen.fetch()
        ]
        return {
            "transcript": " ".join(e["text"] for e in entries),
            "transcript_entries": entries,
            "transcript_language": chosen.language_code,
        }
    except TranscriptsDisabled:
        return _error("transcripts_disabled")
    except NoTranscriptFound:
        return _error("no_transcript_found")
    except VideoUnavailable:
        return _error("video_unavailable")
    except (IpBlocked, RequestBlocked) as exc:
        log.warning("YouTube blocked transcript request for %s: %s", video_id, exc)
        return _error("ip_blocked")
    except CouldNotRetrieveTranscript as exc:
        return _error(type(exc).__name__)
    finally:
        session.close()


async def fetch_transcript(video_id: str, semaphore: asyncio.Semaphore, limiter: RateLimiter) -> dict:
    """Run the blocking transcript fetch in a worker thread.

    `semaphore` caps how many run at once; `limiter` spaces out their starts,
    since YouTube blocks IPs that request transcripts in quick bursts.
    """
    async with semaphore:
        await limiter.wait()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, fetch_transcript_sync, video_id)
