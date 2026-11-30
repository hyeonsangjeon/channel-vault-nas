"""Environment-driven configuration for cvn-transcript-mcp."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

VALID_WRITE_SIDECARS: tuple[str, ...] = ("none", "vtt", "srt")
VALID_JOURNAL_MODES: tuple[str, ...] = ("wal", "delete")
VALID_WHISPER_CLI_FLAVORS: tuple[str, ...] = ("openai-whisper", "whisper-cpp")

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def _parse_bool(raw: str, var_name: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(
        f"Invalid boolean value for {var_name}: {raw!r} "
        "(expected one of true/false/1/0/yes/no/on/off)"
    )


def _parse_int(raw: str, var_name: str) -> int:
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer value for {var_name}: {raw!r}") from exc


def _coerce_path(value: Path | str) -> Path:
    return value.expanduser() if isinstance(value, Path) else Path(value).expanduser()


def _optional_str(env: Mapping[str, str], var_name: str) -> str | None:
    raw = env.get(var_name)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


@dataclass(frozen=True)
class AddonConfig:
    """Immutable runtime configuration for the transcript indexer and MCP server."""

    download_dir: Path = Path("./downfolder")
    metadata_dir: Path = Path("./metadata")
    db_path: Path = Path("./metadata/transcripts.db")
    app_db_path: Path | None = Path("./metadata/app.db")
    generated_subtitles_dir: Path | None = None
    transcribe_backend: str = "none"
    transcribe_model: str | None = None
    transcribe_language: str | None = None
    transcribe_device: str = "cpu"
    transcribe_compute_type: str = "int8"
    transcribe_timeout_seconds: int = 1800
    max_duration_seconds: int | None = None
    write_sidecar: str = "none"
    journal_mode: str = "wal"
    db_immutable: bool = False
    watch_interval_seconds: int = 0
    whisper_cli_flavor: str = "openai-whisper"
    whisper_cli_binary: str | None = None
    ffmpeg_binary: str = "ffmpeg"

    def __post_init__(self) -> None:
        if not self.transcribe_backend or not self.transcribe_backend.strip():
            raise ValueError("transcribe_backend must be a non-empty string")
        if not self.transcribe_device or not self.transcribe_device.strip():
            raise ValueError("transcribe_device must be a non-empty string")
        if not self.transcribe_compute_type or not self.transcribe_compute_type.strip():
            raise ValueError("transcribe_compute_type must be a non-empty string")
        if self.write_sidecar not in VALID_WRITE_SIDECARS:
            raise ValueError(
                f"Invalid write_sidecar: {self.write_sidecar!r}. "
                f"Expected one of {VALID_WRITE_SIDECARS}."
            )
        if self.journal_mode not in VALID_JOURNAL_MODES:
            raise ValueError(
                f"Invalid journal_mode: {self.journal_mode!r}. "
                f"Expected one of {VALID_JOURNAL_MODES}."
            )
        if self.whisper_cli_flavor not in VALID_WHISPER_CLI_FLAVORS:
            raise ValueError(
                f"Invalid whisper_cli_flavor: {self.whisper_cli_flavor!r}. "
                f"Expected one of {VALID_WHISPER_CLI_FLAVORS}."
            )
        if self.transcribe_timeout_seconds < 1:
            raise ValueError("transcribe_timeout_seconds must be >= 1")
        if self.max_duration_seconds is not None and self.max_duration_seconds < 1:
            raise ValueError("max_duration_seconds must be >= 1 when set")
        if self.watch_interval_seconds < 0:
            raise ValueError("watch_interval_seconds must be >= 0")
        if not self.ffmpeg_binary or not self.ffmpeg_binary.strip():
            raise ValueError("ffmpeg_binary must be a non-empty string")

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        **overrides: Any,
    ) -> AddonConfig:
        """Build an AddonConfig from environment variables and optional overrides.

        Non-None values in ``overrides`` take precedence over environment variables.
        ``db_path`` and ``app_db_path`` default relative to the effective
        ``metadata_dir`` when neither explicitly overridden nor set in ``env``.
        Setting ``CVN_APP_DB_PATH=""`` disables ``app_db_path`` (sets it to ``None``).
        """
        valid_names = {f.name for f in fields(cls)}
        unknown = set(overrides) - valid_names
        if unknown:
            unknown_list = ", ".join(sorted(unknown))
            raise TypeError(f"Unknown AddonConfig override(s): {unknown_list}")

        source: Mapping[str, str] = os.environ if env is None else env

        def _non_none_override(name: str) -> Any:
            return overrides.get(name)

        # Resolve download_dir and metadata_dir first so dependent defaults inherit them.
        download_dir_override = _non_none_override("download_dir")
        if download_dir_override is not None:
            download_dir = _coerce_path(download_dir_override)
        else:
            raw_download = _optional_str(source, "CVN_DOWNLOAD_DIR")
            download_dir = _coerce_path(raw_download) if raw_download else Path("./downfolder")

        metadata_dir_override = _non_none_override("metadata_dir")
        if metadata_dir_override is not None:
            metadata_dir = _coerce_path(metadata_dir_override)
        else:
            raw_meta = _optional_str(source, "CVN_METADATA_DIR")
            metadata_dir = _coerce_path(raw_meta) if raw_meta else Path("./metadata")

        db_path_override = _non_none_override("db_path")
        if db_path_override is not None:
            db_path = _coerce_path(db_path_override)
        else:
            raw_db = _optional_str(source, "CVN_TRANSCRIPT_DB_PATH")
            db_path = _coerce_path(raw_db) if raw_db else metadata_dir / "transcripts.db"

        app_db_override = _non_none_override("app_db_path")
        if app_db_override is not None:
            app_db_path: Path | None = _coerce_path(app_db_override)
        elif "CVN_APP_DB_PATH" in source:
            raw_app_db = source["CVN_APP_DB_PATH"].strip()
            app_db_path = _coerce_path(raw_app_db) if raw_app_db else None
        else:
            app_db_path = metadata_dir / "app.db"

        gen_sub_override = _non_none_override("generated_subtitles_dir")
        if gen_sub_override is not None:
            generated_subtitles_dir: Path | None = _coerce_path(gen_sub_override)
        else:
            raw_gen = _optional_str(source, "CVN_GENERATED_SUBTITLES_DIR")
            generated_subtitles_dir = _coerce_path(raw_gen) if raw_gen else None

        backend_override = _non_none_override("transcribe_backend")
        if backend_override is not None:
            transcribe_backend = str(backend_override).strip().lower()
        else:
            raw_backend = _optional_str(source, "CVN_TRANSCRIBE_BACKEND")
            transcribe_backend = raw_backend.lower() if raw_backend else "none"

        model_override = _non_none_override("transcribe_model")
        if model_override is not None:
            transcribe_model: str | None = str(model_override).strip() or None
        else:
            transcribe_model = _optional_str(source, "CVN_TRANSCRIBE_MODEL")

        lang_override = _non_none_override("transcribe_language")
        if lang_override is not None:
            transcribe_language: str | None = str(lang_override).strip() or None
        else:
            transcribe_language = _optional_str(source, "CVN_TRANSCRIBE_LANGUAGE")

        device_override = _non_none_override("transcribe_device")
        if device_override is not None:
            transcribe_device = str(device_override).strip().lower()
        else:
            raw_device = _optional_str(source, "CVN_TRANSCRIBE_DEVICE")
            transcribe_device = raw_device.lower() if raw_device else "cpu"

        compute_override = _non_none_override("transcribe_compute_type")
        if compute_override is not None:
            transcribe_compute_type = str(compute_override).strip().lower()
        else:
            raw_compute = _optional_str(source, "CVN_TRANSCRIBE_COMPUTE_TYPE")
            transcribe_compute_type = raw_compute.lower() if raw_compute else "int8"

        timeout_override = _non_none_override("transcribe_timeout_seconds")
        if timeout_override is not None:
            transcribe_timeout_seconds = int(timeout_override)
        else:
            raw_timeout = _optional_str(source, "CVN_TRANSCRIBE_TIMEOUT_SECONDS")
            transcribe_timeout_seconds = (
                _parse_int(raw_timeout, "CVN_TRANSCRIBE_TIMEOUT_SECONDS")
                if raw_timeout is not None
                else 1800
            )

        max_dur_override = _non_none_override("max_duration_seconds")
        if max_dur_override is not None:
            max_duration_seconds: int | None = int(max_dur_override)
        else:
            raw_max_dur = _optional_str(source, "CVN_TRANSCRIBE_MAX_DURATION_SECONDS")
            max_duration_seconds = (
                _parse_int(raw_max_dur, "CVN_TRANSCRIBE_MAX_DURATION_SECONDS")
                if raw_max_dur is not None
                else None
            )

        sidecar_override = _non_none_override("write_sidecar")
        if sidecar_override is not None:
            write_sidecar = str(sidecar_override).strip().lower()
        else:
            raw_sidecar = _optional_str(source, "CVN_TRANSCRIPT_WRITE_SIDECAR")
            write_sidecar = raw_sidecar.lower() if raw_sidecar else "none"

        journal_override = _non_none_override("journal_mode")
        if journal_override is not None:
            journal_mode = str(journal_override).strip().lower()
        else:
            raw_journal = _optional_str(source, "CVN_TRANSCRIPT_JOURNAL_MODE")
            journal_mode = raw_journal.lower() if raw_journal else "wal"

        immutable_override = _non_none_override("db_immutable")
        if immutable_override is not None:
            db_immutable = bool(immutable_override)
        else:
            raw_immutable = _optional_str(source, "CVN_TRANSCRIPT_DB_IMMUTABLE")
            db_immutable = (
                _parse_bool(raw_immutable, "CVN_TRANSCRIPT_DB_IMMUTABLE")
                if raw_immutable is not None
                else False
            )

        watch_override = _non_none_override("watch_interval_seconds")
        if watch_override is not None:
            watch_interval_seconds = int(watch_override)
        else:
            raw_watch = _optional_str(source, "CVN_TRANSCRIPT_WATCH_INTERVAL_SECONDS")
            watch_interval_seconds = (
                _parse_int(raw_watch, "CVN_TRANSCRIPT_WATCH_INTERVAL_SECONDS")
                if raw_watch is not None
                else 0
            )

        flavor_override = _non_none_override("whisper_cli_flavor")
        if flavor_override is not None:
            whisper_cli_flavor = str(flavor_override).strip().lower()
        else:
            raw_flavor = _optional_str(source, "CVN_WHISPER_CLI_FLAVOR")
            whisper_cli_flavor = raw_flavor.lower() if raw_flavor else "openai-whisper"

        cli_bin_override = _non_none_override("whisper_cli_binary")
        if cli_bin_override is not None:
            whisper_cli_binary: str | None = str(cli_bin_override).strip() or None
        else:
            whisper_cli_binary = _optional_str(source, "CVN_WHISPER_CLI_BINARY")

        ffmpeg_override = _non_none_override("ffmpeg_binary")
        if ffmpeg_override is not None:
            ffmpeg_binary = str(ffmpeg_override).strip()
        else:
            raw_ffmpeg = _optional_str(source, "CVN_FFMPEG_BINARY")
            ffmpeg_binary = raw_ffmpeg if raw_ffmpeg else "ffmpeg"

        return cls(
            download_dir=download_dir,
            metadata_dir=metadata_dir,
            db_path=db_path,
            app_db_path=app_db_path,
            generated_subtitles_dir=generated_subtitles_dir,
            transcribe_backend=transcribe_backend,
            transcribe_model=transcribe_model,
            transcribe_language=transcribe_language,
            transcribe_device=transcribe_device,
            transcribe_compute_type=transcribe_compute_type,
            transcribe_timeout_seconds=transcribe_timeout_seconds,
            max_duration_seconds=max_duration_seconds,
            write_sidecar=write_sidecar,
            journal_mode=journal_mode,
            db_immutable=db_immutable,
            watch_interval_seconds=watch_interval_seconds,
            whisper_cli_flavor=whisper_cli_flavor,
            whisper_cli_binary=whisper_cli_binary,
            ffmpeg_binary=ffmpeg_binary,
        )


__all__ = [
    "AddonConfig",
    "VALID_JOURNAL_MODES",
    "VALID_WHISPER_CLI_FLAVORS",
    "VALID_WRITE_SIDECARS",
]
