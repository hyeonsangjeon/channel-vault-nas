"""Incremental transcript indexer with optional local STT fallback and scoped pruning."""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cvn_transcript_mcp import PARSER_VERSION
from cvn_transcript_mcp.config import AddonConfig
from cvn_transcript_mcp.models import (
    SOURCE_KIND_AUTO,
    SOURCE_KIND_GENERATED_STT,
    SOURCE_KIND_MANUAL,
    SOURCE_KIND_UNKNOWN,
    Cue,
    DiscoveredVideo,
    IndexRunSummary,
)
from cvn_transcript_mcp.scanner import (
    SOURCE_KIND_PRECEDENCE,
    discover_archive,
    select_canonical_subtitles,
)
from cvn_transcript_mcp.store import TranscriptStore, sanitize_error_text
from cvn_transcript_mcp.subtitles import (
    coalesce_cues,
    content_sha256,
    parse_subtitle_file,
    write_sidecar_atomic,
)
from cvn_transcript_mcp.transcribers import (
    Transcriber,
    TranscribeRequest,
    TranscriberError,
    create_transcriber,
)

_NON_STT_SOURCE_KINDS: set[str] = {
    SOURCE_KIND_MANUAL,
    SOURCE_KIND_AUTO,
    SOURCE_KIND_UNKNOWN,
}
_MAX_ERROR_SAMPLES = 20
_SAFE_LANGUAGE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _safe_within_root(target: Path, resolved_root: Path) -> bool:
    try:
        target.resolve(strict=False).relative_to(resolved_root)
        return True
    except (OSError, ValueError):
        return False


def _configured_root_strings(config: AddonConfig) -> tuple[str, ...]:
    raw_paths: list[Path] = [config.download_dir, config.metadata_dir, config.db_path]
    if config.app_db_path is not None:
        raw_paths.append(config.app_db_path)
    if config.generated_subtitles_dir is not None:
        raw_paths.append(config.generated_subtitles_dir)

    candidates: set[str] = set()
    for path in raw_paths:
        raw_str = str(path)
        if len(raw_str) > 1:
            candidates.add(raw_str)
        try:
            resolved_str = str(path.expanduser().resolve(strict=False))
            if len(resolved_str) > 1:
                candidates.add(resolved_str)
        except OSError:
            pass
    return tuple(sorted(candidates, key=len, reverse=True))


def _redact_error(message: str, config: AddonConfig) -> str:
    cleaned = str(message)
    for prefix in _configured_root_strings(config):
        if prefix in cleaned:
            cleaned = cleaned.replace(prefix, "<redacted-path>")
    return sanitize_error_text(cleaned)


def _normalize_cues(raw_cues: tuple[Cue, ...] | list[Cue]) -> list[Cue]:
    normalized: list[Cue] = []
    for cue in raw_cues:
        text = " ".join(cue.text.split()).strip()
        if not text:
            continue
        start_ms = max(0, int(cue.start_ms))
        end_ms = max(start_ms, int(cue.end_ms))
        normalized.append(Cue(seq=len(normalized), start_ms=start_ms, end_ms=end_ms, text=text))
    return normalized


def _get_existing_languages(store: TranscriptStore | None, video_id: str) -> set[str]:
    if store is None:
        return set()
    try:
        return store.get_video_languages(video_id)
    except sqlite3.OperationalError:
        return set()


def _count_missing_videos_readonly(
    store: TranscriptStore | None,
    present_video_ids: set[str],
) -> int:
    if store is None:
        return 0
    missing = 0
    offset = 0
    page_size = 200
    try:
        while True:
            items, has_more = store.list_videos(limit=page_size, offset=offset)
            for item in items:
                if str(item["video_id"]) not in present_video_ids:
                    missing += 1
            if not has_more:
                break
            offset += page_size
    except sqlite3.OperationalError:
        return 0
    return missing


