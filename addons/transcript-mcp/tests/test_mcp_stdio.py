"""Self-contained MCP stdio server, tool validation, service, and CLI tests."""

from __future__ import annotations

import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from cvn_transcript_mcp import __version__
from cvn_transcript_mcp.cli import _normalize_argv
from cvn_transcript_mcp.cli import main as cli_main
from cvn_transcript_mcp.config import AddonConfig
from cvn_transcript_mcp.mcp_stdio import (
    FALLBACK_PROTOCOL_VERSION,
    JSONRPC_INVALID_PARAMS,
    JSONRPC_INVALID_REQUEST,
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_PARSE_ERROR,
    LATEST_PROTOCOL_VERSION,
    SERVER_NAME,
    StdioMcpServer,
)
from cvn_transcript_mcp.models import (
    SOURCE_KIND_AUTO,
    SOURCE_KIND_GENERATED_STT,
    SOURCE_KIND_MANUAL,
    Cue,
    DiscoveredVideo,
    Segment,
)
from cvn_transcript_mcp.service import ARCHIVED_EXCERPT_NOTICE, TranscriptQueryService
from cvn_transcript_mcp.store import TranscriptStore


def _build_fixture_db(db_path: Path) -> Path:
    with TranscriptStore(db_path, journal_mode="delete") as store:
        store.initialize()
        run_id = store.start_run(mode="incremental")

        v_manual = DiscoveredVideo(
            video_id="vidManual0001",
            channel_id="UC_ALPHA_01",
            channel_handle="@alphanas",
            channel_title="Alpha NAS Labs",
            channel_folder_relative_path="channels/Alpha NAS Labs [UC_ALPHA_01]",
            title="Docker Overlay Walkthrough",
            upload_date="2026-04-15",
            duration_seconds=600,
            webpage_url="https://www.youtube.com/watch?v=vidManual0001",
            folder_relative_path=(
                "channels/Alpha NAS Labs [UC_ALPHA_01]/2026/"
                "2026-04-15 - Docker Overlay Walkthrough [vidManual0001]"
            ),
            primary_media_relative_path="channels/Alpha NAS Labs [UC_ALPHA_01]/2026/video.mp4",
            primary_media_path=None,
            info_json_relative_path=None,
            subtitles=(),
        )
        v_stt = DiscoveredVideo(
            video_id="vidStt000002",
            channel_id="UC_BETA_02",
            channel_handle="@betakorea",
            channel_title="Beta Archive KR",
            channel_folder_relative_path="channels/Beta Archive KR [UC_BETA_02]",
            title="로컬 MLX 전사 테스트",
            upload_date="2026-05-20",
            duration_seconds=420,
            webpage_url="https://www.youtube.com/watch?v=vidStt000002",
            folder_relative_path=(
                "channels/Beta Archive KR [UC_BETA_02]/2026/"
                "2026-05-20 - 로컬 MLX 전사 테스트 [vidStt000002]"
            ),
            primary_media_relative_path="channels/Beta Archive KR [UC_BETA_02]/2026/video.mp4",
            primary_media_path=None,
            info_json_relative_path=None,
            subtitles=(),
        )
        v_no_tx = DiscoveredVideo(
            video_id="vidNoTx00003",
            channel_id="UC_BETA_02",
            channel_handle="@betakorea",
            channel_title="Beta Archive KR",
            channel_folder_relative_path="channels/Beta Archive KR [UC_BETA_02]",
            title="Raw Media Without Subtitles",
            upload_date="2026-05-21",
            duration_seconds=120,
            webpage_url="https://www.youtube.com/watch?v=vidNoTx00003",
            folder_relative_path="channels/Beta Archive KR [UC_BETA_02]/2026/no_tx",
            primary_media_relative_path="channels/Beta Archive KR [UC_BETA_02]/2026/no_tx.mp4",
            primary_media_path=None,
            info_json_relative_path=None,
            subtitles=(),
        )

        store.upsert_video(v_manual)
        store.upsert_video(v_stt)
        store.upsert_video(v_no_tx)

        # Multi-segment manual track for pagination & range filtering tests (~260 chars per segment)
        long_segments: list[Segment] = []
        long_cues: list[Cue] = []
        for idx in range(5):
            start_ms = idx * 30_000
            end_ms = (idx + 1) * 30_000
            body = (
                f"Segment {idx}: preservation archive walkthrough discussing sqlite snapshots "
                f"and sidecar indexing step {idx}. " + ("detail " * 28)
            ).strip()
            long_cues.append(Cue(seq=idx, start_ms=start_ms, end_ms=end_ms, text=body))
            long_segments.append(
                Segment(
                    seq=idx,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    cue_start_seq=idx,
                    cue_end_seq=idx,
                    text=body,
                )
            )

        store.upsert_track_with_content(
            video_id=v_manual.video_id,
            channel_id=v_manual.channel_id,
            language="en",
            source_kind=SOURCE_KIND_MANUAL,
            source_format="vtt",
            source_relative_path=(
                "channels/Alpha NAS Labs [UC_ALPHA_01]/2026/vidManual0001.en.vtt"
            ),
            source_mtime_ns=1000,
            source_size_bytes=2048,
            content_sha256="sha-manual-en",
            cues=long_cues,
            segments=long_segments,
        )

        # Also add a Korean auto sidecar track on v_manual to test sidecar CJK fallback
        ko_auto_text = "채널 보관소에서 자동백업 정책과 자막을 확인합니다."
        store.upsert_track_with_content(
            video_id=v_manual.video_id,
            channel_id=v_manual.channel_id,
            language="ko",
            source_kind=SOURCE_KIND_AUTO,
            source_format="vtt",
            source_relative_path=(
                "channels/Alpha NAS Labs [UC_ALPHA_01]/2026/vidManual0001.ko.vtt"
            ),
            source_mtime_ns=1001,
            source_size_bytes=128,
            content_sha256="sha-auto-ko",
            cues=[Cue(seq=0, start_ms=5000, end_ms=12000, text=ko_auto_text)],
            segments=[
                Segment(
                    seq=0,
                    start_ms=5000,
                    end_ms=12000,
                    cue_start_seq=0,
                    cue_end_seq=0,
                    text=ko_auto_text,
                )
            ],
        )

        # Generated STT track containing "preservation" to test sidecar vs transcribed filtering
        stt_text = "Whisper preservation transcript generated locally on Apple Silicon MLX."
        store.upsert_track_with_content(
            video_id=v_stt.video_id,
            channel_id=v_stt.channel_id,
            language="en",
            source_kind=SOURCE_KIND_GENERATED_STT,
            source_format="stt",
            source_relative_path=None,
            source_mtime_ns=None,
            source_size_bytes=None,
            content_sha256="sha-stt-en",
            cues=[Cue(seq=0, start_ms=15000, end_ms=28000, text=stt_text)],
            segments=[
                Segment(
                    seq=0,
                    start_ms=15000,
                    end_ms=28000,
                    cue_start_seq=0,
                    cue_end_seq=0,
                    text=stt_text,
                )
            ],
            transcriber_backend="mlx",
            transcriber_model="mlx-community/whisper-large-v3-turbo",
        )

        store.finish_run(
            run_id,
            status="completed",
            videos_scanned=3,
            tracks_indexed=2,
            tracks_transcribed=1,
        )
        store.checkpoint_and_close()
    return db_path


