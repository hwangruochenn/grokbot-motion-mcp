"""Runtime configuration for Perihelion powered by Pydantic Settings."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Typed, validated configuration loaded from env vars and optional .env file."""

    model_config = SettingsConfigDict(
        env_prefix="PERIHELION_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    db_path: Path = Field(default=PROJECT_ROOT / "data" / "perihelion.db")
    samples_dir: Path = Field(default=PROJECT_ROOT / "data" / "samples")
    studio_media_root: Path = Field(default=PROJECT_ROOT / "自媒体动效库")
    m1_project_dir: Path | None = None
    memory_mode: Literal["direct", "hybrid", "semantic", "index"] = "direct"
    memory_core_chars: int = Field(default=3000, ge=1)
    memory_consolidate_every: int = Field(default=8, ge=0)
    memory_top_k: int = Field(default=8, ge=1, le=100)
    api_token: str = ""
    embed_dim: int = Field(default=64, ge=8, le=4096)
    embed_api_key: str = Field(default="")
    embed_base_url: str = Field(
        default="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    embed_model: str = Field(default="text-embedding-v4")
    embed_batch_size: int = Field(default=10, ge=1, le=64)
    vision_model: str = "qwen-vl-plus"
    vision_base_url: str | None = None
    vision_api_key: str = ""
    intent_model: str = "qwen-plus"
    intent_workers: int = Field(default=4, ge=1, le=16)
    intent_base_url: str | None = None
    intent_api_key: str = ""
    intent_timeout_sec: float = Field(default=90, gt=0)
    intent_weight: float = Field(default=0.88, ge=0.0, le=1.0)
    utterance_weight: float = Field(default=0.12, ge=0.0, le=1.0)
    structural_weight: float = Field(default=0.04, ge=0.0, le=0.5)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached singleton Settings (clear cache in tests when overriding env)."""
    return Settings()
