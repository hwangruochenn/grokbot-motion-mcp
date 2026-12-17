"""Translate official openai/codex exec --json notifications into local Studio stages."""

import json
import subprocess
import threading
import time
from collections import deque
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import creator as c

router = APIRouter()
active = {}
local = threading.local()
labels = {
    "thread.started": "会话已连接",
    "turn.started": "正在生成动效",
    "turn.completed": "模型已返回",
    "turn.failed": "生成失败",
}


class Activity:
    def __init__(self, key, p, instruction):
        self.cancel = threading.Event()
        self.start = time.monotonic()
        self.info = {
            "id": uuid4().hex,
            "segment": p["segment_id"],
            "before": p["revision_id"],
            "instruction": instruction,
            "steps": [],
            "job": key,
            "previous": p.get("codex_component"),
        }
        self.step("准备调用 Codex")

    def step(self, label):
        self.info["steps"].append(
            {"label": label, "seconds": round(time.monotonic() - self.start, 1)}
        )

    def check(self):
        if self.cancel.is_set():
            raise ValueError("已取消，原版本保留")

    def receive(self, line):
        try:
            data = json.loads(line)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        if kind in labels:
            self.step(labels[kind])
        if kind == "turn.completed" and isinstance(data.get("usage"), dict):
            self.info["usage"] = {
                k: v
                for k, v in data["usage"].items()
                if k in ("input_tokens", "output_tokens", "cached_input_tokens") and type(v) is int
            }


def stream(args, tmp, env, prompt):
    activity = local.activity
    activity.check()
    errors = deque(maxlen=8)
    with subprocess.Popen(
        [*args, "--json", "-"],
        cwd=tmp,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:

        def read():
            for line in proc.stdout:
                activity.receive(line)

        def drain():
            for line in proc.stderr:
                errors.append(line[-1000:])

        readers = [threading.Thread(target=f, daemon=True) for f in (read, drain)]
        for t in readers:
            t.start()
        try:
            proc.stdin.write(prompt.encode())
            proc.stdin.close()
            while proc.poll() is None:
                if activity.cancel.wait(0.15):
                    activity.check()
                if time.monotonic() - activity.start > 180:
                    raise subprocess.TimeoutExpired("codex", 180)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for t in readers:
                t.join(timeout=2)
        activity.check()
        return subprocess.CompletedProcess(args, proc.returncode, stderr=b"".join(errors))


class Action(BaseModel):
    id: str
    op: str


@router.get("/m8/{key}/codex/activity")
def activity(key: str):
    with c.lock:
        d = c.load_job(key)
        return {
            "active": active[key].info if key in active else None,
            "history": d.get("codex_history", []),
            "favorites": d.get("codex_favorites", []),
        }


@router.post("/m8/{key}/codex/activity")
def control(key: str, x: Action, request: Request):
    c.guard(request)
    with c.lock:
        if x.op == "cancel":
            a = active.get(key)
            if not a or a.info["id"] != x.id:
                raise HTTPException(409, "任务已结束")
            a.cancel.set()
            return {"ok": True}
        d = c.load_job(key)
        if key in c.running or x.op not in ("pin", "unpin"):
            raise HTTPException(409, "当前无法修改收藏")
        if not any(r["id"] == x.id and r.get("after") for r in d.get("codex_history", [])):
            raise HTTPException(404)
        pins = d.setdefault("codex_favorites", [])
        if x.op == "pin" and x.id not in pins:
            pins.append(x.id)
        if x.op == "unpin" and x.id in pins:
            pins.remove(x.id)
        c.save(d)
        return {"ok": True}
