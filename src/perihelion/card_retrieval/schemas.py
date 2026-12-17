"""M3.1 input records and ranked evidence returned to M4."""

from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from perihelion.schemas import ChoreographyCard

if TYPE_CHECKING:
    from perihelion.projects.card_enrichment import ReuseDescription


class CardBeatProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    beat_id: str | None = None
    action_indices: list[Annotated[StrictInt, Field(ge=0)]] = Field(min_length=1)
    text: str = Field(min_length=1)

    @classmethod
    def from_review(cls, interval: "ReuseDescription") -> Self:
        """Only legacy M2 review annotations number their actions from one."""
        return cls(action_indices=[n - 1 for n in interval.action_numbers], text=interval.text)

    def source_range(self, card: ChoreographyCard) -> tuple[float, float]:
        """Use the next distinct action time, even when several layers start together."""
        first, last = self.action_indices[0], self.action_indices[-1]
        if last >= len(card.actions):
            raise ValueError(f"{card.card_uid}: action index {last} out of range")
        start = card.actions[first].source_sec
        final = card.actions[last].source_sec
        end = next(
            (a.source_sec for a in card.actions[last + 1 :] if a.source_sec > final),
            card.end,
        )
        if not card.start <= start <= final < end <= card.end:
            raise ValueError(f"{card.card_uid}: invalid source interval")
        return start, end


class CardRetrievalProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    card_uid: str = Field(min_length=1)
    content_hash: str = Field(min_length=1)
    semantic_text: str = Field(min_length=1)
    structure_text: str = Field(min_length=1)
    beat_texts: list[CardBeatProfile]

    @model_validator(mode="after")
    def validate_intervals(self) -> Self:
        previous = -1
        for number, beat in enumerate(self.beat_texts, start=1):
            indices = beat.action_indices
            if indices[0] <= previous or any(b != a + 1 for a, b in pairwise(indices)):
                raise ValueError("expected consecutive indices in ordered, disjoint intervals")
            if beat.beat_id is not None and beat.beat_id != f"L{number}":
                raise ValueError(f"expected beat_id L{number}")
            previous = indices[-1]
        return self


class CardHit(BaseModel):
    card_uid: str
    content_hash: str
    score: float = Field(allow_inf_nan=False)
    matched_text: str
    channel: Literal["semantic", "structure"]


class BeatHit(BaseModel):
    card_uid: str
    content_hash: str
    score: float = Field(allow_inf_nan=False)
    matched_text: str
    channel: Literal["beat"] = "beat"
    beat_id: str
    action_indices: list[int]
    source_start_sec: float
    source_end_sec: float


class BeatMatches(BaseModel):
    query_beat_ids: list[str]
    hits: list[BeatHit]


class RetrievalResults(BaseModel):
    semantic: list[CardHit]
    structure: list[CardHit]
    beats: list[BeatMatches]
