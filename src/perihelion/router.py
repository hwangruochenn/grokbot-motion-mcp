"""Two-stage hybrid retrieval and contextual bandit router for Perihelion.

Day 3 (Stage 1): Pre-filtered dual-channel semantic retrieval (intent_vec + utterance_vec).
Day 4 (Stage 2): Contextual Bandit (Thompson Sampling) reranking + disambiguation injection.
"""

from __future__ import annotations

import csv
import json
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from perihelion.config import PROJECT_ROOT
from perihelion.ingest import HashingTextEmbedder, TextEmbedder
from perihelion.schemas import AsrSegment, ChoreographyCard
from perihelion.store import PerihelionStore, pack_vector

# Canonical mapping from 8 specific DiscourseTag buckets -> (primary_facets, cue_keywords)
_BUCKET_RULES: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {
    "hook": (
        frozenset({"开场预告", "悬念与揭晓"}),
        ("开场", "悬念", "揭题", "揭晓", "引入", "先声"),
    ),
    "pain": (
        frozenset({"问题与痛点", "纠正与反直觉", "异常与恢复", "限制和适用对象"}),
        ("痛点", "局限", "卡点", "够不着", "短板", "问题", "误区", "障碍", "缺口", "失效"),
    ),
    "contrast": (
        frozenset({"对照与差异", "比较与验证", "成本与收益拆分", "双窗对照/并置"}),
        ("对照", "对比", "差异", "正反", "前后", "并排", "反差", "差距"),
    ),
    "selection": (
        frozenset({"选择、排除与排名", "观点、评价与取舍", "选中对象突出"}),
        ("选一", "淘汰", "胜出", "赢家", "排名", "候选", "只留", "选出", "投票", "取舍"),
    ),
    "composition": (
        frozenset({"部分与整体", "分类与总分", "对应、映射与分工", "组装、合并与发散"}),
        ("部分与整体", "组装", "拼装", "闭环", "容器", "模块", "部件", "装进", "填入", "构成"),
    ),
    "steps": (
        frozenset({"先后、时序与步骤", "过程与进展", "章节承接与叙事", "因果与条件"}),
        ("步骤", "流程", "递进", "先后", "顺序", "阶段", "时间线", "步步"),
    ),
    "demo": (
        frozenset({"实例与演示", "输入到输出", "界面、录屏与代码"}),
        ("演示", "实操", "界面", "录屏", "操作", "命令行", "跑通"),
    ),
    "summary": (
        frozenset({"结论与归纳", "信息强调与记忆", "恢复总览", "结果与确认"}),
        ("总结", "结论", "收束", "金句", "归纳", "收尾", "记住"),
    ),
}


