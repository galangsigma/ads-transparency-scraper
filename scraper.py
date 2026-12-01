#!/usr/bin/env python3
"""Backwards-compatible entry point. Prefer `adscraper` or `python -m adscraper`."""

from adscraper.cli import main

if __name__ == "__main__":
    main()
