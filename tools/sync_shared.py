#!/usr/bin/env python3
"""Copy the shared code/data into android/ before a buildozer run.

buildozer supports a single ``source.dir``, so the shared Python package and
the definitions JSON are staged next to ``android/main.py``:

    shared/python/obd_shared/**  ->  android/obd_shared/**
    shared/definitions/*.json    ->  android/obd_shared/data/*.json

The destination is git-ignored (it is a build artifact). Run automatically by
``android/build.sh``; invoke manually with:

    python3 tools/sync_shared.py [--check]
"""

from __future__ import annotations

import argparse
import filecmp
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC_PKG = REPO / "shared" / "python" / "obd_shared"
SRC_DEFS = REPO / "shared" / "definitions"
DST_PKG = REPO / "android" / "obd_shared"


def sync(check: bool = False) -> int:
    if not SRC_PKG.is_dir():
        print(f"missing {SRC_PKG}", file=sys.stderr)
        return 1

    problems = []

    # 1) python package files
    for src in sorted(SRC_PKG.rglob("*.py")):
        rel = src.relative_to(SRC_PKG)
        dst = DST_PKG / rel
        if check:
            if not dst.is_file() or not filecmp.cmp(src, dst, shallow=False):
                problems.append(str(rel))
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # 2) definitions JSON -> package data dir
    data_dir = DST_PKG / "data"
    for src in sorted(SRC_DEFS.glob("*.json")):
        dst = data_dir / src.name
        if check:
            if not dst.is_file() or not filecmp.cmp(src, dst, shallow=False):
                problems.append(f"data/{src.name}")
            continue
        data_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    if check:
        if problems:
            print("stale files (run tools/sync_shared.py):")
            for p in problems:
                print(f"  {p}")
            return 2
        print("android/obd_shared is up to date")
        return 0

    n_py = len(list((DST_PKG).rglob("*.py")))
    n_json = len(list(data_dir.glob("*.json"))) if data_dir.is_dir() else 0
    print(f"synced {n_py} python files + {n_json} json files -> {DST_PKG}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="verify the staged copy is fresh instead of writing")
    args = parser.parse_args()
    raise SystemExit(sync(check=args.check))


if __name__ == "__main__":
    main()
