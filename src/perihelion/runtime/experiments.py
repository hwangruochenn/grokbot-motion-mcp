"""Frozen, blind, local evaluations. No production writes or model calls."""

import json
import re
import secrets
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from . import analytics, assembly, clip_search, taste
from .store import digest, dump, uid

DATA = Path(__file__).resolve().parents[3] / "docs/studio-v4.1/eval_cases.jsonl"
METHODS = ["口播原文", "口播＋制作要求"]


def stamp():
    return datetime.now(UTC).isoformat()


def hash_of(value):
    return digest(dump(value).encode())


def video_path(root, entry):
    aid = entry["attempt"]
    p = root / aid / "media/preview.mp4"
    if (
        not re.fullmatch("[0-9a-f]{32}", aid)
        or p.resolve() != p
        or not p.is_file()
        or assembly.sha(p) != entry["sha"]
    ):
        raise HTTPException(409, "预览已改变或缺失，无法按冻结版本评审")
    return p


def pairs(root):
    shots, outputs = {}, defaultdict(list)
    with analytics.snapshot(root) as (c, scope):
        for (raw,) in c.execute(
            "SELECT body FROM v4_log WHERE scope=? AND "
            "json_extract(body,'$.type') IN ('dispatched','production_result') ORDER BY seq",
            (scope,),
        ):
            event = json.loads(raw)
            p = event["payload"]
            aid = p["attempt_id"]
            if event["type"] == "dispatched":
                shots[aid] = p["group_id"]
            elif p["status"] == "completed" and aid in shots:
                outputs[shots[aid]].append({"attempt": aid, "sha": p["preview_artifact_id"]})
    cases = []
    for group, versions in outputs.items():
        if len(versions) < 2:
            continue
        pair = [versions[0], versions[-1]]
        issue = None
        if pair[0]["sha"] == pair[1]["sha"]:
            issue = "首尾画面文件相同"
        else:
            for entry in pair:
                try:
                    video_path(root, entry)
                except (HTTPException, OSError):
                    issue = "预览缺失或内容变化"
        cases.append({"id": group, "versions": pair, "issue": issue})
    return cases


def retrieval(owner):
    cases = [
        json.loads(line) for line in DATA.read_text(encoding="utf8").splitlines() if line.strip()
    ]
    selections = taste.records(owner)
    outputs = []
    for enriched in (False, True):
        segments = []
        for case in cases:
            data = case["input"]
            text = data["narration"] + (" " + data["instruction"] if enriched else "")
            segments.append({"segment_id": case["id"], "text": text, "frame": {}})
        hits, _ = clip_search.search(selections, segments, limit=3, cfg=None)
        outputs.append(hits)
    result = []
    for case in cases:
        cid = case["id"]
        candidates = {}
        ranks = []
        for variant in outputs:
            keys = []
            for clip in variant.get(cid, []):
                key = clip["clip_id"]
                candidates[key] = {
                    "note": clip.get("note", ""),
                    "facets": clip.get("facets", []),
                    "span": [clip["start"], clip["end"]],
                    "source": clip["source"],
                }
                keys.append(key)
            ranks.append(keys)
        result.append(
            {
                "id": cid,
                "input": case["input"],
                "rubric": case["rubric"],
                "ranks": ranks,
                "candidates": candidates,
            }
        )
    return result, hash_of(selections)


