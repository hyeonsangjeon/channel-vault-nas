---
title: 자막 검색 & MCP (선택)
description: >-
  핵심 Channel Vault NAS 이미지에 ML 의존성을 넣지 않고, 기존 yt-dlp 자막이나
  선택형 로컬 Whisper/MLX 전사 결과를 전용 SQLite FTS5 DB로 색인해 읽기 전용
  stdio MCP 서버로 연결하는 방법을 안내합니다.
---

# 자막 검색 & MCP (선택)

`addons/transcript-mcp/` 애드온은 보관된 `.vtt`·`.srt` 자막(및 선택적 로컬
Whisper 또는 Apple Silicon MLX 전사 결과)을 전용 SQLite FTS5 색인
(`metadata/transcripts.db`)으로 만들고, 타임스탬프 인용을 지원하는 읽기 전용
stdio MCP 서버(`cvn-transcript mcp`)를 제공합니다.

## 설계 원칙: 100% 선택형(opt-in)

- **핵심 NAS 이미지 경량 유지.** `compose.release.yml`과
  `docker-compose.yml`의 핵심 `channel-vault-nas-api`,
  `channel-vault-nas-web` 이미지는 전혀 변경되지 않으며 ML·전사 의존성이
  들어가지 않습니다.
- **`metadata/app.db` 무수정.** 자막 큐, 병합 세그먼트, FTS5 테이블은 모두
  별도의 재구축 가능한 `metadata/transcripts.db`에 저장됩니다. API와의 SQLite
  쓰기 락 경합, Alembic 스키마 결합, `app.db` 시작 백업 비대화가 없습니다.
- **디스크 우선·비파괴 원칙.** 기본값(`--write-sidecar none`)에서는
  `downfolder/`를 읽기 전용으로만 스캔합니다. `transcripts.db`를 지워도
  디스크 파일에서 다시 만들 수 있습니다.

## 아키텍처

```mermaid
flowchart LR
  DF["downfolder/ (기본 읽기 전용)"] --> IDX["cvn-transcript index"]
  APP["metadata/app.db (선택, 읽기 전용)"] -. 메타데이터 보강 .-> IDX
  IDX --> TDB["metadata/transcripts.db (SQLite FTS5)"]
  TDB -- "읽기 전용 (?mode=ro)" --> MCP["cvn-transcript mcp (stdio, 네트워크 없음)"]
  MCP --> CLIENTS["Claude Desktop / Copilot CLI / Cursor"]
```

파이프라인의 주요 동작 방식:

- **디스크 우선 스캐너.** 기본
  [파일시스템 규칙](../reference/filesystem.md)
  (`channels/<handle_or_title> [<cid>]/<year>/<date> - <title> [<vid>]/`)을
  탐색하며, `.channel-vault-quarantine`과 `.incomplete`는 건너뛰고 아카이브
  루트 밖으로 벗어나는 심볼릭 링크를 차단합니다.
- **선택적 읽기 전용 메타데이터 보강.** `--app-db`(또는 `CVN_APP_DB_PATH`)를
  지정하면 `metadata/app.db`를 읽기 전용(`file:app.db?mode=ro`,
  `PRAGMA query_only=ON`)으로 열어 채널·영상 제목 메타데이터를 보강합니다.
- **순수 표준 라이브러리 WebVTT/SRT 파서.** YouTube 자동 자막의 롤링 중복을
  제거하고 HTML 엔티티를 복원한 뒤 약 30초 / 450자 단위의 검색 세그먼트로
  병합합니다. 트랙 `source_kind` 우선순위는
  `manual > unknown > generated_stt > auto`이며(`search_transcripts`는 편의
  필터 별칭 `all`, `sidecar` [= `manual`/`auto`/`unknown`], `transcribed`
  [= `generated_stt`]도 허용), `(mtime_ns, size, sha256)`으로 변경 없는 파일은
  증분 건너뜁니다.
- **안전한 사이드카 쓰기 정책.** 기본값은 `--write-sidecar none`으로
  `downfolder/`에 아무 파일도 쓰지 않습니다. `--write-sidecar vtt` 또는
  `srt`를 명시적으로 켠 경우에만 원자적 쓰기(`tempfile + os.replace`)로
  생성하며 기존 `yt-dlp` 자막 파일은 절대 덮어쓰지 않습니다. `downfolder/`를
  읽기 전용 마운트로 유지하면서 생성 자막만 별도로 보관하려면
  `--generated-subtitles-dir <경로>`(또는 `compose.transcript-mcp.yml`이
  컨테이너로 전달하는 `CVN_GENERATED_SUBTITLES_DIR`)를 사용해 `/app/downfolder`는
  `:ro`로 둔 채 `/app/metadata/...` 아래 쓰기 가능한 폴더에 저장하세요.
