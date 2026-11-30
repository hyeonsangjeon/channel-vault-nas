"""Pure-stdlib VTT/SRT subtitle parsing, deduplication, coalescing, and rendering."""

from __future__ import annotations

import errno
import hashlib
import html
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from cvn_transcript_mcp.models import Cue, Segment

_TIMING_RE = re.compile(
    r"^(?P<start>(?:\d+:)?\d{1,2}:\d{1,2}(?:[.,]\d{1,3})?)"
    r"\s*-->\s*"
    r"(?P<end>(?:\d+:)?\d{1,2}:\d{1,2}(?:[.,]\d{1,3})?)"
    r"(?P<settings>.*)$"
)
_TS_PARTS_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:[.,](\d{1,3}))?$")
_INLINE_TIMESTAMP_RE = re.compile(r"<\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?>")
_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_MARKUP_TAG_RE = re.compile(
    r"</?(?:c|i|b|u|v|lang|ruby|rt|font)(?:\.[^>\s]+)?(?:\s+[^>]*)?>",
    re.IGNORECASE,
)
_ASS_OVERRIDE_RE = re.compile(r"\{\\[^}]+\}")
_WHITESPACE_RE = re.compile(r"\s+")

_VTT_HEADER_PREFIXES = ("WEBVTT", "KIND:", "LANGUAGE:", "X-TIMESTAMP-MAP")
_VTT_SKIP_BLOCK_PREFIXES = ("NOTE", "STYLE", "REGION")
_TRAILING_CLOSERS = "\"'”’)]」』》〉"
_SENTENCE_ENDINGS = (".", "?", "!", "。", "？", "！", "다.", "요.")

_ECHO_MAX_DURATION_MS = 50
_ROLLING_MAX_GAP_MS = 2_000


@dataclass(frozen=True)
class _RawCue:
    start_ms: int
    end_ms: int
    lines: tuple[str, ...]


def _parse_timestamp_ms(raw: str) -> int:
    match = _TS_PARTS_RE.match(raw.strip())
    if match is None:
        raise ValueError(f"Invalid subtitle timestamp: {raw!r}")
    hours_str, mins_str, secs_str, ms_str = match.groups()
    hours = int(hours_str) if hours_str is not None else 0
    minutes = int(mins_str)
    seconds = int(secs_str)
    millis = int((ms_str or "0").ljust(3, "0"))
    return ((hours * 3600 + minutes * 60 + seconds) * 1000) + millis


def _clean_cue_line(raw_line: str) -> str:
    text = _INLINE_TIMESTAMP_RE.sub("", raw_line)
    text = _BR_TAG_RE.sub(" ", text)
    text = _MARKUP_TAG_RE.sub("", text)
    text = _ASS_OVERRIDE_RE.sub("", text)
    text = html.unescape(text)
    text = text.replace("\u00a0", " ")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


def _is_vtt_skip_block_start(stripped: str) -> bool:
    upper = stripped.upper()
    for prefix in _VTT_SKIP_BLOCK_PREFIXES:
        if upper == prefix or upper.startswith(f"{prefix} ") or upper.startswith(f"{prefix}\t"):
            return True
    return False


def _is_vtt_header_line(stripped: str) -> bool:
    upper = stripped.upper()
    return any(upper.startswith(prefix) for prefix in _VTT_HEADER_PREFIXES)


