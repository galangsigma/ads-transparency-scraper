"""End-to-end pipeline tests against a fake Ads Transparency API (no network)."""

import asyncio
import json
import time
import urllib.parse

import httpx
import pytest

from adscraper import youtube
from adscraper.pipeline import ScrapeConfig, build_search_payload, run
from adscraper.ratelimit import RateLimiter
from adscraper.rpc import RpcError, rpc_call

NOW = int(time.time())


def _listing(creative_id, fmt, age_days=1):
    return {"1": "AR1", "2": creative_id, "4": fmt, "7": {"1": str(NOW - age_days * 86400)}, "12": "Example Party"}


# Real responses put the next-page cursor in field "2" and the total match count in "3".
# Pages are sorted by last_shown, newest first; page 2 ends outside a 33-day
# window, so page 3 must never be requested.
LISTING_PAGES = {
    None: {"1": [_listing("CR_VIDEO", 3), _listing("CR_TEXT", 1)], "2": "page2", "3": "6"},
    "page2": {"1": [_listing("CR_BROKEN", 2), _listing("CR_OLD", 2, age_days=60)], "2": "page3", "3": "6"},
    "page3": {"1": [_listing("CR_ANCIENT", 1, age_days=400)], "3": "6"},
}
REQUESTED_PAGES = []

DETAIL = {
    "3": {"1": str(NOW - 5 * 86400)},
    "4": {"1": str(NOW - 86400)},
    "5": [{"1": {"4": "https://displayads-formats.googleusercontent.com/content.js"}}],
    "6": 3,
    "9": "1000",
    "10": "2000",
    "11": {"1": [{"1": "AUD", "2": "0"}]},
    "12": {"1": [{"1": "AUD", "2": "150"}]},
    "13": {"1": {"1": [{"1": 2}]}, "3": {"1": ["9072229"]}},
}


def fake_api(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("content.js"):
        return httpx.Response(200, text="https://x.googlevideo.com/videoplayback?id=9a7bae7a1df5a1d8")
    form = urllib.parse.parse_qs(request.content.decode())
    payload = json.loads((form.get("f.req") or form["__ar"])[0])
    if path.endswith("SearchCreatives"):
        REQUESTED_PAGES.append(payload.get("4"))
        return httpx.Response(200, json=LISTING_PAGES[payload.get("4")])
    if path.endswith("GetCreativeById"):
        if payload["2"] == "CR_BROKEN":
            return httpx.Response(500)
        return httpx.Response(200, json={"1": DETAIL})
    if path.endswith("GetLocationDataByCriterionIds"):
        return httpx.Response(200, json={"1": [{"2": "2321"}]})
    return httpx.Response(404)


def fake_transcript(video_id):
    return {
        "transcript": "hello world",
        "transcript_entries": [{"start": 0.0, "duration": 1.0, "text": "hello world"}],
        "transcript_language": "en",
    }


def _run(config):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake_api)) as client:
            return await run(config, client=client)
    return asyncio.run(go())


@pytest.fixture(autouse=True)
def no_real_transcripts(monkeypatch):
    monkeypatch.setattr(youtube, "fetch_transcript_sync", fake_transcript)
    REQUESTED_PAGES.clear()


def test_full_run(tmp_path):
    out = tmp_path / "ads.json"
    stats = _run(ScrapeConfig(output=str(out), delay=0, days=33))

    records = {r["creative_id"]: r for r in json.loads(out.read_text(encoding="utf-8"))}
    assert set(records) == {"CR_VIDEO", "CR_TEXT", "CR_BROKEN"}  # CR_OLD is outside the window
    assert stats["enumerated"] == 4 and stats["processed"] == 2 and stats["failed"] == 1

    video = records["CR_VIDEO"]
    assert video["video_id"] == "mnuueh31odg"
    assert video["video_id_method"] == "cdn_hex_decode"
    assert video["transcript"] == "hello world"
    assert video["targeting_postcodes_included"] == ["2321"]
    assert video["targeting_age_included"] == ["25-34"]
    assert video["spend_range"] == "AUD 0 – AUD 150"

    assert records["CR_TEXT"]["video_id_method"] == "not_video"
    assert "HTTPStatusError" in records["CR_BROKEN"]["error"]
    assert not (tmp_path / "ads.json.tmp").exists()


