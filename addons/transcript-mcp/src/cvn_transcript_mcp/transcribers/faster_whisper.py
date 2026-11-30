"""Optional faster-whisper (CTranslate2) local transcription backend."""

from __future__ import annotations

import importlib.util
import time
from typing import Any

from cvn_transcript_mcp.models import Cue
from cvn_transcript_mcp.transcribers.base import (
    TranscribeRequest,
    TranscriberError,
    TranscribeResult,
)


class FasterWhisperTranscriber:
    """Lazy-imported ``faster-whisper`` backend suitable for CPU/GPU Linux and NAS hosts."""

    name: str = "faster-whisper"
    default_model: str = "small"

    def __init__(
        self,
        *,
        model: str | None = None,
        device: str = "cpu",
        compute_type: str = "int8",
    ) -> None:
        if model:
            self.default_model = model
        self.device = (device or "cpu").strip() or "cpu"
        self.compute_type = (compute_type or "int8").strip() or "int8"
        self._model_cache: dict[tuple[str, str, str], Any] = {}

    def check_available(self) -> tuple[bool, str]:
        if importlib.util.find_spec("faster_whisper") is None:
            return (False, "Python package 'faster-whisper' is not installed.")
        return (
            True,
            f"faster-whisper ready (model={self.default_model}, "
            f"device={self.device}, compute_type={self.compute_type})",
        )

    def _get_model(self, model_name: str) -> Any:
        key = (model_name, self.device, self.compute_type)
        cached = self._model_cache.get(key)
        if cached is not None:
            return cached
        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TranscriberError(
                "Python package 'faster-whisper' is not installed. "
                "Install the optional 'faster-whisper' extra to enable it."
            ) from exc

        try:
            instance = WhisperModel(
                model_name,
                device=self.device,
                compute_type=self.compute_type,
            )
        except Exception as exc:
            raise TranscriberError(
                f"Failed to load faster-whisper model {model_name!r}: {exc}"
            ) from exc
        self._model_cache[key] = instance
        return instance

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        if not request.media_path.is_file():
            raise TranscriberError(f"Media file does not exist: {request.media_path}")

        effective_model = request.model or self.default_model
        model_obj = self._get_model(effective_model)

        started = time.monotonic()
        try:
            segments_iter, info = model_obj.transcribe(
                str(request.media_path),
                language=request.language,
                vad_filter=True,
            )
            cues: list[Cue] = []
            for seg in segments_iter:
                text = " ".join(str(getattr(seg, "text", "")).split())
                if not text:
                    continue
                start_ms = max(0, int(round(float(getattr(seg, "start", 0.0)) * 1000)))
                end_ms = max(start_ms, int(round(float(getattr(seg, "end", 0.0)) * 1000)))
                cues.append(Cue(seq=len(cues), start_ms=start_ms, end_ms=end_ms, text=text))
        except TranscriberError:
            raise
        except Exception as exc:
            raise TranscriberError(
                f"faster-whisper failed for {request.video_id!r}: {exc}"
            ) from exc
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))

        detected_lang = (
            str(getattr(info, "language", None) or request.language or "und").strip().lower()
        )
        return TranscribeResult(
            language=detected_lang or "und",
            cues=tuple(cues),
            backend=self.name,
            model_name=effective_model,
            duration_ms=elapsed_ms,
        )


__all__ = ["FasterWhisperTranscriber"]
