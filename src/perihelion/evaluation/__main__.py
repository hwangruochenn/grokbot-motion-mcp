"""Offline CLI and deterministic release gates."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..runtime import memory, policy_eval
from . import (
    enhanced_retrieval_bench,
    live,
    memory_budget_bench,
    repair_bench,
    retrieval_bench,
    scene_graders,
)
from .harness import (
    CaseVersion,
    DatasetVersion,
    ExperimentContaminationError,
    ExperimentSpec,
    execute,
    guard,
)
from .metrics import DOCS, metric


def focus():
    cases = [json.loads(line) for line in (DOCS / "focus_dev.jsonl").read_text("utf8").splitlines()]
    rule = {
        "target": "focus",
        "id": "focus",
        "desired": "聚焦",
        "scope": "global",
        "selector": "*",
        "version": 1,
    }
    rows = []
    for x in cases:
        inp = x["input"]
        signal = memory.focus_signal(inp["instruction"], bool(inp["material"]))
        for arm in ("off", "always", "material_focus"):
            out = memory.resolve_context(
                [] if arm == "off" else [dict(rule, routing=arm)], "offline", signal=signal
            )
            rows.append(
                {
                    "id": x["id"],
                    "slice": x["slice"],
                    "arm": arm,
                    "correct": bool(out["effective"]) == x["expected"],
                }
            )
    metrics = {}
    for arm in ("off", "always", "material_focus"):
        group = [r for r in rows if r["arm"] == arm]
        metrics[arm] = metric(sum(r["correct"] for r in group), len(group), len(group))
    return {"rows": rows, "metrics": metrics}


def policy():
    rows = policy_eval.run()
    return {
        "rows": rows,
        "metrics": {"policy": metric(sum(r["passed"] for r in rows), len(rows), len(rows))},
    }


def isolation():
    a = {
        "model": "fixture",
        "duration_ms": 4000,
        "assets": [],
        "rules": {"focus": False, "other": True},
    }
    b = dict(a, rules={"focus": True, "other": True})
    spec = ExperimentSpec(
        mode="regenerate", arms={"A": a, "B": b}, variable="rules.focus", max_trials=2
    )
    rows = []
    for name, value in {
        "model": "different",
        "assets": ["changed"],
        "duration_ms": 3000,
        "rules": {"other": False, "focus": True},
    }.items():
        try:
            guard(spec.model_copy(update={"arms": {"A": a, "B": dict(b, **{name: value})}}))
        except ExperimentContaminationError:
            rows.append(name)
    ds = DatasetVersion(cases=(CaseVersion(id="case", inputs={}),))
    with TemporaryDirectory() as folder:
        report = execute(
            Path(folder),
            ds,
            spec,
            allow_model=True,
            generate=lambda inputs, arm, path: {"pass": arm["rules"]["focus"]},
        )
    return {
        "blocked": rows,
        "metrics": {"contamination": metric(len(rows), 4, 4), "paired": report["wins"]},
    }


def recorded():
    from .harness import replay

    events = json.loads((DOCS / "recorded_trace.json").read_bytes())
    expected = {x["attempt_id"]: x["status"] for x in events if x["type"] == "production_result"}
    with TemporaryDirectory() as root:
        result = replay({"events": events}, {"routing": "off"}, Path(root))
    states = result["states"]
    return {
        "states": states,
        "metrics": {
            "terminal_states": metric(
                sum(states.get(k) == v for k, v in expected.items()), len(expected), len(states)
            )
        },
    }


RUNNERS = {
    "grader-calibration": scene_graders.run,
    "partial-slots": enhanced_retrieval_bench.quota,
    "clip-rrf": enhanced_retrieval_bench.clip,
    "recorded-replay": recorded,
    "policy": policy,
    "focus-routing": focus,
    "memory-budget": memory_budget_bench.run,
    "repair-bench": repair_bench.run,
    "retrieval-ablation": retrieval_bench.run,
    "isolation": isolation,
}


def markdown(data):
    lines = [
        "# Perihelion V4.3 基准",
        "",
        "每项显示实测分子、有效分母、适用数及未知数。比率采用 0–1 小数。复现命令为 `python -m perihelion.evaluation run-all --output docs/studio-v4.1/BENCHMARK_REPORT.md`。",
        "",
        "录制回放取自本机带制作回执的派发与结果事件，仅保留匿名编号、事件顺序及终态。终态一致率衡量编排回放。隔离实验 paired 项验证确定性桩的配对方向。",
        "",
        "合成修复只衡量静态复验。调用统计按确定性修复桩的实际调用计数。字节节省按相同夹具的角色契约与 JSON 比较，整组基线包含分镜和旧源码。估算范围限于文本输入。",
        "",
        "历史数据使用同一 Top 10 池内的动作与口播通道。adapt、partial_adapt 分别计 2、1，明确否决、仅风格或仅叠加计 0，未评与未决保留未知。Top 3 指标要求前三项均已判断，NDCG 要求整池已判且有正例。local_ms 仅计本地排名回放或融合，Qwen3 使用已有排序。fallback 模拟重排不可用。",
        "",
    ]
    lines.extend(
        [
            "校准以故障为正类，弃判率分母排除不适用项。矩阵计数、拒绝数和毫秒分位数按原值展示。几何与时序来自结构化夹具，未测 OCR 或审美。",
            "",
            "配额实验固定 10 个查询，每个查询的理想排序取自合并前 15 项。Full 指标以全部查询为分母。局部首项插入第 3 位，非零配额的差别主要体现在 Top 10。选段实验使用 10 个查询和 6 个单位向量原型，Chart-block 仅统计 4 条日期或版本负例的门控拦截，不含远程精排。",
            "",
        ]
    )
    for key, section in data.items():
        lines.extend(
            [
                f"## {key} · {section['source']}",
                "",
                "|方法|指标|分子|分母|适用|未知|结果|",
                "|---|---|---:|---:|---:|---:|---:|",
            ]
        )
        for name, entry in section.get("methods", {"—": section}).items():
            for k, m in entry["metrics"].items():
                value = "—" if m["value"] is None else f"{m['value']:.6f}"
                lines.append(
                    f"|{name}|{k}|{m['numerator']:.6f}|{m['denominator']}|{m['applicable']}|{m['unknown']}|{value}|"
                )
        lines.append("")
        if key == "memory-budget":
            lines.extend(["15 个合成镜头，五类各三例。synonym_recall 仅统计携带结构化标签的同义表述。召回与保留按规则汇总。有效利用率为命中目标的软规则净字节 / (720 × 镜头数)。旧法不限字节，另计超预算镜头比例。", ""])
        if key == "live-codex":
            lines.extend(
                [
                    f"模型 `{section['model']}`，已占用 {len(section['rows'])}/27 次。每例独立只读会话，耗时含进程启动与回收，分位数取最近秩。修复按已派发计分，未收到结果计失败。文本字节对照同题整组 producer 提示，不代表实际账单。",
                    "",
                    "分镜以动作 JSON 为准。阅读例包含放大、裁切或高亮即覆盖。背景例出现任一聚焦动作、禁缩放例出现缩放或裁切即违例。无有效动作的输出记未知。",
                    "",
                    "### 所有未通过项",
                    "",
                ]
            )
            failures = [
                f"- {r['id']} · {r['status']} {r.get('error', '')}".rstrip()
                for r in section["rows"]
                if r["status"] != "pass"
            ]
            lines.extend(failures or ["无"])
            lines.append("")
        if key == "retrieval-ablation":
            lines.extend(
                [
                    "### 按表达结构配对 · MRR@3 相对 cosine",
                    "",
                    "|方法|切片|胜|平|负|可判|适用|未知|",
                    "|---|---|---:|---:|---:|---:|---:|---:|",
                ]
            )
            for name, entry in section["methods"].items():
                for tag, c in entry["slices"].items():
                    lines.append(
                        f"|{name}|{tag}|{c['win']}|{c['tie']}|{c['loss']}|{sum(c.values()) - c['unknown']}|{sum(c.values())}|{c['unknown']}|"
                    )
            lines.extend(["", "### 失败案例", "", "|查询|方法|原因|", "|---|---|---|"])
            for r in section["rows"]:
                if "cause" in r:
                    lines.append(f"|{r['id']}|{r['method']}|{r['cause']}|")
            lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--confirm-budget", action="store_true")
    parser.add_argument("--max-calls", type=int, default=27)
    parser.add_argument("command", choices=["run-all", "live-codex", *RUNNERS])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.command == "live-codex":
        if not args.confirm_budget or not 1 <= args.max_calls <= 27:
            parser.error("requires --confirm-budget and 1..27 calls")
        live.run(args.max_calls)
        return 0
    data = {}
    ok = True
    for name, run in RUNNERS.items():
        if args.command not in ("run-all", name):
            continue
        r = run()
        data[name] = r
        r["source"] = {
            "retrieval-ablation": "historical_reviewed",
            "recorded-replay": "recorded_replay",
        }.get(name, "synthetic_fixture")
        if name == "memory-budget":
            ok &= memory_budget_bench.passed(r)
        if name == "policy":
            ok &= len(r["rows"]) >= 18
        if name == "focus-routing":
            ok &= r["metrics"]["material_focus"]["denominator"] == 12
        if name == "grader-calibration":
            ok &= len(r["rows"]) >= 18 and all(x["expected"] == x["actual"] for x in r["rows"])
            continue
        for k, m in r.get("metrics", {}).items():
            if k not in {"off", "always", "bytes_saved"}:
                ok &= m["value"] == (0 if k == "false_invocation" else 1) and m["unknown"] == 0
        if name == "retrieval-ablation":
            ok &= bool(r["rows"]) and all(
                x["paired"] in ("tie", "unknown") for x in r["rows"] if x["method"] == "fallback"
            )
        if name == "repair-bench":
            ok &= (
                len({x["id"] for x in r["rows"]}) >= 30
                and len({x["slice"] for x in r["rows"]}) >= 6
            )
    if args.command == "run-all" and live.RESULTS.is_file():
        data["live-codex"] = live.summary()
    report = markdown(data)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf8")
        args.output.with_suffix(".json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8"
        )
    else:
        print(report)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
