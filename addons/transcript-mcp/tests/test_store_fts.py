"""Self-contained SQLite FTS5, CJK fallback, pruning, and read-only store tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from cvn_transcript_mcp.models import (
    SOURCE_KIND_AUTO,
    SOURCE_KIND_GENERATED_STT,
    SOURCE_KIND_MANUAL,
    Cue,
    DiscoveredVideo,
    Segment,
)
from cvn_transcript_mcp.store import (
    TranscriptStore,
    build_safe_fts_query,
    sanitize_error_text,
)


def _make_video(
    video_id: str,
    *,
    channel_id: str = "UC_TEST_001",
    channel_title: str = "Archive Tech",
    title: str = "Sample Video",
    upload_date: str = "2026-05-01",
) -> DiscoveredVideo:
    return DiscoveredVideo(
        video_id=video_id,
        channel_id=channel_id,
        channel_handle="@archivetech",
        channel_title=channel_title,
        channel_folder_relative_path=f"channels/Archive Tech [{channel_id}]",
        title=title,
        upload_date=upload_date,
        duration_seconds=300,
        webpage_url=f"https://www.youtube.com/watch?v={video_id}",
        folder_relative_path=(
            f"channels/Archive Tech [{channel_id}]/2026/{upload_date} - {title} [{video_id}]"
        ),
        primary_media_relative_path=(
            f"channels/Archive Tech [{channel_id}]/2026/{upload_date} - {title} [{video_id}]/"
            f"{upload_date} - {title} [{video_id}].mp4"
        ),
        primary_media_path=None,
        info_json_relative_path=None,
        subtitles=(),
    )


def _assert_fts_integrity(store: TranscriptStore) -> None:
    conn = store._get_conn()
    conn.execute(
        "INSERT INTO transcript_segments_fts(transcript_segments_fts) VALUES('integrity-check')"
    )


def test_fts5_trigger_consistency_insert_update_delete(tmp_path: Path) -> None:
    db_path = tmp_path / "transcripts.db"
    with TranscriptStore(db_path) as store:
        store.initialize()
        video = _make_video("vidAlpha0001", title="Trigger Test Video")
        store.upsert_video(video)

        cues_v1 = [
            Cue(seq=0, start_ms=0, end_ms=5000, text="Original zephyr deployment checklist"),
            Cue(seq=1, start_ms=5000, end_ms=10000, text="Initial NAS snapshot verification"),
        ]
        segs_v1 = [
            Segment(
                seq=0,
                start_ms=0,
                end_ms=10000,
                cue_start_seq=0,
                cue_end_seq=1,
                text="Original zephyr deployment checklist Initial NAS snapshot verification",
            )
        ]
        store.upsert_track_with_content(
            video_id=video.video_id,
            channel_id=video.channel_id,
            language="en",
            source_kind=SOURCE_KIND_MANUAL,
            source_format="vtt",
            source_relative_path="channels/test/vidAlpha0001.en.vtt",
            source_mtime_ns=100,
            source_size_bytes=512,
            content_sha256="sha-v1",
            cues=cues_v1,
            segments=segs_v1,
        )
        _assert_fts_integrity(store)

        hits, has_more, mode = store.search_segments("zephyr")
        assert mode == "fts5"
        assert not has_more
        assert len(hits) == 1
        assert hits[0].video_id == "vidAlpha0001"

        # Replace track with updated content: old token must disappear, new token must match.
        cues_v2 = [
            Cue(seq=0, start_ms=1000, end_ms=7000, text="Updated solstice archival pipeline"),
        ]
        segs_v2 = [
            Segment(
                seq=0,
                start_ms=1000,
                end_ms=7000,
                cue_start_seq=0,
                cue_end_seq=0,
                text="Updated solstice archival pipeline",
            )
        ]
        store.upsert_track_with_content(
            video_id=video.video_id,
            channel_id=video.channel_id,
            language="en",
            source_kind=SOURCE_KIND_MANUAL,
            source_format="vtt",
            source_relative_path="channels/test/vidAlpha0001.en.vtt",
            source_mtime_ns=200,
            source_size_bytes=600,
            content_sha256="sha-v2",
            cues=cues_v2,
            segments=segs_v2,
        )
        _assert_fts_integrity(store)

        old_hits, _, _ = store.search_segments("zephyr")
        assert old_hits == []
        new_hits, _, _ = store.search_segments("solstice")
        assert len(new_hits) == 1
        assert new_hits[0].start_ms == 1000

        # Direct SQL UPDATE on transcript_segments should also trigger trg_segments_au.
        with store._get_conn():
            store._get_conn().execute(
                "UPDATE transcript_segments SET text = ? WHERE video_id = ?",
                ("Direct aurora update check", video.video_id),
            )
        _assert_fts_integrity(store)
        assert store.search_segments("solstice")[0] == []
        aurora_hits, _, _ = store.search_segments("aurora")
        assert len(aurora_hits) == 1

        # Delete via prune_tracks_for_video -> FTS5 rows removed cleanly.
        pruned = store.prune_tracks_for_video(video.video_id, keep_languages=set())
        assert pruned == 1
        _assert_fts_integrity(store)
        assert store.search_segments("aurora")[0] == []
        assert store.get_stats().videos_with_transcript == 0


def test_bm25_ranking_prefers_denser_match(tmp_path: Path) -> None:
    db_path = tmp_path / "transcripts.db"
    with TranscriptStore(db_path) as store:
        store.initialize()
        v_sparse = _make_video("vidRankSparse1", title="Sparse Video", upload_date="2026-05-10")
        v_dense = _make_video("vidRankDense01", title="Dense Video", upload_date="2026-05-01")
        store.upsert_video(v_sparse)
        store.upsert_video(v_dense)

        sparse_text = (
            "This long overview discusses storage pools, media metadata, directory layout, "
            "subtitle tracks, network shares, and mentions docker once at the end."
        )
        dense_text = "Docker compose with docker volumes and docker profiles for NAS docker jobs."

        store.upsert_track_with_content(
            video_id=v_sparse.video_id,
            channel_id=v_sparse.channel_id,
            language="en",
            source_kind=SOURCE_KIND_MANUAL,
            source_format="vtt",
            source_relative_path="sparse.vtt",
            source_mtime_ns=1,
            source_size_bytes=len(sparse_text),
            content_sha256="sha-sparse",
            cues=[Cue(seq=0, start_ms=0, end_ms=5000, text=sparse_text)],
            segments=[
                Segment(
                    seq=0,
                    start_ms=0,
                    end_ms=5000,
                    cue_start_seq=0,
                    cue_end_seq=0,
                    text=sparse_text,
                )
            ],
        )
        store.upsert_track_with_content(
            video_id=v_dense.video_id,
            channel_id=v_dense.channel_id,
            language="en",
            source_kind=SOURCE_KIND_MANUAL,
            source_format="vtt",
            source_relative_path="dense.vtt",
            source_mtime_ns=1,
            source_size_bytes=len(dense_text),
            content_sha256="sha-dense",
            cues=[Cue(seq=0, start_ms=2000, end_ms=9000, text=dense_text)],
            segments=[
                Segment(
                    seq=0,
                    start_ms=2000,
                    end_ms=9000,
                    cue_start_seq=0,
                    cue_end_seq=0,
                    text=dense_text,
                )
            ],
        )

        hits, has_more, mode = store.search_segments("docker")
        assert mode == "fts5"
        assert not has_more
        assert [h.video_id for h in hits] == ["vidRankDense01", "vidRankSparse1"]
        assert hits[0].bm25_score is not None and hits[1].bm25_score is not None
        assert hits[0].bm25_score < hits[1].bm25_score


def test_korean_particle_prefix_and_cjk_compound_substring_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "transcripts.db"
    with TranscriptStore(db_path) as store:
        store.initialize()
        video = _make_video("vidKorean0001", title="한국어 자막 테스트")
        store.upsert_video(video)

        seg_particle = Segment(
            seq=0,
            start_ms=12000,
            end_ms=22000,
            cue_start_seq=0,
            cue_end_seq=0,
            text="오늘은 채널 보관소의 자막을 자동으로 색인하는 방법을 살펴봅니다.",
        )
        seg_compound = Segment(
            seq=1,
            start_ms=45000,
            end_ms=60000,
            cue_start_seq=1,
            cue_end_seq=1,
            text="NAS에서 매일 밤 자동백업 스케줄을 실행해 영상을 보관합니다.",
        )
        store.upsert_track_with_content(
            video_id=video.video_id,
            channel_id=video.channel_id,
            language="ko",
            source_kind=SOURCE_KIND_AUTO,
            source_format="vtt",
            source_relative_path="channels/test/vidKorean0001.ko.vtt",
            source_mtime_ns=10,
            source_size_bytes=200,
            content_sha256="sha-ko",
            cues=[
                Cue(seq=0, start_ms=12000, end_ms=22000, text=seg_particle.text),
                Cue(seq=1, start_ms=45000, end_ms=60000, text=seg_compound.text),
            ],
            segments=[seg_particle, seg_compound],
        )

        # Prefix match: '자막' matches '자막을' via FTS5 ("자막"*)
        particle_hits, _, particle_mode = store.search_segments("자막")
        assert particle_mode == "fts5"
        assert len(particle_hits) == 1
        assert particle_hits[0].segment_seq == 0
        assert particle_hits[0].citation_url == "https://www.youtube.com/watch?v=vidKorean0001&t=12s"

        # Compound word interior substring: '백업' inside '자동백업' falls back to substring scan
        compound_hits, _, compound_mode = store.search_segments("백업")
        assert compound_mode == "substring_fallback"
        assert len(compound_hits) == 1
        assert compound_hits[0].segment_seq == 1
        assert compound_hits[0].bm25_score is None
        assert "[백업]" in compound_hits[0].snippet
        assert compound_hits[0].citation_url == "https://www.youtube.com/watch?v=vidKorean0001&t=45s"


@pytest.mark.parametrize(
    "malicious_query",
    [
        '"foo" OR NOT : * ((( ; --',
        "text:secret OR video_id:123",
        '"""',
        "AND OR NOT NEAR/0",
        "*** ^^^ ((( ))) ; DROP TABLE videos; --",
        "archive\x00injection",
    ],
)
def test_malicious_fts5_syntax_injection_never_errors(
    tmp_path: Path, malicious_query: str
) -> None:
    db_path = tmp_path / "transcripts.db"
    with TranscriptStore(db_path) as store:
        store.initialize()
        video = _make_video("vidInject0001")
        store.upsert_video(video)
        store.upsert_track_with_content(
            video_id=video.video_id,
            channel_id=video.channel_id,
            language="en",
            source_kind=SOURCE_KIND_MANUAL,
            source_format="vtt",
            source_relative_path="inject.vtt",
            source_mtime_ns=1,
            source_size_bytes=32,
            content_sha256="sha-inj",
            cues=[Cue(seq=0, start_ms=0, end_ms=1000, text="Safe foo archive entry")],
            segments=[
                Segment(
                    seq=0,
                    start_ms=0,
                    end_ms=1000,
                    cue_start_seq=0,
                    cue_end_seq=0,
                    text="Safe foo archive entry",
                )
            ],
        )

        fts_expr, _, _ = build_safe_fts_query(malicious_query)
        assert ":" not in fts_expr
        assert "(" not in fts_expr
        assert ";" not in fts_expr
        hits, has_more, mode = store.search_segments(malicious_query)
        assert isinstance(hits, list)
        assert isinstance(has_more, bool)
        assert mode in {"fts5", "substring_fallback"}


