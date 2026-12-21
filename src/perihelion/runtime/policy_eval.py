"""Deterministic policy checks on synthetic inputs, isolated from user records."""

from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace

from . import memory, repair, work_queue


def run():
    rows = []

    def check(name, section, expected, fn):
        started = monotonic()
        try:
            actual = fn()
            passed = actual == expected
        except Exception as exc:  # noqa: BLE001 - report each failed policy case independently
            actual, passed = type(exc).__name__, False
        rows.append(
            {
                "name": name,
                "section": section,
                "expected": expected,
                "actual": actual,
                "passed": passed,
                "ms": round((monotonic() - started) * 1000, 2),
            }
        )

    def rule(name, target="focus", scope="global", selector="*"):
        return {
            "id": name,
            "version": 1,
            "target": target,
            "scope": scope,
            "selector": selector,
            "desired": name,
        }

    def match(entries, **kwargs):
        result = memory.resolve_context(entries, "next", **kwargs)
        return [x["desired"] for x in result["effective"]]

    focus = rule("放大")
    project = rule("保持全图", scope="project", selector="current")
    column = rule("原地更新一列", scope="scene", selector="contrast")
    check("本期限制不带到下期", "记忆", ["放大"], lambda: match([project, focus]))
    check("当前明确指令优先", "记忆", [], lambda: match([focus], current={"focus": "全图"}))
    gated = dict(focus, routing="material_focus")
    for name, note, material, expected in [
        ("规划未分配素材时保留", "看清字段", None, ["放大"]),
        ("资料仅作背景时跳过", "仅作背景", True, []),
        ("有素材但禁止放大", "不要放大", True, []),
        ("无资料的制作组跳过", "", False, []),
    ]:
        check(name, "记忆", expected, lambda note=note, material=material: match(
            [gated], signal=memory.focus_signal(note, material)
        ))
    check(
        "同场景跨题材复用", "记忆", ["原地更新一列"], lambda: match([column], scenes=["contrast"])
    )
    check("无关场景不注入", "记忆", [], lambda: match([column], scenes=["summary"]))
    check(
        "分歧只影响当前目标",
        "记忆",
        ["左对齐"],
        lambda: match([focus, rule("不要放大"), rule("左对齐", "layout")]),
    )
    check(
        "选段版本变更不沿用",
        "记忆",
        [],
        lambda: match([rule("缩放", "focus", "clip", "c@1")], clips=["c@2"]),
    )
    check("仅有好评不推断审美", "记忆", "", lambda: memory.draft({"note": "很好看"})["desired"])
    check(
        "保留明确点名的时间范围",
        "记忆",
        [7000, 10000],
        lambda: memory.draft({"note": "喜欢 7 到 10 秒", "duration": 18901})["interval"],
    )
    for phase, expected in [
        ("preparing", "ready"),
        ("sending", "unknown"),
        ("waiting", "unknown"),
        ("rendering", "unknown"),
    ]:
        check(
            "心跳过期 · " + phase,
            "恢复",
            expected,
            lambda phase=phase: work_queue.status({"phase": phase, "expires": 0}),
        )
    with TemporaryDirectory() as folder:
        root = Path(folder)
        task = SimpleNamespace(attempt_id="synthetic")
        (root / task.attempt_id).mkdir()
        log = root / task.attempt_id / "render.log"
        for title, reason, text, js, expected in [
            ("子进程失败，缺乏证据", "render.CalledProcessError", "", "let a=1", "wait_user"),
            ("已复现语法错误", "render.CalledProcessError", "", "let a=;", "repair_source"),
            ("中断优先于修复", "render.interrupted", "", "let a=;", "wait_user"),
            ("缺少素材", "render.FileNotFoundError", "", "let a=;", "wait_user"),
            ("临时资源不足", "render.CalledProcessError", "EAGAIN", "let a=1", "restore_render"),
            ("修复失败停止", "repair.RepairStopped", "", "let a=;", "stop"),
        ]:
            log.write_text(text, encoding="utf8")
            check(
                title,
                "故障决策",
                expected,
                lambda reason=reason, js=js: repair.diagnose(root, task, reason, {"js": js}, "ctx")[
                    "action"
                ],
            )
    return rows
