"""MCP Server exposing Perihelion routing & verification tools to Grokbot / Claude / Cursor.

Day 7 deliverable:
- Wraps the exact same `PerihelionStore` + `HybridRouter` + `SubBeatVerifier` kernel
- Enforces 9-bucket `DiscourseTag` (`Literal[...]`) -> JSON Schema `enum` so LLMs never invent tags
- Supports local `stdio` subprocess pipe (zero network config) and `streamable-http` / `sse` tunnels
- Never writes logs to `stdout` so `stdio` JSON-RPC framing stays strictly uncorrupted
"""

from __future__ import annotations

import argparse
import secrets
import sqlite3
import sys
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from perihelion import __version__
from perihelion.config import Settings, get_settings
from perihelion.feedback import FeedbackDiffRequest, FeedbackDiffResult, FeedbackLearner
from perihelion.ingest import create_embedder, ingest_path
from perihelion.motion.director import Board, Director, Segment, Visual
from perihelion.projects.workflow import Project, ProjectStore
from perihelion.review_sessions import (
    ReviewCreateRequest,
    ReviewNotFound,
    ReviewSegmentInput,
    ReviewSessionCreated,
    ReviewSessionResult,
    ReviewSessionService,
)
from perihelion.router import CandidateCard, HybridRouter, RouteQuery
from perihelion.schemas import (
    ActionBeat,
    AsrSegment,
    ChoreographyCard,
    DiscourseTag,
    PlannedCard,
    VerificationResult,
)
from perihelion.store import PerihelionStore
from perihelion.verifier import SubBeatVerifier

_SERVER_INSTRUCTIONS = (
    "Perihelion 口播视频组合动效策略与子节拍校验引擎。\n"
    "标准编排工作流：\n"
    "discourse_hint 必须去题材化，写内部逻辑与表达关系，例如「四个候选横向对比后淘汰选出唯一胜者」"
    "或「四个模块依次拼装成完整系统」。禁止堆砌无人机、摄像头、分辨率等原稿题材名词。\n"
    "1. 按口播修辞段落调用 `search_motion_cards` 检索 Top-3 候选组合动效卡（注意查看 materials 槽位要求、actions 子节拍链与 disambiguation_note 易混辨析提示）；\n"
    "2. 组装整条时间轴草案后，必须调用 `verify_choreography_plan` 执行零幻觉硬校验；\n"
    "3. 若返回 `passed=False`，请严格参照每条违规的 `suggested_fix` 局部修正秒数或补齐素材，再次校验直至 `passed=True`。\n"
    "整期人工选卡时，先将全文按修辞与口播时间切成互不重叠的段落，再调用 "
    "`create_review_session` 并将 review_url 发给创作者。"
    "等创作者确认定稿后，调用 `get_review_session`，使用 final_selection 中对应段落的卡片规格编排。"
)


# ======================================================================
# Agent-Optimized Compact Output Schemas (Token-Efficient Context Supply)
# ======================================================================


class McpCandidateSummary(BaseModel):
    """Compact candidate card contract tailored for LLM context windows (omits noisy source ASR)."""

    card_uid: str = Field(description="全局唯一卡片 ID，排入时间轴时必须原样引用")
    id: str = Field(description="短 ID（如 hook / pain / A / parts）")
    title: str
    intent: str
    tags: list[str]
    duration: float = Field(description="原卡基准时长（秒）")
    required_material_count: int = Field(description="必须提供的素材槽位最少数量")
    materials: list[str] = Field(description="各项必需素材槽位说明")
    cue_chain: str = Field(description="内部子动作口播触发拓扑链")
    actions: list[ActionBeat] = Field(description="内部子动作列表及相对起始秒数 clip_sec")
    final_score: float
    semantic_score: float
    structural_bonus: float = 0.0
    bandit_theta: float | None = None
    recency_penalty: float = 0.0
    disambiguation_note: str | None = Field(
        default=None,
        description="易混卡片对比辨析规则或近期人工换卡纠错提示（若非空请务必遵循）",
    )

    @classmethod
    def from_candidate(cls, cand: CandidateCard) -> McpCandidateSummary:
        c = cand.card
        return cls(
            card_uid=c.card_uid,
            id=c.id,
            title=c.title,
            intent=c.intent,
            tags=c.tags,
            duration=c.duration,
            required_material_count=len(c.materials),
            materials=c.materials,
            cue_chain=c.cue_chain,
            actions=c.actions,
            final_score=round(cand.final_score, 4),
            semantic_score=round(cand.semantic_score, 4),
            structural_bonus=round(cand.structural_bonus, 4),
            bandit_theta=round(cand.bandit_theta, 4) if cand.bandit_theta is not None else None,
            recency_penalty=round(cand.recency_penalty, 4),
            disambiguation_note=cand.disambiguation_note,
        )


