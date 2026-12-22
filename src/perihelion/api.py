"""FastAPI HTTP REST service exposing Perihelion policy engine to Overlay Studio.

Day 6 deliverable:
- `lifespan` async context manager managing single-instance store/router/verifier lifecycle
- `Depends` dependency injection + constant-time Bearer Token authentication (`401` on missing/invalid)
- Core endpoints: `/health`, `/api/v1/cards/ingest`, `/api/v1/cards`, `/api/v1/cards/search`, `/api/v1/plans/verify`
"""

from __future__ import annotations

import secrets
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from perihelion import __version__
from perihelion.config import Settings, get_settings
from perihelion.feedback import FeedbackDiffRequest, FeedbackDiffResult, FeedbackLearner
from perihelion.ingest import TextEmbedder, create_embedder, ingest_pack, ingest_path
from perihelion.review_sessions import (
    ReviewConflict,
    ReviewCreateRequest,
    ReviewDraftSelection,
    ReviewFinalizeRequest,
    ReviewInputError,
    ReviewNotFound,
    ReviewSessionCreated,
    ReviewSessionDetail,
    ReviewSessionService,
    ReviewSessionSummary,
)
from perihelion.router import CandidateCard, HybridRouter, RouteQuery
from perihelion.schemas import (
    AsrSegment,
    ChoreographyCard,
    DiscourseTag,
    ExtractedCardPack,
    PlannedCard,
    VerificationResult,
)
from perihelion.store import PerihelionStore
from perihelion.studio_media import STUDIO_DIR, CardMedia, ClipFiles, resolve_card_media
from perihelion.verifier import SubBeatVerifier

# auto_error=False ensures missing Authorization header returns 401 (not Starlette default 403)
_bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(slots=True)
class PolicyEngine:
    """Shared kernel state bound to `app.state.engine` during FastAPI lifespan."""

    settings: Settings
    store: PerihelionStore
    embedder: TextEmbedder
    router: HybridRouter
    verifier: SubBeatVerifier
    learner: FeedbackLearner

    @property
    def review_sessions(self) -> ReviewSessionService:
        return ReviewSessionService(
            self.store, self.router, self.learner, self.settings.studio_media_root
        )


# ======================================================================
# Request / Response DTOs
# ======================================================================


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str
    total_cards: int
    journal_mode: str


class IngestRequest(BaseModel):
    """Supports either inline JSON `pack` upload or local `input_path` import."""

    model_config = ConfigDict(str_strip_whitespace=True)

    pack: ExtractedCardPack | None = Field(
        default=None,
        description="直接上传的上游提取卡片包 JSON 对象（与 input_path 二选一）",
    )
    input_path: str | None = Field(
        default=None,
        description="本地 JSON 文件或目录路径；若 pack 与 input_path 均为空则默认导入 samples_dir",
    )


class IngestResponse(BaseModel):
    files_processed: int
    inserted: int
    skipped: int
    total_cards: int
    elapsed_ms: float


class SearchCardsRequest(BaseModel):
    """REST search payload aligned with HybridRouter + 9 canonical discourse tags."""

    model_config = ConfigDict(str_strip_whitespace=True)

    asr_segments: list[AsrSegment] = Field(default_factory=list)
    asr_text: str = Field(default="")
    discourse_hint: str = Field(default="")
    discourse_tag: DiscourseTag = Field(default="general")
    duration_sec: float | None = Field(default=None, gt=0.0)
    max_materials: int | None = Field(default=None, ge=0)
    used_card_ids: list[str] = Field(default_factory=list)
    top_k: int = Field(default=15, ge=1, le=100)
    final_top_k: int = Field(default=3, ge=1, le=20)
    explore: bool = Field(
        default=True,
        description="True 启用 Thompson Sampling 探索采样；False 使用后验均值确定性排序",
    )


class SearchCardsResponse(BaseModel):
    count: int
    candidates: list[CandidateCard]


class VerifyPlanRequest(BaseModel):
    draft_cards: list[PlannedCard] = Field(default_factory=list)
    asr_segments: list[AsrSegment] = Field(default_factory=list)
    video_duration_sec: float | None = Field(default=None, gt=0.0)


# ======================================================================
# Dependency Injection: Engine State & Bearer Token Auth
# ======================================================================


def get_engine(request: Request) -> PolicyEngine:
    """Retrieve the lifespan-managed PolicyEngine instance from `app.state`."""
    engine: PolicyEngine | None = getattr(request.app.state, "engine", None)
    if engine is None:
        raise RuntimeError("PolicyEngine 未初始化：请确认 FastAPI lifespan 已正常启动")
    return engine