class RhetoricalTaxonomy:
    """Maps card tags & curated library facets into the 8 canonical rhetorical buckets."""

    def __init__(self, library_dir: Path | None = None) -> None:
        base = library_dir or (PROJECT_ROOT / "自媒体动效库" / "整理")
        self.tag_to_facets: dict[str, set[str]] = {}
        self.card_primary_facets: dict[tuple[str, str, str], set[str]] = {}
        self.card_route_facets: dict[tuple[str, str, str], set[str]] = {}

        csv_path = base / "标签对照表.csv"
        if csv_path.exists():
            with csv_path.open("r", encoding="utf-8-sig") as fh:
                for row in csv.DictReader(fh):
                    raw_tag = (row.get("原标签") or "").strip()
                    if not raw_tag:
                        continue
                    facets = {
                        (row.get(col) or "").strip()
                        for col in ("口播目的", "内容关系", "视觉动作", "素材与语境")
                    } - {""}
                    if facets:
                        self.tag_to_facets[raw_tag] = facets

        idx_path = base / "选型索引.json"
        if idx_path.exists():
            raw_idx = json.loads(idx_path.read_text(encoding="utf-8"))
            for item in raw_idx.get("cards", []):
                key = (
                    str(item.get("source_author", "")),
                    str(item.get("card_id", "")),
                    str(item.get("title", "")),
                )
                pf: set[str] = set()
                for vals in (item.get("facets") or {}).values():
                    if isinstance(vals, list):
                        pf.update(str(v) for v in vals if v)
                self.card_primary_facets[key] = pf
                rf = {
                    str(r.get("label"))
                    for r in (item.get("semantic_routes") or [])
                    if r.get("label")
                }
                self.card_route_facets[key] = rf

    def card_facets(self, card: ChoreographyCard) -> tuple[set[str], set[str]]:
        author = card.card_uid.split(":", 1)[0] if ":" in card.card_uid else ""
        key = (author, card.id, card.title)
        primary = set(self.card_primary_facets.get(key, set()))
        for t in card.tags:
            primary.update(self.tag_to_facets.get(t, set()))
        routes = set(self.card_route_facets.get(key, set()))
        return primary, routes

    def alignment_unit_score(self, discourse_tag: str, card: ChoreographyCard) -> float:
        """Return structural alignment multiplier in `[-0.30, +1.00]`; 0.0 for general/custom tags."""
        rule = _BUCKET_RULES.get(discourse_tag)
        if rule is None:
            return 0.0
        target_facets, keywords = rule
        primary, routes = self.card_facets(card)

        has_primary = bool(primary & target_facets)
        has_route = bool(routes & target_facets)
        tag_title_blob = f"{' '.join(card.tags)} {card.title}"
        has_strong_kw = any(kw in tag_title_blob for kw in keywords)
        has_intent_kw = any(kw in card.intent for kw in keywords)

        score = 0.0
        if has_primary and (has_strong_kw or has_intent_kw):
            score = 1.0
        elif has_primary or has_strong_kw:
            score = 0.80
        elif has_route or has_intent_kw:
            score = 0.45
        else:
            score = -0.30

        if discourse_tag == "hook" and card.start <= 1.0 and score > 0.0:
            score = min(1.0, score + 0.15)
        return score

    def infer_primary_bucket(self, card: ChoreographyCard) -> str:
        """Infer the single best canonical DiscourseTag for a card (used in oracle analysis)."""
        best_tag = "general"
        best_val = 0.0
        for tag in _BUCKET_RULES:
            val = self.alignment_unit_score(tag, card)
            if val > best_val:
                best_val = val
                best_tag = tag
        return best_tag


@lru_cache(maxsize=1)
def get_rhetorical_taxonomy() -> RhetoricalTaxonomy:
    return RhetoricalTaxonomy()


class RouteQuery(BaseModel):
    """Query payload from an Agent requesting candidate motion cards for a spoken segment."""

    model_config = ConfigDict(str_strip_whitespace=True)

    asr_segments: list[AsrSegment] = Field(default_factory=list)
    asr_text: str = Field(default="")
    discourse_hint: str = Field(
        default="",
        description="修辞结构提示，如'先肯定已有能力，随后话锋转向多个现实痛点'",
    )
    duration_sec: float | None = Field(
        default=None,
        gt=0.0,
        description="目标口播段落时长（秒）；若未传且有 asr_segments 则自动推算",
    )
    strict_duration_filter: bool = Field(
        default=False,
        description="仅用于旧版对照消融；默认 False 不硬丢弃可拉伸动效卡",
    )
    max_materials: int | None = Field(
        default=None,
        ge=0,
        description="当前最多可提供的素材槽位数量（硬过滤上限）",
    )
    top_k: int = Field(default=30, ge=1, le=200, description="Stage 1 向量初筛召回上限")

    # Day 4 (Stage 2 Bandit + Diversity + Final Truncation)
    discourse_tag: str = Field(
        default="general",
        min_length=1,
        description="修辞场景标签，作为 Contextual Bandit 的上下文键 k",
    )
    used_card_ids: list[str] = Field(
        default_factory=list,
        description="同视频前序段落已选卡片列表（支持 card_uid 或短 id，按先后顺序排列）",
    )
    exclude_card_prefixes: list[str] = Field(
        default_factory=list,
        description="需排除的 card_uid 前缀列表（如离线跨视频复用评测时排除同源视频）",
    )
    final_top_k: int = Field(
        default=3,
        ge=1,
        le=20,
        description="Stage 2 Bandit 重排后最终返回的候选卡数量",
    )

    def resolved_utterance_text(self) -> str:
        """提取口播台词查询文本"""
        if self.asr_text :
            return self.asr_text
        return " ".join(seg.text  for seg in self.asr_segments if seg.text  )
        
    def resolved_intent_text(self) -> str:
        """提取修辞意图查询文本，并做空串退化保护。"""
        if self.discourse_hint:
            return self.discourse_hint
        fallback = self.resolved_utterance_text()
        if fallback:
            return fallback
        raise ValueError("查询内容不能为空")
        
    def resolved_duration_sec(self) -> float | None:
        """解析用于时长适配的目标段落时长（秒）。"""
        if self.duration_sec:
            return self.duration_sec

        if not self.asr_segments:
            return None
        span = self.asr_segments[-1].end - self.asr_segments[0].start
        if span > 0 :
            return round(span,3)
        return None
        