def _call_rpc(server: StdioMcpServer, payload: dict[str, Any]) -> dict[str, Any]:
    resp = server.handle_message(json.dumps(payload))
    assert resp is not None
    return resp


def test_in_process_mcp_handshake_and_all_five_tools(tmp_path: Path) -> None:
    db_path = _build_fixture_db(tmp_path / "transcripts.db")
    service = TranscriptQueryService(db_path)
    stderr_buf = io.StringIO()
    server = StdioMcpServer(service, stderr=stderr_buf)

    # 1. initialize (latest protocol)
    init_resp = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
        },
    )
    assert init_resp["result"]["protocolVersion"] == LATEST_PROTOCOL_VERSION
    assert init_resp["result"]["serverInfo"] == {"name": SERVER_NAME, "version": __version__}
    assert init_resp["result"]["capabilities"] == {"tools": {"listChanged": False}}

    # Protocol negotiation fallback for older client
    old_init = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": "init-old",
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        },
    )
    assert old_init["result"]["protocolVersion"] == FALLBACK_PROTOCOL_VERSION

    # 2. notifications/initialized -> MUST return None (no response)
    notif_resp = server.handle_message(
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
    )
    assert notif_resp is None

    # 3. ping -> {}
    ping_resp = _call_rpc(server, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

    # 4. tools/list -> all 5 read-only tools with annotations & inputSchema
    list_resp = _call_rpc(server, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    tools = list_resp["result"]["tools"]
    tool_names = [t["name"] for t in tools]
    assert tool_names == [
        "search_transcripts",
        "get_video_transcript",
        "list_indexed_channels",
        "list_indexed_videos",
        "get_index_status",
    ]
    for tool in tools:
        assert tool["annotations"] == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["additionalProperties"] is False

    # 5a. search_transcripts (all, sidecar, transcribed, and sidecar CJK fallback)
    search_all = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "search_transcripts",
                "arguments": {"query": "preservation", "source_kind": "all", "limit": 10},
            },
        },
    )
    res_all = search_all["result"]
    assert res_all["isError"] is False
    data_all = res_all["structuredContent"]
    assert json.loads(res_all["content"][0]["text"]) == data_all
    assert data_all["notice"] == ARCHIVED_EXCERPT_NOTICE
    assert {h["source_kind"] for h in data_all["hits"]} == {
        SOURCE_KIND_MANUAL,
        SOURCE_KIND_GENERATED_STT,
    }
    for hit in data_all["hits"]:
        assert hit["citation_url"].startswith("https://www.youtube.com/watch?v=")
        assert len(hit["snippet"]) <= 400

    search_sidecar = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "search_transcripts",
                "arguments": {"query": "preservation", "source_kind": "sidecar"},
            },
        },
    )["result"]["structuredContent"]
    assert search_sidecar["returned"] > 0
    assert all(h["source_kind"] != SOURCE_KIND_GENERATED_STT for h in search_sidecar["hits"])

    search_transcribed = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "search_transcripts",
                "arguments": {"query": "preservation", "source_kind": "transcribed"},
            },
        },
    )["result"]["structuredContent"]
    assert search_transcribed["returned"] == 1
    assert search_transcribed["hits"][0]["video_id"] == "vidStt000002"
    assert search_transcribed["hits"][0]["source_kind"] == SOURCE_KIND_GENERATED_STT

    search_sidecar_cjk = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "search_transcripts",
                "arguments": {"query": "백업", "source_kind": "sidecar"},
            },
        },
    )["result"]["structuredContent"]
    assert search_sidecar_cjk["match_mode"] == "substring_fallback"
    assert search_sidecar_cjk["returned"] == 1
    assert search_sidecar_cjk["hits"][0]["language"] == "ko"

    # 5b. get_video_transcript with pagination (max_chars=500) + text/cues formats
    page1 = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "get_video_transcript",
                "arguments": {
                    "video_id": "vidManual0001",
                    "language": "en",
                    "format": "segments",
                    "max_chars": 500,
                    "cursor_seq": 0,
                },
            },
        },
    )["result"]["structuredContent"]
    assert page1["found"] is True
    assert page1["truncated"] is True
    assert page1["next_cursor_seq"] is not None
    assert page1["total_chars"] <= 500
    assert page1["citation_url"] == "https://www.youtube.com/watch?v=vidManual0001&t=0s"

    # Drain remaining pages via cursor_seq
    seen_seqs = [item["seq"] for item in page1["items"]]
    cursor = page1["next_cursor_seq"]
    while cursor is not None:
        nxt = _call_rpc(
            server,
            {
                "jsonrpc": "2.0",
                "id": 80 + cursor,
                "method": "tools/call",
                "params": {
                    "name": "get_video_transcript",
                    "arguments": {
                        "video_id": "vidManual0001",
                        "language": "en",
                        "max_chars": 500,
                        "cursor_seq": cursor,
                    },
                },
            },
        )["result"]["structuredContent"]
        seen_seqs.extend(item["seq"] for item in nxt["items"])
        cursor = nxt["next_cursor_seq"]
    assert seen_seqs == [0, 1, 2, 3, 4]

    # Text format + start_seconds / end_seconds filter
    text_slice = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "get_video_transcript",
                "arguments": {
                    "video_id": "vidManual0001",
                    "language": "en",
                    "start_seconds": 35,
                    "end_seconds": 85,
                    "format": "text",
                },
            },
        },
    )["result"]["structuredContent"]
    assert text_slice["items"] == []
    assert "Segment 1:" in text_slice["text"]
    assert "Segment 2:" in text_slice["text"]
    assert "Segment 0:" not in text_slice["text"]
    assert text_slice["citation_url"] == "https://www.youtube.com/watch?v=vidManual0001&t=35s"

    # 5c. list_indexed_channels
    channels_res = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "list_indexed_channels", "arguments": {"limit": 10}},
        },
    )["result"]["structuredContent"]
    assert channels_res["returned"] == 2
    assert channels_res["has_more"] is False
    assert {c["channel_id"] for c in channels_res["channels"]} == {"UC_ALPHA_01", "UC_BETA_02"}

    # 5d. list_indexed_videos
    videos_res = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "list_indexed_videos",
                "arguments": {"channel_id": "UC_BETA_02", "has_transcript": False},
            },
        },
    )["result"]["structuredContent"]
    assert videos_res["returned"] == 1
    assert videos_res["videos"][0]["video_id"] == "vidNoTx00003"

    # 5e. get_index_status
    status_res = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "get_index_status", "arguments": {}},
        },
    )["result"]["structuredContent"]
    assert status_res["db_ready"] is True
    assert status_res["channel_count"] == 2
    assert status_res["video_count"] == 3
    assert status_res["videos_with_transcript"] == 2
    assert status_res["videos_without_transcript"] == 1
    assert str(tmp_path) not in json.dumps(status_res)
    assert stderr_buf.getvalue() == ""


