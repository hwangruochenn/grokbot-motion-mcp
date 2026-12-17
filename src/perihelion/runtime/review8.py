"""Studio review controller. One process shares creator.lock and creator.running."""

import hashlib
import json
import time
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from perihelion.projects.alignment import Subtitle, render_srt
from perihelion.studio_media import resolve_card_media

from . import assembly as a
from . import creator as c
from .assembly_agent import Director
from .pipeline import Lexical
from .store import uid

router = APIRouter()


def provider():
    s = c.get_settings()
    if s.intent_api_key or (
        s.embed_api_key
        and (s.intent_base_url or s.embed_base_url).rstrip("/") == s.embed_base_url.rstrip("/")
    ):
        return s.intent_model
    return None


def event(d, t, p=None, actor="user", **payload):
    p = p or {}
    d.setdefault("outbox", []).append(
        {
            "schema_version": "studio_event.v1",
            "event_id": uid(),
            "project_id": d["id"],
            "job_id": d["id"],
            "workflow_run_id": d["workflow_run_id"],
            "segment_id": p.get("segment_id"),
            "revision_id": p.get("revision_id"),
            "parent_revision_id": p.get("parent_revision_id"),
            "actor": actor,
            "type": t,
            "at": datetime.now(UTC).isoformat(),
            "payload": payload,
        }
    )


def identify(p, parents=None):
    p.update(
        segment_id=uid(),
        revision_id=uid(),
        retrieval_id=uid(),
        revision=1,
        locked=False,
        parent_segment_ids=parents or [],
    )


def migrate(d):
    if "workflow_run_id" in d:
        return
    d.update(
        workflow_run_id=uid(),
        manifest_revision=1,
        legacy_snapshot=not d.get("studio8"),
        assets=d.get("assets", []),
        rough=d["stage"] == 4 + len(d["parts"]),
    )
    start = 0
    for i, p in enumerate(d["parts"]):
        identify(p)
        p.update(start_ms=start, source_ids=[i + 1])
        start += p["ms"]
        event(
            d,
            "retrieval_completed",
            p,
            "system",
            retrieval_id=p["retrieval_id"],
            legacy_snapshot=d["legacy_snapshot"],
        )
    event(
        d,
        "legacy_snapshot" if d["legacy_snapshot"] else "project_created",
        actor="system",
        parent_project_id=d["brief"].get("parent_project_id"),
    )


def snapshot(root, p):
    path = root / (p["revision_id"] + ".json")
    if not path.exists():
        path.write_bytes(a.encode(p))


def revise(d, p, root):
    snapshot(root, p)
    p.update(parent_revision_id=p["revision_id"], revision_id=uid(), revision=p["revision"] + 1)
    event(d, "revision_created", p)


def invalidate(d):
    d["manifest_revision"] += 1
    if d.get("delivery"):
        d.setdefault("exports", []).append(d.pop("delivery"))
    d.pop("rough", None)


