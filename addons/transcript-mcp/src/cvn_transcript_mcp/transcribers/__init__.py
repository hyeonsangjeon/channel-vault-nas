"""Factory and lazy loader for optional local transcription backends."""

from __future__ import annotations

import importlib
import inspect
import platform
import sys
from typing import TYPE_CHECKING, Any

from cvn_transcript_mcp.transcribers.base import (
    NoneTranscriber,
    Transcriber,
    TranscribeRequest,
    TranscriberError,
    TranscribeResult,
)

if TYPE_CHECKING:
    from cvn_transcript_mcp.config import AddonConfig

# Canonical backend name -> (module_name, class_name)
_BACKEND_TARGETS: dict[str, tuple[str, str]] = {
    "none": ("cvn_transcript_mcp.transcribers.none", "NoneTranscriber"),
    "mlx": ("cvn_transcript_mcp.transcribers.mlx_whisper", "MlxWhisperTranscriber"),
    "faster-whisper": (
        "cvn_transcript_mcp.transcribers.faster_whisper",
        "FasterWhisperTranscriber",
    ),
    "whisper-cli": ("cvn_transcript_mcp.transcribers.whisper_cli", "WhisperCliTranscriber"),
}

_BACKEND_ALIASES: dict[str, str] = {
    "": "none",
    "none": "none",
    "off": "none",
    "disabled": "none",
    "auto": "auto",
    "mlx": "mlx",
    "mlx-whisper": "mlx",
    "mlx_whisper": "mlx",
    "faster-whisper": "faster-whisper",
    "faster_whisper": "faster-whisper",
    "whisper-cli": "whisper-cli",
    "whisper_cli": "whisper-cli",
    "cli": "whisper-cli",
}


def list_supported_backends() -> tuple[str, ...]:
    """Return canonical transcription backend identifiers."""
    return ("none", "auto", "mlx", "faster-whisper", "whisper-cli")


def normalize_backend_name(backend: str) -> str:
    """Normalize backend aliases (e.g. ``'mlx-whisper'`` -> ``'mlx'``)."""
    normalized = _BACKEND_ALIASES.get(backend.strip().lower())
    if normalized is None:
        supported = ", ".join(list_supported_backends())
        raise ValueError(
            f"Unsupported transcription backend: {backend!r}. "
            f"Supported backends: {supported}."
        )
    return normalized


def _auto_priority_order() -> tuple[str, ...]:
    if sys.platform == "darwin" and platform.machine().lower() in {"arm64", "aarch64"}:
        return ("mlx", "faster-whisper", "whisper-cli")
    return ("faster-whisper", "whisper-cli", "mlx")


def _load_backend_class(canonical_name: str) -> type[Any]:
    module_name, class_name = _BACKEND_TARGETS[canonical_name]
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if canonical_name == "none" and exc.name == module_name:
            return NoneTranscriber
        raise TranscriberError(
            f"Transcription backend '{canonical_name}' could not be loaded "
            f"(module '{module_name}' not found)."
        ) from exc
    cls = getattr(module, class_name, None)
    if cls is None:
        raise TranscriberError(
            f"Transcription backend module '{module_name}' does not define '{class_name}'."
        )
    return cls


def _instantiate_backend(
    cls: type[Any],
    *,
    whisper_cli_flavor: str,
    whisper_cli_binary: str | None,
    ffmpeg_binary: str,
    model: str | None,
    device: str | None,
    compute_type: str | None,
) -> Transcriber:
    candidate_kwargs: dict[str, Any] = {
        "flavor": whisper_cli_flavor,
        "whisper_cli_flavor": whisper_cli_flavor,
        "binary": whisper_cli_binary,
        "whisper_cli_binary": whisper_cli_binary,
        "ffmpeg_binary": ffmpeg_binary,
    }
    if model is not None:
        candidate_kwargs["model"] = model
        candidate_kwargs["default_model"] = model
    if device is not None:
        candidate_kwargs["device"] = device
    if compute_type is not None:
        candidate_kwargs["compute_type"] = compute_type

    if cls.__init__ is object.__init__:
        return cls()

    sig = inspect.signature(cls)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    if accepts_var_kw:
        init_kwargs: dict[str, Any] = {
            "flavor": whisper_cli_flavor,
            "binary": whisper_cli_binary,
            "ffmpeg_binary": ffmpeg_binary,
        }
        if model is not None:
            init_kwargs["model"] = model
        if device is not None:
            init_kwargs["device"] = device
        if compute_type is not None:
            init_kwargs["compute_type"] = compute_type
        return cls(**init_kwargs)

    accepted: dict[str, Any] = {}
    for name, param in params.items():
        if param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
            if name in candidate_kwargs:
                accepted[name] = candidate_kwargs[name]
    return cls(**accepted)


def create_transcriber(
    backend: str | AddonConfig = "none",
    *,
    whisper_cli_flavor: str = "openai-whisper",
    whisper_cli_binary: str | None = None,
    ffmpeg_binary: str = "ffmpeg",
    model: str | None = None,
    device: str | None = None,
    compute_type: str | None = None,
) -> Transcriber:
    """Create a Transcriber instance via lazy imports.

    Accepts either a backend name string (``"none"``, ``"auto"``, ``"mlx"``,
    ``"faster-whisper"``, ``"whisper-cli"``) or an :class:`AddonConfig`.
    """
    if not isinstance(backend, str):
        config = backend
        backend_name = config.transcribe_backend
        whisper_cli_flavor = config.whisper_cli_flavor
        whisper_cli_binary = config.whisper_cli_binary
        ffmpeg_binary = config.ffmpeg_binary
        if model is None:
            model = config.transcribe_model
        if device is None:
            device = config.transcribe_device
        if compute_type is None:
            compute_type = config.transcribe_compute_type
    else:
        backend_name = backend

    normalized = normalize_backend_name(backend_name)

    if normalized == "auto":
        for candidate_name in _auto_priority_order():
            try:
                cls = _load_backend_class(candidate_name)
                instance = _instantiate_backend(
                    cls,
                    whisper_cli_flavor=whisper_cli_flavor,
                    whisper_cli_binary=whisper_cli_binary,
                    ffmpeg_binary=ffmpeg_binary,
                    model=model,
                    device=device,
                    compute_type=compute_type,
                )
            except (ImportError, TranscriberError):
                continue
            available, _ = instance.check_available()
            if available:
                return instance
        return _instantiate_backend(
            _load_backend_class("none"),
            whisper_cli_flavor=whisper_cli_flavor,
            whisper_cli_binary=whisper_cli_binary,
            ffmpeg_binary=ffmpeg_binary,
            model=model,
            device=device,
            compute_type=compute_type,
        )

    cls = _load_backend_class(normalized)
    return _instantiate_backend(
        cls,
        whisper_cli_flavor=whisper_cli_flavor,
        whisper_cli_binary=whisper_cli_binary,
        ffmpeg_binary=ffmpeg_binary,
        model=model,
        device=device,
        compute_type=compute_type,
    )


__all__ = [
    "NoneTranscriber",
    "TranscribeRequest",
    "TranscribeResult",
    "Transcriber",
    "TranscriberError",
    "create_transcriber",
    "list_supported_backends",
    "normalize_backend_name",
]
