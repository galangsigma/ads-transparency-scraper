# adscraper — Google Ads Transparency Center scraper

[![CI](../../actions/workflows/ci.yml/badge.svg)](../../actions/workflows/ci.yml)

A Python CLI that collects political ads from the [Google Ads Transparency Center](https://adstransparency.google.com/political?region=AU&topic=political) (spend, impressions, age/gender/postcode targeting) and recovers the YouTube video and transcript behind each video ad.

It needs **no headless browser**: the Transparency Center is a single-page app that talks to JSON RPC endpoints, and this tool calls those endpoints directly over HTTP with `httpx`.

```bash
pip install -e .
adscraper --region AU --days 33 --output ads.json

# Or from Google's public BigQuery dataset: no scraping, no CAPTCHA, no transcripts
pip install -e ".[bigquery]"
adscraper --source bigquery --bq-project YOUR_GCP_PROJECT --days 33 --output ads.json
```

## Highlights

- **Two data sources, one output format.** `--source rpc` (default) calls the live site and recovers YouTube videos and transcripts. `--source bigquery` reads Google's official public dataset instead, so it always works even when the site answers with a CAPTCHA. See [Choosing a source](#choosing-a-source).
- **API reverse engineering.** I found the three RPC endpoints the SPA uses by watching its network traffic, then rebuilt the request payloads by hand.
- **Full postcode lists.** The UI shows "6162 and 4 others". The scraper resolves the underlying geo criterion IDs in a single batch call, so you get every targeted postcode.
- **Video ID recovery.** Each video ad's preview script contains a `googlevideo.com` CDN URL with a 16-character hex `id`. That hex string is the raw 8 bytes of the YouTube ID, and URL-safe base64 turns it back into the 11-character ID.
- **Concurrent but polite.** A pool of `--workers` processes ads in parallel, while one rate limiter per host keeps requests to each host at least `--delay` apart. A 429 or CAPTCHA redirect slows the whole host down, not just one worker. Transcripts run in the background with their own, slower limiter.
- **Incremental runs.** `--since previous.json` skips ads that were already scraped, carries their records into the new output, and retries ads that failed last time.
- **Crash-safe output.** Records are streamed to `<output>.tmp` and atomically renamed only when the run finishes cleanly.
- **Structured JSON logs** on stderr, ready for any log aggregator.
- **Tested offline.** Unit tests plus end-to-end tests against a mocked API (`httpx.MockTransport`) run in CI.

## How it works

```mermaid
flowchart LR
    A[SearchCreatives<br/>paginate listing] --> B[Filter by last_shown<br/>skip --since IDs]
    B --> C[GetCreativeById<br/>spend, impressions, targeting]
    C --> D[GetLocationDataByCriterionIds<br/>geo IDs to postcodes]
    C --> E[content.js<br/>hex id to YouTube ID]
    E --> F[youtube-transcript-api<br/>concurrent]
    D --> G[(ads.json)]
    F --> G
```

| Endpoint | Purpose |
|---|---|
| `SearchService/SearchCreatives` | List ads, up to 100 per page, newest `last_shown` first. |
| `LookupService/GetCreativeById` | Full detail for one ad: dates, spend, impressions, targeting, variations. |
| `GeoTargetService/GetLocationDataByCriterionIds` | Resolve geo criterion IDs (e.g. `9072229`) to names (e.g. `"2321"`). |

### Enumeration and pagination

The search payload filters on region (`"3"."8"`, a Google geo criterion ID) and, for `--topic political`, on Google's verified election-ads flag (`"3"."12"`). Field `"6"` asks for results sorted by recency.

Each response looks like `{"1": [ads...], "2": "<cursor>", "3": "<total matches>"}`. The cursor comes back in field **`"2"`** and is sent back in request field **`"4"`** to get the next page. Field `"3"` is the total number of matching ads across *all time* (about 60,000 for AU political ads), so the scraper must never page to the end.

The API has no reliable server-side date filter for political ads, but results are sorted by `last_shown`, newest first (I checked this on every page of the live runs below). So the scraper:

1. keeps requesting pages while the last ad on the page is still inside the `--days` window, and
2. stops at the first page that reaches past the window, then applies the exact `last_shown >= now - days` filter client-side.

`last_shown` is used rather than `first_shown` because an ad that started earlier but was still shown during the window was active in it.

**In plain English:** the Transparency Center website is a shop window, and behind it is a stockroom clerk who hands over ads 100 at a time, newest first, each time with a numbered ticket for "the next 100". The scraper skips the window and talks to the clerk directly. It keeps handing the ticket back until the ads it receives are older than the period you asked about, then stops, because everything after that is older still.

## Usage

```
adscraper [--source {rpc,bigquery}] [--region {AU,CA,GB,ID,NZ,US}] [--topic {political,all}]
          [--days N] [--output FILE] [--delay SECONDS] [--since FILE] [--limit N]
          [--workers N] [--transcript-delay SECONDS] [--no-transcripts]
          [--bq-project PROJECT] [--bq-max-gb GB] [--log-level LEVEL]
```

| Flag | Default | Description |
|---|---|---|
| `--region` | `AU` | Country to search |
| `--topic` | `political` | `political` = verified election ads only; `all` = no topic filter |
| `--days` | `33` | Keep ads whose `last_shown` is within this many days |
| `--output` | `ads.json` | Output JSON array |
| `--delay` | `0.5` | Pause before each request, in seconds |
| `--since` | – | Previous output; already-seen ads are skipped and carried over (may equal `--output`) |
| `--browser` | `none` | Accepted for interface compatibility (`playwright`); no browser is ever launched |
| `--limit` | – | Stop enumerating after N ads (handy for quick checks) |
| `--no-transcripts` | – | Skip YouTube transcript fetching |
| `--workers` | `4` | Ads processed concurrently (`--delay` still paces each host) |
| `--transcript-delay` | `1.0` | Minimum gap between YouTube transcript requests |
| `--source` | `rpc` | `rpc` = live site; `bigquery` = Google's public dataset (political ads only) |
| `--bq-project` | `$GOOGLE_CLOUD_PROJECT` | Google Cloud project that runs the BigQuery query |
| `--bq-max-gb` | `5` | Refuse a BigQuery query that would scan more than this; one run scans about 2.3 GB |

`python -m adscraper` and `python scraper.py` work as well.

### Choosing a source

| | `--source rpc` | `--source bigquery` |
|---|---|---|
| Data | live, from the Transparency Center itself | Google's public dataset [`bigquery-public-data.google_political_ads`](https://console.cloud.google.com/marketplace/product/google/political-ads), refreshed daily |
| Ads covered | political or all topics | political only |
| YouTube video ID and transcript | yes | no (not in the dataset) |
| Variations count, excluded age/gender | yes | no |
| Postcodes, age, gender, spend, impressions | yes | yes |
| Can be CAPTCHA-blocked | yes, for large windows | no |
| Needs | nothing | a Google Cloud project (the queries fit in the free 1 TB/month tier) |

Both write the same JSON fields, so downstream code does not care which one ran; BigQuery records also carry `"data_source": "bigquery"`. A practical pattern is BigQuery for the full list and coverage numbers, and `rpc` with `--since` for the video ads whose transcripts you need.

Authenticate once with `gcloud auth application-default login`.

### How `--since` works

1. Read the previous file and keep every complete record. A file cut off mid-write by a killed run is fine: records up to the damage are kept, and the rest are scraped again.
2. Drop records that have an `error` field, so those ads are retried.
3. The remaining `creative_id`s are the "seen" set. Ads in the window whose `creative_id` is in that set are skipped.
4. The new output is **previous records + newly scraped ads**, whether `--output` is the same file or a different one. It is written to `<output>.tmp` and renamed only when the run completes, so re-running at any time is safe.

Daily incremental run (cron):

```cron
0 6 * * * cd /opt/adscraper && .venv/bin/adscraper --since ads.json --output ads.json >> scraper.log 2>&1
```

## Output

A JSON array with one object per ad. See [`examples/sample_output.json`](examples/sample_output.json) for real records.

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
  "targeting_age_included": ["25-34", "35-44", "45-54", "55-64"],
  "targeting_age_excluded": ["65+", "Unknown age"],
  "targeting_gender_included": ["Women", "Men", "Unknown gender"],
  "targeting_gender_excluded": [],
  "targeting_postcodes_included": ["2320", "2321", "2322", "2323"],
  "targeting_postcodes_excluded": [],
  "youtube_url": "https://www.youtube.com/watch?v=mnuueh31odg",
  "video_id": "mnuueh31odg",
  "video_id_method": "cdn_hex_decode",
  "transcript": "Full transcript text...",
  "transcript_entries": [{"start": 0.0, "duration": 2.5, "text": "..."}],
  "transcript_language": "en"
}
```

`video_id_method` is one of `cdn_hex_decode`, `failed` (the ad's video is not hosted on YouTube), `no_variations`, `no_preview_url` or `not_video`. If transcript fetching fails, the record gets a `transcript_error` field such as `ip_blocked` or `transcripts_disabled`. If processing an ad fails entirely, the record holds an `error` field instead of being dropped.

## Results

**BigQuery source, live run on 2 Dec 2026** (AU, political, `--days 33`):

| Metric | Value |
|---|---|
| Ads in window | 7,489 (7,161 video, 304 text, 24 image), all unique |
| With postcode/region targeting | 7,399 |
| With age targeting | 6,037 |
| Run time | 22.7 s |
| Peak memory | 94.5 MB (working set, Windows) |
| Data scanned | 2.32 GB, within BigQuery's free tier |

The window covered the end of the Victorian state election campaign: the top advertisers were the Australian Labor Party (Victorian Branch) with 5,171 ads, the Liberal Party (Victorian Division) with 1,013 and the Victorian Greens with 477.

**RPC enumeration, live run on 1 Dec 2026** (AU, political, `--delay 0.5`):

| `--days` | Pages fetched | Ads in window | Duplicates | Sorted newest-first | Time |
|---|---|---|---|---|---|
| 3 | 3 | 248 | 0 | yes | 3 s |
| 7 | 36 | 3,523 | 0 | yes | 32 s |

AU political ad volume was very high at that time, more than ten times the May 2026 level. After about 40 pages in quick succession, Google started redirecting requests to its CAPTCHA page, and a day later it still answered the very first request with a CAPTCHA. The scraper treats that like a 429: it backs off, and if the block persists it fails clearly instead of returning an empty result. It never tries to solve or get around the CAPTCHA. That is why the BigQuery source exists: for large windows it gives the same ads from Google's official dataset.

**Full pipeline, May 2026** (first page of 100 ads, from an earlier version):

| Metric | Value |
|---|---|
| Ads processed | 100 (89 video, 9 text, 2 image), 0 failures |
| YouTube IDs recovered | 75 / 89 video ads (84%) |
| Not recoverable | 14, uploaded directly to Google Ads rather than YouTube |
| Run time | about 5.5 min with `--delay 0.5` (about 3–4 requests per ad) |
| Peak memory | about 55 MB RSS |

That version fetched ad details one at a time, about 3.3 s per ad. The current pipeline overlaps the detail, geo and `content.js` requests of several ads (`--workers`), so the time per ad drops while each host still sees at most one request per `--delay`.

### Failed ads

- **No YouTube ID (14/89):** the ad's video is uploaded directly to Google Ads, so its `content.js` has no `googlevideo.com` URL. The record keeps `video_id_method: "failed"`.
- **Transcripts `ip_blocked`:** YouTube rate-limits transcript requests per IP. In the May run every transcript request was blocked. The IDs are correct, and the transcripts are picked up by a later run from a different IP or with a larger `--delay`.
- **Anything else** (HTTP error, malformed response) is written as a record with an `error` field, never dropped silently, and retried on the next `--since` run.

### Memory

There is no browser process. A single `httpx.AsyncClient` is reused for every request. Records are streamed to disk one at a time and never held as a full list. Each `content.js` body is discarded once its video ID is extracted. Only the lightweight listing entries for the current window stay in memory.

Measure with `/usr/bin/time -v adscraper ... 2>&1 | grep "Maximum resident"`.

### Logging

Every outbound request (Ads Transparency RPC, `content.js`, and the YouTube transcript calls made through a hooked `requests.Session`) is logged to stderr as a JSON line with `timestamp`, `url` and `status`, ready for Bugsink or any log aggregator.

### Running on a headless VPS

Python 3.10+ and `pip install .`. That's all: no browser, no display, no X11, no system packages.

## Project structure

```
adscraper/
  constants.py   endpoints, region codes, code tables
  rpc.py         POST helper with retry/backoff and CAPTCHA detection
  ratelimit.py   per-host request pacing with shared back-off
  parsing.py     pure functions: raw RPC response -> output fields
  youtube.py     video ID recovery + transcripts
  output.py      streaming JSON writer, --since loader
  pipeline.py    orchestration of the RPC source (worker pool)
  bigquery.py    BigQuery source mapped onto the same output fields
  logging_setup.py  JSON logs, one line per outbound request
  cli.py         argument parsing
tests/           unit tests + end-to-end tests against a mocked API
```

## Development

```bash
python -m venv .venv
.venv/Scripts/activate        # Windows; use `source .venv/bin/activate` elsewhere
pip install -e ".[dev]"
pytest
ruff check .
```

## Roadmap

- [ ] Indonesian political ads (`--region ID`) with Indonesian transcripts
- [ ] Classify each ad's topic and claims from its transcript with an LLM
- [ ] Load results into SQLite/DuckDB and add a dashboard (spend per advertiser, targeting by age and region)

## Disclaimer

This is a research and learning project. It uses undocumented endpoints of a public transparency site, which may change without notice. Keep request rates low, respect Google's and YouTube's terms of service, and use the data responsibly.

## License

Code: [MIT](LICENSE). The ad data belongs to Google and the advertisers; it is published by Google as public transparency information.