def freeze(d, root, silent):
    def media(name):
        return {"artifact_id": name, "sha256": a.sha(a.path_for(root, name))}

    parts = []
    lines = []
    for p in d["parts"]:
        if not p["locked"] or not p.get("path"):
            raise ValueError("请先预览并锁定全部分镜")
        card = p["cards"][p["choice"]]
        sources = [source for shot in p["board"]["shots"] for source in shot.get("sources", [])]
        used = sorted({j for source in sources for j in source["indices"]})
        if any(source["ref"] != "R1" for source in sources) or not set(used) <= set(
            card["hit"]["indices"]
        ):
            raise ValueError("动作来源与已选参考范围不一致，请重新编排")
        start = p["start_ms"]
        end = start + p["ms"]
        clip = media(p["path"])
        if clip["sha256"] != p["locked_sha"]:
            raise ValueError("锁定片段发生变化，请重新审核")
        parts.append(
            a.Segment(
                **clip,
                segment_id=p["segment_id"],
                revision_id=p["revision_id"],
                start_ms=start,
                end_ms=end,
                source_out_ms=p["ms"],
                approved=True,
                locked=True,
                direction=p.get("direction", ""),
                source_actions=[
                    {
                        "card_uid": card["uid"],
                        "version_hash": card["content_hash"],
                        "action_indices": used,
                        "mode": card["hit"]["mode"]
                        if used == card["hit"]["indices"]
                        else "partial",
                        "retrieval_id": p["retrieval_id"],
                        "candidate_id": card["hit"]["id"],
                    }
                ]
                if used
                else [],
                actions=p["plan"]["actions"],
            )
        )
        last = start
        for text, at in p["context"]["summary"]["subtitles"]:
            lines.append(
                Subtitle(id="S" + str(len(lines) + 1), text=text, start_ms=last, end_ms=start + at)
            )
            last = start + at
    name = f"captions_{d['manifest_revision']}.srt"
    content = render_srt(lines).encode()
    if not (root / name).exists():
        (root / name).write_bytes(content)
    if (root / name).read_bytes() != content:
        raise ValueError("字幕摘要不符")
    voice = d.get("voice")
    if not voice and not silent:
        raise ValueError("无录音，请明确选择无声导出")
    m = a.Request(
        project_id=d["id"],
        workflow_run_id=d["workflow_run_id"],
        manifest_revision=d["manifest_revision"],
        assembly_id="r" + str(d["manifest_revision"]),
        segments=parts,
        audio=media(voice) if voice else None,
        silent=silent,
        base=media(voice) if voice and voice.endswith((".mp4", ".mov")) else None,
        subtitles=media(name),
        assets=[media(x) for x in d["assets"]],
        style={
            "background": "#122539",
            "font_license": "未知，发布前请核实；不分发字体",
            "note": d["brief"]["note"],
            "timing": "SRT" if d["brief"].get("srt") else "estimated",
        },
    )
    a.files(root, m)
    return m


class Command(BaseModel):
    version: int
    op: Literal[
        "open",
        "view",
        "play",
        "edit",
        "retry",
        "undo",
        "split",
        "merge",
        "lock",
        "unlock",
        "local",
        "agent",
        "package",
        "commit",
        "revoke",
        "rough",
    ]
    index: int = Field(default=0, ge=0)
    choice: int = Field(default=0, ge=0)
    labels: list[str] = []
    focus: int = 0
    intent: str = ""
    hint: str = ""
    direction: str = Field(default="", max_length=400)
    variant: int = -1
    split_at: int = 0
    boundary_ms: int = 0
    silent: bool = False
    authorize_model: str = ""
    digest: str = ""
    preview: str = "current"


