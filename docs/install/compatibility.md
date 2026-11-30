# Compatibility and real NAS reports

Channel Vault NAS publishes multi-architecture images for `linux/amd64` and
`linux/arm64`. The Compose release uses the same images on Docker Desktop,
Synology Container Manager, QNAP Container Station, Portainer, and other Docker
hosts.

## What has been verified

| Environment | Status | Evidence |
| --- | --- | --- |
| Docker Desktop on Apple Silicon | Verified | API/Web Compose startup, health checks, browser smoke tests, and real `yt-dlp` worker passes |
| DSM-compatible x86 NAS | Maintainer smoke-tested | Docker 20.10 + Compose 1.28.5 no-clone pull/start, health checks, persistent mounts, channel registration, automatic backup, restart, and library indexing |
| `linux/amd64` image | Published and pull-tested | Multi-architecture manifest and anonymous Docker Hub pull smoke |
| `linux/arm64` image | Published and pull-tested | Multi-architecture manifest and anonymous Docker Hub pull smoke |
| Synology DSM Container Manager | Compose instructions available | More model and DSM-version reports wanted |
| QNAP Container Station | Compose instructions available | Hardware report wanted |
| Unraid, TrueNAS SCALE, UGREEN, ZimaOS | Standard Compose expected | Community verification wanted |

"Published" proves that the image can be pulled for that architecture. It does
not replace a report from the NAS hardware you own, so unverified combinations
are labeled honestly.

## Share a two-minute report

Channel Vault does not collect install telemetry. Add a short report to the
[NAS compatibility discussion](https://github.com/hyeonsangjeon/channel-vault-nas/discussions/7)
with:

- NAS or host model and OS version
- CPU architecture (`amd64` or `arm64`)
- install path (Compose, Container Manager, Container Station, Portainer, other)
- Channel Vault version
- working, working with notes, or blocked

Remove tokens, passwords, public IP addresses, and private channel URLs before
posting logs.

Docker Hub and GHCR both support anonymous pulls. The `0.3.1`
multi-architecture manifests are verified for `linux/amd64` and `linux/arm64`.

## Run the 1-minute verification helper

If you already started `compose.release.yml`, run
[`scripts/verify-nas-compat.sh`](https://github.com/hyeonsangjeon/channel-vault-nas/blob/main/scripts/verify-nas-compat.sh)
from your NAS or Docker host to check the Compose config, web root (`/`), and
`/api/health`, then print a secret-redacted Markdown report ready for
[Discussion #7](https://github.com/hyeonsangjeon/channel-vault-nas/discussions/7):

```bash
curl -fsSLO https://raw.githubusercontent.com/hyeonsangjeon/channel-vault-nas/main/scripts/verify-nas-compat.sh
chmod +x verify-nas-compat.sh
./verify-nas-compat.sh \
  --compose-file compose.release.yml \
  --host-label "Synology DS920+ / DSM 7.2" \
  --install-path "Synology Container Manager"
```

Useful options:

- `--web-url http://127.0.0.1:5173`: probe a custom local port or URL (defaults
  to `CVN_WEB_PORT`, `5173`). If `CVN_AUTH_TOKEN` is set in the environment, it
  is sent as a Bearer header and never printed.
- `--check-manifests`: also verify `linux/amd64` and `linux/arm64` on the
  published API and web manifests with `docker manifest inspect`.
- `--dry-run`: validate `compose.release.yml` syntax and extract the release
  version without contacting live HTTP endpoints or Docker Hub.
- `--json`: output a structured JSON summary (including the redacted Markdown
  report).

The script omits hostnames and host paths and redacts IP addresses, URLs, and
tokens before printing. Still review the output before posting.

## Minimum runtime

- Docker Engine with Compose v2 (recommended), or legacy `docker-compose`
  1.28.5 for older Synology packages
- writable host folders for metadata, archived media, and runtime settings
- outbound HTTPS access for source metadata and media requests
- enough free space for the selected channel and quality

Start with the [Docker install](docker.md), then use the
[Synology/QNAP guide](nas.md) for NAS folder paths.
