"""Paired offline ablation of selection after routing and conflict resolution."""

from ..runtime import memory
from .metrics import metric

TEXT = {
    "entry": "淡入标题",
    "focus": "突出数字",
    "layout": "左右并排",
    "timing": "依次停留等待",
    "transition": "画面切换转场",
    "motion": "平移镜头",
    "color": "暖色配色",
}
KEYS = dict(project="p", clip="v", card="c", scene="demo", **{"global": "*"})


def rule(target, scope="global", **kwargs):
    return dict(
        {
            "id": target,
            "target": target,
            "scope": scope,
            "selector": KEYS[scope],
            "version": 1,
            "desired": TEXT[target],
        },
        **kwargs,
    )


def _original_cases():
    for targets in [("timing",), ("transition",), ("timing", "transition")]:
        yield (
            "orthogonal_relevance",
            [rule(t) for t in list(TEXT)[:5]],
            targets,
            "uncertain",
        )
    for scopes in [
        ("project",) * 4,
        ("project", "clip", "card"),
        ("clip", "clip", "card", "card"),
    ]:
        rows = [rule(t, s) for t, s in zip(TEXT, scopes, strict=False)]
        yield (
            "pinned_protection",
            rows + [rule("motion"), rule("color")],
            tuple(r["id"] for r in rows) + ("motion", "color"),
            "uncertain",
        )
    for t in ["transition", "motion", "color"]:
        rows = [
            rule("entry", desired="保持通用标题样式" * 30),
            rule("focus"),
            rule("layout"),
            rule("timing", "scene", desired=TEXT["timing"] * 6),
            rule(t, desired=TEXT[t] * 6),
        ]
        yield "byte_knapsack", rows, ("timing", t), "uncertain"
    for signal, scope in [
        ("explicit", "project"),
        ("irrelevant", "scene"),
        ("explicit", "global"),
    ]:
        rows = [
            rule("entry", scope),
            rule("entry", scope, id="other", desired="立即出现"),
            rule("focus", scope, routing="material_focus"),
            rule("timing"),
        ]
        yield "conflict_and_gate_invariance", rows, ("timing",), signal


def cases():
    for kind, entries, targets, signal in _original_cases():
        yield kind, entries, targets, signal, "，".join(TEXT[t] for t in targets), ()
    for target, text in [("timing", "略作停顿"), ("transition", "镜头溶接"), ("motion", "沿弧线掠过")]:
        entries = [rule(t, evidence_count=5) for t in ("entry", "focus", "layout")]
        yield "synonym_structured_targets", [*entries, rule(target)], (target,), "uncertain", text, (target,)


def run():
    rows = []
    methods = {}
    for method in ("legacy_top3", "tiered_utility_budget"):
        hits = total = kept = pins = useful = over = gates = synonyms = 0
        for n, (kind, entries, targets, signal, text, labels) in enumerate(cases(), 1):
            legacy = method == "legacy_top3"
            # Disable packing for the control, then apply the original cut.
            limits = (
                {"max_soft_rules": 100, "soft_budget_bytes": 100000, "max_total_bytes": 100000}
                if legacy
                else {}
            )
            result = memory.resolve_context(
                entries,
                "p",
                clips=["v"],
                cards=["c"],
                scenes=["demo"],
                text=text,
                action_targets=() if legacy else labels,
                signal=signal,
                **limits,
            )
            chosen = result["effective"]
            if legacy:
                chosen = sorted(
                    chosen,
                    key=lambda r: (memory.RANK[r["scope"]], r["target"], r["id"]),
                )[:3]
            ids = {r["id"] for r in chosen}
            pinned = {r["id"] for r in entries if r["scope"] in ("project", "clip", "card")} & set(
                targets
            )
            soft = [r for r in chosen if r["id"] not in pinned]
            size = sum(map(memory.payload_bytes, soft))
            if kind == "synonym_structured_targets":
                synonyms += len(ids.intersection(targets))
            hits += len(ids.intersection(targets))
            total += len(targets)
            kept += len(ids & pinned)
            pins += len(pinned)
            useful += sum(memory.payload_bytes(r) for r in soft if r["id"] in targets)
            over += size > 720
            if kind == "conflict_and_gate_invariance":
                gates += int(
                    {r["id"] for r in result["conflicts"]} == {"entry", "other"}
                    and [(r["id"], r["reason"]) for r in result["skipped"]] == [("focus", signal)]
                    and ids == {"timing"}
                )
            rows.append(
                {
                    "id": n,
                    "method": method,
                    "slice": kind,
                    **({"text": text, "action_targets": list(labels)} if labels else {}),
                    "targets": list(targets),
                    "selected": sorted(ids),
                    "soft_bytes": size,
                }
            )
        methods[method] = {
            "metrics": {
                "target_rule_recall": metric(hits, total, total),
                "pinned_retention_rate": metric(kept, pins, pins),
                "effective_budget_utilization": metric(useful, 720 * n, 720 * n),
                "over_budget_rate": metric(over, n, n),
                "synonym_recall": metric(synonyms, 3, 3),
                "gate_accuracy": metric(gates, 3, 3),
            }
        }
    return {"rows": rows, "methods": methods}


def passed(report):
    m = report["methods"]["tiered_utility_budget"]["metrics"]
    return (
        all(
            m[k]["value"] == 1
            for k in ("target_rule_recall", "pinned_retention_rate", "gate_accuracy", "synonym_recall")
        )
        and m["over_budget_rate"]["value"] == 0
    )