def change(root, d, p, x):
    i = x.index
    if p["locked"] and x.op != "unlock":
        raise ValueError("请先解锁")
    if x.op == "unlock":
        p["locked"] = False
        event(d, "segment_unlocked", p)
    elif x.op == "lock":
        if not p.get("path") or p.get("failure"):
            raise ValueError("请先生成有效预览")
        p.update(locked=True, locked_sha=a.sha(a.path_for(root, p["path"])))
        snapshot(root, p)
        event(d, "plan_approved", p)
    elif x.op in ("split", "merge"):
        group = d["parts"][i : i + (2 if x.op == "merge" else 1)]
        if x.op == "merge" and (len(group) != 2 or group[1]["locked"]):
            raise ValueError("下一段不存在或已锁定")
        text = "".join(q["text"] for q in group)
        ms = sum(q["ms"] for q in group)
        chunks = [(text, ms)]
        if x.op == "split":
            if not 0 < x.split_at < len(text) or not 0 < x.boundary_ms < ms:
                raise ValueError("检查拆分字数和时间")
            chunks = [(text[: x.split_at], x.boundary_ms), (text[x.split_at :], ms - x.boundary_ms)]
        start = p["start_ms"]
        new = []
        for q in group:
            snapshot(root, q)
        for text, ms in chunks:
            if ms < 1000:
                raise ValueError("每段至少 1 秒")
            item = c.local(text, d["brief"]["note"]).model_dump()
            identify(item, [q["segment_id"] for q in group])
            item.update(
                ms=ms, start_ms=start, source_ids=[j for q in group for j in q["source_ids"]]
            )
            new.append(item)
            event(d, "segment_revised", item, parents=item["parent_segment_ids"])
            start += ms
        d["parts"][i : i + len(group)] = new
        d["structural_undo"] = {"index": i, "old": group, "new": [q["revision_id"] for q in new]}
    elif x.op == "undo":
        if p.get("parent_revision_id"):
            old = json.loads((root / (p["parent_revision_id"] + ".json")).read_bytes())
            revise(d, p, root)
            old.update(
                revision_id=p["revision_id"],
                revision=p["revision"],
                parent_revision_id=p["parent_revision_id"],
                locked=False,
            )
            d["parts"][i] = old
        else:
            u = d.get("structural_undo")
            if not u:
                raise ValueError("没有可撤销的版本")
            j = u["index"]
            group = d["parts"][j : j + len(u["new"])]
            if (
                p not in group
                or any(q["locked"] for q in group)
                or [q["revision_id"] for q in group] != u["new"]
            ):
                raise ValueError("分镜已变化")
            d["parts"][j : j + len(group)] = d.pop("structural_undo")["old"]
        event(d, "revision_undone", p)
    elif x.op in ("edit", "retry"):
        revise(d, p, root)
        if x.op == "edit":
            if x.choice >= len(p.get("cards", [])):
                raise ValueError("请重试检索")
            if x.choice != p["choice"]:
                event(
                    d,
                    "reference_attached",
                    p,
                    **{
                        "from": p["choice"],
                        "to": x.choice,
                        "reason": x.direction or None,
                        "retrieval_id": p["retrieval_id"],
                        "mode": p["cards"][x.choice]["hit"]["mode"],
                        "action_indices": p["cards"][x.choice]["hit"]["indices"],
                    },
                )
            changed = x.intent != p["intent"] or x.hint != p.get("hint", "")
            if changed:
                event(d, "intent_corrected", p, intent=x.intent, hint=x.hint)
                for k in ("snapshot", "query", "cards", "ranking"):
                    p.pop(k, None)
                p["retrieval_id"] = uid()
            p.update(
                labels=x.labels,
                focus=x.focus,
                choice=x.choice,
                intent=x.intent,
                hint=x.hint,
                direction=x.direction,
            )
            c.validate(p)
            if x.variant >= 0:
                if changed or x.variant >= len(p.get("options", [])):
                    raise ValueError("方案失效")
                before = json.loads((root / (p["parent_revision_id"] + ".json")).read_bytes())
                if (
                    any(before.get(k) != p.get(k) for k in ("choice", "labels", "focus"))
                    or before.get("direction", "") != x.direction
                ):
                    raise ValueError("修改内容后请先重新编排")
                p.update(p["options"][x.variant])
            else:
                for k in ("board", "plan", "options", "context"):
                    p.pop(k, None)
        for k in ("events", "path", "failure"):
            p.pop(k, None)
        event(d, "segment_revised", p)
    invalidate(d)


def work(root, d, x):
    key = d["id"]
    p = d["parts"][x.index]
    start = time.monotonic()
    try:
        if x.op in ("local", "agent", "package"):
            delivery = d["delivery"]
            m = a.Request.model_validate(delivery["request"])
            folder = root / m.assembly_id
            folder.mkdir(exist_ok=True)
            (folder / "request.json").write_bytes(a.encode(m.model_dump()))
            a.package(root, m, folder)
            delivery["package"] = True
            if x.op != "package":
                director = Director(c.get_settings()) if x.op == "agent" else None
                result = a.compose(root, m, folder, director)
                if director:
                    result["calls"] = director.calls
                delivery["result"] = result
                (folder / "result.json").write_bytes(a.encode(result))
                if result["errors"]:
                    raise ValueError(str(result["errors"]))
                event(d, "export_verified", actor="system", **result)
        elif x.op == "rough":
            c.join_parts(root, d)
            d["rough"] = True
        else:
            sub = dict(d, parts=[p], brief=dict(d["brief"]))
            if p.get("hint"):
                sub["brief"]["note"] += " " + p["hint"]
            if not p.get("cards"):
                c.retrieve(sub)
                c.rerank(sub)
                event(d, "retrieval_completed", p, "system", retrieval_id=p["retrieval_id"])
            sub["brief"]["note"] = p.get("direction") or d["brief"]["note"]
            if not p.get("segment"):
                sub["brief"]["planner"] = "rules"
            if p.get("direction"):
                sub["brief"]["style"] = -1
            if not p.get("plan"):
                c.plan_part(sub, p, 0)
            c.render_part(root, d, x.index)
            p.pop("failure", None)
    except Exception as exc:  # noqa: BLE001 - persist failed background work
        d["error"] = (
            str(exc)[:300]
            if isinstance(exc, ValueError)
            else type(exc).__name__ + " 请检查媒体或模型配置并重试"
        )
        if x.op in ("edit", "retry"):
            p["failure"] = d["error"]
        event(
            d,
            "assembly_failed" if x.op in ("local", "agent", "package") else "preview_failed",
            p,
            "system",
            error=d["error"],
        )
    finally:
        with c.lock:
            try:
                if c.load_job(key)["version"] == d["version"]:
                    d["log"].append(
                        {
                            "stage": x.op,
                            "seconds": round(time.monotonic() - start, 2),
                            "error": d["error"],
                        }
                    )
                    d["version"] += 1
                    c.save(d)
            finally:
                c.running.discard(key)


