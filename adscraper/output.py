"""Incremental JSON output and loading of previous runs."""

from __future__ import annotations

import json
import os

from .logging_setup import log


class IncrementalJsonWriter:
    """Stream items into a JSON array file one at a time.

    Writes to `<path>.tmp` and only replaces `path` on a clean close, so an
    interrupted run never clobbers the previous output.
    """

    def __init__(self, path: str):
        self.path = path
        self.tmp_path = path + ".tmp"
        self.count = 0
        self._file = open(self.tmp_path, "w", encoding="utf-8")
        self._file.write("[\n")

    def write_item(self, item: dict) -> None:
        if self.count:
            self._file.write(",\n")
        json.dump(item, self._file, ensure_ascii=False, indent=2)
        self._file.flush()
        self.count += 1

    def close(self, commit: bool = True) -> None:
        self._file.write("\n]\n")
        self._file.close()
        if commit:
            os.replace(self.tmp_path, self.path)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close(commit=exc_type is None)


def load_previous(path: str | None) -> list[dict]:
    """Load the records of a previous run (for --since). Missing file -> []."""
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            items = json.load(f)
    except json.JSONDecodeError as exc:
        log.error("Could not parse --since file %s: %s", path, exc)
        return []
    log.info("Loaded %d records from %s", len(items), path)
    return items
