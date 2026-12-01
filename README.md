# adscraper — Google Ads Transparency Center scraper

[![CI](../../actions/workflows/ci.yml/badge.svg)](../../actions/workflows/ci.yml)

A Python CLI that collects political ads from the [Google Ads Transparency Center](https://adstransparency.google.com/political?region=AU&topic=political) (spend, impressions, age/gender/postcode targeting) and recovers the YouTube video and transcript behind each video ad.

It needs **no headless browser**: the Transparency Center is a single-page app that talks to JSON RPC endpoints, and this tool calls those endpoints directly over HTTP with `httpx`.

```bash
pip install -e .
adscraper --region AU --days 33 --output ads.json
```

## Highlights

- **API reverse engineering.** I found the three RPC endpoints the SPA uses by watching its network traffic, then rebuilt the request payloads by hand.
- **Full postcode lists.** The UI shows "6162 and 4 others". The scraper resolves the underlying geo criterion IDs in a single batch call, so you get every targeted postcode.
- **Video ID recovery.** Each video ad's preview script contains a `googlevideo.com` CDN URL with a 16-character hex `id`. That hex string is the raw 8 bytes of the YouTube ID, and URL-safe base64 turns it back into the 11-character ID.
- **Async pipeline.** Ad details are fetched one after another, respecting `--delay`. Transcripts are fetched concurrently in worker threads, at most 10 at a time.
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
| `SearchService/SearchCreatives` | List ads. Pages are linked by a continuation token in field `"4"`, up to 100 items per page. |
| `LookupService/GetCreativeById` | Full detail for one ad: dates, spend, impressions, targeting, variations. |
| `GeoTargetService/GetLocationDataByCriterionIds` | Resolve geo criterion IDs (e.g. `9072229`) to names (e.g. `"2321"`). |

The search payload filters on region (`"3"."8"`, a Google geo criterion ID) and, for `--topic political`, on Google's verified election-ads flag (`"3"."12"`). The API has no reliable server-side date filter for political ads, so `--days` is applied client-side on each ad's `last_shown` timestamp.

## Usage

```
adscraper [--region {AU,CA,GB,ID,NZ,US}] [--topic {political,all}] [--days N]
          [--output FILE] [--delay SECONDS] [--since FILE] [--limit N]
          [--no-transcripts] [--log-level LEVEL]
```

| Flag | Default | Description |
|---|---|---|
| `--region` | `AU` | Country to search |
| `--topic` | `political` | `political` = verified election ads only; `all` = no topic filter |
| `--days` | `33` | Keep ads whose `last_shown` is within this many days |
| `--output` | `ads.json` | Output JSON array |
| `--delay` | `0.5` | Pause before each request, in seconds |
| `--since` | – | Previous output; already-seen ads are skipped and carried over (may equal `--output`) |
| `--limit` | – | Stop enumerating after N ads (handy for quick checks) |
| `--no-transcripts` | – | Skip YouTube transcript fetching |

`python -m adscraper` and `python scraper.py` work as well.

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

## Results (AU political ads, 33-day window, May 2026)

| Metric | Value |
|---|---|
| Ads collected | 100 (89 video, 9 text, 2 image) |
| Processing failures | 0 |
| YouTube IDs recovered | 75 / 89 video ads (84%) |
| Not recoverable | 14, uploaded directly to Google Ads rather than YouTube |
| Run time | about 5.5 min with `--delay 0.5` |
| Peak memory | about 55 MB |

**Known limitation:** YouTube rate-limits transcript requests per IP. In that run every transcript request came back `ip_blocked`. The video IDs are correct, and a later `--since` run, or a larger `--delay`, picks the transcripts up.

## Project structure

```
adscraper/
  constants.py   endpoints, region codes, code tables
  rpc.py         POST helper with retry/backoff
  parsing.py     pure functions: raw RPC response -> output fields
  youtube.py     video ID recovery + transcripts
  output.py      streaming JSON writer, --since loader
  pipeline.py    orchestration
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
