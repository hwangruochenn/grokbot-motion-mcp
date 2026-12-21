"""Text-only Studio. Each job has its own live M7 runtime and immutable previews."""

import json
import re
import subprocess
import time
import uuid
from pathlib import Path
from threading import Lock
from typing import Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from perihelion.config import get_settings
from perihelion.motion.examples import reference
from perihelion.motion.planner import compile_plan, offline, online, preview_scene
from perihelion.motion.preview import video
from perihelion.motion.schemas import Context, Phase, Render
from perihelion.projects.alignment import StrictModel, Subtitle
from perihelion.projects.intent_analysis import IntentModel

from .pipeline import analyze_text, rerank, retrieve
from .ports import Ports, reply
from .service import Runtime
from .store import digest, dump, uid

router = APIRouter()
ROOT = Path(__file__).resolve().parents[3] / "data" / "studio_jobs"
lock = Lock()


class Brief(BaseModel):
    srt: str = Field(default="", max_length=32000)
    parent_project_id: str | None = None
    method: Literal["baseline", "qwen3-rerank", "qwen-plus"] = "baseline"
    planner: Literal["rules", "model"] = "rules"
    text: str = Field(min_length=1, max_length=1600)
    note: str = Field(default="", max_length=400)
    speed: float = Field(default=4.5, ge=2, le=8)
    online: bool = False
    style: int = Field(default=-1, ge=-1, le=2)


class Part(StrictModel):
    text: str
    labels: list[str]
    focus: int
    intent: str


def split(text):
    groups = []
    for line in text.splitlines():
        buf = ""
        for sentence in re.findall(r"[^。！？!?]+[。！？!?]*|[。！？!?]+", line.strip()):
            if buf and len(buf) + len(sentence) > 85:
                groups.append(buf)
                buf = ""
            buf += sentence
            while len(buf) > 100:
                groups.append(buf[:90])
                buf = buf[90:]
        if buf:
            groups.append(buf)
    return groups


def local(text, note):
    items = re.split(r"[，。！？；：,!?;:\s]+", text)
    enum = max(items, key=lambda s: s.count("、"))
    labels = enum.split("、") if "、" in enum else [i for i in items if i][:3]
    labels = [
        re.sub(r"^.*(?:分别是|包括|分别为|有以下|主要是|有三种|有五种|可以分为)", "", s) or s
        for s in labels
    ]
    labels = [re.sub("^(首先|其次|最后|然后|第一步|第二步|第三步)", "", s) or s for s in labels]
    labels = list(dict.fromkeys(s[:5] for s in labels if s))[:5] or [text[:5]]
    focus = next((i for i, l in enumerate(labels, 1) if l in note or text.count(l) > 1), 0)
    intent = (
        "并列列举 依次展开"
        if "、" in text
        else "步骤递进"
        if re.search("首先|然后|第一|步骤", text)
        else "对比"
        if re.search("对比|但是|相比|区别", text)
        else "要点展示"
    )
    return Part(
        text=text, labels=labels, focus=focus, intent=intent + (" 放大聚焦" if focus else "")
    )