def test_scoped_track_pruning_vs_full_video_pruning(tmp_path: Path) -> None:
    db_path = tmp_path / "transcripts.db"
    with TranscriptStore(db_path) as store:
        store.initialize()
        v1 = _make_video("vidKeep00001", channel_id="UC_KEEP", channel_title="Keep Channel")
        v2 = _make_video("vidDrop00002", channel_id="UC_DROP", channel_title="Drop Channel")
        store.upsert_video(v1)
        store.upsert_video(v2)

        # v1 has a sidecar manual track ("en") and a generated_stt track ("ko")
        store.upsert_track_with_content(
            video_id=v1.video_id,
            channel_id=v1.channel_id,
            language="en",
            source_kind=SOURCE_KIND_MANUAL,
            source_format="vtt",
            source_relative_path="v1.en.vtt",
            source_mtime_ns=1,
            source_size_bytes=50,
            content_sha256="sha-v1-en",
            cues=[Cue(seq=0, start_ms=0, end_ms=2000, text="Sidecar English caption")],
            segments=[
                Segment(
                    seq=0,
                    start_ms=0,
                    end_ms=2000,
                    cue_start_seq=0,
                    cue_end_seq=0,
                    text="Sidecar English caption",
                )
            ],
        )
        store.upsert_track_with_content(
            video_id=v1.video_id,
            channel_id=v1.channel_id,
            language="ko",
            source_kind=SOURCE_KIND_GENERATED_STT,
            source_format="stt",
            source_relative_path=None,
            source_mtime_ns=None,
            source_size_bytes=None,
            content_sha256="sha-v1-ko",
            cues=[Cue(seq=0, start_ms=0, end_ms=2000, text="Whisper generated transcript")],
            segments=[
                Segment(
                    seq=0,
                    start_ms=0,
                    end_ms=2000,
                    cue_start_seq=0,
                    cue_end_seq=0,
                    text="Whisper generated transcript",
                )
            ],
            transcriber_backend="mlx",
            transcriber_model="whisper-large-v3-turbo",
        )
        store.upsert_track_with_content(
            video_id=v2.video_id,
            channel_id=v2.channel_id,
            language="en",
            source_kind=SOURCE_KIND_MANUAL,
            source_format="vtt",
            source_relative_path="v2.en.vtt",
            source_mtime_ns=1,
            source_size_bytes=50,
            content_sha256="sha-v2-en",
            cues=[Cue(seq=0, start_ms=0, end_ms=2000, text="Soon to be pruned video")],
            segments=[
                Segment(
                    seq=0,
                    start_ms=0,
                    end_ms=2000,
                    cue_start_seq=0,
                    cue_end_seq=0,
                    text="Soon to be pruned video",
                )
            ],
        )
        store.record_transcription_failure(v2.video_id, "faster-whisper", "small", "timeout")

        # Scoped track prune: remove removed sidecars while preserving generated_stt!
        pruned_tracks = store.prune_tracks_for_video(
            v1.video_id,
            keep_languages=set(),
            source_kinds={SOURCE_KIND_MANUAL, SOURCE_KIND_AUTO, "unknown"},
        )
        assert pruned_tracks == 1
        assert store.search_segments("Sidecar")[0] == []
        assert len(store.search_segments("Whisper")[0]) == 1
        _assert_fts_integrity(store)

        # Full prune: drop videos not in present set + orphan channels
        pruned_videos = store.prune_missing_videos({v1.video_id})
        assert pruned_videos == 1
        assert store.search_segments("Soon")[0] == []
        stats = store.get_stats()
        assert stats.channel_count == 1
        assert stats.video_count == 1
        assert stats.failed_transcription_count == 0
        _assert_fts_integrity(store)


