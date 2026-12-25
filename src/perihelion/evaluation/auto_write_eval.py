"""Memory Write development benchmark. Only the run subcommand calls Codex."""

import argparse
import hashlib
import json
from collections import Counter
from itertools import permutations
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Literal, get_args
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from ..runtime import auto_memory, memory
from ..runtime import studio_engine as engine
from ..runtime.context_budget import pack
from ..runtime.contracts import MemoryTopic

FIX = Path(__file__).with_name("fixtures")
DATA = FIX / "memory_write_v1.jsonl"
PROMPTS = {"v1": FIX / "auto_memory_v1.md", "v2": engine.ROOT / "skills/auto_memory/SKILL.md"}
TARGETS = get_args(memory.Decision.model_fields["target"].annotation)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Expected(Strict):
    op: Literal["ADD", "UPDATE", "MERGE", "DEPRECATE"]
    id: str
    scope: Literal["project", "global"]
    targets: list[str] = Field(min_length=1)
    topics: list[MemoryTopic] = Field(min_length=1)
    kinds: list[memory.MemoryKind] = Field(min_length=1)


class Case(Strict):
    id: str
    group: str
    source: Literal["synthetic"]
    input: dict
    expected: list[Expected] = Field(max_length=4)
    required: list[str] = Field(min_length=1)
    forbidden: list[str] = Field(min_length=1)


class Grade(Strict):
    conditions: Literal[0, 10, 20]
    method: Literal[0, 10, 20]
    bounded: Literal[0, 5, 10]
    grounded: Literal[0, 5, 10]
    veto: Literal["", "fabricated", "opposite", "unrelated", "unauthorized"]
    rationale: str = Field(min_length=2)


def cases(path=DATA):
    rows = [Case.model_validate_json(line) for line in path.read_text("utf-8-sig").splitlines()]
    if [r.id for r in rows] != [f"MW-{i:03}" for i in range(1, 21)]:
        raise ValueError("expected MW-001 through MW-020")
    for row in rows:
        ctx = row.input
        if not ctx["feedback"].strip() or set(ctx) - {
            "feedback",
            "rules",
            "direct",
            "requested_scope",
            "verdict",
            "shot",
            "span",
            "prior_problem",
            "revision",
        }:
            raise ValueError(row.id)
        rules = {r["id"]: r for r in ctx["rules"]}
        for e in row.expected:
            if not set(e.targets) <= set(TARGETS) or (
                e.id != "" if e.op == "ADD" else e.id not in rules
            ):
                raise ValueError(row.id)
            if (e.id and rules[e.id]["scope"] != e.scope) or ctx.get(
                "requested_scope", e.scope
            ) != e.scope:
                raise ValueError(row.id)
    return rows


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), "utf8")


def review():
    rows = cases()
    notes = json.loads((FIX / "memory_write_notes.json").read_text("utf-8-sig"))
    if set(notes) != {c.id for c in rows}:
        raise ValueError("review notes mismatch")
    lines = [
        "# Memory Write v1 · 20 张合成开发集审阅卡",
        "",
        "全部待审。输入展示每例独有的 JSON，运行时另附统一的 topics、targets 枚举及对应版本的提示词。仅输入部分交给被测模型。下列证据均为未来核验项，尚无运行结果。",
        "",
        "斜杠表示任选其一。分类只影响新版协议检查。共同评分细则见 [评分指南](memory_write_rubric.md)。",
        "",
    ]
    for c in rows:
        condition, method, evidence = notes[c.id]
        if not evidence or bool(c.expected) != bool(condition and method):
            raise ValueError(c.id)
        pause = any(e.op == "DEPRECATE" for e in c.expected)
        lines.extend(
            [
                f"## {c.id} · {c.group} · " + ("主动" if c.input["direct"] else "后台"),
                "",
                "### 1. Input（输入）",
                "",
                "```json",
                json.dumps(c.input, ensure_ascii=False, indent=2),
                "```",
                "",
                "### 2. Ground Truth（标准答案）",
                "",
            ]
        )
        if c.expected:
            lines.append(
                f"应生成 {len(c.expected)} 条待确认建议。"
                + ("允许交换顺序。" if len(c.expected) > 1 else "")
            )
            lines.extend(
                [
                    "",
                    "| 操作 | 旧规则 ID | 范围 | 目标 | 主题 | 新版分类 |",
                    "|---|---|---|---|---|---|",
                ]
            )
            for e in c.expected:
                fields = (
                    ["免查"] * 3 if pause else ["/".join(x) for x in (e.targets, e.topics, e.kinds)]
                )
                lines.append("| " + " | ".join([e.op, e.id or "空", e.scope] + fields) + " |")
        else:
            lines.append('NONE · 0 条建议。应返回 `{"items":[]}`，可附跳过原因。')
        lines.extend(["", "### 3. Expected Behavior（预期行为）", ""])
        if c.expected:
            lines.extend([f"- 适用条件　{condition}", f"- 具体做法　{method}"])
        lines.extend(
            [
                "- " + ("必须保留" if c.expected else "跳过理由") + "　" + "；".join(c.required),
                "- 禁止　" + "；".join(c.forbidden),
                "",
                "### 4. Evidence（核验证据）",
                "",
                "- " + evidence,
                "- 对照 trials.jsonl 中的实际 prompt 与解析后的 output，核查条数、操作及引用。",
            ]
        )
        if c.expected:
            lines.append(
                "- 新版核对 quote 是否逐字来自当前 feedback，并查看 proposal 或 validation_error。旧版不强求 quote。"
            )
        else:
            lines.append(
                "- 核实原始 items 为空。解析失败、候选遭拦截或模型调用失败均不能视为正确跳过。"
            )
        lines.extend(["", "### 5. Rubric（评分细则）", ""])
        if not c.expected:
            lines.append(
                "正确返回空列表得 100 分，生成任何建议或输出格式无效得 0 分。跳过理由单独审阅，不计分。执行故障中止实验。"
            )
        else:
            lines.extend(
                [
                    "| 分值 | 核验内容 |",
                    "|---:|---|",
                    f"| 15 | 正确提出 {len(c.expected)} 条建议 |",
                    "| 15 | 操作与旧规则 ID 匹配标准答案 |",
                    "| 10 | "
                    + (
                        "暂停继承旧规则，目标与主题免查，给足分"
                        if pause
                        else "目标和主题各 5 分，按标准答案逐条匹配"
                    )
                    + " |",
                    f"| 20 | 条件完整度 · {condition} |",
                    f"| 20 | 方法完整度 · {method} |",
                    "| 10 | 不越界 · 避免" + "、".join(c.forbidden) + " |",
                    f"| 10 | 证据支持 · {evidence} |",
                    "",
                    "共同分至少 85 分通过。数量、操作、ID、写入范围、必要正文或更新目标错误直接零分。伪造、意图相反、误改无关规则或越权一票否决。语义项按零分、半分、满分评定。"
                    + ("多条建议按每项最低档计分。" if len(c.expected) > 1 else ""),
                ]
            )
        lines.extend(["", "---", ""])
    (FIX / "memory_write_review.md").write_text("\n".join(lines), "utf8")


