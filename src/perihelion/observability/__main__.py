import argparse
import json
import sqlite3
import time
from pathlib import Path

from . import Ledger
from .evaluation import replay


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=Path, default=Path("data/studio_jobs"))
    parser.add_argument("--db", type=Path, default=Path("data/observability.db"))
    parser.add_argument("--answers", type=Path)
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    ledger = Ledger(args.db)
    if args.answers:
        print(json.dumps(replay(args.answers, args.db.parent / "m9"), indent=2))
    if not args.jobs.is_dir():
        parser.error("jobs directory missing")
    while True:
        count = 0
        failures = 0
        for path in args.jobs.glob("*/job.json"):
            try:
                count += ledger.ingest(path)
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                failures += 1
                print(path.parent.name, type(exc).__name__)
        print(
            {
                "new": count,
                "failed": failures,
                "total": ledger.rows("SELECT count(*) n FROM events")[0]["n"],
            },
            flush=True,
        )
        if not args.watch:
            return int(bool(failures))
        time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
