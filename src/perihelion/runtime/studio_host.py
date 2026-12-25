"""Single-process local Studio host. Owner cookies are capabilities, not project IDs."""

import hashlib
import itertools
import json
import re
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Lock, Thread

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError

from ..config import get_settings
from ..observability import Ledger
from ..observability.v4 import receive
from ..preferences import Preferences
from ..projects.alignment import Subtitle, read_srt, render_srt
from ..render.production import Workspace
from . import group_exports
from .assembly import probe
from .creator import guard
from .store import Store, uid
from .studio_engine import advance, send
from .studio_v4 import StudioV4
from .workflow_v4 import DEFAULT_PRODUCTION_CAPACITY, Rejected, Workflow

PATTERNS = {"entry": "入场", "focus": "聚焦", "transition": "转场", "layout": "布局", "timing": "节奏"}
COOKIE = "perihelion_owner"


def stamp(ms):
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def write(path, data):
    tmp = path.with_suffix("." + uid())
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
    tmp.replace(path)


class OutlineRequest(BaseModel):
    text: str = Field(default="", max_length=50000)
    srt: str = Field(default="", max_length=400000)
    duration_ms: int | None = None


def outline(text, duration=None):
    """Use the same timing for the draft preview and persisted subtitles."""
    text = text.strip()
    if not text:
        raise HTTPException(422, "请填写口播")
    if duration is None:
        duration = max(1500, round(len(text) * 1000 / 4.5))
    if not 1000 <= duration <= 3600000:
        raise HTTPException(422, "单个项目支持 1 秒至 1 小时")
    parts = [x for x in re.split(r"(?<=[。！？])|\n+", text) if x.strip()]
    if len(parts) * 500 > duration:
        parts = [text]
    total = sum(map(len, parts))
    start = offset = 0
    lines = []
    for i, line in enumerate(parts, 1):
        offset += len(line)
        end = round(duration * offset / total)
        if end <= start:
            raise HTTPException(422, "语句过短，请合并后重试")
        lines.append(Subtitle(id=f"S{i}", text=line, start_ms=start, end_ms=end))
        start = end
    return lines



def subtitle_outline(srt, duration=None):
    """Imported timings are authoritative; never stretch or shift captions."""
    if duration is not None and not 1000 <= duration <= 3600000:
        raise HTTPException(422, "单个项目支持 1 秒至 1 小时")
    try:
        lines = read_srt(srt, 3600000)
    except ValueError as exc:
        raise HTTPException(422, "SRT 时间或格式无效，请检查字幕序号、起止时间及文本（最长 1 小时）") from exc
    if not lines:
        raise HTTPException(422, "SRT 没有字幕，请重新选择")
    for i, (a, b) in enumerate(itertools.pairwise(lines), 2):
        if a.end_ms > b.start_ms:
            raise HTTPException(422, f"第 {i} 条字幕与上一条重叠或顺序错误，请修正 SRT")
    text = "\n".join(line.text for line in lines)
    if len(text) > 50000:
        raise HTTPException(422, "SRT 台词最多 50,000 字")
    if duration is not None and lines[-1].end_ms > duration:
        raise HTTPException(422, f"SRT 字幕结束时间 {lines[-1].end_ms / 1000:.3f} 秒超过音轨 {duration / 1000:.3f} 秒，请核对文件")
    return lines


def input_outline(text, duration=None, srt=""):
    return subtitle_outline(srt, duration) if srt else outline(text, duration)


def library_count(path, table):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except sqlite3.Error:
        return None


