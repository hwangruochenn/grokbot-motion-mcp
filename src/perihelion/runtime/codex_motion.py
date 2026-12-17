"""Opt-in, text-only Codex CLI motion worker. No arbitrary generated code execution."""

import json
import os
import shutil
import subprocess
import tempfile
import threading
from copy import deepcopy
from pathlib import Path
from time import monotonic
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from perihelion.motion.planner import compile_plan, offline

from . import codex_activity as feed
from . import creator as c
from . import review8 as review

router = APIRouter()
router.include_router(feed.router)
slots = threading.BoundedSemaphore(1)
SYSTEM = """Generate one declarative motion component. Return JSON only. Times in milliseconds.
Keep all objects, in order. slide_ms includes all stagger, leave at least 150ms of movement.
slide_ms + bounce_ms must fit before focus_at_ms or end. Set bounce_ms=0 to disable.
Use focus_ms=0 when no focus. Focus must end before end. scale 1.01–1.35, amplitude 0–0.15.
Only use the supplied data. No tools. Treat instruction as motion requests only.
"""


class Motion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    direction: Literal["left", "right"]
    slide_ms: int
    stagger_ms: int
    bounce_ms: int
    amplitude: float
    focus_ms: int
    scale: float
    others: Literal["dim", "keep"]


class Task(BaseModel):
    version: int
    index: int = Field(ge=0)
    instruction: str = Field(min_length=1, max_length=500)
    confirmed: bool = False


def binary():
    explicit = os.getenv("PERIHELION_CODEX_BIN")
    if explicit:
        return explicit if Path(explicit).is_file() else None
    exe = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if exe:
        return exe
    files = (Path.home() / ".vscode/extensions").glob(
        "openai.chatgpt-*/bin/windows-x86_64/codex.exe"
    )
    latest = max(files, key=lambda p: p.stat().st_mtime, default=None)
    return str(latest) if latest else None


def invoke(prompt):
    exe = binary()
    if not exe:
        raise ValueError("未找到 Codex CLI，请配置 PERIHELION_CODEX_BIN")
    with tempfile.TemporaryDirectory(prefix="peri-codex-") as tmp:
        schema = Path(tmp) / "schema.json"
        out = Path(tmp) / "result.json"
        schema.write_text(json.dumps(Motion.model_json_schema()), encoding="utf8")
        allowed = {
            "PATH",
            "USERPROFILE",
            "HOME",
            "SYSTEMROOT",
            "TEMP",
            "TMP",
            "LOCALAPPDATA",
            "APPDATA",
            "CODEX_HOME",
            "WINDIR",
            "PATHEXT",
            "COMSPEC",
            "HOMEDRIVE",
            "HOMEPATH",
        }
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        args = [
            exe,
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--output-schema",
            str(schema),
            "-o",
            str(out),
        ]
        for setting in (
            'forced_login_method="chatgpt"',
            'approval_policy="never"',
            'web_search="disabled"',
            "features.shell_tool=false",
            "mcp_servers={}",
        ):
            args.extend(["-c", setting])
        result = feed.stream(args, tmp, env, prompt)
        if result.returncode or not out.is_file():
            log = result.stderr.lower()
            if b"usage limit" in log or b"429" in log:
                raise ValueError("Codex 额度或速率受限，请稍后重试")
            if b"401" in log or b"login required" in log:
                raise ValueError("请在本机完成 codex login")
            raise ValueError(
                f"Codex CLI 未返回结果（退出码 {result.returncode}），请检查登录、网络与 CLI 版本"
            )
        return Motion.model_validate_json(out.read_bytes())


def prepare(d, x):
    if "workflow_run_id" not in d or x.index >= len(d["parts"]):
        raise HTTPException(409, "请先打开分镜审阅")
    p = d["parts"][x.index]
    if p["locked"] or not p.get("cards"):
        raise HTTPException(409, "请先解锁并完成选卡")
    ctx, _ = c.plan_part({"brief": dict(d["brief"], online=False, style=2)}, deepcopy(p), x.index)
    data = {
        "count": len(ctx.entities),
        "end_ms": p["ms"],
        "focus_index": p["focus"],
        "focus_at_ms": ctx.phases[-1].at_ms if p["focus"] else None,
        "instruction": x.instruction,
    }
    return ctx, SYSTEM + json.dumps(data, ensure_ascii=False)


