"""Single-machine dispatch leases. Only pre-call work is safe to reclaim blindly."""
import json
import logging
import sqlite3
from copy import copy
from threading import Event, Thread
from time import time

from .contracts import ProductionResult, ProductionTask
from .store import digest, uid

TTL = 45
LOG = logging.getLogger(__name__)


class Superseded(Exception):
    pass


def enqueue(c, scope, task):
    c.execute("INSERT INTO v41_work(scope,attempt,phase) VALUES(?,?,'ready')",
              (scope, task.attempt_id))


def lookup(c, scope, aid):
    return c.execute("SELECT * FROM v41_work WHERE scope=? AND attempt=?", (scope, aid)).fetchone()


def status(row):
    if row is None:
        return "unknown"
    if row["phase"] == "ready" or row["expires"] > time():
        return row["phase"]
    return "ready" if row["phase"] == "preparing" else "unknown"


def current(s, task):
    group = s["groups"].get(task.group_id, {})
    return (s["state"] in ("paused", "producing") and group.get("status") == "running"
            and group["task"]["attempt_id"] == task.attempt_id
            and group["task"]["input_digest"] == task.input_digest)


def claim(w, task, *, recovering=False):
    with w.store.tx() as c:
        s = w._load(c)
        if not current(s, task) or (not recovering and s["state"] == "paused"):
            return None
        row = lookup(c, w.scope, task.attempt_id)
        if status(row) != ("unknown" if recovering else "ready"):
            return None
        if row is None:
            enqueue(c, w.scope, task)
        worker = copy(w)
        worker.lease = (task.attempt_id, uid(), (row["epoch"] if row else 0) + 1)
        aid, owner, epoch = worker.lease
        c.execute("UPDATE v41_work SET owner=?,epoch=?,expires=?,phase=? WHERE scope=? AND attempt=?",
                  (owner, epoch, time()+TTL, "recovering" if recovering else "preparing", w.scope, aid))
        return worker


def owns(c, w, aid):
    row = lookup(c, w.scope, aid)
    lease = getattr(w, "lease", None)
    if row is None or row["phase"] == "ready":
        return lease is None
    return (lease == (aid, row["owner"], row["epoch"]) and row["expires"] > time()
            and row["phase"] not in ("closed", "unknown"))


def checkpoint(w, task, phase=None, receipt=None):
    if not getattr(w, "lease", None):
        return
    with w.store.tx() as c:
        if not owns(c, w, task.attempt_id) or not current(w._load(c), task):
            raise Superseded()
        c.execute("UPDATE v41_work SET expires=?,phase=COALESCE(?,phase),"
                  "thread_id=COALESCE(?,thread_id),turn_id=COALESCE(?,turn_id) "
                  "WHERE scope=? AND attempt=?",
                  (time()+TTL, phase, (receipt or {}).get("thread_id"),
                   (receipt or {}).get("turn_id"), w.scope, task.attempt_id))


def save_source(w, task, raw):
    """Keep the exact model output independent of the shared cache and render folder."""
    if not getattr(w, "lease", None):
        return
    path = w.store.root / (task.attempt_id + ".source.json")
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(raw)
    tmp.replace(path)
    with w.store.tx() as c:
        if not owns(c, w, task.attempt_id) or not current(w._load(c), task):
            raise Superseded()
        c.execute("INSERT INTO v41_sources VALUES(?,?,?)", (w.scope, task.attempt_id, digest(raw)))


def saved_source(w, aid):
    with w.store.tx(False) as c:
        row = c.execute("SELECT sha256 FROM v41_sources WHERE scope=? AND attempt=?",
                        (w.scope, aid)).fetchone()
    if not row:
        return None
    raw = (w.store.root / (aid + ".source.json")).read_bytes()
    if digest(raw) != row[0]:
        raise ValueError("saved source mismatch")
    return json.loads(raw)


def close(c, scope, aid):
    c.execute("UPDATE v41_work SET phase='closed', expires=0 WHERE scope=? AND attempt=?",
              (scope, aid))


