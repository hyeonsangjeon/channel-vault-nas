"""Read-only transcript query service for CLI and MCP servers."""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from cvn_transcript_mcp import PARSER_VERSION, SCHEMA_VERSION
from cvn_transcript_mcp.models import (
    SOURCE_KIND_AUTO,
    SOURCE_KIND_GENERATED_STT,
    SOURCE_KIND_MANUAL,
    SOURCE_KIND_UNKNOWN,
    IndexStats,
    SearchHit,
    build_citation_url,
    format_timestamp_ms,
)
from cvn_transcript_mcp.store import (
    FTS_TOKENIZER,
    TranscriptStore,
    build_safe_fts_query,
    sanitize_error_text,
)

ARCHIVED_EXCERPT_NOTICE = "Archived transcript excerpts from user-indexed media."

VALID_SEARCH_SOURCE_KINDS: tuple[str, ...] = (
    "all",
    "sidecar",
    "transcribed",
    SOURCE_KIND_MANUAL,
    SOURCE_KIND_AUTO,
    SOURCE_KIND_GENERATED_STT,
    SOURCE_KIND_UNKNOWN,
)

VALID_TRANSCRIPT_FORMATS: tuple[str, ...] = ("segments", "cues", "text")

SIDECAR_SOURCE_KINDS: tuple[str, ...] = (
    SOURCE_KIND_MANUAL,
    SOURCE_KIND_AUTO,
    SOURCE_KIND_UNKNOWN,
)

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
LANGUAGE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_MAX_QUERY_CHARS = 300
_MAX_FILTER_TEXT_CHARS = 200
_MAX_CHANNEL_ID_CHARS = 128
_MAX_SNIPPET_CHARS = 400
_SUBSTRING_SNIPPET_CHARS = 240
_MAX_STATUS_ERROR_SAMPLES = 20
_MAX_STATUS_ERROR_CHARS = 240


def _sanitize_status_payload(status: dict[str, Any]) -> dict[str, Any]:
    """Defensively redact any host paths from status run metadata (including legacy rows)."""
    sanitized = dict(status)
    latest_run = sanitized.get("latest_run")
    if isinstance(latest_run, dict):
        run_copy = dict(latest_run)
        raw_samples = run_copy.get("error_samples")
        if isinstance(raw_samples, list):
            run_copy["error_samples"] = [
                sanitize_error_text(str(item), max_len=_MAX_STATUS_ERROR_CHARS)
                for item in raw_samples[:_MAX_STATUS_ERROR_SAMPLES]
            ]
        else:
            run_copy["error_samples"] = []
        raw_notes = run_copy.get("notes")
        if raw_notes is not None:
            run_copy["notes"] = sanitize_error_text(
                str(raw_notes),
                max_len=_MAX_STATUS_ERROR_CHARS,
            )
        sanitized["latest_run"] = run_copy
    return sanitized


class IndexNotReadyError(RuntimeError):
    """Raised when the transcript index database is missing or uninitialized."""


class QueryValidationError(ValueError):
    """Raised when caller-supplied query parameters violate schema bounds."""