- **안전한 FTS5 및 한글/CJK 검색.** 입력 질의를 안전하게 토큰화·이스케이프해
  FTS5 문법 주입을 차단하며, 한글/CJK 토큰에는 접두사 매칭을 자동 적용합니다.
  `substring_fallback`(`INSTR`)은 **한글/CJK** 질의에서 FTS5 결과가 0건일 때만
  자동 실행됩니다(임의의 라틴 문자 0건 질의에는 적용되지 않음).

## 빠른 시작 1: 기존 사이드카만 색인 (외부 파이썬 패키지 0개)

아카이브에 이미 `yt-dlp`가 받은 `.vtt`·`.srt` 자막이 있다면 ML 패키지나 GPU
없이 즉시 색인할 수 있습니다.

=== "로컬 파이썬 CLI (Python 3.11+)"

    ```bash
    pip install ./addons/transcript-mcp
    cvn-transcript index \
      --download-dir ./downfolder \
      --db ./metadata/transcripts.db

    # 터미널에서 바로 검색 확인
    cvn-transcript search "archive.txt" --db ./metadata/transcripts.db
    ```

=== "Docker Compose 오버레이"

    `compose.release.yml`(또는 `docker-compose.yml`) 위에 선택형
    `compose.transcript-mcp.yml` 오버레이를 얹어 실행합니다. 핵심 서비스는
    영향을 받지 않으며 지정한 프로파일 서비스만 1회 실행됩니다.

    ```bash
    docker compose -f compose.release.yml -f compose.transcript-mcp.yml \
      --profile transcript-index run --rm transcript-indexer
    ```

    색인기는 `CVN_DOWNLOAD_HOST_DIR`를 읽기 전용으로 마운트하고, 기본값으로
    오프라인(`CVN_TRANSCRIPT_INDEXER_NETWORK_MODE=none`) 및
    `CVN_TRANSCRIPT_JOURNAL_MODE=delete`로 동작하며
    `${CVN_METADATA_HOST_DIR:-./metadata}/transcripts.db`에만 기록합니다.

## 빠른 시작 2: Apple Silicon macOS 네이티브 MLX 전사

macOS의 Docker 컨테이너는 Apple Metal GPU 가속을 사용할 수 없습니다. Apple
Silicon Mac에서는 `[mlx]` 옵션을 macOS 네이티브로 설치하고 `--download-dir`
(또는 `CVN_DOWNLOAD_DIR`)로 마운트된 NAS 아카이브 폴더를 가리키는 것이 가장
빠릅니다.

```bash
pip install "./addons/transcript-mcp[mlx]"

cvn-transcript index \
  --download-dir /Volumes/nas/channel-vault/downfolder \
  --db ~/Library/Caches/channel-vault-nas/transcripts.db \
  --transcribe mlx-whisper \
  --model mlx-community/whisper-large-v3-turbo
```

NAS 공유 폴더는 읽기 전용으로 두고 생성된 `.vtt` 사이드카만 로컬 폴더에
따로 저장하려면 다음과 같이 실행합니다.

```bash
cvn-transcript index \
  --download-dir /Volumes/nas/channel-vault/downfolder \
  --db ~/Library/Caches/channel-vault-nas/transcripts.db \
  --transcribe mlx-whisper \
  --model mlx-community/whisper-large-v3-turbo \
  --write-sidecar vtt \
  --generated-subtitles-dir ~/Library/Caches/channel-vault-nas/subtitles
```

!!! warning "SMB/NFS 마운트 스캔 시 `transcripts.db`는 반드시 로컬 SSD에 두세요"
    macOS에서 NAS의 `downfolder/`를 SMB나 NFS로 마운트해 스캔할 때 `--db`는
    네트워크 공유 폴더가 아니라 Mac의 **로컬 SSD**(예:
    `~/Library/Caches/channel-vault-nas/transcripts.db`)에 지정하세요.
    SMB/NFS 위에서는 SQLite WAL 저널링과 파일 락이 멈추거나 DB가 손상될 수
    있습니다. 다른 기기에서 읽기 전용 스냅샷이 필요하면 색인이 완전히 끝난
    뒤에 `transcripts.db`를 NAS로 복사하세요(단일 파일 복사본을 만들 때는
    `CVN_TRANSCRIPT_JOURNAL_MODE=delete`를 사용할 수 있습니다).

