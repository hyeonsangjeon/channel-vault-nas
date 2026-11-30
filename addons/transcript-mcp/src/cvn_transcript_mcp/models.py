"""Domain models and timestamp/citation helpers for cvn-transcript-mcp."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

SOURCE_KIND_MANUAL = "manual"
SOURCE_KIND_AUTO = "auto"
SOURCE_KIND_GENERATED_STT = "generated_stt"
SOURCE_KIND_UNKNOWN = "unknown"
VALID_SOURCE_KINDS: tuple[str, ...] = (
    SOURCE_KIND_MANUAL,
    SOURCE_KIND_AUTO,
    SOURCE_KIND_GENERATED_STT,
    SOURCE_KIND_UNKNOWN,
)


def format_timestamp_ms(ms: int) -> str:
    """Format milliseconds into a canonical ``HH:MM:SS`` timestamp."""
    total_seconds = max(0, int(ms)) // 1000
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def build_citation_url(video_id: str, start_ms: int) -> str:
    """Build a direct YouTube watch URL anchored at ``start_ms``."""
    seconds = max(0, int(start_ms)) // 1000
    encoded_id = quote(video_id.strip(), safe="")
    return f"https://www.youtube.com/watch?v={encoded_id}&t={seconds}s"


@dataclass(frozen=True)
class Cue:
    """Single parsed subtitle cue or transcription utterance."""

    seq: int
    start_ms: int
    end_ms: int
    text: str

    @property
    def start_timestamp(self) -> str:
        return format_timestamp_ms(self.start_ms)

    @property
    def end_timestamp(self) -> str:
        return format_timestamp_ms(self.end_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "start_timestamp": self.start_timestamp,
            "end_timestamp": self.end_timestamp,
            "text": self.text,
        }


@dataclass(frozen=True)
class Segment:
    """Coalesced transcript window indexed for FTS5 search and citation."""

    seq: int
    start_ms: int
    end_ms: int
    cue_start_seq: int
    cue_end_seq: int
    text: str

    @property
    def start_timestamp(self) -> str:
        return format_timestamp_ms(self.start_ms)

    @property
    def end_timestamp(self) -> str:
        return format_timestamp_ms(self.end_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "start_timestamp": self.start_timestamp,
            "end_timestamp": self.end_timestamp,
            "cue_start_seq": self.cue_start_seq,
            "cue_end_seq": self.cue_end_seq,
            "text": self.text,
        }


@dataclass(frozen=True)
class SubtitleCandidate:
    """Discovered subtitle file candidate for a video."""

    language: str
    source_kind: str
    relative_path: str | None
    absolute_path: Path
    source_format: str
    mtime_ns: int
    size_bytes: int


@dataclass(frozen=True)
class DiscoveredVideo:
    """Archive video discovered from NAS folders and optional app.db enrichment."""

    video_id: str
    channel_id: str
    channel_handle: str | None
    channel_title: str
    channel_folder_relative_path: str | None
    title: str
    upload_date: str | None
    duration_seconds: int | None
    webpage_url: str
    folder_relative_path: str
    primary_media_relative_path: str | None
    primary_media_path: Path | None
    info_json_relative_path: str | None
    subtitles: tuple[SubtitleCandidate, ...]
    app_channel_id: int | None = None
    app_video_id: int | None = None
    source_state: str | None = None


@dataclass(frozen=True)
class IndexRunSummary:
    """Summary of an indexing pass persisted in ``index_runs``."""

    run_id: int
    mode: str
    status: str
    started_at: str
    finished_at: str | None = None
    duration_ms: int = 0
    videos_scanned: int = 0
    tracks_indexed: int = 0
    tracks_skipped_unchanged: int = 0
    tracks_transcribed: int = 0
    tracks_pruned: int = 0
    videos_pruned: int = 0
    transcription_skipped: int = 0
    errors_count: int = 0
    error_samples: tuple[str, ...] = ()
    notes: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "mode": self.mode,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "videos_scanned": self.videos_scanned,
            "tracks_indexed": self.tracks_indexed,
            "tracks_skipped_unchanged": self.tracks_skipped_unchanged,
            "tracks_transcribed": self.tracks_transcribed,
            "tracks_pruned": self.tracks_pruned,
            "videos_pruned": self.videos_pruned,
            "transcription_skipped": self.transcription_skipped,
            "errors_count": self.errors_count,
            "error_samples": list(self.error_samples),
            "notes": self.notes,
        }


@dataclass(frozen=True)
class SearchHit:
    """Single transcript segment search hit with citation metadata."""

    video_id: str
    channel_id: str
    channel_title: str
    video_title: str
    upload_date: str | None
    language: str
    source_kind: str
    segment_seq: int
    start_ms: int
    end_ms: int
    start_timestamp: str
    end_timestamp: str
    snippet: str
    bm25_score: float | None
    match_mode: str
    subtitle_relative_path: str | None
    citation_url: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "channel_id": self.channel_id,
            "channel_title": self.channel_title,
            "video_title": self.video_title,
            "upload_date": self.upload_date,
            "language": self.language,
            "source_kind": self.source_kind,
            "segment_seq": self.segment_seq,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "start_timestamp": self.start_timestamp,
            "end_timestamp": self.end_timestamp,
            "snippet": self.snippet,
            "bm25_score": self.bm25_score,
            "match_mode": self.match_mode,
            "subtitle_relative_path": self.subtitle_relative_path,
            "citation_url": self.citation_url,
        }


@dataclass(frozen=True)
class IndexStats:
    """Aggregate status snapshot for the transcript index database."""

    schema_version: str
    parser_version: int
    db_ready: bool
    db_size_bytes: int
    channel_count: int = 0
    video_count: int = 0
    videos_with_transcript: int = 0
    videos_without_transcript: int = 0
    track_count: int = 0
    cue_count: int = 0
    segment_count: int = 0
    failed_transcription_count: int = 0
    tracks_by_source_kind: dict[str, int] = field(default_factory=dict)
    tracks_by_language: dict[str, int] = field(default_factory=dict)
    latest_run: IndexRunSummary | None = None
    tokenizer: str = "unicode61 remove_diacritics 2"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "parser_version": self.parser_version,
            "tokenizer": self.tokenizer,
            "db_ready": self.db_ready,
            "db_size_bytes": self.db_size_bytes,
            "channel_count": self.channel_count,
            "video_count": self.video_count,
            "videos_with_transcript": self.videos_with_transcript,
            "videos_without_transcript": self.videos_without_transcript,
            "track_count": self.track_count,
            "cue_count": self.cue_count,
            "segment_count": self.segment_count,
            "failed_transcription_count": self.failed_transcription_count,
            "tracks_by_source_kind": dict(self.tracks_by_source_kind),
            "tracks_by_language": dict(self.tracks_by_language),
            "latest_run": self.latest_run.to_dict() if self.latest_run is not None else None,
        }


__all__ = [
    "Cue",
    "DiscoveredVideo",
    "IndexRunSummary",
    "IndexStats",
    "SOURCE_KIND_AUTO",
    "SOURCE_KIND_GENERATED_STT",
    "SOURCE_KIND_MANUAL",
    "SOURCE_KIND_UNKNOWN",
    "SearchHit",
    "Segment",
    "SubtitleCandidate",
    "VALID_SOURCE_KINDS",
    "build_citation_url",
    "format_timestamp_ms",
]
