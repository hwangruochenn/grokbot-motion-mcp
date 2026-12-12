"""Analyze a confirmed M1 snapshot in two model stages."""

from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Literal

import httpx
from pydantic import ValidationError

from perihelion.config import Settings

from .alignment import StrictModel
from .context_builder import ContextBuilder, input_refs
from .intent import (
    Boundary,
    IntentAttempt,
    IntentFrame,
    IntentRun,
    IntentSegment,
    Segmentation,
    build_query,
    validate_boundaries,
    validate_frame,
)
from .workflow import Project

PROMPT_VERSION = "segmentation_v1+intent_extraction_v1"
_PROMPTS = Path(__file__).resolve().parents[1] / "prompts"


def response_schema(schema: type[StrictModel]) -> dict:
    """Require all model fields while keeping old saved frames and manual plans readable."""
    spec = schema.model_json_schema()
    definitions = spec["$defs"]
    if schema is Segmentation:
        spec["properties"]["global_context"] = {"$ref": "#/$defs/GlobalContext"}
    if schema is IntentFrame:
        for key in ("semantic_hint", "structure_hint"):
            del spec["properties"][key]
        for legacy in ("many_to_one", "one_to_many"):
            definitions["Relation"]["properties"]["type"]["enum"].remove(legacy)
    for model in [spec, *definitions.values()]:
        model["required"] = list(model["properties"])
        for prop in model["properties"].values():
            prop.pop("default", None)
    return spec


@dataclass(frozen=True)
class ModelReply:
    content: str
    usage: dict[str, int] = field(default_factory=dict)


class IntentModel:
    def __init__(self, settings: Settings, client: httpx.Client) -> None:
        self.name = settings.intent_model
        self.url = (settings.intent_base_url or settings.embed_base_url).rstrip("/")
        self.key = settings.intent_api_key or (
            settings.embed_api_key if self.url == settings.embed_base_url.rstrip("/") else ""
        )
        if not self.key:
            raise ValueError("Set PERIHELION_INTENT_API_KEY for the selected intent model endpoint")
        self.timeout = settings.intent_timeout_sec
        self.client = client

    def __call__(self, system: str, payload: dict, schema: type[StrictModel]) -> ModelReply:
        body = {
            "model": self.name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "strict": True,
                    "schema": response_schema(schema),
                },
            },
        }
        if self.name.startswith("qwen") and "dashscope" in self.url:
            body["enable_thinking"] = False
        response = self.client.post(
            f"{self.url}/chat/completions",
            headers={"Authorization": f"Bearer {self.key}"},
            json=body,
            timeout=self.timeout,
        )
        response.raise_for_status()
        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise ValueError("model returned no completion") from exc
        if not content or not isinstance(content, str):
            raise ValueError("model returned no JSON text")
        usage = {
            key: value for key, value in (data.get("usage") or {}).items() if type(value) is int
        }
        return ModelReply(content, usage)


def revise_intent(
    run_id: int, run: IntentRun, segment_number: int, frame: IntentFrame
) -> IntentRun:
    if not 1 <= segment_number <= len(run.segments):
        raise ValueError("segment number out of range")
    if run.segmentation_degraded:
        raise ValueError(
            "provide reviewed boundaries before revising an intent with failed segmentation"
        )
    index = segment_number - 1
    segment = run.segments[index]
    if run.prompt_version == "1":
        before = [cue for item in run.segments[:index] for cue in item.subtitles][-4:]
        after = [cue for item in run.segments[index + 1 :] for cue in item.subtitles][:4]
    else:
        before = run.segments[index - 1].subtitles if index else []
        after = run.segments[index + 1].subtitles if index + 1 < len(run.segments) else []
    validate_frame(
        frame,
        segment.subtitles,
        before,
        after,
        run.global_context,
        legacy=run.prompt_version == "1",
    )
    revised = segment.model_copy(
        update={
            "frame": frame,
            "degraded": False,
            "route_query": build_query(segment.subtitles, frame),
        }
    )
    return run.model_copy(
        update={
            "segments": [*run.segments[:index], revised, *run.segments[index + 1 :]],
            "parent_run_id": run_id,
            "reviewed_segment": segment_number,
        }
    )


