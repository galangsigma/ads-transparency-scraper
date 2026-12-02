"""Alternative source: Google's public political-ads dataset on BigQuery.

`bigquery-public-data.google_political_ads.creative_stats` is published by
Google from the same Transparency Center data, refreshed daily. It needs no
scraping and is never CAPTCHA-blocked, but it has no YouTube video IDs (so no
transcripts) and no ad variation counts. Records are mapped onto the same
output schema as the RPC scraper.

Requires the optional dependency: pip install "adscraper[bigquery]"
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from . import youtube
from .logging_setup import log
from .output import IncrementalJsonWriter, load_previous
from .parsing import compute_ran_for_days, source_url

TABLE = "bigquery-public-data.google_political_ads.creative_stats"
# Spend ranges are published per currency; regions without their own column use USD.
CURRENCY = {"AU": "aud", "NZ": "nzd", "GB": "gbp"}
AGE_LABELS = {"≥65": "65+"}
GENDER_LABELS = {"Male": "Men", "Female": "Women"}
AD_FORMATS = {"TEXT": "Text", "IMAGE": "Image", "VIDEO": "Video"}


def build_query(region: str, limit: int | None) -> str:
    cur = CURRENCY.get(region, "usd")
    sql = f"""
SELECT ad_id, advertiser_id, advertiser_name, ad_type, impressions,
       first_served_timestamp, last_served_timestamp,
       age_targeting, gender_targeting, geo_targeting_included, geo_targeting_excluded,
       spend_range_min_{cur} AS spend_min, spend_range_max_{cur} AS spend_max
FROM `{TABLE}`
WHERE regions = @region AND last_served_timestamp >= @cutoff
ORDER BY last_served_timestamp DESC"""
    return sql + (f"\nLIMIT {int(limit)}" if limit else "")


def _list(value: str | None) -> list[str]:
    if not value or value == "None":
        return []
    return [v.strip() for v in value.split(", ") if v.strip()]


def parse_geo(value: str | None) -> list[str]:
    """'2606,Australian Capital Territory,Australia, Western Australia,Australia'
    -> ['2606', 'Western Australia'].

    Entries are separated by ', ' and each entry is 'name,parent,...,country'.
    Only the name is kept, matching what the RPC geo lookup returns; a bare
    country means no geographic restriction and is dropped.
    """
    names = []
    for entry in _list(value):
        parts = [p.strip() for p in entry.split(",") if p.strip()]
        if len(parts) > 1:
            names.append(parts[0])
    return names


def format_impressions(value: str | None) -> str | None:
    if not value:
        return None
    low, sep, high = value.partition("-")
    if sep and low.isdigit() and high.isdigit():
        return f"{int(low):,} – {int(high):,}"
    return value


def row_to_record(row: dict, region: str) -> dict:
    first = row["first_served_timestamp"]
    last = row["last_served_timestamp"]
    first_shown = first.strftime("%Y-%m-%d") if first else None
    last_shown = last.strftime("%Y-%m-%d") if last else None
    currency = CURRENCY.get(region, "usd").upper()
    spend = None
    if row.get("spend_min") is not None and row.get("spend_max") is not None:
        spend = f"{currency} {row['spend_min']} – {currency} {row['spend_max']}"
    return {
        "source_url": source_url(row["advertiser_id"], row["ad_id"]),
        "advertiser_name": row["advertiser_name"],
        "advertiser_id": row["advertiser_id"],
        "creative_id": row["ad_id"],
        "spend_range": spend,
        "impression_range": format_impressions(row.get("impressions")),
        "first_shown": first_shown,
        "last_shown": last_shown,
        "ran_for_days": compute_ran_for_days(first_shown, last_shown),
        "ad_format": AD_FORMATS.get(row.get("ad_type"), row.get("ad_type")),
        "variations_count": None,  # not in the dataset
        "targeting_age_included": [AGE_LABELS.get(a, a) for a in _list(row.get("age_targeting"))],
        "targeting_age_excluded": [],
        "targeting_gender_included": [GENDER_LABELS.get(g, g) for g in _list(row.get("gender_targeting"))],
        "targeting_gender_excluded": [],
        "targeting_postcodes_included": parse_geo(row.get("geo_targeting_included")),
        "targeting_postcodes_excluded": parse_geo(row.get("geo_targeting_excluded")),
        "youtube_url": None,
        "video_id": None,
        "video_id_method": "not_in_bigquery" if row.get("ad_type") == "VIDEO" else "not_video",
        **youtube.EMPTY_TRANSCRIPT,
        "data_source": "bigquery",
    }


def query_rows(project: str, sql: str, region: str, cutoff: datetime, max_gb: float):
    """Run the query; returns (iterable of row dicts, bytes scanned)."""
    try:
        from google.cloud import bigquery
    except ImportError as exc:
        raise SystemExit('BigQuery source needs: pip install "adscraper[bigquery]"') from exc
    client = bigquery.Client(project=project)
    job = client.query(sql, job_config=bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("region", "STRING", region),
            bigquery.ScalarQueryParameter("cutoff", "TIMESTAMP", cutoff),
        ],
        # Hard cap on scanned bytes, so a mistake can never run up a bill.
        maximum_bytes_billed=int(max_gb * 1024**3),
    ))
    rows = [dict(r.items()) for r in job.result()]
    return rows, job.total_bytes_processed or 0


def run_bigquery(config, project: str, max_gb: float = 5.0) -> dict:
    """Write the ads last shown within `config.days` from BigQuery to `config.output`."""
    started = time.monotonic()
    previous = [item for item in load_previous(config.since) if "error" not in item]
    seen_ids = {item["creative_id"] for item in previous if "creative_id" in item}
    cutoff = datetime.now(timezone.utc) - timedelta(days=config.days)

    rows, scanned = query_rows(project, build_query(config.region, config.limit), config.region,
                               cutoff, max_gb)
    stats = {"in_window": len(rows), "new": 0}
    with IncrementalJsonWriter(config.output) as writer:
        for item in previous:
            writer.write_item(item)
        for row in rows:
            if row["ad_id"] in seen_ids:
                continue
            writer.write_item(row_to_record(row, config.region))
            stats["new"] += 1

    stats["gb_scanned"] = round(scanned / 1024**3, 2)
    stats["seconds"] = round(time.monotonic() - started, 1)
    log.info("Done (BigQuery): %s -> %s", stats, config.output)
    return stats
