from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from perihelion.runtime.creator import router


class Fake:
    def __init__(self):
        self.data = {"project_id": "p", "workflow_id": "w", "version": 1,
                         "state": "awaiting_plan", "revision_id": "plan1"}

    def snapshot(self, workflow, request):
        return self.data

    def command(self, cmd, request):
        if cmd["expected_version"] != self.data["version"] or self.data.get("locked"):
            raise HTTPException(409)
        if cmd["op"] == "approve_plan":
            self.data.update(state="awaiting_cut", revision_id="cut2")
        elif cmd["op"] == "approve_cut":
            self.data.update(state="accepted")
        else:
            self.data.update(locked=True)
        self.data["version"] += 1
        return self.data


def test_review():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    url = "/studio-v4/w"
    assert client.get(url).status_code == 403
    client.headers["X-Studio"] = "creator"
    assert client.get(url).status_code == 503
    app.state.studio_v4 = Fake()

    def post(op, number, version, rev, **payload):
        return client.post(url, json={"schema": "command.v1", "command_id": str(number),
            "project_id": "p", "workflow_id": "w", "expected_version": version,
            "target_revision_id": rev, "op": op, "payload": payload})

    assert post("edit", 0, 1, "plan1", group_id="g", instruction="改", scope="card").status_code == 422
    assert post("approve_plan", 1, 1, "plan1").status_code == 200
    assert post("approve_plan", 2, 1, "plan1").status_code == 409
    assert client.get(url).json()["revision_id"] == "cut2"
    assert post("approve_cut", 3, 2, "cut2").json()["state"] == "accepted"
    assert post("lock", 4, 3, "cut2", group_id="g").status_code == 200
    assert post("edit", 5, 4, "cut2", group_id="g", instruction="改").status_code == 409