def test_read_only_and_immutable_db_reject_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "transcripts.db"
    with TranscriptStore(db_path, journal_mode="delete") as rw_store:
        rw_store.initialize()
        video = _make_video("vidReadOnly01")
        rw_store.upsert_video(video)
        rw_store.upsert_track_with_content(
            video_id=video.video_id,
            channel_id=video.channel_id,
            language="en",
            source_kind=SOURCE_KIND_MANUAL,
            source_format="vtt",
            source_relative_path="ro.vtt",
            source_mtime_ns=1,
            source_size_bytes=20,
            content_sha256="sha-ro",
            cues=[Cue(seq=0, start_ms=0, end_ms=1000, text="Readonly snapshot verified")],
            segments=[
                Segment(
                    seq=0,
                    start_ms=0,
                    end_ms=1000,
                    cue_start_seq=0,
                    cue_end_seq=0,
                    text="Readonly snapshot verified",
                )
            ],
        )
        rw_store.checkpoint_and_close()

    with pytest.raises(ValueError, match="immutable=True requires read_only=True"):
        TranscriptStore(db_path, read_only=False, immutable=True)

    for immutable in (False, True):
        with TranscriptStore(db_path, read_only=True, immutable=immutable) as ro_store:
            hits, _, _ = ro_store.search_segments("snapshot")
            assert len(hits) == 1

            with pytest.raises(PermissionError):
                ro_store.start_run()

            with pytest.raises(PermissionError):
                ro_store.upsert_channel("UC_BAD", "Should Fail")

            with pytest.raises(sqlite3.OperationalError):
                ro_store._get_conn().execute(
                    "INSERT INTO schema_meta(key, value) VALUES ('hack', '1')"
                )


