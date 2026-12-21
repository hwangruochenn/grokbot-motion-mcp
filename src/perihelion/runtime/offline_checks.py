"""Offline checks. No model invocation, production writes or implicit external telemetry."""

import json
import math
import subprocess
from collections import Counter
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from threading import Lock
from typing import Literal

from fastapi import HTTPException, Request

from . import analytics, frame_evidence, memory
from . import experiments as exp
from .store import dump

FOCUS = exp.DATA.with_name("focus_dev.jsonl")
MEDIA_LOCK = Lock()


def paired_retrieval(run, votes):
    # One human judgement per pooled clip, shared across the two arms.
    grades = {"full": 2, "partial": 1, "no": 0}
    values = {
        (case["id"], key): grades.get(votes.get(i, {}).get("value"))
        for i, case, key in exp.items(run)
    }

    def gain(scores):
        return sum((2**x - 1) / math.log2(i + 2) for i, x in enumerate(scores))

    rows = []
    for case in run["cases"]:
        cid = case["id"]
        arms = [keys[:3] for keys in case["ranks"]]
        pool = {k: values.get((cid, k)) for keys in arms for k in keys}
        row = {"id": cid, "empty": [not x for x in arms]}
        rows.append(row)
        if not pool or None in pool.values():
            row["status"] = "unknown" if pool else "empty"
            continue
        ideal = gain(sorted(pool.values(), reverse=True)[:3])
        row["status"] = "judged"
        row["arms"] = []
        for keys in arms:
            g = [pool[k] for k in keys]
            row["arms"].append(
                {
                    "hit": int(any(g)),
                    "rr": next((1 / i for i, v in enumerate(g, 1) if v), 0),
                    "ndcg": gain(g) / ideal if ideal else None,
                }
            )
    valid = [r for r in rows if r["status"] == "judged"]
    metrics = {}
    for name in ("hit", "rr", "ndcg"):
        pairs = [tuple(x[name] for x in r["arms"]) for r in valid if r["arms"][0][name] is not None]
        n = len(pairs)
        up = sum(b > a for a, b in pairs)
        down = sum(b < a for a, b in pairs)
        metrics[name] = {
            "n": n,
            "up": up,
            "down": down,
            "tie": n - up - down,
            "means": [round(sum(col) / n, 4) for col in zip(*pairs)] if n else [None, None],
            "delta": round(sum(b - a for a, b in pairs) / n, 4) if n else None,
        }
    return {"cases": rows, "metrics": metrics, "methods": exp.METHODS}


def routing(inputs):
    return memory.focus_signal(inputs["instruction"], bool(inputs["material"]))


def focus_suite(root):
    cases = [
        json.loads(line) for line in FOCUS.read_text(encoding="utf8").splitlines() if line.strip()
    ]
    if len({x["id"] for x in cases}) != len(cases) or not cases:
        raise ValueError("invalid focus dataset")
    # Freeze the specific rule only. Do not mix other targets into this intervention.
    rules = [
        {
            k: r[k]
            for k in (
                "id",
                "version",
                "scope",
                "selector",
                "condition",
                "desired",
                "exception",
                "target",
            )
        }
        | {"routing": r.get("routing", "scope")}
        for r in memory.rules(root.parent)
        if r["status"] == "active" and r["target"] == "focus" and r["scope"] == "global"
    ]
    if len(rules) != 1:
        raise HTTPException(409, "需要恰好一条启用的全局焦点规则，避免混入其他实验变量。")
    rows = []
    for case in cases:
        inp = case["input"]
        reason = routing(inp)
        arms = {}
        for name in ("off", "current", "conditional"):
            result = memory.resolve_context(
                [] if name == "off" else [dict(rules[0], routing=(
                    "material_focus" if name == "conditional" else "scope"))],
                root.name,
                text=inp["narration"] + " " + inp["instruction"],
                signal=reason,
            )
            arms[name] = bool(result["effective"])
        rows.append(
            {
                **case,
                "reason": reason,
                "arms": arms,
                "pass": arms["conditional"] == case["expected"],
            }
        )
    metrics = {}
    for arm in ("off", "current", "conditional"):
        metrics[arm] = {}
        for section in ("read", "ambient", "conflict"):
            group = [r for r in rows if r["slice"] == section]
            metrics[arm][section] = {
                "correct": sum(r["arms"][arm] == r["expected"] for r in group),
                "n": len(group),
            }
    return {"dataset": exp.hash_of(cases), "rules": rules, "rows": rows, "metrics": metrics}