def _validate_strict_int(
    value: Any,
    name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise QueryValidationError(f"'{name}' must be an integer.")
    if minimum is not None and value < minimum:
        raise QueryValidationError(f"'{name}' must be >= {minimum}.")
    if maximum is not None and value > maximum:
        raise QueryValidationError(f"'{name}' must be <= {maximum}.")
    return value


def _validate_optional_number(
    value: Any,
    name: str,
    *,
    minimum: float | None = None,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QueryValidationError(f"'{name}' must be a number.")
    num = float(value)
    if math.isnan(num) or math.isinf(num):
        raise QueryValidationError(f"'{name}' must be a finite number.")
    if minimum is not None and num < minimum:
        raise QueryValidationError(f"'{name}' must be >= {minimum:g}.")
    return num


def _validate_optional_bool(value: Any, name: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise QueryValidationError(f"'{name}' must be a boolean.")
    return value


def _validate_video_id(value: Any, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise QueryValidationError("'video_id' is required.")
        return None
    if not isinstance(value, str):
        raise QueryValidationError("'video_id' must be a string.")
    if not VIDEO_ID_RE.fullmatch(value):
        raise QueryValidationError(
            "'video_id' must match ^[A-Za-z0-9_-]{4,64}$ (no path separators or spaces)."
        )
    return value


def _validate_optional_channel_id(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise QueryValidationError("'channel_id' must be a string.")
    stripped = value.strip()
    if not stripped:
        raise QueryValidationError("'channel_id' must not be empty.")
    if len(stripped) > _MAX_CHANNEL_ID_CHARS:
        raise QueryValidationError(
            f"'channel_id' must be at most {_MAX_CHANNEL_ID_CHARS} characters."
        )
    if any(bad in stripped for bad in ("..", "/", "\\", "\x00")):
        raise QueryValidationError("'channel_id' contains disallowed path characters.")
    return stripped


def _validate_optional_language(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise QueryValidationError("'language' must be a string.")
    stripped = value.strip()
    if not LANGUAGE_RE.fullmatch(stripped):
        raise QueryValidationError("'language' must match ^[A-Za-z0-9_-]{1,32}$.")
    return stripped.lower()


def _validate_optional_date(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise QueryValidationError(f"'{name}' must be a YYYY-MM-DD date string.")
    stripped = value.strip()
    if not DATE_RE.fullmatch(stripped):
        raise QueryValidationError(f"'{name}' must match YYYY-MM-DD.")
    try:
        datetime.strptime(stripped, "%Y-%m-%d")
    except ValueError as exc:
        raise QueryValidationError(f"'{name}' is not a valid calendar date.") from exc
    return stripped


def _validate_date_range(date_from: str | None, date_to: str | None) -> None:
    if date_from is not None and date_to is not None and date_from > date_to:
        raise QueryValidationError("'date_to' must be on or after 'date_from'.")


def _validate_optional_text(value: Any, name: str, *, max_chars: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise QueryValidationError(f"'{name}' must be a string.")
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > max_chars:
        raise QueryValidationError(f"'{name}' must be at most {max_chars} characters.")
    return stripped


def _clamp_snippet(text: str, max_chars: int = _MAX_SNIPPET_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 3)].rstrip() + "..."


def _build_substring_snippet(
    text: str,
    terms: Sequence[str],
    max_chars: int = _SUBSTRING_SNIPPET_CHARS,
) -> str:
    lowered = text.lower()
    best_pos = -1
    best_len = 0
    for term in terms:
        pos = lowered.find(term.lower())
        if pos != -1 and (best_pos == -1 or pos < best_pos):
            best_pos = pos
            best_len = len(term)

    if best_pos == -1:
        return _clamp_snippet(text, max_chars)

    prefix_budget = max(24, max_chars // 4)
    start = max(0, best_pos - prefix_budget)
    end = min(len(text), start + max_chars)
    if end - start < max_chars and start > 0:
        start = max(0, end - max_chars)

    window = text[start:end]
    rel_pos = best_pos - start
    if 0 <= rel_pos < len(window):
        match_end = min(len(window), rel_pos + best_len)
        window = f"{window[:rel_pos]}[{window[rel_pos:match_end]}]{window[match_end:]}"

    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return _clamp_snippet(f"{prefix}{window}{suffix}", _MAX_SNIPPET_CHARS)


def _search_sidecar_segments(
    store: TranscriptStore,
    *,
    query: str,
    channel_id: str | None,
    video_id: str | None,
    language: str | None,
    date_from: str | None,
    date_to: str | None,
    limit: int,
    offset: int,
) -> tuple[list[SearchHit], bool, str]:
    """Run FTS5 + CJK substring search scoped strictly to sidecar source kinds."""
    fts_query, terms, has_cjk = build_safe_fts_query(query)
    if not fts_query:
        return ([], False, "fts5")

    placeholders = ",".join("?" for _ in SIDECAR_SOURCE_KINDS)
    filter_clauses: list[str] = [f"s.source_kind IN ({placeholders})"]
    filter_params: list[Any] = list(SIDECAR_SOURCE_KINDS)

    if channel_id:
        filter_clauses.append("s.channel_id = ?")
        filter_params.append(channel_id)
    if video_id:
        filter_clauses.append("s.video_id = ?")
        filter_params.append(video_id)
    if language:
        filter_clauses.append("s.language = ?")
        filter_params.append(language.strip().lower())
    if date_from:
        filter_clauses.append("v.upload_date IS NOT NULL AND v.upload_date >= ?")
        filter_params.append(date_from)
    if date_to:
        filter_clauses.append("v.upload_date IS NOT NULL AND v.upload_date <= ?")
        filter_params.append(date_to)

    extra_where = f" AND {' AND '.join(filter_clauses)}"
    conn = store._get_conn()

    fts_sql = f"""
        SELECT
            s.video_id,
            s.channel_id,
            c.channel_title,
            v.title AS video_title,
            v.upload_date,
            s.language,
            s.source_kind,
            s.seq AS segment_seq,
            s.start_ms,
            s.end_ms,
            s.text,
            snippet(transcript_segments_fts, 0, '[', ']', '...', 24) AS fts_snippet,
            bm25(transcript_segments_fts) AS bm25_score,
            t.source_relative_path AS subtitle_relative_path
        FROM transcript_segments_fts
        JOIN transcript_segments s ON s.id = transcript_segments_fts.rowid
        JOIN transcript_tracks t ON t.id = s.track_id
        JOIN videos v ON v.video_id = s.video_id
        JOIN channels c ON c.channel_id = s.channel_id
        WHERE transcript_segments_fts MATCH ?{extra_where}
        ORDER BY
            bm25(transcript_segments_fts) ASC,
            v.upload_date DESC,
            s.video_id ASC,
            s.start_ms ASC
        LIMIT ? OFFSET ?
    """
    rows = conn.execute(fts_sql, [fts_query, *filter_params, limit + 1, offset]).fetchall()
    if rows:
        has_more = len(rows) > limit
        hits = [
            SearchHit(
                video_id=str(r["video_id"]),
                channel_id=str(r["channel_id"]),
                channel_title=str(r["channel_title"]),
                video_title=str(r["video_title"]),
                upload_date=str(r["upload_date"]) if r["upload_date"] is not None else None,
                language=str(r["language"]),
                source_kind=str(r["source_kind"]),
                segment_seq=int(r["segment_seq"]),
                start_ms=int(r["start_ms"]),
                end_ms=int(r["end_ms"]),
                start_timestamp=format_timestamp_ms(int(r["start_ms"])),
                end_timestamp=format_timestamp_ms(int(r["end_ms"])),
                snippet=_clamp_snippet(str(r["fts_snippet"] or r["text"])),
                bm25_score=float(r["bm25_score"]),
                match_mode="fts5",
                subtitle_relative_path=r["subtitle_relative_path"],
                citation_url=build_citation_url(str(r["video_id"]), int(r["start_ms"])),
            )
            for r in rows[:limit]
        ]
        return (hits, has_more, "fts5")

    if has_cjk and terms:
        has_any_fts_hit = False
        if offset > 0:
            probe_sql = f"""
                SELECT 1
                FROM transcript_segments_fts
                JOIN transcript_segments s ON s.id = transcript_segments_fts.rowid
                JOIN videos v ON v.video_id = s.video_id
                WHERE transcript_segments_fts MATCH ?{extra_where}
                LIMIT 1
            """
            has_any_fts_hit = (
                conn.execute(probe_sql, [fts_query, *filter_params]).fetchone() is not None
            )

        if not has_any_fts_hit:
            instr_clauses = ["INSTR(lower(s.text), lower(?)) > 0" for _ in terms]
            where_parts = [*filter_clauses, *instr_clauses]
            fallback_sql = f"""
                SELECT
                    s.video_id,
                    s.channel_id,
                    c.channel_title,
                    v.title AS video_title,
                    v.upload_date,
                    s.language,
                    s.source_kind,
                    s.seq AS segment_seq,
                    s.start_ms,
                    s.end_ms,
                    s.text,
                    t.source_relative_path AS subtitle_relative_path
                FROM transcript_segments s
                JOIN transcript_tracks t ON t.id = s.track_id
                JOIN videos v ON v.video_id = s.video_id
                JOIN channels c ON c.channel_id = s.channel_id
                WHERE {' AND '.join(where_parts)}
                ORDER BY v.upload_date DESC, s.video_id ASC, s.start_ms ASC
                LIMIT ? OFFSET ?
            """
            fb_rows = conn.execute(
                fallback_sql, [*filter_params, *terms, limit + 1, offset]
            ).fetchall()
            has_more = len(fb_rows) > limit
            hits = [
                SearchHit(
                    video_id=str(r["video_id"]),
                    channel_id=str(r["channel_id"]),
                    channel_title=str(r["channel_title"]),
                    video_title=str(r["video_title"]),
                    upload_date=(
                        str(r["upload_date"]) if r["upload_date"] is not None else None
                    ),
                    language=str(r["language"]),
                    source_kind=str(r["source_kind"]),
                    segment_seq=int(r["segment_seq"]),
                    start_ms=int(r["start_ms"]),
                    end_ms=int(r["end_ms"]),
                    start_timestamp=format_timestamp_ms(int(r["start_ms"])),
                    end_timestamp=format_timestamp_ms(int(r["end_ms"])),
                    snippet=_build_substring_snippet(str(r["text"]), terms),
                    bm25_score=None,
                    match_mode="substring_fallback",
                    subtitle_relative_path=r["subtitle_relative_path"],
                    citation_url=build_citation_url(str(r["video_id"]), int(r["start_ms"])),
                )
                for r in fb_rows[:limit]
            ]
            return (hits, has_more, "substring_fallback")

    return ([], False, "fts5")


class TranscriptQueryService:
    """Pure read-only query service backed by ``TranscriptStore(read_only=True)``."""

    def __init__(self, db_path: Path | str, *, immutable: bool = False) -> None:
        self.db_path = Path(db_path).expanduser()
        self.immutable = bool(immutable)

    def __enter__(self) -> TranscriptQueryService:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """No-op hook for context manager parity (connections are scoped per call)."""

    @contextmanager
    def _open_ready_store(self) -> Iterator[TranscriptStore]:
        if not self.db_path.exists():
            raise IndexNotReadyError(
                "Transcript index database does not exist yet. "
                "Run `cvn-transcript index` to build it."
            )
        if not self.db_path.is_file():
            raise IndexNotReadyError(
                "Transcript index database is not readable. "
                "Run `cvn-transcript index` to build it."
            )

        store = TranscriptStore(self.db_path, read_only=True, immutable=self.immutable)
        try:
            conn = store._get_conn()
            row = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is None:
                raise IndexNotReadyError(
                    "Transcript index database schema is not initialized. "
                    "Run `cvn-transcript index` to initialize it."
                )
        except IndexNotReadyError:
            store.close()
            raise
        except sqlite3.Error as exc:
            store.close()
            raise IndexNotReadyError(
                "Transcript index database is not initialized or cannot be read. "
                "Run `cvn-transcript index` to build or rebuild it."
            ) from exc

        try:
            yield store
        finally:
            store.close()

    def search_transcripts(
        self,
        query: str,
        channel_id: str | None = None,
        video_id: str | None = None,
        language: str | None = None,
        source_kind: str = "all",
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Full-text search across indexed subtitle segments with strict bounds."""
        if not isinstance(query, str):
            raise QueryValidationError("'query' must be a string.")
        cleaned_query = query.strip()
        if not cleaned_query:
            raise QueryValidationError("'query' must not be empty.")
        if len(cleaned_query) > _MAX_QUERY_CHARS:
            raise QueryValidationError(
                f"'query' must be at most {_MAX_QUERY_CHARS} characters."
            )

        validated_channel_id = _validate_optional_channel_id(channel_id)
        validated_video_id = _validate_video_id(video_id, required=False)
        validated_language = _validate_optional_language(language)

        if not isinstance(source_kind, str) or source_kind not in VALID_SEARCH_SOURCE_KINDS:
            allowed = ", ".join(VALID_SEARCH_SOURCE_KINDS)
            raise QueryValidationError(f"'source_kind' must be one of: {allowed}.")

        validated_date_from = _validate_optional_date(date_from, "date_from")
        validated_date_to = _validate_optional_date(date_to, "date_to")
        _validate_date_range(validated_date_from, validated_date_to)

        validated_limit = _validate_strict_int(limit, "limit", minimum=1, maximum=25)
        validated_offset = _validate_strict_int(offset, "offset", minimum=0, maximum=500)

        with self._open_ready_store() as store:
            if source_kind == "sidecar":
                hits, has_more, match_mode = _search_sidecar_segments(
                    store,
                    query=cleaned_query,
                    channel_id=validated_channel_id,
                    video_id=validated_video_id,
                    language=validated_language,
                    date_from=validated_date_from,
                    date_to=validated_date_to,
                    limit=validated_limit,
                    offset=validated_offset,
                )
            else:
                store_source_kind = (
                    SOURCE_KIND_GENERATED_STT if source_kind == "transcribed" else source_kind
                )
                hits, has_more, match_mode = store.search_segments(
                    query=cleaned_query,
                    channel_id=validated_channel_id,
                    video_id=validated_video_id,
                    language=validated_language,
                    source_kind=store_source_kind,
                    date_from=validated_date_from,
                    date_to=validated_date_to,
                    limit=validated_limit,
                    offset=validated_offset,
                )

        hit_dicts: list[dict[str, Any]] = []
        for hit in hits:
            item = hit.to_dict()
            item["snippet"] = _clamp_snippet(str(item["snippet"]), _MAX_SNIPPET_CHARS)
            hit_dicts.append(item)

        return {
            "query": cleaned_query,
            "match_mode": match_mode,
            "source_kind": source_kind,
            "limit": validated_limit,
            "offset": validated_offset,
            "returned": len(hit_dicts),
            "has_more": has_more,
            "notice": ARCHIVED_EXCERPT_NOTICE,
            "hits": hit_dicts,
        }

    def get_video_transcript(
        self,
        video_id: str,
        language: str | None = None,
        start_seconds: int | float | None = None,
        end_seconds: int | float | None = None,
        format: str = "segments",
        max_chars: int = 12000,
        cursor_seq: int = 0,
    ) -> dict[str, Any]:
        """Fetch bounded transcript content for a single video."""
        validated_video_id = _validate_video_id(video_id, required=True)
        assert validated_video_id is not None
        validated_language = _validate_optional_language(language)
        validated_start = _validate_optional_number(start_seconds, "start_seconds", minimum=0)
        validated_end = _validate_optional_number(end_seconds, "end_seconds", minimum=0)
        if (
            validated_start is not None
            and validated_end is not None
            and validated_end < validated_start
        ):
            raise QueryValidationError("'end_seconds' must be >= 'start_seconds'.")

        if not isinstance(format, str) or format not in VALID_TRANSCRIPT_FORMATS:
            allowed = ", ".join(VALID_TRANSCRIPT_FORMATS)
            raise QueryValidationError(f"'format' must be one of: {allowed}.")

        validated_max_chars = _validate_strict_int(
            max_chars, "max_chars", minimum=500, maximum=30000
        )
        validated_cursor_seq = _validate_strict_int(cursor_seq, "cursor_seq", minimum=0)

        start_ms = int(round(validated_start * 1000)) if validated_start is not None else None
        end_ms = int(round(validated_end * 1000)) if validated_end is not None else None

        with self._open_ready_store() as store:
            result = store.get_video_transcript(
                video_id=validated_video_id,
                language=validated_language,
                start_ms=start_ms,
                end_ms=end_ms,
                fmt=format,
                max_chars=validated_max_chars,
                cursor_seq=validated_cursor_seq,
            )

        if result is None:
            return {
                "found": False,
                "video_id": validated_video_id,
                "language": validated_language,
                "format": format,
                "cursor_seq": validated_cursor_seq,
                "next_cursor_seq": None,
                "truncated": False,
                "total_chars": 0,
                "item_count": 0,
                "items": [],
                "text": None,
                "citation_url": build_citation_url(validated_video_id, start_ms or 0),
                "notice": ARCHIVED_EXCERPT_NOTICE,
                "message": "No indexed transcript found for the requested video.",
            }

        items = result.get("items") or []
        if items:
            citation_url = str(items[0]["citation_url"])
        else:
            citation_url = build_citation_url(validated_video_id, start_ms or 0)

        payload = dict(result)
        payload["found"] = True
        payload["citation_url"] = citation_url
        payload["notice"] = ARCHIVED_EXCERPT_NOTICE
        return payload

    def list_indexed_channels(
        self,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List indexed channels with video and transcript coverage counts."""
        cleaned_query = _validate_optional_text(query, "query", max_chars=_MAX_FILTER_TEXT_CHARS)
        validated_limit = _validate_strict_int(limit, "limit", minimum=1, maximum=200)
        validated_offset = _validate_strict_int(offset, "offset", minimum=0)

        with self._open_ready_store() as store:
            channels, has_more = store.list_channels(
                query=cleaned_query,
                limit=validated_limit,
                offset=validated_offset,
            )

        return {
            "query": cleaned_query,
            "limit": validated_limit,
            "offset": validated_offset,
            "returned": len(channels),
            "has_more": has_more,
            "channels": channels,
        }

    def list_indexed_videos(
        self,
        channel_id: str | None = None,
        title_query: str | None = None,
        language: str | None = None,
        has_transcript: bool | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List indexed videos with optional metadata and transcript filters."""
        validated_channel_id = _validate_optional_channel_id(channel_id)
        validated_title_query = _validate_optional_text(
            title_query, "title_query", max_chars=_MAX_FILTER_TEXT_CHARS
        )
        validated_language = _validate_optional_language(language)
        validated_has_transcript = _validate_optional_bool(has_transcript, "has_transcript")
        validated_date_from = _validate_optional_date(date_from, "date_from")
        validated_date_to = _validate_optional_date(date_to, "date_to")
        _validate_date_range(validated_date_from, validated_date_to)
        validated_limit = _validate_strict_int(limit, "limit", minimum=1, maximum=100)
        validated_offset = _validate_strict_int(offset, "offset", minimum=0)

        with self._open_ready_store() as store:
            videos, has_more = store.list_videos(
                channel_id=validated_channel_id,
                title_query=validated_title_query,
                language=validated_language,
                has_transcript=validated_has_transcript,
                date_from=validated_date_from,
                date_to=validated_date_to,
                limit=validated_limit,
                offset=validated_offset,
            )

        return {
            "limit": validated_limit,
            "offset": validated_offset,
            "returned": len(videos),
            "has_more": has_more,
            "videos": videos,
        }

    def get_index_status(self) -> dict[str, Any]:
        """Return index readiness and aggregate counts without exposing host paths."""
        if not self.db_path.exists() or not self.db_path.is_file():
            return IndexStats(
                schema_version=SCHEMA_VERSION,
                parser_version=PARSER_VERSION,
                tokenizer=FTS_TOKENIZER,
                db_ready=False,
                db_size_bytes=0,
            ).to_dict()

        db_size_bytes = self.db_path.stat().st_size
        store = TranscriptStore(self.db_path, read_only=True, immutable=self.immutable)
        try:
            return _sanitize_status_payload(store.get_status())
        except sqlite3.Error:
            return IndexStats(
                schema_version=SCHEMA_VERSION,
                parser_version=PARSER_VERSION,
                tokenizer=FTS_TOKENIZER,
                db_ready=False,
                db_size_bytes=db_size_bytes,
            ).to_dict()
        finally:
            store.close()


__all__ = [
    "ARCHIVED_EXCERPT_NOTICE",
    "IndexNotReadyError",
    "QueryValidationError",
    "SIDECAR_SOURCE_KINDS",
    "TranscriptQueryService",
    "VALID_SEARCH_SOURCE_KINDS",
    "VALID_TRANSCRIPT_FORMATS",
    "VIDEO_ID_RE",
]