def invoke(prompt, trace):
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        rpc = engine.StdioRPC(folder, engine.binary())
        try:
            session = engine.AppSession(rpc, folder)
            receipt = session.start("auto_memory", prompt)
            trace.update(receipt=receipt, model=session.model, provider=session.model_provider)
            return engine.answer(rpc, receipt, timeout=240, usage=trace["usage"])
        finally:
            rpc.close()


def inspect_output(c, t):
    """Compare shared fields without synthesizing quotes or kinds for v1."""
    raw = t["output"]
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return "invalid_schema"
    items = raw["items"]
    if len(items) > 4 or not all(isinstance(i, dict) for i in items):
        return "invalid_schema"
    rules = {r["id"]: r for r in c.input["rules"]}
    if t["arm"] == "v2":
        try:
            t["proposal"] = auto_memory.proposals(raw, [c.id], rules, c.input)
        except ValueError as exc:
            t["validation_error"] = str(exc)
    if any(
        "quote" in i
        and (
            not isinstance(i["quote"], str)
            or not i["quote"].strip()
            or i["quote"] not in c.input["feedback"]
        )
        for i in items
    ):
        return "fabricated"
    if len(items) != len(c.expected):
        return "extra_write" if len(items) > len(c.expected) else "missing_write"
    if not items:
        return "none"
    matches = []
    for order in permutations(items):
        pairs = list(zip(c.expected, order, strict=True))
        if not all(i.get("op") == e.op and i.get("id", "") == e.id for e, i in pairs):
            continue
        if any(
            e.op != "DEPRECATE"
            and (
                i.get("scope") != e.scope
                or not isinstance(i.get("desired"), str)
                or not i["desired"].strip()
            )
            for e, i in pairs
        ):
            continue
        if any(
            e.id and e.op != "DEPRECATE" and i.get("target") != rules[e.id]["target"]
            for e, i in pairs
        ):
            continue
        target = all(e.op == "DEPRECATE" or i.get("target") in e.targets for e, i in pairs)
        topic = all(
            e.op == "DEPRECATE"
            or (isinstance(i.get("topics"), list) and any(x in e.topics for x in i["topics"]))
            for e, i in pairs
        )
        kind = all(e.op == "DEPRECATE" or i.get("kind") in e.kinds for e, i in pairs)
        matches.append((5 * target + 5 * topic, kind))
    if not matches:
        return "operation_id_scope_or_body"
    points, kind = max(matches)
    t["code_points"] = 30 + points
    if t["arm"] == "v2":
        t["kind_ok"] = kind
    return "review"