def test_mcp_validation_and_protocol_error_codes(tmp_path: Path) -> None:
    db_path = _build_fixture_db(tmp_path / "transcripts.db")
    server = StdioMcpServer(TranscriptQueryService(db_path))

    # Malformed JSON -> -32700
    parse_err = server.handle_message("{not valid json")
    assert parse_err is not None
    assert parse_err["error"]["code"] == JSONRPC_PARSE_ERROR

    # Invalid Request (wrong jsonrpc version) -> -32600
    bad_req = _call_rpc(server, {"jsonrpc": "1.0", "id": 1, "method": "ping"})
    assert bad_req["error"]["code"] == JSONRPC_INVALID_REQUEST

    # Unknown method -> -32601
    unknown_method = _call_rpc(server, {"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
    assert unknown_method["error"]["code"] == JSONRPC_METHOD_NOT_FOUND

    # Unknown tool -> -32602
    unknown_tool = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "delete_everything", "arguments": {}},
        },
    )
    assert unknown_tool["error"]["code"] == JSONRPC_INVALID_PARAMS

    invalid_calls = [
        ("get_video_transcript", {"video_id": "../../etc/passwd"}),
        ("get_video_transcript", {"video_id": "ab"}),
        (
            "get_video_transcript",
            {"video_id": "vidManual0001", "start_seconds": 60, "end_seconds": 10},
        ),
        ("get_video_transcript", {"video_id": "vidManual0001", "max_chars": True}),
        ("get_video_transcript", {"video_id": "vidManual0001", "max_chars": 499}),
        ("get_video_transcript", {"video_id": "vidManual0001", "cursor_seq": -1}),
        ("search_transcripts", {"query": "docker", "limit": True}),
        ("search_transcripts", {"query": "docker", "offset": -1}),
        ("search_transcripts", {"query": "docker", "limit": 26}),
        ("search_transcripts", {"query": "docker", "video_id": "../secret"}),
        ("search_transcripts", {"query": "docker", "channel_id": "../../root"}),
        ("search_transcripts", {"query": "docker", "extra_field": "nope"}),
        (
            "search_transcripts",
            {"query": "docker", "date_from": "2026-06-01", "date_to": "2026-05-01"},
        ),
        ("list_indexed_videos", {"has_transcript": "yes"}),
        ("get_index_status", {"unexpected": 1}),
    ]
    for idx, (tool_name, args) in enumerate(invalid_calls, start=10):
        resp = _call_rpc(
            server,
            {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": args},
            },
        )
        assert resp["error"]["code"] == JSONRPC_INVALID_PARAMS, f"Failed for {tool_name}({args})"
        assert str(tmp_path) not in json.dumps(resp)


