import json

from fastapi import APIRouter, HTTPException, Query

from .evidence import evidence


def router(ledger):
    api = APIRouter(prefix="/m9")

    @api.get("/projects/{project}/runs")
    def runs(project: str):
        return ledger.rows(
            "SELECT workflow,job,error FROM workflows LEFT JOIN gaps USING(job) WHERE project=?",
            project,
        )

    @api.get("/runs/{workflow}/timeline")
    def timeline(
        workflow: str, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000)
    ):
        return ledger.timeline(workflow, after, limit)

    @api.get("/segments/{segment}/revisions")
    def revisions(segment: str, workflow: str):
        return ledger.revisions(workflow, segment)

    @api.get("/runs/{workflow}/evidence")
    def adopted(workflow: str, after: int = Query(0, ge=0)):
        return evidence(ledger, workflow, after)

    @api.get("/experiments/{experiment}/metrics")
    def metrics(experiment: str):
        import re

        if re.fullmatch("[a-f0-9]{64}", experiment):
            path = ledger.path.parent / "m9" / experiment / "report.json"
            if path.is_file():
                return json.loads(path.read_bytes())
        raise HTTPException(404)

    return api
