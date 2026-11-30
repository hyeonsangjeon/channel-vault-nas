"""No-op sidecar-only transcriber backend."""

from __future__ import annotations

from cvn_transcript_mcp.transcribers.base import (
    NoneTranscriber as _BaseNoneTranscriber,
)
from cvn_transcript_mcp.transcribers.base import (
    TranscribeRequest,
    TranscriberError,
    TranscribeResult,
)


class NoneTranscriber(_BaseNoneTranscriber):
    """Sidecar-only mode transcriber that never runs speech-to-text."""

    name: str = "none"
    default_model: str = ""

    def check_available(self) -> tuple[bool, str]:
        return (True, "sidecar-only mode")

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        raise TranscriberError(
            "Transcription is disabled (sidecar-only mode); "
            f"cannot transcribe {request.video_id!r}."
        )


__all__ = ["NoneTranscriber"]