## 빠른 시작 3: Linux NAS CPU/CUDA (`faster-whisper`) 또는 `whisper-cli`

Linux NAS나 홈서버에서는 `addons/transcript-mcp/Dockerfile`의 선택형
`faster-whisper` 타겟으로 빌드하거나, `[faster-whisper]` 파이썬 패키지를
설치하거나, 이미 설치된 외부 `whisper-cli` 바이너리를 호출할 수 있습니다.

=== "Docker Compose (`faster-whisper`)"

    ```bash
    CVN_TRANSCRIPT_IMAGE_TARGET=faster-whisper \
      docker compose -f compose.release.yml -f compose.transcript-mcp.yml \
      --profile transcript-index build transcript-indexer

    # 처음 모델을 내려받을 때만 bridge 네트워크를 활성화
    CVN_TRANSCRIPT_IMAGE_TARGET=faster-whisper \
      CVN_TRANSCRIPT_INDEXER_NETWORK_MODE=bridge \
      docker compose -f compose.release.yml -f compose.transcript-mcp.yml \
      --profile transcript-index run --rm transcript-indexer \
      --transcribe faster-whisper --model small
    ```

    `faster-whisper` 기본값은 CPU `int8`
    (`CVN_TRANSCRIBE_DEVICE=cpu`, `CVN_TRANSCRIBE_COMPUTE_TYPE=int8`, CLI 옵션
    `--device`, `--compute-type`에 대응)입니다. CPU 전용 NAS에서는 가벼운 모델
    (`tiny`, `base`, `small`)을 권장하며, NVIDIA CUDA GPU를 연결한 환경에서는
    `CVN_TRANSCRIBE_DEVICE=cuda`(또는 `auto`)와
    `CVN_TRANSCRIBE_COMPUTE_TYPE=float16`을 설정해 `medium` 또는
    `large-v3-turbo`를 사용할 수 있습니다. `/app/downfolder`를 `:ro`로 유지하면서
    생성된 `.vtt`/`.srt` 사이드카까지 저장하려면 `--write-sidecar vtt`(또는
    `srt`)와 함께 `CVN_GENERATED_SUBTITLES_DIR=/app/metadata/generated-subtitles`를
    지정하세요.

=== "로컬 파이썬 (`faster-whisper`)"

    ```bash
    pip install "./addons/transcript-mcp[faster-whisper]"

    cvn-transcript index \
      --download-dir ./downfolder \
      --db ./metadata/transcripts.db \
      --transcribe faster-whisper \
      --model small \
      --device cpu \
      --compute-type int8
    ```

    NVIDIA CUDA 호스트에서는 `--device cuda`(또는 `auto`)와
    `--compute-type float16`을 전달하거나 `CVN_TRANSCRIBE_DEVICE`,
    `CVN_TRANSCRIBE_COMPUTE_TYPE` 환경 변수를 설정하세요.

=== "외부 `whisper-cli` (추가 파이썬 패키지 없음)"

    호스트에 이미 `whisper`, `whisper-cli`, `whisper-cpp`가 설치되어 있다면
    파이썬 ML 패키지 없이 안전하게(`shell=False`, 실행 타임아웃 적용,
    `CVN_WHISPER_CLI_FLAVOR=openai-whisper|whisper-cpp`로 CLI 형식 선택)
    호출할 수 있습니다.

    ```bash
    cvn-transcript index \
      --download-dir ./downfolder \
      --db ./metadata/transcripts.db \
      --transcribe whisper-cli \
      --model small
    ```

## Docker Compose 기본값 및 Linux/NAS 운영

`compose.transcript-mcp.yml`은 `transcript-indexer`가 `./metadata`에 기록하고
강화된 `transcript-mcp` 컨테이너가 `./metadata`를 읽기 전용(`:ro`)으로 마운트하는
Linux/NAS 운영 환경에 맞춰 안전한 기본값을 제공합니다.

