"""Opt-in single provider. No browser-supplied URLs, prompts or tool arguments."""

from typing import Literal

import httpx

from perihelion.projects.alignment import StrictModel
from perihelion.projects.intent_analysis import IntentModel


class Plan(StrictModel):
    action: Literal["assemble", "stop"]


class Verdict(StrictModel):
    action: Literal["accept", "stop"]


class Director:
    def __init__(self, settings):
        self.settings = settings
        self.calls = []
        self.summary = None

    def decide(self, schema, payload):
        with httpx.Client() as client:
            model = IntentModel(self.settings, client)
            reply = model(
                "你是唯一的技术合成 Agent。输入为脱敏清单和可选校验。"
                "检查分段连续、锁定、已烧字幕、仅一份主音轨或明确无声。"
                "安全时调用 assemble 按原序原时长拼接，禁止更改内容。"
                "收到校验后核对帧数、首尾帧、音轨数量和音画误差，通过才 accept。异常一律 stop。",
                payload,
                schema,
            )
            self.calls.append({"model": model.name, "usage": reply.usage, "phase": schema.__name__})
            return schema.model_validate_json(reply.content).action

    def plan(self, summary):
        self.summary = summary
        return self.decide(Plan, {"manifest": summary})

    def review(self, checks):
        return self.decide(Verdict, {"manifest": self.summary, "checks": checks})


class FakeDirector:
    """Offline contract fixture. Never registered in the web application."""

    def plan(self, summary):
        return "assemble"

    def review(self, checks):
        return "accept" if checks["decoded_edges"] == 2 else "stop"