def preview_cases(root):
    with analytics.snapshot(root) as (db, scope):
        requests = {}
        cases = []
        for (raw,) in db.execute(
            "SELECT body FROM v4_log WHERE scope=? AND json_extract(body,'$.type') IN ('dispatched','production_result') ORDER BY seq",
            (scope,),
        ):
            event = json.loads(raw)
            p = event["payload"]
            aid = p.get("attempt_id")
            if event["type"] == "dispatched":
                gid = p["group_id"]
                # Read only the task from the dispatch snapshot, not the latest board.
                snapshot = json.loads(
                    db.execute(
                        "SELECT snapshot FROM v4_log WHERE scope=? AND seq=?", (scope, event["seq"])
                    ).fetchone()[0]
                )
                task = snapshot.get("groups", {}).get(gid, {}).get("task") or {}
                shots = task.get("inputs", {}).get("shots") or []
                duration = shots[-1]["end_ms"] - shots[0]["start_ms"] if shots else None
                requests[aid] = (gid, duration)
            elif p["status"] == "completed" and aid in requests:
                gid, ms = requests[aid]
                cases.append(
                    {
                        "id": aid,
                        "group": gid,
                        "expected_ms": ms,
                        "sha": p.get("preview_artifact_id"),
                    }
                )
    for case in cases:
        case["assets"] = {
            p.stem: frame_evidence.assembly.sha(p) for p in frame_evidence.references(root, case)
        }
    return cases


def scan(root, case):
    row = {**case, "pass": None}
    try:
        video = exp.video_path(root, {"attempt": case["id"], "sha": case["sha"]})
        if video.resolve() != video or video.is_symlink():
            raise HTTPException(409)

        def command(args):
            return subprocess.run(
                [args[0], "-v", "error", "-protocol_whitelist", "file", "-f", "mov", *args[1:]],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=45,
                check=True,
            ).stdout

        streams = json.loads(
            command(
                [
                    "ffprobe",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=duration,width,height,avg_frame_rate",
                    "-of",
                    "json",
                    str(video),
                ]
            )
        )["streams"]
        if not streams:
            return {**row, "pass": False, "issue": "missing_video"}
        stream = streams[0]
        fps = float(Fraction(stream["avg_frame_rate"]))
        duration = round(float(stream["duration"]) * 1000)
        row.update(ms=duration, size=[stream["width"], stream["height"]], fps=fps)
        if not (fps > 0 and duration > 0 and duration <= 600000):
            return {**row, "issue": "unsupported"}
        # Decode at source cadence, downsample luminance for inspection. Never execute scene.js.
        raw = command(
            [
                "ffmpeg",
                "-nostdin",
                "-xerror",
                "-i",
                str(video),
                "-t",
                "600",
                "-map",
                "0:v:0",
                "-vf",
                "fps=4,scale=160:90,format=gray",
                "-f",
                "rawvideo",
                "pipe:1",
            ]
        )
        size = 160 * 90
        n = len(raw) // size
        if not n or len(raw) % size:
            return {**row, "issue": "insufficient_frames"}
        black = []
        run = 0
        for i in range(n):
            frame = raw[i * size : (i + 1) * size]
            run = run + 1 if max(frame) < 20 else 0
            if run == 4:
                black.append((i - 3) * 250)
        row.update(samples=n, dark_ms=black, decoded_ms=n * 250)
        if n <= 480 and case.get("assets"):
            row["evidence"] = frame_evidence.inspect(
                raw, frame_evidence.references(root, case), case["assets"]
            )
        if abs(duration - n * 250) > 500:
            return {**row, "pass": False, "issue": "decoded_duration"}
        if not case["expected_ms"]:
            return {**row, "issue": "no_timeline"}
        row["error_ms"] = duration - case["expected_ms"]
        if abs(row["error_ms"]) > max(50, math.ceil(1000 / fps)):
            return {**row, "pass": False, "issue": "duration"}
        return {**row, "pass": True}
    except HTTPException:
        return {**row, "issue": "missing_or_changed"}
    except subprocess.CalledProcessError as exc:
        return {**row, "issue": "decoder_error", "tool": exc.cmd[0], "code": exc.returncode}
    except (
        OSError,
        subprocess.TimeoutExpired,
        KeyError,
        ValueError,
        ZeroDivisionError,
        OverflowError,
    ) as exc:
        return {**row, "issue": type(exc).__name__}


