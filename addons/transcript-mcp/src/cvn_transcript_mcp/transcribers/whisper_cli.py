"""Safe subprocess-based Whisper CLI transcription backend."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

from cvn_transcript_mcp.config import VALID_WHISPER_CLI_FLAVORS
from cvn_transcript_mcp.subtitles import parse_subtitle_file
from cvn_transcript_mcp.transcribers.base import (
    TranscribeRequest,
    TranscriberError,
    TranscribeResult,
)


def _resolve_executable(binary: str) -> str | None:
    path = Path(binary)
    if path.is_absolute() or path.parent != Path("."):
        return str(path) if path.is_file() else None
    return shutil.which(binary)


def _find_output_subtitle(temp_dir: Path, preferred_stems: tuple[str, ...]) -> Path | None:
    for stem in preferred_stems:
        for ext in (".vtt", ".srt"):
            candidate = temp_dir / f"{stem}{ext}"
            if candidate.is_file():
                return candidate
    for ext in (".vtt", ".srt"):
        matches = sorted(temp_dir.glob(f"*{ext}"))
        if matches:
            return matches[0]
    return None


class WhisperCliTranscriber:
    """Allowlisted CLI adapter for ``openai-whisper`` and ``whisper-cpp``."""

    name: str = "whisper-cli"
    default_model: str = "small"

    def __init__(
        self,
        *,
        flavor: str = "openai-whisper",
        binary: str | None = None,
        ffmpeg_binary: str = "ffmpeg",
        model: str | None = None,
    ) -> None:
        normalized_flavor = flavor.strip().lower()
        if normalized_flavor not in VALID_WHISPER_CLI_FLAVORS:
            raise ValueError(
                f"Unsupported whisper-cli flavor: {flavor!r}. "
                f"Expected one of {VALID_WHISPER_CLI_FLAVORS}."
            )
        self.flavor = normalized_flavor
        self.binary = binary or (
            "whisper" if normalized_flavor == "openai-whisper" else "whisper-cli"
        )
        self.ffmpeg_binary = ffmpeg_binary
        if model:
            self.default_model = model

    def check_available(self) -> tuple[bool, str]:
        exe = _resolve_executable(self.binary)
        if exe is None:
            return (False, f"Whisper CLI binary '{self.binary}' not found on PATH.")
        if self.flavor == "whisper-cpp" and _resolve_executable(self.ffmpeg_binary) is None:
            return (
                False,
                f"Required binary '{self.ffmpeg_binary}' not found on PATH for whisper-cpp.",
            )
        return (True, f"whisper-cli ready (flavor={self.flavor}, binary={exe})")

    def _run_subprocess(
        self,
        argv: list[str],
        *,
        timeout_seconds: int,
        label: str,
    ) -> subprocess.CompletedProcess[str]:
        try:
            proc = subprocess.run(
                argv,
                shell=False,
                timeout=timeout_seconds,
                capture_output=True,
                text=True,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TranscriberError(
                f"{label} timed out after {timeout_seconds}s"
            ) from exc
        except OSError as exc:
            raise TranscriberError(f"Failed to execute {label}: {exc}") from exc

        if proc.returncode != 0:
            stderr_tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise TranscriberError(
                f"{label} exited with code {proc.returncode}: {stderr_tail}"
            )
        return proc

    def transcribe(self, request: TranscribeRequest) -> TranscribeResult:
        if not request.media_path.is_file():
            raise TranscriberError(f"Media file does not exist: {request.media_path}")
        if self.flavor not in VALID_WHISPER_CLI_FLAVORS:
            raise TranscriberError(f"Unsupported whisper-cli flavor: {self.flavor!r}")

        exe = _resolve_executable(self.binary)
        if exe is None:
            raise TranscriberError(f"Whisper CLI binary '{self.binary}' not found.")

        request.temp_dir.mkdir(parents=True, exist_ok=True)
        effective_model = request.model or self.default_model
        media_resolved = str(request.media_path.resolve())
        started = time.monotonic()

        if self.flavor == "openai-whisper":
            argv = [
                exe,
                "--model",
                effective_model,
                "--output_format",
                "vtt",
                "--output_dir",
                str(request.temp_dir),
            ]
            if request.language:
                argv.extend(["--language", request.language])
            argv.extend(["--", media_resolved])
            self._run_subprocess(
                argv,
                timeout_seconds=request.timeout_seconds,
                label=f"openai-whisper ({request.video_id})",
            )
            subtitle_path = _find_output_subtitle(
                request.temp_dir,
                preferred_stems=(request.media_path.stem,),
            )
        else:
            ffmpeg_exe = _resolve_executable(self.ffmpeg_binary)
            if ffmpeg_exe is None:
                raise TranscriberError(
                    f"Required binary '{self.ffmpeg_binary}' not found for whisper-cpp."
                )
            wav_path = request.temp_dir / "audio.wav"
            ffmpeg_argv = [
                ffmpeg_exe,
                "-nostdin",
                "-y",
                "-i",
                media_resolved,
                "-ar",
                "16000",
                "-ac",
                "1",
                str(wav_path),
            ]
            self._run_subprocess(
                ffmpeg_argv,
                timeout_seconds=request.timeout_seconds,
                label=f"ffmpeg ({request.video_id})",
            )
            if not wav_path.is_file():
                raise TranscriberError(
                    f"ffmpeg did not produce expected WAV file at {wav_path}"
                )

            out_prefix = request.temp_dir / "transcript"
            argv = [
                exe,
                "-m",
                effective_model,
                "-osrt",
                "-of",
                str(out_prefix),
            ]
            if request.language:
                argv.extend(["-l", request.language])
            argv.extend(["--", str(wav_path)])
            self._run_subprocess(
                argv,
                timeout_seconds=request.timeout_seconds,
                label=f"whisper-cpp ({request.video_id})",
            )
            subtitle_path = _find_output_subtitle(
                request.temp_dir,
                preferred_stems=("transcript", wav_path.stem),
            )

        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        if subtitle_path is None:
            raise TranscriberError(
                f"whisper-cli produced no .vtt or .srt output in {request.temp_dir}"
            )

        cues = parse_subtitle_file(subtitle_path)
        return TranscribeResult(
            language=(request.language or "und").strip().lower() or "und",
            cues=tuple(cues),
            backend=self.name,
            model_name=effective_model,
            duration_ms=elapsed_ms,
        )


__all__ = ["WhisperCliTranscriber"]
