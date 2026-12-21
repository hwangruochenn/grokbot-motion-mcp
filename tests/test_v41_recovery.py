from concurrent.futures import ThreadPoolExecutor

import pytest
from test_v4_a import done, make, ready, send

from perihelion.render.production import Workspace
from perihelion.runtime import work_queue as queue
from perihelion.runtime.assembly import sha
from perihelion.runtime.store import Store
from perihelion.runtime.workflow_v4 import Rejected, Workflow


def expire(w):
    with w.store.tx() as c:
        c.execute("UPDATE v41_work SET expires=0")


def test_concurrent_claim_and_fencing(tmp_path):
    w = make(tmp_path)
    task, = ready(w)
    version = w.snapshot()["version"]
    with ThreadPoolExecutor(4) as pool:
        workers = list(pool.map(lambda _: queue.claim(w, task), range(4)))
    first, = [x for x in workers if x]
    queue.checkpoint(first, task)
    assert w.snapshot()["version"] == version
    with pytest.raises(Rejected):
        send(w, "abandon_attempt", group_id="0", attempt_id=task.attempt_id)
    expire(w)
    second = queue.claim(make(tmp_path), task)
    assert second.lease[-1] == 2
    with pytest.raises(queue.Superseded):
        queue.checkpoint(first, task, "sending")
    assert not first.finish(done(task))
    assert second.finish(done(task))
    assert not second.finish(done(task))
    assert w.snapshot()["version"] == version + 1


def test_result_unknown_never_auto_retries(tmp_path, monkeypatch):
    from perihelion.runtime import studio_engine
    w = make(tmp_path)
    task, = ready(w)
    worker = queue.claim(w, task)
    queue.checkpoint(worker, task, "sending")
    queue.checkpoint(worker, task, "waiting", {"thread_id":"thread", "turn_id":"turn"})
    expire(w)
    assert queue.claim(w, task) is None
    monkeypatch.setattr(studio_engine, "render", lambda *_: pytest.fail("duplicate request"))
    studio_engine.advance(make(tmp_path), tmp_path, {}, [], None)
    assert next(iter(queue.pending(w)))[1] == "unknown"
    send(w, "abandon_attempt", group_id="0", attempt_id=task.attempt_id)
    assert not worker.finish(done(task))
    assert w.snapshot()["groups"]["0"]["status"] == "blocked"
    send(w, "retry", group_id="0")
    retry, = w.dispatch()
    assert retry.attempt_id != task.attempt_id


def test_pause_ready_and_cancel(tmp_path):
    w = make(tmp_path)
    task, = ready(w)
    send(w, "pause")
    assert queue.claim(w, task) is None
    send(w, "resume")
    worker = queue.claim(w, task)
    send(w, "cancel")
    with pytest.raises(queue.Superseded):
        queue.checkpoint(worker, task)
    assert not worker.finish(done(task))


def test_verified_receipt_recovery(tmp_path, monkeypatch):
    import test_v4_a
    key = "a"*32
    root = tmp_path / ("b"*64) / key
    workspace = Store(root)
    (root / "brief.json").write_text("{}")
    ws = Workspace(root)
    w = Workflow(workspace, key, key, key, verify=ws.verify)
    original = test_v4_a.cmd
    def scoped(workflow, op, **kwargs):
        return dict(original(workflow, op, **kwargs), project_id=key, workflow_id=key)
    monkeypatch.setattr(test_v4_a, "cmd", scoped)
    task, = ready(w)
    worker = queue.claim(w, task)
    queue.checkpoint(worker, task, "rendering")
    folder = root / task.attempt_id
    folder.mkdir()
    preview = folder / "preview.mp4"
    preview.write_bytes(b"original")
    result = dict(done(task), preview_artifact_id=sha(preview))
    from perihelion.runtime.contracts import ProductionResult
    wire = ProductionResult.model_validate(result).wire()
    ws._record(wire, {preview.relative_to(root).as_posix(): sha(preview)})
    assert (folder / "studio-receipt.json").exists()
    queue.scan_receipts(tmp_path)
    assert w.snapshot()["groups"]["0"]["status"] == "running"
    expire(w)
    preview.write_bytes(b"changed")
    queue.scan_receipts(tmp_path)
    assert w.snapshot()["groups"]["0"]["status"] == "running"
    preview.write_bytes(b"original")
    queue.scan_receipts(tmp_path)
    queue.scan_receipts(tmp_path)
    assert w.snapshot()["groups"]["0"]["result"] == wire
    assert not worker.finish(wire)
    assert sum(e["type"] == "production_result" for e in w.events()) == 1


def test_ready_restart_and_no_receipt(tmp_path, monkeypatch):
    from perihelion.runtime import studio_engine
    w = make(tmp_path)
    task, = ready(w)
    seen = []
    def fake(worker, root, t, prefs, model):
        seen.append(t.attempt_id)
        queue.checkpoint(worker, t, "sending")
        raise ConnectionError("ambiguous")
    monkeypatch.setattr(studio_engine, "render", fake)
    for _ in range(2):
        studio_engine.advance(make(tmp_path), tmp_path, {}, [], None)
    assert seen == [task.attempt_id]
    assert next(iter(queue.pending(w)))[1] == "unknown"


def test_saved_source_retry_after_abandon(tmp_path, monkeypatch):
    from perihelion.runtime import studio_engine
    w = make(tmp_path)
    task, = ready(w)
    worker = queue.claim(w, task)
    queue.checkpoint(worker, task, "rendering")
    queue.save_source(worker, task, b'{"html":"unique","css":"","js":""}')
    expire(w)
    send(w, "abandon_attempt", group_id="0", attempt_id=task.attempt_id)
    send(w, "retry", group_id="0")
    retry, = w.dispatch()
    assert retry.inputs["retry_render_attempt"] == task.attempt_id
    class Prefs:
        def recall(self, *args, **kwargs):
            return {"effective": {}}
    def fake_render(root, t, motion, **kwargs):
        assert motion["html"] == "unique"
        return done(t)
    monkeypatch.setattr("perihelion.render.freeform.render_scene", fake_render)
    queue.execute(w, retry, studio_engine.render, tmp_path, Prefs(),
                  lambda *_: pytest.fail("unexpected model call"))
    assert w.snapshot()["groups"]["0"]["status"] == "completed"
    (tmp_path / (task.attempt_id + ".source.json")).write_bytes(b"changed")
    with pytest.raises(ValueError):
        queue.saved_source(w, task.attempt_id)
