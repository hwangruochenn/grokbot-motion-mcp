"""Deterministic sub-beat choreography verifier (zero-hallucination guardrail).

Day 5 deliverable:
Validates a draft choreography plan produced by an Agent before rendering:
1. Interval legality & non-overlap on the timeline (`interval_bounds`, `interval_overlap`)
2. Strictly increasing sub-beat triggers within card bounds (`subbeat_bounds`, `subbeat_monotonic`)
3. Binary-search ASR sentence-start anchor snapping within ±0.8s (`asr_anchor_snap`)
4. Card existence & material slot completeness (`unknown_card`, `material_slots`)
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence

from perihelion.schemas import (
    AsrSegment,
    PlannedCard,
    VerificationResult,
    VerificationViolation,
)
from perihelion.store import PerihelionStore

_EPS = 1e-6


# ======================================================================
# 核心纯算法辅助：二分最近句首查找 & 时间轴区间重叠检测
# ======================================================================


def find_nearest_asr_anchor(target_sec: float, sorted_anchors: Sequence[float]) -> float:
    """使用二分查找在升序锚点列表中找到距离 target_sec 最近的秒数（O(log N)）。"""
    if not sorted_anchors:
        raise ValueError("sorted_anchors 不能为空")

    idx = bisect_left(sorted_anchors, target_sec)
    if idx == 0:
        return sorted_anchors[0]
    if idx == len(sorted_anchors):
        return sorted_anchors[-1]

    left = sorted_anchors[idx - 1]
    right = sorted_anchors[idx]
    if (target_sec - left) <= (right - target_sec):
        return left
    return right


def find_overlapping_card_pairs(cards: Sequence[PlannedCard]) -> list[tuple[int, int]]:
    """检测时间轴上发生区间重叠的相邻卡片对，返回 (前卡原下标, 后卡原下标) 列表。"""
    indexed = [(i, c) for i, c in enumerate(cards) if c.end > c.start]
    indexed.sort(key=lambda item: (item[1].start, item[1].end))

    overlaps: list[tuple[int, int]] = []
    for k in range(1, len(indexed)):
        prev_idx, prev_card = indexed[k - 1]
        curr_idx, curr_card = indexed[k]
        if curr_card.start < prev_card.end - _EPS:
            overlaps.append((prev_idx, curr_idx))
    return overlaps


def _find_containing_asr_index(sec: float, asr_segments: Sequence[AsrSegment]) -> int | None:
    """查找包含给定秒数 sec 的 ASR 分句下标；若未落在任何分句内则返回 None。"""
    for idx, seg in enumerate(asr_segments):
        if seg.start - _EPS <= sec <= seg.end + _EPS:
            return idx
    return None


# ======================================================================
# Verifier 主控管线（已为你组装好 4 项规则与结构化自修提示，无需手写繁琐字符串）
# ======================================================================


class SubBeatVerifier:
    """Deterministic guardrail emitting structured self-repair hints for Video Agents."""

    def __init__(
        self,
        store: PerihelionStore | None = None,
        *,
        max_asr_snap_sec: float = 0.8,
    ) -> None:
        if max_asr_snap_sec <= 0.0:
            raise ValueError("max_asr_snap_sec 必须大于 0")
        self.store = store
        self.max_asr_snap_sec = max_asr_snap_sec

    def verify(
        self,
        draft_cards: Sequence[PlannedCard],
        asr_segments: Sequence[AsrSegment] = (),
        *,
        video_duration_sec: float | None = None,
    ) -> VerificationResult:
        """执行 4 项零幻觉硬检查，任一违规返回 passed=False 及可执行修复指令。"""
        violations: list[VerificationViolation] = []

        max_end = video_duration_sec
        if max_end is None and asr_segments:
            max_end = max(seg.end for seg in asr_segments)

        sorted_asr_starts = sorted({seg.start for seg in asr_segments})

        # 1. 全局同轨区间重叠检查（调用你的 TODO 2）
        for prev_idx, curr_idx in find_overlapping_card_pairs(draft_cards):
            prev_c = draft_cards[prev_idx]
            curr_c = draft_cards[curr_idx]
            violations.append(
                VerificationViolation(
                    rule="interval_overlap",
                    card_index=curr_idx,
                    card_uid=curr_c.card_uid,
                    message=(
                        f"卡片 [{curr_c.start:.2f}s, {curr_c.end:.2f}s] 与前序卡片 #{prev_idx} "
                        f"({prev_c.card_uid} [{prev_c.start:.2f}s, {prev_c.end:.2f}s]) 时间区间重叠"
                    ),
                    suggested_fix=f"请将当前卡片 start 推迟至 >= {prev_c.end:.2f}s，或缩短前序卡片 end",
                )
            )

        # 2. 逐卡检查：区间越界、卡片存在性 & 素材槽位、子节拍单调性与 ASR 句首吸附
        for idx, planned in enumerate(draft_cards):
            if planned.end <= planned.start:
                violations.append(
                    VerificationViolation(
                        rule="interval_bounds",
                        card_index=idx,
                        card_uid=planned.card_uid,
                        message=f"卡片 end({planned.end:.2f}s) 必须严格大于 start({planned.start:.2f}s)",
                        suggested_fix=f"请修正卡片起止时间，确保 end > {planned.start:.2f}s",
                    )
                )
            elif max_end is not None and planned.end > max_end + _EPS:
                violations.append(
                    VerificationViolation(
                        rule="interval_bounds",
                        card_index=idx,
                        card_uid=planned.card_uid,
                        message=f"卡片 end({planned.end:.2f}s) 超出视频总时长上限({max_end:.2f}s)",
                        suggested_fix=f"请将卡片 end 裁剪至 <= {max_end:.2f}s",
                    )
                )

            if self.store is not None:
                spec = self.store.get_card(planned.card_uid)
                if spec is None:
                    violations.append(
                        VerificationViolation(
                            rule="unknown_card",
                            card_index=idx,
                            card_uid=planned.card_uid,
                            message=f"动效库中不存在 card_uid='{planned.card_uid}'（疑似幻觉编造 ID）",
                            suggested_fix="请仅使用 search_motion_cards 返回的合法 card_uid",
                        )
                    )
                elif len(planned.materials) < len(spec.materials):
                    required_desc = "；".join(spec.materials)
                    violations.append(
                        VerificationViolation(
                            rule="material_slots",
                            card_index=idx,
                            card_uid=planned.card_uid,
                            message=(
                                f"素材槽位不足：卡片要求 {len(spec.materials)} 项素材，当前仅提供 {len(planned.materials)} 项"
                            ),
                            suggested_fix=f"请补齐所需 {len(spec.materials)} 项素材：{required_desc}",
                        )
                    )

            prev_trigger: float | None = None
            anchored_seg_indices: set[int] = set()
            for beat_idx, beat in enumerate(planned.beats):
                # 2a. 子节拍越界检查
                if beat.trigger_sec < planned.start - _EPS or beat.trigger_sec > planned.end + _EPS:
                    clamped = min(max(beat.trigger_sec, planned.start), planned.end)
                    violations.append(
                        VerificationViolation(
                            rule="subbeat_bounds",
                            card_index=idx,
                            card_uid=planned.card_uid,
                            message=(
                                f"子节拍 #{beat_idx} '{beat.cue}' 触发时间({beat.trigger_sec:.2f}s) "
                                f"超出卡片区间 [{planned.start:.2f}s, {planned.end:.2f}s]"
                            ),
                            suggested_fix=f"请将该子节拍 trigger_sec 调整至区间内（建议 {clamped:.2f}s）",
                        )
                    )

                # 2b. 子节拍严格递增检查 (t_1 < t_2 < ... < t_m)
                if prev_trigger is not None and beat.trigger_sec <= prev_trigger + _EPS:
                    violations.append(
                        VerificationViolation(
                            rule="subbeat_monotonic",
                            card_index=idx,
                            card_uid=planned.card_uid,
                            message=(
                                f"子节拍 #{beat_idx} '{beat.cue}' 触发时间({beat.trigger_sec:.2f}s) "
                                f"未严格晚于上一节拍({prev_trigger:.2f}s)"
                            ),
                            suggested_fix=f"请按口播先后顺序重排子节拍，确保 trigger_sec > {prev_trigger:.2f}s",
                        )
                    )
                prev_trigger = beat.trigger_sec

                # 2c. ASR 句子起点吸附检查（允许已锚定长句内的后续连续列举节拍自然铺开）
                if sorted_asr_starts:
                    nearest = find_nearest_asr_anchor(beat.trigger_sec, sorted_asr_starts)
                    delta = abs(beat.trigger_sec - nearest)
                    seg_idx = _find_containing_asr_index(beat.trigger_sec, asr_segments)

                    if delta <= self.max_asr_snap_sec + _EPS:
                        if seg_idx is not None:
                            anchored_seg_indices.add(seg_idx)
                        for s_i, seg in enumerate(asr_segments):
                            if abs(seg.start - nearest) <= _EPS:
                                anchored_seg_indices.add(s_i)
                    elif seg_idx is None or seg_idx not in anchored_seg_indices:
                        violations.append(
                            VerificationViolation(
                                rule="asr_anchor_snap",
                                card_index=idx,
                                card_uid=planned.card_uid,
                                message=(
                                    f"子节拍 #{beat_idx} '{beat.cue}' ({beat.trigger_sec:.2f}s) 切在半句话中间，"
                                    f"距最近 ASR 分句起点({nearest:.2f}s) 偏差 {delta:.2f}s > {self.max_asr_snap_sec:.2f}s"
                                ),
                                suggested_fix=(
                                    f"请将子节拍 '{beat.cue}' 的 trigger_sec 吸附至最近 ASR 分句起点 {nearest:.2f}s 附近"
                                ),
                            )
                        )

            # 2d. 防刷分挤压检查：多动作长卡禁止为迎合句首锚点而把末拍过早挤在前半段
            card_span = planned.end - planned.start
            if (
                len(planned.beats) >= 4
                and card_span >= 6.0
                and (planned.end - planned.beats[-1].trigger_sec) > 0.48 * card_span
            ):
                target_last = round(planned.end - 0.25 * card_span, 2)
                violations.append(
                    VerificationViolation(
                        rule="subbeat_bunching",
                        card_index=idx,
                        card_uid=planned.card_uid,
                        message=(
                            f"子节拍过度挤压：卡片跨度 {card_span:.2f}s 含 {len(planned.beats)} 个动作，"
                            f"但末拍在 {planned.beats[-1].trigger_sec:.2f}s 提前结束，"
                            f"导致后半段 {planned.end - planned.beats[-1].trigger_sec:.2f}s 画面静止"
                        ),
                        suggested_fix=(
                            f"已锚定句首的长句内后续列举动作无需硬挤在 0.8s 内，"
                            f"请按口播语速将后续节拍自然铺开至 {target_last:.2f}s 附近"
                        ),
                    )
                )

        return VerificationResult(passed=(len(violations) == 0), violations=violations)
