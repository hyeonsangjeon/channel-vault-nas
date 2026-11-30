"""Disk-first NAS archive discovery with symlink guards and optional app.db enrichment."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cvn_transcript_mcp.models import (
    SOURCE_KIND_AUTO,
    SOURCE_KIND_GENERATED_STT,
    SOURCE_KIND_MANUAL,
    SOURCE_KIND_UNKNOWN,
    DiscoveredVideo,
    SubtitleCandidate,
)

INFO_JSON_NAME = "video.info.json"
EXCLUDED_DIR_NAMES = frozenset({".channel-vault-quarantine", ".incomplete"})

VIDEO_MEDIA_EXTENSIONS = frozenset({".mp4", ".mkv", ".webm", ".mov", ".m4v"})
AUDIO_MEDIA_EXTENSIONS = frozenset({".m4a", ".mp3", ".opus"})
MEDIA_EXTENSIONS = VIDEO_MEDIA_EXTENSIONS | AUDIO_MEDIA_EXTENSIONS
SUBTITLE_EXTENSIONS = frozenset({".vtt", ".srt"})

SOURCE_KIND_PRECEDENCE: dict[str, int] = {
    SOURCE_KIND_MANUAL: 0,
    SOURCE_KIND_UNKNOWN: 1,
    SOURCE_KIND_GENERATED_STT: 2,
    SOURCE_KIND_AUTO: 3,
}
FORMAT_PRECEDENCE: dict[str, int] = {
    "vtt": 0,
    "srt": 1,
}

# Matches Channel Vault's archive_paths.py folder anchor contracts:
#   video:   <YYYY-MM-DD|undated> - <title> [<video_id>]
#   channel: <handle_or_title> [<channel_id>]
_VIDEO_FOLDER_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2}|undated)\s+-\s+(?P<title>.+?)\s+\[(?P<video_id>[^\[\]]+)\]$"
)
_CHANNEL_FOLDER_RE = re.compile(r"^(?P<label>.+?)\s+\[(?P<channel_id>[^\[\]]+)\]$")
_LANG_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}$")
_COMPACT_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class _AppChannelRecord:
    app_channel_id: int
    external_id: str
    handle: str | None
    title: str | None


@dataclass(frozen=True)
class _AppVideoRecord:
    app_video_id: int
    app_channel_id: int | None
    external_id: str
    channel_external_id: str | None
    source_state: str | None
    duration_seconds: int | None


@dataclass(frozen=True)
class _AppDbLookup:
    channels_by_ext_id: dict[str, _AppChannelRecord]
    channels_by_app_id: dict[int, _AppChannelRecord]
    videos_by_ext_id: dict[str, _AppVideoRecord]


def _is_within_root(path: Path, resolved_root: Path) -> bool:
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(resolved_root):
            return False
        rel = resolved.relative_to(resolved_root)
    except (OSError, ValueError):
        return False
    return not any(_is_excluded_name(part) for part in rel.parts)


def _is_excluded_name(name: str) -> bool:
    return name.startswith(".") or name in EXCLUDED_DIR_NAMES


def _normalize_upload_date(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped or stripped.lower() == "undated":
        return None
    if _ISO_DATE_RE.match(stripped):
        return stripped
    match = _COMPACT_DATE_RE.match(stripped)
    if match is not None:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


def _coerce_duration_seconds(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        if raw >= 0:
            return int(round(raw))
    return None


def _read_info_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(
            f"[cvn-transcript-mcp] Warning: failed to parse {path.name} "
            f"in {path.parent.name}: {exc}",
            file=sys.stderr,
        )
        return None
    if not isinstance(raw, dict):
        print(
            "[cvn-transcript-mcp] Warning: ignoring non-object JSON in "
            f"{path.parent.name}/{path.name}",
            file=sys.stderr,
        )
        return None
    return raw


def _parse_subtitle_filename(
    filename: str,
    *,
    manual_langs: set[str],
    auto_langs: set[str],
    from_generated_dir: bool = False,
) -> tuple[str, str, str]:
    """Extract ``(language, source_kind, source_format)`` from a subtitle filename."""
    path = Path(filename)
    source_format = path.suffix.lower().lstrip(".")
    parts = path.stem.split(".")

    marker: str | None = None
    if len(parts) >= 2:
        tail = parts[-1].strip().lower()
        if tail in {"whisper", "auto"}:
            marker = tail
            parts = parts[:-1]

    language = "und"
    if len(parts) >= 2 and _LANG_TAG_RE.match(parts[-1].strip()):
        language = parts[-1].strip().lower()
    elif marker is not None and len(parts) == 1 and _LANG_TAG_RE.match(parts[0].strip()):
        language = parts[0].strip().lower()

    if marker == "whisper":
        source_kind = SOURCE_KIND_GENERATED_STT
    elif marker == "auto":
        source_kind = SOURCE_KIND_AUTO
    elif from_generated_dir:
        source_kind = SOURCE_KIND_GENERATED_STT
    elif language != "und" and language in manual_langs:
        source_kind = SOURCE_KIND_MANUAL
    elif language != "und" and language in auto_langs:
        source_kind = SOURCE_KIND_AUTO
    else:
        source_kind = SOURCE_KIND_UNKNOWN

    return (language, source_kind, source_format)


def _candidate_sort_key(candidate: SubtitleCandidate) -> tuple[int, int, str, str]:
    return (
        SOURCE_KIND_PRECEDENCE.get(candidate.source_kind, 99),
        FORMAT_PRECEDENCE.get(candidate.source_format.lower(), 99),
        candidate.relative_path or "",
        str(candidate.absolute_path),
    )


def select_canonical_subtitles(
    candidates: Sequence[SubtitleCandidate],
) -> dict[str, SubtitleCandidate]:
    """Pick one deterministic canonical subtitle candidate per normalized language.

    Precedence: ``manual > unknown > generated_stt > auto``, tie-breaking ``vtt > srt``.
    """
    winners: dict[str, SubtitleCandidate] = {}
    for candidate in candidates:
        lang = candidate.language.strip().lower()
        current = winners.get(lang)
        if current is None or _candidate_sort_key(candidate) < _candidate_sort_key(current):
            winners[lang] = candidate
    return winners


def _load_app_db_lookup(app_db_path: Path | None) -> _AppDbLookup:
    empty = _AppDbLookup(
        channels_by_ext_id={},
        channels_by_app_id={},
        videos_by_ext_id={},
    )
    if app_db_path is None:
        return empty

    candidate = Path(app_db_path).expanduser()
    if not candidate.is_file():
        return empty

    conn: sqlite3.Connection | None = None
    try:
        uri = f"{candidate.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA busy_timeout = 1000;")

        channels_by_ext_id: dict[str, _AppChannelRecord] = {}
        channels_by_app_id: dict[int, _AppChannelRecord] = {}
        videos_by_ext_id: dict[str, _AppVideoRecord] = {}

        ch_cols = {
            str(r["name"]) for r in conn.execute("PRAGMA table_info(channels)").fetchall()
        }
        if {"id", "external_id"}.issubset(ch_cols):
            select_ch = ["id", "external_id"]
            select_ch.append("handle" if "handle" in ch_cols else "NULL AS handle")
            select_ch.append("title" if "title" in ch_cols else "NULL AS title")
            for row in conn.execute(
                f"SELECT {', '.join(select_ch)} FROM channels WHERE external_id IS NOT NULL"
            ).fetchall():
                ext_id = str(row["external_id"]).strip()
                if not ext_id:
                    continue
                rec = _AppChannelRecord(
                    app_channel_id=int(row["id"]),
                    external_id=ext_id,
                    handle=str(row["handle"]) if row["handle"] is not None else None,
                    title=str(row["title"]) if row["title"] is not None else None,
                )
                channels_by_ext_id[ext_id] = rec
                channels_by_app_id[rec.app_channel_id] = rec

        vid_cols = {
            str(r["name"]) for r in conn.execute("PRAGMA table_info(videos)").fetchall()
        }
        if {"id", "external_id"}.issubset(vid_cols):
            select_v = ["id", "external_id"]
            select_v.append("channel_id" if "channel_id" in vid_cols else "NULL AS channel_id")
            select_v.append(
                "source_state" if "source_state" in vid_cols else "NULL AS source_state"
            )
            select_v.append(
                "duration_seconds"
                if "duration_seconds" in vid_cols
                else "NULL AS duration_seconds"
            )
            for row in conn.execute(
                f"SELECT {', '.join(select_v)} FROM videos WHERE external_id IS NOT NULL"
            ).fetchall():
                ext_id = str(row["external_id"]).strip()
                if not ext_id:
                    continue
                app_ch_id = int(row["channel_id"]) if row["channel_id"] is not None else None
                ch_rec = channels_by_app_id.get(app_ch_id) if app_ch_id is not None else None
                videos_by_ext_id[ext_id] = _AppVideoRecord(
                    app_video_id=int(row["id"]),
                    app_channel_id=app_ch_id,
                    external_id=ext_id,
                    channel_external_id=ch_rec.external_id if ch_rec is not None else None,
                    source_state=(
                        str(row["source_state"]) if row["source_state"] is not None else None
                    ),
                    duration_seconds=_coerce_duration_seconds(row["duration_seconds"]),
                )

        return _AppDbLookup(
            channels_by_ext_id=channels_by_ext_id,
            channels_by_app_id=channels_by_app_id,
            videos_by_ext_id=videos_by_ext_id,
        )
    except (sqlite3.Error, OSError) as exc:
        print(
            f"[cvn-transcript-mcp] Warning: could not read app.db for enrichment ({exc}); "
            "continuing with disk metadata only.",
            file=sys.stderr,
        )
        return empty
    finally:
        if conn is not None:
            conn.close()


def _extract_channel_folder_info(
    rel_parts: tuple[str, ...],
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return ``(channel_folder_rel, channel_id, channel_handle, channel_label)``."""
    channel_folder_name: str | None = None
    channel_folder_rel: str | None = None

    if len(rel_parts) >= 3 and rel_parts[0] == "channels":
        channel_folder_name = rel_parts[1]
        channel_folder_rel = f"channels/{channel_folder_name}"
    elif len(rel_parts) >= 2 and rel_parts[0] != "channels":
        # Support optional <channel_folder>/<video_folder> outside channels/
        parent_name = rel_parts[0]
        if _CHANNEL_FOLDER_RE.match(parent_name) is not None:
            channel_folder_name = parent_name
            channel_folder_rel = parent_name

    if channel_folder_name is None:
        return (None, None, None, None)

    match = _CHANNEL_FOLDER_RE.match(channel_folder_name)
    if match is not None:
        label = match.group("label").strip()
        channel_id = match.group("channel_id").strip() or None
    else:
        label = channel_folder_name.strip()
        channel_id = None

    channel_handle = label if label.startswith("@") else None
    return (channel_folder_rel, channel_id, channel_handle, label or None)


