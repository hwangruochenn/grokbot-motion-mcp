"""Local Studio theme settings, independent of the workflow database."""
import json, re, os, threading, uuid
from pathlib import Path
from fastapi import HTTPException, Request
from urllib.parse import urlsplit

_lock = threading.Lock()
def _read(path):
    return json.loads(path.read_bytes()) if path.exists() else {"version":0,"settings":{}}

def selected(root, group):
    cfg = _read(root / "visual.json")["settings"]
    return [cfg[k] for k in ("*", group) if k in cfg]

def install_styles(app, host):
    @app.post("/v4-visual")
    async def visual(request:Request):
        origin = request.headers.get("origin","")
        if (urlsplit(origin).hostname not in ("127.0.0.1","localhost","::1")
            or origin != str(request.base_url).rstrip("/")
            or request.headers.get("x-studio-visual")!="1"):
            raise HTTPException(403,"请在本机工作台操作")
        data = await request.json()
        key = data["key"]
        workflow = host._authorized(key, request)
        path = workflow.store.root / "visual.json"
        with _lock:
            state = _read(path)
            if "target" not in data:
                return state
            if data.get("version") != state["version"]:
                raise HTTPException(409,"其他标签页已修改风格，请刷新后再保存")
            target = data["target"]
            if target!="*" and target not in workflow.snapshot()["groups"]:
                raise HTTPException(400,"组编号无效")
            val = data.get("value")
            if val is None:
                state["settings"].pop(target,None)
            else:
                if set(val)!={"name","guide","note","keep"} or any(
                    not isinstance(val[k],str) or len(val[k])>4000 for k in ("name","guide","note")
                ) or type(val["keep"]) is not bool:
                    raise HTTPException(400,"请检查风格内容与长度")
                state["settings"][target]=val
            state["version"]+=1

            path.parent.mkdir(parents=True,exist_ok=True)
            tmp=path.with_suffix("."+uuid.uuid4().hex+".tmp")
            tmp.write_text(json.dumps(state,ensure_ascii=False),encoding="utf8")
            os.replace(tmp,path)
            return state
