"""Offline fault classification and narrowly bounded JavaScript repair."""
import os
import re
import subprocess

from . import work_queue
from .store import digest, dump


class RepairStopped(ValueError):
    pass


def syntax(js):
    """Parse classic scripts without executing them or printing the source."""
    if not isinstance(js, str) or len(js) > 500_000:
        return None
    code = """const vm=require('node:vm'),src=require('node:fs').readFileSync(0,'utf8')
    try { new vm.Script(src,{filename:'scene.js'}); console.log(0) }
    catch(e){ console.log(e.name==='SyntaxError'?Number(/^scene\\.js:(\\d+)/.exec(e.stack)?.[1]||-1):-1) }"""
    try:
        proc = subprocess.run(["node", "-e", code], input=js, encoding="utf8",
                              env={k:v for k,v in os.environ.items()
                                   if k.upper() in ("PATH","SYSTEMROOT","WINDIR","TEMP","TMP")},
                              capture_output=True, timeout=5, check=True)
        line = int(proc.stdout)
        return line if line >= 0 else None
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def diagnose(root, task, reason, source, context):
    stage = reason.split(".")[0]
    try:
        with (root / task.attempt_id / "render.log").open("rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size-16384))
            tail = f.read().lower()
    except OSError:
        tail = b""
    def report(code, title, action="wait_user", confidence="confirmed", line=None):
        key = [stage, code, line, digest(source["js"].encode()) if line else None]
        return dict(schema="diagnosis.v1", stage=stage, code=code, title=title,
                    signature=digest(dump(key).encode()), action=action, confidence=confidence,
                    line=line, context=context, attempt_id=task.attempt_id)

    if "interrupted" in reason or b"render_cancelled_by_sigint" in tail:
        return report("interrupted", "上次制作被中断，请确认后手动恢复。")
    if "QuotaExceeded" in reason or "quota_exhausted" in reason:
        return report("quota", "模型额度不足，请等待额度恢复。")
    if "Rejected" in reason:
        return report("rejected", "请求未被接收，请先核对任务版本与锁定状态。", confidence="unknown")
    if stage == "repair":
        return report("repair_stopped", "修复未完成，已停止。请检查原画面或提交修改。", "stop")
    if stage == "restore":
        return report("source_missing", "无法核验保存的源码，请检查项目文件。")
    if "FileNotFoundError" in reason or b"enoent" in tail:
        return report("missing_file", "文件或渲染程序缺失，请检查素材和本地环境。", confidence="suspected")
    if b"enospc" in tail or b"no space left" in tail or b"disk full" in tail:
        return report("disk_full", "磁盘空间不足，请清理空间后重试。")
    if stage == "render" and source:
        if b"eagain" in tail or b"resource temporarily unavailable" in tail:
            return report("temporary", "本机资源暂时不可用，可复用原源码重试。", "restore_render")
        line = syntax(source.get("js"))
        if line and context:
            return report("js_syntax", f"本机复现了动效脚本第 {line} 行附近的语法错误。",
                          "repair_source", line=line)
    return report("unknown", "没有足够证据定位原因，已停止自动处理。", confidence="unknown")


def apply_patch(js, proposal, line):
    if not isinstance(proposal, dict) or set(proposal) != {"before", "after"}:
        raise RepairStopped("invalid_patch")
    before, after = proposal["before"], proposal["after"]
    if (not all(isinstance(x, str) and len(x) <= 240 for x in (before, after))
            or not before or js.count(before) != 1 or before == after):
        raise RepairStopped("ambiguous_patch")
    i = 0
    while i < min(len(before), len(after)) and before[i] == after[i]:
        i += 1
    pos = js.index(before) + i
    a, b = before[i:], after[i:]
    while a and b and a[-1] == b[-1]:
        a, b = a[:-1], b[:-1]
    if (max(len(a), len(b)) != 1 or any(c not in "()[]{},;:" for c in a+b)
            or abs(js[:pos].count("\n")+1-line) > 2):
        raise RepairStopped("outside_scope")
    updated = js.replace(before, after, 1)
    if syntax(updated) != 0:
        raise RepairStopped("syntax_persists")
    return updated


def candidate(w, root, task, model, context):
    parent = task.inputs["repair"]
    old = work_queue.saved_source(w, parent["attempt_id"])
    if not old or context != parent["context"] or syntax(old["js"]) != parent["line"]:
        raise RepairStopped("evidence_changed")
    s = w.snapshot()
    group = s["groups"][task.group_id]
    if set(group["shot_ids"]).intersection(s["locked"]) or s["state"] != "producing":
        raise RepairStopped("inactive")
    work_queue.checkpoint(w, task, "sending")
    answer = model(w, root / "workers" / task.attempt_id, "repair",
                   dict(code=parent["code"], line=parent["line"], js=old["js"],
                        shots=task.inputs["shots"], instruction=task.inputs.get("instruction","")),
                   task)
    return dict(old, js=apply_patch(old["js"], answer, parent["line"]))
