"""Execution graph supplied by the caller. No model-based plan generation."""

from graphlib import TopologicalSorter
from typing import Literal, Self

from pydantic import Field, model_validator

from .models import ID, Model, Nat, Pos


class Task(Model):
    task_id: ID
    kind: ID
    depends_on: list[ID] = Field(default_factory=list)
    status: Literal["pending", "running", "waiting", "succeeded", "failed", "cancelled"] = "pending"
    step_ids: list[ID] = Field(default_factory=list)


class ExecutionPlan(Model):
    plan_id: ID
    plan_version: Pos
    revision: Nat
    tasks: list[Task] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        edges = {t.task_id: t.depends_on for t in self.tasks}
        if len(edges) != len(self.tasks) or any(
            set(ds) - edges.keys() or len(ds) != len(set(ds)) for ds in edges.values()
        ):
            raise ValueError("unknown or duplicate task/dependency")
        TopologicalSorter(edges).prepare()
        for t in self.tasks:
            if t.status in ("running", "succeeded", "waiting") and not self.unlocked(t):
                raise ValueError("unsatisfied dependency")
        return self

    def unlocked(self, task):
        return set(task.depends_on) <= {t.task_id for t in self.tasks if t.status == "succeeded"}

    def ready(self):
        return [t for t in self.tasks if t.status == "pending" and self.unlocked(t)]

    def change(self, task_id, status, step=None):
        task = next(t for t in self.tasks if t.task_id == task_id)
        allowed = {
            "pending": {"running", "cancelled"},
            "running": {"waiting", "failed", "succeeded", "cancelled"},
            "waiting": {"running", "cancelled"},
            "failed": {"pending", "cancelled"},
        }
        if (
            status not in allowed.get(task.status, set())
            or status == "running"
            and not self.unlocked(task)
        ):
            raise ValueError("illegal task transition")
        task.status = status
        if step and step not in task.step_ids:
            task.step_ids.append(step)