class Host(StudioV4):
    def __init__(self, root, runner=advance, capacity=DEFAULT_PRODUCTION_CAPACITY):
        self.root = Path(root).resolve()
        self.runner = runner
        self.capacity = capacity
        self.lock = Lock()
        self.export_lock = Lock()
        self.busy = set()
        self.dirty = set()
        super().__init__(
            self.create_job, self.resolve_job, preference=self.change_pref, decorate=self.view
        )

    def owner(self, request):
        token = request.state.v4_owner
        return self.root / hashlib.sha256(token.encode()).hexdigest()

    def resolve_job(self, key, request):
        if not re.fullmatch("[a-f0-9]{32}", key):
            return None
        root = self.owner(request) / key
        if not (root / "brief.json").is_file():
            return None
        w = Workflow(
            Store(root), key, key, key, verify=Workspace(root).verify, capacity=self.capacity
        )
        return w

    def create_job(self, data, request):
        owner = self.owner(request)
        text = data["text"].strip()
        srt = data.pop("srt", "")
        if (not text and not srt) or len(data["media_ids"]) > 1:
            raise HTTPException(422, "请填写口播，并选择至多一条音轨")
        duration = None
        audio = None
        if data["media_ids"]:
            name = data["media_ids"][0]
            if not re.fullmatch(r"[a-f0-9]{32}\.(wav|mp3|m4a)", name):
                raise HTTPException(422, "音轨 ID 无效")
            audio = owner / "audio" / name
            if not audio.is_file():
                raise HTTPException(404, "音轨不存在")
            try:
                streams = probe(audio)
                if len(streams) != 1 or streams[0]["codec_type"] != "audio":
                    raise ValueError()
                duration = round(float(streams[0]["duration"]) * 1000)
            except Exception as exc:
                raise HTTPException(422, "请上传单音轨 WAV、MP3 或 M4A") from exc
        lines = input_outline(text, duration, srt)
        if srt:
            text = "\n".join(line.text for line in lines)
            duration = duration if duration is not None else max(1500, lines[-1].end_ms)
            data["timing_source"] = "srt"
        data["duration_ms"] = duration if duration is not None else lines[-1].end_ms
        data["text"] = text
        data["title"] = data.get("title", "").strip()
        data["direction"] = data.get("direction", "").strip()
        key = uid()
        root = owner / key
        root.mkdir(parents=True)
        if audio:
            (root / audio.name).write_bytes(audio.read_bytes())
            data["audio"] = audio.name
        data["lines"] = [x.model_dump() for x in lines]
        if srt:
            (root / "input.srt").write_text(srt, encoding="utf8")
        (root / "sub.srt").write_text(render_srt(lines), encoding="utf8")
        write(root / "brief.json", data)
        w = self.resolve_job(key, request)
        send(w, "start", {}, "user")
        self.schedule(w)
        return w

    def sync(self, w):
        root = w.store.root
        with self.lock:
            ledger = Ledger(root.parent / "observability.db")
            prefs = Preferences(ledger)
            path = root / "cursor.json"
            cursor = json.loads(path.read_bytes()) if path.exists() else 0
            for e in w.events(cursor):
                event = dict(e, type="edit_recorded") if e["type"] == "edit" else e
                eid = receive(ledger, "runtime", event)["event_id"]
                p = e["payload"]
                if e["type"] == "edit" and p.get("scope", "once") != "once":
                    selector = {k: p[k] for k in ("card_uid", "pattern_id") if k in p}
                    item = prefs.propose(
                        e["workflow_id"],
                        [eid],
                        {"instruction": p["instruction"]},
                        p["scope"],
                        selector,
                    )
                    if item["status"] == "candidate":
                        prefs.change(item["preference_id"], "confirm", item["version"])
                write(path, e["seq"])
            return prefs

    def schedule(self, w):
        root = w.store.root
        with self.lock:
            if root in self.busy:
                self.dirty.add(root)
                return
            self.busy.add(root)

        def run():
            try:
                write(root / "status.json", {})
                brief = json.loads((root / "brief.json").read_bytes())
                self.runner(w, root, brief, [Subtitle(**x) for x in brief["lines"]], self.sync(w))
                self.sync(w)
            except Exception as exc:  # noqa: BLE001 - bound errors at worker boundary
                msg = type(exc).__name__
                if isinstance(exc, ValidationError):
                    msg += " " + str(
                        exc.errors(include_input=False, include_context=False)[0]["loc"]
                    )
                elif isinstance(exc, ConnectionError):
                    msg += " · 请检查本机 Codex 登录及状态库访问权限"
                elif isinstance(exc, (RuntimeError, ValueError)) and str(exc).startswith(
                    ("未找到", "合成失败", "制作组", "Codex")
                ):
                    msg += " · " + str(exc)[:100]
                write(root / "status.json", {"error": msg})
            finally:
                with self.lock:
                    self.busy.remove(root)
                    again = root in self.dirty
                    self.dirty.discard(root)
                if again:
                    self.schedule(w)

        Thread(target=run, daemon=True).start()

    def command(self, data, request):
        w = self._authorized(data["workflow_id"], request)
        s = w.snapshot()
        op = data["op"]
        if data["project_id"] != s["project_id"]:
            raise HTTPException(403)
        p = data["payload"]
        if op == "edit":
            from ..observability.v4 import clean

            if clean(p["instruction"]) != p["instruction"] and p["scope"] != "once":
                raise HTTPException(422, "请移除偏好中的敏感信息")
            allowed = {"group_id", "scope", "instruction"}
            for flag in ("boundary_changed", "solo"):
                if flag in p and isinstance(p[flag], bool):
                    allowed.add(flag)
            if p["scope"] == "card":
                allowed.add("card_uid")
            if p["scope"] == "pattern":
                allowed.add("pattern_id")
                if p["pattern_id"] not in PATTERNS:
                    raise HTTPException(422, "请选择动效类型")
            if p.keys() != allowed or len(p["instruction"]) > 4000:
                raise HTTPException(422, "修改参数无效")
        if op == "continue":
            if (
                data["expected_version"] != s["version"]
                or data["target_revision_id"] != s["revision_id"]
            ):
                raise HTTPException(409)
            if s["state"] not in ("planning", "producing", "composing"):
                raise HTTPException(409)
            if w.store.root not in self.busy:
                self.schedule(w)
            return {"version": s["version"]}
        if op == "export":
            if (
                not s.get("cut")
                or data["expected_version"] != s["version"]
                or data["target_revision_id"] != s["revision_id"]
            ):
                raise HTTPException(409)
            try:
                return send(w, "export", {"digest": s["cut"]["export_digest"]}, "exporter", s)
            except Rejected as exc:
                raise HTTPException(exc.status, exc.detail) from exc
        res = super().command(data, request)
        if op == "edit" and p["scope"] == "once" and request.query_params.get("learn") == "true":
            from .auto_memory import learn_edit
            learn_edit(w, p, res["event_id"])
        self.sync(w)
        if (
            op in ("approve_plan", "edit", "repair_once", "retry", "undo", "unlock", "resume", "parallelize")
            and res["state"] in ("producing", "composing", "planning")
            and res["version"] > s["version"]
        ):
            self.schedule(w)
        return res

    def change_pref(self, w, data, request):
        prefs = self.sync(w)
        p = data["payload"]
        try:
            return prefs.change(p["preference_id"], data["op"].split("_")[0], p["version"])
        except (KeyError, ValueError, TypeError) as exc:
            raise HTTPException(409, "偏好已变化，请刷新") from exc

    def view(self, v, s, request):
        w = self.resolve_job(s["workflow_id"], request)
        root = w.store.root
        v["group_exports"] = group_exports.status_bundle(root, s)
        prefs = self.sync(w)
        brief = json.loads((root / "brief.json").read_bytes())
        status = root / "status.json"
        error = json.loads(status.read_bytes()).get("error") if status.exists() else None
        v.update(
            title=brief.get("title") or brief["text"][:38],
            direction=brief.get("direction", ""),
            timing_source=brief.get("timing_source", "estimated"),
            duration_ms=brief.get("duration_ms") or (brief["lines"][-1]["end_ms"] if brief.get("lines") else None),
            busy=root in self.busy,
            messages=[
                "原库关键词检索" if brief["index"] == "original" else ("增强检索" if brief["index"] == "enhanced" else "改写索引检索"),
                ("SRT 原始时间戳 · 全片按录音时长对齐" if brief.get("audio")
                 else "SRT 原始时间戳 · 无录音，仅可预览")
                if brief.get("timing_source") == "srt"
                else ("音轨总时长对齐，分句时间按字数估算" if brief.get("audio")
                      else "纯文本估时，仅可预览"),
            ],
        )
        if error:
            v["messages"].append(error)
        if s.get("plan"):
            v["messages"] += [s["plan"]["narrative_goal"], s["plan"]["style"]["description"]]
            v["messages"] += [x["reason"] for x in s["plan"]["decisions"]]
        if error or s.get("blocked_reason"):
            v["blocked_reason"] = error or s["blocked_reason"]
        evidence = {}
        from .progress import progress

        events = w.events()
        v["progress"] = progress(root, events, s)
        for event in events:
            if event["type"] == "retrieval":
                query = event["payload"]
                for item in query["candidates"]:
                    evidence[query["query_id"], item["candidate_id"]] = item
        from .reviews import decorate_reviews
        decorate_reviews(w, s, v["groups"])
        from .work_queue import pending
        phases = {task.attempt_id: phase for task, phase in pending(w)}
        for g in v["groups"]:
            group = s["groups"][g["group_id"]]
            if group.get("prior_result"):
                prior = group["prior_result"]["attempt_id"]
                g["prior_preview"] = f"/v4-group/{s['workflow_id']}/{prior}"
            g["retry_left"] = max(0, w.limit - group["tries"])
            g["waiting_for"] = [
                k for k in group["depends_on"] if s["groups"][k]["status"] != "completed"
            ]
            attempt = group.get("task", {}).get("attempt_id")
            if attempt:
                g["started_at"] = next(
                    (
                        e["at"]
                        for e in reversed(events)
                        if e["type"] == "dispatched" and e["payload"].get("attempt_id") == attempt
                    ),
                    None,
                )
                folder = root / attempt
                if group["status"] == "running":
                    phase = phases.get(attempt, "unknown")
                    g["work_phase"] = phase
                    g["work_attempt"] = attempt
                    g["phase"] = {"ready": "等待领取", "preparing": "准备素材与偏好",
                                  "sending": "正在请求 Codex", "waiting": "Codex 已接收请求",
                                  "rendering": "准备渲染", "recovering": "核对产物",
                                  "unknown": "执行结果待核对，未自动重发"}.get(phase, "等待状态更新")
                    if phase == "rendering" and (folder / "scene.json").is_file():
                        g["phase"] = "本机渲染中"
                        log = folder / "render.log"
                        if log.is_file():
                            with log.open("rb") as fp:
                                fp.seek(max(0, log.stat().st_size - 8192))
                                frames = re.findall(
                                    rb"(?:Capturing frame |frame )(\d+)[/ ](\d+)", fp.read()
                                )
                            if frames:
                                n, total = map(int, frames[-1])
                                g["phase"] += f" · {n} / {total} 帧"
                    if phase == "rendering" and (folder / "media/shot0.jpg").exists():
                        g["phase"] = "生成关键帧与保存预览"
                if group["status"] == "completed":
                    g["preview"] = f"/v4-group/{s['workflow_id']}/{attempt}"
                    g["attempt_id"] = attempt
                    try:
                        g["picks"] = json.loads((folder / "picks.json").read_bytes())
                    except (OSError, ValueError):
                        pass
            reason = g.get("blocked_reason") or ""
            stage = reason.split(".")[0]
            if stage == "render" and attempt:
                try:
                    log_tail = (root / attempt / "render.log").read_bytes()[-8192:]
                    if b"render_cancelled_by_sigint" in log_tail:
                        reason = "render.interrupted"
                except OSError:
                    pass
            labels = {
                "restore": "无法核对原源码，未重新调用 Codex。请通过修改意见重新制作",
                "recovery": "已放弃原尝试，重试可能再次调用 Codex",
                "prepare": "准备素材或偏好失败",
                "producer": "Codex 生成源码失败",
                "render": "本地渲染失败，已保存源码",
                "review": "导演审片未完成",
                "INVALID_INPUT": "旧版动作协议不兼容，请重试本组",
            }
            if stage in labels:
                g["blocked_reason"] = labels[stage] + " · " + reason
            if reason == "render.abandoned":
                g["blocked_reason"] = "已放弃原尝试，重试将校验并复用已保存的源码"
            if reason == "render.interrupted":
                g["blocked_reason"] = "本地渲染收到中断信号（SIGINT），源码已保存；重试时优先直接渲染"
            for card in g["cards"]:
                item = evidence.get((card["query_id"], card["candidate_id"]), {})
                media = item.get("evidence", {})
                card["preview"] = media.get("preview_url")
                card["poster"] = media.get("poster_url")
                card["source_author"] = media.get("source_author")
                card["actions"] = [a for a in item.get("actions", [])
                                   if a.get("index") in card.get("action_indices", [])]
                card["reason"] = next(
                    (
                        x["reason"]
                        for x in s["plan"]["decisions"]
                        if x["query_id"] == card["query_id"]
                    ),
                    "",
                )
            g["patterns"] = [{"pattern_id": k, "label": l} for k, l in PATTERNS.items()]
            ids = s["groups"][g["group_id"]]["shot_ids"]
            shots = [x for x in s["board"]["shots"] if x["shot_id"] in ids]
            g["segment_ids"] = list(dict.fromkeys(k for shot in shots for k in shot["segment_ids"]))
            g["description"] += " " + " / ".join(
                f"{x['start_ms'] / 1000:g}s " + ", ".join(a["action"] for a in x["actions"])
                for x in shots
            )
        v["preferences"] = [
            dict(x, rule=" · ".join(x["rule"].values()))
            for x in prefs.list()
            if x["status"] != "deleted"
            and (x["scope"] != "project" or x["workflow_id"] == s["workflow_id"])
        ]
        if s.get("cut"):
            v["preview"] = f"/v4-media/{s['workflow_id']}/{s['cut']['revision_id']}"
            v["exportable"] = bool(brief.get("audio") and not s["plan"]["style"].get("simulated"))


