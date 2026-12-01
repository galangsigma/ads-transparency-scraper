from datetime import datetime, timezone

from adscraper.parsing import (
    compute_ran_for_days,
    filter_by_date,
    parse_impression_range,
    parse_spend_range,
    parse_targeting,
    parse_timestamp,
)


def test_parse_timestamp():
    assert parse_timestamp({"1": "1747612800"}) == "2025-05-19"
    assert parse_timestamp({}) is None
    assert parse_timestamp(None) is None


def test_filter_by_date_keeps_recent_ads_only():
    now = datetime(2026, 5, 19, tzinfo=timezone.utc)
    recent = {"2": "CR1", "7": {"1": str(int(now.timestamp()) - 86400)}}
    old = {"2": "CR2", "7": {"1": str(int(now.timestamp()) - 40 * 86400)}}
    missing = {"2": "CR3"}
    assert filter_by_date([recent, old, missing], days=33, now=now) == [recent]


def test_parse_spend_range_uses_currency_from_either_bound():
    detail = {"11": {"1": []}, "12": {"1": [{"1": "AUD", "2": "150"}]}}
    assert parse_spend_range(detail) == "AUD 0 – AUD 150"
    assert parse_spend_range({}) == "0 – 0"


def test_parse_impression_range():
    assert parse_impression_range({"9": "8000", "10": "9000"}) == "8,000 – 9,000"


def test_parse_targeting():
    detail = {
        "13": {
            "1": {"1": [{"1": 2}, {"1": 3}], "2": [{"1": 6}, {"1": 99}]},
            "2": {"1": [{"1": 1}, {"1": 2}]},
            "3": {"1": ["9072229", "9072230"], "2": ["9072231"]},
        }
    }
    fields, included, excluded = parse_targeting(detail)
    assert fields["targeting_age_included"] == ["25-34", "35-44"]
    assert fields["targeting_age_excluded"] == ["65+", "unknown_99"]
    assert fields["targeting_gender_included"] == ["Men", "Women"]
    assert fields["targeting_gender_excluded"] == []
    assert included == ["9072229", "9072230"]
    assert excluded == ["9072231"]


def test_compute_ran_for_days():
    assert compute_ran_for_days("2026-05-10", "2026-05-19") == 9
    assert compute_ran_for_days("2026-05-19", "2026-05-19") == 1
    assert compute_ran_for_days(None, "2026-05-19") is None
    assert compute_ran_for_days("bad", "2026-05-19") is None