def _extract_raw_cues(content: str, *, is_vtt: bool) -> list[_RawCue]:
    normalized = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    raw_cues: list[_RawCue] = []
    in_skip_block = False
    current_start: int | None = None
    current_end: int | None = None
    current_lines: list[str] = []

    def _flush() -> None:
        nonlocal current_start, current_end, current_lines
        if current_start is not None and current_end is not None:
            cleaned = [c for c in (_clean_cue_line(line) for line in current_lines) if c]
            if cleaned:
                raw_cues.append(
                    _RawCue(
                        start_ms=current_start,
                        end_ms=max(current_start, current_end),
                        lines=tuple(cleaned),
                    )
                )
        current_start = None
        current_end = None
        current_lines = []

    total_lines = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()

        if line == "":
            if in_skip_block:
                in_skip_block = False
            elif current_start is not None:
                _flush()
            continue

        if in_skip_block:
            continue

        if not stripped:
            # Whitespace-only lines (e.g. YouTube's single-space placeholder row
            # in 2-line rolling captions) stay inside the current cue rather than
            # prematurely terminating it.
            continue

        timing_match = _TIMING_RE.match(stripped)
        if timing_match is not None:
            if current_start is not None:
                _flush()
            current_start = _parse_timestamp_ms(timing_match.group("start"))
            current_end = _parse_timestamp_ms(timing_match.group("end"))
            current_lines = []
            continue

        if current_start is not None:
            # Handle malformed SRT/VTT missing blank line before next numeric cue index.
            if (
                not is_vtt
                and stripped.isdigit()
                and idx + 1 < total_lines
                and _TIMING_RE.match(lines[idx + 1].strip()) is not None
            ):
                _flush()
                continue
            current_lines.append(line)
            continue

        if is_vtt:
            if _is_vtt_skip_block_start(stripped):
                in_skip_block = True
                continue
            if _is_vtt_header_line(stripped):
                continue

        # Otherwise ignore standalone cue identifiers / SRT sequence numbers outside cue bodies.

    if current_start is not None:
        _flush()

    return raw_cues


def _strip_rolling_prefix(text: str, prefix: str) -> str | None:
    if not prefix:
        return None
    if text == prefix:
        return ""
    if text.startswith(prefix):
        remainder = text[len(prefix) :]
        if remainder and (remainder[0].isspace() or not remainder[0].isalnum()):
            return remainder.strip()
    return None


def _deduplicate_rolling_cues(raw_cues: Sequence[_RawCue]) -> list[Cue]:
    if not raw_cues:
        return []

    # Step 1: drop tiny echo cues (< 50ms) duplicating adjacent cue text.
    filtered: list[_RawCue] = []
    n = len(raw_cues)
    for idx, cue in enumerate(raw_cues):
        duration_ms = cue.end_ms - cue.start_ms
        if duration_ms < _ECHO_MAX_DURATION_MS:
            curr_full = " ".join(cue.lines)
            is_echo = False
            if idx > 0:
                prev = raw_cues[idx - 1]
                if cue.start_ms - prev.end_ms <= _ROLLING_MAX_GAP_MS and (
                    curr_full == " ".join(prev.lines) or curr_full == prev.lines[-1]
                ):
                    is_echo = True
            if not is_echo and idx + 1 < n:
                nxt = raw_cues[idx + 1]
                if nxt.start_ms - cue.end_ms <= _ROLLING_MAX_GAP_MS and (
                    curr_full == " ".join(nxt.lines) or curr_full == nxt.lines[0]
                ):
                    is_echo = True
            if is_echo:
                continue
        filtered.append(cue)

    # Step 2: strip repeated leading line overlaps and rolling prefixes.
    result: list[Cue] = []
    prev_end_ms: int | None = None
    prev_raw_lines: tuple[str, ...] = ()
    prev_raw_full = ""
    prev_emitted_lines: tuple[str, ...] = ()
    prev_emitted_full = ""

    for raw in filtered:
        raw_lines = raw.lines
        raw_full = " ".join(raw_lines)
        working = list(raw_lines)

        adjacent = prev_end_ms is not None and (raw.start_ms - prev_end_ms) <= _ROLLING_MAX_GAP_MS
        if adjacent:
            matched_overlap = 0
            max_k = min(len(prev_raw_lines), len(working))
            for k in range(max_k, 0, -1):
                if tuple(working[:k]) == prev_raw_lines[-k:]:
                    matched_overlap = k
                    break
            if matched_overlap > 0:
                working = working[matched_overlap:]
            elif prev_emitted_lines and working and working[0] == prev_emitted_lines[-1]:
                working = working[1:]

        text = " ".join(working).strip()
        if adjacent and text:
            for prefix in (prev_raw_full, prev_emitted_full):
                stripped = _strip_rolling_prefix(text, prefix)
                if stripped is not None:
                    text = stripped
                    break

        prev_raw_lines = raw_lines
        prev_raw_full = raw_full
        prev_end_ms = raw.end_ms

        if not text:
            continue

        result.append(
            Cue(
                seq=len(result),
                start_ms=raw.start_ms,
                end_ms=raw.end_ms,
                text=text,
            )
        )
        prev_emitted_lines = tuple(working) if working else (text,)
        prev_emitted_full = text

    return result


