"""Content-addressed experiments. Only trusted adapters receive trial inputs."""

import json
import random
import sqlite3
import uuid
from contextlib import closing
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..runtime import memory, offline_checks, repair
from ..runtime.experiments import hash_of
from ..runtime.store import dump
from .metrics import metric


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    @property
    def digest(self):
        return hash_of(self.model_dump(mode="json"))


class CaseVersion(Record):
    id: str
    version: int = Field(default=1, ge=1)
    inputs: dict
    expected: dict = Field(default_factory=dict)
    source: Literal["synthetic_fixture", "recorded_replay", "historical_reviewed"] = (
        "synthetic_fixture"
    )


class DatasetVersion(Record):
    cases: tuple[CaseVersion, ...] = Field(min_length=1)
    version: int = Field(default=1, ge=1)


class ExperimentSpec(Record):
    mode: Literal["regrade", "replay", "regenerate"]
    arms: dict[str, dict]
    variable: str
    max_trials: int = Field(gt=0)
    repeat: int = Field(default=1, gt=0)
    grader_version: str = "1"


class Finding(Record):
    check: str
    status: Literal["pass", "fail", "unknown", "not_applicable", "grader_error"]


class TrialResult(Record):
    case: str
    arm: str
    repeat: int
    result: dict
    finding: Finding


class ExperimentContaminationError(ValueError):
    pass


def guard(spec):
    if set(spec.arms) != {"A", "B"}:
        raise ExperimentContaminationError("two arms required")
    path = spec.variable.split(".")
    valid = {"regenerate": {"retrieval"}, "replay": {"routing"}, "regrade": {"grader"}}
    switch = spec.mode == "regenerate" and len(path) == 2 and path[0] == "rules" and path[1]
    if not switch and spec.variable not in valid[spec.mode]:
        raise ExperimentContaminationError("unsupported variable")
    manifests = json.loads(dump(spec.arms))
    values = []
    for arm in manifests.values():
        if (
            spec.mode == "regenerate"
            and not {"model", "duration_ms", "assets", "rules"} <= arm.keys()
        ):
            raise ExperimentContaminationError("incomplete manifest")
        target = arm.get("rules") if switch else arm
        if not isinstance(target, dict) or path[-1] not in target:
            raise ExperimentContaminationError("missing variable")
        v = target.pop(path[-1])
        if type(v) is not (bool if switch else str):
            raise ExperimentContaminationError("invalid variable")
        values.append(v)
    if values[0] == values[1] or dump(manifests["A"]) != dump(manifests["B"]):
        raise ExperimentContaminationError("non-isolated change")


def replay(inputs, arm, folder):
    route = arm["routing"]
    if route not in ("off", "always", "material_focus"):
        raise ValueError("routing")
    rule = {
        "id": "focus",
        "version": 1,
        "scope": "global",
        "selector": "*",
        "target": "focus",
        "desired": "聚焦",
        "routing": route,
    }
    signal = memory.focus_signal(inputs.get("instruction", ""), inputs.get("material"))
    ctx = memory.resolve_context([] if route == "off" else [rule], "trial", signal=signal)
    states = {}
    actions = []
    for event in inputs.get("events", []):
        aid = event["attempt_id"]
        kind = event["type"]
        before, after = {
            "dispatched": (None, "running"),
            "receipt": ("running", "received"),
            "production_result": ("received", event.get("status")),
        }[kind]
        if states.get(aid) != before or not after:
            raise ValueError("invalid trace")
        states[aid] = after
        if after == "blocked":
            from types import SimpleNamespace

            task = SimpleNamespace(attempt_id="fixture")
            d = repair.diagnose(folder, task, event["reason"], event.get("scene"), "fixture")
            actions.append(repair.bounded(d, event.get("used"), False)["action"])
    return {"selected": bool(ctx["effective"]), "states": states, "actions": actions}


