# Channel Vault NAS Transcript Search & MCP Add-on (`cvn-transcript-mcp`)

Opt-in, local-first subtitle indexer and read-only stdio MCP server for
Channel Vault NAS archives.

- **Zero mandatory third-party Python dependencies** (Python 3.11+ stdlib only for
  sidecar `.vtt`/`.srt` indexing, SQLite FTS5 search, CLI, and JSON-RPC 2.0 MCP stdio).
- **Zero changes to core NAS images or `metadata/app.db`.** All subtitle cues,
  segments, and FTS5 tables are stored in a dedicated, rebuildable
  `metadata/transcripts.db`.
- **Disk-first & read-only by default.** `downfolder/` is never modified unless
  you explicitly enable `--write-sidecar vtt|srt`.

## Installation

### Sidecar-only (zero third-party runtime dependencies)

```bash
pip install ./addons/transcript-mcp
```

### Optional local transcription extras

```bash
# Apple Silicon macOS (Metal GPU via mlx-whisper)
pip install "./addons/transcript-mcp[mlx]"

# Linux CPU / NVIDIA CUDA (faster-whisper + ffmpeg)
pip install "./addons/transcript-mcp[faster-whisper]"
```

External `whisper` / `whisper-cli` / `whisper-cpp` binaries are also supported via
`--transcribe whisper-cli` with zero additional Python dependencies.

## Docker Compose Overlay

Use `compose.transcript-mcp.yml` alongside `compose.release.yml` or
`docker-compose.yml`. Every add-on service is gated behind an explicit Compose
profile so default `docker compose up` behavior is unaffected.

```bash
# 1. Index existing .vtt/.srt sidecars (lean sidecar image, zero ML deps, network=none)
docker compose -f compose.release.yml -f compose.transcript-mcp.yml \
  --profile transcript-index run --rm transcript-indexer

# 2. Optional Linux faster-whisper build & transcription pass
#    (enable bridge networking only on first run if pulling HuggingFace models)
CVN_TRANSCRIPT_IMAGE_TARGET=faster-whisper \
  docker compose -f compose.release.yml -f compose.transcript-mcp.yml \
  --profile transcript-index build transcript-indexer

CVN_TRANSCRIPT_IMAGE_TARGET=faster-whisper \
CVN_TRANSCRIPT_INDEXER_NETWORK_MODE=bridge \
  docker compose -f compose.release.yml -f compose.transcript-mcp.yml \
  --profile transcript-index run --rm transcript-indexer \
  --transcribe faster-whisper --model small --device cpu --compute-type int8

# 3. Start hardened read-only stdio MCP server (no TTY, no network, metadata-only mount)
docker compose -f compose.release.yml -f compose.transcript-mcp.yml \
  --profile transcript-mcp run --rm -T transcript-mcp
```

### Key Compose & Environment Defaults

| Variable | Compose Default | Notes |
| --- | --- | --- |
| `CVN_TRANSCRIPT_JOURNAL_MODE` | `delete` | Rollback journal mode works cleanly with `:ro` mounts without WAL staleness. |
| `CVN_TRANSCRIPT_DB_IMMUTABLE` | `false` | Keeps real SQLite read locks so `transcript-mcp` reads fresh indexer writes cleanly on `:ro` mounts. |
| `CVN_TRANSCRIPT_USER` | `0:0` | Matches core `api` container root ownership of `./metadata` on Linux/NAS; override with `$(id -u):$(id -g)` for host-owned dirs. |
| `CVN_TRANSCRIPT_MCP_USER` | `10001:10001` | Runs `transcript-mcp` as an unprivileged read-only user. |
| `CVN_TRANSCRIPT_INDEXER_NETWORK_MODE` | `none` | Offline by default; set to `bridge` only when downloading HuggingFace models on first `faster-whisper` run. |
| `CVN_GENERATED_SUBTITLES_DIR` | *(empty)* | Set to a writable path (e.g. `/app/metadata/generated-subtitles`) when enabling `--write-sidecar vtt\|srt` while `/app/downfolder` is mounted `:ro`. |
| `CVN_TRANSCRIBE_DEVICE` / `--device` | `cpu` | Inference device for `faster-whisper` (e.g. `cpu`, `cuda`, `auto`). |
| `CVN_TRANSCRIBE_COMPUTE_TYPE` / `--compute-type` | `int8` | Compute precision for `faster-whisper` (e.g. `int8`, `float16`, `float32`). |
| `CVN_TRANSCRIPT_MCP_METADATA_HOST_DIR` | `${CVN_METADATA_HOST_DIR:-./metadata}` | Optional isolated host directory mount for `transcript-mcp` (read-only). |