def media_suite(root):
    if not MEDIA_LOCK.acquire(blocking=False):
        raise HTTPException(409, "已有媒体检查在运行，请稍后再试。")
    try:
        cases = preview_cases(root)
        if not cases:
            raise HTTPException(409, "没有已完成预览")
        rows = [scan(root, x) for x in cases]
        counts = Counter(
            "unknown" if r["pass"] is None else "pass" if r["pass"] else "fail" for r in rows
        )
        return {"dataset": exp.hash_of(cases), "rows": rows, "metrics": dict(counts)}
    finally:
        MEDIA_LOCK.release()


def comparison(previous, data):
    if (
        not previous
        or previous["dataset"] != data["dataset"]
        or previous.get("rules") != data.get("rules")
    ):
        return None
    old = {r["id"]: r["pass"] for r in previous["rows"]}
    return {
        "regressed": [
            r["id"] for r in data["rows"] if old.get(r["id"]) is True and r["pass"] is False
        ],
        "lost": [
            r["id"] for r in data["rows"] if old.get(r["id"]) is not None and r["pass"] is None
        ],
        "fixed": [r["id"] for r in data["rows"] if old.get(r["id"]) is False and r["pass"] is True],
    }


def execute(root, kind):
    key = root.name
    data = focus_suite(root) if kind == "focus" else media_suite(root)
    files = [
        Path(__file__),
        Path(frame_evidence.__file__),
        Path(memory.__file__ if kind == "focus" else exp.__file__),
    ]
    data.update(
        kind=kind,
        job=key,
        at=exp.stamp(),
        code=exp.hash_of([p.read_text(encoding="utf8") for p in files]),
    )
    with closing(exp.database(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS studio_checks(job TEXT,kind TEXT,body TEXT)")
        last = db.execute(
            "SELECT body FROM studio_checks WHERE job=? AND kind=? ORDER BY rowid DESC LIMIT 1",
            (key, kind),
        ).fetchone()
        previous = json.loads(last[0]) if last else None
        data["compare"] = comparison(previous, data)
        data["previous"] = previous["id"] if previous else None
        data["id"] = exp.hash_of(data)
        db.execute("INSERT INTO studio_checks VALUES(?,?,?)", (key, kind, dump(data)))
    return data


def install(app, host, guard):
    base = "/v4/jobs/{key}/checks"

    def auth(key, request):
        guard(request)
        return analytics.project(host.owner(request), key)

    @app.post(base)
    def run(key: str, kind: Literal["focus", "media"], request: Request):
        root = auth(key, request)
        return execute(root, kind)

    @app.get(base)
    def history(key: str, request: Request):
        root = auth(key, request)
        if not (root.parent / "experiments/studio.sqlite3").is_file():
            return []
        with closing(exp.database(root)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='studio_checks'").fetchone():
                return []
            return [
                json.loads(raw)
                for (raw,) in db.execute(
                    "SELECT body FROM studio_checks WHERE job=? ORDER BY rowid DESC LIMIT 20",
                    (key,),
                )
            ]
