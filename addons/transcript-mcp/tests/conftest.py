"""Shared pytest fixtures for cvn-transcript-mcp ingest tests."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from .helpers import create_video_folder


@pytest.fixture
def video_factory(tmp_path: Path) -> Callable[..., Path]:
    download_dir = tmp_path / "downfolder"
    download_dir.mkdir(parents=True, exist_ok=True)

    def _factory(**kwargs: Any) -> Path:
        return create_video_folder(download_dir, **kwargs)

    return _factory
