"""Resolve original preview clips against the local motion library."""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.responses import Response
from starlette.types import Scope

from perihelion.schemas import ChoreographyCard

logger = logging.getLogger(__name__)
STUDIO_DIR = Path(__file__).with_name("studio")
POSTER_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


class CardMedia(BaseModel):
    source_author: str
    preview_url: str | None = None
    poster_url: str | None = None


class ClipFiles(StaticFiles):
    """Serve only clips and posters, preserving Starlette's Range handling."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        parts = Path(path).parts
        if (
            len(parts) != 3
            or parts[1] != "media"
            or Path(parts[2]).suffix.lower() not in POSTER_EXTENSIONS | {".mp4"}
        ):
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)


@lru_cache(maxsize=8)
def _read_index(
    index_path: Path, _mtime_ns: int
) -> dict[tuple[str, str, str], tuple[str | None, str | None]]:
    try:
        payload = json.loads(index_path.read_text(encoding="utf-8-sig"))
        index = {}
        for row in payload["cards"]:
            key = (row["source_author"], row["card_id"], row["title"])
            # An ambiguous lookup must never play an arbitrary source clip.
            index[key] = (None, None) if key in index else (row.get("preview"), row.get("poster"))
        return index
    except (OSError, ValueError, TypeError, KeyError):
        logger.warning("Unable to read the Studio media index", exc_info=True)
        return {}


def _media_url(root: Path, value: str | None, suffixes: set[str]) -> str | None:
    if not isinstance(value, str) or "\\" in value:
        return None
    relative = PurePosixPath(value)
    if (
        len(relative.parts) != 4
        or relative.parts[0] != "videos"
        or relative.parts[2] != "media"
        or ".." in relative.parts
        or relative.suffix.lower() not in suffixes
    ):
        return None
    try:
        library = (root / "videos").resolve()
        file = root.joinpath(*relative.parts).resolve()
        if file.is_relative_to(library) and file.is_file():
            return "/media/" + quote(relative.as_posix(), safe="/")
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def resolve_card_media(root: Path, card: ChoreographyCard) -> CardMedia:
    author = card.card_uid.rsplit(":", 2)[0]
    index_path = root / "整理" / "选型索引.json"
    try:
        stamp = index_path.stat().st_mtime_ns
    except OSError:
        return CardMedia(source_author=author)
    preview, poster = _read_index(index_path, stamp).get(
        (author, card.id, card.title), (None, None)
    )
    return CardMedia(
        source_author=author,
        preview_url=_media_url(root, preview, {".mp4"}),
        poster_url=_media_url(root, poster, POSTER_EXTENSIONS),
    )
