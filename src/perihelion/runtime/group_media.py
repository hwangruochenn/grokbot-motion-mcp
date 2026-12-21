"""Local, project-owned files attached to individual Studio production groups."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from threading import Lock
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

FORMATS = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "webp": "image/webp", "gif": "image/gif", "mp4": "video/mp4",
    "webm": "video/webm", "mov": "video/quicktime",
}
MAX_BYTES = 150 * 1024 * 1024


PLAN_LOCK = Lock()


class Assignment(BaseModel):
    files: list[str]
    note: str = Field(max_length=8000)


class AssetPlan(BaseModel):
    version: int
    groups: dict[str, Assignment]


class FolderPlan(BaseModel):
    path: str
    guide: str = "使用说明.md"


def read_assets(folder):
    return [json.loads(p.read_bytes()) for p in sorted(folder.glob("*.json"))]


def read_plan(root):
    path = root / "asset-plan.json"
    return json.loads(path.read_bytes()) if path.exists() else {"version": 0, "groups": {}}


def list_assets(root, group, plan=None):
    rows = read_assets(root / "group_assets" / group)
    plan = read_plan(root) if plan is None else plan
    ids = set(plan["groups"].get(group, {}).get("files", ()))
    folder = plan.get("folder", {})
    folder_ids = set(folder.get("files", ()))
    recommended = set(folder.get("groups", {}).get(group, {}).get("files", ()))
    if ids or folder_ids:
        rows.extend(dict(a, shared=True, folder_candidate=a["id"] in folder_ids and a["id"] not in ids,
                         recommended=a["id"] in recommended or a["id"] in ids)
                    for a in read_assets(root / "project_assets") if a["id"] in ids | folder_ids)
        rows.sort(key=lambda a: (a.get("folder_candidate", False) and not a.get("recommended"), a["name"]))
    return rows


def asset_path(root, group, row):
    folder = root / "project_assets" if row.get("shared") else root / "group_assets" / group
    return folder / row["file"]


def folder_notes(plan, group):
    folder = plan.get("folder", {})
    entry = folder.get("groups", {}).get(group)
    return entry.get("note", "") if entry is not None else folder.get("note", "")


def split_guide(guide, groups, rows):
    """Recognize common numbered Markdown headings, leaving interpretation to Codex."""
    numbered = {}
    current = None
    for line in guide.splitlines():
        match = re.match(r"^\s*(?:#+\s*)?(?:\*\*)?(?:第\s*0*(\d+)\s*组|group[_ -]?0*(\d+)|0*(\d+)\s*组)", line, re.IGNORECASE)
        if match:
            current = int(next(x for x in match.groups() if x is not None))
            numbered.setdefault(current, []).append(line)
        elif re.match(r"^#{1,2}\s", line):
            current = None
        elif current is not None:
            numbered[current].append(line)
    result = {}
    for number, group in enumerate(groups, 1):
        # Exported material guides use chronological storyboard ordinals, not ID suffixes.
        note = "\n".join(numbered.get(number, [])).strip() if numbered else guide
        norm = note.lower().replace("\\", "/")
        quoted = re.findall(r"`([^`\n]+)`", norm)
        matches = []
        for row in rows:
            name = row["name"].lower()
            if name in norm or Path(name).name in norm or any(
                "/" in token and name.startswith(token) for token in quoted
            ):
                matches.append(row["id"])
        result[group] = {"note": note, "files": matches}
    return result


def import_folder(root, directory, guide_name, groups):
    """Copy one explicitly selected local package into the project's media store."""
    directory = Path(directory).expanduser()
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("请输入存在的本机素材文件夹绝对路径")
    directory = directory.resolve()
    if root.resolve().is_relative_to(directory):
        raise ValueError("请选择独立素材文件夹，避免扫描工作台项目自身")
    guide = (directory / guide_name).resolve()
    if not guide.is_relative_to(directory) or not guide.is_file() or guide.suffix.lower() not in (".md", ".txt"):
        raise ValueError("在素材目录内找不到指定的 Markdown 或 TXT 使用说明")
    note = guide.read_text(encoding="utf-8-sig")
    target = root / "project_assets"
    target.mkdir(parents=True, exist_ok=True)
    rows = []
    for folder, dirs, files in os.walk(directory, followlinks=False):
        base = Path(folder)
        dirs[:] = sorted(d for d in dirs if not (base / d).is_symlink() and not (base / d).is_junction())
        for name in sorted(files):
            path = base / name
            ext = path.suffix.lower().lstrip(".")
            if ext not in FORMATS or path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(directory):
                continue
            rel = path.relative_to(directory).as_posix()
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            asset_id = hashlib.sha256((rel + "\n" + digest).encode("utf8")).hexdigest()
            file = f"{asset_id}.{ext}"
            row = {"id": asset_id, "name": rel, "file": file, "type": FORMATS[ext],
                       "size": path.stat().st_size, "src": "assets/" + file}
            if not (target / file).exists():
                temp = target / (uuid4().hex + ".tmp")
                try:
                    shutil.copyfile(path, temp)
                    os.replace(temp, target / file)
                finally:
                    temp.unlink(missing_ok=True)
            if not (target / (asset_id + ".json")).exists():
                temp = target / (uuid4().hex + ".tmp")
                try:
                    temp.write_text(json.dumps(row, ensure_ascii=False), encoding="utf8")
                    os.replace(temp, target / (asset_id + ".json"))
                finally:
                    temp.unlink(missing_ok=True)
            rows.append(row)
    folder_plan = {"path": str(directory), "guide": guide.relative_to(directory).as_posix(),
                       "note": note, "files": [a["id"] for a in rows],
                       "groups": split_guide(note, groups, rows)}
    with PLAN_LOCK:
        current = read_plan(root)
        current["version"] += 1
        current["folder"] = folder_plan
        temp = root / ("asset-plan-" + uuid4().hex + ".tmp")
        try:
            temp.write_text(json.dumps(current, ensure_ascii=False), encoding="utf8")
            os.replace(temp, root / "asset-plan.json")
        finally:
            temp.unlink(missing_ok=True)
    return current