def analyze(d):
    b = Brief(**d["brief"])
    if not b.text.strip():
        raise ValueError("请填写口播文案")
    if b.srt:
        from perihelion.projects.alignment import read_srt

        lines = read_srt(b.srt, 3600000)
        if b.online or not 1 <= len(lines) <= 30:
            raise ValueError("原时间码模式支持本地 1–30 条字幕")
        d["parts"] = []
        start = 0
        for line in lines:
            if line.start_ms != start or line.end_ms - start < 1000:
                raise ValueError("请提供从 0 开始连续、每段至少 1 秒的字幕")
            part = local(line.text, b.note).model_dump()
            validate(part)
            d["parts"].append(dict(part, ms=line.end_ms - start))
            start = line.end_ms
        return
    if b.online:
        analyze_text(d, b, location(d["id"]))
        return
    else:
        parts = [local(t, b.note) for t in split(b.text)]
    if not 1 <= len(parts) <= 30:
        raise ValueError("每个项目支持 1–30 段")
    d["parts"] = [p.model_dump() for p in parts]
    for p in d["parts"]:
        validate(p)
        p["ms"] = max(3000, round(len(p["text"]) / b.speed * 30) * 1000 // 30)


def validate(p):
    if (
        not p["text"].strip()
        or len(p["text"]) > 1600
        or not 1 <= len(p["labels"]) <= 5
        or not all(0 < len(l.strip()) <= 5 for l in p["labels"])
        or not 0 <= p["focus"] <= len(p["labels"])
    ):
        raise ValueError("每段需要 1–5 个非空标题，每项最多五字，聚焦编号不能超过标题数")


def plan_part(d, p, i):
    c = p["cards"][p["choice"]]
    ref = reference(get_settings(), c["uid"], c.get("content_hash"))
    if c.get("hit"):
        ref.hits = [c["hit"]]
    ms = p["ms"]
    text = p["text"]
    line = Subtitle(id="s1", start_ms=0, end_ms=ms, text=text)
    phases = [Phase(id="intro", line=line, at_ms=0, quote=text, goal=p["intent"], overview=True)]
    if p["focus"]:
        label = p["labels"][p["focus"] - 1]
        at = max(1300, min(ms - 700, int(ms * max(0.55, text.rfind(label) / len(text)))))
        phases.append(
            Phase(
                id="focus",
                line=line,
                at_ms=at,
                quote=text,
                goal="强调" + label,
                focus="e" + str(p["focus"]),
            )
        )
    if p.get("segment"):
        beats = p["segment"]["frame"]["progression"]
        if beats:
            phases[0].id = beats[0]["id"]
            if len(phases) > 1:
                focus = next(
                    (b for b in reversed(beats[1:]) if b["type"] in ("focus", "switch_focus")), None
                )
                if focus:
                    phases[1].id = focus["id"]
                    line0 = p["segment"]["subtitles"][0]["start_ms"]
                    anchor = next(
                        t["start_ms"]
                        for t in p["segment"]["subtitles"]
                        if t["id"] == focus["evidence"]["subtitle_id"]
                    )
                    phases[1].at_ms = max(1300, min(ms - 700, anchor - line0))
    ctx = Context(
        key=f"g{i}",
        title=text[:20],
        project_id="demo",
        source_revision=0,
        intent_run_id=0,
        base_kind="background",
        start_ms=0,
        end_ms=ms,
        entities={f"e{j}": l for j, l in enumerate(p["labels"], 1)},
        phases=phases,
        refs={"R1": ref},
        summary={
            "subtitles": [
                [text[k : k + 25], round(ms * min(k + 25, len(text)) / len(text))]
                for k in range(0, len(text), 25)
            ]
        },
    )
    variant = d["brief"]["style"]
    if variant < 0:

        def style(s):
            return (
                2
                if re.search("同步|同时|简约|极简", s)
                else 1
                if re.search("回弹|弹跳|轻弹", s)
                else 0
                if re.search("依次|展开|逐个", s)
                else None
            )

        variant = style(d["brief"]["note"])
        if variant is None:
            variant = style(c["motion"]) or 0
    if d["brief"]["online"] and d["brief"].get("planner") == "model":
        ctx.notes = [d["brief"]["note"], "优先样式 " + str(variant)]
        ctx.summary["intent_frame"] = p["segment"]["frame"]
        trace = p["m5_trace"] = []
        with httpx.Client() as client:
            options = online(ctx, IntentModel(get_settings(), client), trace)
        p["options"] = [
            {"board": x[0].model_dump(), "plan": x[2].model_dump()} for x in options if x
        ]
        selected = p["options"][0]
        plan = Render.model_validate(selected["plan"])
        p.update(
            board=selected["board"], plan=selected["plan"], context=ctx.model_dump(exclude={"refs"})
        )
        return ctx, plan
    board, creative = offline(ctx, variant)
    plan = compile_plan(ctx, board, creative)
    p.update(
        board=board.model_dump(), plan=plan.model_dump(), context=ctx.model_dump(exclude={"refs"})
    )
    return ctx, plan


class LocalRenderer:
    def __init__(self, root, ctx, plan):
        self.root, self.ctx, self.plan = root, ctx, plan
        self.error = None

    def dependencies(self, s, plan):
        if plan != self.plan.model_dump():
            raise ValueError("编排版本变化")
        return {
            "style": "default",
            "components": ["M6.Scene"],
            "base": "#122539",
            "assets": [],
            "captions": self.ctx.summary,
        }

    def render(self, job):
        try:
            return self.draw(job)
        except Exception as exc:
            self.error = exc
            raise

    def draw(self, job):
        req = job.input
        folder = self.root / req["output_dir"]
        folder.mkdir(parents=True)
        scene = preview_scene(self.plan)
        art = {"manifest": "manifest.json"}
        (folder / "manifest.json").write_text(
            dump(
                {
                    "sha256": req["plan_ref"]["sha256"],
                    "frames": scene.count,
                    "size": list(scene.size),
                    "fps": scene.fps,
                }
            )
        )
        state = sha = None
        if req["mode"] == "preview":
            self.path = folder / "preview.mp4"
            video(self.ctx, self.plan, self.path)
            layer, boxes = scene.render_frame(scene.count - 1)
            layer.save(folder / "key.png")
            snap = dump(boxes).encode()
            (folder / "snapshot.json").write_bytes(snap)
            sha = digest(snap)
            state = self.plan.exit_state.model_dump()
            if set(boxes) != set(state["visible"]):
                raise ValueError("末帧对象不符")
            art.update(video="preview.mp4", snapshot="snapshot.json", keyframes=["key.png"])
        return reply(
            job,
            output={
                "schema_version": "render_result.v1",
                "run_id": job.run_id,
                "attempt_id": job.attempt_id,
                "project_id": self.plan.project_id,
                "group_id": self.plan.group_id,
                "revision": job.revision,
                "mode": req["mode"],
                "status": "ok",
                "artifacts": art,
                "actual_exit_state": state,
                "snapshot_sha256": sha,
                "diagnostics": [],
            },
        )


def render_part(root, d, i):
    p = d["parts"][i]
    ctx, plan = (
        Context.model_validate({**p["context"], "refs": {}}),
        Render.model_validate(p["plan"]),
    )
    folder = root / uid()
    adapter = LocalRenderer(folder, ctx, plan)
    rt = Runtime(folder, live=Ports(renderer=adapter, dependencies=adapter.dependencies))
    (folder / "plan.json").write_text(plan.model_dump_json(), encoding="utf8")
    ref = rt.register_plan(folder, "plan.json", "live")
    s = rt.create(
        {
            "schema_version": "run_create.v1",
            "command_id": uid(),
            "project_id": plan.project_id,
            "group_id": plan.group_id,
            "segment_ids": [f"s{i}"],
            "revision": 1,
            "source_revision": 0,
            "intent_run_id": 0,
            "plan_ref": ref.model_dump(),
            "execution": "live",
        }
    )
    rt.command(
        s.run_id,
        {
            "schema_version": "run_command.v1",
            "command_id": uid(),
            "expected_state_version": s.state_version,
            "expected_revision": s.revision,
            "op": "preview",
            "payload": {"width": 960, "height": 540, "fps": 30},
        },
    )
    s = rt.drain(s.run_id)
    with rt.store.tx(False) as db:
        p["events"] = [
            json.loads(r[0])
            for r in db.execute("SELECT body FROM events WHERE run=? ORDER BY seq", (s.run_id,))
        ]
    if adapter.error:
        raise adapter.error
    if s.status != "preview_ready":
        raise ValueError("M7 " + str(s.wait_reason or s.status))
    p["path"] = adapter.path.relative_to(root).as_posix()
    if i + 1 == len(d["parts"]) and "workflow_run_id" not in d:
        join_parts(root, d)


def join_parts(root, d):
    (root / "clips.txt").write_text("".join("file '" + x["path"] + "'\n" for x in d["parts"]))
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "1",
            "-i",
            "clips.txt",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "preview.mp4",
        ],
        cwd=root,
        check=True,
        timeout=60,
    )


