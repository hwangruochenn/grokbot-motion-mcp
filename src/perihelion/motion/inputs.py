"""Bind an M4 snapshot to its M2 run. Keep source and target beat IDs separate."""

from perihelion.m4.pool import Query, Snapshot
from perihelion.m4.rank import Result
from perihelion.projects.workflow import ProjectStore

from .examples import reference
from .schemas import Context, Phase


def ranked(cfg, snapshot, result):
    if result.status == "fallback":
        raise ValueError("M4 使用了降级排序，请改用明确的 baseline")
    pool = {c.id: c for c in snapshot.candidates}
    if len(pool) != len(snapshot.candidates) or len(set(result.top)) != len(result.top):
        raise ValueError("重复候选")
    decisions = {d.id: d for d in result.decisions}
    refs = {}
    for i, key in enumerate(result.top[:3], 1):
        c = pool[key]
        d = decisions.get(key)
        if d and not d.usable:
            continue
        r = reference(cfg, c.card_uid, c.content_hash)
        if (
            not c.content_hash
            or not c.action_indices
            or any(j < 0 or j >= len(r.actions) for j in c.action_indices)
        ):
            raise ValueError("原卡动作区间无效")
        if c.document["actions"] != [
            {"index": j, "action": r.actions[j]["action"], "cue": r.actions[j]["cue"]}
            for j in c.action_indices
        ]:
            raise ValueError("快照与原卡内容不同")
        ids = d.action_indices if d else c.action_indices
        if not ids or not set(ids) <= set(c.action_indices):
            raise ValueError("M4 推荐越界")
        beats = sorted({b for group in c.query_beat_ids for b in group})
        if c.mode == "partial" and not beats:
            raise ValueError("局部候选缺少目标阶段")
        r.hits = [
            {
                "indices": ids,
                "beats": beats,
                "id": key,
                "reason": d.reason if d else "",
                "mode": c.mode,
            }
        ]
        refs[f"R{i}"] = r
    return refs


def project_context(cfg, root, report, method, index):
    store = ProjectStore(root)
    proj = store.load()
    rid, run = store.load_intent(proj.revision)
    if index < 1 or len(report["cases"]) != len(run.segments):
        raise ValueError("段落数量或编号不符")
    if not proj.confirmed or run.project_id != proj.id or run.audio_sha256 != proj.audio.sha256:
        raise ValueError("项目版本或音频不匹配")
    seg = run.segments[index - 1]
    case = report["cases"][index - 1]
    snapshot = Snapshot.model_validate(case["snapshot"])
    if Query.from_segment(seg) != snapshot.query:
        raise ValueError("M4 查询已过期")
    results = [Result.model_validate(d) for d in case["results"] if d["method"] == method]
    if len(results) != 1:
        raise ValueError("缺少唯一的 M4 排名")
    refs = ranked(cfg, snapshot, results[0])
    start, end = seg.subtitles[0].start_ms, seg.subtitles[-1].end_ms
    shots = [
        s for s in proj.visuals or [] if s.timeline.start_ms <= start and s.timeline.end_ms >= end
    ]
    if len(shots) != 1:
        raise ValueError("请按底片切点拆段")
    f = seg.frame
    if not f or not f.progression or seg.degraded:
        raise ValueError("需要已核对的 M2 语义阶段")
    lines = {s.id: s for s in seg.subtitles}
    entities = {e.id: e.name for e in f.entities}
    groups = {g.id: g.members for g in f.groups}
    phases = []
    targets = {}
    for b in f.progression:
        ev = b.evidence
        ids = [k for t in b.targets for k in groups.get(t, [t]) if k in entities]
        targets[b.id] = list(dict.fromkeys(ids))
        focus = None
        if b.type in ("focus", "switch_focus"):
            if len(ids) != 1:
                raise ValueError("聚焦目标不唯一")
            focus = ids[0]
        if b == f.progression[-1] and f.outcome and f.outcome.type == "focused_entity":
            if len(f.outcome.targets) != 1 or f.outcome.targets[0] not in entities:
                raise ValueError("结尾焦点缺失")
            if focus and focus != f.outcome.targets[0]:
                raise ValueError("结尾焦点与阶段矛盾")
            focus = f.outcome.targets[0]
        phases.append(
            Phase(
                id=b.id,
                line=lines[ev.subtitle_id],
                quote=ev.quote,
                goal=b.description or b.type,
                focus=focus,
                overview=b.type == "return_overview"
                or (
                    b == f.progression[-1]
                    and f.outcome is not None
                    and f.outcome.type == "overview"
                ),
            )
        )

    def nearby(i):
        return (
            "".join(s.text for s in run.segments[i].subtitles)[:200]
            if 0 <= i < len(run.segments)
            else ""
        )

    return Context(
        key=f"segment-{index}",
        title=snapshot.query.utterance,
        project_id=proj.id,
        source_revision=proj.revision,
        intent_run_id=rid,
        start_ms=start,
        end_ms=end,
        base_kind=shots[0].kind,
        locks=["caption_zone"] + (["base"] if shots[0].locked else []),
        entities=entities,
        phases=phases,
        refs=refs,
        summary={
            "frame": f.model_dump(),
            "groups": targets,
            "previous": nearby(index - 2),
            "following": nearby(index),
            "method": method,
        },
        notes=["无词级时间时按字幕句首对齐。同句多阶段须指定绝对毫秒锚点。"],
    )