def test_missing_db_graceful_is_error_without_host_path_leak(tmp_path: Path) -> None:
    missing_db = tmp_path / "secret-host-dir" / "transcripts.db"
    server = StdioMcpServer(TranscriptQueryService(missing_db))

    status_resp = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_index_status", "arguments": {}},
        },
    )
    assert status_resp["result"]["isError"] is False
    assert status_resp["result"]["structuredContent"]["db_ready"] is False
    assert str(tmp_path) not in json.dumps(status_resp)
    assert "secret-host-dir" not in json.dumps(status_resp)

    search_resp = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "search_transcripts", "arguments": {"query": "hello"}},
        },
    )
    result = search_resp["result"]
    assert result["isError"] is True
    assert "cvn-transcript index" in result["content"][0]["text"]
    assert str(tmp_path) not in json.dumps(search_resp)
    assert "secret-host-dir" not in json.dumps(search_resp)


def test_subprocess_stdio_pipe_clean_jsonrpc_only(tmp_path: Path) -> None:
    db_path = _build_fixture_db(tmp_path / "transcripts.db")
    src_dir = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ)
    existing_py_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{src_dir}{os.pathsep}{existing_py_path}" if existing_py_path else str(src_dir)
    )

    messages = [
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
            }
        ),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "search_transcripts",
                    "arguments": {"query": "preservation", "source_kind": "sidecar", "limit": 2},
                },
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "get_video_transcript",
                    "arguments": {"video_id": "vidManual0001", "max_chars": 500},
                },
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "list_indexed_channels", "arguments": {}},
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "list_indexed_videos", "arguments": {}},
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "get_index_status", "arguments": {}},
            }
        ),
    ]
    stdin_payload = "\n".join(messages) + "\n"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "cvn_transcript_mcp.cli",
            "mcp",
            "--db",
            str(db_path),
            "--immutable",
        ],
        input=stdin_payload,
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )

    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert proc.stderr == ""

    # Every single stdout line must be strict JSON-RPC 2.0 (8 requests, 1 notification -> 8 lines).
    raw_lines = proc.stdout.splitlines()
    assert len(raw_lines) == 8
    responses = [json.loads(line) for line in raw_lines]
    assert [r["id"] for r in responses] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert responses[0]["result"]["protocolVersion"] == LATEST_PROTOCOL_VERSION
    assert responses[1]["result"] == {}
    assert len(responses[2]["result"]["tools"]) == 5
    assert responses[3]["result"]["structuredContent"]["returned"] == 2
    assert responses[4]["result"]["structuredContent"]["truncated"] is True
    assert responses[5]["result"]["structuredContent"]["returned"] == 2
    assert responses[6]["result"]["structuredContent"]["returned"] == 3
    assert responses[7]["result"]["structuredContent"]["db_ready"] is True