- **안전한 `:ro` SQLite 읽기 (`CVN_TRANSCRIPT_JOURNAL_MODE=delete`,
  `CVN_TRANSCRIPT_DB_IMMUTABLE=false`).** Compose에서는
  `CVN_TRANSCRIPT_JOURNAL_MODE` 기본값을 `delete`로 두어 읽기 전용 `:ro`
  `transcript-mcp` 컨테이너가 WAL/SHM 충돌 없이 커밋된 색인을 안전하게 읽도록
  하며, `CVN_TRANSCRIPT_DB_IMMUTABLE` 기본값은 `false`입니다.
  `CVN_TRANSCRIPT_DB_IMMUTABLE=true`는 실행 중 갱신되지 않는 정적 스냅샷에만
  사용하세요.
- **Linux/NAS 파일 소유권 (`CVN_TRANSCRIPT_USER`,
  `CVN_TRANSCRIPT_MCP_USER`).** `transcript-indexer`는 Linux/NAS에서 핵심
  `api` 컨테이너의 `./metadata` 소유권과 맞추기 위해 `CVN_TRANSCRIPT_USER`
  기본값이 `0:0`입니다. `./metadata`가 비루트 NAS 사용자 소유라면
  `CVN_TRANSCRIPT_USER="$(id -u):$(id -g)"`로 덮어쓰세요. 읽기 전용
  `transcript-mcp` 서비스는 `CVN_TRANSCRIPT_MCP_USER`를 통해 항상 비루트
  `10001:10001`을 유지합니다.
- **오프라인 우선 색인 네트워크 (`CVN_TRANSCRIPT_INDEXER_NETWORK_MODE`).**
  오프라인 사이드카 색인을 위해 기본값이 `none`입니다. `faster-whisper` 모델을
  처음 내려받을 때만 `CVN_TRANSCRIPT_INDEXER_NETWORK_MODE=bridge`를 지정하세요.
- **`:ro` 미디어 유지 상태의 사이드카 출력 (`CVN_GENERATED_SUBTITLES_DIR`).**
  `compose.transcript-mcp.yml`은 `CVN_GENERATED_SUBTITLES_DIR`을 전달하므로
  `/app/downfolder`를 `:ro`로 유지한 채 `--write-sidecar vtt|srt` 출력을
  `/app/metadata/...` 아래 쓰기 가능한 폴더에 저장할 수 있습니다.
- **`faster-whisper` CPU/GPU 설정 (`CVN_TRANSCRIBE_DEVICE`,
  `CVN_TRANSCRIBE_COMPUTE_TYPE`).** 기본값은 `CVN_TRANSCRIBE_DEVICE=cpu`
  (`--device`)와 `CVN_TRANSCRIBE_COMPUTE_TYPE=int8`(`--compute-type`)입니다.
  NVIDIA GPU에서는 `cuda` 또는 `auto`와 예: `float16`을 사용하세요.

## AI 클라이언트를 읽기 전용 stdio MCP 서버에 연결하기

`cvn-transcript mcp`는 외부 런타임 패키지 없이 표준 `stdin`/`stdout` 위에서
JSON-RPC 2.0 MCP 프로토콜을 제공합니다. 로컬 CLI로 직접 실행하거나 강화된
Docker Compose 오버레이(`-T` 옵션으로 TTY 할당을 꺼서 `stdout`을 깨끗한
JSON-RPC 프레임 전용으로 유지)로 연결할 수 있습니다.

```bash
# 로컬 CLI 실행
cvn-transcript mcp --db /path/to/metadata/transcripts.db

# Docker Compose 오버레이 실행 (읽기 전용 컨테이너, 네트워크 없음, metadata만 마운트)
docker compose -f compose.release.yml -f compose.transcript-mcp.yml \
  --profile transcript-mcp run --rm -T transcript-mcp
```

=== "Claude Desktop"

    `claude_desktop_config.json`에 추가:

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

    또는 Docker Compose 오버레이로 실행:

    ```json
    {
      "mcpServers": {
        "channel-vault-transcripts": {
          "command": "docker",
          "args": [
            "compose",
            "-f", "/absolute/path/to/compose.release.yml",
            "-f", "/absolute/path/to/compose.transcript-mcp.yml",
            "--profile", "transcript-mcp",
            "run", "--rm", "-T", "transcript-mcp"
          ]
        }
      }
    }
    ```

=== "GitHub Copilot CLI"

    `~/.copilot/mcp-config.json`에 추가:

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

=== "Cursor"

    `.cursor/mcp.json`(워크스페이스) 또는 `~/.cursor/mcp.json`(전역)에 추가:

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

## 읽기 전용 MCP 도구 5종

