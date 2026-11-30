# Channel Vault NAS가 나에게 맞을까요?

모든 사람에게 가장 좋은 유튜브 아카이버는 없습니다. NAS에서 오래 사용할 흐름을
기준으로 고르세요.

| 이런 경우 | 먼저 살펴볼 도구 |
| --- | --- |
| 완성도 높은 미디어 서버, 검색, 재생, 큰 사용자 커뮤니티가 중요함 | [TubeArchivist](https://github.com/tubearchivist/tubearchivist) |
| 단순하고 성숙한 구독 다운로드 흐름이 필요함 | [Pinchflat](https://github.com/kieraneglin/pinchflat) |
| 채널 구독과 파일시스템 중심 다운로드가 필요함 | [TubeSync](https://github.com/meeb/tubesync) 또는 [ytdl-sub](https://github.com/jmbannon/ytdl-sub) |
| 모바일 공유, 마운트 자막 구문 검색, 내장 HTTP MCP 컬렉션을 갖춘 가벼운 단발 URL·플레이리스트 큐가 필요함 | [`youtube-dl-nas`](https://github.com/hyeonsangjeon/youtube-dl-nas) |
| 기존 NAS 폴더나 `archive.txt`가 있고, 건너뜀/누락 판단을 직접 보며 디스크에서 복구하고, 보관한 영상이 채널 목록에서 빠졌는지 알고 싶음 | **Channel Vault NAS** |

## Channel Vault NAS와 `youtube-dl-nas` 비교

[`youtube-dl-nas`](https://github.com/hyeonsangjeon/youtube-dl-nas)와 Channel
Vault NAS는 같은 제작자가 만든 **상호 보완형 자매 도구**입니다. 한 도구가
다른 도구를 대체하지 않으며, 같은 NAS에서 함께 쓰기 좋습니다. 스마트폰이나
브라우저에서 보내는 일회성 URL은 `youtube-dl-nas`로 받고, 장기 채널 백업은
Channel Vault NAS로 운영하세요.

| 항목 | [`youtube-dl-nas`](https://github.com/hyeonsangjeon/youtube-dl-nas) | **Channel Vault NAS** |
| --- | --- | --- |
| **핵심 역할** | 단일 URL·플레이리스트 다운로드 큐 | 채널 단위 정기 증분 아카이빙 |
| **모바일·빠른 수집** | Android PWA/HTTP Shortcut, iOS Smart Share v2, 데스크톱 북마클릿 | 아카이브 운영 콘솔(채널을 한 번 등록하고 제한된 일정으로 자동 백업) |
| **상태·복구 방식** | 파일 기반 JSON 상태 + 마운트 `/downfolder` 스캔(DB 불필요) | 디스크 우선 NAS 폴더 + `archive.txt` 재사용 + 재구축 가능한 SQLite 색인 |
| **원본 변화 추적** | 중복 검사 및 다운로드 기록 | **보존 감시(Preservation Watch)** 및 CSV/NDJSON 보존 매니페스트 내보내기 |
| **자막 검색 & MCP** | 마운트 자막 구문 검색 내장 + 내장 HTTP MCP 컬렉션 | 선택형 로컬 Whisper/MLX SQLite FTS5 색인 + 읽기 전용 stdio MCP 애드온([가이드](../usage/transcript-mcp.md)) |
| **컨테이너 구성** | 단일 Docker 컨테이너(`modenaf360/youtube-dl-nas`) | 경량 핵심 컨테이너 2개(`-api` + `-web`) + 선택형 자막/MCP Compose 오버레이 |

## Channel Vault가 강한 부분

- 기존 아카이브를 일부러 다시 받지 않고 가져오기
- `archive.txt` 판단을 화면에서 확인하고 검토하기
- **보관한 영상이 채널 목록에서 빠졌는지 확인**하고 로컬 보존 개수와 매니페스트로
  검토하기
- 파일시스템을 영구 데이터로, 데이터베이스를 재구축 가능한 색인으로 다루기
- 채널 동기화, 제한된 자동 다운로드, 큐 감사, 스토리지 복구를 하나의 운영 콘솔에
  모으기

## 보존 감시(Preservation Watch): 다운로드 뒤에도 확인하기

Channel Vault는 동기화할 때마다 알고 있는 영상을 조회된 채널 목록과 대조합니다.
목록에 없는 영상의 마지막 확인 시점이 기준 시간(기본 24시간)을 넘으면 원본을
누락으로 표시할 수 있습니다. 로컬 미디어 보관 기록이 있으면 **보존됨**으로
표시합니다. 목록에서 빠진 이유나 다른 곳에 사본이 없는지까지 증명하지는 않습니다.

- 대시보드와 채널마다 표시되는 **보존됨** 개수 — 묻힌 필터가 아니라 대표 지표입니다.
- 기록된 원본 누락과 로컬 보존 상태를 **보존 매니페스트**(CSV 또는 NDJSON)로 내보내기.
- 자동 삭제 없음. 원본이 사라지는 것은 내 사본을 지울 이유가 아니라 지킬 이유입니다.

기본 조회 한도는 업로드 500개입니다. 빈 조회 결과나 잘린 목록의 조회 범위보다
오래된 영상은 누락으로 판정하지 않습니다. 24시간은 첫 누락 시점이 아니라 마지막
확인 시점부터 계산하므로, 그동안 계속 없었다는 뜻은 아닙니다.
[런타임 제한](../reference/runtime-flags.md#preservation-watch-limits)을 참고하세요.

다른 프로젝트도 계속 바뀝니다. 이 페이지를 완전한 기능 비교표로 보지 말고 각
프로젝트의 최신 문서를 확인하세요. Channel Vault는 원본 변화와 로컬 아카이브
복구를 같은 흐름에서 확인하는 데 집중합니다.

## 지금은 다른 도구가 더 맞을 수 있는 경우

- 성숙한 인앱 재생 환경이나 매우 큰 사용자 커뮤니티가 필요합니다.
- 쿠키 또는 인증된 비공개 영상 수집이 필요합니다. Channel Vault는 아직 지원되는
  쿠키 입력 흐름을 제공하지 않습니다.
- 운영 화면이 거의 없는 가장 작은 다운로드 도구를 원합니다.

Channel Vault는 아카이브 운영 콘솔입니다. Plex/Jellyfin을 대체하거나 원본 서비스의
접근 제어를 우회하는 도구가 아닙니다. 본인이 소유했거나 보관 권한이 있는 콘텐츠에
사용하세요.