class McpSearchResult(BaseModel):
    count: int
    discourse_tag: DiscourseTag
    candidates: list[McpCandidateSummary]


class McpSubtitleReceipt(BaseModel):
    project_id: str
    audio_sha256: str
    revision: int
    subtitle_count: int
    visuals_confirmed: bool

    @classmethod
    def from_project(cls, project: Project) -> McpSubtitleReceipt:
        return cls(
            project_id=project.id,
            audio_sha256=project.audio.sha256,
            revision=project.revision,
            subtitle_count=len(project.subtitles),
            visuals_confirmed=project.visuals is not None,
        )


class McpSubtitleRequestStatus(BaseModel):
    status: Literal["committed", "not_found"]
    receipt: McpSubtitleReceipt | None


M1RequestId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]


def _m1_storage_error(exc: OSError | sqlite3.Error) -> ToolError:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        return ToolError("M1_RETRYABLE_BUSY: 项目数据库繁忙，请保留原 request_id 重试。")
    return ToolError("无法读写 M1 项目，检查本地项目目录和数据库。")


# ======================================================================
# MCPServer Factory
# ======================================================================


def create_mcp_server(
    settings: Settings | None = None,
    *,
    auto_seed: bool = False,
    director: Director | None = None,
) -> MCPServer:
    """Create a configured `MCPServer` sharing the Perihelion SQLite WAL kernel."""
    cfg = settings or get_settings()
    embedder = create_embedder(cfg)
    store = PerihelionStore(db_path=cfg.db_path, embed_dim=embedder.dim)

    if auto_seed and store.count_cards() == 0 and cfg.samples_dir.exists():
        report = ingest_path(cfg.samples_dir, store, embedder=embedder)
        # IMPORTANT: Always log to stderr, NEVER stdout (stdout carries MCP JSON-RPC frames)
        print(
            f"[perihelion-mcp] Auto-seeded {report.inserted} sample cards into {cfg.db_path}",
            file=sys.stderr,
        )

    router = HybridRouter(
        store=store,
        embedder=embedder,
        intent_weight=cfg.intent_weight,
        utterance_weight=cfg.utterance_weight,
        structural_weight=cfg.structural_weight,
    )
    verifier = SubBeatVerifier(store=store)
    learner = FeedbackLearner(store=store, embedder=embedder)
    review_sessions = ReviewSessionService(store, router, learner, cfg.studio_media_root)

    server = MCPServer(
        "perihelion",
        title="Perihelion Motion Policy & Verifier",
        description="Hybrid retrieval, Contextual Bandit reranking, and deterministic sub-beat verification for spoken-video motion choreography.",
        instructions=_SERVER_INSTRUCTIONS,
        version=__version__,
    )

    @server.tool(
        name="search_motion_cards",
        title="检索口播组合动效候选卡",
        description=(
            "根据目标口播段落的台词文本、修辞结构意图、时长与可用素材上限，"
            "执行双路向量召回 + Contextual Bandit 重排，返回精简 Top-K 组合动效候选卡及易混辨析规则。"
        ),
    )
    def search_motion_cards(
        asr_text: Annotated[
            str,
            Field(description="当前口播段落台词文本；若已传 asr_segments 可留空自动拼接"),
        ] = "",
        discourse_hint: Annotated[
            str,
            Field(
                description=(
                    "必须用去题材化的内部逻辑与表达关系，如「四个候选横向对比后淘汰选出唯一胜者」"
                    "或「四个模块依次拼装成完整系统」。禁止堆砌无人机、摄像头、分辨率等原稿题材名词。"
                )
            ),
        ] = "",
        discourse_tag: Annotated[
            DiscourseTag,
            Field(
                description=(
                    "修辞场景枚举桶（9选1）：hook(开场悬念) / pain(痛点转折) / contrast(正反对比) / "
                    "selection(多选一淘汰) / composition(多部件拼装整体) / steps(步骤递进) / "
                    "demo(实操演示) / summary(金句收束) / general(通用)"
                )
            ),
        ] = "general",
        asr_segments: Annotated[
            list[AsrSegment] | None,
            Field(
                description="可选逐句 Whisper ASR 时间戳列表；未显式传 duration_sec 时自动推算跨度"
            ),
        ] = None,
        duration_sec: Annotated[
            float | None,
            Field(gt=0.0, description="目标口播段落时长（秒），仅对极端时长比例施加软惩罚"),
        ] = None,
        max_materials: Annotated[
            int | None,
            Field(ge=0, description="当前最多可提供的素材槽位数量上限（SQL 预过滤）"),
        ] = None,
        used_card_ids: Annotated[
            list[str] | None,
            Field(description="同视频前序段落已使用的卡片 ID 列表（按时间顺序传入，用于抑制连撞）"),
        ] = None,
        final_top_k: Annotated[
            int,
            Field(ge=1, le=10, description="最终返回的候选动效卡数量（默认 3）"),
        ] = 3,
        explore: Annotated[
            bool,
            Field(
                description=(
                    "是否启用 Thompson Sampling 随机探索采样；"
                    "默认 False 使用后验均值稳定排序（避免千卡冷启动随机抖动）"
                )
            ),
        ] = False,
    ) -> McpSearchResult:
        query = RouteQuery(
            asr_segments=asr_segments or [],
            asr_text=asr_text,
            discourse_hint=discourse_hint,
            discourse_tag=discourse_tag,
            duration_sec=duration_sec,
            max_materials=max_materials,
            used_card_ids=used_card_ids or [],
            final_top_k=final_top_k,
        )
        try:
            hits = router.route(query, explore=explore)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        return McpSearchResult(
            count=len(hits),
            discourse_tag=discourse_tag,
            candidates=[McpCandidateSummary.from_candidate(item) for item in hits],
        )

    @server.tool(
        name="verify_choreography_plan",
        title="确定性校验时间轴编排草案",
        description=(
            "对编排好的动效时间轴草案执行零幻觉硬检查："
            "1) 区间合法与同轨零重叠；2) 子节拍严格递增且不越界；"
            "3) 入句首拍吸附在最近 ASR 句首 ±0.8s 内（已锚定句首的长句内后续连续列举动作可按语速自然铺开，切勿过早挤压在句首导致后半段静止）；"
            "4) 真实 card_uid 存在性与素材槽位完备性。"
            "若 passed=False，请按 violations[].suggested_fix 修正后重新校验。"
        ),
    )
    def verify_choreography_plan(
        draft_cards: Annotated[
            list[PlannedCard],
            Field(description="待校验的时间轴动效卡片编排列表"),
        ],
        asr_segments: Annotated[
            list[AsrSegment] | None,
            Field(description="目标视频逐句 ASR 时间戳列表，用于二分校验句首吸附误差"),
        ] = None,
        video_duration_sec: Annotated[
            float | None,
            Field(gt=0.0, description="目标视频总时长上限（秒）；未传时默认取 ASR 最大结束秒数"),
        ] = None,
    ) -> VerificationResult:
        return verifier.verify(
            draft_cards,
            asr_segments or [],
            video_duration_sec=video_duration_sec,
        )

    @server.tool(
        name="get_motion_card",
        title="按 ID 查询单张组合动效卡详情",
        description="根据全局唯一 `card_uid` 获取该组合动效卡的完整 JSON 规格契约。",
    )
    def get_motion_card(
        card_uid: Annotated[
            str,
            Field(min_length=1, description="全局唯一卡片 ID，如 'FredTalk:xxxx:pain'"),
        ],
    ) -> ChoreographyCard:
        card = store.get_card(card_uid)
        if card is None:
            raise ToolError(
                f"动效库中不存在 card_uid='{card_uid}'，请先调用 search_motion_cards 获取合法 ID"
            )
        return card

    @server.tool(
        name="record_export_feedback",
        title="记录创作者定稿修改反馈（Implicit Diff）",
        description=(
            "对比 Agent 初稿 `draft_cards` 与人工定稿 `final_cards`，"
            "自动提取 kept / tweaked / replaced / deleted 偏好信号，更新 Bandit 后验并沉淀错题记忆。"
            "支持 `event_id` 幂等去重与 `session_only` 临时特例隔离。"
        ),
    )
    def record_export_feedback(
        event_id: Annotated[
            str,
            Field(min_length=1, description="客户端幂等事件 ID（重复提交不会二次修改权重）"),
        ],
        draft_cards: Annotated[
            list[PlannedCard],
            Field(description="Agent 初选的时间轴卡片列表"),
        ],
        final_cards: Annotated[
            list[PlannedCard],
            Field(description="创作者微调/换卡后导出的最终时间轴卡片列表"),
        ],
        asr_segments: Annotated[
            list[AsrSegment] | None,
            Field(description="可选原片或当前视频的逐句 ASR 列表，用于记录换卡语境台词"),
        ] = None,
        session_only: Annotated[
            bool,
            Field(description="若为 True，视为单期临时风格特例，不写入全局长期 Bandit 与记忆库"),
        ] = False,
    ) -> FeedbackDiffResult:
        return learner.process_diff(
            FeedbackDiffRequest(
                event_id=event_id,
                draft_cards=draft_cards,
                final_cards=final_cards,
                asr_segments=asr_segments or [],
                session_only=session_only,
            )
        )

    @server.tool(
        name="create_review_session",
        title="创建整期口播选卡会话",
        description="提交已切分的整期口播段落，返回审核链接。默认从前十重排到前五，rerank=false 查看粗召回前十。",
    )
    def create_review_session(
        title: Annotated[str, Field(min_length=1, max_length=200)],
        segments: Annotated[list[ReviewSegmentInput], Field(min_length=1, max_length=120)],
        rerank: bool = True,
    ) -> ReviewSessionCreated:
        try:
            return review_sessions.create(
                ReviewCreateRequest(title=title, segments=segments, rerank=rerank)
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(
        name="get_review_session",
        title="读取整期选卡定稿",
        description=(
            "读取选卡进度和定稿状态。finalized 后的 final_selection 含每段最终卡号、"
            "时间范围、口播，以及完整 card.actions 与 card.materials，可继续生成最终时间轴。"
        ),
    )
    def get_review_session(session_id: str) -> ReviewSessionResult:
        try:
            detail = review_sessions.get(session_id)
        except ReviewNotFound as exc:
            raise ToolError(str(exc)) from exc
        return ReviewSessionResult.model_validate(detail.model_dump(exclude={"segments"}))

    if cfg.m1_project_dir is not None:
        project_store = ProjectStore(cfg.m1_project_dir)

        @server.tool(
            name="submit_m1_subtitles",
            title="回传已确认录音的最终 SRT 字幕",
            description=(
                "提交创作者已确认录音对应的完整 SRT 正文，保留字幕和时间码，省略 Markdown 围栏。"
                "从最新 M1 brief 原样复制 project_id、audio_sha256 和 revision。"
                "为每次新提交生成 request_id。超时后先用 get_m1_subtitle_request 查询，"
                "重试时复用相同 request_id 和原始参数。"
                "成功后请创作者确认正式底片。"
            ),
        )
        def submit_m1_subtitles(
            project_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")],
            audio_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")],
            expected_revision: Annotated[int, Field(ge=1, description="最新 M1 brief 的 revision")],
            srt_text: Annotated[str, Field(min_length=1, description="完整标准 SRT 文本")],
            request_id: M1RequestId | None = None,
        ) -> McpSubtitleReceipt:
            try:
                project = project_store.receive_srt(
                    project_id, audio_sha256, expected_revision, srt_text, request_id
                )
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            except (OSError, sqlite3.Error) as exc:
                raise _m1_storage_error(exc) from exc
            return McpSubtitleReceipt.from_project(project)

        @server.tool(
            name="get_m1_subtitle_request",
            title="查询历史字幕提交回执",
            description="按项目和 request_id 查询是否已提交及当时的回执。not_found 表示暂未查到提交记录。",
        )
        def get_m1_subtitle_request(
            project_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")],
            request_id: M1RequestId,
            expected_payload_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None,
        ) -> McpSubtitleRequestStatus:
            try:
                project = project_store.get_subtitle_request(
                    project_id, request_id, expected_payload_hash
                )
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            except (OSError, sqlite3.Error) as exc:
                raise _m1_storage_error(exc) from exc
            if project is None:
                return McpSubtitleRequestStatus(status="not_found", receipt=None)
            return McpSubtitleRequestStatus(
                status="committed", receipt=McpSubtitleReceipt.from_project(project)
            )

    if director is not None:
        register_director(server, director)
    return server


def register_director(server: MCPServer, director: Director) -> None:
    """Install only on a host-authorized, project-bound director session."""

    def invoke(fn, *args):
        try:
            return fn(*args)
        except FileNotFoundError:
            code, retry = ("index_missing" if fn == director.search else "not_found"), False
        except KeyError:
            code, retry = "not_found", False
        except PermissionError:
            code, retry = "forbidden", False
        except ValueError as exc:
            from perihelion.runtime.workflow_v4 import Rejected

            if isinstance(exc, Rejected):
                return exc.detail
            code, retry = (
                ("conflict" if str(exc) == "immutable revision conflict" else "invalid_reference"),
                False,
            )
        except Exception:  # noqa: BLE001 - redact provider and host errors at the MCP boundary
            code, retry = "service_failed", True
        return {
            "code": code,
            "message": code.replace("_", " "),
            "retryable": retry,
            "current_version": None,
        }

    @server.tool(name="director_intents")
    def intents(segments: list[Segment]) -> dict[str, Any]:
        """Validate Codex segments against project subtitles and save intent bundles."""
        return invoke(director.intents, segments)

    @server.tool(name="director_search")
    def search(bundle_id: str, segment_id: str) -> dict[str, Any]:
        """Retrieve full and local candidates. A failed search blocks planning."""
        return invoke(director.search, bundle_id, segment_id)

    @server.tool(name="director_evidence")
    def evidence(query_id: str, candidate_id: str) -> dict[str, Any]:
        """Read actions and original media for a ranked candidate."""
        return invoke(director.evidence, query_id, candidate_id)

    @server.tool(name="director_frame")
    def frame(query_id: str, candidate_id: str, action_index: int) -> dict[str, Any]:
        """Extract a JPEG from the original clip at the selected action."""
        return invoke(director.frame, query_id, candidate_id, action_index)

    @server.tool(name="director_visual")
    def visual(bundle_id: str, plan: Visual) -> dict[str, Any]:
        """Check mandatory retrieval and save an immutable visual proposal."""
        return invoke(director.visual, bundle_id, plan)

    @server.tool(name="director_storyboard")
    def storyboard(board: Board, save: bool = False) -> dict[str, Any]:
        """Validate or save a storyboard. Does not approve or dispatch."""
        return invoke(director.storyboard, board, save)

    @server.tool(name="director_read")
    def read(kind: Literal["intents", "query", "visual", "board"], key: str) -> dict[str, Any]:
        """Read a project record by bundle, query or revision ID."""
        return invoke(director.get, kind, key)

    @server.tool(name="director_submit")
    def submit(
        revision_id: str, command_id: str, expected_version: int, target_revision_id: str
    ) -> dict[str, Any]:
        """Submit a saved proposal to the bound workflow for user review only."""
        return invoke(
            director.submit, revision_id, command_id, expected_version, target_revision_id
        )

    def install(name):
        def dispatch(payload: dict) -> dict[str, Any]:
            """Call a scoped host service. Authorization and version checks live in the service."""
            if name in ("project_task", "project_revision") and (
                payload.get("op", "read") not in {"status", "list", "read"} or "actor" in payload
            ):
                return {
                    "code": "forbidden",
                    "message": "operation denied",
                    "retryable": False,
                    "current_version": None,
                }
            fn = director.services.get(name)
            if fn is None:
                return {
                    "code": "unavailable",
                    "message": name,
                    "retryable": False,
                    "current_version": None,
                }
            return invoke(fn, payload)

        server.tool(name=name)(dispatch)

    for name in (
        "project_snapshot",
        "project_task",
        "project_revision",
        "render_group",
        "extract_frame",
        "compose_cut",
        "recall_preferences",
        "record_feedback",
    ):
        install(name)


class _TokenGuardMiddleware:
    """Constant-time ASGI token guard supporting Bearer header or `?token=` query param."""

    def __init__(self, app: ASGIApp, expected_token: str) -> None:
        self.app = app
        self._expected = expected_token.encode("utf-8")

    def _extract_token(self, scope: Scope) -> str | None:
        for raw_key, raw_val in scope.get("headers", ()):
            if raw_key.lower() == b"authorization":
                text = raw_val.decode("latin-1").strip()
                if text.lower().startswith("bearer "):
                    return text[7:].strip()
        qs = scope.get("query_string", b"").decode("latin-1")
        if qs:
            vals = parse_qs(qs).get("token")
            if vals and vals[0]:
                return vals[0]
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        provided = self._extract_token(scope)
        if not provided or not secrets.compare_digest(provided.encode("utf-8"), self._expected):
            resp = JSONResponse(
                {"detail": "缺少或无效的 MCP Token 认证凭据"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


def create_mcp_http_app(
    server: MCPServer,
    *,
    transport: Literal["streamable-http", "sse"] = "streamable-http",
    host: str = "127.0.0.1",
    api_token: str | None = None,
) -> ASGIApp:
    """Build Starlette ASGI app compatible with Cloudflare/ngrok reverse-proxy Host headers."""
    tunnel_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    if transport == "streamable-http":
        app: ASGIApp = server.streamable_http_app(
            host=host,
            transport_security=tunnel_security,
        )
    else:
        app = server.sse_app(
            host=host,
            transport_security=tunnel_security,
        )

    if api_token is not None:
        if not api_token.strip():
            raise ValueError("HTTP authentication requires a non-empty API token")
        return _TokenGuardMiddleware(app, api_token)
    return app


mcp = create_mcp_server()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the Perihelion MCP Server.")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "sse"),
        default="stdio",
        help="MCP transport: 'stdio' for local subprocess, 'streamable-http'/'sse' for HTTP tunnel.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for HTTP transports.")
    parser.add_argument("--port", type=int, default=8001, help="Bind port for HTTP transports.")
    parser.add_argument("--m1-project", type=Path, help="Local project directory for M1 callbacks.")
    parser.add_argument(
        "--no-auto-seed",
        action="store_true",
        help="Disable automatic import of samples_dir when database is empty.",
    )
    parser.add_argument(
        "--require-token",
        action="store_true",
        help="Enforce Bearer header or ?token= authentication on HTTP tunnel endpoints.",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Explicit token override when --require-token is enabled (defaults to PERIHELION_API_TOKEN).",
    )
    args = parser.parse_args(argv)

    cfg = get_settings()
    if args.m1_project is not None:
        cfg = cfg.model_copy(update={"m1_project_dir": args.m1_project})
    server = create_mcp_server(cfg, auto_seed=not args.no_auto_seed)
    transport: Literal["stdio", "streamable-http", "sse"] = args.transport
    if transport == "stdio":
        server.run(transport="stdio")
    else:
        import uvicorn

        active_token: str | None = (args.token or cfg.api_token) if args.require_token else None
        asgi_app: Any = create_mcp_http_app(
            server,
            transport=transport,
            host=args.host,
            api_token=active_token,
        )
        uvicorn.run(asgi_app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