def _select_primary_media(media_files: Sequence[Path]) -> Path | None:
    if not media_files:
        return None

    def _sort_key(path: Path) -> tuple[int, int, int, str]:
        is_video = 0 if path.suffix.lower() in VIDEO_MEDIA_EXTENSIONS else 1
        is_named_video = 0 if path.stem.lower() == "video" else 1
        try:
            neg_size = -path.stat().st_size
        except OSError:
            neg_size = 0
        return (is_video, is_named_video, neg_size, path.name)

    return min(media_files, key=_sort_key)


def _is_video_folder(dirpath: Path, resolved_root: Path) -> bool:
    if dirpath.resolve() == resolved_root:
        return False
    info_candidate = dirpath / INFO_JSON_NAME
    if _is_within_root(info_candidate, resolved_root) and info_candidate.is_file():
        return True
    return _VIDEO_FOLDER_RE.match(dirpath.name) is not None


def _collect_video_dirs(resolved_root: Path) -> list[Path]:
    """Walk ``resolved_root`` once, skipping hidden/quarantined/escaped subtrees."""
    video_dirs: list[Path] = []
    visited_dirs: set[Path] = {resolved_root}

    # Visit channels/ first (canonical layout), then any other top-level folders,
    # without double-scanning.
    stack: list[Path] = []
    try:
        top_children = sorted(resolved_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    channels_entry: Path | None = None
    other_entries: list[Path] = []
    for child in top_children:
        if _is_excluded_name(child.name):
            continue
        if not _is_within_root(child, resolved_root) or not child.is_dir():
            continue
        if child.name == "channels":
            channels_entry = child
        else:
            other_entries.append(child)

    ordered_roots: list[Path] = []
    if channels_entry is not None:
        ordered_roots.append(channels_entry)
    ordered_roots.extend(other_entries)

    # Reverse for LIFO stack so traversal order matches sorted order.
    for entry in reversed(ordered_roots):
        stack.append(entry)

    while stack:
        current = stack.pop()
        resolved_current = current.resolve()
        if resolved_current in visited_dirs:
            continue
        visited_dirs.add(resolved_current)

        if _is_video_folder(current, resolved_root):
            video_dirs.append(current)
            continue

        try:
            children = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            continue

        for child in reversed(children):
            if _is_excluded_name(child.name):
                continue
            if not _is_within_root(child, resolved_root):
                continue
            if child.is_dir():
                stack.append(child)

    return video_dirs


def _scan_video_dir(
    video_dir: Path,
    *,
    resolved_root: Path,
    resolved_gen_root: Path | None,
    app_lookup: _AppDbLookup,
) -> DiscoveredVideo | None:
    resolved_video_dir = video_dir.resolve()
    try:
        folder_rel_path_obj = resolved_video_dir.relative_to(resolved_root)
    except ValueError:
        return None
    folder_relative_path = folder_rel_path_obj.as_posix()

    folder_match = _VIDEO_FOLDER_RE.match(video_dir.name)
    folder_date = (
        _normalize_upload_date(folder_match.group("date")) if folder_match is not None else None
    )
    folder_title = folder_match.group("title").strip() if folder_match is not None else None
    folder_video_id = folder_match.group("video_id").strip() if folder_match is not None else None

    (
        channel_folder_rel,
        folder_channel_id,
        folder_channel_handle,
        folder_channel_label,
    ) = _extract_channel_folder_info(folder_rel_path_obj.parts)

    info_json_path: Path | None = None
    info_json_rel: str | None = None
    media_files: list[Path] = []
    disk_sub_files: list[Path] = []

    try:
        entries = sorted(video_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return None

    for entry in entries:
        if _is_excluded_name(entry.name):
            continue
        if not _is_within_root(entry, resolved_root):
            continue
        if not entry.is_file():
            continue

        lower_name = entry.name.lower()
        suffix = entry.suffix.lower()
        if lower_name == INFO_JSON_NAME:
            info_json_path = entry
            info_json_rel = entry.resolve().relative_to(resolved_root).as_posix()
        elif suffix in MEDIA_EXTENSIONS:
            media_files.append(entry)
        elif suffix in SUBTITLE_EXTENSIONS:
            disk_sub_files.append(entry)

    info = _read_info_json(info_json_path) if info_json_path is not None else None

    info_video_id = (
        str(info.get("id")).strip()
        if info is not None and info.get("id") is not None and str(info.get("id")).strip()
        else None
    )
    video_id = info_video_id or folder_video_id
    if not video_id:
        return None

    app_video = app_lookup.videos_by_ext_id.get(video_id)

    info_channel_id = (
        str(info.get("channel_id")).strip()
        if info is not None
        and info.get("channel_id") is not None
        and str(info.get("channel_id")).strip()
        else None
    )
    info_uploader_id = (
        str(info.get("uploader_id")).strip()
        if info is not None
        and info.get("uploader_id") is not None
        and str(info.get("uploader_id")).strip()
        else None
    )
    channel_id = (
        info_channel_id
        or folder_channel_id
        or (app_video.channel_external_id if app_video is not None else None)
        or info_uploader_id
        or "unknown"
    )

    app_channel = app_lookup.channels_by_ext_id.get(channel_id)
    if app_channel is None and app_video is not None and app_video.app_channel_id is not None:
        app_channel = app_lookup.channels_by_app_id.get(app_video.app_channel_id)

    info_handle = (
        info_uploader_id
        if info_uploader_id is not None and info_uploader_id.startswith("@")
        else None
    )
    channel_handle = (
        info_handle
        or folder_channel_handle
        or (app_channel.handle if app_channel is not None else None)
    )

    info_channel_title: str | None = None
    if info is not None:
        for key in ("channel", "uploader"):
            val = info.get(key)
            if isinstance(val, str) and val.strip():
                info_channel_title = val.strip()
                break
    channel_title = (
        info_channel_title
        or (app_channel.title if app_channel is not None and app_channel.title else None)
        or folder_channel_label
        or channel_id
    )

    info_title = (
        str(info.get("title")).strip()
        if info is not None and info.get("title") is not None and str(info.get("title")).strip()
        else None
    )
    title = info_title or folder_title or video_id

    upload_date = (
        _normalize_upload_date(info.get("upload_date")) if info is not None else None
    ) or folder_date

    duration_seconds = (
        _coerce_duration_seconds(info.get("duration")) if info is not None else None
    )
    if duration_seconds is None and app_video is not None:
        duration_seconds = app_video.duration_seconds

    info_url = (
        str(info.get("webpage_url")).strip()
        if info is not None
        and isinstance(info.get("webpage_url"), str)
        and info["webpage_url"].strip()
        else None
    )
    webpage_url = info_url or f"https://www.youtube.com/watch?v={video_id}"

    manual_langs: set[str] = set()
    auto_langs: set[str] = set()
    if info is not None:
        raw_subs = info.get("subtitles")
        if isinstance(raw_subs, dict):
            manual_langs = {str(k).strip().lower() for k in raw_subs if str(k).strip()}
        raw_auto = info.get("automatic_captions")
        if isinstance(raw_auto, dict):
            auto_langs = {str(k).strip().lower() for k in raw_auto if str(k).strip()}

    primary_media = _select_primary_media(media_files)
    primary_media_rel = (
        primary_media.resolve().relative_to(resolved_root).as_posix()
        if primary_media is not None
        else None
    )

    candidates: list[SubtitleCandidate] = []
    for sub_file in disk_sub_files:
        try:
            st = sub_file.stat()
        except OSError:
            continue
        lang, source_kind, source_format = _parse_subtitle_filename(
            sub_file.name,
            manual_langs=manual_langs,
            auto_langs=auto_langs,
            from_generated_dir=False,
        )
        candidates.append(
            SubtitleCandidate(
                language=lang,
                source_kind=source_kind,
                relative_path=sub_file.resolve().relative_to(resolved_root).as_posix(),
                absolute_path=sub_file.resolve(),
                source_format=source_format,
                mtime_ns=st.st_mtime_ns,
                size_bytes=st.st_size,
            )
        )

    if resolved_gen_root is not None:
        gen_video_dir = resolved_gen_root / folder_rel_path_obj
        if _is_within_root(gen_video_dir, resolved_gen_root) and gen_video_dir.is_dir():
            try:
                gen_entries = sorted(gen_video_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                gen_entries = []
            for entry in gen_entries:
                if _is_excluded_name(entry.name):
                    continue
                if entry.suffix.lower() not in SUBTITLE_EXTENSIONS:
                    continue
                if not _is_within_root(entry, resolved_gen_root) or not entry.is_file():
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                lang, source_kind, source_format = _parse_subtitle_filename(
                    entry.name,
                    manual_langs=manual_langs,
                    auto_langs=auto_langs,
                    from_generated_dir=True,
                )
                candidates.append(
                    SubtitleCandidate(
                        language=lang,
                        source_kind=source_kind,
                        relative_path=entry.resolve().relative_to(resolved_gen_root).as_posix(),
                        absolute_path=entry.resolve(),
                        source_format=source_format,
                        mtime_ns=st.st_mtime_ns,
                        size_bytes=st.st_size,
                    )
                )

    candidates.sort(key=lambda c: (c.language, *_candidate_sort_key(c)))

    app_channel_id = (
        app_channel.app_channel_id
        if app_channel is not None
        else (app_video.app_channel_id if app_video is not None else None)
    )

    return DiscoveredVideo(
        video_id=video_id,
        channel_id=channel_id,
        channel_handle=channel_handle,
        channel_title=channel_title,
        channel_folder_relative_path=channel_folder_rel,
        title=title,
        upload_date=upload_date,
        duration_seconds=duration_seconds,
        webpage_url=webpage_url,
        folder_relative_path=folder_relative_path,
        primary_media_relative_path=primary_media_rel,
        primary_media_path=primary_media.resolve() if primary_media is not None else None,
        info_json_relative_path=info_json_rel,
        subtitles=tuple(candidates),
        app_channel_id=app_channel_id,
        app_video_id=app_video.app_video_id if app_video is not None else None,
        source_state=app_video.source_state if app_video is not None else None,
    )


def discover_archive(
    download_dir: Path,
    *,
    app_db_path: Path | None = None,
    generated_subtitles_dir: Path | None = None,
    channel_id: str | None = None,
    video_id: str | None = None,
) -> list[DiscoveredVideo]:
    """Discover archive videos and subtitles from NAS folders with optional app.db enrichment."""
    resolved_root = Path(download_dir).expanduser().resolve()
    if not resolved_root.is_dir():
        return []

    resolved_gen_root: Path | None = None
    if generated_subtitles_dir is not None:
        gen_candidate = Path(generated_subtitles_dir).expanduser().resolve()
        if gen_candidate.is_dir():
            resolved_gen_root = gen_candidate

    app_lookup = _load_app_db_lookup(app_db_path)
    video_dirs = _collect_video_dirs(resolved_root)

    by_video_id: dict[str, DiscoveredVideo] = {}
    for vdir in video_dirs:
        discovered = _scan_video_dir(
            vdir,
            resolved_root=resolved_root,
            resolved_gen_root=resolved_gen_root,
            app_lookup=app_lookup,
        )
        if discovered is None:
            continue
        if channel_id is not None and discovered.channel_id != channel_id:
            continue
        if video_id is not None and discovered.video_id != video_id:
            continue
        if discovered.video_id not in by_video_id:
            by_video_id[discovered.video_id] = discovered

    results = list(by_video_id.values())
    results.sort(key=lambda v: (v.channel_id, v.upload_date or "", v.video_id))
    return results


__all__ = [
    "AUDIO_MEDIA_EXTENSIONS",
    "EXCLUDED_DIR_NAMES",
    "FORMAT_PRECEDENCE",
    "INFO_JSON_NAME",
    "MEDIA_EXTENSIONS",
    "SOURCE_KIND_PRECEDENCE",
    "SUBTITLE_EXTENSIONS",
    "VIDEO_MEDIA_EXTENSIONS",
    "discover_archive",
    "select_canonical_subtitles",
]