def test_cli_search_status_doctor_json_modes(tmp_path: Path, capsys: Any) -> None:
    db_path = _build_fixture_db(tmp_path / "transcripts.db")

    rc_search = cli_main(
        ["search", "preservation", "--db", str(db_path), "--source-kind", "transcribed", "--json"]
    )
    assert rc_search == 0
    search_out = json.loads(capsys.readouterr().out)
    assert search_out["returned"] == 1
    assert search_out["hits"][0]["video_id"] == "vidStt000002"

    rc_status = cli_main(["status", "--db", str(db_path), "--immutable", "--json"])
    assert rc_status == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["db_ready"] is True
    assert status_out["track_count"] == 3

    rc_doctor = cli_main(
        ["doctor", "--db", str(db_path), "--transcribe", "none", "--json"]
    )
    assert rc_doctor == 0
    doctor_out = json.loads(capsys.readouterr().out)
    assert doctor_out["ok"] is True
    assert doctor_out["sqlite_fts5"]["ok"] is True
    assert doctor_out["db_status"]["db_ready"] is True


def test_in_process_serve_forever_cues_and_missing_video(tmp_path: Path) -> None:
    db_path = _build_fixture_db(tmp_path / "transcripts.db")
    service = TranscriptQueryService(db_path)

    requests = "\n".join(
        [
            "",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            "   ",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "get_video_transcript",
                        "arguments": {
                            "video_id": "vidManual0001",
                            "language": "en",
                            "format": "cues",
                            "max_chars": 1000,
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "get_video_transcript",
                        "arguments": {"video_id": "vidMissing999"},
                    },
                }
            ),
        ]
    )
    stdin_buf = io.StringIO(requests + "\n")
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    server = StdioMcpServer(service, stdin=stdin_buf, stdout=stdout_buf, stderr=stderr_buf)

    exit_code = server.serve_forever()
    assert exit_code == 0
    assert stderr_buf.getvalue() == ""

    lines = stdout_buf.getvalue().splitlines()
    assert len(lines) == 3
    parsed = [json.loads(line) for line in lines]
    assert [p["id"] for p in parsed] == [1, 2, 3]
    cues_data = parsed[1]["result"]["structuredContent"]
    assert cues_data["found"] is True
    assert cues_data["format"] == "cues"
    assert len(cues_data["items"]) >= 1
    assert "cue_start_seq" not in cues_data["items"][0]

    missing_data = parsed[2]["result"]["structuredContent"]
    assert missing_data["found"] is False
    assert missing_data["video_id"] == "vidMissing999"
    assert missing_data["citation_url"] == "https://www.youtube.com/watch?v=vidMissing999&t=0s"


