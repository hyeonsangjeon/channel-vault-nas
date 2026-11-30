"""Reusable test helpers and fakes for cvn-transcript-mcp."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cvn_transcript_mcp.models import Cue
from cvn_transcript_mcp.transcribers.base import (
    TranscribeRequest,
    TranscriberError,
    TranscribeResult,
)


def create_video_folder(
    download_dir: Path,
    *,
    channel_id: str = "UCmLADXQtWVuzOnOK5TNrWaw",
    channel_handle: str | None = "@wingnut987s4",
    channel_title: str = "wingnut987S",
    video_id: str = "vid001",
    title: str = "NAS Archive Guide",
    upload_date: str | None = "2026-05-30",
    duration_seconds: int | None = 180,
    media_filename: str | None = "video.mp4",
    subtitles: dict[str, str] | None = None,
    info_json: dict[str, Any] | None | bool = True,
    flat: bool = False,
) -> Path:
    """Create a realistic Channel Vault NAS video folder under ``download_dir``."""
    date_part = upload_date or "undated"
    year_part = upload_date[:4] if upload_date and len(upload_date) >= 4 else "undated"
    video_folder_name = f"{date_part} - {title} [{video_id}]"

    if flat:
        video_dir = download_dir / video_folder_name
    else:
        channel_label = channel_handle or channel_title
        channel_folder = f"{channel_label} [{channel_id}]"
        video_dir = download_dir / "channels" / channel_folder / year_part / video_folder_name

    video_dir.mkdir(parents=True, exist_ok=True)

    if media_filename is not None:
        (video_dir / media_filename).write_bytes(b"fake-media-bytes-" + video_id.encode("utf-8"))

    if subtitles:
        for name, content in subtitles.items():
            (video_dir / name).write_text(content, encoding="utf-8")

    if info_json is True:
        payload: dict[str, Any] = {
            "id": video_id,
            "title": title,
            "channel_id": channel_id,
            "channel": channel_title,
            "uploader": channel_title,
            "uploader_id": channel_handle or channel_id,
            "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
        }
        if upload_date is not None:
            payload["upload_date"] = upload_date.replace("-", "")
        if duration_seconds is not None:
            payload["duration"] = duration_seconds
        (video_dir / "video.info.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    elif isinstance(info_json, dict):
        (video_dir / "video.info.json").write_text(
            json.dumps(info_json, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return video_dir


def create_app_db(
    app_db_path: Path,
    *,
    channels: list[tuple[int, str, str | None, str]] | None = None,
    videos: list[tuple[int, int, str, str, int | None]] | None = None,
) -> Path:
    """Create a minimal Channel Vault ``app.db`` for read-only enrichment testing."""
    app_db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(app_db_path))
    try:
        with conn:
            conn.executescript(
                """
                CREATE TABLE channels (
                    id INTEGER PRIMARY KEY,
                    external_id TEXT UNIQUE,
                    handle TEXT,
                    title TEXT NOT NULL
                );
                CREATE TABLE videos (
                    id INTEGER PRIMARY KEY,
                    channel_id INTEGER NOT NULL,
                    external_id TEXT NOT NULL,
                    source_state TEXT NOT NULL,
                    duration_seconds INTEGER
                );
                """
            )
            if channels:
                conn.executemany(
                    "INSERT INTO channels (id, external_id, handle, title) VALUES (?, ?, ?, ?)",
                    channels,
                )
            if videos:
                conn.executemany(
                    "INSERT INTO videos "
                    "(id, channel_id, external_id, source_state, duration_seconds) "
                    "VALUES (?, ?, ?, ?, ?)",
                    videos,
                )
    finally:
        conn.close()
    return app_db_path


@dataclass
class FakeTranscriber:
    """Deterministic in-memory Transcriber for zero-ML unit tests."""

    name: str = "fake-stt"
    default_model: str = "fake-small"
    available: bool = True
    availability_detail: str = "fake transcriber ready"
    default_language: str = "ko"
    fail_video_ids: set[str] = field(default_factory=set)
    fail_messages: dict[str, str] = field(default_factory=dict)
    cues_by_video: dict[str, tuple[Cue, ...]] = field(default_factory=dict)
    calls: list[TranscribeRequest] = field(default_factory=list)

    def check_available(self) -> tuple[bool, str]:
        return (self.available, self.availability_detail)

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        self.calls.append(request)
        if request.video_id in self.fail_video_ids:
            msg = self.fail_messages.get(
                request.video_id,
                f"Simulated STT failure for {request.video_id}",
            )
            raise TranscriberError(msg)
        cues = self.cues_by_video.get(
            request.video_id,
            (
                Cue(
                    seq=0,
                    start_ms=0,
                    end_ms=2_500,
                    text=f"전사된 내용 {request.video_id} 첫번째.",
                ),
                Cue(
                    seq=1,
                    start_ms=2_500,
                    end_ms=5_000,
                    text=f"두번째 문장 {request.video_id}.",
                ),
            ),
        )
        return TranscribeResult(
            language=(request.language or self.default_language).lower(),
            cues=cues,
            backend=self.name,
            model_name=request.model or self.default_model,
            duration_ms=42,
        )
