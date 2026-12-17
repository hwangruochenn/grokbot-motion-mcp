"""python -m perihelion.motion --out <fresh-directory>"""

import argparse
import json
from pathlib import Path

import httpx

from perihelion.config import get_settings
from perihelion.projects.intent_analysis import IntentModel

from .examples import DEMOS, demo
from .inputs import project_context
from .planner import compile_plan, offline, online
from .preview import video
from .review import review


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf8")


def read(path):
    return path.read_text(encoding="utf-8-sig")


def build(ctx, out, model=None, root=None, style=None):
    group = out / ctx.key
    group.mkdir()
    save(group / "context.json", ctx.model_dump())
    if style:
        save(group / "style.json", style.model_dump())
    trace = []
    if model:
        try:
            rows = online(ctx, model, trace)
        finally:
            save(group / "calls.json", trace)
    else:
        rows = []
        for v in range(3):
            b, c = offline(ctx, v)
            rows.append((b, c, compile_plan(ctx, b, c)))
    items = []
    for v, row in enumerate(rows):
        if row is None:
            print(f"{'ABC'[v]} 案未通过，详见 calls.json")
            continue
        b, c, plan = row
        prefix = group / str(v + 1)
        study = (
            not style
            and not model
            and root is None
            and v == 0
            and ctx.key in ("memory", "tools", "overview")
        )
        path = prefix.with_suffix(".mp4")
        save(
            prefix.with_suffix(".json"),
            {
                "board": b.model_dump(),
                "creative": c.model_dump(),
                "plan": plan.model_dump(),
                "preview_style": style.family
                if style
                else "directory-study"
                if study
                else "jade-01",
            },
        )
        keys = video(ctx, plan, path, root, study, style)
        save(group / f"{v + 1}-frames.json", keys)
        items.append((f"{'ABC'[v]}　{b.title}", path, b, plan))
    return ctx.title, items


def approve(folder, choice, dest):
    from .examples import reference
    from .schemas import Board, Context, Creative

    ctx = Context.model_validate_json(read(folder / "context.json"))
    for r in ctx.refs.values():
        live = reference(get_settings(), r.uid, r.content_hash)
        if live.actions != r.actions:
            raise ValueError("原卡发生变化")
    data = json.loads(read(folder / f"{choice}.json"))
    plan = compile_plan(
        ctx, Board.model_validate(data["board"]), Creative.model_validate(data["creative"])
    )
    if data["plan"] != plan.model_dump():
        raise ValueError("分镜与执行计划不一致")
    if data["preview_style"] == "numbered-directory":
        print("M6 渲染时同时传入 --style", folder / "style.json")
    elif data["preview_style"] != "jade-01":
        print("注意：目录预览专用外观和展开轨迹不在 motion.v1 中，M6 将使用标准样式。")
    with dest.open("x", encoding="utf8") as f:
        f.write(plan.model_copy(update={"status": "approved"}).model_dump_json(indent=2))


def restyle(folder, out, style, root=None):
    from .schemas import Board, Context, Creative

    ctx = Context.model_validate_json(read(folder / "context.json"))
    rows = []
    for i in (1, 2, 3):
        file = folder / f"{i}.json"
        if not file.exists():
            continue
        raw = json.loads(read(file))
        b = Board.model_validate(raw["board"])
        c = Creative.model_validate(raw["creative"])
        plan = compile_plan(ctx, b, c)
        if raw["plan"] != plan.model_dump():
            raise ValueError("原计划与分镜不符")
        rows.append((i, b, plan, raw))
    if not rows:
        raise ValueError("没有可换肤的计划")
    out.mkdir(parents=True, exist_ok=False)
    (out / "mode.txt").write_text(
        "样式回放 · 复用现有 M5 动作和锚点 · " + style.family, encoding="utf8"
    )
    group = out / ctx.key
    group.mkdir()
    save(group / "style.json", style.model_dump())
    save(group / "context.json", ctx.model_dump())
    items = []
    for i, b, plan, raw in rows:
        path = group / f"{i}.mp4"
        keys = video(ctx, plan, path, root, style=style)
        save(group / f"{i}-frames.json", keys)
        save(group / f"{i}.json", {**raw, "preview_style": style.family})
        items.append(("ABC"[i - 1] + "　" + b.title, path, b, plan))
    review(out, [(ctx.title, items)])
    print(out / "index.html")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--case", choices=["all", *DEMOS], default="all")
    p.add_argument("--project", type=Path)
    p.add_argument("--pilot", type=Path)
    p.add_argument("--report", type=Path)
    p.add_argument(
        "--method", default="baseline", choices=["baseline", "qwen-plus", "qwen3-rerank"]
    )
    p.add_argument("--segment", type=int, default=1)
    p.add_argument(
        "--anchors", type=Path, help="JSON mapping of target beat ID to absolute milliseconds"
    )
    p.add_argument(
        "--restyle", type=Path, help="existing M5 group directory containing context.json"
    )
    p.add_argument("--online", action="store_true")
    p.add_argument("--style", type=Path)
    p.add_argument("--approve", type=Path, help="reviewed group directory")
    p.add_argument("--choice", type=int, choices=[1, 2, 3])
    a = p.parse_args()
    if a.approve:
        if not a.choice:
            p.error("--choice required")
        approve(a.approve, a.choice, a.out)
        return
    cfg = get_settings()
    style = None
    if a.style:
        from perihelion.render.styles import Style

        style = Style.model_validate_json(read(a.style))
    if a.restyle:
        if not style or a.online or a.pilot or a.report or a.anchors:
            p.error("--restyle requires --style and an existing group, without generation options")
        restyle(a.restyle, a.out, style, a.project)
        return
    if bool(a.project) != bool(a.report):
        p.error("pair --project with --report")
    if a.pilot:
        if a.project:
            p.error("choose pilot or project")
        from .pilot import replay

        contexts = list(replay(cfg, a.pilot))
    elif a.project:
        contexts = [
            project_context(cfg, a.project, json.loads(read(a.report)), a.method, a.segment)
        ]
    else:
        contexts = [
            demo(cfg, k) for k in (["memory", "tools", "overview"] if a.case == "all" else [a.case])
        ]
    if a.anchors:
        if len(contexts) != 1:
            p.error("请选择单独场景")
        ctx = contexts[0]
        by_id = {s.id: s for s in ctx.phases}
        for key, t in json.loads(read(a.anchors)).items():
            by_id[key].at_ms = t
        contexts = [type(ctx).model_validate(ctx.model_dump())]
    a.out.mkdir(parents=True, exist_ok=False)
    mode = ("Qwen 在线" if a.online else "离线规则") + (
        " · M1 项目"
        if a.project
        else " · 旧单路召回 / 人工锚点 / 无声样片"
        if a.pilot
        else " · 固定候选 / 人工锚点 / 无声样片"
    )
    (a.out / "mode.txt").write_text(mode, encoding="utf8")
    groups = []
    with httpx.Client() as client:
        model = IntentModel(cfg, client) if a.online else None
        for ctx in contexts:
            print(ctx.key, mode, flush=True)
            try:
                groups.append(build(ctx, a.out, model, a.project, style))
            except httpx.HTTPError as exc:
                save(a.out / ctx.key / "network-error.json", {"error": type(exc).__name__})
                p.error("模型请求失败 " + type(exc).__name__ + "，未回退为离线结果")
            review(a.out, groups)
    print(a.out / "index.html")


if __name__ == "__main__":
    main()
