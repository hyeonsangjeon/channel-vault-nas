"""Tests for scripts/verify-nas-compat.sh."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "verify-nas-compat.sh"
COMPOSE_RELEASE_PATH = REPO_ROOT / "compose.release.yml"

_ISOLATED_ENV_VARS = (
    "CVN_API_IMAGE",
    "CVN_WEB_IMAGE",
    "CVN_AUTH_TOKEN",
    "CVN_WEB_PORT",
)


@pytest.fixture(scope="module", autouse=True)
def dispose_database_engine() -> Iterator[None]:
    """Override backend conftest DB teardown for this standalone script suite."""
    yield


@contextmanager
def _mock_nas_server(
    *,
    root_status: int = 200,
    health_status: int = 200,
    health_body: bytes = b'{"status":"ok"}',
) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Run a local stdlib HTTP server mocking `/` and `/api/health`."""
    recorded: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            recorded.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                }
            )
            if self.path == "/":
                self.send_response(root_status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<!doctype html><title>Channel Vault NAS</title>")
                return

            if self.path == "/api/health":
                self.send_response(health_status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(health_body)
                return

            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{port}", recorded
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run_script(
    *args: str,
    env_overrides: dict[str, str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in _ISOLATED_ENV_VARS:
        env.pop(key, None)
    if env_overrides:
        for key, value in env_overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return subprocess.run(
        [str(SCRIPT_PATH), *args],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


def _build_hermetic_bin(tmp_path: Path, *, exclude: set[str] | None = None) -> Path:
    """Create a temp bin dir with only the utilities needed by verify-nas-compat.sh."""
    temp_bin = tmp_path / "bin"
    temp_bin.mkdir(exist_ok=True)
    blocked = exclude or set()
    tools = (
        "bash",
        "sh",
        "awk",
        "sed",
        "tr",
        "uname",
        "basename",
        "dirname",
        "cat",
        "grep",
        "head",
        "cut",
        "mktemp",
        "rm",
        "env",
        "wc",
        "curl",
        "sw_vers",
    )
    for tool in tools:
        if tool in blocked:
            continue
        resolved = shutil.which(tool)
        if resolved is not None:
            link_path = temp_bin / tool
            if not link_path.exists():
                link_path.symlink_to(resolved)
    return temp_bin


def test_script_is_executable_and_valid_bash_syntax() -> None:
    assert SCRIPT_PATH.is_file()
    assert os.access(SCRIPT_PATH, os.X_OK)

    result = subprocess.run(
        ["bash", "-n", str(SCRIPT_PATH)],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_help_exits_zero_with_usage() -> None:
    result = _run_script("--help")
    assert result.returncode == 0
    assert "Usage:" in result.stdout
    assert "--compose-file" in result.stdout
    assert "--web-url" in result.stdout
    assert "--check-manifests" in result.stdout
    assert "--dry-run" in result.stdout
    assert "--json" in result.stdout


def test_dry_run_extracts_version_and_renders_discussion_template() -> None:
    result = _run_script(
        "--dry-run",
        "--compose-file",
        str(COMPOSE_RELEASE_PATH),
    )
    assert result.returncode == 0, result.stderr

    output = result.stdout
    assert "- NAS / host model:" in output
    assert "- OS and version:" in output
    assert "- CPU architecture:" in output
    assert "- Install path: Docker Compose" in output
    assert "- Channel Vault version: 0.3.1" in output
    assert "- Checks:" in output
    assert "  - compose_config:" in output
    assert "  - web_root: skipped (--dry-run)" in output
    assert "  - api_health: skipped (--dry-run)" in output
    assert "- Result: working with notes" in output
    assert "never paste access tokens" in output.lower()


def test_dry_run_without_docker_reports_skipped_instead_of_fake_pass(
    tmp_path: Path,
) -> None:
    temp_bin = _build_hermetic_bin(tmp_path, exclude={"docker", "docker-compose"})
    assert not (temp_bin / "docker").exists()
    assert not (temp_bin / "docker-compose").exists()

    result = _run_script(
        "--dry-run",
        "--compose-file",
        str(COMPOSE_RELEASE_PATH),
        env_overrides={"PATH": str(temp_bin)},
    )
    assert result.returncode == 0, result.stderr
    assert "compose_config: skipped (docker unavailable)" in result.stdout
    assert "- Channel Vault version: 0.3.1" in result.stdout


def test_live_http_probe_passes_and_redacts_secrets_and_ips() -> None:
    secret_token = "super-secret-token-123"
    leaked_ip = "192.168.1.42"
    leaked_ipv6 = "fe80::1a2b:3c4d"
    leaked_url = "https://admin:hunter2@nas.internal:5173/private"
    leaked_path = "/volume1/homes/alice/channel-vault"

    with _mock_nas_server(
        root_status=200,
        health_status=200,
        health_body=b'{"status":"ok"}',
    ) as (base_url, recorded):
        result = _run_script(
            "--compose-file",
            str(COMPOSE_RELEASE_PATH),
            "--web-url",
            base_url,
            "--install-path",
            "Synology Container Manager",
            "--host-label",
            (
                f"Synology DS920+ / DSM 7.2 {leaked_ip} {leaked_ipv6} "
                f"{leaked_url} {secret_token} {leaked_path}"
            ),
            env_overrides={"CVN_AUTH_TOKEN": secret_token},
        )

    assert result.returncode == 0, result.stderr
    combined_output = result.stdout + "\n" + result.stderr

    # Secret token, IPs, URLs, and host paths must never appear in stdout or stderr.
    assert secret_token not in combined_output
    assert leaked_ip not in combined_output
    assert leaked_ipv6 not in combined_output
    assert "hunter2" not in combined_output
    assert "nas.internal" not in combined_output
    assert "/volume1/homes/alice" not in combined_output
    assert base_url not in combined_output

    # Safe host/install details and check results remain readable.
    assert "Synology DS920+ / DSM 7.2" in result.stdout
    assert "- Install path: Synology Container Manager" in result.stdout
    assert "- Channel Vault version: 0.3.1" in result.stdout
    assert "web_root: pass (HTTP 200)" in result.stdout
    assert "api_health: pass (HTTP 200, status ok)" in result.stdout
    assert "- Result: working" in result.stdout

    # Verify both probes actually ran and sent the Bearer token.
    paths = [entry["path"] for entry in recorded]
    assert paths == ["/", "/api/health"]
    assert all(entry["authorization"] == f"Bearer {secret_token}" for entry in recorded)


def test_failing_api_health_exits_nonzero_and_reports_blocked() -> None:
    with _mock_nas_server(
        root_status=200,
        health_status=500,
        health_body=b'{"detail":"internal error"}',
    ) as (base_url, _recorded):
        result = _run_script(
            "--compose-file",
            str(COMPOSE_RELEASE_PATH),
            "--web-url",
            base_url,
        )

    assert result.returncode != 0
    assert "web_root: pass (HTTP 200)" in result.stdout
    assert "api_health: failed (HTTP 500)" in result.stdout
    assert "- Result: blocked" in result.stdout


def test_json_output_is_valid_and_redacted() -> None:
    result = _run_script(
        "--dry-run",
        "--json",
        "--compose-file",
        str(COMPOSE_RELEASE_PATH),
        "--host-label",
        "QNAP TS-464 / QTS 5.2 192.168.1.42 Bearer tok_abc123",
    )
    assert result.returncode == 0, result.stderr

    payload = json.loads(result.stdout)
    assert payload["channel_vault_version"] == "0.3.1"
    assert payload["result"] == "working with notes"
    assert payload["checks"]["web_root"]["status"] == "skipped"
    assert payload["checks"]["api_health"]["status"] == "skipped"
    assert "192.168.1.42" not in result.stdout
    assert "tok_abc123" not in result.stdout
    assert "QNAP TS-464 / QTS 5.2" in payload["host_model"]
    assert "- Channel Vault version: 0.3.1" in payload["markdown_report"]


def test_missing_compose_file_reports_blocked_without_leaking_path() -> None:
    secret_path = "/volume1/homes/alice/private-stack/compose.release.yml"
    result = _run_script(
        "--dry-run",
        "--compose-file",
        secret_path,
    )
    assert result.returncode != 0
    combined_output = result.stdout + "\n" + result.stderr
    assert secret_path not in combined_output
    assert "/volume1/homes/alice" not in combined_output
    assert "compose_config: failed (compose file not found)" in result.stdout
    assert "- Result: blocked" in result.stdout


@pytest.mark.parametrize(
    "firmware_label",
    [
        "Synology DS920+ / DSM 7.2.1.69057",
        "QNAP TS-464 / QTS 5.2.3.3006",
    ],
)
def test_four_part_nas_firmware_versions_remain_intact(firmware_label: str) -> None:
    result = _run_script(
        "--dry-run",
        "--json",
        "--compose-file",
        str(COMPOSE_RELEASE_PATH),
        "--host-label",
        firmware_label,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["host_model"] == firmware_label
    assert "[REDACTED-IP]" not in payload["host_model"]
    assert f"- NAS / host model: {firmware_label}" in payload["markdown_report"]


def test_ipv4_ipv4_mapped_ipv6_and_zone_id_bracketed_ipv6_are_fully_redacted() -> None:
    host_label = (
        "Synology DS920+ / DSM 7.2.1.69057 "
        "192.168.1.42 "
        "10.0.0.5:5173 "
        "203.0.113.5 "
        "0:0:0:0:0:ffff:192.168.1.42 "
        "::ffff:10.0.0.1 "
        "[fe80::1%eth0]:5173"
    )
    result = _run_script(
        "--dry-run",
        "--json",
        "--compose-file",
        str(COMPOSE_RELEASE_PATH),
        "--host-label",
        host_label,
    )
    assert result.returncode == 0, result.stderr
    combined_output = result.stdout + "\n" + result.stderr

    for forbidden in (
        "192.168.1.42",
        ".168.1.42",
        "10.0.0.5",
        "203.0.113.5",
        "ffff",
        "10.0.0.1",
        "fe80",
        "eth0",
        "5173",
    ):
        assert forbidden not in combined_output, f"unexpected leak: {forbidden}"

    payload = json.loads(result.stdout)
    assert payload["host_model"].startswith("Synology DS920+ / DSM 7.2.1.69057 ")
    assert payload["host_model"].count("[REDACTED-IP]") == 6


@pytest.mark.parametrize(
    ("raw_fragment", "forbidden_tokens"),
    [
        ('token="s3cr3t"', ("s3cr3t",)),
        ('{"token": "s3cr3t"}', ("s3cr3t",)),
        ('CVN_AUTH_TOKEN="s3cr3t"', ("s3cr3t",)),
        ('Bearer "s3cr3t"', ("s3cr3t",)),
        ("Basic dXNlcjpwYXNz", ("dXNlcjpwYXNz",)),
        ('X-CVN-Token: "s3cr3t"', ("s3cr3t",)),
        ("password='abc'", ("abc",)),
        ('secret="xyz"', ("xyz",)),
        ("smb://nas/share", ("smb://", "nas/share")),
        ("wss://internal.local/ws", ("wss://", "internal.local")),
        ("nfs://nas.lan/export", ("nfs://", "nas.lan")),
        ("ftp://files.local/archive", ("ftp://", "files.local")),
        ("path=/volume1/video", ("/volume1/video",)),
        ('"/Users/alice/vault"', ("/Users/alice/vault", "/Users/alice")),
        ("(/home/alice/archive)", ("/home/alice/archive", "/home/alice")),
        ("/Volumes/NAS/downfolder", ("/Volumes/NAS/downfolder", "/Volumes/NAS")),
    ],
)
def test_quoted_secrets_non_http_urls_and_host_paths_are_redacted(
    raw_fragment: str,
    forbidden_tokens: tuple[str, ...],
) -> None:
    result = _run_script(
        "--dry-run",
        "--compose-file",
        str(COMPOSE_RELEASE_PATH),
        "--host-label",
        f"Host {raw_fragment} ok",
    )
    assert result.returncode == 0, result.stderr
    combined_output = result.stdout + "\n" + result.stderr
    for forbidden in forbidden_tokens:
        assert forbidden not in combined_output, f"leaked {forbidden!r} from {raw_fragment!r}"


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://127.0.0.1:21",
        "gopher://127.0.0.1:70",
        "-k",
        "--help",
        "http://",
        "http://127.0.0.1:5173 extra",
    ],
)
def test_non_http_or_malformed_web_url_is_rejected(bad_url: str) -> None:
    result = _run_script(
        "--dry-run",
        "--compose-file",
        str(COMPOSE_RELEASE_PATH),
        "--web-url",
        bad_url,
    )
    assert result.returncode != 0
    assert "http://" in result.stderr or "https://" in result.stderr or "whitespace" in result.stderr
    assert bad_url not in result.stdout


def test_http_probe_passes_url_and_token_via_curl_stdin_config_and_restricts_proto(
    tmp_path: Path,
) -> None:
    temp_bin = _build_hermetic_bin(tmp_path, exclude={"curl", "docker", "docker-compose"})
    log_file = tmp_path / "curl_invocations.jsonl"
    fake_curl = temp_bin / "curl"
    fake_curl.write_text(
        f"""#!{sys.executable}
import json
import sys
from pathlib import Path

args = sys.argv[1:]
stdin_data = sys.stdin.read()

out_path = None
for idx, arg in enumerate(args):
    if arg == "-o" and idx + 1 < len(args):
        out_path = args[idx + 1]

if out_path:
    if "/api/health" in stdin_data:
        Path(out_path).write_text('{{"status":"ok"}}', encoding="utf-8")
    else:
        Path(out_path).write_text("<html>ok</html>", encoding="utf-8")

with Path({str(log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"args": args, "stdin": stdin_data}}) + "\\n")

sys.stdout.write("200")
""",
        encoding="utf-8",
    )
    fake_curl.chmod(fake_curl.stat().st_mode | stat.S_IXUSR)

    secret_token = 'tok"with\\specials'
    url_with_creds = "http://alice:hunter2@127.0.0.1:15173"
    result = _run_script(
        "--compose-file",
        str(COMPOSE_RELEASE_PATH),
        "--web-url",
        url_with_creds,
        env_overrides={
            "PATH": str(temp_bin),
            "CVN_AUTH_TOKEN": secret_token,
        },
    )
    assert result.returncode == 0, result.stderr
    combined_output = result.stdout + "\n" + result.stderr
    assert "hunter2" not in combined_output
    assert secret_token not in combined_output

    records = [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 2
    for record in records:
        args = record["args"]
        stdin_text = record["stdin"]
        assert "--proto" in args
        proto_idx = args.index("--proto")
        assert args[proto_idx + 1] == "=http,https"
        assert "-K" in args
        k_idx = args.index("-K")
        assert args[k_idx + 1] == "-"
        assert all("hunter2" not in a and "127.0.0.1" not in a for a in args)
        assert all("tok" not in a for a in args)
        assert 'url = "http://alice:hunter2@127.0.0.1:15173/' in stdin_text
        assert 'header = "Authorization: Bearer tok\\"with\\\\specials"' in stdin_text


