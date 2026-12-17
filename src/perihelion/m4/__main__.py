"""Run or replay M4 ranking experiments from a query, project or frozen report."""

import argparse
import json
import sqlite3
from pathlib import Path

import httpx

from perihelion.card_retrieval import open_retriever
from perihelion.projects.workflow import ProjectStore
from perihelion.rerank_pilot import write_json

from .pool import Options, Query, Snapshot, prepare
from .rank import METHODS, compare, rank


def _snapshots(args):
    if args.replay:
        report = json.loads(args.replay.read_text(encoding="utf-8-sig"))
        for case in report["cases"]:
            yield Snapshot.model_validate(case["snapshot"])
        return
    if args.project:
        _, run = ProjectStore(args.project).load_intent()
        queries = [Query.from_segment(segment) for segment in run.segments]
    else:
        raw = json.loads(args.query.read_text(encoding="utf-8-sig"))
        queries = [Query.model_validate(q) for q in (raw if isinstance(raw, list) else [raw])]
    options = (
        Options.model_validate(json.loads(args.options.read_text(encoding="utf-8-sig")))
        if args.options
        else Options()
    )
    retriever = open_retriever(index_path=args.index_path)
    for query in queries:
        yield prepare(query, retriever, options)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--query", type=Path, help="Query JSON object or array")
    inputs.add_argument("--project", type=Path, help="M1 project with saved M2.4 intent")
    inputs.add_argument("--replay", type=Path, help="Reuse a previous report's exact input pool")
    parser.add_argument("--index-path", type=Path)
    parser.add_argument("--options", type=Path, help="Options JSON, e.g. RRF weights and budget")
    parser.add_argument("--method", choices=[*METHODS, "compare"], default="baseline")
    parser.add_argument("--final-k", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.replay and (args.index_path or args.options):
        parser.error("replay uses frozen retrieval options")
    if args.final_k < 1 or args.output.suffix.lower() != ".json":
        parser.error("use positive --final-k and a .json output")
    if args.output.exists():
        parser.error("choose a new output path to preserve previous results")
    fallback = False
    cases = []
    try:
        for n, snapshot in enumerate(_snapshots(args), 1):
            if args.method == "compare":
                results = compare(snapshot, final_k=args.final_k)
            else:
                results = [rank(snapshot, args.method, final_k=args.final_k)]
            cases.append(
                {
                    "snapshot": snapshot.model_dump(mode="json"),
                    "results": [r.model_dump(mode="json") for r in results],
                }
            )
            write_json(args.output, {"final_k": args.final_k, "cases": cases})
            for result in results:
                fallback |= result.status == "fallback"
                print(
                    n,
                    result.method,
                    result.status,
                    result.top,
                    result.elapsed_ms,
                    "ms",
                    result.error or "",
                    flush=True,
                )
        if not cases:
            parser.error("no queries")
    except httpx.HTTPError as exc:
        parser.error(f"embedding request failed: {type(exc).__name__}")
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if fallback:
        parser.exit(2, "Report contains fallback results. Exclude them from model comparisons.\n")


if __name__ == "__main__":
    main()
