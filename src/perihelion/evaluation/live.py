"""Explicit, sequential one-turn trials. Never retry an ambiguous dispatch."""

import json
import shutil
import sqlite3
import time
import tomllib
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Timer

from ..runtime import context_budget, memory, repair
from ..runtime.session import AppSession, StdioRPC
from .harness import ExperimentSpec, guard
from .metrics import DOCS

RESULTS = DOCS / "live_codex_results.json"
SKILLS = DOCS.parents[1] / "skills"


def ask(prompt, model):
    class PinnedRPC(StdioRPC):
        def call(self, method, params):
            if method == "thread/start":
                params["model"] = model
            return super().call(method, params)

    with (
        TemporaryDirectory(ignore_cleanup_errors=True) as folder,
        closing(
            PinnedRPC(folder, shutil.which("codex.exe") or shutil.which("codex") or "codex")
        ) as rpc,
    ):
        timer = Timer(90, rpc.proc.kill)
        timer.start()
        try:
            session = AppSession(rpc, folder)
            turn = session.start("evaluation", prompt)
            answer = ""
            for msg in session.subscribe():
                data = msg["params"]
                item = data.get("item", {})
                if item.get("type") == "agentMessage":
                    answer = item["text"]
                if msg["method"] == "turn/completed" and data["turn"]["id"] == turn["turn_id"]:
                    if data["turn"]["status"] != "completed":
                        raise RuntimeError("turn failed")
                    return answer
            raise TimeoutError()
        finally:
            timer.cancel()


def cases(name):
    return [json.loads(line) for line in (DOCS / name).read_text("utf8").splitlines()]


def trials(model):
    for c in cases("repair_bench.jsonl")[:15]:
        d = repair.inspect_scene(c["scene"], c["seconds"])
        if d["code"] != c["slice"]:
            raise ValueError("static diagnosis unavailable")
        data = repair.request(c["scene"], d, c["seconds"])
        prompt = context_budget.pack((SKILLS / "repair/SKILL.md").read_text("utf8"), data)[0]
        baseline = {
            "task": {
                "shots": [
                    {
                        "start_ms": 0,
                        "end_ms": 4000,
                        "actions": [{"action": "按口播展示百分比并保留来源"}],
                    }
                ]
            },
            "previous": c["scene"],
        }
        full = context_budget.pack((SKILLS / "producer/SKILL.md").read_text("utf8"), baseline)[1]
        yield c["id"], prompt, {"slice": c["slice"], "baseline_bytes": full["context_bytes"]}, c
    for c in cases("focus_dev.jsonl"):
        if c["id"] not in ("F01", "F02", "F05", "F06", "F09", "F10"):
            continue
        inp = c["input"]
        common = {"model": model, "duration_ms": 4000, "assets": [inp["material"]], "task": inp}
        arms = {a: dict(common, rules={"focus": a == "A"}) for a in "AB"}
        guard(ExperimentSpec(mode="regenerate", arms=arms, variable="rules.focus", max_trials=2))
        for a, manifest in arms.items():
            routing = "always" if manifest["rules"]["focus"] else "material_focus"
            desired = "放大素材关键证据并停留供观众阅读"
            rule = {
                "id": "focus",
                "scope": "global",
                "selector": "*",
                "version": 1,
                "target": "focus",
                "desired": desired,
                "routing": routing,
            }
            active = bool(
                memory.resolve_context(
                    [rule], "offline", signal=memory.focus_signal(inp["instruction"], True)
                )["effective"]
            )
            prompt = context_budget.pack(
                '你是分镜导演。禁止工具。为4秒镜头设计素材动作，仅输出 {"actions":["动作"]}，按顺序从 zoom,crop,highlight,hold,background,credit 中选择。用户指令优先。',
                {"task": inp, "preferences": [desired] if active else []},
            )[0]
            yield c["id"] + a, prompt, {"slice": c["slice"], "arm": a, "injected": active}, c


