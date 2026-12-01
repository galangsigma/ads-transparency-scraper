"""Pure functions that turn raw RPC responses into the output schema."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .constants import AGE_BRACKETS, GENDER_MAP
from .logging_setup import log


def parse_timestamp(ts_obj: dict) -> str | None:
    """Convert an API timestamp {"1": "<unix_seconds>", "2": <nanos>} to YYYY-MM-DD."""
    seconds = (ts_obj or {}).get("1")
    if not seconds:
        return None
    return datetime.fromtimestamp(int(seconds), tz=timezone.utc).strftime("%Y-%m-%d")


def filter_by_date(ads: list[dict], days: int, now: datetime | None = None) -> list[dict]:
    """Keep ads whose last_shown timestamp (listing field "7") is within the window.

    The API sorts by recency but has no reliable server-side date filter for
    political ads, so filtering happens client-side.
    """
    now = now or datetime.now(timezone.utc)
    cutoff_ts = (now - timedelta(days=days)).timestamp()
    filtered = [ad for ad in ads if int(ad.get("7", {}).get("1", 0)) >= cutoff_ts]
    log.info("Date filter: %d/%d ads within %d-day window", len(filtered), len(ads), days)
    return filtered


def parse_spend_range(detail: dict) -> str:
    """Build a "CUR low – CUR high" spend range from detail fields 11 and 12."""
    low = detail.get("11", {}).get("1", [])
    high = detail.get("12", {}).get("1", [])
    currency = next((e.get("1") for e in low + high if e.get("1")), "")

    def _fmt(entries: list[dict]) -> str:
        amount = entries[0].get("2", "0") if entries else "0"
        return f"{currency} {amount}".strip()

    return f"{_fmt(low)} – {_fmt(high)}"


def parse_impression_range(detail: dict) -> str:
    low = int(detail.get("9", 0))
    high = int(detail.get("10", 0))
    return f"{low:,} – {high:,}"


def _labels(entries: list[dict], table: dict) -> list[str]:
    return [table.get(e.get("1"), f"unknown_{e.get('1')}") for e in entries]


def parse_targeting(detail: dict) -> tuple[dict, list, list]:
    """Extract age/gender targeting (field 13) and the raw geo criterion IDs.

    Returns (targeting_fields, included_geo_ids, excluded_geo_ids). Geo IDs
    need a separate RPC call to become postcodes.
    """
    targeting = detail.get("13", {})
    age = targeting.get("1", {})
    gender = targeting.get("2", {})
    geo = targeting.get("3", {})
    fields = {
        "targeting_age_included": _labels(age.get("1", []), AGE_BRACKETS),
        "targeting_age_excluded": _labels(age.get("2", []), AGE_BRACKETS),
        "targeting_gender_included": _labels(gender.get("1", []), GENDER_MAP),
        "targeting_gender_excluded": _labels(gender.get("2", []), GENDER_MAP),
        "targeting_postcodes_included": [],
        "targeting_postcodes_excluded": [],
    }
    return fields, geo.get("1", []), geo.get("2", [])


def compute_ran_for_days(first_shown: str | None, last_shown: str | None) -> int | None:
    if not first_shown or not last_shown:
        return None
    try:
        d1 = datetime.strptime(first_shown, "%Y-%m-%d")
        d2 = datetime.strptime(last_shown, "%Y-%m-%d")
    except ValueError:
        return None
    return max((d2 - d1).days, 1)


def source_url(advertiser_id: str, creative_id: str) -> str:
    return f"https://adstransparency.google.com/advertiser/{advertiser_id}/creative/{creative_id}"