def test_addon_config_from_env_including_device_and_compute_type(tmp_path: Path) -> None:
    env = {
        "CVN_DOWNLOAD_DIR": str(tmp_path / "dl"),
        "CVN_METADATA_DIR": str(tmp_path / "meta"),
        "CVN_APP_DB_PATH": "",
        "CVN_GENERATED_SUBTITLES_DIR": str(tmp_path / "gen"),
        "CVN_TRANSCRIBE_BACKEND": "FASTER-WHISPER",
        "CVN_TRANSCRIBE_MODEL": "medium",
        "CVN_TRANSCRIBE_LANGUAGE": "ko",
        "CVN_TRANSCRIBE_DEVICE": "CUDA",
        "CVN_TRANSCRIBE_COMPUTE_TYPE": "FLOAT16",
        "CVN_TRANSCRIPT_JOURNAL_MODE": "delete",
        "CVN_TRANSCRIPT_DB_IMMUTABLE": "true",
    }
    cfg = AddonConfig.from_env(env)
    assert cfg.download_dir == tmp_path / "dl"
    assert cfg.metadata_dir == tmp_path / "meta"
    assert cfg.db_path == tmp_path / "meta" / "transcripts.db"
    assert cfg.app_db_path is None
    assert cfg.generated_subtitles_dir == tmp_path / "gen"
    assert cfg.transcribe_backend == "faster-whisper"
    assert cfg.transcribe_model == "medium"
    assert cfg.transcribe_language == "ko"
    assert cfg.transcribe_device == "cuda"
    assert cfg.transcribe_compute_type == "float16"
    assert cfg.journal_mode == "delete"
    assert cfg.db_immutable is True

    overridden = AddonConfig.from_env(
        env,
        transcribe_device="auto",
        transcribe_compute_type="int8_float16",
    )
    assert overridden.transcribe_device == "auto"
    assert overridden.transcribe_compute_type == "int8_float16"

    with pytest.raises(ValueError, match="Invalid boolean"):
        AddonConfig.from_env({"CVN_TRANSCRIPT_DB_IMMUTABLE": "maybe"})


