"""Command-line interface."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from . import __version__
from .bigquery import run_bigquery
from .constants import DETAIL_WORKERS, REGION_CODES, TOPICS
from .logging_setup import log, setup_logging
from .pipeline import ScrapeConfig, run
from .rpc import RpcError


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="adscraper",
        description="Scrape ads from the Google Ads Transparency Center and fetch YouTube transcripts.",
    )
    p.add_argument("--region", default="AU", type=str.upper, choices=sorted(REGION_CODES),
                   help="Country code (default: AU)")
    p.add_argument("--topic", default="political", choices=TOPICS,
                   help="'political' = verified election ads only, 'all' = no topic filter")
    p.add_argument("--days", type=int, default=33, help="Look-back window on last_shown (default: 33)")
    p.add_argument("--output", default="ads.json", help="Output JSON file (default: ads.json)")
    p.add_argument("--delay", type=float, default=0.5, help="Delay between requests in seconds (default: 0.5)")
    p.add_argument("--since", default=None,
                   help="Previous output file; its ads are skipped and carried into the new output")
    p.add_argument("--browser", default="none", choices=["none", "playwright"],
                   help="Kept for interface compatibility; no browser is launched, all calls are plain HTTP")
    p.add_argument("--limit", type=int, default=None, help="Stop after enumerating this many ads")
    p.add_argument("--no-transcripts", dest="transcripts", action="store_false",
                   help="Skip YouTube transcript fetching")
    p.add_argument("--workers", type=int, default=DETAIL_WORKERS,
                   help=f"Ads processed concurrently; --delay still paces each host (default: {DETAIL_WORKERS})")
    p.add_argument("--transcript-delay", type=float, default=1.0,
                   help="Minimum gap between transcript fetches, to avoid YouTube IP blocks (default: 1.0)")
    p.add_argument("--source", default="rpc", choices=["rpc", "bigquery"],
                   help="'rpc' = live Transparency Center API (default), 'bigquery' = Google's public "
                        "political-ads dataset (no CAPTCHA, no video IDs/transcripts)")
    p.add_argument("--bq-project", default=os.environ.get("GOOGLE_CLOUD_PROJECT"),
                   help="Google Cloud project billed for the BigQuery query (default: $GOOGLE_CLOUD_PROJECT)")
    p.add_argument("--bq-max-gb", type=float, default=5.0,
                   help="Refuse BigQuery queries that would scan more than this many GB (default: 5)")
    p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    setup_logging(args.log_level)
    config = ScrapeConfig(
        region=args.region,
        topic=args.topic,
        days=args.days,
        output=args.output,
        delay=args.delay,
        since=args.since,
        transcripts=args.transcripts,
        limit=args.limit,
        workers=args.workers,
        transcript_delay=args.transcript_delay,
    )
    if args.source == "bigquery":
        if args.topic != "political":
            sys.exit("error: the BigQuery dataset only contains political ads (--topic political)")
        if not args.bq_project:
            sys.exit("error: --source bigquery needs --bq-project or $GOOGLE_CLOUD_PROJECT")
        run_bigquery(config, args.bq_project, args.bq_max_gb)
        return
    try:
        asyncio.run(run(config))
    except RpcError as exc:
        # Enumeration itself could not proceed (per-ad failures never get here).
        # The previous output file is left untouched.
        log.error("Run aborted: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