def heartbeat(worker, task, stop):
    while not stop.wait(TTL / 3):
        try:
            checkpoint(worker, task)
        except Superseded:
            return
        except sqlite3.Error:
            LOG.warning("Could not refresh production lease", exc_info=True)


def execute(w, task, render, root, prefs, model):
    worker = claim(w, task)
    if not worker:
        return
    stop = Event()
    pulse = Thread(target=heartbeat, args=(worker, task, stop), daemon=True)
    pulse.start()
    try:
        render(worker, root, task, prefs, model)
    except Superseded:
        return
    except Exception:
        LOG.exception("Production worker interrupted")
        with worker.store.tx() as c:
            row = lookup(c, worker.scope, task.attempt_id)
        if row and row["phase"] == "preparing":
            worker.finish({"schema": "production_result.v1", "attempt_id": task.attempt_id,
                               "input_digest": task.input_digest, "status": "blocked", "reason": "prepare.failed"})
    finally:
        stop.set()
        pulse.join()
        with worker.store.tx() as c:
            if owns(c, worker, task.attempt_id):
                c.execute("UPDATE v41_work SET phase='unknown', expires=0 WHERE scope=? AND attempt=?",
                          (w.scope, task.attempt_id))


def pending(w):
    with w.store.tx(False) as c:
        for group in w._load(c)["groups"].values():
            if group["status"] == "running":
                task = ProductionTask.model_validate(group["task"])
                yield task, status(lookup(c, w.scope, task.attempt_id))


def reconcile(w):
    """Verify a durable render receipt. Never infer failure from missing heartbeats."""
    for task, phase in list(pending(w)):
        if phase != "unknown":
            continue
        folder = w.store.root / task.attempt_id
        try:
            wire = ProductionResult.model_validate_json((folder / "studio-receipt.json").read_bytes())
            if (wire.attempt_id != task.attempt_id or wire.input_digest != task.input_digest
                    or wire.status != "completed" or not w.verify or not w.verify(wire.wire())):
                continue
        except (OSError, ValueError, TypeError):
            continue
        report = None
        try:
            scene = json.loads((folder / "scene.json").read_bytes())
            if isinstance(scene, dict):
                report = scene.get("design_report")
        except (ValueError, OSError):
            pass
        worker = claim(w, task, recovering=True)
        if worker:
            worker.finish(wire.wire(), design_report=report)


def scan_receipts(root):
    """Only reconcile existing jobs. Never start paid work or create a project."""
    import re
    from contextlib import closing

    from ..render.production import Workspace
    from .store import Store
    from .workflow_v4 import Workflow

    for db in root.glob("*/*/runtime.sqlite3"):
        key = db.parent.name
        if not (re.fullmatch("[a-f0-9]{32}", key) and re.fullmatch("[a-f0-9]{64}", db.parent.parent.name)):
            continue
        try:
            if db.resolve() != db or not (db.parent / "brief.json").is_file():
                continue
            with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True, timeout=1)) as c:
                if not c.execute("SELECT 1 FROM sqlite_master WHERE name='v41_work'").fetchone():
                    continue
                scope = 'v4:' + json.dumps([key, key], separators=(",", ":"))
                stale = c.execute("SELECT attempt FROM v41_work WHERE scope=? AND expires<=? "
                                  "AND phase NOT IN ('ready','closed','preparing')", (scope, time()))
                if not any(re.fullmatch("[a-f0-9]{32}", aid) and
                           (db.parent / aid / "studio-receipt.json").is_file() for aid, in stale):
                    continue
                if not c.execute("SELECT 1 FROM v4_state WHERE scope=?", (scope,)).fetchone():
                    continue
            w = Workflow(Store(db.parent), key, key, key, verify=Workspace(db.parent).verify)
            reconcile(w)
        except Exception:
            LOG.exception("Failed to reconcile local job %s", key)


def watch_receipts(root, stop):
    while not stop.is_set():
        try:
            scan_receipts(root)
        except Exception:
            LOG.exception("Receipt reconciliation scan failed")
        stop.wait(30)
