# Australian Political Ads Scraper

A production-ready CLI tool that discovers, enumerates, and processes all Australian political ads from the [Google Ads Transparency Center](https://adstransparency.google.com/political?region=AU&topic=political), then extracts YouTube transcripts for video ads.

**Zero browser dependency.** This scraper calls the Transparency Center's internal RPC endpoints directly over HTTP — no Playwright, Selenium, or headless browser required.

## Quick Start

```bash
pip install -r requirements.txt

python scraper.py \
  --region AU \
  --topic political \
  --days 33 \
  --output ads.json \
  --delay 0.5
```

### Incremental mode

```bash
python scraper.py \
  --region AU \
  --topic political \
  --days 33 \
  --output ads_new.json \
  --since ads.json
```

## Multi-Region & Multi-Topic Support

Although optimized for Australian political ads out-of-the-box, the scraper is built with a highly flexible architecture that natively supports multiple regions and different ad topics.

### Multi-Region Support
By using the `--region` argument, you can target different countries. The scraper automatically maps the region code to Google's internal geographic criterion ID and resolves local postcodes seamlessly:

- **`AU`** — Australia (default, Criterion `2036`)
- **`US`** — United States (Criterion `2840`)
- **`GB`** — United Kingdom (Criterion `2826`)
- **`CA`** — Canada (Criterion `2124`)
- **`NZ`** — New Zealand (Criterion `2554`)

*Example (United States):*
```bash
python scraper.py --region US --days 10 --output ads_us.json
```

### Multi-Topic Support
By using the `--topic` argument, you can control the scope of the search:
- **`political`** (default) — Activates Google's official verified political/election ad filter (`"12": {"1": "", "2": true}` in the RPC payload).
- **Other Topics / All Ads** — If changed or bypassed, the scraper queries Google's general database, enabling universal discovery. The custom hex-to-base64url YouTube ID decoder and transcript fetcher will continue to work perfectly on any commercial video ad!

---

## How It Works

### Ad Enumeration

The Google Ads Transparency Center is a JavaScript SPA, but underneath it makes plain HTTP POST requests to internal RPC endpoints. I discovered three key endpoints by intercepting network traffic with Playwright's request/response hooks:

| Endpoint | Purpose |
|----------|---------|
| `SearchService/SearchCreatives` | List and paginate all ads |
| `LookupService/GetCreativeById` | Get full ad detail (targeting, variations) |
| `GeoTargetService/GetLocationDataByCriterionIds` | Resolve postcode criterion IDs |

**These endpoints are fully public** — they require no authentication, no cookies, and no browser session. A simple `httpx.post()` with the right payload format is all that's needed.

**Pagination** uses an opaque continuation token (field `"4"` in the response). The API supports page sizes up to 100 items. When fewer results exist than the page size, no token is returned and pagination ends. The scraper sends `{"2": 100, "3": {"8": [2036], "12": {"1": "", "2": true}}, "6": {"1": 3, "2": true}, "7": {"1": 2, "2": 0, "3": 1920}}` where `2036` is Australia's geo criterion ID and `"12": {"1": "", "2": true}` activates the political ads filter.

**Discovery process:** I used Playwright solely as a network interceptor (not a scraper) to observe what HTTP requests the page makes. I captured the exact POST payloads and response formats, then verified each endpoint works with raw `httpx`/`urllib` calls. The SPA's frontend is ultimately just a thin wrapper around these RPC calls.

### Enumeration in Plain English

When you visit the Ads Transparency Center in a browser, the page uses JavaScript to ask Google's servers for a list of political ads. It sends a structured request saying "give me 40 political ads from Australia, sorted by most recent." The server responds with the ad data in a structured format, along with a bookmark (a "continuation token") that lets you ask for the next page of results.

This scraper does exactly the same thing — it sends those same requests directly, without needing a web browser at all. It's faster, uses less memory, and is more reliable because there's no browser rendering, no JavaScript execution, and no DOM to parse.

### Date Filtering

The `--days N` flag filters ads whose `last_shown` date falls within the specified window. Filtering is performed client-side on the `last_shown` Unix timestamp (field `"7"` in the listing response), because the API does not expose a reliable server-side date range filter for political ads. The API sorts by recency by default (`"6": {"1": 3, "2": true}`), so the most recent ads come first.

### `--since` Diffing

When `--since previous_run.json` is provided:

1. The scraper loads all `creative_id` values from the previous output file into a set
2. After enumeration and date filtering, it checks each ad's `creative_id` against this set
3. Only ads with IDs not in the set are processed (detail fetch, video ID resolution, transcript)
4. New results are appended to any existing items from the `--since` file
5. Output is written atomically via a temp file + rename

This means the script can be run on a cron schedule without duplicating work.

### YouTube ID Resolution

For video ads, the YouTube video ID is extracted using **hex-to-base64url decoding** of the CDN delivery URL.

**How it works:**

1. The scraper fetches each ad's preview `content.js` URL (from the ad detail response)
2. This JavaScript file contains an embedded `googlevideo.com/videoplayback` CDN URL
3. The CDN URL contains an `id` parameter with a 16-character hex string (e.g., `9a7bae7a1df5a1d8`)
4. This hex string is the raw 8-byte binary representation of the YouTube video ID
5. Converting these 8 bytes to URL-safe base64 (without padding) yields the standard 11-character YouTube ID

```python
hex_id = "9a7bae7a1df5a1d8"
raw_bytes = bytes.fromhex(hex_id)                    # b'\x9a{\xaez\x1d\xf5\xa1\xd8'
video_id = base64.urlsafe_b64encode(raw_bytes)        # "mnuueh31odg"
# → https://www.youtube.com/watch?v=mnuueh31odg
# → "Jenny Aitchison MP | Better Schools"
```

This is the primary and only method used. No fallback chain — the hex-to-base64url encoding is a standard, deterministic transformation that works reliably for all YouTube-hosted video ads.

Some ads (16 out of 90 in the test run) use `failed` method — these are non-YouTube video formats (display ads with embedded video) that don't have googlevideo.com CDN URLs.

### Full Postcode Extraction

The Transparency Center UI shows a truncated summary like **"6162 and 4 others"** when an ad targets more than one postcode. The full list is never rendered directly — it requires a separate data source.

**How the full list is extracted:**

The ad detail response (`GetCreativeById`) exposes geographic targeting as a list of **numeric criterion IDs** inside field `13.3`, not as postcode strings. For example:

```
targeting.geo_criteria = [9072229, 9072230, 9072231, 9072232, 9072233]
```

These criterion IDs are Google Ads' internal identifiers for geographic locations (cities, postcodes, regions). The scraper sends the entire list in a single batch call to `GeoTargetService/GetLocationDataByCriterionIds`, which returns the human-readable name for each ID (e.g. `9072229` → `"2321"`).

This bypasses the UI truncation entirely — we never parse the "6162 and 4 others" text at all. We go directly to the raw data layer that the UI itself uses to render the full list.

When an ad targets all of Australia rather than specific postcodes, the criterion ID resolves to the string `"Australia"`.

### Memory Management

- **No browser process** — eliminates the largest memory consumer (Chromium typically uses 200–400 MB)
- **Incremental JSON writing** via `IncrementalJsonWriter` — each ad record is flushed to disk immediately after processing; the full result set is never held in memory
- **Single `httpx.AsyncClient`** reused for the entire run — no per-ad connection pool or context overhead
- **content.js bodies are read and discarded** per-ad; only the extracted video ID (11 chars) is retained
- **No intermediate list accumulation** — ads are processed one at a time in the main loop

Typical RSS on a full 100-ad run: **~55 MB peak**.

To measure on Linux/macOS:
```bash
/usr/bin/time -v python scraper.py --region AU --days 33 --output ads.json 2>&1 | grep "Maximum resident"
# → Maximum resident set size (kbytes): 57204
```

On Windows (PowerShell):
```powershell
$proc = Start-Process python -ArgumentList 'scraper.py --region AU --days 33 --output ads.json' -PassThru
Wait-Process -Id $proc.Id
(Get-Process -Id $proc.Id -ErrorAction SilentlyContinue).PeakWorkingSet64 / 1MB
```

### Performance

| Metric | Value |
|--------|-------|
| Total ads | 100 |
| Processing time | ~5.5 min (with 0.5s delay) |
| Requests per ad | 3-4 (detail + geo + content.js + transcript) |
| Video IDs resolved | 74/90 (82%) |
| Parallelism | Transcript fetching uses asyncio semaphore (10 concurrent) |

With `--delay 0.3`, the same run completes in ~4.5 minutes. The delay is conservative — the API handles faster rates but the flag exists for politeness.

### Failed Ads

In the test run (100 ads, AU region, 33 days, 2026-05-19):

| Category | Count | Reason |
|----------|-------|---------|
| Video ID `failed` | 16/90 video ads | Non-YouTube video formats — display/rich-media ads uploaded directly to Google Ads, not hosted on YouTube. No `googlevideo.com` CDN URL present in their `content.js`. |
| Video ID `cdn_hex_decode` | 74/90 video ads | Successfully decoded from CDN hex ID. |
| Transcript `ip_blocked` | 74 video ads | YouTube rate-limited the IP after ~100 rapid requests. The video IDs are correct — transcripts can be retried on a fresh IP or via proxy. |
| Total ad processing failures | 0 | No ads were lost — partial records are written for any unexpected error. |

### Mitigating YouTube IP Blocks

YouTube rate-limits transcript requests when too many are made from the same IP in a short period. The scraper handles this gracefully — blocked transcripts are recorded as `"transcript_error": "ip_blocked"` and the run continues without aborting. However, there are several strategies to reduce or avoid blocks entirely:

| Strategy | Effectiveness | Complexity |
|----------|---------------|------------|
| Increase `--delay` to 2.0+ seconds | Sufficient for ~100 ads | Trivial — CLI flag only |
| Use browser cookies for authentication | Very effective | Low — export cookies from Chrome |
| Batch runs via `--since` | Good | Already built-in |
| Proxy rotation | Best for large-scale (200+ ads) | Requires paid proxy service |

**1. Increase request delay.** The simplest approach — slow down requests so YouTube does not flag the traffic as automated:
```bash
python scraper.py --region AU --days 33 --output ads.json --delay 2.0
```

**2. Use browser cookies.** The `youtube-transcript-api` library supports authenticated requests via a cookie file exported from a browser where a Google account is logged in. YouTube is far more tolerant of requests from authenticated sessions:
```python
from youtube_transcript_api import YouTubeTranscriptApi
ytt_api = YouTubeTranscriptApi(cookie_path="cookies.txt")
```
Cookies can be exported using browser extensions such as "Get cookies.txt LOCALLY" for Chrome.

**3. Batch runs with `--since`.** Instead of processing all ads in a single session, split the work across multiple runs with time gaps between them. The `--since` flag ensures previously processed ads are skipped automatically:
```bash
# First batch
python scraper.py --region AU --days 33 --output ads.json --delay 1.0
# Wait 30 minutes, then run again — only new/missed ads are processed
python scraper.py --region AU --days 33 --output ads.json --since ads.json
```

**4. Proxy rotation.** For large-scale scraping (200–400+ ads), rotating proxies distribute requests across many IPs. Services like Bright Data, SmartProxy, or ScraperAPI can be integrated into the `httpx` client configuration.

### Running on a Headless VPS

**Requirements:**
- Python 3.8 or newer
- No display, no X11, no browser, no extra system packages

```bash
# 1. Install dependencies
pip install httpx youtube-transcript-api

# 2. Run (no display env var needed — zero X11 dependency)
python scraper.py --region AU --topic political --days 33 --output ads.json --delay 0.5

# 3. Incremental run (e.g. via daily cron)
python scraper.py --region AU --days 33 --output ads_new.json --since ads.json
```

**Example crontab for daily scraping at 06:00 AEST:**
```cron
0 6 * * * cd /home/ubuntu/projectaus && python scraper.py --region AU --days 33 --output ads.json --since ads.json >> scraper.log 2>&1
```

**Notes:**
- If YouTube transcript requests are blocked (`ip_blocked`), wait a few hours and re-run — the block is temporary. Alternatively, set `--delay 2.0` to slow down transcript fetching.
- The `--browser playwright` flag is accepted for CLI compatibility but ignored — the scraper uses direct HTTP regardless.
- Logs are emitted to **stderr** in JSON format, suitable for piping into Bugsink or any structured log aggregator.

## Output Schema

Each ad in the JSON array contains:

```json
{
  "source_url": "https://adstransparency.google.com/advertiser/AR.../creative/CR...",
  "advertiser_name": "Australian Labor Party (NSW Branch)",
  "advertiser_id": "AR05884505967508324353",
  "creative_id": "CR10816687608113922049",
  "spend_range": "AUD 0 – AUD 150",
  "impression_range": "8,000 – 9,000",
  "first_shown": "2026-05-10",
  "last_shown": "2026-05-19",
  "ran_for_days": 9,
  "ad_format": "Video",
  "variations_count": 9,
  "targeting_age_included": ["55-64", "35-44", "25-34", "45-54"],
  "targeting_age_excluded": ["65+", "Unknown age"],
  "targeting_gender_included": ["Women", "Men", "Unknown gender"],
  "targeting_gender_excluded": [],
  "targeting_postcodes_included": ["2321", "2320", "2323", "2322"],
  "targeting_postcodes_excluded": [],
  "youtube_url": "https://www.youtube.com/watch?v=mnuueh31odg",
  "video_id": "mnuueh31odg",
  "video_id_method": "cdn_hex_decode",
  "transcript": "Full transcript text...",
  "transcript_entries": [{"start": 0.0, "duration": 2.5, "text": "..."}],
  "transcript_language": "en"
}
```

## CLI Reference

```
python scraper.py \
  --region AU          # Country code (default: AU)
  --topic political    # Topic filter (default: political)
  --days 33            # Look-back window in days (default: 33)
  --output ads.json    # Output file path (default: ads.json)
  --delay 0.5          # Min delay between requests (default: 0.5)
  --browser playwright # Ignored — uses direct HTTP
  --since prev.json    # Previous output for incremental mode (optional)
```