def parse_vtt(content: str) -> list[Cue]:
    """Parse WebVTT subtitle content into deduplicated, normalized cues."""
    raw_cues = _extract_raw_cues(content, is_vtt=True)
    return _deduplicate_rolling_cues(raw_cues)


def parse_srt(content: str) -> list[Cue]:
    """Parse SubRip (.srt) subtitle content into deduplicated, normalized cues."""
    raw_cues = _extract_raw_cues(content, is_vtt=False)
    return _deduplicate_rolling_cues(raw_cues)


def parse_subtitle_file(path: Path, fmt: str | None = None) -> list[Cue]:
    """Read and parse a ``.vtt`` or ``.srt`` subtitle file from disk."""
    resolved_fmt = (fmt or path.suffix).strip().lower().lstrip(".")
    if resolved_fmt not in {"vtt", "srt"}:
        raise ValueError(f"Unsupported subtitle format {resolved_fmt!r} for {path.name!r}")

    try:
        content = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        content = path.read_text(encoding="utf-8", errors="replace")

    if resolved_fmt == "vtt":
        return parse_vtt(content)
    return parse_srt(content)


def _ends_sentence(text: str) -> bool:
    trimmed = text.rstrip().rstrip(_TRAILING_CLOSERS).rstrip()
    if not trimmed:
        return False
    return trimmed.endswith(_SENTENCE_ENDINGS)


def coalesce_cues(
    cues: Sequence[Cue],
    *,
    max_window_ms: int = 30_000,
    max_chars: int = 450,
    silence_gap_ms: int = 2_500,
    min_sentence_break_chars: int = 120,
) -> list[Segment]:
    """Merge consecutive cues into semantic FTS5 search windows."""
    if not cues:
        return []

    segments: list[Segment] = []
    buf: list[Cue] = []
    buf_texts: list[str] = []
    buf_chars = 0
    buf_start_ms = 0
    buf_end_ms = 0

    def _flush() -> None:
        nonlocal buf, buf_texts, buf_chars, buf_start_ms, buf_end_ms
        if not buf:
            return
        segments.append(
            Segment(
                seq=len(segments),
                start_ms=buf_start_ms,
                end_ms=buf_end_ms,
                cue_start_seq=buf[0].seq,
                cue_end_seq=buf[-1].seq,
                text=" ".join(buf_texts),
            )
        )
        buf = []
        buf_texts = []
        buf_chars = 0
        buf_start_ms = 0
        buf_end_ms = 0

    for cue in cues:
        text = _WHITESPACE_RE.sub(" ", cue.text).strip()
        if not text:
            continue

        if buf:
            gap_ms = cue.start_ms - buf_end_ms
            projected_span_ms = max(buf_end_ms, cue.end_ms) - buf_start_ms
            projected_chars = buf_chars + 1 + len(text)
            if (
                gap_ms >= silence_gap_ms
                or projected_span_ms > max_window_ms
                or projected_chars > max_chars
            ):
                _flush()

        if not buf:
            buf_start_ms = cue.start_ms
            buf_end_ms = max(cue.start_ms, cue.end_ms)
            buf_chars = len(text)
        else:
            buf_end_ms = max(buf_end_ms, cue.end_ms)
            buf_chars += 1 + len(text)

        buf.append(cue)
        buf_texts.append(text)

        if buf_chars >= min_sentence_break_chars and _ends_sentence(text):
            _flush()

    _flush()
    return segments


