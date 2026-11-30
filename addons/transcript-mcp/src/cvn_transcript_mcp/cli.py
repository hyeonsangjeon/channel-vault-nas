"""Command-line interface (`cvn-transcript`) for Channel Vault NAS transcript add-on."""

from __future__ import annotations

import argparse
import json
import shutil
import signal
import sqlite3
import sys
import threading
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from cvn_transcript_mcp import __version__
from cvn_transcript_mcp.config import (
    VALID_JOURNAL_MODES,
    VALID_WHISPER_CLI_FLAVORS,
    VALID_WRITE_SIDECARS,
    AddonConfig,
)
from cvn_transcript_mcp.mcp_stdio import StdioMcpServer
from cvn_transcript_mcp.service import (
    VALID_SEARCH_SOURCE_KINDS,
    IndexNotReadyError,
    QueryValidationError,
    TranscriptQueryService,
)
from cvn_transcript_mcp.transcribers import TranscriberError, create_transcriber

TRANSCRIBE_CLI_CHOICES: tuple[str, ...] = (
    "none",
    "auto",
    "mlx",
    "mlx-whisper",
    "faster-whisper",
    "whisper-cli",
)

_SUBCOMMANDS = frozenset({"index", "mcp", "search", "status", "doctor"})

_INDEX_FLAGS = frozenset(
    {
        "--download-dir",
        "--app-db",
        "--no-app-db",
        "--transcribe",
        "--model",
        "--language",
        "--device",
        "--compute-type",
        "--write-sidecar",
        "--generated-subtitles-dir",
        "--journal-mode",
        "--channel",
        "--video",
        "--limit",
        "--max-duration-seconds",
        "--transcribe-timeout-seconds",
        "--whisper-cli-flavor",
        "--whisper-cli-binary",
        "--ffmpeg-binary",
        "--retry-failed",
        "--dry-run",
        "--rebuild",
        "--watch-interval-seconds",
    }
)


class _ShutdownRequested(BaseException):
    """Raised on SIGTERM so indexing finalizes `index_runs` and checkpoints cleanly."""


def _check_sqlite_fts5() -> tuple[bool, str]:
    try:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE _fts5_probe USING fts5(content);")
        finally:
            conn.close()
        return (True, f"SQLite {sqlite3.sqlite_version} with FTS5 enabled.")
    except sqlite3.Error as exc:
        return (False, f"SQLite FTS5 unavailable: {exc}")