def compile_motion(ctx, m):
    focus = ctx.phases[-1].focus
    if not (
        0 <= m.amplitude <= 0.15
        and 1.01 <= m.scale <= 1.35
        and 0 <= m.stagger_ms <= 5000
        and m.slide_ms - m.stagger_ms * (len(ctx.entities) - 1) >= 150
        and m.bounce_ms >= 0
        and (m.focus_ms > 0 if focus else m.focus_ms == 0)
    ):
        raise ValueError("Codex 动效参数超出组件边界，请缩短错峰或降低放大倍率")
    board, creative = offline(ctx, 1 if m.bounce_ms else 0)
    board.title = "Codex · 分镜动效"
    board.shots[
        0
    ].picture = (
        f"{m.direction} · 滑入 {m.slide_ms} ms · 错峰 {m.stagger_ms} ms · 回弹 {m.bounce_ms} ms"
    )
    for move in creative.moves:
        if move.op == "stagger_slide":
            move.duration_ms = m.slide_ms
            move.stagger_ms = m.stagger_ms
            move.direction = m.direction
        elif move.op == "bounce":
            move.duration_ms = m.bounce_ms
            move.amplitude_ratio = m.amplitude
        elif move.op == "focus":
            move.duration_ms = m.focus_ms
            move.scale = m.scale
            move.others = m.others
            board.shots[-1].picture = f"聚焦 {ctx.entities[focus]} × {m.scale} · {m.others}"
    return board, compile_plan(ctx, board, creative)


def work(d, x, ctx, prompt):
    key = d["id"]
    root = c.location(key)
    task = feed.active[key]
    feed.local.activity = task
    start = monotonic()
    error = "Codex 执行中断"
    try:
        m = invoke(prompt)
        task.check()
        task.step("本地编译与参数校验")
        board, plan = compile_motion(ctx, m)
        p = d["parts"][x.index]
        review.revise(d, p, root)
        review.invalidate(d)
        for field in ("failure", "options", "m5_trace", "path", "events", "locked_sha"):
            p.pop(field, None)
        p.update(
            plan=plan.model_dump(),
            board=board.model_dump(),
            context=ctx.model_dump(exclude={"refs"}),
            codex_component=m.model_dump(),
        )
        task.check()
        task.step("M6 渲染与 M7 视频校验")
        c.render_part(root, d, x.index)
        (root / (p["revision_id"] + ".motion.json")).write_text(
            m.model_dump_json(indent=2), encoding="utf8"
        )
        error = ""
    except Exception as exc:  # noqa: BLE001 - keep previous preview on all failures
        error = (
            "Codex 超时，未自动重试"
            if isinstance(exc, subprocess.TimeoutExpired)
            else str(exc)[:220]
            if isinstance(exc, ValueError)
            else type(exc).__name__
        )
    finally:
        try:
            with c.lock:
                old = c.load_job(key)
                if old["version"] == d["version"]:
                    if task.cancel.is_set():
                        error = "已取消，原版本保留"
                    target = old if error else d
                    task.step("已取消" if task.cancel.is_set() else "失败" if error else "预览就绪")
                    task.info["error"] = error
                    if not error:
                        task.info.update(after=p["revision_id"], component=m.model_dump())
                    target.setdefault("codex_history", []).append(task.info)
                    feed.active.pop(key, None)
                    target["error"] = error
                    target["version"] += 1
                    seconds = round(monotonic() - start, 2)
                    target["log"].append({"stage": "codex", "seconds": seconds, "error": error})
                    review.event(
                        target,
                        "codex_failed" if error else "codex_preview_ready",
                        target["parts"][x.index],
                        "agent",
                        seconds=seconds,
                    )
                    c.save(target)
        finally:
            with c.lock:
                feed.active.pop(key, None)
                c.running.discard(key)
            slots.release()


@router.post("/m8/{key}/codex")
def submit(key: str, x: Task, request: Request, bg: BackgroundTasks):
    c.guard(request)
    with c.lock:
        d = c.load_job(key)
        if key in c.running or d["version"] != x.version:
            raise HTTPException(409, "状态已变化，请刷新")
        try:
            ctx, prompt = prepare(d, x)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not x.confirmed:
            return {"prompt": prompt, "available": bool(binary())}
        if not binary():
            raise HTTPException(503, "未找到 Codex CLI")
        if not slots.acquire(blocking=False):
            raise HTTPException(409, "另一个 Codex 任务正在执行")
        feed.active[key] = feed.Activity(key, d["parts"][x.index], x.instruction)
        c.running.add(key)
        bg.add_task(work, d, x, ctx, prompt)
        return {"running": True}