def analyze_project(
    project: Project,
    *,
    model_name: str,
    complete: Callable[[str, dict, type[StrictModel]], ModelReply],
    boundaries: Segmentation | None = None,
    max_workers: int = 1,
) -> IntentRun:
    builder = ContextBuilder(project)
    segment_prompt = (_PROMPTS / "segmentation_v1.md").read_text(encoding="utf8")
    extract_prompt = (_PROMPTS / "intent_extraction_v1.md").read_text(encoding="utf8")
    if not 1 <= max_workers <= 16:
        raise ValueError("max_workers must be between 1 and 16")
    attempts: list[IntentAttempt] = []
    subtitles = project.subtitles

    def validated[Result: StrictModel](
        stage: Literal["segment", "extract"],
        number: int | None,
        prompt: str,
        payload: dict,
        schema: type[Result],
        validator: Callable[[Result], None],
        log: list[IntentAttempt],
    ) -> Result | None:
        for _ in range(2):
            attempt = IntentAttempt(
                stage=stage,
                segment_number=number,
                input_refs=input_refs(payload),
                prompt_digest=sha256(prompt.encode()).hexdigest(),
            )
            started = monotonic()
            try:
                reply = complete(prompt, payload, schema)
                attempt.raw = reply.content
                attempt.usage = reply.usage
                parsed = schema.model_validate_json(reply.content)
                validator(parsed)
                return parsed
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                if code not in {408, 429, 500, 502, 503, 504}:
                    raise ValueError(f"intent model API returned HTTP {code}") from exc
                attempt.error = f"intent model temporarily unavailable (HTTP {code})"
                return None
            except httpx.TransportError as exc:
                attempt.error = f"intent model connection failed ({type(exc).__name__})"
                return None
            except ValidationError as exc:
                attempt.error = str(exc.errors(include_url=False, include_input=False)[:12])
            except ValueError as exc:
                attempt.error = str(exc)
            finally:
                attempt.elapsed_ms = round((monotonic() - started) * 1000)
                log.append(attempt)
            payload = {
                **payload,
                "repair": {
                    "previous_output": attempt.raw,
                    "error": attempt.error,
                    "instruction": "按错误修正，返回完整 JSON。",
                },
            }
        return None

    def check_plan(plan: Segmentation) -> None:
        validate_boundaries(plan, subtitles)
        if plan.global_context is None:
            raise ValueError("global_context required for automatic segmentation")

    if boundaries is None:
        boundaries = validated(
            "segment",
            None,
            segment_prompt,
            builder.segmentation(),
            Segmentation,
            check_plan,
            attempts,
        )
    else:
        validate_boundaries(boundaries, subtitles)
    segmentation_degraded = boundaries is None
    if boundaries is None:
        boundaries = Segmentation(
            boundaries=[Boundary(end_id=subtitles[-1].id, reason="待确认全稿分段")]
        )
    info = boundaries.global_context
    indexes = {line.id: index for index, line in enumerate(subtitles, 1)}
    chunks = []
    start = 0
    for boundary in boundaries.boundaries:
        end = indexes[boundary.end_id]
        chunks.append(subtitles[start:end])
        start = end

    def extract(index: int) -> tuple[IntentSegment, list[IntentAttempt]]:
        current = chunks[index]
        before = chunks[index - 1] if index else []
        after = chunks[index + 1] if index + 1 < len(chunks) else []
        reason = boundaries.boundaries[index].reason
        log: list[IntentAttempt] = []

        def check_frame(frame: IntentFrame) -> None:
            validate_frame(frame, current, before, after, info)

        frame = None
        if not segmentation_degraded:
            frame = validated(
                "extract",
                index + 1,
                extract_prompt,
                builder.extraction(info, before, current, after, reason),
                IntentFrame,
                check_frame,
                log,
            )
        return IntentSegment(
            subtitles=current,
            boundary_reason=reason,
            frame=frame,
            degraded=frame is None,
            route_query=build_query(current, frame),
        ), log

    segments = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for segment, log in pool.map(extract, range(len(chunks))):
            segments.append(segment)
            attempts.extend(log)
    return IntentRun(
        global_context=info,
        project_id=project.id,
        source_revision=project.revision,
        audio_sha256=project.audio.sha256,
        model=model_name,
        prompt_version=PROMPT_VERSION,
        segmentation_degraded=segmentation_degraded,
        segments=segments,
        attempts=attempts,
    )