def database(root):
    directory = root.parent / "experiments"
    directory.mkdir(exist_ok=True)
    if directory.resolve() != directory or (directory / "studio.sqlite3").is_symlink():
        raise HTTPException(409, "实验目录不可用")
    db = sqlite3.connect(directory / "studio.sqlite3", timeout=5)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS experiments(id TEXT PRIMARY KEY,job TEXT,kind TEXT,body TEXT);
    CREATE TABLE IF NOT EXISTS votes(experiment TEXT,item TEXT,version INTEGER,body TEXT,
        PRIMARY KEY(experiment,item,version));
    """)
    return db


def launch(root, kind):
    library = None
    if kind == "video":
        cases = pairs(root)
        if not cases:
            raise HTTPException(409, "当前项目还没有同组的多版完成记录")
    else:
        cases, library = retrieval(root.parent)
    fingerprint = hash_of(
        [
            (Path(__file__).parent / name).read_text(encoding="utf8")
            for name in ("experiments.py", "clip_search.py", "learning.py", "taste.py")
        ]
    )
    spec = {
        "job": root.name,
        "kind": kind,
        "code": fingerprint,
        "library": library,
        "dataset": hash_of(cases),
        "policy": "first-last.v1" if kind == "video" else "local-top3.v1",
    }
    eid = hash_of(spec)
    rng = secrets.SystemRandom()
    for case in cases:
        order = [0, 1] if kind == "video" else sorted(case["candidates"])
        rng.shuffle(order)
        case["order"] = order
    frozen = {"id": eid, "created": stamp(), "spec": spec, "cases": cases}
    with closing(database(root)) as c, c:
        c.execute(
            "INSERT OR IGNORE INTO experiments VALUES(?,?,?,?)",
            (eid, root.name, kind, dump(frozen)),
        )
    return eid


def load(c, root, eid):
    row = c.execute(
        "SELECT body FROM experiments WHERE id=? AND job=?", (eid, root.name)
    ).fetchone()
    if not row:
        raise HTTPException(404, "找不到本期实验")
    run = json.loads(row[0])
    votes = {
        key: json.loads(raw)
        for key, raw in c.execute(
            "SELECT item,body FROM votes WHERE experiment=? ORDER BY rowid", (eid,)
        )
    }
    return run, votes


def items(run):
    for n, case in enumerate(run["cases"]):
        if case.get("issue"):
            continue
        if run["spec"]["kind"] == "video":
            yield str(n), case, None
        else:
            for i, key in enumerate(case["order"]):
                yield f"{n}-{i}", case, key


class Vote(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    item: str = Field(pattern=r"^[0-9]+(-[0-9]+)?$")
    version: int = Field(ge=0)
    value: Literal["left", "right", "tie", "unknown", "full", "partial", "no", "undo"]
    note: str = Field(default="", max_length=600)


def vote(root, eid, cmd):
    with closing(database(root)) as c, c:
        c.execute("BEGIN IMMEDIATE")
        run, votes = load(c, root, eid)
        old = votes.get(cmd.item, {})
        valid = (
            {"left", "right", "tie"}
            if run["spec"]["kind"] == "video"
            else {"full", "partial", "no"}
        )
        if cmd.item not in {x[0] for x in items(run)} or cmd.value not in valid | {
            "unknown",
            "undo",
        }:
            raise HTTPException(422, "评价与实验不匹配")
        if cmd.version != old.get("version", 0) or (
            cmd.value == "undo" and old.get("value", "undo") == "undo"
        ):
            raise HTTPException(409, "评分已更新，请重新打开实验")
        body = dict(
            cmd.model_dump(), at=stamp(), version=cmd.version + 1, id=uid(), previous=old.get("id")
        )
        c.execute("INSERT INTO votes VALUES(?,?,?,?)", (eid, cmd.item, body["version"], dump(body)))


def score(run, votes):
    decisions = {
        (case["id"], key): votes.get(item, {}).get("value") for item, case, key in items(run)
    }
    if run["spec"]["kind"] == "video":
        counts = Counter()
        for case in run["cases"]:
            value = decisions.get((case["id"], None))
            if value in ("left", "right"):
                value = ["first", "last"][case["order"][int(value == "right")]]
            counts[
                "excluded"
                if case["issue"]
                else value
                if value in ("first", "last", "tie", "unknown")
                else "pending"
            ] += 1
        return dict(counts)
    rows = []
    for i, name in enumerate(METHODS):
        for k in (1, 3):
            counts = Counter()
            for case in run["cases"]:
                chosen = case["ranks"][i][:k]
                seen = [decisions.get((case["id"], x)) for x in chosen]
                if not chosen:
                    label = "empty"
                elif "full" in seen or "partial" in seen:
                    label = "hit"
                elif all(v == "no" for v in seen):
                    label = "miss"
                else:
                    label = "unknown"
                counts[label] += 1
            rows.append(dict(method=name, k=k, total=len(run["cases"]), **counts))
    return rows


def public(run, votes):
    from .offline_checks import paired_retrieval
    video = run["spec"]["kind"] == "video"
    tasks = []
    for item, case, key in items(run):
        row = {"item": item, "case": case["id"], "vote": votes.get(item, {})}
        if not video:
            row.update(input=case["input"], rubric=case["rubric"], clip=case["candidates"][key])
        tasks.append(row)
    completed = sum(t["vote"].get("value", "undo") != "undo" for t in tasks)
    return {
        "id": run["id"],
        "created": run["created"],
        "kind": run["spec"]["kind"],
        "tasks": tasks,
        "completed": completed,
        "cases": len(run["cases"]),
        "excluded": [
            {"case": x["id"], "issue": x["issue"]} for x in run["cases"] if x.get("issue")
        ],
        "empty": [x["id"] for x in run["cases"] if not x["order"]],
        "results": score(run, votes) if completed == len(tasks) else None,
        "paired": paired_retrieval(run, votes) if not video and completed == len(tasks) else None,
    }


def install(app, host, guard):
    base = "/v4/jobs/{key}/experiments"

    def authorized(request, key):
        guard(request)
        return analytics.project(host.owner(request), key)

    @app.post("/v4/jobs/{key}/policy-eval")
    def policy_eval(key: str, request: Request):
        from . import policy_eval as suite

        root = authorized(request, key)
        rows = suite.run()
        code = hash_of(
            [
                (Path(__file__).parent / n).read_text(encoding="utf8")
                for n in ("policy_eval.py", "work_queue.py", "memory.py", "repair.py")
            ]
        )
        result = {
            "id": uid(),
            "at": stamp(),
            "code": code,
            "rows": rows,
            "passed": sum(x["passed"] for x in rows),
        }
        with closing(database(root)) as c, c:
            c.execute("CREATE TABLE IF NOT EXISTS policy_runs(job TEXT,body TEXT)")
            last = c.execute(
                "SELECT body FROM policy_runs WHERE job=? ORDER BY rowid DESC LIMIT 1", (key,)
            ).fetchone()
            c.execute("INSERT INTO policy_runs VALUES(?,?)", (key, dump(result)))
        return dict(result, previous=json.loads(last[0]) if last else None)

    @app.get(base)
    def listing(key: str, request: Request):
        root = authorized(request, key)
        if not (root.parent / "experiments/studio.sqlite3").is_file():
            return []
        with closing(database(root)) as c:
            return [
                {"id": eid, "kind": kind, "created": created}
                for eid, kind, created in c.execute(
                    "SELECT id,kind,json_extract(body,'$.created') FROM experiments WHERE job=? ORDER BY rowid DESC",
                    (key,),
                )
            ]

    @app.post(base)
    def start(key: str, request: Request, kind: Literal["video", "retrieval"]):
        return {"id": launch(authorized(request, key), kind)}

    @app.get(base + "/{eid}")
    def review(key: str, eid: str, request: Request):
        root = authorized(request, key)
        with closing(database(root)) as c:
            return public(*load(c, root, eid))

    @app.post(base + "/{eid}/vote")
    def rate(key: str, eid: str, request: Request, body: Vote):
        root = authorized(request, key)
        vote(root, eid, body)
        with closing(database(root)) as c:
            return public(*load(c, root, eid))

    @app.get(base + "/{eid}/media/{item}/{side}")
    def video(key: str, eid: str, item: int, side: int, request: Request):
        root = authorized(request, key)
        with closing(database(root)) as c:
            run, _ = load(c, root, eid)
        if (
            run["spec"]["kind"] != "video"
            or not 0 <= item < len(run["cases"])
            or side not in (0, 1)
        ):
            raise HTTPException(404)
        case = run["cases"][item]
        if case["issue"]:
            raise HTTPException(409)
        return FileResponse(
            video_path(root, case["versions"][case["order"][side]]), media_type="video/mp4"
        )

    @app.get(base + "/{eid}/report")
    def report(key: str, eid: str, request: Request):
        import io
        import zipfile

        root = authorized(request, key)
        with closing(database(root)) as c:
            c.execute("BEGIN")
            run, votes = load(c, root, eid)
            view = public(run, votes)
            if view["results"] is None:
                raise HTTPException(409, "请先完成盲评")
            history = [
                raw
                for (raw,) in c.execute(
                    "SELECT body FROM votes WHERE experiment=? ORDER BY rowid", (eid,)
                )
            ]
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest.json", dump(dict(id=eid, created=run["created"], **run["spec"])))
            z.writestr(
                "cases.jsonl",
                "".join(
                    dump({k: v for k, v in x.items() if k != "order"}) + "\n" for x in run["cases"]
                ),
            )
            z.writestr("blind_map.json", dump({x["id"]: x["order"] for x in run["cases"]}))
            z.writestr("reviews.jsonl", "".join(x + "\n" for x in history))
            z.writestr("results.json", dump(view["results"]))
            if view["paired"]:
                z.writestr("paired.json", dump(view["paired"]))
            lines = [
                "# Studio 本地评测",
                "",
                "实验编号 " + eid,
                "",
                f"共 {view['cases']} 个样本，已评 {view['completed']} 项。",
            ]
            if view["kind"] == "video":
                lines += [
                    "",
                    "同组首次完成与最后完成的历史预览。版本可能包含改稿、风格和素材变化，不能据此推断模型提升。",
                ]
                for k, title in [
                    ("first", "首版胜"),
                    ("last", "末版胜"),
                    ("tie", "平局"),
                    ("unknown", "无法判断"),
                    ("excluded", "排除"),
                ]:
                    lines.append(f"- {title} {view['results'].get(k, 0)}")
            else:
                lines += [
                    "",
                    "仅比较本地选段检索。完整或局部可复用均算命中，未召回和未判定分开报告。",
                    "",
                    "|输入|K|命中|未命中|未知|无候选|总数|",
                    "|---|---|---|---|---|---|---|",
                ]
                for row in view["results"]:
                    lines.append(
                        "|"
                        + "|".join(
                            str(row.get(k, 0))
                            for k in ("method", "k", "hit", "miss", "unknown", "empty", "total")
                        )
                        + "|"
                    )
            lines += ["", "未请求模型或重新渲染。本实验不自动改变线上策略。"]
            z.writestr("report.md", "\n".join(lines))
        return Response(
            buffer.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="studio-eval-{eid[:10]}.zip"'},
        )