def state(d):
    root = c.location(d["id"])
    out = c.public(d)
    out["agent"] = provider()
    out["parts"] = []
    for p in d["parts"]:
        q = {k: v for k, v in p.items() if k not in ("snapshot", "context", "segment", "plan")}
        if p.get("parent_revision_id"):
            q["previous"] = bool(
                json.loads((root / (p["parent_revision_id"] + ".json")).read_bytes()).get("path")
            )
        out["parts"].append(q)
    for k in ("outbox", "exports", "structural_undo"):
        out.pop(k, None)
    return out


@router.get("/review")
def page():
    return FileResponse(Path(__file__).with_name("review8.html"))


@router.get("/m8/{key}")
def read(key: str):
    return state(c.load_job(key))


@router.post("/m8/{key}")
def command(key: str, x: Command, request: Request, bg: BackgroundTasks):
    c.guard(request)
    with c.lock:
        d = c.load_job(key)
        root = c.location(key)
        if key in c.running or d["version"] != x.version:
            raise HTTPException(409, "状态已变化，请刷新")
        if d["stage"] < 3 or x.index >= len(d["parts"]):
            raise HTTPException(409, "请先完成选卡")
        if x.op == "open":
            if "workflow_run_id" not in d:
                migrate(d)
                d["version"] += 1
                c.save(d)
            return state(d)
        if "workflow_run_id" not in d:
            raise HTTPException(409)
        p = d["parts"][x.index]
        try:
            if x.op in ("view", "play"):
                if x.op == "view":
                    if x.choice >= len(p.get("cards", [])):
                        raise ValueError("候选失效")
                    card = p["cards"][x.choice]
                    event(
                        d,
                        "candidate_viewed",
                        p,
                        retrieval_id=p["retrieval_id"],
                        candidate_id=card["hit"]["id"],
                        card_uid=card["uid"],
                    )
                else:
                    event(d, "preview_selected", p, preview=x.preview)
                c.save(d)
                return {"ok": True}
            d["error"] = ""
            if x.op in ("local", "package", "agent"):
                if x.op == "agent" and (not provider() or x.authorize_model != provider()):
                    raise ValueError("未配置或未授权合成 Agent")
                m = freeze(d, root, x.silent)
                prev = d.get("delivery", {})
                if (
                    prev.get("request") == m.model_dump()
                    and prev.get("result", {}).get("status") == "export_verified"
                ):
                    return state(d)
                d["delivery"] = {"request": m.model_dump(), "mode": x.op}
                event(d, "assembly_requested", mode=x.op, assembly_id=m.assembly_id)
            elif x.op in ("commit", "revoke"):
                delivery = d.get("delivery", {})
                result = delivery.get("result", {})
                if (
                    result.get("status") != "export_verified"
                    or result["request_sha256"] != x.digest
                ):
                    raise ValueError("请选择已核验版本")
                if x.op == "commit":
                    m = freeze(d, root, not d.get("voice"))
                    if (
                        hashlib.sha256(a.encode(m.model_dump())).hexdigest() != x.digest
                        or a.sha(a.path_for(root, result["artifact_id"])) != result["sha256"]
                    ):
                        raise ValueError("版本冲突，请重新核验")
                if bool(delivery.get("committed")) == (x.op == "commit"):
                    return state(d)
                delivery["committed"] = x.op == "commit"
                event(
                    d, "export_committed" if delivery["committed"] else "export_revoked", **result
                )
            elif x.op == "rough":
                if not all(q.get("path") for q in d["parts"]):
                    raise ValueError("请先生成所有片段")
            else:
                change(root, d, p, x)
            d["version"] += 1
            c.save(d)
            if x.op in ("retry", "edit", "local", "agent", "package", "rough"):
                c.running.add(key)
                bg.add_task(work, root, deepcopy(d), x)
            return state(d)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.get("/m8/{key}/media/{kind}")
