"""Host mounts this router with its own authentication and project authorization."""

from fastapi import APIRouter, HTTPException, Request, Response

from .models import AgentState, RunCommand, RunCreate
from .store import Conflict


def create_router(runtime, authorize):
    router = APIRouter(prefix="/api/runtime/v1")

    def check(request, project):
        if authorize(request, project) is not True:
            raise HTTPException(403, "project unavailable")

    def checked(fn, *args):
        try:
            return fn(*args)
        except Conflict as e:
            raise HTTPException(409, e.detail) from e
        except (LookupError, OSError) as e:
            raise HTTPException(404, "run or artifact unavailable") from e
        except (ValueError, TypeError) as e:
            raise HTTPException(422, "invalid runtime input") from e

    def state(request, run_id):
        s = checked(runtime.get, run_id)
        check(request, s.project_id)
        return s

    @router.post("/runs", response_model=AgentState, status_code=202)
    def create(request: Request, body: RunCreate):
        check(request, body.project_id)
        return checked(runtime.create, body)

    @router.get("/runs/{run_id}", response_model=AgentState)
    def get(request: Request, run_id: str):
        return state(request, run_id)

    @router.post("/runs/{run_id}/commands", response_model=AgentState, status_code=202)
    def command(request: Request, run_id: str, body: RunCommand):
        state(request, run_id)
        return checked(runtime.command, run_id, body)

    @router.get("/runs/{run_id}/events")
    def events(request: Request, run_id: str, after: int = 0, limit: int = 100):
        state(request, run_id)
        return checked(runtime.store.events, run_id, after, limit)

    @router.get("/runs/{run_id}/artifacts/{artifact_id}")
    def artifact(request: Request, run_id: str, artifact_id: str):
        s = state(request, run_id)
        with runtime.store.tx(False) as c:
            ref, data = checked(runtime.store.read, c, s, artifact_id)
        media = "video/mp4" if ref.kind in {"preview", "export"} else "application/json"
        return Response(
            data,
            media_type=media,
            headers={
                "X-Artifact-Kind": ref.kind,
                "X-Execution": s.execution,
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    return router
