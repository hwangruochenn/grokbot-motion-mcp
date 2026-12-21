"""Local M7 inspector. Run with python -m perihelion.runtime.studio."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import perf_counter

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from perihelion.config import get_settings
from perihelion.studio_media import ClipFiles

from .codex_motion import router as codex_router
from .creator import router
from .review8 import router as review_router
from .service import Runtime
from .store import uid
from .studio_host import install


def register_v4(application, *, create, resolve, preference=None, decorate=None, registrations=()):
    """Install trusted host callbacks and optional provider registrations."""
    from .studio_v4 import StudioV4

    for register in registrations:
        register(application)
    application.state.studio_v4 = StudioV4(create, resolve, preference=preference, decorate=decorate)
    return application.state.studio_v4


@asynccontextmanager
async def lifespan(app):
    from .work_queue import watch_receipts

    stop = Event()
    root = getattr(app.state.studio_v4, "root", None)
    if root is None:
        yield
        return
    watcher = Thread(target=watch_receipts, args=(root, stop), daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stop.set()
        watcher.join(timeout=2)


app = FastAPI(lifespan=lifespan)
app.include_router(router)
app.include_router(review_router)
app.include_router(codex_router)
media_root = get_settings().studio_media_root / "videos"
if media_root.is_dir():
    app.mount("/media/videos", ClipFiles(directory=media_root), name="studio-media")
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
lock = Lock()
docs = Path(__file__).resolve().parents[3] / "docs"


class Session:
    def __init__(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.rt = Runtime(self.root)
        self.steps = []
        ref = self.rt.register_plan(docs, "m6_example.json")
        self.run = self.rt.create(
            {
                "schema_version": "run_create.v1",
                "command_id": uid(),
                "project_id": "demo",
                "group_id": "memory",
                "segment_ids": ["seg-1"],
                "revision": 1,
                "source_revision": 0,
                "intent_run_id": 0,
                "plan_ref": ref.model_dump(),
                "execution": "mock",
            }
        ).run_id
        self.command("preview", {"width": 640, "height": 360, "fps": 30})

    def command(self, op, payload):
        s = self.rt.get(self.run)
        self.rt.command(
            self.run,
            {
                "schema_version": "run_command.v1",
                "command_id": uid(),
                "expected_state_version": s.state_version,
                "expected_revision": s.revision,
                "op": op,
                "payload": payload,
            },
        )

    def snapshot(self):
        x = self.rt.store.get(self.run)
        with self.rt.store.tx(False) as c:
            events = [
                json.loads(r[0])
                for r in c.execute("SELECT body FROM events WHERE run=? ORDER BY seq", (self.run,))
            ]
        return {
            "state": x.state,
            "work": x.work,
            "candidates": x.candidates,
            "steps": self.steps,
            "events": events,
            "graph": x.graph,
            "video": x.state.status == "preview_ready" and any(self.root.rglob("test.mp4")),
        }

    def step(self):
        x = self.rt.store.get(self.run)
        if not x.work:
            raise HTTPException(409)
        start = perf_counter()
        s = self.rt.tick(self.run)
        self.steps.append(
            {
                "input": x.work,
                "status": s.status,
                "reason": s.wait_reason,
                "ms": round((perf_counter() - start) * 1000, 1),
                "revision": s.revision,
            }
        )


session = None


@app.get("/")
def page():
    return FileResponse(Path(__file__).with_name("creator.html"))


@app.get("/demo")
def demo():
    return FileResponse(Path(__file__).with_name("studio.html"))


@app.post("/control/{op}")
def control(op: str, token: str = ""):
    global session
    with lock:
        if session is None:
            session = Session()
        s = session.rt.get(session.run)
        if op != "read" and token != f"{session.run}-{s.state_version}":
            raise HTTPException(409)
        if op == "reset":
            session = Session()
        elif op == "step":
            session.step()
        elif op == "confirm":
            choices = session.rt.store.get(session.run).candidates
            if len(choices) != 1 or "confirm_asset" not in s.next_actions:
                raise HTTPException(409)
            session.command("confirm_asset", choices[0])
        elif op != "read":
            raise HTTPException(404)
        return session.snapshot()


@app.get("/video/{run}")
def video(run: str):
    with lock:
        if session and run == session.run and session.rt.get(run).status == "preview_ready":
            for path in session.root.rglob("test.mp4"):
                return FileResponse(path)
        raise HTTPException(404)


install(app, docs.parent / "data" / "studio_v4")

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8797)