## MCP Client Configuration

### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "channel-vault-transcripts": {
      "command": "cvn-transcript",
      "args": ["mcp", "--db", "/absolute/path/to/metadata/transcripts.db"]
    }
  }
}
```

### GitHub Copilot CLI (`~/.copilot/mcp-config.json`)

```json
{
  "mcpServers": {
    "channel-vault-transcripts": {
      "type": "local",
      "command": "cvn-transcript",
      "args": ["mcp", "--db", "/absolute/path/to/metadata/transcripts.db"],
      "tools": ["*"]
    }
  }
}
```

### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "channel-vault-transcripts": {
      "command": "cvn-transcript",
      "args": ["mcp", "--db", "/absolute/path/to/metadata/transcripts.db"]
    }
  }
}
```

## Read-Only MCP Tools

All tools declare `readOnlyHint: true`, `destructiveHint: false`,
`idempotentHint: true`, and `openWorldHint: false`:

| Tool | Description |
| --- | --- |
| `search_transcripts` | FTS5 + CJK substring search with timestamped YouTube citation URLs |
| `get_video_transcript` | Paginated segments, cues, or plain text for one video (`max_chars` + `cursor_seq`) |
| `list_indexed_channels` | List indexed channels with video and transcript coverage counts |
| `list_indexed_videos` | List indexed videos and available tracks with metadata filters |
| `get_index_status` | Index readiness, schema version, counts, and latest run summary |

## CLI Reference

| Command | Purpose |
| --- | --- |
| `cvn-transcript index` | Scan `downfolder/`, index sidecars, optionally transcribe, and update `transcripts.db` |
| `cvn-transcript search <query>` | Search indexed segments from the terminal (`--json`, `--channel`, `--video`, `--language`, `--source-kind`) |
| `cvn-transcript mcp` | Run the newline-delimited JSON-RPC 2.0 stdio MCP server (`--db`, `--immutable`) |
| `cvn-transcript status` | Show indexed counts and latest run summary (`--json`) |
| `cvn-transcript doctor` | Verify Python >=3.11, SQLite FTS5, DB readiness, `ffmpeg`, and transcriber availability |

## Security Boundaries

- **Read-only MCP access:** `cvn-transcript mcp` opens `transcripts.db` with
  SQLite `?mode=ro`, `PRAGMA query_only=ON`, and `PRAGMA temp_store=MEMORY`
  (paired with `CVN_TRANSCRIPT_JOURNAL_MODE=delete` and
  `CVN_TRANSCRIPT_DB_IMMUTABLE=false` in Docker Compose so `:ro` mounts read
  fresh writes without WAL conflicts; pass `--immutable` only for static
  snapshots). It never opens `downfolder/`, `app.db`, or `runtime/`.
- **Hardened Docker runtime:** `transcript-indexer` runs with `init: true`,
  `read_only: true`, `network_mode: none` by default, `cap_drop: [ALL]`,
  `no-new-privileges:true`, and a bounded `/tmp` `tmpfs`. `transcript-mcp` runs
  as non-root (`10001:10001`) with `read_only: true`, `network_mode: none`,
  `cap_drop: [ALL]`, `no-new-privileges:true`, a bounded `/tmp` `tmpfs`, and a
  metadata-only `:ro` bind mount.
- **No host path leaks & strict input validation:** Tool errors, persisted run
  diagnostics, and status responses redact absolute host filesystem paths;
  invalid IDs, language tags, or path traversal strings are rejected cleanly.
- **Clean stdio framing:** `stdout` carries JSON-RPC 2.0 frames exclusively;
  diagnostics go strictly to `stderr`.
