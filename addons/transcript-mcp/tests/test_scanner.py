"""Tests for archive scanning, security guards, subtitle precedence, and app.db enrichment."""

from __future__ import annotations

import json
import os
from pathlib import Path

from cvn_transcript_mcp.models import (
    SOURCE_KIND_AUTO,
    SOURCE_KIND_GENERATED_STT,
    SOURCE_KIND_MANUAL,
    SOURCE_KIND_UNKNOWN,
)
from cvn_transcript_mcp.scanner import discover_archive, select_canonical_subtitles

from .helpers import create_app_db, create_video_folder


def test_discover_archive_canonical_layout_and_subtitle_classification(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    info_payload = {
        "id": "vid101",
        "title": "NAS Backup Deep Dive",
        "channel_id": "UCmLADXQtWVuzOnOK5TNrWaw",
        "channel": "wingnut987S",
        "uploader_id": "@wingnut987s4",
        "upload_date": "20260530",
        "duration": 612.4,
        "webpage_url": "https://www.youtube.com/watch?v=vid101",
        "subtitles": {"ko": [{"ext": "vtt"}]},
        "automatic_captions": {"en": [{"ext": "vtt"}], "ko": [{"ext": "vtt"}]},
    }
    create_video_folder(
        download_dir,
        channel_id="UCmLADXQtWVuzOnOK5TNrWaw",
        channel_handle="@wingnut987s4",
        channel_title="wingnut987S",
        video_id="vid101",
        title="NAS Backup Deep Dive",
        upload_date="2026-05-30",
        info_json=info_payload,
        subtitles={
            "video.ko.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n한국어 수동 자막\n",
            "video.ko.srt": "1\n00:00:00,000 --> 00:00:02,000\n한국어 SRT\n",
            "video.en.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nAuto English\n",
            "video.en-US.srt": "1\n00:00:00,000 --> 00:00:02,000\nUnknown US\n",
            "video.ja.whisper.srt": "1\n00:00:00,000 --> 00:00:02,000\nWhisper JA\n",
            "video.fr.auto.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nAuto FR\n",
        },
    )

    videos = discover_archive(download_dir)
    assert len(videos) == 1
    video = videos[0]
    assert video.video_id == "vid101"
    assert video.channel_id == "UCmLADXQtWVuzOnOK5TNrWaw"
    assert video.channel_handle == "@wingnut987s4"
    assert video.channel_title == "wingnut987S"
    assert video.upload_date == "2026-05-30"
    assert video.duration_seconds == 612
    assert video.primary_media_relative_path is not None
    assert video.primary_media_relative_path.endswith("video.mp4")
    assert video.info_json_relative_path is not None
    assert video.info_json_relative_path.endswith("video.info.json")

    by_name = {c.absolute_path.name: c for c in video.subtitles}
    assert by_name["video.ko.vtt"].source_kind == SOURCE_KIND_MANUAL
    assert by_name["video.ko.srt"].source_kind == SOURCE_KIND_MANUAL
    assert by_name["video.en.vtt"].source_kind == SOURCE_KIND_AUTO
    assert by_name["video.en-US.srt"].language == "en-us"
    assert by_name["video.en-US.srt"].source_kind == SOURCE_KIND_UNKNOWN
    assert by_name["video.ja.whisper.srt"].language == "ja"
    assert by_name["video.ja.whisper.srt"].source_kind == SOURCE_KIND_GENERATED_STT
    assert by_name["video.fr.auto.vtt"].language == "fr"
    assert by_name["video.fr.auto.vtt"].source_kind == SOURCE_KIND_AUTO

    winners = select_canonical_subtitles(video.subtitles)
    assert winners["ko"].source_format == "vtt"
    assert winners["ko"].source_kind == SOURCE_KIND_MANUAL


def test_discover_archive_folder_anchor_fallback_and_flat_folders(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"

    # Missing info.json under channels/
    create_video_folder(
        download_dir,
        channel_id="UCfallback01",
        channel_handle="@fallback",
        video_id="vid_no_info",
        title="Fallback Video Title",
        upload_date=None,
        info_json=False,
        subtitles={"video.ko.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhello\n"},
    )

    # Malformed info.json in flat video folder directly under download_dir
    flat_dir = create_video_folder(
        download_dir,
        video_id="vid_flat",
        title="Flat Folder Video",
        upload_date="2026-04-01",
        info_json=False,
        flat=True,
    )
    (flat_dir / "video.info.json").write_text("{corrupt-json", encoding="utf-8")

    videos = discover_archive(download_dir)
    by_id = {v.video_id: v for v in videos}
    assert set(by_id) == {"vid_no_info", "vid_flat"}

    no_info = by_id["vid_no_info"]
    assert no_info.channel_id == "UCfallback01"
    assert no_info.channel_handle == "@fallback"
    assert no_info.title == "Fallback Video Title"
    assert no_info.upload_date is None
    assert no_info.info_json_relative_path is None

    flat = by_id["vid_flat"]
    assert flat.title == "Flat Folder Video"
    assert flat.upload_date == "2026-04-01"
    assert flat.channel_id == "unknown"


def test_discover_archive_excludes_quarantine_incomplete_and_hidden_dirs(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    create_video_folder(download_dir, video_id="vid_good")

    for hidden_parent in (".channel-vault-quarantine", ".incomplete", ".hidden-temp"):
        create_video_folder(
            download_dir / hidden_parent,
            video_id=f"vid_{hidden_parent.strip('.')}",
            flat=True,
        )

    videos = discover_archive(download_dir)
    assert [v.video_id for v in videos] == ["vid_good"]


def test_discover_archive_rejects_symlink_escapes(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)

    outside_media = outside_dir / "secret.mp4"
    outside_media.write_bytes(b"secret-media")
    outside_sub = outside_dir / "secret.en.vtt"
    outside_sub.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nsecret\n", encoding="utf-8")
    outside_info = outside_dir / "video.info.json"
    outside_info.write_text(json.dumps({"id": "escaped_id", "title": "Escaped"}), encoding="utf-8")

    outside_video_dir = outside_dir / "2026-05-01 - Escaped Folder [vid_escaped_dir]"
    outside_video_dir.mkdir()
    (outside_video_dir / "video.mp4").write_bytes(b"secret")

    # Video folder inside root with symlinked media, subtitle, and info.json pointing outside root
    vdir = create_video_folder(
        download_dir,
        video_id="vid_safe",
        media_filename=None,
        info_json=False,
    )
    os.symlink(outside_media, vdir / "video.mp4")
    os.symlink(outside_sub, vdir / "video.en.vtt")
    os.symlink(outside_info, vdir / "video.info.json")

    # Directory symlink under channels/ escaping download_dir
    escaped_channel_link = download_dir / "channels" / "escaped_link"
    escaped_channel_link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(outside_video_dir, escaped_channel_link)

    # Generated subtitles dir with both valid and escaped symlinked subtitle
    gen_dir = tmp_path / "generated_subs"
    rel_folder = vdir.resolve().relative_to(download_dir.resolve())
    gen_vdir = gen_dir / rel_folder
    gen_vdir.mkdir(parents=True)
    (gen_vdir / "video.ko.whisper.vtt").write_text(
        "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n안전한 생성 자막\n",
        encoding="utf-8",
    )
    os.symlink(outside_sub, gen_vdir / "video.en.whisper.vtt")

    videos = discover_archive(download_dir, generated_subtitles_dir=gen_dir)
    assert [v.video_id for v in videos] == ["vid_safe"]
    v = videos[0]
    assert v.primary_media_path is None
    assert v.primary_media_relative_path is None
    assert v.info_json_relative_path is None
    # Only the safe generated subtitle should be discovered; both escaped symlinks rejected!
    assert len(v.subtitles) == 1
    assert v.subtitles[0].language == "ko"
    assert v.subtitles[0].source_kind == SOURCE_KIND_GENERATED_STT


def test_discover_archive_app_db_enrichment_and_graceful_fallback(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    create_video_folder(
        download_dir,
        channel_id="UC_enrich",
        channel_handle=None,
        channel_title="Disk Title",
        video_id="vid_enrich",
        duration_seconds=None,
        info_json=False,
    )

    app_db = create_app_db(
        tmp_path / "metadata" / "app.db",
        channels=[(7, "UC_enrich", "@enriched_handle", "Enriched Channel")],
        videos=[(42, 7, "vid_enrich", "removed_from_source", 245)],
    )
    before_mtime = app_db.stat().st_mtime_ns
    before_size = app_db.stat().st_size

    enriched = discover_archive(download_dir, app_db_path=app_db)
    assert len(enriched) == 1
    v = enriched[0]
    assert v.app_channel_id == 7
    assert v.app_video_id == 42
    assert v.channel_handle == "@enriched_handle"
    assert v.channel_title == "Enriched Channel"
    assert v.source_state == "removed_from_source"
    assert v.duration_seconds == 245

    # Ensure app.db was strictly read-only (untouched)
    assert app_db.stat().st_mtime_ns == before_mtime
    assert app_db.stat().st_size == before_size

    # Missing app.db degrades cleanly
    missing = discover_archive(download_dir, app_db_path=tmp_path / "metadata" / "missing.db")
    assert len(missing) == 1
    assert missing[0].app_video_id is None

    # Corrupt app.db degrades cleanly without raising
    corrupt_db = tmp_path / "metadata" / "corrupt.db"
    corrupt_db.write_bytes(b"not a sqlite database")
    degraded = discover_archive(download_dir, app_db_path=corrupt_db)
    assert len(degraded) == 1
    assert degraded[0].app_video_id is None


def test_discover_archive_filters_by_channel_and_video(tmp_path: Path) -> None:
    download_dir = tmp_path / "downfolder"
    create_video_folder(download_dir, channel_id="UC_A", video_id="vid_a1")
    create_video_folder(download_dir, channel_id="UC_A", video_id="vid_a2")
    create_video_folder(download_dir, channel_id="UC_B", video_id="vid_b1")

    ch_a = discover_archive(download_dir, channel_id="UC_A")
    assert [v.video_id for v in ch_a] == ["vid_a1", "vid_a2"]

    single = discover_archive(download_dir, video_id="vid_b1")
    assert [v.video_id for v in single] == ["vid_b1"]


def test_discover_archive_rejects_internal_symlinks_to_excluded_or_hidden_paths(
    tmp_path: Path,
) -> None:
    download_dir = tmp_path / "downfolder"

    # Populate excluded quarantine & incomplete directories inside download_dir.
    quarantine_video = create_video_folder(
        download_dir / ".channel-vault-quarantine",
        video_id="vid_quarantined",
        subtitles={"video.en.vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nquarantined\n"},
        flat=True,
    )
    incomplete_dir = download_dir / ".incomplete"
    incomplete_dir.mkdir(parents=True, exist_ok=True)
    incomplete_media = incomplete_dir / "partial.mp4"
    incomplete_media.write_bytes(b"partial")

    # Symlink under channels/ pointing internally into .channel-vault-quarantine/
    channels_dir = download_dir / "channels"
    channels_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(quarantine_video, channels_dir / "linked_quarantine_video")

    # Valid video folder containing symlinks pointing to excluded / hidden targets inside root.
    vdir = create_video_folder(
        download_dir,
        video_id="vid_internal_links",
        media_filename=None,
        info_json=False,
    )
    hidden_sub = vdir / ".secret_dotfile.vtt"
    hidden_sub.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhidden\n", encoding="utf-8")
    os.symlink(hidden_sub, vdir / "video.ko.vtt")
    os.symlink(quarantine_video / "video.en.vtt", vdir / "video.en.vtt")
    os.symlink(incomplete_media, vdir / "video.mp4")

    # Generated subtitles dir with internal symlink pointing into a hidden file.
    gen_dir = tmp_path / "generated_subs"
    rel_folder = vdir.resolve().relative_to(download_dir.resolve())
    gen_vdir = gen_dir / rel_folder
    gen_vdir.mkdir(parents=True)
    hidden_gen = gen_dir / ".hidden_gen.vtt"
    hidden_gen.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhidden gen\n", encoding="utf-8")
    os.symlink(hidden_gen, gen_vdir / "video.ja.whisper.vtt")

    videos = discover_archive(download_dir, generated_subtitles_dir=gen_dir)
    assert [v.video_id for v in videos] == ["vid_internal_links"]
    v = videos[0]
    assert v.primary_media_path is None
    assert v.subtitles == ()
