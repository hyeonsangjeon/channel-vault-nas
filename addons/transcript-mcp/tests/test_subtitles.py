"""Tests for VTT/SRT parsing, YouTube rolling dedup, coalescing, and atomic sidecar writing."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from cvn_transcript_mcp.models import Cue
from cvn_transcript_mcp.subtitles import (
    coalesce_cues,
    content_sha256,
    parse_srt,
    parse_subtitle_file,
    parse_vtt,
    render_srt,
    render_vtt,
    write_sidecar_atomic,
)


def test_parse_vtt_youtube_rolling_captions_dedup_and_tag_cleanup() -> None:
    raw_vtt = (
        "\ufeffWEBVTT\n"
        "Kind: captions\n"
        "Language: ko\n\n"
        "NOTE auto generated captions\n"
        "multi-line comment block\n\n"
        "STYLE\n"
        "::cue { color: white; }\n\n"
        "REGION\n"
        "id:r1\n"
        "width:50%\n\n"
        "00:00:00.000 --> 00:00:02.000 align:start position:0%\n"
        " \n"
        "안녕<00:00:00.500><c> 하세요</c><00:00:01.000><c.colorCCCCCC> 여러분</c>\n\n"
        "00:00:02.000 --> 00:00:02.010 align:start position:0%\n"
        "안녕 하세요 여러분\n"
        " \n\n"
        "00:00:02.010 --> 00:00:04.500 align:start position:0%\n"
        "안녕 하세요 여러분\n"
        "<v Host>오늘은<00:00:03.000><c> NAS &amp; Docker</c></v>\n\n"
        "00:00:04.500 --> 00:00:04.510 align:start position:0%\n"
        "오늘은 NAS &amp; Docker\n\n"
        "00:00:04.510 --> 00:00:07.000 align:start position:0%\n"
        "오늘은 NAS &amp; Docker\n"
        "백업을 <i>테스트</i>합니다 &lt;b&gt;literal&lt;/b&gt;\n"
    )

    cues = parse_vtt(raw_vtt)

    assert [c.seq for c in cues] == [0, 1, 2]
    assert cues[0].start_ms == 0
    assert cues[0].end_ms == 2_000
    assert cues[0].text == "안녕 하세요 여러분"
    assert cues[1].start_ms == 2_010
    assert cues[1].end_ms == 4_500
    assert cues[1].text == "오늘은 NAS & Docker"
    assert cues[2].start_ms == 4_510
    assert cues[2].end_ms == 7_000
    assert cues[2].text == "백업을 테스트합니다 <b>literal</b>"


def test_parse_vtt_progressive_single_line_rolling_prefix_and_word_boundary_safety() -> None:
    raw_vtt = (
        "WEBVTT\n\n"
        "00:00.000 --> 00:01.000\n"
        "Hello\n\n"
        "00:01.000 --> 00:02.000\n"
        "Hello world\n\n"
        "00:02.000 --> 00:03.000\n"
        "Hello world today\n\n"
        "00:03.100 --> 00:04.000\n"
        "네\n\n"
        "00:04.200 --> 00:06.000\n"
        "네트워크 설정을 확인합니다\n\n"
        "00:20.000 --> 00:21.000\n"
        "네\n"
    )

    cues = parse_vtt(raw_vtt)
    assert [c.text for c in cues] == [
        "Hello",
        "world",
        "today",
        "네",
        "네트워크 설정을 확인합니다",
        "네",
    ]
    assert [c.seq for c in cues] == list(range(6))


def test_parse_srt_and_html_entities_and_missing_blank_line() -> None:
    raw_srt = (
        "\ufeff1\r\n"
        "00:00:01,250 --> 00:00:03,750\r\n"
        "{\\an8}<b>Channel Vault</b> &amp; &#39;Archive&#39;\r\n"
        "Second line\r\n"
        "2\r\n"
        "00:00:04,000 --> 00:00:06,500\r\n"
        "<u>Underline</u> and &gt; 100GB\r\n"
    )

    cues = parse_srt(raw_srt)
    assert len(cues) == 2
    assert cues[0] == Cue(
        seq=0,
        start_ms=1_250,
        end_ms=3_750,
        text="Channel Vault & 'Archive' Second line",
    )
    assert cues[1] == Cue(
        seq=1,
        start_ms=4_000,
        end_ms=6_500,
        text="Underline and > 100GB",
    )


def test_parse_subtitle_file_dispatch_and_invalid_format(tmp_path: Path) -> None:
    srt_file = tmp_path / "video.en.srt"
    srt_file.write_text("1\n00:00:00,000 --> 00:00:01,500\nHello SRT\n", encoding="utf-8")
    vtt_file = tmp_path / "video.en.vtt"
    vtt_file.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nHello VTT\n", encoding="utf-8")

    assert parse_subtitle_file(srt_file)[0].text == "Hello SRT"
    assert parse_subtitle_file(vtt_file)[0].text == "Hello VTT"

    bad_file = tmp_path / "video.ass"
    bad_file.write_text("not supported", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported subtitle format"):
        parse_subtitle_file(bad_file)


def test_coalesce_cues_breaks_on_silence_duration_chars_and_korean_sentence() -> None:
    # 1. Silence gap break (>= 2500ms)
    cues_gap = [
        Cue(seq=0, start_ms=0, end_ms=1_000, text="first utterance"),
        Cue(seq=1, start_ms=1_200, end_ms=2_000, text="still same window"),
        Cue(seq=2, start_ms=4_600, end_ms=5_500, text="after long pause"),
    ]
    segs_gap = coalesce_cues(cues_gap, silence_gap_ms=2_500)
    assert len(segs_gap) == 2
    assert segs_gap[0].cue_start_seq == 0
    assert segs_gap[0].cue_end_seq == 1
    assert segs_gap[0].start_ms == 0
    assert segs_gap[0].end_ms == 2_000
    assert segs_gap[0].text == "first utterance still same window"
    assert segs_gap[1].cue_start_seq == 2
    assert segs_gap[1].cue_end_seq == 2
    assert segs_gap[1].start_ms == 4_600

    # 2. Max window duration break (> 30_000ms)
    cues_dur = [
        Cue(seq=0, start_ms=0, end_ms=15_000, text="part one"),
        Cue(seq=1, start_ms=15_500, end_ms=29_000, text="part two"),
        Cue(seq=2, start_ms=29_500, end_ms=32_000, text="part three"),
    ]
    segs_dur = coalesce_cues(cues_dur, max_window_ms=30_000)
    assert len(segs_dur) == 2
    assert segs_dur[0].cue_end_seq == 1
    assert segs_dur[1].cue_start_seq == 2

    # 3. Char limit break (> max_chars)
    cues_chars = [
        Cue(seq=0, start_ms=0, end_ms=1_000, text="a" * 250),
        Cue(seq=1, start_ms=1_100, end_ms=2_000, text="b" * 250),
    ]
    segs_chars = coalesce_cues(cues_chars, max_chars=450)
    assert len(segs_chars) == 2

    # 4. Early Korean sentence boundary break once >= min_sentence_break_chars
    korean_chunk = (
        "채널 볼트 로컬 아카이브 시스템에서 자막을 검색하고 "
        "타임스탬프 인용을 만드는 방법을 자세히 설명합니다"
    )
    cues_ko = [
        Cue(seq=0, start_ms=0, end_ms=2_000, text=korean_chunk),
        Cue(seq=1, start_ms=2_100, end_ms=4_000, text=korean_chunk + " 실제로 매우 빠릅니다."),
        Cue(seq=2, start_ms=4_100, end_ms=6_000, text="다음 주제로 넘어가겠습니다."),
    ]
    segs_ko = coalesce_cues(cues_ko, min_sentence_break_chars=120)
    assert len(segs_ko) == 2
    assert segs_ko[0].cue_start_seq == 0
    assert segs_ko[0].cue_end_seq == 1
    assert segs_ko[0].text.endswith("빠릅니다.")
    assert segs_ko[1].cue_start_seq == 2
    assert segs_ko[1].text == "다음 주제로 넘어가겠습니다."


def test_render_roundtrip_sha256_and_atomic_sidecar_no_overwrite(tmp_path: Path) -> None:
    cues = [
        Cue(seq=0, start_ms=500, end_ms=2_750, text="안녕하세요 첫 문장입니다."),
        Cue(seq=1, start_ms=3_000, end_ms=5_125, text="Second line here."),
    ]

    vtt_text = render_vtt(cues)
    srt_text = render_srt(cues)
    assert parse_vtt(vtt_text) == cues
    assert parse_srt(srt_text) == cues
    assert content_sha256(parse_vtt(vtt_text)) == content_sha256(parse_srt(srt_text))

    target = tmp_path / "nested" / "video.ko.whisper.vtt"
    assert write_sidecar_atomic(target, cues, "vtt", overwrite=False) is True
    assert target.is_file()
    assert list(target.parent.glob("*.tmp")) == []

    # Never overwrite when overwrite=False
    other_cues = [Cue(seq=0, start_ms=0, end_ms=1_000, text="SHOULD NOT OVERWRITE")]
    assert write_sidecar_atomic(target, other_cues, "vtt", overwrite=False) is False
    assert parse_subtitle_file(target) == cues

    # Overwrite only when explicitly requested
    assert write_sidecar_atomic(target, other_cues, "vtt", overwrite=True) is True
    assert parse_subtitle_file(target) == other_cues


def test_write_sidecar_atomic_does_not_clobber_dangling_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cues = [Cue(seq=0, start_ms=0, end_ms=1_500, text="Should not clobber dangling link.")]
    missing_victim = tmp_path / "nonexistent_victim.vtt"
    dangling_link = tmp_path / "video.en.whisper.vtt"
    os.symlink(missing_victim, dangling_link)

    assert not dangling_link.exists()
    assert os.path.lexists(dangling_link)

    # 1. Default atomic os.link path refuses to clobber dangling symlink.
    assert write_sidecar_atomic(dangling_link, cues, "vtt", overwrite=False) is False
    assert os.path.islink(dangling_link)
    assert not missing_victim.exists()
    assert list(tmp_path.glob("*.tmp")) == []

    # 2. Fallback path (filesystems without hardlink support) also refuses dangling symlink
    #    and writes cleanly to a brand-new path.
    def _fail_link(src: object, dst: object) -> None:
        raise OSError(errno.EOPNOTSUPP, "hardlinks unsupported")

    monkeypatch.setattr(os, "link", _fail_link)
    assert write_sidecar_atomic(dangling_link, cues, "vtt", overwrite=False) is False
    assert os.path.islink(dangling_link)
    assert not missing_victim.exists()

    fresh_target = tmp_path / "fresh.en.whisper.vtt"
    assert write_sidecar_atomic(fresh_target, cues, "vtt", overwrite=False) is True
    assert parse_subtitle_file(fresh_target) == cues
    assert list(tmp_path.glob("*.tmp")) == []
