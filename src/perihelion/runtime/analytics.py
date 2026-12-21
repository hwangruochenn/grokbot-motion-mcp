"""Owner-scoped read-only projections of runtime events. No provider calls."""

import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from statistics import median

from fastapi import HTTPException, Request

from .store import dump
from .timeline import replay


def project(owner, key):
    root = owner / key
    if (
        not re.fullmatch("[a-f0-9]{32}", key)
        or root.resolve() != root
        or not (root / "brief.json").is_file()
        or (root / "brief.json").is_symlink()
        or not (root / "runtime.sqlite3").is_file()
        or (root / "runtime.sqlite3").is_symlink()
    ):
        raise HTTPException(404, "项目不可用")
    return root


@contextmanager
def snapshot(root):
    with closing(
        sqlite3.connect((root / "runtime.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=2)
    ) as c:
        c.execute("BEGIN")
        scope = "v4:" + dump([root.name, root.name])
        if not c.execute("SELECT 1 FROM v4_state WHERE scope=?", (scope,)).fetchone():
            raise HTTPException(404, "缺少项目快照")
        yield c, scope


def stats(samples):
    return {
        "n": len(samples),
        "p50": median(samples) if samples else None,
        "p95": sorted(samples)[math.ceil(len(samples) * 0.95) - 1] if samples else None,
    }


def inspect(root):
    with snapshot(root) as (c, scope):
        view = replay(c, scope)
        tables = {x[0] for x in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        memory = Counter()
        if "v41_memory_context" in tables:
            for (raw,) in c.execute("SELECT body FROM v41_memory_context WHERE scope=?", (scope,)):
                for ctx in json.loads(raw).values():
                    memory["contexts"] += 1
                    for field in ("effective", "conflicts", "skipped"):
                        memory[field] += len(ctx[field])
        search = Counter()
        for (raw,) in c.execute(
            "SELECT body FROM v4_log WHERE scope=? AND json_extract(body,'$.type')='retrieval'",
            (scope,),
        ):
            p = json.loads(raw)["payload"]
            search["queries"] += 1
            search["with_candidates"] += bool(p.get("candidates"))
            clip = p.get("clip_search")
            if clip:
                search["clip_observed"] += 1
                search["clip_hits"] += bool(clip.get("clip_hits"))
                search["clip_errors"] += bool(clip.get("clip_error"))
        last = c.execute(
            "SELECT seq,json_extract(body,'$.at') FROM v4_log WHERE scope=? ORDER BY seq DESC LIMIT 1",
            (scope,),
        ).fetchone()
    durations, issues, stages = [], [], list(view["other"])
    for row in view["attempts"]:
        stages.extend(row["stages"])
        if row["status"] == "completed" and row["elapsed_ms"] is not None:
            durations.append(row["elapsed_ms"])
        if row["status"] in ("blocked", "failed", "late", "unresolved"):
            issues.append(
                {
                    "group": row["group_id"],
                    "at": row["at"],
                    "status": row["status"],
                    "reason": row["reason"] or row["status"],
                    "attempt": row["attempt_id"],
                    "diagnosis": row.get("diagnosis", {}).get("title"),
                }
            )
    detail = [
        {
            "stage": x["stage"],
            "phase": x["phase"],
            "ms": x.get("elapsed_ms"),
            "receipt": bool(x.get("receipt")),
        }
        for x in stages
    ]
    return {
        "key": root.name,
        "title": json.loads((root / "brief.json").read_bytes()).get("text", "")[:42],
        "state": view["state"],
        "version": view["version"],
        "obs_seq": view["obs_seq"],
        "last": last[1] if last else None,
        "summary": view["summary"],
        "durations": durations,
        "memory": dict(memory),
        "search": dict(search),
        "stages": detail,
        "issues": issues,
    }


def aggregate(rows):
    counts, search, memory, reviews = Counter(), Counter(), Counter(), Counter()
    phases = defaultdict(list)
    errors = Counter()
    for row in rows:
        counts.update(
            {k: v for k, v in row["summary"].items() if k != "median_ms" and type(v) is int}
        )
        reviews.update(row["summary"]["reviews"])
        memory.update(row["memory"])
        search.update(row["search"])
        errors.update(x["reason"] for x in row["issues"] if x["status"] in ("blocked", "failed"))
        for phase in row["stages"]:
            phases[phase["stage"]].append(phase)
    stages = {
        k: dict(
            total=len(v),
            failed=sum(x["phase"] == "failed" for x in v),
            receipts=sum(x["receipt"] for x in v),
            **stats([x["ms"] for x in v if x["phase"] == "ended" and x["ms"] is not None]),
        )
        for k, v in phases.items()
    }
    return {
        "metrics": dict(counts),
        "reviews": dict(reviews),
        "memory": dict(memory),
        "search": dict(search),
        "failures": dict(errors.most_common()),
        "stages": stages,
        "elapsed": stats([v for row in rows for v in row["durations"]]),
    }


def overview(owner, key, all_projects=False):
    root = project(owner, key)
    rows, missing = [], 0
    paths = [p.parent for p in owner.glob("*/runtime.sqlite3")] if all_projects else [root]
    for path in paths:
        if not re.fullmatch("[a-f0-9]{32}", path.name):
            continue
        try:
            rows.append(inspect(project(owner, path.name)))
        except (HTTPException, sqlite3.Error, OSError, KeyError, ValueError, TypeError, IndexError):
            missing += 1
    rows.sort(key=lambda x: x["last"] or "", reverse=True)
    return dict(
        **aggregate(rows),
        missing=missing,
        projects=[
            {k: v for k, v in row.items() if k not in ("durations", "stages")} for row in rows
        ],
    )


def install(app, host, guard):
    @app.get("/v4/jobs/{key}/analytics")
    def analytics(key: str, request: Request, all_projects: bool = False):
        guard(request)
        return overview(host.owner(request), key, all_projects)