def _count_prunable_tracks_readonly(
    store: TranscriptStore | None,
    video_id: str,
    keep_languages: set[str],
) -> int:
    if store is None:
        return 0
    existing_langs = _get_existing_languages(store, video_id)
    prunable = 0
    for lang in existing_langs:
        if lang in keep_languages:
            continue
        try:
            sig = store.get_track_signature(video_id, lang)
        except sqlite3.OperationalError:
            continue
        if sig is not None and sig["source_kind"] in _NON_STT_SOURCE_KINDS:
            prunable += 1
    return prunable


def _is_dir_writable(target_dir: Path) -> bool:
    probe = target_dir
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not probe.is_dir():
        return False
    return os.access(probe, os.W_OK)


def _check_sidecar_target_writable(config: AddonConfig, video: DiscoveredVideo) -> bool:
    if config.write_sidecar not in {"vtt", "srt"} or video.primary_media_path is None:
        return True
    if config.generated_subtitles_dir is not None:
        target_root = config.generated_subtitles_dir.expanduser().resolve()
        target_dir = target_root / video.folder_relative_path
        if not _safe_within_root(target_dir, target_root):
            return False
        return _is_dir_writable(target_dir)
    return _is_dir_writable(video.primary_media_path.parent)


def _persist_generated_sidecar(
    config: AddonConfig,
    video: DiscoveredVideo,
    language: str,
    cues: list[Cue],
) -> tuple[str | None, int | None, int | None, str]:
    """Write an optional atomic sidecar for generated STT cues and return track metadata."""
    if not isinstance(language, str) or not _SAFE_LANGUAGE_RE.fullmatch(language):
        raise TranscriberError(f"Invalid transcript language tag: {language!r}")

    if config.write_sidecar not in {"vtt", "srt"} or video.primary_media_path is None:
        return (None, None, None, "stt")

    ext = config.write_sidecar
    filename = f"{video.primary_media_path.stem}.{language}.whisper.{ext}"

    if config.generated_subtitles_dir is not None:
        target_root = config.generated_subtitles_dir.expanduser().resolve()
        target_path = target_root / video.folder_relative_path / filename
    else:
        target_root = config.download_dir.expanduser().resolve()
        target_path = video.primary_media_path.parent / filename

    if not _safe_within_root(target_path, target_root):
        raise TranscriberError(
            f"Refusing to write generated sidecar outside configured root for {video.video_id}."
        )

    written = write_sidecar_atomic(target_path, cues, ext, overwrite=False)
    if not written:
        return (None, None, None, "stt")

    st = target_path.stat()
    rel_path = target_path.resolve().relative_to(target_root).as_posix()
    return (rel_path, st.st_mtime_ns, st.st_size, ext)