def test_read_only_temp_store_memory_and_delete_journal_fresh_reads(tmp_path: Path) -> None:
    db_path = tmp_path / "transcripts.db"
    with TranscriptStore(db_path, journal_mode="delete") as rw_store:
        rw_store.initialize()
        v1 = _make_video("vidOrder0001", title="Alpha Video", upload_date="2026-05-01")
        rw_store.upsert_video(v1)
        rw_store.upsert_track_with_content(
            video_id=v1.video_id,
            channel_id=v1.channel_id,
            language="en",
            source_kind=SOURCE_KIND_MANUAL,
            source_format="vtt",
            source_relative_path="v1.en.vtt",
            source_mtime_ns=1,
            source_size_bytes=20,
            content_sha256="sha-1",
            cues=[Cue(seq=0, start_ms=0, end_ms=1000, text="First indexed sentence")],
            segments=[
                Segment(
                    seq=0,
                    start_ms=0,
                    end_ms=1000,
                    cue_start_seq=0,
                    cue_end_seq=0,
                    text="First indexed sentence",
                )
            ],
        )
        rw_store.checkpoint_and_close()

    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()

    for immutable in (False, True):
        with TranscriptStore(db_path, read_only=True, immutable=immutable) as ro_store:
            temp_store_val = ro_store._get_conn().execute("PRAGMA temp_store;").fetchone()[0]
            assert int(temp_store_val) == 2  # MEMORY
            videos, _ = ro_store.list_videos()
            channels, _ = ro_store.list_channels()
            hits, _, _ = ro_store.search_segments("indexed")
            assert len(videos) == 1
            assert len(channels) == 1
            assert len(hits) == 1

    # With DELETE journal mode and immutable=False, read-only connections observe fresh writes.
    with TranscriptStore(db_path, read_only=True, immutable=False) as ro_store:
        assert len(ro_store.list_videos()[0]) == 1

        with TranscriptStore(db_path, journal_mode="delete") as rw_store:
            v2 = _make_video("vidOrder0002", title="Beta Video", upload_date="2026-05-02")
            rw_store.upsert_video(v2)
            rw_store.upsert_track_with_content(
                video_id=v2.video_id,
                channel_id=v2.channel_id,
                language="ko",
                source_kind=SOURCE_KIND_MANUAL,
                source_format="vtt",
                source_relative_path="v2.ko.vtt",
                source_mtime_ns=2,
                source_size_bytes=20,
                content_sha256="sha-2",
                cues=[Cue(seq=0, start_ms=0, end_ms=1000, text="Freshly written entry")],
                segments=[
                    Segment(
                        seq=0,
                        start_ms=0,
                        end_ms=1000,
                        cue_start_seq=0,
                        cue_end_seq=0,
                        text="Freshly written entry",
                    )
                ],
            )
            rw_store.checkpoint_and_close()

        refreshed_videos, _ = ro_store.list_videos()
        assert [v["video_id"] for v in refreshed_videos] == ["vidOrder0002", "vidOrder0001"]
        fresh_hits, _, _ = ro_store.search_segments("Freshly")
        assert len(fresh_hits) == 1
        assert fresh_hits[0].video_id == "vidOrder0002"