def test_pagination_follows_cursor_and_stops_at_date_window(tmp_path):
    _run(ScrapeConfig(output=str(tmp_path / "a.json"), delay=0, days=33))
    assert REQUESTED_PAGES == [None, "page2"]

    REQUESTED_PAGES.clear()
    _run(ScrapeConfig(output=str(tmp_path / "b.json"), delay=0, days=1000))
    assert REQUESTED_PAGES == [None, "page2", "page3"]


def test_since_tolerates_truncated_file(tmp_path):
    prev = tmp_path / "prev.json"
    # A run killed mid-write: the second record is cut off.
    prev.write_text('[\n{"creative_id": "CR_VIDEO", "marker": "kept"},\n{"creative_id": "CR_TE', encoding="utf-8")
    out = tmp_path / "out.json"
    stats = _run(ScrapeConfig(output=str(out), delay=0, since=str(prev)))
    records = json.loads(out.read_text(encoding="utf-8"))
    assert records[0]["marker"] == "kept"
    assert stats["new"] == 2  # CR_TEXT was cut off, so it is scraped again


def test_every_outbound_request_is_logged(tmp_path, caplog):
    import logging

    from adscraper.logging_setup import log

    log.propagate = True
    try:
        with caplog.at_level(logging.INFO, logger="adscraper"):
            _run(ScrapeConfig(output=str(tmp_path / "ads.json"), delay=0))
    finally:
        log.propagate = False
    http_lines = [r for r in caplog.records if r.getMessage().startswith("HTTP ")]
    # 2 search pages + 3 details + 1 geo lookup (both ads share a targeting list, so it is cached) + 1 content.js
    assert len(http_lines) == 7
    assert all(hasattr(r, "url") and hasattr(r, "status") for r in http_lines)


def test_since_skips_seen_ads_and_keeps_previous_records(tmp_path):
    prev = tmp_path / "prev.json"
    prev.write_text(json.dumps([{"creative_id": "CR_VIDEO", "marker": "from previous run"}]), encoding="utf-8")
    out = tmp_path / "new.json"

    stats = _run(ScrapeConfig(output=str(out), delay=0, since=str(prev)))

    records = json.loads(out.read_text(encoding="utf-8"))
    ids = [r["creative_id"] for r in records]
    assert ids.count("CR_VIDEO") == 1
    assert records[0]["marker"] == "from previous run"
    assert stats["new"] == 2


def test_since_can_point_at_output_file(tmp_path):
    out = tmp_path / "ads.json"
    _run(ScrapeConfig(output=str(out), delay=0))
    _run(ScrapeConfig(output=str(out), delay=0, since=str(out)))
    ids = [r["creative_id"] for r in json.loads(out.read_text(encoding="utf-8"))]
    assert sorted(ids) == ["CR_BROKEN", "CR_TEXT", "CR_VIDEO"]


def test_topic_all_drops_political_filter():
    assert "12" in build_search_payload(2036, "political")["3"]
    assert "12" not in build_search_payload(2036, "all")["3"]


def test_rpc_call_retries_then_raises_on_rate_limit():
    calls = []

    def always_429(request):
        calls.append(request)
        return httpx.Response(429)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(always_429)) as client:
            await rpc_call(client, "https://example.test/rpc/X", {}, RateLimiter(0), backoff_base=0)

    with pytest.raises(RpcError):
        asyncio.run(go())
    assert len(calls) == 3


def test_rpc_call_treats_captcha_redirect_as_rate_limit():
    responses = iter([
        httpx.Response(302, headers={"location": "https://www.google.com/sorry/index?continue=x"}),
        httpx.Response(200, json={"1": []}),
    ])

    async def go():
        transport = httpx.MockTransport(lambda request: next(responses))
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
            return await rpc_call(client, "https://example.test/rpc/X", {}, RateLimiter(0), backoff_base=0)

    assert asyncio.run(go()) == {"1": []}
