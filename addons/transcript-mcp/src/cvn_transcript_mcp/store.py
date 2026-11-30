"""SQLite FTS5 persistence and read-only query store for cvn-transcript-mcp."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cvn_transcript_mcp import PARSER_VERSION, SCHEMA_VERSION
from cvn_transcript_mcp.config import VALID_JOURNAL_MODES
from cvn_transcript_mcp.models import (
    Cue,
    DiscoveredVideo,
    IndexRunSummary,
    IndexStats,
    SearchHit,
    Segment,
    build_citation_url,
    format_timestamp_ms,
)

FTS_TOKENIZER = "unicode61 remove_diacritics 2"

_UNSAFE_FTS_CHARS_RE = re.compile(r'[:*^()\[\]{};\\\x00"]+')
_QUERY_PART_RE = re.compile(r'"([^"]*)"|([^\s"]+)')
_CJK_RE = re.compile(r"[\uAC00-\uD7A3\u3131-\u318E\u3040-\u30FF\u4E00-\u9FFF]")

_MAX_QUERY_TERMS = 64
_MAX_SNIPPET_CHARS = 320
_SUBSTRING_SNIPPET_CHARS = 240
_SQL_CHUNK_SIZE = 450

_PATH_REDACTED = "<redacted-path>"
_FILE_URI_RE = re.compile(r"file://[^\s'\"<>)}\]]+", re.IGNORECASE)
_KNOWN_UNIX_ROOTS = (
    r"Users|home|volume\d+|Volumes|var|tmp|private|app|etc|opt|srv|mnt|"
    r"media|data|root|usr|proc|sys|run|Library|System|Applications"
)
_QUOTED_UNIX_PATH_RE = re.compile(
    rf"""(?P<q>['"])/(?:(?:{_KNOWN_UNIX_ROOTS})(?:/[^'"\r\n]*)?|[A-Za-z0-9._-]+/[^'"\r\n]+)(?P=q)"""
)
_QUOTED_WIN_PATH_RE = re.compile(r"""(?P<q>['"])[A-Za-z]:[\\/][^'"\r\n]*(?P=q)""")
_QUOTED_UNC_PATH_RE = re.compile(r"""(?P<q>['"])\\\\[^\\/\s'"\r\n]+\\[^'"\r\n]*(?P=q)""")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s'\"<>|,;)}\]]*")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\\'\"<>|,;)}\]]+\\[^\s'\"<>|,;)}\]]*")
_UNIX_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_./-])(?<!://)/(?:(?:{_KNOWN_UNIX_ROOTS})(?:/[^\s'\"<>|,;)}}\]]*)?|[A-Za-z0-9._-]+/[^\s'\"<>|,;)}}\]]+)"
)
_HOME_REL_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./-])~/[^\s'\"<>|,;)}\]]+")


def sanitize_error_text(text: str, *, max_len: int = 240) -> str:
    """Strip absolute Unix/Windows filesystem paths, collapse whitespace, and cap length."""
    if not text:
        return ""
    cleaned = str(text)
    cleaned = _FILE_URI_RE.sub(_PATH_REDACTED, cleaned)
    cleaned = _QUOTED_UNIX_PATH_RE.sub(rf"\g<q>{_PATH_REDACTED}\g<q>", cleaned)
    cleaned = _QUOTED_WIN_PATH_RE.sub(rf"\g<q>{_PATH_REDACTED}\g<q>", cleaned)
    cleaned = _QUOTED_UNC_PATH_RE.sub(rf"\g<q>{_PATH_REDACTED}\g<q>", cleaned)
    cleaned = _WIN_PATH_RE.sub(_PATH_REDACTED, cleaned)
    cleaned = _UNC_PATH_RE.sub(_PATH_REDACTED, cleaned)
    cleaned = _UNIX_PATH_RE.sub(_PATH_REDACTED, cleaned)
    cleaned = _HOME_REL_PATH_RE.sub(_PATH_REDACTED, cleaned)
    collapsed = " ".join(cleaned.split())
    if max_len < 1:
        return ""
    if len(collapsed) <= max_len:
        return collapsed
    if max_len <= 3:
        return collapsed[:max_len]
    return collapsed[: max_len - 3].rstrip() + "..."

_SCHEMA_DDL = f"""
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS index_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    videos_scanned INTEGER NOT NULL DEFAULT 0,
    tracks_indexed INTEGER NOT NULL DEFAULT 0,
    tracks_skipped_unchanged INTEGER NOT NULL DEFAULT 0,
    tracks_transcribed INTEGER NOT NULL DEFAULT 0,
    tracks_pruned INTEGER NOT NULL DEFAULT 0,
    videos_pruned INTEGER NOT NULL DEFAULT 0,
    transcription_skipped INTEGER NOT NULL DEFAULT 0,
    errors_count INTEGER NOT NULL DEFAULT 0,
    error_samples_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT
);

CREATE TABLE IF NOT EXISTS channels (
    channel_id TEXT PRIMARY KEY,
    channel_handle TEXT,
    channel_title TEXT NOT NULL,
    folder_relative_path TEXT,
    app_channel_id INTEGER,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS videos (
    video_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES channels(channel_id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    upload_date TEXT,
    duration_seconds INTEGER,
    webpage_url TEXT NOT NULL,
    folder_relative_path TEXT NOT NULL,
    primary_media_relative_path TEXT,
    info_json_relative_path TEXT,
    app_video_id INTEGER,
    source_state TEXT,
    has_transcript INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_videos_channel_date
    ON videos(channel_id, upload_date DESC, video_id);

CREATE TABLE IF NOT EXISTS transcript_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL REFERENCES videos(video_id) ON DELETE CASCADE,
    language TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_format TEXT NOT NULL,
    source_relative_path TEXT,
    source_mtime_ns INTEGER,
    source_size_bytes INTEGER,
    content_sha256 TEXT NOT NULL,
    parser_version INTEGER NOT NULL,
    transcriber_backend TEXT,
    transcriber_model TEXT,
    cue_count INTEGER NOT NULL DEFAULT 0,
    segment_count INTEGER NOT NULL DEFAULT 0,
    char_count INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    indexed_at TEXT NOT NULL,
    UNIQUE(video_id, language)
);

CREATE INDEX IF NOT EXISTS idx_tracks_lang_kind
    ON transcript_tracks(language, source_kind);

CREATE TABLE IF NOT EXISTS transcript_cues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id INTEGER NOT NULL REFERENCES transcript_tracks(id) ON DELETE CASCADE,
    video_id TEXT NOT NULL REFERENCES videos(video_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    text TEXT NOT NULL,
    UNIQUE(track_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_cues_track_time
    ON transcript_cues(track_id, start_ms, seq);

CREATE TABLE IF NOT EXISTS transcript_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id INTEGER NOT NULL REFERENCES transcript_tracks(id) ON DELETE CASCADE,
    video_id TEXT NOT NULL REFERENCES videos(video_id) ON DELETE CASCADE,
    channel_id TEXT NOT NULL REFERENCES channels(channel_id) ON DELETE CASCADE,
    language TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    seq INTEGER NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    cue_start_seq INTEGER NOT NULL,
    cue_end_seq INTEGER NOT NULL,
    text TEXT NOT NULL,
    UNIQUE(track_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_segments_video_time
    ON transcript_segments(video_id, start_ms, seq);

CREATE INDEX IF NOT EXISTS idx_segments_channel_lang
    ON transcript_segments(channel_id, language, source_kind);

CREATE VIRTUAL TABLE IF NOT EXISTS transcript_segments_fts USING fts5(
    text,
    content='transcript_segments',
    content_rowid='id',
    tokenize='{FTS_TOKENIZER}'
);

CREATE TRIGGER IF NOT EXISTS trg_segments_ai
AFTER INSERT ON transcript_segments BEGIN
    INSERT INTO transcript_segments_fts(rowid, text)
    VALUES (new.id, new.text);
END;

CREATE TRIGGER IF NOT EXISTS trg_segments_ad
AFTER DELETE ON transcript_segments BEGIN
    INSERT INTO transcript_segments_fts(transcript_segments_fts, rowid, text)
    VALUES ('delete', old.id, old.text);
END;

CREATE TRIGGER IF NOT EXISTS trg_segments_au
AFTER UPDATE ON transcript_segments BEGIN
    INSERT INTO transcript_segments_fts(transcript_segments_fts, rowid, text)
    VALUES ('delete', old.id, old.text);
    INSERT INTO transcript_segments_fts(rowid, text)
    VALUES (new.id, new.text);
END;

CREATE TABLE IF NOT EXISTS transcription_failures (
    video_id TEXT NOT NULL REFERENCES videos(video_id) ON DELETE CASCADE,
    backend TEXT NOT NULL,
    model_name TEXT NOT NULL,
    error_message TEXT NOT NULL,
    media_mtime_ns INTEGER,
    media_size_bytes INTEGER,
    attempt_count INTEGER NOT NULL DEFAULT 1,
    first_failed_at TEXT NOT NULL,
    last_failed_at TEXT NOT NULL,
    PRIMARY KEY (video_id, backend, model_name)
);
"""

_DROP_SCHEMA_DDL = """
DROP TRIGGER IF EXISTS trg_segments_ai;
DROP TRIGGER IF EXISTS trg_segments_ad;
DROP TRIGGER IF EXISTS trg_segments_au;
DROP TABLE IF EXISTS transcript_segments_fts;
DROP TABLE IF EXISTS transcript_segments;
DROP TABLE IF EXISTS transcript_cues;
DROP TABLE IF EXISTS transcript_tracks;
DROP TABLE IF EXISTS transcription_failures;
DROP TABLE IF EXISTS videos;
DROP TABLE IF EXISTS channels;
DROP TABLE IF EXISTS index_runs;
DROP TABLE IF EXISTS schema_meta;
"""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return datetime.fromisoformat(ts)


def _normalize_lang(language: str) -> str:
    return language.strip().lower()


def _build_sqlite_uri(db_path: Path, *, read_only: bool, immutable: bool) -> str:
    base = db_path.resolve().as_uri()
    params: list[str] = []
    if read_only:
        params.append("mode=ro")
    if immutable:
        params.append("immutable=1")
    if not params:
        return base
    return f"{base}?{'&'.join(params)}"


def _contains_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def _has_searchable_char(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def build_safe_fts_query(raw_query: str) -> tuple[str, list[str], bool]:
    """Convert raw user query text into a safe SQLite FTS5 MATCH expression.

    Extracts quoted phrases (``"..."``) and whitespace-separated tokens, removes
    unsafe FTS5 syntax characters, and quotes every token so boolean keywords
    (``AND``, ``OR``, ``NOT``, ``NEAR``) and punctuation cannot inject FTS5
    operators or column specifiers. Tokens containing Hangul or CJK characters
    receive a trailing ``*`` prefix operator to match particles/inflections.

    Returns ``(fts_query, terms, has_cjk)``.
    """
    if not raw_query:
        return ("", [], False)

    cleaned = raw_query.replace("\x00", " ")
    fts_clauses: list[str] = []
    terms: list[str] = []
    has_cjk = False

    for match in _QUERY_PART_RE.finditer(cleaned):
        if len(terms) >= _MAX_QUERY_TERMS:
            break
        quoted_phrase, bare_chunk = match.group(1), match.group(2)

        if quoted_phrase is not None:
            sanitized = re.sub(r"\s+", " ", _UNSAFE_FTS_CHARS_RE.sub(" ", quoted_phrase)).strip()
            if not sanitized or not _has_searchable_char(sanitized):
                continue
            terms.append(sanitized)
            if _contains_cjk(sanitized):
                has_cjk = True
                fts_clauses.append(f'"{sanitized}"*')
            else:
                fts_clauses.append(f'"{sanitized}"')
            continue

        if bare_chunk is None:
            continue
        sanitized_chunk = _UNSAFE_FTS_CHARS_RE.sub(" ", bare_chunk)
        for token in sanitized_chunk.split():
            if len(terms) >= _MAX_QUERY_TERMS:
                break
            if not _has_searchable_char(token):
                continue
            terms.append(token)
            if _contains_cjk(token):
                has_cjk = True
                fts_clauses.append(f'"{token}"*')
            else:
                fts_clauses.append(f'"{token}"')

    return (" ".join(fts_clauses), terms, has_cjk)


def _clamp_snippet(text: str, max_chars: int = _MAX_SNIPPET_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 3)].rstrip() + "..."


def _build_substring_snippet(
    text: str,
    terms: Sequence[str],
    max_chars: int = _SUBSTRING_SNIPPET_CHARS,
) -> str:
    """Create a bounded snippet centered around the earliest matched term."""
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
    return f"{prefix}{window}{suffix}"


def _chunks(items: Sequence[Any], size: int = _SQL_CHUNK_SIZE) -> list[Sequence[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _row_to_run_summary(row: sqlite3.Row) -> IndexRunSummary:
    raw_samples = row["error_samples_json"] or "[]"
    try:
        parsed_samples = json.loads(raw_samples)
        if not isinstance(parsed_samples, list):
            parsed_samples = []
    except json.JSONDecodeError:
        parsed_samples = []

    return IndexRunSummary(
        run_id=int(row["id"]),
        mode=str(row["mode"]),
        status=str(row["status"]),
        started_at=str(row["started_at"]),
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
        duration_ms=int(row["duration_ms"]),
        videos_scanned=int(row["videos_scanned"]),
        tracks_indexed=int(row["tracks_indexed"]),
        tracks_skipped_unchanged=int(row["tracks_skipped_unchanged"]),
        tracks_transcribed=int(row["tracks_transcribed"]),
        tracks_pruned=int(row["tracks_pruned"]),
        videos_pruned=int(row["videos_pruned"]),
        transcription_skipped=int(row["transcription_skipped"]),
        errors_count=int(row["errors_count"]),
        error_samples=tuple(str(item) for item in parsed_samples),
        notes=str(row["notes"]) if row["notes"] is not None else None,
    )


class TranscriptStore:
    """SQLite FTS5 store supporting read-write indexing and strict read-only queries."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        read_only: bool = False,
        journal_mode: str = "wal",
        immutable: bool = False,
        busy_timeout_ms: int = 3000,
    ) -> None:
        if journal_mode not in VALID_JOURNAL_MODES:
            raise ValueError(
                f"Invalid journal_mode: {journal_mode!r}. Expected one of {VALID_JOURNAL_MODES}."
            )
        if immutable and not read_only:
            raise ValueError("immutable=True requires read_only=True")

        self.db_path = Path(db_path).expanduser()
        self.read_only = read_only
        self.journal_mode = journal_mode
        self.immutable = immutable
        self.busy_timeout_ms = max(0, int(busy_timeout_ms))
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> TranscriptStore:
        self._get_conn()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _ensure_writable(self) -> None:
        if self.read_only:
            raise PermissionError("TranscriptStore is opened in read-only mode.")

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn

        if self.read_only:
            uri = _build_sqlite_uri(self.db_path, read_only=True, immutable=self.immutable)
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")

        self._conn = conn
        return conn

    def close(self) -> None:
        """Close the underlying SQLite connection if open."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def checkpoint_and_close(self) -> None:
        """Run ``PRAGMA wal_checkpoint(TRUNCATE)`` when writable & WAL, then close."""
        if self._conn is None:
            return
        try:
            if not self.read_only:
                row = self._conn.execute("PRAGMA journal_mode;").fetchone()
                mode = str(row[0]).lower() if row is not None else ""
                if mode == "wal":
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        finally:
            self.close()

    def initialize(self, rebuild: bool = False) -> None:
        """Create (or rebuild) all schema tables, FTS5 virtual table, triggers, and metadata."""
        self._ensure_writable()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._get_conn()
        if conn.in_transaction:
            conn.commit()

        mode_sql = "WAL" if self.journal_mode == "wal" else "DELETE"
        conn.execute(f"PRAGMA journal_mode = {mode_sql};")
        conn.execute(
            "PRAGMA synchronous = NORMAL;"
            if self.journal_mode == "wal"
            else "PRAGMA synchronous = FULL;"
        )
        conn.execute("PRAGMA foreign_keys = ON;")

        if rebuild:
            conn.execute("PRAGMA foreign_keys = OFF;")
            try:
                conn.executescript(_DROP_SCHEMA_DDL)
            finally:
                conn.execute("PRAGMA foreign_keys = ON;")

        conn.executescript(_SCHEMA_DDL)
        conn.execute("PRAGMA foreign_keys = ON;")

        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                [
                    ("schema_version", SCHEMA_VERSION),
                    ("parser_version", str(PARSER_VERSION)),
                    ("tokenizer", FTS_TOKENIZER),
                ],
            )

    def start_run(self, mode: str = "incremental", notes: str | None = None) -> int:
        """Record the start of an indexing pass and return its ``run_id``."""
        self._ensure_writable()
        conn = self._get_conn()
        started_at = _utc_now_iso()
        safe_notes = sanitize_error_text(notes) if notes is not None else None
        with conn:
            cur = conn.execute(
                """
                INSERT INTO index_runs (mode, status, started_at, notes)
                VALUES (?, 'running', ?, ?)
                """,
                (mode, started_at, safe_notes),
            )
            return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str = "completed",
        videos_scanned: int = 0,
        tracks_indexed: int = 0,
        tracks_skipped_unchanged: int = 0,
        tracks_transcribed: int = 0,
        tracks_pruned: int = 0,
        videos_pruned: int = 0,
        transcription_skipped: int = 0,
        errors_count: int = 0,
        error_samples: Sequence[str] = (),
        notes: str | None = None,
    ) -> IndexRunSummary:
        """Finalize an indexing run row and return the persisted ``IndexRunSummary``."""
        self._ensure_writable()
        conn = self._get_conn()
        finished_at = _utc_now_iso()

        row = conn.execute(
            "SELECT started_at, notes FROM index_runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"index_runs row not found for run_id={run_id}")

        started_dt = _parse_iso_utc(str(row["started_at"]))
        finished_dt = _parse_iso_utc(finished_at)
        duration_ms = max(0, int((finished_dt - started_dt).total_seconds() * 1000))
        capped_samples = [sanitize_error_text(str(item)) for item in list(error_samples)[:20]]
        raw_notes = notes if notes is not None else row["notes"]
        effective_notes = sanitize_error_text(str(raw_notes)) if raw_notes is not None else None

        with conn:
            conn.execute(
                """
                UPDATE index_runs
                SET status = ?,
                    finished_at = ?,
                    duration_ms = ?,
                    videos_scanned = ?,
                    tracks_indexed = ?,
                    tracks_skipped_unchanged = ?,
                    tracks_transcribed = ?,
                    tracks_pruned = ?,
                    videos_pruned = ?,
                    transcription_skipped = ?,
                    errors_count = ?,
                    error_samples_json = ?,
                    notes = ?
                WHERE id = ?
                """,
                (
                    status,
                    finished_at,
                    duration_ms,
                    int(videos_scanned),
                    int(tracks_indexed),
                    int(tracks_skipped_unchanged),
                    int(tracks_transcribed),
                    int(tracks_pruned),
                    int(videos_pruned),
                    int(transcription_skipped),
                    int(errors_count),
                    json.dumps(capped_samples, ensure_ascii=False),
                    effective_notes,
                    run_id,
                ),
            )

        updated = conn.execute("SELECT * FROM index_runs WHERE id = ?", (run_id,)).fetchone()
        assert updated is not None
        return _row_to_run_summary(updated)

    def upsert_channel(
        self,
        channel_id: str,
        channel_title: str,
        *,
        channel_handle: str | None = None,
        folder_relative_path: str | None = None,
        app_channel_id: int | None = None,
    ) -> None:
        """Insert or update a channel metadata record."""
        self._ensure_writable()
        conn = self._get_conn()
        now = _utc_now_iso()
        with conn:
            conn.execute(
                """
                INSERT INTO channels (
                    channel_id,
                    channel_handle,
                    channel_title,
                    folder_relative_path,
                    app_channel_id,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    channel_handle = COALESCE(excluded.channel_handle, channels.channel_handle),
                    channel_title = excluded.channel_title,
                    folder_relative_path = COALESCE(
                        excluded.folder_relative_path,
                        channels.folder_relative_path
                    ),
                    app_channel_id = COALESCE(excluded.app_channel_id, channels.app_channel_id),
                    updated_at = excluded.updated_at
                """,
                (
                    channel_id,
                    channel_handle,
                    channel_title,
                    folder_relative_path,
                    app_channel_id,
                    now,
                ),
            )

    def upsert_video(self, video: DiscoveredVideo) -> None:
        """Insert or update a discovered video and its parent channel."""
        self._ensure_writable()
        conn = self._get_conn()
        now = _utc_now_iso()
        with conn:
            conn.execute(
                """
                INSERT INTO channels (
                    channel_id,
                    channel_handle,
                    channel_title,
                    folder_relative_path,
                    app_channel_id,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    channel_handle = COALESCE(excluded.channel_handle, channels.channel_handle),
                    channel_title = excluded.channel_title,
                    folder_relative_path = COALESCE(
                        excluded.folder_relative_path,
                        channels.folder_relative_path
                    ),
                    app_channel_id = COALESCE(excluded.app_channel_id, channels.app_channel_id),
                    updated_at = excluded.updated_at
                """,
                (
                    video.channel_id,
                    video.channel_handle,
                    video.channel_title,
                    video.channel_folder_relative_path,
                    video.app_channel_id,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO videos (
                    video_id,
                    channel_id,
                    title,
                    upload_date,
                    duration_seconds,
                    webpage_url,
                    folder_relative_path,
                    primary_media_relative_path,
                    info_json_relative_path,
                    app_video_id,
                    source_state,
                    has_transcript,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    title = excluded.title,
                    upload_date = COALESCE(excluded.upload_date, videos.upload_date),
                    duration_seconds = COALESCE(
                        excluded.duration_seconds,
                        videos.duration_seconds
                    ),
                    webpage_url = excluded.webpage_url,
                    folder_relative_path = excluded.folder_relative_path,
                    primary_media_relative_path = excluded.primary_media_relative_path,
                    info_json_relative_path = excluded.info_json_relative_path,
                    app_video_id = COALESCE(excluded.app_video_id, videos.app_video_id),
                    source_state = COALESCE(excluded.source_state, videos.source_state),
                    updated_at = excluded.updated_at
                """,
                (
                    video.video_id,
                    video.channel_id,
                    video.title,
                    video.upload_date,
                    video.duration_seconds,
                    video.webpage_url,
                    video.folder_relative_path,
                    video.primary_media_relative_path,
                    video.info_json_relative_path,
                    video.app_video_id,
                    video.source_state,
                    now,
                ),
            )

    def get_video_languages(self, video_id: str) -> set[str]:
        """Return normalized language codes currently indexed for ``video_id``."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT language FROM transcript_tracks WHERE video_id = ?",
            (video_id,),
        ).fetchall()
        return {
            _normalize_lang(str(row["language"]))
            for row in rows
            if row["language"] is not None and str(row["language"]).strip()
        }

    def get_track_signature(self, video_id: str, language: str) -> dict[str, Any] | None:
        """Return stored incremental-skip signature fields for ``(video_id, language)``."""
        conn = self._get_conn()
        row = conn.execute(
            """
            SELECT
                id,
                source_relative_path,
                source_mtime_ns,
                source_size_bytes,
                content_sha256,
                parser_version,
                source_kind,
                source_format,
                transcriber_backend,
                transcriber_model
            FROM transcript_tracks
            WHERE video_id = ? AND language = ?
            """,
            (video_id, _normalize_lang(language)),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "source_relative_path": row["source_relative_path"],
            "source_mtime_ns": row["source_mtime_ns"],
            "source_size_bytes": row["source_size_bytes"],
            "content_sha256": str(row["content_sha256"]),
            "parser_version": int(row["parser_version"]),
            "source_kind": str(row["source_kind"]),
            "source_format": str(row["source_format"]),
            "transcriber_backend": row["transcriber_backend"],
            "transcriber_model": row["transcriber_model"],
        }

    def upsert_track_with_content(
        self,
        *,
        video_id: str,
        channel_id: str,
        language: str,
        source_kind: str,
        source_format: str,
        source_relative_path: str | None,
        source_mtime_ns: int | None,
        source_size_bytes: int | None,
        content_sha256: str,
        cues: Sequence[Cue],
        segments: Sequence[Segment],
        parser_version: int = PARSER_VERSION,
        transcriber_backend: str | None = None,
        transcriber_model: str | None = None,
    ) -> int:
        """Atomically replace a video's language track, cues, segments, and FTS entries."""
        self._ensure_writable()
        conn = self._get_conn()
        norm_lang = _normalize_lang(language)
        now = _utc_now_iso()

        cue_count = len(cues)
        segment_count = len(segments)
        char_count = sum(len(seg.text) for seg in segments)
        duration_ms = max(
            (seg.end_ms for seg in segments),
            default=max((cue.end_ms for cue in cues), default=0),
        )

        with conn:
            existing = conn.execute(
                "SELECT id FROM transcript_tracks WHERE video_id = ? AND language = ?",
                (video_id, norm_lang),
            ).fetchone()
            if existing is not None:
                old_track_id = int(existing["id"])
                conn.execute(
                    "DELETE FROM transcript_segments WHERE track_id = ?",
                    (old_track_id,),
                )
                conn.execute(
                    "DELETE FROM transcript_cues WHERE track_id = ?",
                    (old_track_id,),
                )
                conn.execute(
                    "DELETE FROM transcript_tracks WHERE id = ?",
                    (old_track_id,),
                )

            cur = conn.execute(
                """
                INSERT INTO transcript_tracks (
                    video_id,
                    language,
                    source_kind,
                    source_format,
                    source_relative_path,
                    source_mtime_ns,
                    source_size_bytes,
                    content_sha256,
                    parser_version,
                    transcriber_backend,
                    transcriber_model,
                    cue_count,
                    segment_count,
                    char_count,
                    duration_ms,
                    indexed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    video_id,
                    norm_lang,
                    source_kind,
                    source_format,
                    source_relative_path,
                    source_mtime_ns,
                    source_size_bytes,
                    content_sha256,
                    int(parser_version),
                    transcriber_backend,
                    transcriber_model,
                    cue_count,
                    segment_count,
                    char_count,
                    duration_ms,
                    now,
                ),
            )
            track_id = int(cur.lastrowid)

            if cues:
                conn.executemany(
                    """
                    INSERT INTO transcript_cues (
                        track_id, video_id, seq, start_ms, end_ms, text
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (track_id, video_id, cue.seq, cue.start_ms, cue.end_ms, cue.text)
                        for cue in cues
                    ],
                )

            if segments:
                conn.executemany(
                    """
                    INSERT INTO transcript_segments (
                        track_id,
                        video_id,
                        channel_id,
                        language,
                        source_kind,
                        seq,
                        start_ms,
                        end_ms,
                        cue_start_seq,
                        cue_end_seq,
                        text
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            track_id,
                            video_id,
                            channel_id,
                            norm_lang,
                            source_kind,
                            seg.seq,
                            seg.start_ms,
                            seg.end_ms,
                            seg.cue_start_seq,
                            seg.cue_end_seq,
                            seg.text,
                        )
                        for seg in segments
                    ],
                )

            conn.execute(
                "UPDATE videos SET has_transcript = 1, updated_at = ? WHERE video_id = ?",
                (now, video_id),
            )
            return track_id

    def prune_tracks_for_video(
        self,
        video_id: str,
        keep_languages: set[str],
        *,
        source_kinds: set[str] | None = None,
    ) -> int:
        """Delete removed tracks for ``video_id`` and refresh ``videos.has_transcript``."""
        self._ensure_writable()
        conn = self._get_conn()
        keep_norm = {_normalize_lang(lang) for lang in keep_languages}
        now = _utc_now_iso()

        with conn:
            rows = conn.execute(
                "SELECT id, language, source_kind FROM transcript_tracks WHERE video_id = ?",
                (video_id,),
            ).fetchall()
            to_delete = [
                int(r["id"])
                for r in rows
                if str(r["language"]) not in keep_norm
                and (source_kinds is None or str(r["source_kind"]) in source_kinds)
            ]

            for chunk in _chunks(to_delete):
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM transcript_segments WHERE track_id IN ({placeholders})",
                    chunk,
                )
                conn.execute(
                    f"DELETE FROM transcript_cues WHERE track_id IN ({placeholders})",
                    chunk,
                )
                conn.execute(
                    f"DELETE FROM transcript_tracks WHERE id IN ({placeholders})",
                    chunk,
                )

            conn.execute(
                """
                UPDATE videos
                SET has_transcript = CASE
                        WHEN EXISTS (
                            SELECT 1 FROM transcript_tracks WHERE video_id = ?
                        ) THEN 1
                        ELSE 0
                    END,
                    updated_at = ?
                WHERE video_id = ?
                """,
                (video_id, now, video_id),
            )

        return len(to_delete)

    def prune_missing_videos(self, present_video_ids: set[str]) -> int:
        """Remove videos absent from a full unfiltered scan and delete orphan channels."""
        self._ensure_writable()
        conn = self._get_conn()

        with conn:
            existing_rows = conn.execute("SELECT video_id FROM videos").fetchall()
            existing_ids = {str(r["video_id"]) for r in existing_rows}
            missing_ids = sorted(existing_ids - present_video_ids)

            for chunk in _chunks(missing_ids):
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM transcript_segments WHERE video_id IN ({placeholders})",
                    chunk,
                )
                conn.execute(
                    f"DELETE FROM transcript_cues WHERE video_id IN ({placeholders})",
                    chunk,
                )
                conn.execute(
                    f"DELETE FROM transcript_tracks WHERE video_id IN ({placeholders})",
                    chunk,
                )
                conn.execute(
                    f"DELETE FROM transcription_failures WHERE video_id IN ({placeholders})",
                    chunk,
                )
                conn.execute(
                    f"DELETE FROM videos WHERE video_id IN ({placeholders})",
                    chunk,
                )

            conn.execute(
                """
                DELETE FROM channels
                WHERE NOT EXISTS (
                    SELECT 1 FROM videos v WHERE v.channel_id = channels.channel_id
                )
                """
            )

        return len(missing_ids)

    def record_transcription_failure(
        self,
        video_id: str,
        backend: str,
        model_name: str,
        error_message: str,
        *,
        media_mtime_ns: int | None = None,
        media_size_bytes: int | None = None,
    ) -> None:
        """Persist or increment a failed transcription record for retry suppression."""
        self._ensure_writable()
        conn = self._get_conn()
        now = _utc_now_iso()
        with conn:
            conn.execute(
                """
                INSERT INTO transcription_failures (
                    video_id,
                    backend,
                    model_name,
                    error_message,
                    media_mtime_ns,
                    media_size_bytes,
                    attempt_count,
                    first_failed_at,
                    last_failed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(video_id, backend, model_name) DO UPDATE SET
                    error_message = excluded.error_message,
                    media_mtime_ns = excluded.media_mtime_ns,
                    media_size_bytes = excluded.media_size_bytes,
                    attempt_count = transcription_failures.attempt_count + 1,
                    last_failed_at = excluded.last_failed_at
                """,
                (
                    video_id,
                    backend,
                    model_name,
                    sanitize_error_text(error_message),
                    media_mtime_ns,
                    media_size_bytes,
                    now,
                    now,
                ),
            )

    def has_failed_transcription(
        self,
        video_id: str,
        backend: str,
        model_name: str,
        *,
        media_mtime_ns: int | None = None,
        media_size_bytes: int | None = None,
    ) -> bool:
        """Return True if ``(video_id, backend, model_name)`` has an active failure record."""
        conn = self._get_conn()
        row = conn.execute(
            """
            SELECT media_mtime_ns, media_size_bytes
            FROM transcription_failures
            WHERE video_id = ? AND backend = ? AND model_name = ?
            """,
            (video_id, backend, model_name),
        ).fetchone()
        if row is None:
            return False
        if (
            media_mtime_ns is not None
            and row["media_mtime_ns"] is not None
            and int(row["media_mtime_ns"]) != media_mtime_ns
        ):
            return False
        if (
            media_size_bytes is not None
            and row["media_size_bytes"] is not None
            and int(row["media_size_bytes"]) != media_size_bytes
        ):
            return False
        return True

    def clear_transcription_failure(
        self,
        video_id: str,
        backend: str | None = None,
        model_name: str | None = None,
    ) -> int:
        """Delete stored transcription failure records for a video."""
        self._ensure_writable()
        conn = self._get_conn()
        clauses = ["video_id = ?"]
        params: list[Any] = [video_id]
        if backend is not None:
            clauses.append("backend = ?")
            params.append(backend)
        if model_name is not None:
            clauses.append("model_name = ?")
            params.append(model_name)

        with conn:
            cur = conn.execute(
                f"DELETE FROM transcription_failures WHERE {' AND '.join(clauses)}",
                params,
            )
            return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Read-only query API
    # ------------------------------------------------------------------

    def search_segments(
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
    ) -> tuple[list[SearchHit], bool, str]:
        """Search transcript segments via FTS5 with CJK substring fallback."""
        effective_limit = max(1, min(int(limit), 100))
        effective_offset = max(0, int(offset))

        fts_query, terms, has_cjk = build_safe_fts_query(query)
        if not fts_query:
            return ([], False, "fts5")

        filter_clauses: list[str] = []
        filter_params: list[Any] = []
        if channel_id:
            filter_clauses.append("s.channel_id = ?")
            filter_params.append(channel_id)
        if video_id:
            filter_clauses.append("s.video_id = ?")
            filter_params.append(video_id)
        if language:
            filter_clauses.append("s.language = ?")
            filter_params.append(_normalize_lang(language))
        if source_kind and source_kind != "all":
            filter_clauses.append("s.source_kind = ?")
            filter_params.append(source_kind)
        if date_from:
            filter_clauses.append("v.upload_date IS NOT NULL AND v.upload_date >= ?")
            filter_params.append(date_from)
        if date_to:
            filter_clauses.append("v.upload_date IS NOT NULL AND v.upload_date <= ?")
            filter_params.append(date_to)

        extra_where = f" AND {' AND '.join(filter_clauses)}" if filter_clauses else ""

        conn = self._get_conn()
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
        fts_params: list[Any] = [fts_query, *filter_params, effective_limit + 1, effective_offset]
        rows = conn.execute(fts_sql, fts_params).fetchall()

        if rows:
            has_more = len(rows) > effective_limit
            page_rows = rows[:effective_limit]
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
                for r in page_rows
            ]
            return (hits, has_more, "fts5")

        # Only trigger CJK substring fallback when FTS5 had 0 total hits.
        if has_cjk and terms:
            has_any_fts_hit = False
            if effective_offset > 0:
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
                fb_params: list[Any] = [
                    *filter_params,
                    *terms,
                    effective_limit + 1,
                    effective_offset,
                ]
                fb_rows = conn.execute(fallback_sql, fb_params).fetchall()
                has_more = len(fb_rows) > effective_limit
                page_rows = fb_rows[:effective_limit]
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
                    for r in page_rows
                ]
                return (hits, has_more, "substring_fallback")

        return ([], False, "fts5")

    def get_video_transcript(
        self,
        video_id: str,
        language: str | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        fmt: str = "segments",
        max_chars: int = 12000,
        cursor_seq: int = 0,
    ) -> dict[str, Any] | None:
        """Fetch bounded transcript content for a single video."""
        if fmt not in {"segments", "cues", "text"}:
            raise ValueError(f"Unsupported transcript format: {fmt!r}")

        effective_max_chars = max(1, int(max_chars))
        effective_cursor = max(0, int(cursor_seq))

        conn = self._get_conn()
        video_row = conn.execute(
            """
            SELECT
                v.video_id,
                v.channel_id,
                c.channel_title,
                v.title,
                v.upload_date,
                v.duration_seconds,
                v.webpage_url
            FROM videos v
            JOIN channels c ON c.channel_id = v.channel_id
            WHERE v.video_id = ?
            """,
            (video_id,),
        ).fetchone()
        if video_row is None:
            return None

        track_rows = conn.execute(
            """
            SELECT
                id,
                language,
                source_kind,
                source_format,
                source_relative_path,
                cue_count,
                segment_count,
                char_count,
                duration_ms
            FROM transcript_tracks
            WHERE video_id = ?
            ORDER BY
                CASE source_kind
                    WHEN 'manual' THEN 0
                    WHEN 'generated_stt' THEN 1
                    WHEN 'auto' THEN 2
                    ELSE 3
                END ASC,
                char_count DESC,
                language ASC
            """,
            (video_id,),
        ).fetchall()
        if not track_rows:
            return None

        selected_track: sqlite3.Row | None = None
        if language is not None:
            norm_lang = _normalize_lang(language)
            for row in track_rows:
                if str(row["language"]) == norm_lang:
                    selected_track = row
                    break
        else:
            selected_track = track_rows[0]

        if selected_track is None:
            return None

        track_id = int(selected_track["id"])
        use_cues = fmt == "cues" or (fmt == "text" and int(selected_track["segment_count"]) == 0)

        where_parts = ["track_id = ?", "seq >= ?"]
        params: list[Any] = [track_id, effective_cursor]
        if start_ms is not None:
            where_parts.append("end_ms >= ?")
            params.append(int(start_ms))
        if end_ms is not None:
            where_parts.append("start_ms <= ?")
            params.append(int(end_ms))

        where_sql = " AND ".join(where_parts)
        if use_cues:
            rows = conn.execute(
                f"""
                SELECT seq, start_ms, end_ms, text
                FROM transcript_cues
                WHERE {where_sql}
                ORDER BY seq ASC
                """,
                params,
            ).fetchall()
        else:
            rows = conn.execute(
                f"""
                SELECT seq, start_ms, end_ms, cue_start_seq, cue_end_seq, text
                FROM transcript_segments
                WHERE {where_sql}
                ORDER BY seq ASC
                """,
                params,
            ).fetchall()

        items: list[dict[str, Any]] = []
        text_parts: list[str] = []
        total_chars = 0
        truncated = False
        next_cursor_seq: int | None = None

        for row in rows:
            item_text = str(row["text"])
            projected = total_chars + (1 if text_parts else 0) + len(item_text)
            if total_chars > 0 and projected > effective_max_chars:
                truncated = True
                next_cursor_seq = int(row["seq"])
                break

            row_start_ms = int(row["start_ms"])
            row_end_ms = int(row["end_ms"])
            text_parts.append(item_text)
            total_chars = projected

            if fmt != "text":
                entry: dict[str, Any] = {
                    "seq": int(row["seq"]),
                    "start_ms": row_start_ms,
                    "end_ms": row_end_ms,
                    "start_timestamp": format_timestamp_ms(row_start_ms),
                    "end_timestamp": format_timestamp_ms(row_end_ms),
                    "text": item_text,
                    "citation_url": build_citation_url(video_id, row_start_ms),
                }
                if not use_cues:
                    entry["cue_start_seq"] = int(row["cue_start_seq"])
                    entry["cue_end_seq"] = int(row["cue_end_seq"])
                items.append(entry)

        return {
            "video_id": str(video_row["video_id"]),
            "channel_id": str(video_row["channel_id"]),
            "channel_title": str(video_row["channel_title"]),
            "video_title": str(video_row["title"]),
            "upload_date": (
                str(video_row["upload_date"]) if video_row["upload_date"] is not None else None
            ),
            "duration_seconds": video_row["duration_seconds"],
            "webpage_url": str(video_row["webpage_url"]),
            "language": str(selected_track["language"]),
            "source_kind": str(selected_track["source_kind"]),
            "source_format": str(selected_track["source_format"]),
            "subtitle_relative_path": selected_track["source_relative_path"],
            "available_languages": [str(t["language"]) for t in track_rows],
            "format": fmt,
            "cursor_seq": effective_cursor,
            "next_cursor_seq": next_cursor_seq,
            "truncated": truncated,
            "total_chars": total_chars,
            "item_count": len(text_parts),
            "items": items,
            "text": "\n".join(text_parts) if fmt == "text" else None,
        }

    def list_channels(
        self,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], bool]:
        """List indexed channels with video and transcript coverage counts."""
        effective_limit = max(1, min(int(limit), 200))
        effective_offset = max(0, int(offset))

        where_sql = ""
        params: list[Any] = []
        if query and query.strip():
            needle = query.strip()
            where_sql = (
                "WHERE ("
                "INSTR(lower(c.channel_title), lower(?)) > 0 "
                "OR INSTR(lower(COALESCE(c.channel_handle, '')), lower(?)) > 0 "
                "OR INSTR(lower(c.channel_id), lower(?)) > 0"
                ")"
            )
            params.extend([needle, needle, needle])

        conn = self._get_conn()
        rows = conn.execute(
            f"""
            SELECT
                c.channel_id,
                c.channel_handle,
                c.channel_title,
                c.folder_relative_path,
                c.app_channel_id,
                c.updated_at,
                COUNT(v.video_id) AS video_count,
                COALESCE(SUM(CASE WHEN v.has_transcript = 1 THEN 1 ELSE 0 END), 0)
                    AS videos_with_transcript,
                (
                    SELECT COUNT(*)
                    FROM transcript_tracks tt
                    JOIN videos vv ON vv.video_id = tt.video_id
                    WHERE vv.channel_id = c.channel_id
                ) AS track_count,
                MAX(v.upload_date) AS latest_upload_date
            FROM channels c
            LEFT JOIN videos v ON v.channel_id = c.channel_id
            {where_sql}
            GROUP BY c.channel_id
            ORDER BY c.channel_title COLLATE NOCASE ASC, c.channel_id ASC
            LIMIT ? OFFSET ?
            """,
            [*params, effective_limit + 1, effective_offset],
        ).fetchall()

        has_more = len(rows) > effective_limit
        items = [
            {
                "channel_id": str(r["channel_id"]),
                "channel_handle": r["channel_handle"],
                "channel_title": str(r["channel_title"]),
                "folder_relative_path": r["folder_relative_path"],
                "app_channel_id": r["app_channel_id"],
                "video_count": int(r["video_count"]),
                "videos_with_transcript": int(r["videos_with_transcript"]),
                "track_count": int(r["track_count"]),
                "latest_upload_date": r["latest_upload_date"],
                "updated_at": str(r["updated_at"]),
            }
            for r in rows[:effective_limit]
        ]
        return (items, has_more)

    def list_videos(
        self,
        channel_id: str | None = None,
        title_query: str | None = None,
        language: str | None = None,
        has_transcript: bool | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], bool]:
        """List indexed videos with optional metadata and transcript filters."""
        effective_limit = max(1, min(int(limit), 200))
        effective_offset = max(0, int(offset))

        where_parts: list[str] = []
        params: list[Any] = []
        if channel_id:
            where_parts.append("v.channel_id = ?")
            params.append(channel_id)
        if title_query and title_query.strip():
            where_parts.append("INSTR(lower(v.title), lower(?)) > 0")
            params.append(title_query.strip())
        if language:
            where_parts.append(
                "EXISTS ("
                "SELECT 1 FROM transcript_tracks tt "
                "WHERE tt.video_id = v.video_id AND tt.language = ?"
                ")"
            )
            params.append(_normalize_lang(language))
        if has_transcript is not None:
            where_parts.append("v.has_transcript = ?")
            params.append(1 if has_transcript else 0)
        if date_from:
            where_parts.append("v.upload_date IS NOT NULL AND v.upload_date >= ?")
            params.append(date_from)
        if date_to:
            where_parts.append("v.upload_date IS NOT NULL AND v.upload_date <= ?")
            params.append(date_to)

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        conn = self._get_conn()
        rows = conn.execute(
            f"""
            SELECT
                v.video_id,
                v.channel_id,
                c.channel_title,
                v.title,
                v.upload_date,
                v.duration_seconds,
                v.webpage_url,
                v.folder_relative_path,
                v.primary_media_relative_path,
                v.info_json_relative_path,
                v.source_state,
                v.has_transcript,
                v.updated_at
            FROM videos v
            JOIN channels c ON c.channel_id = v.channel_id
            {where_sql}
            ORDER BY v.upload_date DESC, v.video_id ASC
            LIMIT ? OFFSET ?
            """,
            [*params, effective_limit + 1, effective_offset],
        ).fetchall()

        has_more = len(rows) > effective_limit
        page_rows = rows[:effective_limit]
        video_ids = [str(r["video_id"]) for r in page_rows]

        tracks_by_video: dict[str, list[dict[str, Any]]] = {vid: [] for vid in video_ids}
        if video_ids:
            placeholders = ",".join("?" for _ in video_ids)
            track_rows = conn.execute(
                f"""
                SELECT
                    video_id,
                    language,
                    source_kind,
                    source_format,
                    source_relative_path,
                    segment_count,
                    char_count
                FROM transcript_tracks
                WHERE video_id IN ({placeholders})
                ORDER BY language ASC
                """,
                video_ids,
            ).fetchall()
            for tr in track_rows:
                tracks_by_video[str(tr["video_id"])].append(
                    {
                        "language": str(tr["language"]),
                        "source_kind": str(tr["source_kind"]),
                        "source_format": str(tr["source_format"]),
                        "subtitle_relative_path": tr["source_relative_path"],
                        "segment_count": int(tr["segment_count"]),
                        "char_count": int(tr["char_count"]),
                    }
                )

        items = [
            {
                "video_id": str(r["video_id"]),
                "channel_id": str(r["channel_id"]),
                "channel_title": str(r["channel_title"]),
                "title": str(r["title"]),
                "upload_date": str(r["upload_date"]) if r["upload_date"] is not None else None,
                "duration_seconds": r["duration_seconds"],
                "webpage_url": str(r["webpage_url"]),
                "folder_relative_path": str(r["folder_relative_path"]),
                "primary_media_relative_path": r["primary_media_relative_path"],
                "info_json_relative_path": r["info_json_relative_path"],
                "source_state": r["source_state"],
                "has_transcript": bool(r["has_transcript"]),
                "languages": [t["language"] for t in tracks_by_video[str(r["video_id"])]],
                "tracks": tracks_by_video[str(r["video_id"])],
                "updated_at": str(r["updated_at"]),
            }
            for r in page_rows
        ]
        return (items, has_more)

    def get_stats(self) -> IndexStats:
        """Return typed ``IndexStats`` without exposing host filesystem paths."""
        if not self.db_path.exists():
            return IndexStats(
                schema_version=SCHEMA_VERSION,
                parser_version=PARSER_VERSION,
                db_ready=False,
                db_size_bytes=0,
            )

        db_size_bytes = self.db_path.stat().st_size
        try:
            conn = self._get_conn()
            meta_rows = conn.execute("SELECT key, value FROM schema_meta").fetchall()
        except sqlite3.OperationalError:
            return IndexStats(
                schema_version=SCHEMA_VERSION,
                parser_version=PARSER_VERSION,
                db_ready=False,
                db_size_bytes=db_size_bytes,
            )

        meta = {str(r["key"]): str(r["value"]) for r in meta_rows}
        schema_version = meta.get("schema_version", SCHEMA_VERSION)
        parser_version = int(meta.get("parser_version", str(PARSER_VERSION)))
        tokenizer = meta.get("tokenizer", FTS_TOKENIZER)

        channel_count = int(conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0])
        video_counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN has_transcript = 1 THEN 1 ELSE 0 END), 0) AS with_tx
            FROM videos
            """
        ).fetchone()
        video_count = int(video_counts["total"])
        videos_with_transcript = int(video_counts["with_tx"])
        videos_without_transcript = max(0, video_count - videos_with_transcript)

        track_count = int(conn.execute("SELECT COUNT(*) FROM transcript_tracks").fetchone()[0])
        cue_count = int(conn.execute("SELECT COUNT(*) FROM transcript_cues").fetchone()[0])
        segment_count = int(conn.execute("SELECT COUNT(*) FROM transcript_segments").fetchone()[0])
        failed_count = int(
            conn.execute("SELECT COUNT(*) FROM transcription_failures").fetchone()[0]
        )

        kind_rows = conn.execute(
            """
            SELECT source_kind, COUNT(*) AS cnt
            FROM transcript_tracks
            GROUP BY source_kind
            ORDER BY cnt DESC, source_kind ASC
            """
        ).fetchall()
        tracks_by_source_kind = {str(r["source_kind"]): int(r["cnt"]) for r in kind_rows}

        lang_rows = conn.execute(
            """
            SELECT language, COUNT(*) AS cnt
            FROM transcript_tracks
            GROUP BY language
            ORDER BY cnt DESC, language ASC
            """
        ).fetchall()
        tracks_by_language = {str(r["language"]): int(r["cnt"]) for r in lang_rows}

        run_row = conn.execute(
            "SELECT * FROM index_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        latest_run = _row_to_run_summary(run_row) if run_row is not None else None

        return IndexStats(
            schema_version=schema_version,
            parser_version=parser_version,
            tokenizer=tokenizer,
            db_ready=True,
            db_size_bytes=db_size_bytes,
            channel_count=channel_count,
            video_count=video_count,
            videos_with_transcript=videos_with_transcript,
            videos_without_transcript=videos_without_transcript,
            track_count=track_count,
            cue_count=cue_count,
            segment_count=segment_count,
            failed_transcription_count=failed_count,
            tracks_by_source_kind=tracks_by_source_kind,
            tracks_by_language=tracks_by_language,
            latest_run=latest_run,
        )

    def get_status(self) -> dict[str, Any]:
        """Return a JSON-ready status dictionary without host absolute paths."""
        return self.get_stats().to_dict()


__all__ = [
    "FTS_TOKENIZER",
    "TranscriptStore",
    "build_safe_fts_query",
    "sanitize_error_text",
]