class CandidateCard(BaseModel):
    """White-box scored candidate card returned by the router."""

    card: ChoreographyCard
    intent_sim: float = Field(description="Channel 1 修辞骨架余弦相似度 [-1, 1]")
    utterance_sim: float = Field(description="Channel 2 口播语感余弦相似度 [-1, 1]")
    semantic_score: float = Field(description="Stage 1 双路加权语义得分")
    final_score: float = Field(description="当前阶段的排序分，包含适用的加分与惩罚项")

    # Reserved for Day 4+ (Stage 2 Bandit + Structural Bucket + Disambiguation + Memory Margin)
    structural_bonus: float = 0.0
    duration_penalty: float = 0.0
    bandit_theta: float | None = None
    recency_penalty: float = 0.0
    memory_bonus: float = 0.0
    disambiguation_note: str | None = None


class HybridRouter:
    """Two-stage hybrid router backed by SQLite + sqlite-vec."""

    def __init__(
        self,
        store: PerihelionStore,
        embedder: TextEmbedder | None = None,
        *,
        intent_weight: float = 0.65,
        utterance_weight: float = 0.35,
        semantic_weight: float = 0.75,
        bandit_weight: float = 0.25,
        repeat_penalty: float = 0.15,
        memory_weight: float = 0.08,
        structural_weight: float = 0.0,
        taxonomy: RhetoricalTaxonomy | None = None,
        rng: np.random.Generator | None = None,
    ) -> None:
        sem_total = intent_weight + utterance_weight
        if intent_weight < 0.0 or utterance_weight < 0.0 or sem_total <= 0.0:
            raise ValueError("intent_weight 与 utterance_weight 必须非负且和大于 0")

        stage2_total = semantic_weight + bandit_weight
        if semantic_weight < 0.0 or bandit_weight < 0.0 or stage2_total <= 0.0:
            raise ValueError("semantic_weight 与 bandit_weight 必须非负且和大于 0")
        if repeat_penalty < 0.0 or memory_weight < 0.0 or structural_weight < 0.0:
            raise ValueError("repeat_penalty / memory_weight / structural_weight 不能为负数")

        self.store = store
        self.embedder = embedder or HashingTextEmbedder(dim=store.embed_dim)
        self.intent_weight = intent_weight / sem_total
        self.utterance_weight = utterance_weight / sem_total
        self.semantic_weight = semantic_weight / stage2_total
        self.bandit_weight = bandit_weight / stage2_total
        self.repeat_penalty = repeat_penalty
        self.memory_weight = memory_weight
        self.structural_weight = structural_weight
        self.taxonomy = taxonomy or get_rhetorical_taxonomy()
        self.rng = rng or np.random.default_rng()

    def retrieve_stage1(self, query: RouteQuery) -> list[CandidateCard]:
        """按过滤条件和双路语义、结构及时长得分召回。"""

        intent_text = query.resolved_intent_text()
        utterance_text = query.resolved_utterance_text() or intent_text

        packed_intent = pack_vector(self.embedder.embed(intent_text))
        packed_utterance = pack_vector(self.embedder.embed(utterance_text))

        where_clauses: list[str] = []
        filter_params: list[object] = []
        duration_sec = query.resolved_duration_sec()
        if query.strict_duration_filter and duration_sec is not None:
            where_clauses.append("0.5 * c.duration <= ? AND ? <= 2.0 * c.duration")
            filter_params.extend([duration_sec, duration_sec])

        if query.max_materials is not None:
            where_clauses.append("json_array_length(c.materials_json) <= ?")
            filter_params.append(query.max_materials)

        for prefix in query.exclude_card_prefixes:
            if prefix:
                where_clauses.append("substr(c.card_uid, 1, ?) != ?")
                filter_params.extend([len(prefix), prefix])

        where_sql = f"WHERE {' AND '.join(where_clauses)} " if where_clauses else ""

        sql = f"""
            SELECT
                c.card_json,
                1.0 - vec_distance_cosine(v.intent_vec, ?) AS intent_sim,
                1.0 - vec_distance_cosine(v.utterance_vec, ?) AS utterance_sim
            FROM cards c
            JOIN cards_vec v ON c.card_uid = v.card_uid
            {where_sql}
        """
        params = [packed_intent, packed_utterance, *filter_params]
        with self.store.connection() as conn:
            rows = conn.execute(sql, params).fetchall()

        candidates: list[CandidateCard] = []
        for row in rows:
            intent_sim = float(row["intent_sim"])
            utterance_sim = float(row["utterance_sim"])

            semantic_score = self.intent_weight * intent_sim + self.utterance_weight * utterance_sim
            card = ChoreographyCard.model_validate_json(row["card_json"])
            struct_bonus = (
                self.structural_weight
                * self.taxonomy.alignment_unit_score(query.discourse_tag, card)
                if self.structural_weight > 0.0
                else 0.0
            )
            duration_penalty = 0.0
            if duration_sec is not None and not query.strict_duration_filter:
                ratio = duration_sec / max(card.duration, 0.5)
                if ratio < 0.25:
                    duration_penalty = 0.03 * (1.0 - 4.0 * ratio)
                elif ratio > 4.0:
                    duration_penalty = 0.03 * (1.0 - 4.0 / ratio)
            candidates.append(
                CandidateCard(
                    card=card,
                    intent_sim=intent_sim,
                    utterance_sim=utterance_sim,
                    semantic_score=semantic_score,
                    structural_bonus=struct_bonus,
                    duration_penalty=duration_penalty,
                    final_score=semantic_score + struct_bonus - duration_penalty,
                )
            )
        candidates.sort(key=lambda item: item.final_score, reverse=True)
        return candidates[: query.top_k]

    def route(
        self,
        query: RouteQuery,
        *,
        explore: bool = True,
        use_bandit: bool = True,
        use_memory: bool = True,
    ) -> list[CandidateCard]:
        """完整两阶段混合路由入口：Stage 1 双路向量初筛 -> Stage 2 Bandit & 对比记忆重排。"""
        stage1_hits = self.retrieve_stage1(query)
        if not stage1_hits:
            return []
        return self.rerank_stage2(
            stage1_hits,
            query,
            explore=explore,
            use_bandit=use_bandit,
            use_memory=use_memory,
        )

    # ------------------------------------------------------------------
    # Stage 2: Contextual Bandit Reranking & Disambiguation Injection
    # ------------------------------------------------------------------

    def _compute_recency_penalty(
        self,
        card: ChoreographyCard,
        used_card_ids: Sequence[str],
    ) -> float:
        """计算同视频重复选卡的多样性惩罚项"""
        if not used_card_ids:
            return 0.0

        card_keys = {card.card_uid, card.id}
        if used_card_ids[-1] in card_keys:
            return 2.0 * self.repeat_penalty
        for used_id in used_card_ids[:-1]:
            if used_id in card_keys:
                return self.repeat_penalty

        return 0.0

    def _compute_memory_bonuses(
        self,
        candidates: Sequence[CandidateCard],
        query: RouteQuery,
    ) -> dict[str, float]:
        """基于 memories_vec 语境匹配，在候选池内为正选/负选卡施加白盒对比分数偏置。"""
        if self.memory_weight <= 0.0 or not candidates:
            return {}

        cand_uids = {c.card.card_uid for c in candidates}
        query_text = f"{query.resolved_intent_text()} {query.resolved_utterance_text()}".strip()
        q_vec = self.embedder.embed(query_text)
        matched = self.store.match_contextual_memories(q_vec, list(cand_uids), min_sim=0.35)
        if not matched:
            return {}

        bonuses: dict[str, float] = {}
        for mem, sim in matched:
            if mem.mem_type == "disambiguation" and not (
                mem.rejected_card_uid in cand_uids and mem.chosen_card_uid in cand_uids
            ):
                continue
            delta = self.memory_weight * sim
            if mem.chosen_card_uid in cand_uids:
                bonuses[mem.chosen_card_uid] = min(
                    0.12, bonuses.get(mem.chosen_card_uid, 0.0) + delta
                )
            if mem.rejected_card_uid in cand_uids:
                bonuses[mem.rejected_card_uid] = max(
                    -0.12, bonuses.get(mem.rejected_card_uid, 0.0) - delta
                )
        return bonuses

    def rerank_stage2(
        self,
        candidates: Sequence[CandidateCard],
        query: RouteQuery,
        *,
        explore: bool = True,
        use_bandit: bool = True,
        use_memory: bool = True,
    ) -> list[CandidateCard]:
        """Contextual Bandit + 对比记忆重排与 Top-K 截断。"""
        if not candidates:
            return []

        arms = (
            self.store.get_bandit_arms(
                query.discourse_tag,
                [c.card.card_uid for c in candidates],
            )
            if use_bandit
            else {}
        )
        mem_bonuses = self._compute_memory_bonuses(candidates, query) if use_memory else {}

        reranked: list[CandidateCard] = []
        for cand in candidates:
            uid = cand.card.card_uid
            penalty = self._compute_recency_penalty(cand.card, query.used_card_ids)
            mem_bonus = mem_bonuses.get(uid, 0.0)

            if use_bandit:
                arm = arms[uid]
                theta: float | None = (
                    float(self.rng.beta(arm.alpha, arm.beta)) if explore else arm.mean
                )
                base_score = (
                    self.semantic_weight * cand.semantic_score + self.bandit_weight * theta
                )
            else:
                theta = None
                base_score = cand.semantic_score

            final_score = (
                base_score + cand.structural_bonus - cand.duration_penalty - penalty + mem_bonus
            )
            reranked.append(
                cand.model_copy(
                    update={
                        "bandit_theta": theta,
                        "recency_penalty": penalty,
                        "memory_bonus": mem_bonus,
                        "final_score": final_score,
                    }
                )
            )

        reranked.sort(key=lambda item: item.final_score, reverse=True)
        top_cards = reranked[: query.final_top_k]
        if use_memory:
            self._inject_disambiguation(top_cards)
        return top_cards

    def _inject_disambiguation(self, top_cards: list[CandidateCard]) -> None:
        """当 Top-K 同时命中高混淆卡片对或历史换卡负例时，动态挂载对比辨析提示。"""
        if not top_cards:
            return

        top_uids = {c.card.card_uid for c in top_cards}
        memories = self.store.find_relevant_memories(list(top_uids))
        if not memories:
            return

        for cand in top_cards:
            uid = cand.card.card_uid
            notes: list[str] = []
            added_edit_diff = False

            for mem in memories:
                if mem.mem_type == "disambiguation":
                    pair_cooccurs = (
                        mem.rejected_card_uid in top_uids and mem.chosen_card_uid in top_uids
                    )
                    if pair_cooccurs and uid in (mem.rejected_card_uid, mem.chosen_card_uid):
                        notes.append(mem.rule_note)
                elif (
                    mem.mem_type == "edit_diff"
                    and not added_edit_diff
                    and mem.rejected_card_uid == uid
                ):
                    notes.append(mem.rule_note)
                    added_edit_diff = True

            if notes:
                cand.disambiguation_note = " | ".join(notes)
