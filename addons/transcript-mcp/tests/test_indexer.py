"""Tests for incremental indexing, track precedence, transcription fallback, and pruning."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from cvn_transcript_mcp.config import AddonConfig
from cvn_transcript_mcp.indexer import _persist_generated_sidecar, run_index
from cvn_transcript_mcp.models import (
    SOURCE_KIND_AUTO,
    SOURCE_KIND_GENERATED_STT,
    SOURCE_KIND_MANUAL,
    Cue,
)
from cvn_transcript_mcp.scanner import discover_archive
from cvn_transcript_mcp.service import TranscriptQueryService
from cvn_transcript_mcp.store import TranscriptStore
from cvn_transcript_mcp.transcribers import (
    NoneTranscriber,
    TranscribeRequest,
    TranscriberError,
    create_transcriber,
    normalize_backend_name,
)
from cvn_transcript_mcp.transcribers.faster_whisper import FasterWhisperTranscriber
from cvn_transcript_mcp.transcribers.mlx_whisper import MlxWhisperTranscriber
from cvn_transcript_mcp.transcribers.whisper_cli import WhisperCliTranscriber

from .helpers import FakeTranscriber, create_video_folder


def _make_config(tmp_path: Path, **overrides: Any) -> AddonConfig:
    defaults: dict[str, Any] = {
        "download_dir": tmp_path / "downfolder",
        "metadata_dir": tmp_path / "metadata",
        "db_path": tmp_path / "metadata" / "transcripts.db",
        "app_db_path": None,
    }
    defaults.update(overrides)
    return AddonConfig(**defaults)


def test_run_index_incremental_skip_by_mtime_size_and_sha256(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    vdir = create_video_folder(
        download_dir,
        video_id="vid_inc",
        subtitles={
            "video.ko.vtt": (
                "WEBVTT\n\n"
                "00:00:00.000 --> 00:00:02.000\n"
                "안녕하세요 NAS 자막 테스트입니다.\n"
            )
        },
    )
    config = _make_config(tmp_path)

    # First pass indexes the track
    first = run_index(config)
    assert first.status == "completed"
    assert first.mode == "incremental"
    assert first.videos_scanned == 1
    assert first.tracks_indexed == 1
    assert first.tracks_skipped_unchanged == 0

    # Second pass skips via mtime + size signature
    second = run_index(config)
    assert second.tracks_indexed == 0
    assert second.tracks_skipped_unchanged == 1

    # Touch file mtime without changing parsed cue content -> skips via content_sha256
    sub_path = vdir / "video.ko.vtt"
    st = sub_path.stat()
    os.utime(sub_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    third = run_index(config)
    assert third.tracks_indexed == 0
    assert third.tracks_skipped_unchanged == 1

    # Actually modify subtitle text -> re-indexes
    sub_path.write_text(
        "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n수정된 자막 본문입니다.\n",
        encoding="utf-8",
    )
    fourth = run_index(config)
    assert fourth.tracks_indexed == 1
    assert fourth.tracks_skipped_unchanged == 0

    with TranscriptStore(config.db_path, read_only=True) as store:
        hits, _, _ = store.search_segments("수정된 자막")
        assert len(hits) == 1
        assert hits[0].video_id == "vid_inc"


def test_run_index_canonical_track_precedence(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    vdir = create_video_folder(
        download_dir,
        video_id="vid_prec",
        info_json={
            "id": "vid_prec",
            "title": "Precedence Test",
            "channel_id": "UC_prec",
            "channel": "Prec Channel",
            "upload_date": "20260501",
            "subtitles": {"ko": [{"ext": "vtt"}]},
            "automatic_captions": {"ko": [{"ext": "vtt"}]},
        },
        subtitles={
            "video.ko.auto.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n자동 자막\n",
            "video.ko.whisper.srt": "1\n00:00:00,000 --> 00:00:02,000\n위스퍼 자막\n",
        },
    )
    config = _make_config(tmp_path)

    # generated_stt beats auto
    run_index(config)
    with TranscriptStore(config.db_path, read_only=True) as store:
        sig = store.get_track_signature("vid_prec", "ko")
        assert sig is not None
        assert sig["source_kind"] == SOURCE_KIND_GENERATED_STT

    # Adding manual .srt beats generated_stt
    (vdir / "video.ko.srt").write_text(
        "1\n00:00:00,000 --> 00:00:02,000\n수동 SRT 자막\n",
        encoding="utf-8",
    )
    run_index(config)
    with TranscriptStore(config.db_path, read_only=True) as store:
        sig = store.get_track_signature("vid_prec", "ko")
        assert sig is not None
        assert sig["source_kind"] == SOURCE_KIND_MANUAL
        assert sig["source_format"] == "srt"

    # Adding manual .vtt tie-breaks over manual .srt
    (vdir / "video.ko.vtt").write_text(
        "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n수동 VTT 자막\n",
        encoding="utf-8",
    )
    run_index(config)
    with TranscriptStore(config.db_path, read_only=True) as store:
        sig = store.get_track_signature("vid_prec", "ko")
        assert sig is not None
        assert sig["source_kind"] == SOURCE_KIND_MANUAL
        assert sig["source_format"] == "vtt"


def test_run_index_dry_run_makes_zero_mutations(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    create_video_folder(
        download_dir,
        video_id="vid_with_sub",
        subtitles={"video.en.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nExisting sub\n"},
    )
    vdir_no_sub = create_video_folder(download_dir, video_id="vid_no_sub")
    gen_dir = tmp_path / "generated_subs"

    fake = FakeTranscriber()
    config = _make_config(
        tmp_path,
        write_sidecar="vtt",
        generated_subtitles_dir=gen_dir,
    )

    summary = run_index(config, transcriber=fake, dry_run=True)
    assert summary.run_id == 0
    assert summary.mode == "dry_run"
    assert summary.status == "completed"
    assert summary.videos_scanned == 2
    assert summary.tracks_indexed == 1
    assert summary.tracks_transcribed == 1
    assert len(fake.calls) == 0
    assert not config.db_path.exists()
    assert not gen_dir.exists()
    assert list(vdir_no_sub.glob("*.vtt")) == []


def test_run_index_transcription_limit_max_duration_and_sidecar_modes(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    vdir_1 = create_video_folder(download_dir, video_id="vid_01", duration_seconds=120)
    vdir_2 = create_video_folder(download_dir, video_id="vid_02", duration_seconds=150)
    create_video_folder(download_dir, video_id="vid_long", duration_seconds=900)

    # 1. max_duration_seconds skips vid_long; limit=1 caps transcription to 1 video;
    #    write_sidecar="none" stores DB-only generated_stt.
    fake = FakeTranscriber()
    config_db_only = _make_config(
        tmp_path,
        max_duration_seconds=300,
        write_sidecar="none",
    )
    s1 = run_index(config_db_only, transcriber=fake, limit=1)
    assert s1.tracks_transcribed == 1
    assert s1.transcription_skipped == 2  # vid_02 (limit) + vid_long (max_duration)
    assert [c.video_id for c in fake.calls] == ["vid_01"]
    assert list(vdir_1.glob("*.whisper.*")) == []

    # Re-running sidecar-only preserves DB-only generated_stt and skips re-transcription
    s2 = run_index(config_db_only, transcriber=None)
    assert s2.tracks_pruned == 0
    with TranscriptStore(config_db_only.db_path, read_only=True) as store:
        sig = store.get_track_signature("vid_01", "ko")
        assert sig is not None
        assert sig["source_kind"] == SOURCE_KIND_GENERATED_STT
        assert sig["source_relative_path"] is None

    # 2. write_sidecar="vtt" with generated_subtitles_dir keeps download_dir clean!
    gen_dir = tmp_path / "generated_subs"
    config_gen = _make_config(
        tmp_path,
        max_duration_seconds=300,
        write_sidecar="vtt",
        generated_subtitles_dir=gen_dir,
    )
    s3 = run_index(config_gen, transcriber=fake)
    assert s3.tracks_transcribed == 1  # only vid_02 (vid_01 already in DB, vid_long > max_duration)
    assert [c.video_id for c in fake.calls] == ["vid_01", "vid_02"]
    assert list(vdir_2.glob("*.whisper.*")) == []  # download_dir untouched!
    written_vtts = list(gen_dir.rglob("*.whisper.vtt"))
    assert len(written_vtts) == 1
    assert written_vtts[0].name == "video.ko.whisper.vtt"

    # Next pass discovers the generated sidecar and skips unchanged without calling STT again
    s4 = run_index(config_gen, transcriber=fake)
    assert s4.tracks_transcribed == 0
    assert s4.tracks_skipped_unchanged == 1
    assert len(fake.calls) == 2

    # 3. write_sidecar="srt" beside media when generated_subtitles_dir is None
    vdir_3 = create_video_folder(download_dir, video_id="vid_03", duration_seconds=60)
    config_beside = _make_config(tmp_path, write_sidecar="srt")
    s5 = run_index(config_beside, transcriber=fake, video_id="vid_03")
    assert s5.tracks_transcribed == 1
    assert (vdir_3 / "video.ko.whisper.srt").is_file()


def test_run_index_failure_cache_skip_and_retry_failed(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    create_video_folder(download_dir, video_id="vid_fail", duration_seconds=60)
    create_video_folder(download_dir, video_id="vid_ok", duration_seconds=60)
    config = _make_config(tmp_path)

    fake = FakeTranscriber(fail_video_ids={"vid_fail"})
    first = run_index(config, transcriber=fake)
    assert first.errors_count == 1
    assert first.tracks_transcribed == 1  # batch continued to vid_ok!
    assert first.status == "completed_with_errors"
    assert [c.video_id for c in fake.calls] == ["vid_fail", "vid_ok"]

    # Second run skips cached failure without invoking transcriber
    second = run_index(config, transcriber=fake)
    assert second.errors_count == 0
    assert second.transcription_skipped == 1
    assert len(fake.calls) == 2

    # Fix failure and pass retry_failed=True -> succeeds and clears failure cache
    fake.fail_video_ids.clear()
    third = run_index(config, transcriber=fake, retry_failed=True)
    assert third.errors_count == 0
    assert third.tracks_transcribed == 1
    assert third.status == "completed"
    with TranscriptStore(config.db_path, read_only=True) as store:
        assert store.get_stats().failed_transcription_count == 0


def test_run_index_scoped_vs_full_pruning_and_rebuild(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    vdir_a = create_video_folder(
        download_dir,
        channel_id="UC_A",
        video_id="vid_a",
        subtitles={"video.en.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nChannel A\n"},
    )
    vdir_b = create_video_folder(
        download_dir,
        channel_id="UC_B",
        video_id="vid_b",
        subtitles={"video.en.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nChannel B\n"},
    )
    config = _make_config(tmp_path)

    run_index(config)
    with TranscriptStore(config.db_path, read_only=True) as store:
        assert store.get_stats().video_count == 2

    # Delete vid_b from disk, then run a TARGETED scan for UC_A -> must NOT prune vid_b!
    shutil.rmtree(vdir_b)
    targeted_summary = run_index(config, channel_id="UC_A")
    assert targeted_summary.mode == "targeted"
    assert targeted_summary.videos_pruned == 0
    with TranscriptStore(config.db_path, read_only=True) as store:
        assert store.get_stats().video_count == 2

    # Targeted limit scan must also NOT prune missing videos
    limit_summary = run_index(config, limit=1)
    assert limit_summary.videos_pruned == 0

    # Unfiltered full scan DOES prune vid_b and orphan channel UC_B
    full_summary = run_index(config)
    assert full_summary.videos_pruned == 1
    with TranscriptStore(config.db_path, read_only=True) as store:
        stats = store.get_stats()
        assert stats.video_count == 1
        assert stats.channel_count == 1

    # Removing a disk sidecar prunes its track and clears has_transcript
    (vdir_a / "video.en.vtt").unlink()
    prune_track = run_index(config)
    assert prune_track.tracks_pruned == 1
    with TranscriptStore(config.db_path, read_only=True) as store:
        stats = store.get_stats()
        assert stats.track_count == 0
        assert stats.videos_without_transcript == 1

    # Rebuild re-initializes schema cleanly
    (vdir_a / "video.en.auto.vtt").write_text(
        "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nRebuilt text\n",
        encoding="utf-8",
    )
    rebuilt = run_index(config, rebuild=True)
    assert rebuilt.mode == "rebuild"
    assert rebuilt.tracks_indexed == 1
    with TranscriptStore(config.db_path, read_only=True) as store:
        sig = store.get_track_signature("vid_a", "en")
        assert sig is not None
        assert sig["source_kind"] == SOURCE_KIND_AUTO


def test_transcriber_factory_aliases_and_backends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert normalize_backend_name("mlx-whisper") == "mlx"
    assert normalize_backend_name("MLX") == "mlx"
    assert normalize_backend_name("faster-whisper") == "faster-whisper"
    assert normalize_backend_name("whisper-cli") == "whisper-cli"
    assert normalize_backend_name("none") == "none"

    none_tx = create_transcriber("none")
    assert isinstance(none_tx, NoneTranscriber)
    assert none_tx.check_available() == (True, "sidecar-only mode")
    with pytest.raises(TranscriberError):
        none_tx.transcribe(
            TranscribeRequest(
                media_path=tmp_path / "video.mp4",
                video_id="v1",
                language=None,
                model="",
                timeout_seconds=10,
                temp_dir=tmp_path,
            )
        )

    mlx_alias = create_transcriber("mlx-whisper")
    assert isinstance(mlx_alias, MlxWhisperTranscriber)
    assert mlx_alias.name == "mlx"

    fw = create_transcriber("faster-whisper")
    assert isinstance(fw, FasterWhisperTranscriber)
    assert fw.name == "faster-whisper"

    with pytest.raises(ValueError, match="Unsupported whisper-cli flavor"):
        WhisperCliTranscriber(flavor="invalid-flavor")

    # Mocked WhisperCliTranscriber (whisper-cpp flavor) verifies shell=False, '--', and ffmpeg WAV
    media_file = tmp_path / "video.mp4"
    media_file.write_bytes(b"mp4-bytes")
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_whisper_cpp = tmp_path / "whisper-cli"
    fake_whisper_cpp.write_text("#!/bin/sh\n", encoding="utf-8")

    captured_calls: list[tuple[list[str], bool]] = []

    def _fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_calls.append((list(argv), bool(kwargs.get("shell", False))))
        if argv[0] == str(fake_ffmpeg):
            Path(argv[-1]).write_bytes(b"RIFF-fake-wav")
        else:
            out_prefix = Path(argv[argv.index("-of") + 1])
            out_prefix.with_suffix(".srt").write_text(
                "1\n00:00:00,000 --> 00:00:02,000\nCLI transcribed line\n",
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    cli_tx = WhisperCliTranscriber(
        flavor="whisper-cpp",
        binary=str(fake_whisper_cpp),
        ffmpeg_binary=str(fake_ffmpeg),
    )
    assert cli_tx.check_available()[0] is True
    res = cli_tx.transcribe(
        TranscribeRequest(
            media_path=media_file,
            video_id="vid_cli",
            language="en",
            model="ggml-small.bin",
            timeout_seconds=30,
            temp_dir=tmp_path / "work",
        )
    )
    assert res.backend == "whisper-cli"
    assert res.language == "en"
    assert len(res.cues) == 1
    assert res.cues[0].text == "CLI transcribed line"
    assert len(captured_calls) == 2
    assert captured_calls[0][1] is False
    assert "-nostdin" in captured_calls[0][0]
    assert "-ar" in captured_calls[0][0] and "16000" in captured_calls[0][0]
    assert captured_calls[1][1] is False
    assert "--" in captured_calls[1][0]

    # Mocked MlxWhisperTranscriber verifies lazy import & segment mapping
    fake_mlx_module = types.ModuleType("mlx_whisper")
    fake_mlx_module.transcribe = lambda path, **kw: {  # type: ignore[attr-defined]
        "language": "ko",
        "segments": [{"start": 0.0, "end": 1.5, "text": " MLX 테스트 "}],
    }
    monkeypatch.setitem(sys.modules, "mlx_whisper", fake_mlx_module)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg")
    mlx_res = mlx_alias.transcribe(
        TranscribeRequest(
            media_path=media_file,
            video_id="vid_mlx",
            language=None,
            model="mlx-community/whisper-large-v3-turbo",
            timeout_seconds=30,
            temp_dir=tmp_path / "work_mlx",
        )
    )
    assert mlx_res.backend == "mlx"
    assert mlx_res.language == "ko"
    assert len(mlx_res.cues) == 1
    assert mlx_res.cues[0].text == "MLX 테스트"

    # Mocked FasterWhisperTranscriber verifies lazy import, vad_filter=True, and cue mapping
    captured_fw_kwargs: dict[str, Any] = {}

    class _FakeSeg:
        def __init__(self, start: float, end: float, text: str) -> None:
            self.start = start
            self.end = end
            self.text = text

    class _FakeInfo:
        language = "en"

    class _FakeWhisperModel:
        def __init__(self, model_name: str, *, device: str, compute_type: str) -> None:
            captured_fw_kwargs["init"] = (model_name, device, compute_type)

        def transcribe(self, path: str, **kwargs: Any) -> tuple[list[_FakeSeg], _FakeInfo]:
            captured_fw_kwargs["transcribe"] = kwargs
            return ([_FakeSeg(0.25, 1.75, " Faster whisper line ")], _FakeInfo())

    fake_fw_module = types.ModuleType("faster_whisper")
    fake_fw_module.WhisperModel = _FakeWhisperModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_fw_module)
    fw_res = fw.transcribe(
        TranscribeRequest(
            media_path=media_file,
            video_id="vid_fw",
            language=None,
            model="small",
            timeout_seconds=30,
            temp_dir=tmp_path / "work_fw",
        )
    )
    assert fw_res.backend == "faster-whisper"
    assert fw_res.language == "en"
    assert fw_res.cues[0].start_ms == 250
    assert fw_res.cues[0].end_ms == 1750
    assert fw_res.cues[0].text == "Faster whisper line"
    assert captured_fw_kwargs["init"] == ("small", "cpu", "int8")
    assert captured_fw_kwargs["transcribe"]["vad_filter"] is True

    # Mocked WhisperCliTranscriber (openai-whisper flavor) verifies shell=False and '--'
    oai_calls: list[tuple[list[str], bool]] = []
    fake_oai_bin = tmp_path / "whisper"
    fake_oai_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    def _fake_oai_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        oai_calls.append((list(argv), bool(kwargs.get("shell", False))))
        out_dir = Path(argv[argv.index("--output_dir") + 1])
        (out_dir / f"{media_file.stem}.vtt").write_text(
            "WEBVTT\n\n00:00:00.000 --> 00:00:01.200\nOpenAI CLI line\n",
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_oai_run)
    oai_tx = WhisperCliTranscriber(flavor="openai-whisper", binary=str(fake_oai_bin))
    oai_res = oai_tx.transcribe(
        TranscribeRequest(
            media_path=media_file,
            video_id="vid_oai",
            language="ko",
            model="small",
            timeout_seconds=30,
            temp_dir=tmp_path / "work_oai",
        )
    )
    assert oai_res.cues[0].text == "OpenAI CLI line"
    assert oai_calls[0][1] is False
    assert "--" in oai_calls[0][0]


def test_run_index_transcribe_specific_language_and_dry_run_against_existing_db(
    tmp_path: Path,
) -> None:
    download_dir = tmp_path / "downfolder"
    create_video_folder(
        download_dir,
        video_id="vid_bilingual",
        subtitles={"video.en.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nEnglish track\n"},
    )
    config = _make_config(tmp_path, transcribe_language="ko")
    fake = FakeTranscriber(default_language="ko")

    # Video has 'en' but lacks requested 'ko' -> transcribes 'ko' alongside 'en'
    first = run_index(config, transcriber=fake)
    assert first.tracks_indexed == 1
    assert first.tracks_transcribed == 1
    with TranscriptStore(config.db_path, read_only=True) as store:
        tx = store.get_video_transcript("vid_bilingual")
        assert tx is not None
        assert set(tx["available_languages"]) == {"en", "ko"}

    # Dry-run against existing DB reports unchanged skip & 0 transcriptions without mutating DB
    before_bytes = config.db_path.read_bytes()
    dry = run_index(config, transcriber=fake, dry_run=True)
    assert dry.run_id == 0
    assert dry.mode == "dry_run"
    assert dry.tracks_skipped_unchanged == 1
    assert dry.tracks_transcribed == 0
    assert len(fake.calls) == 1
    assert config.db_path.read_bytes() == before_bytes


def test_run_index_redacts_host_paths_in_status_and_failure_records(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    vdir = create_video_folder(download_dir, video_id="vid_secret_err", duration_seconds=60)
    media_path = vdir / "video.mp4"
    config = _make_config(tmp_path)

    fake = FakeTranscriber(
        fail_video_ids={"vid_secret_err"},
        fail_messages={
            "vid_secret_err": (
                f"Failed decoding '{media_path}' with temp /tmp/cvn-secret/a.wav "
                "and host /Users/alice/private/vault.mp4"
            )
        },
    )
    summary = run_index(config, transcriber=fake)
    assert summary.errors_count == 1
    assert summary.status == "completed_with_errors"
    joined_samples = " ".join(summary.error_samples)
    assert str(tmp_path) not in joined_samples
    assert "/Users/alice" not in joined_samples
    assert "/tmp/cvn-secret" not in joined_samples

    service = TranscriptQueryService(config.db_path)
    status = service.get_index_status()
    status_blob = str(status)
    assert str(tmp_path) not in status_blob
    assert "/Users/alice" not in status_blob
    assert "/tmp/cvn-secret" not in status_blob

    with TranscriptStore(config.db_path, read_only=True) as store:
        row = store._get_conn().execute(
            "SELECT error_message FROM transcription_failures WHERE video_id = ?",
            ("vid_secret_err",),
        ).fetchone()
        assert row is not None
        assert str(tmp_path) not in str(row["error_message"])
        assert "/Users/alice" not in str(row["error_message"])


def test_invalid_language_traversal_rejected_in_sidecar_and_indexer(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    create_video_folder(download_dir, video_id="vid_lang_bad", duration_seconds=60)
    config = _make_config(tmp_path, write_sidecar="vtt")

    discovered = discover_archive(download_dir)
    assert len(discovered) == 1
    cues = [Cue(seq=0, start_ms=0, end_ms=1000, text="hello")]
    with pytest.raises(TranscriberError, match="Invalid transcript language tag"):
        _persist_generated_sidecar(config, discovered[0], "../../escape", cues)

    fake = FakeTranscriber(default_language="../../escape")
    summary = run_index(config, transcriber=fake)
    assert summary.errors_count == 1
    assert summary.tracks_transcribed == 0
    assert list(tmp_path.rglob("*escape*")) == []
    with TranscriptStore(config.db_path, read_only=True) as store:
        assert store.get_video_languages("vid_lang_bad") == set()


def test_run_index_readonly_sidecar_dir_fails_fast_before_transcriber(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    download_dir = tmp_path / "downfolder"
    vdir = create_video_folder(download_dir, video_id="vid_ro_dir", duration_seconds=60)
    config = _make_config(tmp_path, write_sidecar="vtt")
    fake = FakeTranscriber()

    original_mode = vdir.stat().st_mode
    vdir.chmod(0o555)
    try:
        # Handle root environments where CAP_DAC_OVERRIDE ignores 0555 in os.access.
        if os.access(vdir, os.W_OK):
            real_access = os.access
            monkeypatch.setattr(
                os,
                "access",
                lambda p, m: False if Path(p).resolve() == vdir.resolve() else real_access(p, m),
            )

        summary = run_index(config, transcriber=fake)
    finally:
        vdir.chmod(original_mode)

    assert len(fake.calls) == 0
    assert summary.tracks_transcribed == 0
    assert summary.errors_count == 1
    assert summary.status == "completed_with_errors"
    assert "--generated-subtitles-dir" in summary.error_samples[0]
    assert "CVN_GENERATED_SUBTITLES_DIR" in summary.error_samples[0]
    with TranscriptStore(config.db_path, read_only=True) as store:
        assert store.get_stats().failed_transcription_count == 0


def test_create_transcriber_forwards_device_and_compute_type_to_faster_whisper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _make_config(
        tmp_path,
        transcribe_backend="faster-whisper",
        transcribe_model="large-v3",
        transcribe_device="cuda",
        transcribe_compute_type="float16",
    )
    tx = create_transcriber(config)
    assert isinstance(tx, FasterWhisperTranscriber)
    assert tx.default_model == "large-v3"
    assert tx.device == "cuda"
    assert tx.compute_type == "float16"

    captured: dict[str, Any] = {}

    class _FakeSeg:
        start = 0.0
        end = 1.0
        text = "GPU test"

    class _FakeInfo:
        language = "en"

    class _FakeWhisperModel:
        def __init__(self, model_name: str, *, device: str, compute_type: str) -> None:
            captured["init"] = (model_name, device, compute_type)

        def transcribe(self, path: str, **kwargs: Any) -> tuple[list[_FakeSeg], _FakeInfo]:
            return ([_FakeSeg()], _FakeInfo())

    fake_fw_module = types.ModuleType("faster_whisper")
    fake_fw_module.WhisperModel = _FakeWhisperModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_fw_module)

    media_file = tmp_path / "video.mp4"
    media_file.write_bytes(b"mp4")
    tx.transcribe(
        TranscribeRequest(
            media_path=media_file,
            video_id="vid_gpu",
            language=None,
            model="large-v3",
            timeout_seconds=30,
            temp_dir=tmp_path,
        )
    )
    assert captured["init"] == ("large-v3", "cuda", "float16")