class Edit(BaseModel):
    labels: list[str]
    focus: int
    choice: int = Field(ge=0, le=4)


class Control(BaseModel):
    version: int
    action: Literal["auto", "step", "review", "pause", "edit"]
    edits: list[Edit] = []
    variants: list[int] = []


def location(key):
    if not re.fullmatch("[a-f0-9]{32}", key):
        raise HTTPException(404)
    return ROOT / key


def load_job(key):
    path = location(key) / "job.json"
    if not path.exists():
        raise HTTPException(404)
    return json.loads(path.read_bytes())


def save(d):
    root = location(d["id"])
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / "job.tmp"
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf8")
    tmp.replace(root / "job.json")


running = set()
paused = set()


def public(d):
    return dict(d, running=d["id"] in running, pausing=d["id"] in paused)


def execute(key, mode):
    try:
        while True:
            with lock:
                d = load_job(key)
                if key in paused:
                    break
            start = time.monotonic()
            n = d["stage"]
            try:
                if n < 3:
                    [analyze, retrieve, rerank][n](d)
                elif n == 3:
                    for i, p in enumerate(d["parts"]):
                        if not p.get("plan"):
                            plan_part(d, p, i)
                else:
                    render_part(location(key), d, n - 4)
                d["stage"] += 1
                d["error"] = ""
            except Exception as e:  # noqa: BLE001 - report job failures to the editor
                d["error"] = (
                    "模型请求失败，请检查网络和配置，或切换本地模式"
                    if isinstance(e, httpx.HTTPError)
                    else str(e)[:360] or type(e).__name__
                )
            d["log"].append(
                {"stage": n, "seconds": round(time.monotonic() - start, 2), "error": d["error"]}
            )
            d["version"] += 1
            with lock:
                save(d)
            if (
                d["error"]
                or mode == "step"
                or mode == "review"
                and d["stage"] in (3, 4)
                or d["stage"] == 4 + len(d["parts"])
            ):
                break
    finally:
        with lock:
            running.discard(key)
            paused.discard(key)