모든 도구는 읽기 전용 주석(`readOnlyHint: true`, `destructiveHint: false`,
`idempotentHint: true`, `openWorldHint: false`)으로 선언되며, 제한된 출력
크기와 타임스탬프가 포함된 YouTube 인용 링크
(`https://www.youtube.com/watch?v=<video_id>&t=<seconds>s`)를 반환합니다.

| 도구 이름 | 역할 | 주요 기능 |
| --- | --- | --- |
| `search_transcripts` | 색인된 자막 세그먼트 전문 검색 | `channel_id`, `video_id`, `language`, `source_kind`(정규 값 `manual`, `auto`, `generated_stt`, `unknown` 및 편의 별칭 `all`, `sidecar` [= `manual`/`auto`/`unknown`], `transcribed` [= `generated_stt`]), `date_from`, `date_to`, `limit`, `offset` 필터 지원; 관련도 순 스니펫과 타임스탬프·인용 URL 반환; **한글/CJK** 질의에서 FTS5 결과가 0건일 때만 자동으로 `substring_fallback`(`INSTR`) 실행(임의의 라틴 문자 0건 질의 제외) |
| `get_video_transcript` | 특정 영상의 전체 또는 구간 자막 조회 | `cursor_seq` 페이지네이션과 `max_chars` 상한으로 안전한 구간 읽기 및 세그먼트별 타임스탬프 제공 |
| `list_indexed_channels` | `transcripts.db`에 색인된 채널 목록 조회 | 선택적 `query`, `limit`, `offset` 지원; 채널 식별자·제목과 채널별 `video_count`, `videos_with_transcript`, `track_count` 반환 |
| `list_indexed_videos` | 색인된 영상 및 보유 자막 트랙 목록 조회 | `channel_id`, `title_query`, `language`, `has_transcript`, `date_from`, `date_to`, `limit`, `offset` 필터 지원; 업로드 날짜, 트랙 언어, 트랙별 세그먼트 수 등 메타데이터 반환 |
| `get_index_status` | 색인 상태 및 커버리지 요약 조회 | 스키마 버전, 마지막 색인 실행 요약, 전체 통계, 트랙 유형별 분포 반환(호스트 절대 경로 미노출) |

## 보안 가드레일

- **네트워크 포트 미개방.** MCP 서버는 stdio JSON-RPC 2.0만 사용합니다.
  Docker 실행 시 `transcript-mcp` 서비스는 비루트 `10001:10001`
  (`CVN_TRANSCRIPT_MCP_USER`)과 `network_mode: none`, `read_only: true`로
  격리되며, `transcript-indexer`도 초기 모델 다운로드 시 `bridge`를 명시하지
  않는 한 기본 `network_mode: none`
  (`CVN_TRANSCRIPT_INDEXER_NETWORK_MODE=none`)으로 실행됩니다.
- **MCP에서 `downfolder/` 및 `app.db` 접근 차단.** MCP 서버는
  `transcripts.db`만 SQLite 읽기 전용(`?mode=ro`, `PRAGMA query_only=ON`)으로
  엽니다. Docker에서는 `metadata` 디렉터리만 읽기 전용으로 마운트하며,
  미디어 파일이나 임의의 호스트 경로·서브프로세스에 접근하지 않습니다.
- **호스트 절대 경로 비노출.** `get_index_status`를 포함한 모든 도구 응답에
  호스트 절대 경로를 노출하지 않습니다.
- **출력 크기 상한과 타임스탬프 인용.** 검색 결과 수, 스니펫 길이,
  `get_video_transcript` 페이지 크기(`max_chars`, `cursor_seq`)에 상한을 두어
  컨텍스트 폭주를 막고, 모든 검색 결과에 타임스탬프 인용을 제공합니다.
- **프로토콜 스트림 분리.** `stdout`은 JSON-RPC 프레임 전용이며, 모든
  진단 로그는 `stderr`로만 출력합니다.

## CLI 명령어

| 명령어 | 설명 |
| --- | --- |
| `cvn-transcript index` | `downfolder/`를 스캔해 `.vtt`/`.srt` 사이드카를 파싱하고(선택 시 로컬 전사 수행) `transcripts.db`를 증분 갱신 |
| `cvn-transcript search <query>` | 터미널에서 직접 FTS5/부분 문자열 검색을 실행하고 타임스탬프 결과 출력 |
| `cvn-transcript mcp` | `transcripts.db` 대상 읽기 전용 stdio JSON-RPC 2.0 MCP 서버 시작 |
| `cvn-transcript status` | 색인된 채널·영상·트랙·세그먼트 수와 최근 색인 실행 요약 출력 |
| `cvn-transcript doctor` | Python 버전, SQLite FTS5 지원, 선택형 전사기(`mlx-whisper`, `faster-whisper`, `whisper-cli`, `ffmpeg`) 및 경로 접근성 진단 |