def install(app, root, **kwargs):
    host = Host(root, **kwargs)
    app.state.studio_v4 = host
    from .style_store import install_styles
    install_styles(app, host)
    from .group_media import install_group_media
    install_group_media(app, host)
    from .curated_library import install_curated
    install_curated(app, host)
    from .taste import install
    install(app, host)
    from . import memory
    memory.install(app, host, guard)
    from . import auto_memory
    auto_memory.install(app, host, guard)
    from . import analytics, experiments
    analytics.install(app, host, guard)
    experiments.install(app, host, guard)
    from . import benchmark
    benchmark.install(app, host, guard)
    from . import offline_checks
    offline_checks.install(app, host, guard)
    from . import eval_insights
    eval_insights.install(app, host, guard)

    @app.middleware("http")
    async def owner(request, call_next):
        if not request.url.path.startswith(("/studio-v4", "/v4-", "/v4/jobs/")):
            return await call_next(request)
        token = request.cookies.get(COOKIE, "")
        valid = bool(re.fullmatch("[a-f0-9]{64}", token))
        request.state.v4_owner = token if valid else secrets.token_hex(32)
        response = await call_next(request)
        if not valid:
            response.set_cookie(
                COOKIE, request.state.v4_owner, max_age=31536000, httponly=True, samesite="strict"
            )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/v4/jobs/{key}/timeline")
    def timeline(key: str, request: Request):
        from .timeline import replay

        guard(request)
        w = host._authorized(key, request)
        with w.store.tx(False) as db:
            return replay(db, w.scope)

    @app.post("/v4/jobs/{key}/group-exports")
    def export_groups(key: str, request: Request, body: group_exports.ExportRequest):
        guard(request)
        w = host._authorized(key, request)
        with host.export_lock:
            try:
                result = group_exports.export(w.store.root, w.snapshot(), body)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            except OSError as exc:
                raise HTTPException(500, "导出文件写入失败，请检查磁盘空间及目录权限") from exc
            result["status"] = group_exports.status_bundle(w.store.root, w.snapshot())
        return result

    from .reviews import Review, save_review

    @app.post("/v4/jobs/{key}/reviews")
    def review(key: str, request: Request, body: Review, learn: bool = False):
        guard(request)
        w = host._authorized(key, request)
        result = save_review(w, body)
        if learn:
            auto_memory.learn(w, result)
        return result

    @app.get("/v4-setup")
    def setup(request: Request):
        guard(request)
        cfg = get_settings()
        return {
            "draft_scope": hashlib.sha256(("draft:" + request.state.v4_owner).encode()).hexdigest(),
            "srt_import": True,
            "cards": library_count(cfg.db_path, "cards"),
            "profiles": library_count(cfg.db_path.with_name("card_retrieval.db"), "card_retrieval_profiles"),
        }

    @app.post("/v4-outline")
    def preview_outline(request: Request, data: OutlineRequest):
        guard(request)
        return input_outline(data.text, data.duration_ms, data.srt)

    @app.get("/v4-projects")
    def projects(request: Request):
        guard(request)
        owner = host.owner(request)
        results = []
        for f in sorted(owner.glob("*/brief.json"), key=lambda p: p.stat().st_mtime, reverse=True)[
            :50
        ]:
            try:
                brief = json.loads(f.read_bytes())
                title = brief.get("title") or brief["text"][:40]
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            results.append({"id": f.parent.name, "title": title})
        return results

    @app.post("/v4-audio")
    async def upload(request: Request, ext: str):
        guard(request)
        if ext not in ("wav", "mp3", "m4a"):
            raise HTTPException(422)
        parent = host.owner(request) / "audio"
        parent.mkdir(exist_ok=True, parents=True)
        file = parent / (uid() + "." + ext)
        try:
            with file.open("xb") as f:
                async for chunk in request.stream():
                    if f.tell() + len(chunk) > 100 * 1024 * 1024:
                        raise HTTPException(413)
                    f.write(chunk)
        except Exception:
            file.unlink(missing_ok=True)
            raise
        return {"id": file.name}

    @app.get("/v4-group/{key}/{attempt}")
    def group_preview(key: str, attempt: str, request: Request):
        w = host._authorized(key, request)
        for group in w.snapshot()["groups"].values():
            prior = group.get("prior_result") or {}
            if prior.get("attempt_id") == attempt and Workspace(w.store.root).verify(prior):
                return FileResponse(w.store.root / attempt / "media" / "preview.mp4", media_type="video/mp4")
            result = group.get("result") or {}
            if group["status"] == "completed" and result.get("attempt_id") == attempt:
                path = w.store.root / attempt / "media" / "preview.mp4"
                if Workspace(w.store.root).verify(result):
                    return FileResponse(path, media_type="video/mp4")
        raise HTTPException(404)

    @app.get("/v4-media/{key}/{revision}")
    def media(key: str, revision: str, request: Request, download: bool = False):
        w = host._authorized(key, request)
        s = w.snapshot()
        cut = s.get("cut")
        if not cut or cut["revision_id"] != revision or (download and s["state"] != "exported"):
            raise HTTPException(409)
        root = w.store.root
        if not Workspace(root).verify(cut):
            raise HTTPException(409)
        refs = json.loads(Workspace(root).evidence_path(cut).read_bytes())
        for n, h in refs.items():
            if h == cut["export_digest"]:
                return FileResponse(
                    root / n,
                    media_type="video/mp4",
                    filename="Perihelion.mp4" if download else None,
                )
        raise HTTPException(404)

    return host