def _check_binary_available(binary: str) -> tuple[bool, str]:
    candidate = Path(binary).expanduser()
    if candidate.parent != Path(".") or candidate.is_absolute():
        if candidate.is_file():
            return (True, str(candidate))
        return (False, f"Binary not found: {binary}")
    resolved = shutil.which(binary)
    if resolved:
        return (True, resolved)
    return (False, f"Binary not found on PATH: {binary}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cvn-transcript",
        description=(
            "Channel Vault NAS local-first transcript indexer, search CLI, "
            "and read-only stdio MCP server."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # ------------------------------------------------------------------
    # index
    # ------------------------------------------------------------------
    p_index = subparsers.add_parser(
        "index",
        help="Scan downfolder/, parse subtitles, optionally transcribe, and update transcripts.db.",
    )
    p_index.add_argument("--download-dir", default=None, help="Archive root directory to scan.")
    p_index.add_argument("--metadata-dir", default=None, help="Metadata directory.")
    p_index.add_argument("--db", default=None, help="Path to transcripts.db SQLite index.")
    p_index.add_argument(
        "--app-db",
        default=None,
        help="Optional path to Channel Vault NAS app.db for read-only metadata enrichment.",
    )
    p_index.add_argument(
        "--no-app-db",
        action="store_true",
        help="Disable optional read-only app.db enrichment.",
    )
    p_index.add_argument(
        "--transcribe",
        choices=TRANSCRIBE_CLI_CHOICES,
        default=None,
        help="Local STT backend for videos missing subtitles.",
    )
    p_index.add_argument("--model", default=None, help="Model name or local path for STT backend.")
    p_index.add_argument("--language", default=None, help="Optional language hint for STT backend.")
    p_index.add_argument(
        "--device",
        default=None,
        help="Inference device for faster-whisper (e.g. cpu, cuda, auto).",
    )
    p_index.add_argument(
        "--compute-type",
        default=None,
        help="Compute type for faster-whisper (e.g. int8, float16, float32).",
    )
    p_index.add_argument(
        "--write-sidecar",
        choices=VALID_WRITE_SIDECARS,
        default=None,
        help="Optional sidecar file output for generated transcripts (none|vtt|srt).",
    )
    p_index.add_argument(
        "--generated-subtitles-dir",
        default=None,
        help="Optional output directory for generated sidecars (keeps downfolder read-only).",
    )
    p_index.add_argument(
        "--journal-mode",
        choices=VALID_JOURNAL_MODES,
        default=None,
        help="SQLite journal mode (wal|delete).",
    )
    p_index.add_argument("--channel", default=None, help="Limit scan to a single channel ID.")
    p_index.add_argument("--video", default=None, help="Limit scan to a single video ID.")
    p_index.add_argument("--limit", type=int, default=None, help="Max videos to process.")
    p_index.add_argument(
        "--max-duration-seconds",
        type=int,
        default=None,
        help="Skip transcription for videos longer than this duration.",
    )
    p_index.add_argument(
        "--transcribe-timeout-seconds",
        type=int,
        default=None,
        help="Per-video transcription timeout in seconds.",
    )
    p_index.add_argument(
        "--whisper-cli-flavor",
        choices=VALID_WHISPER_CLI_FLAVORS,
        default=None,
        help="External whisper CLI flavor (openai-whisper|whisper-cpp).",
    )
    p_index.add_argument(
        "--whisper-cli-binary",
        default=None,
        help="Explicit binary path/name for whisper-cli backend.",
    )
    p_index.add_argument("--ffmpeg-binary", default=None, help="Explicit ffmpeg binary path/name.")
    p_index.add_argument(
        "--retry-failed",
        action="store_true",
        help="Retry videos with previously recorded transcription failures.",
    )
    p_index.add_argument(
        "--dry-run",
        action="store_true",
        help="Discover and plan indexing without writing to transcripts.db or disk.",
    )
    p_index.add_argument(
        "--rebuild",
        action="store_true",
        help="Drop and rebuild transcripts.db schema from scratch.",
    )
    p_index.add_argument(
        "--watch-interval-seconds",
        type=int,
        default=None,
        help="Repeat indexing every N seconds when > 0.",
    )
    p_index.add_argument("--json", action="store_true", help="Emit JSON output.")

    # ------------------------------------------------------------------
    # mcp
    # ------------------------------------------------------------------
    p_mcp = subparsers.add_parser(
        "mcp",
        help="Run the read-only stdio JSON-RPC 2.0 MCP server.",
    )
    p_mcp.add_argument("--db", default=None, help="Path to transcripts.db SQLite index.")
    p_mcp.add_argument("--metadata-dir", default=None, help="Metadata directory.")
    p_mcp.add_argument(
        "--immutable",
        action="store_true",
        default=None,
        help="Open SQLite DB with immutable=1 (for read-only mounts/snapshots).",
    )

    # ------------------------------------------------------------------
    # search
    # ------------------------------------------------------------------
    p_search = subparsers.add_parser(
        "search",
        help="Search indexed transcripts directly from the terminal.",
    )
    p_search.add_argument("query", help="Search query text.")
    p_search.add_argument("--db", default=None, help="Path to transcripts.db SQLite index.")
    p_search.add_argument("--metadata-dir", default=None, help="Metadata directory.")
    p_search.add_argument(
        "--immutable",
        action="store_true",
        default=None,
        help="Open SQLite DB with immutable=1.",
    )
    p_search.add_argument("--channel", default=None, help="Filter by channel ID.")
    p_search.add_argument("--video", default=None, help="Filter by video ID.")
    p_search.add_argument("--language", default=None, help="Filter by track language.")
    p_search.add_argument(
        "--source-kind",
        choices=VALID_SEARCH_SOURCE_KINDS,
        default="all",
        help="Filter by subtitle source kind.",
    )
    p_search.add_argument("--date-from", default=None, help="Inclusive upload date >= YYYY-MM-DD.")
    p_search.add_argument("--date-to", default=None, help="Inclusive upload date <= YYYY-MM-DD.")
    p_search.add_argument("--limit", type=int, default=10, help="Max results (1..25).")
    p_search.add_argument("--offset", type=int, default=0, help="Pagination offset (0..500).")
    p_search.add_argument("--json", action="store_true", help="Emit JSON output.")

    # ------------------------------------------------------------------
    # status
    # ------------------------------------------------------------------
    p_status = subparsers.add_parser(
        "status",
        help="Show transcript index counts and latest indexing run summary.",
    )
    p_status.add_argument("--db", default=None, help="Path to transcripts.db SQLite index.")
    p_status.add_argument("--metadata-dir", default=None, help="Metadata directory.")
    p_status.add_argument(
        "--immutable",
        action="store_true",
        default=None,
        help="Open SQLite DB with immutable=1.",
    )
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")

    # ------------------------------------------------------------------
    # doctor
    # ------------------------------------------------------------------
    p_doctor = subparsers.add_parser(
        "doctor",
        help="Check Python, SQLite FTS5, DB readiness, ffmpeg, and transcriber availability.",
    )
    p_doctor.add_argument("--download-dir", default=None, help="Archive root directory.")
    p_doctor.add_argument("--metadata-dir", default=None, help="Metadata directory.")
    p_doctor.add_argument("--db", default=None, help="Path to transcripts.db SQLite index.")
    p_doctor.add_argument(
        "--transcribe",
        choices=TRANSCRIBE_CLI_CHOICES,
        default=None,
        help="Transcription backend to check.",
    )
    p_doctor.add_argument(
        "--device",
        default=None,
        help="Inference device for faster-whisper (e.g. cpu, cuda, auto).",
    )
    p_doctor.add_argument(
        "--compute-type",
        default=None,
        help="Compute type for faster-whisper (e.g. int8, float16, float32).",
    )
    p_doctor.add_argument(
        "--whisper-cli-flavor",
        choices=VALID_WHISPER_CLI_FLAVORS,
        default=None,
        help="External whisper CLI flavor.",
    )
    p_doctor.add_argument("--whisper-cli-binary", default=None, help="Explicit whisper CLI binary.")
    p_doctor.add_argument("--ffmpeg-binary", default=None, help="Explicit ffmpeg binary.")
    p_doctor.add_argument("--json", action="store_true", help="Emit JSON output.")

    return parser


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """Allow `cvn-transcript --transcribe ...` (Docker Compose run override) to target `index`."""
    args = list(argv)
    if not args:
        return args
    first = args[0]
    if first in _SUBCOMMANDS or first in {"-h", "--help", "--version"}:
        return args
    flag_name = first.split("=", 1)[0]
    if flag_name in _INDEX_FLAGS:
        return ["index", *args]
    return args


def _print_index_summary(summary_dict: dict[str, Any], *, as_json: bool, compact: bool) -> None:
    if as_json:
        if compact:
            print(json.dumps(summary_dict, ensure_ascii=False), flush=True)
        else:
            print(json.dumps(summary_dict, ensure_ascii=False, indent=2), flush=True)
        return

    print(
        f"run_id={summary_dict['run_id']} mode={summary_dict['mode']} "
        f"status={summary_dict['status']} duration_ms={summary_dict['duration_ms']}"
    )
    print(
        f"  videos_scanned={summary_dict['videos_scanned']} "
        f"tracks_indexed={summary_dict['tracks_indexed']} "
        f"tracks_skipped_unchanged={summary_dict['tracks_skipped_unchanged']} "
        f"tracks_transcribed={summary_dict['tracks_transcribed']}"
    )
    print(
        f"  tracks_pruned={summary_dict['tracks_pruned']} "
        f"videos_pruned={summary_dict['videos_pruned']} "
        f"transcription_skipped={summary_dict['transcription_skipped']} "
        f"errors={summary_dict['errors_count']}"
    )
    for sample in summary_dict.get("error_samples") or []:
        print(f"  error: {sample}", file=sys.stderr)
    sys.stdout.flush()


def _cmd_index(args: argparse.Namespace) -> int:
    if args.app_db is not None and args.no_app_db:
        print("Error: --app-db and --no-app-db cannot be used together.", file=sys.stderr)
        return 2

    try:
        config = AddonConfig.from_env(
            download_dir=args.download_dir,
            metadata_dir=args.metadata_dir,
            db_path=args.db,
            app_db_path=args.app_db,
            generated_subtitles_dir=args.generated_subtitles_dir,
            transcribe_backend=args.transcribe,
            transcribe_model=args.model,
            transcribe_language=args.language,
            transcribe_device=args.device,
            transcribe_compute_type=args.compute_type,
            transcribe_timeout_seconds=args.transcribe_timeout_seconds,
            max_duration_seconds=args.max_duration_seconds,
            write_sidecar=args.write_sidecar,
            journal_mode=args.journal_mode,
            watch_interval_seconds=args.watch_interval_seconds,
            whisper_cli_flavor=args.whisper_cli_flavor,
            whisper_cli_binary=args.whisper_cli_binary,
            ffmpeg_binary=args.ffmpeg_binary,
        )
        if args.no_app_db:
            config = replace(config, app_db_path=None)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    from cvn_transcript_mcp.indexer import run_index

    watch_interval = config.watch_interval_seconds
    rebuild_next = bool(args.rebuild)

    stop_event = threading.Event()
    previous_sigterm: Any = None
    sigterm_installed = False

    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        def _handle_sigterm(signum: int, frame: Any) -> None:
            if not stop_event.is_set():
                stop_event.set()
                raise _ShutdownRequested("Received SIGTERM")

        previous_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_sigterm)
        sigterm_installed = True

    try:
        while not stop_event.is_set():
            summary = run_index(
                config,
                channel_id=args.channel,
                video_id=args.video,
                limit=args.limit,
                retry_failed=bool(args.retry_failed),
                dry_run=bool(args.dry_run),
                rebuild=rebuild_next,
            )
            rebuild_next = False
            summary_dict = summary.to_dict()
            _print_index_summary(
                summary_dict,
                as_json=bool(args.json),
                compact=watch_interval > 0,
            )

            if watch_interval <= 0:
                return 0 if summary.status != "failed" else 1

            if stop_event.wait(watch_interval):
                break
        return 0
    except (_ShutdownRequested, KeyboardInterrupt):
        print("Stopped transcript indexer cleanly.", file=sys.stderr)
        return 0
    except Exception as exc:
        print(f"Indexing failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if sigterm_installed and hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, previous_sigterm)


def _cmd_mcp(args: argparse.Namespace) -> int:
    try:
        config = AddonConfig.from_env(
            metadata_dir=args.metadata_dir,
            db_path=args.db,
            db_immutable=args.immutable,
        )
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    service = TranscriptQueryService(config.db_path, immutable=config.db_immutable)
    server = StdioMcpServer(service)
    return server.serve_forever()


def _cmd_search(args: argparse.Namespace) -> int:
    try:
        config = AddonConfig.from_env(
            metadata_dir=args.metadata_dir,
            db_path=args.db,
            db_immutable=args.immutable,
        )
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    service = TranscriptQueryService(config.db_path, immutable=config.db_immutable)
    try:
        result = service.search_transcripts(
            query=args.query,
            channel_id=args.channel,
            video_id=args.video,
            language=args.language,
            source_kind=args.source_kind,
            date_from=args.date_from,
            date_to=args.date_to,
            limit=args.limit,
            offset=args.offset,
        )
    except QueryValidationError as exc:
        print(f"Validation error: {exc}", file=sys.stderr)
        return 2
    except IndexNotReadyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(
        f"Query: {result['query']!r} | mode={result['match_mode']} | "
        f"returned={result['returned']} | has_more={result['has_more']}"
    )
    if not result["hits"]:
        print("No matching transcript segments found.")
        return 0

    for idx, hit in enumerate(result["hits"], start=1):
        print(
            f"\n[{idx}] {hit['video_title']} ({hit['channel_title']}) "
            f"[{hit['start_timestamp']}-{hit['end_timestamp']}] "
            f"lang={hit['language']} kind={hit['source_kind']}"
        )
        print(f"    {hit['snippet']}")
        print(f"    {hit['citation_url']}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    try:
        config = AddonConfig.from_env(
            metadata_dir=args.metadata_dir,
            db_path=args.db,
            db_immutable=args.immutable,
        )
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    service = TranscriptQueryService(config.db_path, immutable=config.db_immutable)
    status = service.get_index_status()

    if args.json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0

    print(
        f"db_ready={status['db_ready']} schema_version={status['schema_version']} "
        f"parser_version={status['parser_version']} db_size_bytes={status['db_size_bytes']}"
    )
    print(
        f"channels={status['channel_count']} videos={status['video_count']} "
        f"(with_transcript={status['videos_with_transcript']}, "
        f"without_transcript={status['videos_without_transcript']})"
    )
    print(
        f"tracks={status['track_count']} cues={status['cue_count']} "
        f"segments={status['segment_count']} "
        f"failed_transcriptions={status['failed_transcription_count']}"
    )
    if status["tracks_by_source_kind"]:
        kinds = ", ".join(f"{k}={v}" for k, v in status["tracks_by_source_kind"].items())
        print(f"tracks_by_source_kind: {kinds}")
    if status["tracks_by_language"]:
        langs = ", ".join(f"{k}={v}" for k, v in status["tracks_by_language"].items())
        print(f"tracks_by_language: {langs}")
    latest = status.get("latest_run")
    if latest is not None:
        print(
            f"latest_run: id={latest['run_id']} mode={latest['mode']} status={latest['status']} "
            f"finished_at={latest['finished_at']} tracks_indexed={latest['tracks_indexed']}"
        )
    return 0


def _probe_backend(config: AddonConfig, backend_name: str) -> dict[str, Any]:
    try:
        transcriber = create_transcriber(
            backend_name,
            whisper_cli_flavor=config.whisper_cli_flavor,
            whisper_cli_binary=config.whisper_cli_binary,
            ffmpeg_binary=config.ffmpeg_binary,
            model=config.transcribe_model,
            device=config.transcribe_device,
            compute_type=config.transcribe_compute_type,
        )
        available, detail = transcriber.check_available()
        return {
            "backend": backend_name,
            "resolved_name": getattr(transcriber, "name", backend_name),
            "available": bool(available),
            "detail": detail,
        }
    except (TranscriberError, ImportError, ValueError) as exc:
        return {
            "backend": backend_name,
            "resolved_name": backend_name,
            "available": False,
            "detail": str(exc),
        }


def _cmd_doctor(args: argparse.Namespace) -> int:
    try:
        config = AddonConfig.from_env(
            download_dir=args.download_dir,
            metadata_dir=args.metadata_dir,
            db_path=args.db,
            transcribe_backend=args.transcribe,
            transcribe_device=args.device,
            transcribe_compute_type=args.compute_type,
            whisper_cli_flavor=args.whisper_cli_flavor,
            whisper_cli_binary=args.whisper_cli_binary,
            ffmpeg_binary=args.ffmpeg_binary,
        )
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    py_ok = sys.version_info >= (3, 11)
    py_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    fts5_ok, fts5_detail = _check_sqlite_fts5()
    ffmpeg_ok, ffmpeg_detail = _check_binary_available(config.ffmpeg_binary)

    service = TranscriptQueryService(config.db_path, immutable=config.db_immutable)
    db_status = service.get_index_status()

    selected_probe = _probe_backend(config, config.transcribe_backend)
    all_backends = {
        name: _probe_backend(config, name)
        for name in ("mlx", "faster-whisper", "whisper-cli")
    }

    backend_required = config.transcribe_backend not in {"none", "auto"}
    backend_ok = True if not backend_required else bool(selected_probe["available"])
    overall_ok = py_ok and fts5_ok and backend_ok

    report: dict[str, Any] = {
        "ok": overall_ok,
        "version": __version__,
        "python": {
            "ok": py_ok,
            "version": py_version,
            "required": ">=3.11",
        },
        "sqlite_fts5": {
            "ok": fts5_ok,
            "sqlite_version": sqlite3.sqlite_version,
            "detail": fts5_detail,
        },
        "paths": {
            "download_dir_exists": config.download_dir.is_dir(),
            "metadata_dir_exists": config.metadata_dir.is_dir(),
            "db_exists": config.db_path.is_file(),
        },
        "db_status": db_status,
        "ffmpeg": {
            "ok": ffmpeg_ok,
            "binary": config.ffmpeg_binary,
            "detail": ffmpeg_detail,
        },
        "selected_transcriber": selected_probe,
        "transcribers": all_backends,
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if overall_ok else 1

    print(f"cvn-transcript doctor (v{__version__})")
    print(f"  [{'OK' if py_ok else 'FAIL'}] Python {py_version} (requires >=3.11)")
    print(f"  [{'OK' if fts5_ok else 'FAIL'}] {fts5_detail}")
    print(
        f"  [{'OK' if db_status['db_ready'] else 'INFO'}] "
        f"Index DB ready={db_status['db_ready']} "
        f"(videos={db_status['video_count']}, segments={db_status['segment_count']})"
    )
    print(
        f"  [{'OK' if config.download_dir.is_dir() else 'INFO'}] "
        f"download_dir exists={config.download_dir.is_dir()}"
    )
    print(f"  [{'OK' if ffmpeg_ok else 'INFO'}] ffmpeg: {ffmpeg_detail}")
    sel_tag = "OK" if backend_ok else "FAIL"
    print(
        f"  [{sel_tag}] selected transcriber ({config.transcribe_backend}): "
        f"{selected_probe['detail']}"
    )
    for name, info in all_backends.items():
        tag = "OK" if info["available"] else "INFO"
        print(f"    - [{tag}] {name}: {info['detail']}")
    return 0 if overall_ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for `cvn-transcript` CLI."""
    parser = _build_parser()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    args = parser.parse_args(_normalize_argv(raw_argv))

    if args.command == "index":
        return _cmd_index(args)
    if args.command == "mcp":
        return _cmd_mcp(args)
    if args.command == "search":
        return _cmd_search(args)
    if args.command == "status":
        return _cmd_status(args)
    if args.command == "doctor":
        return _cmd_doctor(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