def test_get_video_languages_and_sanitize_error_text(tmp_path: Path) -> None:
    db_path = tmp_path / "transcripts.db"
    with TranscriptStore(db_path, journal_mode="delete") as store:
        store.initialize()
        v1 = _make_video("vidLangs0001")
        v2 = _make_video("vidNoLang002")
        store.upsert_video(v1)
        store.upsert_video(v2)

        for lang in ("EN", "ko-KR"):
            store.upsert_track_with_content(
                video_id=v1.video_id,
                channel_id=v1.channel_id,
                language=lang,
                source_kind=SOURCE_KIND_MANUAL,
                source_format="vtt",
                source_relative_path=f"v1.{lang}.vtt",
                source_mtime_ns=1,
                source_size_bytes=10,
                content_sha256=f"sha-{lang}",
                cues=[Cue(seq=0, start_ms=0, end_ms=1000, text=f"text {lang}")],
                segments=[
                    Segment(
                        seq=0,
                        start_ms=0,
                        end_ms=1000,
                        cue_start_seq=0,
                        cue_end_seq=0,
                        text=f"text {lang}",
                    )
                ],
            )

        assert store.get_video_languages("vidLangs0001") == {"en", "ko-kr"}
        assert store.get_video_languages("vidNoLang002") == set()
        assert store.get_video_languages("vidUnknown99") == set()

    raw = (
        "Failed reading '/Users/alice/My Archive/video.mp4' and /home/nas/sub.vtt "
        "or /volume1/media/clip.mkv and /Volumes/Vault/a.vtt and /var/tmp/x "
        "and /tmp/cvn-tx/a.wav and /app/metadata/transcripts.db and "
        r"C:\Users\bob\Videos\clip.mp4 (url https://www.youtube.com/watch?v=abc123)"
    )
    sanitized = sanitize_error_text(raw, max_len=400)
    for forbidden in (
        "/Users/",
        "/home/",
        "/volume1/",
        "/Volumes/",
        "/var/",
        "/tmp/",
        "/app/",
        r"C:\Users",
        "alice",
        "bob",
    ):
        assert forbidden not in sanitized
    assert "https://www.youtube.com/watch?v=abc123" in sanitized

    capped = sanitize_error_text("word " * 100, max_len=40)
    assert len(capped) <= 40
    assert capped.endswith("...")