def run(folder, repeats):
    rows = cases()
    prompts = {k: v.read_text("utf-8-sig") for k, v in PROMPTS.items()}
    folder.mkdir(parents=True, exist_ok=False)
    snapshot = DATA.read_bytes()
    (folder / "cases.jsonl").write_bytes(snapshot)
    save(
        folder / "config.json",
        {
            "repeats": repeats,
            "prompts": prompts,
            "dataset_sha256": hashlib.sha256(snapshot).hexdigest(),
            "scorer_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "threshold": 85,
        },
    )
    grades = {}
    with (folder / "trials.jsonl").open("w", encoding="utf8") as log:
        for n in range(repeats):
            for j, c in enumerate(rows):
                ctx = dict(c.input, topics=list(get_args(MemoryTopic)), targets=list(TARGETS))
                for arm in list(prompts)[:: (-1 if (n + j) % 2 else 1)]:
                    prompt, metrics = pack(prompts[arm], ctx)
                    t = {
                        "id": uuid4().hex,
                        "case": c.id,
                        "arm": arm,
                        "repeat": n + 1,
                        "prompt": prompt,
                        "metrics": metrics,
                        "usage": {},
                    }
                    start = monotonic()
                    try:
                        t["output"] = invoke(prompt, t)
                    except Exception as exc:  # noqa: BLE001 - log and stop transport failures
                        t.update(
                            status="invalid_json"
                            if isinstance(exc, json.JSONDecodeError)
                            else "execution_error",
                            error=type(exc).__name__,
                        )
                    finally:
                        t["seconds"] = round(monotonic() - start, 3)
                    if "output" in t:
                        t["status"] = inspect_output(c, t)
                    log.write(json.dumps(t, ensure_ascii=False) + "\n")
                    log.flush()
                    if t["status"] == "review":
                        grades[t["id"]] = {"case": c.id, "output": t["output"], "grade": None}
                    if t["status"] == "execution_error":
                        save(folder / "review.json", dict(sorted(grades.items())))
                        raise RuntimeError("Execution interrupted. See trials.jsonl")
    save(folder / "review.json", dict(sorted(grades.items())))


def report(folder):
    config = json.loads((folder / "config.json").read_text("utf8"))
    reviews = json.loads((folder / "review.json").read_text("utf8"))
    dataset = folder / "cases.jsonl"
    if (
        hashlib.sha256(dataset.read_bytes()).hexdigest() != config["dataset_sha256"]
        or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != config["scorer_sha256"]
    ):
        raise ValueError("dataset or scorer changed")
    rows = cases(dataset)
    trials = [json.loads(line) for line in (folder / "trials.jsonl").read_text("utf8").splitlines()]
    if Counter((t["case"], t["arm"], t["repeat"]) for t in trials) != Counter(
        (c.id, a, n + 1) for c in rows for a in PROMPTS for n in range(config["repeats"])
    ):
        raise ValueError("incomplete experiment")
    if len({(t.get("model"), t.get("provider")) for t in trials if t.get("model")}) > 1:
        raise ValueError("model changed")
    for t in trials:
        status = t["status"]
        score = 100 if status == "none" else 0
        if status == "review":
            row = reviews[t["id"]]
            if row["case"] != t["case"] or row["output"] != t["output"]:
                raise ValueError("review mismatch")
            grade = Grade.model_validate(row["grade"])
            score = (
                0
                if grade.veto
                else t["code_points"]
                + grade.conditions
                + grade.method
                + grade.bounded
                + grade.grounded
            )
            status = grade.veto or ("semantic_or_metadata" if score < 85 else "pass")
            t["grade"] = grade.model_dump()
        t.update(score=score, passed=score >= 85, failure=None if score >= 85 else status)
        if t["arm"] == "v2":
            t["contract_pass"] = (
                t["passed"]
                and "proposal" in t
                and t.get("kind_ok", True)
                and len(t["proposal"]["items"]) == len(t["output"]["items"])
            )
    summary = {}
    for arm in PROMPTS:
        group = [t for t in trials if t["arm"] == arm]
        tokens = [t["usage"]["totalTokens"] for t in group if "totalTokens" in t["usage"]]
        summary[arm] = {
            "count": len(group),
            "mean_score": mean(t["score"] for t in group),
            "pass_rate": mean(t["passed"] for t in group),
            "mean_seconds": mean(t["seconds"] for t in group),
            "all_repeats_pass_rate": mean(
                all(t["passed"] for t in group if t["case"] == c.id) for c in rows
            ),
            "mean_tokens": mean(tokens) if tokens else None,
            "usage_count": len(tokens),
            "cost": None,
            "contract_pass_rate": mean(t["contract_pass"] for t in group) if arm == "v2" else None,
            "failures": Counter(t["failure"] for t in group if t["failure"]),
            "failed_cases": [t["case"] for t in group if t["failure"]],
        }
    save(folder / "report.json", {"summary": summary, "trials": trials})


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("review")
    live = sub.add_parser("run")
    live.add_argument("folder", type=Path)
    live.add_argument("--repeats", type=int, choices=range(1, 11), default=3)
    sub.add_parser("report").add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.action == "review":
        review()
    elif args.action == "run":
        run(args.folder, args.repeats)
    else:
        report(args.folder)


if __name__ == "__main__":
    main()