def media(key: str, kind: str, index: int = 0):
    with c.lock:
        d = c.load_job(key)
        root = c.location(key)
        if not 0 <= index < len(d["parts"]):
            raise HTTPException(404)
        p = d["parts"][index]
        delivery = d.get("delivery", {})
        result = delivery.get("result", {})
        if kind == "previous" and p.get("parent_revision_id"):
            p = json.loads((root / (p["parent_revision_id"] + ".json")).read_bytes())
        if kind == "zip" and delivery.get("package"):
            return FileResponse(
                root / delivery["request"]["assembly_id"] / "handoff.zip", filename="handoff.zip"
            )
        name = None
        if kind == "rough" and d.get("rough"):
            name = "preview.mp4"
        if kind in ("current", "previous"):
            name = p.get("path")
        if kind in ("final", "download") and result.get("status") == "export_verified":
            name = result["artifact_id"]
            if kind == "download":
                if (
                    not delivery.get("committed")
                    or key in c.running
                    or a.sha(a.path_for(root, name)) != result["sha256"]
                ):
                    raise HTTPException(409)
                event(d, "download", assembly_id=result["assembly_id"])
                c.save(d)
        if not name:
            raise HTTPException(404)
        return FileResponse(
            a.path_for(root, name), filename="Perihelion.mp4" if kind == "download" else None
        )


@router.get("/m8/{key}/cards/{index}")
def cards(key: str, index: int):
    p = c.load_job(key)["parts"][index]
    if not p.get("cards"):
        return []
    library = Lexical()
    return [
        resolve_card_media(
            c.get_settings().studio_media_root, library.get_card(q["uid"], q["content_hash"])
        )
        for q in p["cards"]
    ]


@router.get("/studio-models")
def models():
    s = c.get_settings()
    return [s.intent_model, s.embed_model]


@router.post("/m8/{key}/import/{role}")
async def upload(key: str, role: Literal["voice", "asset"], ext: str, request: Request):
    c.guard(request)
    root = c.location(key)
    if (
        ext not in (("png", "jpg") if role == "asset" else ("mov", "mp4", "wav", "mp3", "m4a"))
        or not root.exists()
    ):
        raise HTTPException(422)
    name = uid() + "." + ext
    path = root / name
    keep = False
    try:
        with path.open("xb") as f:
            async for block in request.stream():
                if f.tell() + len(block) > 512 * 1024**2:
                    raise HTTPException(413)
                f.write(block)
        from starlette.concurrency import run_in_threadpool

        streams = await run_in_threadpool(a.probe, path)
        if not any(v["codec_type"] == ("audio" if role == "voice" else "video") for v in streams):
            raise HTTPException(422)
        with c.lock:
            d = c.load_job(key)
            if d["stage"] or key in c.running:
                raise HTTPException(409)
            if role == "asset":
                d.setdefault("assets", []).append(name)
            else:
                d["voice"] = name
            d["version"] += 1
            c.save(d)
            keep = True
            return c.public(d)
    except (OSError, c.subprocess.SubprocessError) as exc:
        raise HTTPException(422, "无法识别媒体") from exc
    finally:
        if not keep:
            path.unlink(missing_ok=True)


@router.get("/review.css")
def style():
    from fastapi.responses import Response

    html = Path(__file__).with_name("creator.html").read_text("utf8")
    return Response(html.split("<style>")[1].split("</style>")[0], media_type="text/css")
