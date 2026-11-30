"""Protocol and core data contracts for local speech-to-text transcribers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from cvn_transcript_mcp.models import Cue


class TranscriberError(RuntimeError):
    """Raised when a transcription backend fails or is unavailable."""


@dataclass(frozen=True)
class TranscribeRequest:
    """Parameters passed to a Transcriber backend for a single video."""

    media_path: Path
    video_id: str
    language: str | None
    model: str
    timeout_seconds: int
    temp_dir: Path


@dataclass(frozen=True)
class TranscribeResult:
    """Structured cues and provenance returned by a Transcriber backend."""

    language: str
    cues: tuple[Cue, ...]
    backend: str
    model_name: str
    duration_ms: int


@runtime_checkable
class Transcriber(Protocol):
    """Contract implemented by optional local STT backends."""

    name: str
    default_model: str

    def check_available(self) -> tuple[bool, str]:
        """Return ``(is_available, detail_message)`` without raising."""
        ...

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        """Transcribe ``request.media_path`` into timed cues."""
        ...


class NoneTranscriber:
    """Default no-op transcriber used when STT fallback is disabled."""

    name: str = "none"
    default_model: str = ""

    def check_available(self) -> tuple[bool, str]:
        return (False, "Transcription backend is disabled (backend='none').")

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        raise TranscriberError(
            f"Transcription is disabled (backend='none'); cannot transcribe {request.video_id!r}."
        )


__all__ = [
    "NoneTranscriber",
    "TranscribeRequest",
    "TranscribeResult",
    "Transcriber",
    "TranscriberError",
]
