"""Render a self-contained scene in an isolated Hyperframes project."""

import json
import os
import shutil
import subprocess
from pathlib import Path

from ..runtime import assembly
from ..runtime.contracts import ProductionResult
from .production import Workspace


def render_scene(root, task, scene, *, assets=()):
    base = Path(
        os.environ.get("OPENMOTION_ROOT", Path(__file__).resolve().parents[4] / "openmotion")
    )
    cli = base / "node_modules/hyperframes/bin/hyperframes.mjs"
    gsap = base / "library/brand-kits/assets/gsap.min.js"
    shots = task.inputs["shots"]
    frames = assembly.frame(shots[-1]["end_ms"]) - assembly.frame(shots[0]["start_ms"])
    folder = root / task.attempt_id
    src = folder / "scene"
    media = folder / "media"
    src.mkdir(parents=True)
    media.mkdir()
    (folder / "scene.json").write_text(json.dumps(scene, ensure_ascii=False), encoding="utf8")
    if not all(isinstance(scene.get(k), str) for k in ("html", "css", "js")):
        raise ValueError("Expected html, css, js")
    shutil.copyfile(gsap, src / "gsap.min.js")
    from ..runtime.group_media import asset_path, scene_source

    source = scene_source(scene)
    assets = [a for a in assets if not a.get("folder_candidate") or a["src"] in source]
    copied = []
    for asset in assets:
        dest = src / asset["src"]
        dest.parent.mkdir(exist_ok=True)
        shutil.copyfile(asset_path(root, task.group_id, asset), dest)
        copied.append(dest)
    doc = f"""<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; media-src 'self'; font-src data:; base-uri 'none'; form-action 'none'">
<style>*{{box-sizing:border-box}}body{{margin:0;background:#121418;font-family:system-ui,sans-serif;color:white}}#scene{{width:960px;height:540px;position:relative;overflow:hidden}}
{scene["css"]}</style><script src="./gsap.min.js"></script></head><body>
<div id="scene" data-composition-id="main" data-width="960" data-height="540" data-start="0" data-duration="{frames / 30:.8f}">{scene["html"]}</div>
<script>window.__timelines=window.__timelines||{{}};const tl=gsap.timeline({{paused:true}});
{scene["js"]}
tl.to({{}},{{duration:{frames / 30:.8f}}},0);window.__timelines["main"]=tl;</script></body></html>"""
    (src / "index.html").write_text(doc, encoding="utf8")
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "HOME",
            "USERPROFILE",
            "TEMP",
            "TMP",
            "LOCALAPPDATA",
            "APPDATA",
            "COMSPEC",
            "PATHEXT",
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "HYPERFRAMES_BROWSER_PATH",
        }
    }
    chrome = Path.home() / "AppData/Local/Google/Chrome/Application/chrome.exe"
    if chrome.exists():
        env.setdefault("HYPERFRAMES_BROWSER_PATH", str(chrome))
    env.update(
        DOTNET_CLI_TELEMETRY_OPTOUT="1",
        VSCODE_TELEMETRY_LEVEL="off",
        OTEL_SDK_DISABLED="true",
        APPLICATIONINSIGHTS_DISABLE_TELEMETRY="true",
        DO_NOT_TRACK="1",
        HYPERFRAMES_NO_TELEMETRY="1",
    )
    if assets:
        env["PRODUCER_EXPERIMENTAL_FAST_CAPTURE"] = "false"
    video = media / "preview.mp4"
    cmd = [
        "node",
        str(Path(__file__).with_name("offline.cjs").resolve()),
        str(base.resolve()),
        env.get("HYPERFRAMES_BROWSER_PATH", str(chrome)),
        str(frames),
        str(video.resolve()),
    ]
    if assets or os.environ.get("PERIHELION_RENDER_BACKEND", "hyperframes") == "hyperframes":
        cmd = ["node", str(cli), "render", ".", "--fps", "30", "--resolution", "1080p", "-o", str(video.resolve())]
    with (folder / "render.log").open("wb") as log:
        subprocess.run(
            cmd,
            cwd=src,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=1200,
            check=True,
        )
    stream = next(v for v in assembly.probe(video) if v["codec_type"] == "video")
    if (stream["width"], stream["height"]) != assembly.OUTPUT_SIZE or abs(
        int(stream["nb_frames"]) - frames
    ) > 1:
        raise ValueError("Unexpected dimensions or duration")
    keys = []
    for i, shot in enumerate(shots):
        key = media / f"shot{i}.jpg"
        ms = (shot["start_ms"] + shot["end_ms"]) / 2 - shots[0]["start_ms"]
        assembly.run(
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            str(ms / 1000),
            "-i",
            str(video),
            "-frames:v",
            "1",
            str(key),
        )
        keys.append(key)
    files = [src / "index.html", src / "gsap.min.js", folder / "scene.json", video, *keys, *copied]
    hashes = {x.relative_to(root).as_posix(): assembly.sha(x) for x in files}
    result = ProductionResult(
        schema="production_result.v1",
        attempt_id=task.attempt_id,
        input_digest=task.input_digest,
        status="completed",
        source_artifact_id=assembly.sha(src / "index.html"),
        preview_artifact_id=assembly.sha(video),
        keyframes=[assembly.sha(x) for x in keys],
        checks={"decoded": True, "timing": True},
    ).wire()
    return Workspace(root)._record(result, hashes)
