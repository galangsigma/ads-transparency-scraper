import json
from datetime import datetime, timezone

import pytest

from adscraper import bigquery, cli
from adscraper.cli import main


@pytest.fixture(autouse=True)
def no_global_logging(monkeypatch):
    # main() configures the shared "adscraper" logger; keep that out of other tests.
    monkeypatch.setattr(cli, "setup_logging", lambda level: None)

ROW = {
    "ad_id": "CR1", "advertiser_id": "AR1", "advertiser_name": "David Smith", "ad_type": "VIDEO",
    "impressions": "10000-15000",
    "first_served_timestamp": datetime(2026, 11, 7, 13, tzinfo=timezone.utc),
    "last_served_timestamp": datetime(2026, 12, 2, 8, tzinfo=timezone.utc),
    "age_targeting": "18-24, 25-34, ≥65",
    "gender_targeting": "Male, Female, Unknown gender",
    "geo_targeting_included": "2606,Australian Capital Territory,Australia, 2611,Australia",
    "geo_targeting_excluded": "Western Australia,Australia",
    "spend_min": 300, "spend_max": 450,
}


def test_row_maps_onto_the_rpc_schema():
    rec = bigquery.row_to_record(ROW, "AU")
    assert rec["source_url"] == "https://adstransparency.google.com/advertiser/AR1/creative/CR1"
    assert rec["spend_range"] == "AUD 300 – AUD 450"
    assert rec["impression_range"] == "10,000 – 15,000"
    assert (rec["first_shown"], rec["last_shown"], rec["ran_for_days"]) == ("2026-11-07", "2026-12-02", 25)
    assert rec["ad_format"] == "Video"
    assert rec["targeting_age_included"] == ["18-24", "25-34", "65+"]
    assert rec["targeting_gender_included"] == ["Men", "Women", "Unknown gender"]
    assert rec["targeting_postcodes_included"] == ["2606", "2611"]
    assert rec["targeting_postcodes_excluded"] == ["Western Australia"]
    assert rec["video_id"] is None and rec["video_id_method"] == "not_in_bigquery"
    assert rec["data_source"] == "bigquery"


@pytest.mark.parametrize("value, expected", [
    ("None", []), (None, []), ("Australia", []), ("Western Australia,Australia", ["Western Australia"]),
])
def test_parse_geo(value, expected):
    assert bigquery.parse_geo(value) == expected


def test_query_uses_region_currency_and_limit():
    sql = bigquery.build_query("AU", 10)
    assert "spend_range_min_aud" in sql and "@region" in sql and "@cutoff" in sql
    assert sql.rstrip().endswith("LIMIT 10")
    assert "spend_range_min_usd" in bigquery.build_query("US", None)


def test_cli_bigquery_run_with_since(tmp_path, monkeypatch):
    calls = {}

    def fake_query(project, sql, region, cutoff, max_gb):
        calls.update(project=project, region=region, max_gb=max_gb)
        return [ROW, {**ROW, "ad_id": "CR2", "ad_type": "TEXT"}], 2.5 * 1024**3

    monkeypatch.setattr(bigquery, "query_rows", fake_query)
    previous = tmp_path / "prev.json"
    previous.write_text(json.dumps([{"creative_id": "CR1", "advertiser_name": "kept"}]), encoding="utf-8")
    out = tmp_path / "ads.json"
    main(["--source", "bigquery", "--bq-project", "my-proj", "--output", str(out), "--since", str(previous)])

    records = json.loads(out.read_text(encoding="utf-8"))
    assert [r["creative_id"] for r in records] == ["CR1", "CR2"]
    assert records[0]["advertiser_name"] == "kept"  # carried over, not re-fetched
    assert calls == {"project": "my-proj", "region": "AU", "max_gb": 5.0}


def test_cli_bigquery_requires_project(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    with pytest.raises(SystemExit):
        main(["--source", "bigquery", "--bq-project", ""])