주요 환경 변수:

- `CVN_DOWNLOAD_DIR`: 스캔할 아카이브 루트(기본 `./downfolder`; Compose에서는 `/app/downfolder`)
- `CVN_METADATA_DIR`: `transcripts.db`가 위치할 메타데이터 디렉터리(기본 `./metadata`; Compose에서는 `/app/metadata`)
- `CVN_TRANSCRIPT_DB_PATH`: `transcripts.db` 경로 직접 지정
- `CVN_APP_DB_PATH`: 읽기 전용 메타데이터 보강에 사용할 `metadata/app.db` 경로(비활성화는 `""`)
- `CVN_GENERATED_SUBTITLES_DIR`: 생성된 `.vtt`/`.srt` 사이드카를 별도로 저장할 디렉터리(`compose.transcript-mcp.yml`이 전달하므로 `/app/downfolder`를 `:ro`로 유지한 채 `--write-sidecar vtt|srt`를 `/app/metadata/...` 아래 쓰기 가능한 폴더에 기록 가능)
- `CVN_TRANSCRIBE_BACKEND`: 전사 백엔드(`none` 기본, `mlx-whisper`, `faster-whisper`, `whisper-cli`)
- `CVN_TRANSCRIBE_MODEL`: 선택한 전사기의 모델명 또는 로컬 모델 경로
- `CVN_TRANSCRIBE_DEVICE`: `faster-whisper` 장치(`--device`, 기본 `cpu`; NVIDIA GPU는 `cuda` 또는 `auto`)
- `CVN_TRANSCRIBE_COMPUTE_TYPE`: `faster-whisper` 연산 타입(`--compute-type`, 기본 `int8`; CUDA에서는 예: `float16`)
- `CVN_TRANSCRIPT_WRITE_SIDECAR`: 사이드카 저장 정책(`none` 기본, `vtt`, `srt`)
- `CVN_TRANSCRIPT_JOURNAL_MODE`: SQLite 저널 모드(단독 CLI 기본 `wal`; `compose.transcript-mcp.yml` 기본 `delete`로 읽기 전용 `:ro` `transcript-mcp` 컨테이너가 WAL/SHM 충돌 없이 커밋된 색인을 안전하게 읽도록 유지)
- `CVN_TRANSCRIPT_DB_IMMUTABLE`: SQLite `immutable=1`로 `transcripts.db` 열기(CLI 및 `compose.transcript-mcp.yml` 기본 `false`; 정적 스냅샷에만 `true` 설정)
- `CVN_TRANSCRIPT_USER`: `compose.transcript-mcp.yml`의 `transcript-indexer` UID:GID(Linux/NAS에서 핵심 `api` 컨테이너의 `./metadata` 소유권과 맞추기 위한 기본 `0:0`; 비루트 NAS 사용자 소유 시 `CVN_TRANSCRIPT_USER="$(id -u):$(id -g)"`로 재정의)
- `CVN_TRANSCRIPT_MCP_USER`: `compose.transcript-mcp.yml`의 `transcript-mcp` UID:GID(기본 비루트 `10001:10001`)
- `CVN_TRANSCRIPT_INDEXER_NETWORK_MODE`: `compose.transcript-mcp.yml`의 `transcript-indexer` 네트워크 모드(오프라인 사이드카 색인 기본 `none`; `faster-whisper` 모델 최초 다운로드 시에만 `bridge` 설정)
- `CVN_WHISPER_CLI_FLAVOR`: 외부 CLI 형식(`openai-whisper` 기본, 또는 `whisper-cpp`)
- `CVN_TRANSCRIPT_IMAGE_TARGET`: `compose.transcript-mcp.yml` 빌드 타겟(기본 `sidecar`, 또는 `faster-whisper`)

단발 URL 다운로드에 대한 내장 구문 검색이나 HTTP MCP 컬렉션이 필요하다면
자매 도구 비교 안내인 [Channel Vault NAS가 나에게 맞을까요?](../about/comparison.md)를
참고하세요.