EngineDep = Annotated[PolicyEngine, Depends(get_engine)]
BearerCredsDep = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)]


async def require_bearer_token(
    credentials: BearerCredsDep,
    engine: EngineDep,
) -> str:
    """Validate `Authorization: Bearer <token>` in constant time; reject with 401 on failure."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少 Bearer Token 认证凭据",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not engine.settings.api_token.strip():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="API Token 未配置")
    expected = engine.settings.api_token.encode("utf-8")
    provided = credentials.credentials.encode("utf-8")
    if not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效的 Bearer Token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return credentials.credentials


# ======================================================================
# API Routes
# ======================================================================

v1_router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_bearer_token)])


@v1_router.post("/cards/ingest", response_model=IngestResponse)
async def ingest_cards_endpoint(
    payload: IngestRequest,
    engine: EngineDep,
) -> IngestResponse:
    """幂等导入动效卡片包（支持直接传 JSON Payload 或指定本地样本目录）。"""
    t0 = time.perf_counter()

    if payload.pack is not None:
        inserted, skipped = ingest_pack(payload.pack, engine.store, embedder=engine.embedder)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return IngestResponse(
            files_processed=1,
            inserted=inserted,
            skipped=skipped,
            total_cards=engine.store.count_cards(),
            elapsed_ms=elapsed_ms,
        )

    target_path = Path(payload.input_path) if payload.input_path else engine.settings.samples_dir
    if not target_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"导入路径不存在: {target_path}",
        )

    report = ingest_path(target_path, engine.store, embedder=engine.embedder)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return IngestResponse(
        files_processed=report.files_processed,
        inserted=report.inserted,
        skipped=report.skipped,
        total_cards=report.total_cards,
        elapsed_ms=elapsed_ms,
    )


@v1_router.get("/cards", response_model=list[ChoreographyCard])
async def list_cards_endpoint(engine: EngineDep) -> list[ChoreographyCard]:
    """列出当前库中全部组合动效卡片（供 Overlay Studio 素材抽屉展示）。"""
    return engine.store.list_cards()


@v1_router.get("/cards/{card_uid}", response_model=ChoreographyCard)
async def get_card_endpoint(
    card_uid: str,
    engine: EngineDep,
) -> ChoreographyCard:
    """按全局唯一 `card_uid` 查询单张动效卡片完整契约。"""
    card = engine.store.get_card(card_uid)
    if card is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"未找到动效卡片: {card_uid}",
        )
    return card


@v1_router.get("/studio/media", response_model=dict[str, CardMedia])
def studio_card_media(
    engine: EngineDep,
    card_uid: Annotated[list[str], Query(min_length=1, max_length=20)],
) -> dict[str, CardMedia]:
    """Resolve all visible candidates in one authenticated request."""
    media = {}
    for uid in dict.fromkeys(card_uid):
        card = engine.store.get_card(uid)
        if card is not None:
            media[uid] = resolve_card_media(engine.settings.studio_media_root, card)
    return media


@v1_router.post("/cards/search", response_model=SearchCardsResponse)
async def search_cards_endpoint(
    req: SearchCardsRequest,
    engine: EngineDep,
) -> SearchCardsResponse:
    """执行 Stage 1 双路向量初筛 + Stage 2 Bandit 重排与易混辨析注入。"""
    query = RouteQuery(
        asr_segments=req.asr_segments,
        asr_text=req.asr_text,
        discourse_hint=req.discourse_hint,
        discourse_tag=req.discourse_tag,
        duration_sec=req.duration_sec,
        max_materials=req.max_materials,
        used_card_ids=req.used_card_ids,
        top_k=req.top_k,
        final_top_k=req.final_top_k,
    )
    try:
        candidates = engine.router.route(query, explore=req.explore)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    return SearchCardsResponse(count=len(candidates), candidates=candidates)


@v1_router.post("/plans/verify", response_model=VerificationResult)
async def verify_plan_endpoint(
    req: VerifyPlanRequest,
    engine: EngineDep,
) -> VerificationResult:
    """对时间轴编排草案执行确定性子节拍硬校验，输出违规项与白盒修复建议。"""
    return engine.verifier.verify(
        req.draft_cards,
        req.asr_segments,
        video_duration_sec=req.video_duration_sec,
    )


@v1_router.post("/feedback/diff", response_model=FeedbackDiffResult)
async def record_feedback_diff_endpoint(
    req: FeedbackDiffRequest,
    engine: EngineDep,
) -> FeedbackDiffResult:
    """对比初稿与导出定稿的隐式修改 Diff，幂等更新 Bandit 权重并写入对比错题记忆。"""
    return engine.learner.process_diff(req)


@contextmanager
def _review_errors() -> Iterator[None]:
    try:
        yield
    except ReviewNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ReviewInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@v1_router.post("/sessions", status_code=201, response_model=ReviewSessionCreated)
def create_review_session_endpoint(
    req: ReviewCreateRequest, engine: EngineDep
) -> ReviewSessionCreated:
    with _review_errors():
        return engine.review_sessions.create(req)


@v1_router.get("/sessions", response_model=list[ReviewSessionSummary])
def list_review_sessions_endpoint(
    engine: EngineDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ReviewSessionSummary]:
    return engine.review_sessions.list(limit=limit, offset=offset)


@v1_router.get("/sessions/{session_id}", response_model=ReviewSessionDetail)
def get_review_session_endpoint(session_id: str, engine: EngineDep) -> ReviewSessionDetail:
    with _review_errors():
        return engine.review_sessions.get(session_id)


@v1_router.patch("/sessions/{session_id}", response_model=ReviewDraftSelection)
def select_review_card_endpoint(
    session_id: str, req: ReviewDraftSelection, engine: EngineDep
) -> ReviewDraftSelection:
    with _review_errors():
        return engine.review_sessions.select(session_id, req)


@v1_router.post("/sessions/{session_id}/finalize", response_model=ReviewSessionDetail)
def finalize_review_session_endpoint(
    session_id: str, req: ReviewFinalizeRequest, engine: EngineDep
) -> ReviewSessionDetail:
    with _review_errors():
        return engine.review_sessions.finalize(session_id, req)


class EvalRunDTO(BaseModel):
    run_id: str
    policy_version: str
    dataset_hash: str
    recall_at_3: float
    hit_at_1: float
    subbeat_mae: float
    promoted: bool
    created_at: str


@v1_router.get("/eval/leaderboard", response_model=list[EvalRunDTO])
async def eval_leaderboard_endpoint(
    engine: EngineDep,
    limit: int = 20,
) -> list[EvalRunDTO]:
    """查询历次离线消融实验与 RSI 版本门禁指标对比账本。"""
    capped = max(1, min(limit, 100))
    return [
        EvalRunDTO(
            run_id=r.run_id,
            policy_version=r.policy_version,
            dataset_hash=r.dataset_hash,
            recall_at_3=r.recall_at_3,
            hit_at_1=r.hit_at_1,
            subbeat_mae=r.subbeat_mae,
            promoted=r.promoted,
            created_at=r.created_at,
        )
        for r in engine.store.list_eval_runs(limit=capped)
    ]


# ======================================================================
# App Factory & Lifespan
# ======================================================================


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create a configured FastAPI application (accepts custom Settings for isolated testing)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg = settings or get_settings()
        embedder = create_embedder(cfg)
        store = PerihelionStore(db_path=cfg.db_path, embed_dim=embedder.dim)
        app.state.engine = PolicyEngine(
            settings=cfg,
            store=store,
            embedder=embedder,
            router=HybridRouter(
                store=store,
                embedder=embedder,
                intent_weight=cfg.intent_weight,
                utterance_weight=cfg.utterance_weight,
                structural_weight=cfg.structural_weight,
            ),
            verifier=SubBeatVerifier(store=store),
            learner=FeedbackLearner(store=store, embedder=embedder),
        )
        yield

    application = FastAPI(
        title="Perihelion Policy & Verifier API",
        version=__version__,
        description="Motion Policy Routing & Deterministic Sub-beat Verifier for Overlay Studio",
        lifespan=lifespan,
    )

    # Allow local Overlay Studio dev servers (Vite/Next) to call the API from browser
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.get("/health", response_model=HealthResponse, tags=["system"])
    async def health_check(engine: EngineDep) -> HealthResponse:
        return HealthResponse(
            status="ok",
            version=__version__,
            total_cards=engine.store.count_cards(),
            journal_mode=engine.store.journal_mode(),
        )

    application.include_router(v1_router, tags=["v1"])
    media_dir = (settings or get_settings()).studio_media_root / "videos"
    if media_dir.is_dir():
        application.mount("/media/videos", ClipFiles(directory=media_dir), name="studio-media")
    application.mount("/studio-assets", StaticFiles(directory=STUDIO_DIR), name="studio-assets")

    @application.get("/studio", include_in_schema=False)
    def studio_page() -> FileResponse:
        return FileResponse(STUDIO_DIR / "index.html", media_type="text/html")

    return application


app = create_app()
