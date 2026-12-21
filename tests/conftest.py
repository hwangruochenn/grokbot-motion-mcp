"""Isolate the offline test suite from the local development database and API key."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


def pytest_configure(config: pytest.Config) -> None:
    # MCP initializes its default app at module import, before fixtures run.
    directory = TemporaryDirectory(prefix="perihelion-tests-", dir=Path.cwd()/".pytest_cache" if Path(".pytest_cache").is_dir() else Path.cwd())
    if not config.option.basetemp:
        config.option.basetemp = str(Path(directory.name) / "t")
    config.add_cleanup(directory.cleanup)
    environment = pytest.MonkeyPatch()
    environment.setenv("PERIHELION_DB_PATH", str(Path(directory.name) / "mcp.db"))
    environment.setenv("PERIHELION_EMBED_API_KEY", "")
    config.add_cleanup(environment.undo)