def execute(directory, dataset, spec, *, generate=None, grader=None, allow_model=False):
    guard(spec)

    if spec.mode == "regenerate" and (not generate or not allow_model):
        raise ValueError("explicit generator opt-in required")
    if len({c.id for c in dataset.cases}) != len(dataset.cases):
        raise ValueError("duplicate case")
    root = directory.resolve() / "experiments"
    if root.is_symlink():
        raise ValueError("unsafe directory")
    root.mkdir(exist_ok=True, parents=True)
    dataset = dataset.model_copy(deep=True)
    spec = spec.model_copy(deep=True)
    manifest = dump([dataset.model_dump(), spec.model_dump()])
    key = hash_of(manifest)
    path = root / "evaluation.sqlite3"
    if path.is_symlink():
        raise ValueError("unsafe database")
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS experiments42(id TEXT PRIMARY KEY,manifest TEXT);
        CREATE TABLE IF NOT EXISTS trials42(id TEXT,slot TEXT,body TEXT,PRIMARY KEY(id,slot));
        CREATE TABLE IF NOT EXISTS pairs42(id TEXT,slot TEXT,left_arm TEXT,PRIMARY KEY(id,slot));
        """)
        with db:
            db.execute("INSERT OR IGNORE INTO experiments42 VALUES(?,?)", (key, manifest))
        for case in dataset.cases:
            for i in range(spec.repeat):
                pair = hash_of([case.digest, i])
                with db:
                    db.execute(
                        "INSERT OR IGNORE INTO pairs42 VALUES(?,?,?)",
                        (key, pair, random.SystemRandom().choice(["A", "B"])),
                    )
                for name, arm in sorted(spec.arms.items()):
                    slot = hash_of([pair, name])
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        if db.execute(
                            "SELECT 1 FROM trials42 WHERE id=? AND slot=?", (key, slot)
                        ).fetchone():
                            continue
                        if (
                            db.execute(
                                "SELECT count(*) FROM trials42 WHERE id=?", (key,)
                            ).fetchone()[0]
                            >= spec.max_trials
                        ):
                            break
                        db.execute("INSERT INTO trials42 VALUES(?,?,NULL)", (key, slot))
                    folder = root / uuid.uuid4().hex
                    folder.mkdir()
                    args = json.loads(dump([case.inputs, arm]))
                    if spec.mode == "regrade":
                        if grader:
                            result = grader(*args)
                        else:
                            if arm["grader"] not in ("technical", "strict_dark"):
                                raise ValueError("unknown grader")
                            frozen = args[0]
                            frozen["id"] = frozen.get("attempt", frozen.get("id"))
                            result = offline_checks.scan(directory.resolve(), frozen)
                            if arm["grader"] == "strict_dark" and result.get("dark_ms"):
                                result["pass"] = False
                    elif spec.mode == "replay":
                        result = replay(*args, folder)
                    else:
                        result = generate(*args, folder)
                    passed = result.get("pass")
                    if case.expected:
                        passed = (
                            all(result[k] == v for k, v in case.expected.items())
                            if all(result.get(k) is not None for k in case.expected)
                            else None
                        )
                    finding = Finding(
                        check=spec.grader_version,
                        status="unknown" if passed is None else "pass" if passed else "fail",
                    )
                    trial = TrialResult(
                        case=case.digest, arm=name, repeat=i, result=result, finding=finding
                    )
                    with db:
                        db.execute(
                            "UPDATE trials42 SET body=? WHERE id=? AND slot=?",
                            (trial.model_dump_json(), key, slot),
                        )
        trials = dict(db.execute("SELECT slot,body FROM trials42 WHERE id=?", (key,)))
        mapping = dict(db.execute("SELECT slot,left_arm FROM pairs42 WHERE id=?", (key,)))
    results = {s: json.loads(b) for s, b in trials.items() if b}
    pairs = []
    for pair in mapping:
        a, b = [
            results.get(hash_of([pair, arm]), {}).get("finding", {}).get("status")
            for arm in ("A", "B")
        ]
        pairs.append(
            "unknown"
            if not {a, b} <= {"pass", "fail"}
            else "tie"
            if a == b
            else "win"
            if b == "pass"
            else "loss"
        )
    blind = {
        pair: [hash_of([pair, left]), hash_of([pair, "B" if left == "A" else "A"])]
        for pair, left in mapping.items()
    }
    return {
        "unresolved": [slot for slot, body in trials.items() if body is None],
        "unstarted": len(mapping) * 2 - len(trials),
        "blind": blind,
        "id": key,
        "trials": results,
        "mapping": mapping,
        "reserved": len(trials),
        "pairs": pairs,
        "wins": metric(pairs.count("win"), len(pairs) - pairs.count("unknown"), len(pairs)),
    }
