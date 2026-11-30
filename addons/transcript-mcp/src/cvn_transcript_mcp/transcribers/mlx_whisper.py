"""Optional Apple Silicon MLX Whisper transcription backend."""

from __future__ import annotations

import importlib.util
import shutil
import time
from typing import Any

from cvn_transcript_mcp.models import Cue
from cvn_transcript_mcp.transcribers.base import (
    TranscribeRequest,
    TranscriberError,
    TranscribeResult,
)


class MlxWhisperTranscriber:
    """Lazy-imported ``mlx-whisper`` backend for Apple Silicon macOS hosts."""

    name: str = "mlx"
    default_model: str = "mlx-community/whisper-large-v3-turbo"

    def __init__(
        self,
        *,
        model: str | None = None,
        ffmpeg_binary: str = "ffmpeg",
    ) -> None:
        if model:
            self.default_model = model
        self.ffmpeg_binary = ffmpeg_binary

    def check_available(self) -> tuple[bool, str]:
        if importlib.util.find_spec("mlx_whisper") is None:
            return (False, "Python package 'mlx-whisper' is not installed.")
        if shutil.which(self.ffmpeg_binary) is None:
            return (False, f"Required binary '{self.ffmpeg_binary}' not found on PATH.")
        return (True, f"mlx-whisper ready (model={self.default_model})")

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        if not request.media_path.is_file():
            raise TranscriberError(f"Media file does not exist: {request.media_path}")
        if shutil.which(self.ffmpeg_binary) is None:
            raise TranscriberError(
                f"Required binary '{self.ffmpeg_binary}' not found on PATH."
            )

        try:
            import mlx_whisper  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TranscriberError(
                "Python package 'mlx-whisper' is not installed. "
                "Install the optional 'mlx' extra to enable Apple Silicon transcription."
            ) from exc

        effective_model = request.model or self.default_model
        kwargs: dict[str, Any] = {"path_or_hf_repo": effective_model}
        if request.language:
            kwargs["language"] = request.language

        started = time.monotonic()
        try:
            output = mlx_whisper.transcribe(str(request.media_path), **kwargs)
        except Exception as exc:
            raise TranscriberError(
                f"mlx-whisper failed for {request.video_id!r}: {exc}"
            ) from exc
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))

        cues: list[Cue] = []
        raw_segments = output.get("segments") if isinstance(output, dict) else None
        if isinstance(raw_segments, list):
            for seg in raw_segments:
                if not isinstance(seg, dict):
                    continue
                text = " ".join(str(seg.get("text", "")).split())
                if not text:
                    continue
                start_ms = max(0, int(round(float(seg.get("start", 0.0)) * 1000)))
                end_ms = max(start_ms, int(round(float(seg.get("end", 0.0)) * 1000)))
                cues.append(Cue(seq=len(cues), start_ms=start_ms, end_ms=end_ms, text=text))

        if not cues and isinstance(output, dict):
            fallback_text = " ".join(str(output.get("text", "")).split())
            if fallback_text:
                cues.append(Cue(seq=0, start_ms=0, end_ms=0, text=fallback_text))

        detected_lang = (
            str(output.get("language") or request.language or "und").strip().lower()
            if isinstance(output, dict)
            else (request.language or "und").strip().lower()
        )
        return TranscribeResult(
            language=detected_lang or "und",
            cues=tuple(cues),
            backend=self.name,
            model_name=effective_model,
            duration_ms=elapsed_ms,
        )


__all__ = ["MlxWhisperTranscriber"]