def _format_cue_timestamp(ms: int, *, decimal_sep: str) -> str:
    clamped = max(0, int(ms))
    total_seconds, millis = divmod(clamped, 1000)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{decimal_sep}{millis:03d}"


def render_vtt(cues: Sequence[Cue]) -> str:
    """Render cues into a canonical WebVTT document."""
    if not cues:
        return "WEBVTT\n"
    blocks = ["WEBVTT"]
    for cue in cues:
        start_ts = _format_cue_timestamp(cue.start_ms, decimal_sep=".")
        end_ts = _format_cue_timestamp(max(cue.start_ms, cue.end_ms), decimal_sep=".")
        text = _WHITESPACE_RE.sub(" ", cue.text).strip()
        if not text:
            continue
        blocks.append(f"{start_ts} --> {end_ts}\n{text}")
    return "\n\n".join(blocks) + "\n"


def render_srt(cues: Sequence[Cue]) -> str:
    """Render cues into a canonical SubRip (.srt) document."""
    blocks: list[str] = []
    index = 1
    for cue in cues:
        text = _WHITESPACE_RE.sub(" ", cue.text).strip()
        if not text:
            continue
        start_ts = _format_cue_timestamp(cue.start_ms, decimal_sep=",")
        end_ts = _format_cue_timestamp(max(cue.start_ms, cue.end_ms), decimal_sep=",")
        blocks.append(f"{index}\n{start_ts} --> {end_ts}\n{text}")
        index += 1
    if not blocks:
        return ""
    return "\n\n".join(blocks) + "\n"


def write_sidecar_atomic(
    target_path: Path,
    cues: Sequence[Cue],
    fmt: str,
    *,
    overwrite: bool = False,
) -> bool:
    """Atomically write a rendered subtitle sidecar without clobbering existing files."""
    resolved_fmt = fmt.strip().lower().lstrip(".")
    if resolved_fmt == "vtt":
        payload = render_vtt(cues)
    elif resolved_fmt == "srt":
        payload = render_srt(cues)
    else:
        raise ValueError(f"Unsupported sidecar format: {fmt!r} (expected 'vtt' or 'srt')")

    if not overwrite and os.path.lexists(target_path):
        return False

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())

        if not overwrite:
            try:
                os.link(tmp_path, target_path)
                return True
            except FileExistsError:
                return False
            except OSError as exc:
                fallback_errnos = {errno.EPERM, errno.EXDEV}
                for attr in ("ENOTSUP", "EOPNOTSUPP"):
                    code = getattr(errno, attr, None)
                    if code is not None:
                        fallback_errnos.add(code)
                if exc.errno not in fallback_errnos:
                    raise
                if os.path.lexists(target_path):
                    return False
                os.replace(tmp_path, target_path)
                tmp_path = None
                return True

        os.replace(tmp_path, target_path)
        tmp_path = None
        return True
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def content_sha256(cues: Sequence[Cue]) -> str:
    """Compute a deterministic SHA-256 digest over normalized cue timestamps and text."""
    hasher = hashlib.sha256()
    for cue in cues:
        norm_text = _WHITESPACE_RE.sub(" ", cue.text).strip()
        hasher.update(f"{cue.start_ms}:{cue.end_ms}:{norm_text}\n".encode())
    return hasher.hexdigest()


__all__ = [
    "coalesce_cues",
    "content_sha256",
    "parse_srt",
    "parse_subtitle_file",
    "parse_vtt",
    "render_srt",
    "render_vtt",
    "write_sidecar_atomic",
]
