"""Offline fault classification and narrowly bounded JavaScript repair."""

import json
import os
import re
import subprocess
from html.parser import HTMLParser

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
        proc = subprocess.run(
            ["node", "-e", code],
            input=js,
            encoding="utf8",
            env={
                k: v
                for k, v in os.environ.items()
                if k.upper() in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
            },
            capture_output=True,
            timeout=5,
            check=True,
        )
        line = int(proc.stdout)
        return line if line >= 0 else None
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


class Targets(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.names = set()
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.names.add(tag)
        for key, value in attrs:
            if key == "id" and value:
                self.names.add("#" + value)
            if key == "class" and value:
                self.names.update("." + x for x in value.split())


# Parse only. Node ships Acorn with the runtime. Fail closed on incompatible builds.
AST = r"""
const acorn=require('internal/deps/acorn/acorn/dist/acorn')
const src=require('node:fs').readFileSync(0,'utf8')
const tree=acorn.parse(src,{ecmaVersion:'latest',locations:true})
let out=[], uncertain=false
function add(type,n,value){
 out.push([type,Array.from(src.slice(0,n.start)).length,src.slice(n.start,n.end),n.loc.start.line,value])
}
function visit(n){
 if (!n || typeof n!='object') return
 if(n.type==='CallExpression' && n.callee.type==='MemberExpression'){
   let f=n.callee, name=f.property.name, args=n.arguments
   let anim=['tl','gsap'].includes(f.object.name)&&['to','from','fromTo','set'].includes(name)
   if(anim || ['querySelector','querySelectorAll','getElementById'].includes(name)){
     let a=args[0]
     if(a?.type==='Literal' && typeof a.value==='string')
       add('target',a,(name==='getElementById'?'#':'')+a.value)
     else uncertain=true
   }
   if(anim){
     for(let v of args.slice(1)){
       if(v.type==='ObjectExpression'){
         for(let prop of v.properties){
           if(prop.computed || prop.type!=='Property') continue
           let key=prop.key.name??prop.key.value
           if(['duration','delay'].includes(key)||prop.value.name==='NaN')add('param:'+key,prop.value,null)
         }
       }
     }
     if(args[1]?.type!=='ObjectExpression' && args.length>=3 && args[1])add('duration',args[1],null)
     if(args.length>(name==='fromTo'?3:2))add('position',args.at(-1),null)
   }
 }
 for(let key in n)if(key!=='loc')visit(n[key])
}
visit(tree)
console.log(JSON.stringify([out,uncertain]))
"""


# The fallback only accepts direct calls and flat literal argument lists.
FALLBACK = r"""
const src=require('node:fs').readFileSync(0,'utf8')
const lex=/\s+|\/\/[^\r\n]*|\/\*[\s\S]*?\*\/|"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|[a-zA-Z_$][\w$]*|(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?|./gu
const tokens=[]
function abstain(){console.log('[[],true]');process.exit(0)}
for(const m of src.matchAll(lex)){
 const t=m[0]
 if(/^\s|^\/[/*]/.test(t))continue
 if(['\x60','/','\\'].includes(t))abstain()
 tokens.push({t,pos:m.index})
}
const out=[]
function emit(type,start,end,value=null){
 const i=tokens[start].pos,j=tokens[end].pos+tokens[end].t.length
 const prefix=src.slice(0,i)
 out.push([type,Array.from(prefix).length,src.slice(i,j),prefix.split(/\r\n?|\n/).length,value])
}
const at=i=>tokens[i]?.t
for(let i=0;i<tokens.length;i++){
 const name=at(i)
 if(at(i+1)!=='(' || at(i-1)!=='.')continue
 const anim=['tl','gsap'].includes(at(i-2))&&['to','from','fromTo','set'].includes(name)
 if(!anim&&!['querySelector','querySelectorAll','getElementById'].includes(name))continue
 const a=at(i+2)
 if(!/^["']/.test(a)||a.includes('\\')||![',',')'].includes(at(i+3)))abstain()
 emit('target',i+2,i+2,(name==='getElementById'?'#':'')+a.slice(1,-1))
 if(!anim)continue
 let object=false,arg=0
 for(let j=i+3;j<tokens.length && at(j)!==')';j++){
   const t=at(j)
   if(t==='('||t==='['||t==='{'&&object)abstain()
   if(t==='{'){object=true;continue}
   if(t==='}'){object=false;continue}
   if(t===','&&!object){arg++;continue}
   if(object && at(j+1)===':' && ['{',','].includes(at(j-1))){
      const key=t.replace(/^['"]|['"]$/g,'')
      let k=j+2,end=at(k)==='-'?k+1:k
      if(!['duration','delay'].includes(key)&&at(k)!=='NaN')continue
      if(![',','}'].includes(at(end+1)) || !/^(?:NaN|\d|\.\d)/.test(at(end)))abstain()
      emit(key,k,end)
   }else if(!object && at(j-1)===',' && arg>0){
      const end=t==='-'?j+1:j
      if(![',',')'].includes(at(end+1)))abstain()
      if(/^(?:NaN|\d|\.\d)/.test(at(end)))emit(arg===1?'duration':'position',j,end)
   }
 }
}
console.log(JSON.stringify([out,false]))
"""


def inspect_scene(scene, limit=None):
    js = scene.get("js")
    line = syntax(js)
    if line is None:
        return {"code": "unavailable"}
    if line:
        return {"code": "js_syntax", "line": line}
    for command in (["node", "--expose-internals", "-e", AST], ["node", "-e", FALLBACK]):
        try:
            result = subprocess.run(
                command,
                input=js,
                encoding="utf8",
                env={
                    k: v
                    for k, v in os.environ.items()
                    if k.upper() in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
                },
                capture_output=True,
                timeout=5,
                check=True,
            )
            items, uncertain = json.loads(result.stdout)
            break
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    else:
        return {"code": "unavailable"}
    names = Targets(scene.get("html", "")).names
    mutable = re.search(
        r"createElement|innerHTML|insertAdjacent|setAttribute|classList|\.id\s*=|appendChild|className",
        js,
    )
    for key, start, raw, line, name in items:
        if key == "target":
            if mutable or "html" not in scene or not re.fullmatch(r"[.#][\w-]+", name):
                uncertain = True
                continue
            if name in names:
                continue
            code = "missing_dom_target"
        else:
            key = key.removeprefix("param:")
            if raw != "NaN":
                if not re.fullmatch(r"-?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?", raw):
                    continue
                value = float(raw)
                if not (key == "duration" and value < 0 or limit is not None and value > limit):
                    continue
            code = "invalid_timeline_value"
        return {"code": code, "line": line, "start": start, "raw": raw, "target": name}
    return {"code": "uncertain" if uncertain else "ok"}


def bounded(diagnosis, used, exhausted):
    if used or exhausted:
        return dict(
            diagnosis, action="stop", title=diagnosis["title"] + " 已达到本轮修复或尝试上限。"
        )
    return diagnosis


def duration(task):
    shots = getattr(task, "inputs", {}).get("shots", [])
    return (shots[-1]["end_ms"] - shots[0]["start_ms"]) / 1000 if shots else None


def diagnose(root, task, reason, source, context):
    stage = reason.split(".")[0]
    try:
        with (root / task.attempt_id / "render.log").open("rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 16384))
            tail = f.read().lower()
    except OSError:
        tail = b""
    tail += b" " + reason.lower().encode()

    def report(code, title, action="wait_user", confidence="confirmed", line=None):
        key = [stage, code, line, digest(source["js"].encode()) if line else None]
        return {
            "schema": "diagnosis.v1",
            "stage": stage,
            "code": code,
            "title": title,
            "signature": digest(dump(key).encode()),
            "action": action,
            "confidence": confidence,
            "line": line,
            "context": context,
            "attempt_id": task.attempt_id,
        }

    if "interrupted" in reason or b"sigint" in tail:
        return report("interrupted", "上次制作被中断，请确认后手动恢复。")
    if any(
        token in tail
        for token in (
            b"quotaexceeded",
            b"quota_exhausted",
            b"quota exceeded",
            b"insufficient_quota",
        )
    ):
        return report("quota", "模型额度不足，请等待额度恢复。")
    if "Rejected" in reason:
        return report(
            "rejected", "请求未被接收，请先核对任务版本与锁定状态。", confidence="unknown"
        )
    if stage == "repair":
        return report("repair_stopped", "修复未完成，已停止。请检查原画面或提交修改。", "stop")
    if stage == "restore":
        return report("source_missing", "无法核验保存的源码，请检查项目文件。")
    if "FileNotFoundError" in reason or b"enoent" in tail:
        return report(
            "missing_file", "文件或渲染程序缺失，请检查素材和本地环境。", confidence="suspected"
        )
    if b"enospc" in tail or b"no space left" in tail or b"disk full" in tail:
        return report("disk_full", "磁盘空间不足，请清理空间后重试。")
    if stage == "render" and source:
        if b"eagain" in tail or b"resource temporarily unavailable" in tail:
            return report("temporary", "本机资源暂时不可用，可复用原源码重试。", "restore_render")
        finding = inspect_scene(source, duration(task))
        line = finding.get("line")
        code = finding["code"]
        if code in ("uncertain", "unavailable"):
            return report("unknown", "无法静态确认目标或解析环境。", confidence=code)
        if code in ("missing_dom_target", "invalid_timeline_value") and context:
            title = "静态选择器目标缺失" if code == "missing_dom_target" else "动画时间参数异常"
            return report(code, title, "repair_source", line=line)
        if line and context:
            return report(
                "js_syntax",
                f"本机复现了动效脚本第 {line} 行附近的语法错误。",
                "repair_source",
                line=line,
            )
    return report("unknown", "没有足够证据定位原因，已停止自动处理。", confidence="unknown")


def apply_patch(js, proposal, line, *, code="js_syntax", scene=None, limit=None):
    if not isinstance(proposal, dict) or set(proposal) != {"before", "after"}:
        raise RepairStopped("invalid_patch")
    before, after = proposal["before"], proposal["after"]
    if (
        not all(isinstance(x, str) and len(x) <= 240 for x in (before, after))
        or not before
        or js.count(before) != 1
        or before == after
    ):
        raise RepairStopped("ambiguous_patch")
    if type(line) is not int or line < 1:
        raise RepairStopped("invalid_location")
    if code != "js_syntax":
        if not scene or scene.get("js") != js:
            raise RepairStopped("missing_scene")
        found = inspect_scene(scene, limit)
        if found["code"] != code or found.get("line") != line or "start" not in found:
            raise RepairStopped("wrong_diagnosis")
        updated = js.replace(before, after, 1)
        start = found["start"]
        end = start + len(found["raw"])
        replacement = updated[start : len(updated) - len(js) + end]
        if updated != js[:start] + replacement + js[end:]:
            raise RepairStopped("outside_literal")
        if code == "missing_dom_target":
            old = found["raw"]
            prefix = old[1] if old[1] in "#." else ""
            if not re.fullmatch(
                re.escape(old[0] + prefix) + r"[\w-]+" + re.escape(old[0]), replacement
            ):
                raise RepairStopped("invalid_selector")
        elif not re.fullmatch(r"(?:0|[1-9]\d*)(?:\.\d+)?", replacement):
            raise RepairStopped("invalid_number")
        if inspect_scene(dict(scene, js=updated), limit)["code"] != "ok":
            raise RepairStopped("verification_failed")
        return updated
    i = 0
    while i < min(len(before), len(after)) and before[i] == after[i]:
        i += 1
    pos = js.index(before) + i
    a, b = before[i:], after[i:]
    while a and b and a[-1] == b[-1]:
        a, b = a[:-1], b[:-1]
    if (
        max(len(a), len(b)) != 1
        or any(c not in "()[]{},;:" for c in a + b)
        or abs(js[:pos].count("\n") + 1 - line) > 2
    ):
        raise RepairStopped("outside_scope")
    updated = js.replace(before, after, 1)
    if syntax(updated) != 0 or (
        scene is not None
        and inspect_scene(dict(scene, js=updated), limit)["code"] not in ("ok", "uncertain")
    ):
        raise RepairStopped("syntax_persists")
    return updated


def candidate(w, root, task, model, context):
    parent = task.inputs["repair"]
    old = work_queue.saved_source(w, parent["attempt_id"])
    finding = inspect_scene(old, duration(task)) if old else {}
    if (
        not old
        or context != parent["context"]
        or finding.get("line") != parent["line"]
        or finding.get("code") != parent["code"]
    ):
        raise RepairStopped("evidence_changed")
    s = w.snapshot()
    group = s["groups"][task.group_id]
    if set(group["shot_ids"]).intersection(s["locked"]) or s["state"] != "producing":
        raise RepairStopped("inactive")
    work_queue.checkpoint(w, task, "sending")

    def propose(data):
        return model(w, root / "workers" / task.attempt_id, "repair", data, task)

    return attempt(old, parent, duration(task), propose)


def attempt(old, parent, limit, propose):
    if parent["action"] != "repair_source" or parent["confidence"] != "confirmed":
        raise RepairStopped("not_repairable")
    answer = propose(request(old, parent, limit))
    return dict(
        old,
        js=apply_patch(
            old["js"], answer, parent["line"], code=parent["code"], scene=old, limit=limit
        ),
    )


def request(scene, diagnosis, limit):
    data = {
        "code": diagnosis["code"],
        "line": diagnosis["line"],
        "js": scene["js"],
        "limit_seconds": limit,
    }
    if diagnosis["code"] == "missing_dom_target":
        data["targets"] = sorted(Targets(scene["html"]).names)
    return data