def guard(request):
    if request.headers.get("x-studio") != "creator":
        raise HTTPException(403)


@router.get("/jobs")
def history():
    with lock:
        return [
            {
                "id": p.parent.name,
                "title": d["brief"]["text"][:28],
                "stage": d["stage"],
                "created": d["created"],
            }
            for p in sorted(ROOT.glob("*/job.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            if (d := load_job(p.parent.name))
        ]


@router.post("/jobs")
def create(b: Brief, request: Request):
    guard(request)
    if not b.text.strip():
        raise HTTPException(422, "请填写文案")
    d = {
        "id": uuid.uuid4().hex,
        "studio8": True,
        "created": time.strftime("%m/%d %H:%M"),
        "brief": b.model_dump(),
        "parts": [],
        "stage": 0,
        "version": 0,
        "log": [],
        "error": "",
    }
    with lock:
        save(d)
    return public(d)


@router.get("/jobs/{key}")
def read(key: str):
    with lock:
        return public(load_job(key))


@router.post("/jobs/{key}")
def control_job(key: str, c: Control, request: Request, bg: BackgroundTasks):
    guard(request)
    with lock:
        d = load_job(key)
        if "workflow_run_id" in d:
            raise HTTPException(409, "已进入分镜审阅，请在审阅页操作")
        if c.action == "pause":
            if key in running:
                paused.add(key)
            return public(d)
        if key in running or c.version != d["version"]:
            raise HTTPException(409, "任务状态已变化，请刷新")
        if c.variants:
            if d["stage"] != 4 or len(c.variants) != len(d["parts"]):
                raise HTTPException(409)
            for p, k in zip(d["parts"], c.variants):
                if not 0 <= k < len(p.get("options", [])):
                    raise HTTPException(422)
                p.update(p["options"][k])
            d["version"] += 1
            save(d)
        if c.edits:
            if d["stage"] < 3 or len(c.edits) != len(d["parts"]):
                raise HTTPException(400)
            for p, e in zip(d["parts"], c.edits):
                if e.choice >= len(p["cards"]):
                    raise HTTPException(422, "候选不存在")
                p.update(e.model_dump())
                try:
                    validate(p)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
                for field in ["board", "plan", "events", "context", "path", "options", "m5_trace"]:
                    p.pop(field, None)
            d.update(stage=3, error="", version=d["version"] + 1)
            save(d)
        if c.action != "edit" and d["stage"] < 4 + len(d["parts"]):
            if len(running) >= 2:
                raise HTTPException(429, "已有两个任务运行中")
            running.add(key)
            bg.add_task(execute, key, c.action)
        return public(d)


@router.get("/jobs/{key}/movie")
def movie(key: str):
    d = load_job(key)
    if "workflow_run_id" in d or d["stage"] != 4 + len(d["parts"]):
        raise HTTPException(404)
    return FileResponse(
        location(key) / "preview.mp4", media_type="video/mp4", headers={"Cache-Control": "no-store"}
    )

# V4 is an adapter only. The workflow owner authorizes requests and commits
# commands (including replay checks, version CAS and outbox) atomically.
from typing import Literal

from pydantic import Field


class StudioCommand(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    protocol: Literal["command.v1"] = Field(alias="schema")
    command_id: str = Field(min_length=1)
    project_id: str
    workflow_id: str
    expected_version: int = Field(ge=0)
    target_revision_id: str = Field(min_length=1)
    op: Literal["approve_plan", "approve_cut", "edit", "undo", "lock", "unlock",
                "confirm_preference", "pause_preference", "delete_preference", "retry","abandon_attempt","repair_policy","repair_once","pause","resume","continue","export"]
    payload: dict = Field(default_factory=dict)


def studio_service(request):
    service = getattr(request.app.state, "studio_v4", None)
    if service is None:
        raise HTTPException(503, "V4 工作流尚未接入，未提交任何操作")
    return service


@router.get("/studio-v4/{workflow}")
def studio_snapshot(workflow: str, request: Request):
    guard(request)
    return studio_service(request).snapshot(workflow, request)


class BriefV4(BaseModel):
    text: str = Field(default="", max_length=50000)
    srt: str = Field(default="", max_length=400000)
    title: str = Field(default="", max_length=100)
    direction: str = Field(default="", max_length=2000)
    media_ids: list[str] = Field(default_factory=list)
    index: Literal["original","rewritten","enhanced"]="rewritten"


@router.post("/studio-v4")
def studio_start(data: BriefV4, request: Request):
    guard(request)
    return studio_service(request).start(data.model_dump(), request)


@router.post("/studio-v4/{workflow}")
def studio_command(workflow: str, command: StudioCommand, request: Request):
    guard(request)
    p = command.payload
    if workflow != command.workflow_id or (
        command.op.startswith("approve_") and p
    ):
        raise HTTPException(422, "审批或流程参数错误")
    if command.op == "edit":
        scope = p.setdefault("scope", "once")
        if scope not in ("once", "project", "card", "pattern", "global"):
            raise HTTPException(422, "修改范围无效")
        for field in ["instruction", "group_id"] + {"card": ["card_uid"], "pattern": ["pattern_id"]}.get(scope, []):
            if not isinstance(p.get(field), str) or not p[field].strip():
                raise HTTPException(422, "请指定 " + field)
    return studio_service(request).command(command.model_dump(by_alias=True), request)