def scene_source(scene):
    return re.sub(r"<!--.*?-->", "", scene.get("html", ""), flags=re.DOTALL) + "\n" + scene.get("css", "") + "\n" + scene.get("js", "")


def record_picks(root, attempt, assets, scene):
    """Record model explanations and source references for the rendered version."""
    html = scene.get("html", "")
    note = re.search(r"<!--\s*PICKS\s*[:：](.*?)-->", html, re.DOTALL | re.IGNORECASE)
    source = scene_source(scene)
    audit = {
        "items": [{"name": a["name"], "referenced": a["src"] in source} for a in assets],
        "reason": note.group(1).strip()[:8000] if note else "",
    }
    path = root / attempt / "picks.json"
    path.write_text(json.dumps(audit, ensure_ascii=False), encoding="utf8")


async def save_asset(folder, request, name):
    ext = Path(name).suffix.lower().lstrip(".")
    if ext not in FORMATS:
        raise HTTPException(415, "支持 PNG、JPEG、WebP、GIF、MP4、WebM 和 MOV")
    folder.mkdir(parents=True, exist_ok=True)
    asset_id = uuid4().hex
    file = f"{asset_id}.{ext}"
    temp = folder / (asset_id + ".tmp")
    size = 0
    try:
        with temp.open("xb") as stream:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise HTTPException(413, "单个文件最多 150 MB")
                stream.write(chunk)
        if not size:
            raise HTTPException(422, "文件为空")
        if FORMATS[ext].startswith("video/"):
            from ..runtime.assembly import probe
            try:
                if not any(s["codec_type"] == "video" for s in probe(temp)):
                    raise ValueError("missing video stream")
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                raise HTTPException(422, "无法读取该视频，请试用 MP4") from exc
        row = {"id": asset_id, "name": Path(name).name[:200], "file": file, "type": FORMATS[ext],
                   "size": size, "src": "assets/" + file}
        os.replace(temp, folder / file)
        temp.write_text(json.dumps(row, ensure_ascii=False), encoding="utf8")
        os.replace(temp, folder / (asset_id + ".json"))
        return row
    finally:
        temp.unlink(missing_ok=True)

def install_group_media(app, host):
    def authorize(key, request):
        from .creator import guard
        guard(request)
        return host._authorized(key, request)

    def resolve(key, group, request):
        workflow = authorize(key, request)
        if group not in workflow.snapshot()["groups"]:
            raise HTTPException(404, "制作组不存在")
        return workflow.store.root

    @app.get("/v4-assets/{key}/{group}")
    def listing(key: str, group: str, request: Request):
        return list_assets(resolve(key, group, request), group)

    @app.post("/v4-assets/{key}/{group}")
    async def upload(key: str, group: str, request: Request, name: str):
        root = resolve(key, group, request)
        return await save_asset(root / "group_assets" / group, request, name)

    @app.get("/v4-asset-plan/{key}")
    def get_plan(key: str, request: Request):
        return read_plan(authorize(key, request).store.root)

    @app.post("/v4-asset-plan/{key}/folder")
    def bind_folder(key: str, request: Request, payload: FolderPlan):
        workflow = authorize(key, request)
        try:
            state = workflow.snapshot()
            groups = [g["group_id"] for g in (state.get("board") or {}).get("groups", [])]
            return import_folder(workflow.store.root, payload.path, payload.guide, groups)
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/v4-asset-plan/{key}/files")
    async def upload_project(key: str, request: Request, name: str):
        root = authorize(key, request).store.root
        return await save_asset(root / "project_assets", request, name)

    @app.post("/v4-asset-plan/{key}")
    def apply_plan(key: str, request: Request, payload: AssetPlan):
        workflow = authorize(key, request)
        root = workflow.store.root
        groups = workflow.snapshot()["groups"]
        known = {x["id"] for x in read_assets(root / "project_assets")}
        for group, item in payload.groups.items():
            if group not in groups or not set(item.files) <= known or not item.note.strip():
                raise HTTPException(422, "素材清单包含无效组号、文件或使用说明")
        with PLAN_LOCK:
            current = read_plan(root)
            if current["version"] != payload.version:
                raise HTTPException(409, "素材清单已更新，请刷新后重试")
            current["version"] += 1
            current["groups"].update({k: v.model_dump() for k, v in payload.groups.items()})
            temp = root / ("asset-plan-" + uuid4().hex + ".tmp")
            try:
                temp.write_text(json.dumps(current, ensure_ascii=False), encoding="utf8")
                os.replace(temp, root / "asset-plan.json")
            finally:
                temp.unlink(missing_ok=True)
            return current

    @app.get("/v4-assets/{key}/{group}/{asset_id}")
    def preview(key: str, group: str, asset_id: str, request: Request):
        # Native image and video elements cannot set the custom Studio header.
        workflow = host._authorized(key, request)
        if group not in workflow.snapshot()["groups"]:
            raise HTTPException(404)
        root = workflow.store.root
        row = next((x for x in list_assets(root, group) if x["id"] == asset_id), None)
        if not row:
            raise HTTPException(404)
        return FileResponse(asset_path(root, group, row), media_type=row["type"],
                            headers={"X-Content-Type-Options": "nosniff"})