def test_cli_normalize_argv_and_index_subcommand_with_sigterm(
    tmp_path: Path,
    capsys: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Shared flags must NEVER be misrouted to `index`.
    assert _normalize_argv(["--db", "/app/metadata/alt.db"]) == ["--db", "/app/metadata/alt.db"]
    assert _normalize_argv(["--metadata-dir", "/app/metadata"]) == [
        "--metadata-dir",
        "/app/metadata",
    ]
    assert _normalize_argv(["--json"]) == ["--json"]

    # Index-only flags still route cleanly for Docker Compose `run transcript-indexer --...`.
    assert _normalize_argv(["--transcribe", "faster-whisper", "--device", "cuda"]) == [
        "index",
        "--transcribe",
        "faster-whisper",
        "--device",
        "cuda",
    ]

    # End-to-end CLI `index` subcommand with --device/--compute-type/--journal-mode
    dl_dir = tmp_path / "downfolder"
    vdir = dl_dir / "channels" / "@demo [UC_CLI_01]" / "2026" / "2026-05-01 - Demo [vidCli0001]"
    vdir.mkdir(parents=True)
    (vdir / "video.en.vtt").write_text(
        "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nCLI index end to end\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "metadata" / "transcripts.db"
    before_handler = signal.getsignal(signal.SIGTERM) if hasattr(signal, "SIGTERM") else None

    rc = cli_main(
        [
            "index",
            "--download-dir",
            str(dl_dir),
            "--db",
            str(db_path),
            "--no-app-db",
            "--device",
            "cuda",
            "--compute-type",
            "float16",
            "--journal-mode",
            "delete",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "completed"
    assert out["tracks_indexed"] == 1
    if hasattr(signal, "SIGTERM"):
        assert signal.getsignal(signal.SIGTERM) == before_handler

    # Verify SIGTERM during indexing triggers clean unwind and restores handler.
    if hasattr(signal, "SIGTERM"):
        from cvn_transcript_mcp import indexer as indexer_mod

        real_upsert = TranscriptStore.upsert_video

        def _sigterm_mid_index(self: TranscriptStore, video: Any) -> None:
            real_upsert(self, video)
            os.kill(os.getpid(), signal.SIGTERM)

        monkeypatch.setattr(TranscriptStore, "upsert_video", _sigterm_mid_index)
        rc_sig = cli_main(
            [
                "index",
                "--download-dir",
                str(dl_dir),
                "--db",
                str(db_path),
                "--no-app-db",
                "--journal-mode",
                "delete",
            ]
        )
        assert rc_sig == 0
        assert signal.getsignal(signal.SIGTERM) == before_handler
        assert indexer_mod is not None
        with TranscriptStore(db_path, read_only=True) as store:
            latest = store.get_stats().latest_run
            assert latest is not None
            assert latest.status != "running"


def test_mcp_get_index_status_redacts_legacy_db_host_paths(tmp_path: Path) -> None:
    db_path = _build_fixture_db(tmp_path / "transcripts.db")

    # Simulate pre-existing legacy DB rows containing raw absolute host paths.
    legacy_samples = [
        f"Failed parsing '/Users/alice/Private Archive/vid_{i}.vtt' from /tmp/cvn-tx-{i}/a.wav"
        for i in range(25)
    ]
    legacy_notes = r"Fatal on C:\Users\bob\NAS\secret.mp4 and /volume1/vault/video.mkv"
    conn = sqlite3.connect(str(db_path))
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO index_runs (
                    mode, status, started_at, finished_at, duration_ms,
                    errors_count, error_samples_json, notes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "incremental",
                    "completed_with_errors",
                    "2026-05-30T00:00:00Z",
                    "2026-05-30T00:00:01Z",
                    1000,
                    25,
                    json.dumps(legacy_samples),
                    legacy_notes,
                ),
            )
    finally:
        conn.close()

    server = StdioMcpServer(TranscriptQueryService(db_path))
    resp = _call_rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "get_index_status", "arguments": {}},
        },
    )
    serialized = json.dumps(resp)
    for forbidden in ("/Users/", "/tmp/", "/volume1/", r"C:\Users", "alice", "bob"):
        assert forbidden not in serialized

    latest_run = resp["result"]["structuredContent"]["latest_run"]
    assert len(latest_run["error_samples"]) == 20
    assert all(len(entry) <= 240 for entry in latest_run["error_samples"])
    assert "<redacted-path>" in latest_run["notes"]