def run_index(
    config: AddonConfig,
    *,
    transcriber: Transcriber | None = None,
    channel_id: str | None = None,
    video_id: str | None = None,
    limit: int | None = None,
    retry_failed: bool = False,
    dry_run: bool = False,
    rebuild: bool = False,
) -> IndexRunSummary:
    """Scan NAS archive folders, index subtitles into SQLite FTS5, and optionally transcribe."""
    if limit is not None and limit < 0:
        raise ValueError("limit must be >= 0 when provided")

    started_at = _utc_now_iso()
    t0 = time.monotonic()

    active_transcriber = transcriber if transcriber is not None else create_transcriber(config)
    effective_model = config.transcribe_model or active_transcriber.default_model
    transcription_enabled = active_transcriber.name != "none"
    transcriber_available = False
    transcriber_detail = ""
    if transcription_enabled:
        transcriber_available, transcriber_detail = active_transcriber.check_available()

    targeted = bool(channel_id or video_id or limit is not None)
    if dry_run:
        mode = "dry_run"
    elif rebuild:
        mode = "rebuild"
    elif targeted:
        mode = "targeted"
    else:
        mode = "incremental"

    discovered = discover_archive(
        config.download_dir,
        app_db_path=config.app_db_path,
        generated_subtitles_dir=config.generated_subtitles_dir,
        channel_id=channel_id,
        video_id=video_id,
    )

    if limit is not None and not transcription_enabled:
        videos_to_process = discovered[:limit]
    else:
        videos_to_process = discovered

    store: TranscriptStore | None = None
    run_id = 0

    videos_scanned = 0
    tracks_indexed = 0
    tracks_skipped_unchanged = 0
    tracks_transcribed = 0
    tracks_pruned = 0
    videos_pruned = 0
    transcription_skipped = 0
    errors_count = 0
    error_samples: list[str] = []
    transcription_attempts = 0
    present_video_ids: set[str] = set()

    def _record_error(message: str) -> None:
        nonlocal errors_count
        errors_count += 1
        if len(error_samples) < _MAX_ERROR_SAMPLES:
            error_samples.append(_redact_error(message, config))

    try:
        if dry_run:
            if config.db_path.is_file() and not rebuild:
                candidate_store = TranscriptStore(
                    config.db_path,
                    read_only=True,
                    journal_mode=config.journal_mode,
                )
                try:
                    # Probe readability without creating or modifying anything.
                    if candidate_store.get_stats().db_ready:
                        store = candidate_store
                    else:
                        candidate_store.close()
                except sqlite3.Error:
                    candidate_store.close()
        else:
            store = TranscriptStore(
                config.db_path,
                read_only=False,
                journal_mode=config.journal_mode,
            )
            store.initialize(rebuild=rebuild)
            run_id = store.start_run(mode=mode)

        for video in videos_to_process:
            videos_scanned += 1
            present_video_ids.add(video.video_id)

            if not dry_run:
                assert store is not None
                store.upsert_video(video)

            winners = select_canonical_subtitles(video.subtitles)
            disk_languages: set[str] = set()

            for lang, candidate in sorted(winners.items()):
                existing_sig: dict[str, Any] | None = None
                if store is not None and not rebuild:
                    try:
                        existing_sig = store.get_track_signature(video.video_id, lang)
                    except sqlite3.OperationalError:
                        existing_sig = None

                # Preserve higher-precedence DB-only generated_stt track over lower-precedence
                # auto captions discovered on disk.
                if (
                    existing_sig is not None
                    and existing_sig["source_kind"] == SOURCE_KIND_GENERATED_STT
                    and existing_sig["source_relative_path"] is None
                    and SOURCE_KIND_PRECEDENCE[SOURCE_KIND_GENERATED_STT]
                    < SOURCE_KIND_PRECEDENCE.get(candidate.source_kind, 99)
                ):
                    tracks_skipped_unchanged += 1
                    disk_languages.add(lang)
                    continue

                if (
                    existing_sig is not None
                    and existing_sig["source_relative_path"] == candidate.relative_path
                    and existing_sig["source_mtime_ns"] == candidate.mtime_ns
                    and existing_sig["source_size_bytes"] == candidate.size_bytes
                    and existing_sig["parser_version"] == PARSER_VERSION
                    and existing_sig["source_kind"] == candidate.source_kind
                    and existing_sig["source_format"] == candidate.source_format
                ):
                    tracks_skipped_unchanged += 1
                    disk_languages.add(lang)
                    continue

                try:
                    cues = parse_subtitle_file(
                        candidate.absolute_path,
                        fmt=candidate.source_format,
                    )
                except (OSError, ValueError) as exc:
                    _record_error(f"{video.video_id} ({lang}): failed to parse subtitle: {exc}")
                    continue

                if not cues:
                    continue

                sha = content_sha256(cues)
                if (
                    existing_sig is not None
                    and existing_sig["content_sha256"] == sha
                    and existing_sig["parser_version"] == PARSER_VERSION
                    and existing_sig["source_kind"] == candidate.source_kind
                    and existing_sig["source_relative_path"] == candidate.relative_path
                ):
                    tracks_skipped_unchanged += 1
                    disk_languages.add(lang)
                    continue

                segments = coalesce_cues(cues)
                if not dry_run:
                    assert store is not None
                    store.upsert_track_with_content(
                        video_id=video.video_id,
                        channel_id=video.channel_id,
                        language=lang,
                        source_kind=candidate.source_kind,
                        source_format=candidate.source_format,
                        source_relative_path=candidate.relative_path,
                        source_mtime_ns=candidate.mtime_ns,
                        source_size_bytes=candidate.size_bytes,
                        content_sha256=sha,
                        cues=cues,
                        segments=segments,
                        parser_version=PARSER_VERSION,
                    )
                tracks_indexed += 1
                disk_languages.add(lang)

            if dry_run:
                tracks_pruned += _count_prunable_tracks_readonly(
                    store,
                    video.video_id,
                    disk_languages,
                )
            else:
                assert store is not None
                tracks_pruned += store.prune_tracks_for_video(
                    video.video_id,
                    disk_languages,
                    source_kinds=_NON_STT_SOURCE_KINDS,
                )

            if not transcription_enabled:
                continue

            existing_langs = set(disk_languages)
            existing_langs.update(_get_existing_languages(store, video.video_id))

            if config.transcribe_language:
                target_lang = config.transcribe_language.strip().lower()
                needs_transcription = target_lang not in existing_langs
            else:
                needs_transcription = len(existing_langs) == 0

            if not needs_transcription:
                continue

            if video.primary_media_path is None or not video.primary_media_path.is_file():
                transcription_skipped += 1
                continue

            if (
                config.max_duration_seconds is not None
                and video.duration_seconds is not None
                and video.duration_seconds > config.max_duration_seconds
            ):
                transcription_skipped += 1
                continue

            if limit is not None and transcription_attempts >= limit:
                transcription_skipped += 1
                continue

            try:
                media_stat = video.primary_media_path.stat()
                media_mtime_ns: int | None = media_stat.st_mtime_ns
                media_size_bytes: int | None = media_stat.st_size
            except OSError:
                media_mtime_ns = None
                media_size_bytes = None

            if (
                not retry_failed
                and store is not None
                and not rebuild
                and store.has_failed_transcription(
                    video.video_id,
                    active_transcriber.name,
                    effective_model,
                    media_mtime_ns=media_mtime_ns,
                    media_size_bytes=media_size_bytes,
                )
            ):
                transcription_skipped += 1
                continue

            if not transcriber_available:
                _record_error(
                    f"{video.video_id}: transcriber '{active_transcriber.name}' unavailable: "
                    f"{transcriber_detail}"
                )
                continue

            if dry_run:
                transcription_attempts += 1
                tracks_transcribed += 1
                continue

            if config.write_sidecar in {"vtt", "srt"} and not _check_sidecar_target_writable(
                config, video
            ):
                if config.generated_subtitles_dir is None:
                    _record_error(
                        f"{video.video_id}: cannot write '{config.write_sidecar}' sidecar "
                        "because the target media directory is read-only; pass "
                        "--generated-subtitles-dir or set CVN_GENERATED_SUBTITLES_DIR to a "
                        "writable directory (or use --write-sidecar none)."
                    )
                else:
                    _record_error(
                        f"{video.video_id}: cannot write '{config.write_sidecar}' sidecar "
                        "because the configured CVN_GENERATED_SUBTITLES_DIR is not writable; "
                        "check directory permissions or use --write-sidecar none."
                    )
                continue

            assert store is not None
            transcription_attempts += 1
            try:
                with tempfile.TemporaryDirectory(prefix="cvn-tx-") as tmp_dir:
                    request = TranscribeRequest(
                        media_path=video.primary_media_path,
                        video_id=video.video_id,
                        language=config.transcribe_language,
                        model=effective_model,
                        timeout_seconds=config.transcribe_timeout_seconds,
                        temp_dir=Path(tmp_dir),
                    )
                    result = active_transcriber.transcribe(request)

                cues = _normalize_cues(result.cues)
                if not cues:
                    raise TranscriberError(
                        f"Transcriber '{active_transcriber.name}' returned 0 usable cues."
                    )

                result_lang = (
                    (result.language or config.transcribe_language or "und").strip().lower()
                    or "und"
                )
                segments = coalesce_cues(cues)
                sha = content_sha256(cues)

                (
                    source_rel_path,
                    source_mtime_ns,
                    source_size_bytes,
                    source_fmt,
                ) = _persist_generated_sidecar(config, video, result_lang, cues)

                store.upsert_track_with_content(
                    video_id=video.video_id,
                    channel_id=video.channel_id,
                    language=result_lang,
                    source_kind=SOURCE_KIND_GENERATED_STT,
                    source_format=source_fmt,
                    source_relative_path=source_rel_path,
                    source_mtime_ns=source_mtime_ns,
                    source_size_bytes=source_size_bytes,
                    content_sha256=sha,
                    cues=cues,
                    segments=segments,
                    parser_version=PARSER_VERSION,
                    transcriber_backend=result.backend or active_transcriber.name,
                    transcriber_model=result.model_name or effective_model,
                )
                store.clear_transcription_failure(
                    video.video_id,
                    backend=active_transcriber.name,
                    model_name=effective_model,
                )
                tracks_transcribed += 1
            except (TranscriberError, Exception) as exc:
                safe_error = _redact_error(str(exc), config)
                store.record_transcription_failure(
                    video.video_id,
                    active_transcriber.name,
                    effective_model,
                    safe_error,
                    media_mtime_ns=media_mtime_ns,
                    media_size_bytes=media_size_bytes,
                )
                _record_error(f"{video.video_id}: transcription failed: {safe_error}")

        if not targeted:
            if dry_run:
                videos_pruned = _count_missing_videos_readonly(store, present_video_ids)
            else:
                assert store is not None
                videos_pruned = store.prune_missing_videos(present_video_ids)

        if dry_run:
            duration_ms = max(0, int((time.monotonic() - t0) * 1000))
            return IndexRunSummary(
                run_id=0,
                mode="dry_run",
                status="completed",
                started_at=started_at,
                finished_at=_utc_now_iso(),
                duration_ms=duration_ms,
                videos_scanned=videos_scanned,
                tracks_indexed=tracks_indexed,
                tracks_skipped_unchanged=tracks_skipped_unchanged,
                tracks_transcribed=tracks_transcribed,
                tracks_pruned=tracks_pruned,
                videos_pruned=videos_pruned,
                transcription_skipped=transcription_skipped,
                errors_count=errors_count,
                error_samples=tuple(error_samples),
                notes="dry-run: no database or disk mutations performed",
            )

        assert store is not None
        final_status = "completed_with_errors" if errors_count > 0 else "completed"
        return store.finish_run(
            run_id,
            status=final_status,
            videos_scanned=videos_scanned,
            tracks_indexed=tracks_indexed,
            tracks_skipped_unchanged=tracks_skipped_unchanged,
            tracks_transcribed=tracks_transcribed,
            tracks_pruned=tracks_pruned,
            videos_pruned=videos_pruned,
            transcription_skipped=transcription_skipped,
            errors_count=errors_count,
            error_samples=error_samples,
        )
    except BaseException as exc:
        if not dry_run and store is not None and run_id > 0:
            safe_exc = _redact_error(str(exc), config)
            _record_error(f"Fatal indexing error: {safe_exc}")
            try:
                store.finish_run(
                    run_id,
                    status="failed",
                    videos_scanned=videos_scanned,
                    tracks_indexed=tracks_indexed,
                    tracks_skipped_unchanged=tracks_skipped_unchanged,
                    tracks_transcribed=tracks_transcribed,
                    tracks_pruned=tracks_pruned,
                    videos_pruned=videos_pruned,
                    transcription_skipped=transcription_skipped,
                    errors_count=errors_count,
                    error_samples=error_samples,
                    notes=safe_exc,
                )
            except sqlite3.Error:
                pass
        raise
    finally:
        if store is not None:
            if dry_run:
                store.close()
            else:
                store.checkpoint_and_close()


__all__ = ["run_index"]
