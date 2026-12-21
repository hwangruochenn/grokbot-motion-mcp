import pytest

from perihelion.evaluation.harness import (
    CaseVersion,
    DatasetVersion,
    ExperimentContaminationError,
    ExperimentSpec,
    execute,
)


def test_modes(tmp_path):
    ds = DatasetVersion(
        cases=(
            CaseVersion(
                id="x",
                inputs={
                    "material": False,
                    "events": [
                        {"type": "dispatched", "attempt_id": "t"},
                        {"type": "receipt", "attempt_id": "t"},
                        {"type": "production_result", "attempt_id": "t", "status": "completed"},
                    ],
                },
                expected={"selected": False},
            ),
        )
    )
    for mode, key, a, b in [
        ("regrade", "grader", "v1", "v2"),
        ("replay", "routing", "always", "material_focus"),
    ]:
        spec = ExperimentSpec(
            mode=mode, variable=key, arms={"A": {key: a}, "B": {key: b}}, max_trials=2
        )
        out = execute(
            tmp_path, ds, spec, grader=lambda inputs, arm: {"selected": arm["grader"] == "v1"}
        )
        assert out["pairs"] == ["win"]
        assert execute(tmp_path, ds, spec) == out


def test_isolation(tmp_path):
    ds = DatasetVersion(cases=(CaseVersion(id="x", inputs={}),))
    a = {"model": "stub", "duration_ms": 3000, "assets": [], "rules": {"focus": False}}
    b = dict(a, rules={"focus": True})
    spec = ExperimentSpec(
        mode="regenerate", arms={"A": a, "B": b}, variable="rules.focus", max_trials=2, repeat=2
    )
    with pytest.raises(ExperimentContaminationError):
        execute(
            tmp_path, ds, spec.model_copy(update={"arms": {"A": a, "B": dict(b, model="dirty")}})
        )
    with pytest.raises(ValueError):
        execute(tmp_path, ds, spec)
    folders = []

    def generate(inputs, arm, path):
        folders.append(path)
        assert path.parent == tmp_path / "experiments" and not list(path.iterdir())
        if len(folders) == 1:
            raise InterruptedError
        return {"pass": True}

    with pytest.raises(InterruptedError):
        execute(tmp_path, ds, spec, generate=generate, allow_model=True)
    report = execute(tmp_path, ds, spec, generate=generate, allow_model=True)
    assert report["reserved"] == len(set(folders)) == 2 and report["wins"]["unknown"] == 2