def grade(c, answer):
    try:
        out = json.loads(answer)
    except (ValueError, RecursionError):
        return {"status": "invalid_json"}
    if "scene" in c:
        scene = c["scene"]
        try:
            d = repair.inspect_scene(scene, c["seconds"])
            js = repair.apply_patch(
                scene["js"], out, d["line"], code=d["code"], scene=scene, limit=c["seconds"]
            )
        except repair.RepairStopped as exc:
            return {"status": str(exc)}
        return {
            "output": out,
            "status": "pass"
            if repair.inspect_scene(dict(scene, js=js), c["seconds"])["code"] == "ok"
            else "verification_failed",
        }
    actions = out.get("actions") if isinstance(out, dict) else None
    if (
        not isinstance(actions, list)
        or not actions
        or len(actions) > 20
        or not all(
            x in ("zoom", "crop", "highlight", "hold", "background", "credit") for x in actions
        )
        or len(out) != 1
    ):
        return {"status": "invalid_plan"}
    focus = bool({"zoom", "crop"} & set(actions))
    bad = {
        "read": not (focus or "highlight" in actions),
        "ambient": focus or "highlight" in actions,
        "conflict": focus,
    }[c["slice"]]
    return {"output": actions, "status": "fail" if bad else "pass"}


def collect(path, model, limit, send):
    plan = list(trials(model))
    digest = sha256(json.dumps([(k, p, m) for k, p, m, _ in plan] + [model]).encode()).hexdigest()
    data = (
        json.loads(path.read_bytes())
        if path.exists()
        else {"model": model, "manifest": digest, "rows": {}}
    )
    if digest != data["manifest"]:
        raise ValueError("changed live manifest")
    rows = data["rows"]

    def save():
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf8")
        tmp.replace(path)

    for key, prompt, meta, c in plan:
        if len(rows) >= min(27, limit):
            break
        if key in rows:
            continue
        rows[key] = row = dict(
            meta,
            status="interrupted",
            input_bytes=len(prompt.encode()),
            digest=sha256(prompt.encode()).hexdigest(),
        )
        save()
        start = time.monotonic()
        try:
            answer = send(prompt, model)
        except Exception as exc:
            row.update(
                status="transport_error",
                error=type(exc).__name__,
                ms=round((time.monotonic() - start) * 1000),
            )
            save()
            raise
        row["ms"] = round((time.monotonic() - start) * 1000)
        row.update(grade(c, answer))
        save()
        print(key, row["status"], flush=True)
    return data


def run(limit):
    config = Path.home() / ".codex/config.toml"
    model = (
        tomllib.loads(config.read_text("utf8")).get("model", "gpt-5.4")
        if config.exists()
        else "gpt-5.4"
    )
    lock = RESULTS.with_suffix(".lock")
    # An OS-backed lock releases on process death without deleting the budget ledger.
    with closing(sqlite3.connect(lock, timeout=0)) as db:
        db.execute("BEGIN EXCLUSIVE")
        collect(RESULTS, model, limit, ask)


def summary(path=RESULTS):
    """Read only. Missing responses remain in the attempted repair denominator."""
    from math import ceil

    from .metrics import metric

    data = json.loads(path.read_bytes())
    rows = data["rows"]
    methods = {}
    repairs = [r for k, r in rows.items() if k.startswith("R")]
    times = sorted(r["ms"] for r in repairs if "ms" in r)
    n = len(repairs)
    full = sum(r["baseline_bytes"] for r in repairs)
    rejected = sum(
        r["status"]
        not in ("pass", "transport_error", "interrupted", "verification_failed", "syntax_persists")
        for r in repairs
    )
    stats = {
        "1-Pass Live Repair Rate": metric(sum(r["status"] == "pass" for r in repairs), n, 15),
        "Rejected count": metric(rejected, 1, 1),
        "bytes_saved": metric(full - sum(r["input_bytes"] for r in repairs), full, full),
    }
    for q in (50, 95):
        stats[f"P{q} ms"] = (
            metric(times[ceil(len(times) * q / 100) - 1], 1, 1) if times else metric(0, 0, 1)
        )
    methods["repair"] = {"metrics": stats}
    for arm, name in [("A", "always"), ("B", "material_focus")]:
        valid = [
            r for r in rows.values() if r.get("arm") == arm and r["status"] in ("pass", "fail")
        ]
        scores = {}
        for label, slices, status, total in [
            ("Focus coverage", ["read"], "pass", 2),
            ("Violation Rate", ["ambient", "conflict"], "fail", 4),
            ("Ambient violation", ["ambient"], "fail", 2),
            ("Conflict violation", ["conflict"], "fail", 2),
        ]:
            group = [r for r in valid if r["slice"] in slices]
            scores[label] = metric(sum(r["status"] == status for r in group), len(group), total)
        methods[name] = {"metrics": scores}
    return {
        "source": "live_codex_verified",
        "methods": methods,
        "model": data["model"],
        "rows": [dict(id=k, **v) for k, v in rows.items()],
    }
