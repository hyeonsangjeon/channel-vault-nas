#!/usr/bin/env bash
set -Eeuo pipefail

# Channel Vault NAS — portable NAS compatibility verification helper.
# Validates a release Compose file, optionally probes a running stack and
# checks multi-architecture manifests, and prints a secret-redacted Markdown
# (or JSON) report ready for GitHub Discussions #7.

SCRIPT_NAME="$(basename "$0")"
COMPOSE_FILE="compose.release.yml"
DEFAULT_WEB_PORT="${CVN_WEB_PORT:-5173}"
if [[ "$DEFAULT_WEB_PORT" == *:* ]]; then
  DEFAULT_WEB_PORT="${DEFAULT_WEB_PORT##*:}"
fi
WEB_URL="http://127.0.0.1:${DEFAULT_WEB_PORT}"
INSTALL_PATH="Docker Compose"
HOST_LABEL=""
CHECK_MANIFESTS="false"
SKIP_LIVE="false"
DRY_RUN="false"
OUTPUT_JSON="false"

CONNECT_TIMEOUT="${CVN_COMPAT_CONNECT_TIMEOUT:-5}"
MAX_TIME="${CVN_COMPAT_MAX_TIME:-15}"
AUTH_TOKEN="${CVN_AUTH_TOKEN:-}"

TMP_DIR=""
cleanup() {
  if [[ -n "$TMP_DIR" && -d "$TMP_DIR" ]]; then
    rm -rf "$TMP_DIR"
  fi
}
trap cleanup EXIT

usage() {
  cat <<EOF
Usage: ${SCRIPT_NAME} [OPTIONS]

Verify a Channel Vault NAS Compose deployment and print a secret-redacted
compatibility report for GitHub Discussions #7.

Options:
  --compose-file <path>   Path to Compose file (default: compose.release.yml)
  --web-url <url>         Running web UI URL to probe
                          (default: http://127.0.0.1:\${CVN_WEB_PORT:-5173})
  --install-path <label>  Install method label (default: "Docker Compose",
                          e.g. "Synology Container Manager",
                          "QNAP Container Station", "Portainer")
  --host-label <label>    Optional NAS/host model label (e.g.
                          "Synology DS920+ / DSM 7.2"; defaults to redacted
                          OS + arch such as "Linux x86_64" or "Darwin arm64")
  --check-manifests       Run 'docker manifest inspect' on the API and web
                          release images to verify linux/amd64 and linux/arm64
  --skip-live             Skip live HTTP probes against --web-url
  --dry-run               Validate Compose syntax/config without contacting
                          live HTTP endpoints or Docker Hub
  --json                  Emit structured JSON summary (includes markdown_report)
  -h, --help              Show this help message and exit

Environment:
  CVN_WEB_PORT            Default local web port (default: 5173)
  CVN_AUTH_TOKEN          Optional operator token sent as Bearer auth during
                          live probes (never printed in output)

Examples:
  ${SCRIPT_NAME} --dry-run
  ${SCRIPT_NAME} --host-label "Synology DS920+ / DSM 7.2" --install-path "Synology Container Manager"
  ${SCRIPT_NAME} --web-url http://127.0.0.1:5173 --check-manifests
EOF
}

die_usage() {
  printf 'error: %s\n' "$*" >&2
  printf 'Run "%s --help" for usage.\n' "$SCRIPT_NAME" >&2
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --compose-file)
      [[ $# -ge 2 ]] || die_usage "--compose-file requires a value"
      COMPOSE_FILE="$2"
      shift 2
      ;;
    --compose-file=*)
      COMPOSE_FILE="${1#*=}"
      shift
      ;;
    --web-url)
      [[ $# -ge 2 ]] || die_usage "--web-url requires a value"
      WEB_URL="$2"
      shift 2
      ;;
    --web-url=*)
      WEB_URL="${1#*=}"
      shift
      ;;
    --install-path)
      [[ $# -ge 2 ]] || die_usage "--install-path requires a value"
      INSTALL_PATH="$2"
      shift 2
      ;;
    --install-path=*)
      INSTALL_PATH="${1#*=}"
      shift
      ;;
    --host-label)
      [[ $# -ge 2 ]] || die_usage "--host-label requires a value"
      HOST_LABEL="$2"
      shift 2
      ;;
    --host-label=*)
      HOST_LABEL="${1#*=}"
      shift
      ;;
    --check-manifests)
      CHECK_MANIFESTS="true"
      shift
      ;;
    --skip-live)
      SKIP_LIVE="true"
      shift
      ;;
    --dry-run)
      DRY_RUN="true"
      shift
      ;;
    --json)
      OUTPUT_JSON="true"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die_usage "unknown option: $1"
      ;;
  esac
done

validate_web_url() {
  local candidate="$1"
  case "$candidate" in
    ""|-*)
      die_usage "--web-url must start with http:// or https://"
      ;;
    http://*|https://*)
      ;;
    *)
      die_usage "--web-url must start with http:// or https://"
      ;;
  esac

  # Reject whitespace and ASCII control characters (including CR/LF/TAB).
  # Sentinel 'X' preserves trailing newlines across command substitution.
  if [[ "$(printf '%sX' "$candidate" | tr -d '[:cntrl:][:space:]')" != "${candidate}X" ]]; then
    die_usage "--web-url must not contain whitespace or control characters"
  fi

  local authority="${candidate#*://}"
  if [[ -z "$authority" || "$authority" == /* ]]; then
    die_usage "--web-url must include a host after http:// or https://"
  fi
}

validate_web_url "$WEB_URL"

# Redact exact literal secret without passing it on command-line argv.
redact_literal_secret() {
  local input="$1"
  if [[ -z "$AUTH_TOKEN" ]]; then
    printf '%s' "$input"
    return 0
  fi

  CVN_REDACT_SECRET="$AUTH_TOKEN" awk '
    BEGIN {
      secret = ENVIRON["CVN_REDACT_SECRET"]
      slen = length(secret)
    }
    {
      line = $0
      if (slen > 0) {
        out = ""
        while ((idx = index(line, secret)) > 0) {
          out = out substr(line, 1, idx - 1) "[REDACTED]"
          line = substr(line, idx + slen)
        }
        line = out line
      }
      if (NR > 1) printf "\n"
      printf "%s", line
    }
  ' <<< "$input"
}

# Sanitize arbitrary user/system strings so tokens, URLs, IPs, and host paths
# are never emitted in reports.
sanitize_text() {
  local text="$1"

  # Collapse newlines/tabs/CR into single spaces so report fields stay single-line.
  text="$(printf '%s' "$text" | tr '\r\n\t' '   ')"
  text="$(redact_literal_secret "$text")"

  # Valid IPv4 octet (0..255) for portable POSIX ERE (BSD sed & GNU sed).
  local octet='(25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)'
  local ipv4_body="(${octet}\\.){3}${octet}"

  # Apply portable POSIX ERE redactions (compatible with BSD sed and GNU sed).
  text="$(printf '%s\n' "$text" | sed -E \
    -e 's#([Hh][Tt][Tt][Pp][Ss]?|[Ww][Ss][Ss]?|[Ss][Mm][Bb]|[Nn][Ff][Ss]|[Ff][Tt][Pp][Ss]?)://[^[:space:]"'\''<>(){}]+#[REDACTED-URL]#g' \
    -e 's#["'\'']?[Aa][Uu][Tt][Hh][Oo][Rr][Ii][Zz][Aa][Tt][Ii][Oo][Nn]["'\'']?[[:space:]]*[:=][[:space:]]*["'\'']?[Bb][Aa][Ss][Ii][Cc][[:space:]]+("([^\\"]|\\.)*"|'\''[^'\'']*'\''|[^[:space:],;"'\''}\)]+)["'\'']?#Authorization: Basic [REDACTED]#g' \
    -e 's#[Bb][Ee][Aa][Rr][Ee][Rr][[:space:]]+("([^\\"]|\\.)*"|'\''[^'\'']*'\''|[^[:space:],;"'\''}\)]+)#Bearer [REDACTED]#g' \
    -e 's#[Bb][Aa][Ss][Ii][Cc][[:space:]]+("([^\\"]|\\.)*"|'\''[^'\'']*'\''|[A-Za-z0-9+/=_-]{8,}|[A-Za-z0-9+/]+=+|[^[:space:],;"'\''}\)]+:[^[:space:],;"'\''}\)]+)#Basic [REDACTED]#g' \
    -e 's#["'\'']?[Xx]-[Cc][Vv][Nn]-[Tt][Oo][Kk][Ee][Nn]["'\'']?[[:space:]]*[:=][[:space:]]*("([^\\"]|\\.)*"|'\''[^'\'']*'\''|[^[:space:],;"'\''}\)]+)#X-CVN-Token: [REDACTED]#g' \
    -e 's#["'\'']?[Cc][Vv][Nn]_[Aa][Uu][Tt][Hh]_[Tt][Oo][Kk][Ee][Nn]["'\'']?[[:space:]]*[:=][[:space:]]*("([^\\"]|\\.)*"|'\''[^'\'']*'\''|[^[:space:],;"'\''}\)]+)#CVN_AUTH_TOKEN=[REDACTED]#g' \
    -e 's#["'\'']?[Cc][Vv][Nn]_[Tt][Oo][Kk][Ee][Nn]["'\'']?[[:space:]]*[:=][[:space:]]*("([^\\"]|\\.)*"|'\''[^'\'']*'\''|[^[:space:]&,;"'\''}\)]+)#cvn_token=[REDACTED]#g' \
    -e 's#["'\'']?([Tt][Oo][Kk][Ee][Nn]|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]|[Pp][Aa][Ss][Ss][Ww][Dd]|[Ss][Ee][Cc][Rr][Ee][Tt]|[Aa][Pp][Ii]_?[Kk][Ee][Yy])["'\'']?[[:space:]]*[:=][[:space:]]*("([^\\"]|\\.)*"|'\''[^'\'']*'\''|[^[:space:]&,;"'\''}\)]+)#\1=[REDACTED]#g' \
    -e 's#\[[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*(%[A-Za-z0-9_.-]+)?\](:[0-9]{1,5})?#[REDACTED-IP]#g' \
    -e "s#(^|[^[:alnum:]_:])([0-9A-Fa-f]{1,4}:){2,6}${ipv4_body}(%[A-Za-z0-9_.-]+)?([^0-9.]|\$)#\\1[REDACTED-IP]\\7#g" \
    -e "s#(^|[^[:alnum:]_:])([0-9A-Fa-f]{1,4}:){2,6}${ipv4_body}(%[A-Za-z0-9_.-]+)?([^0-9.]|\$)#\\1[REDACTED-IP]\\7#g" \
    -e "s#(^|[^[:alnum:]_:])([0-9A-Fa-f]{1,4}:){1,5}:([0-9A-Fa-f]{1,4}:){0,4}${ipv4_body}(%[A-Za-z0-9_.-]+)?([^0-9.]|\$)#\\1[REDACTED-IP]\\8#g" \
    -e "s#(^|[^[:alnum:]_:])([0-9A-Fa-f]{1,4}:){1,5}:([0-9A-Fa-f]{1,4}:){0,4}${ipv4_body}(%[A-Za-z0-9_.-]+)?([^0-9.]|\$)#\\1[REDACTED-IP]\\8#g" \
    -e "s#(^|[^[:alnum:]_:])::([0-9A-Fa-f]{1,4}:){0,5}${ipv4_body}(%[A-Za-z0-9_.-]+)?([^0-9.]|\$)#\\1[REDACTED-IP]\\7#g" \
    -e "s#(^|[^[:alnum:]_:])::([0-9A-Fa-f]{1,4}:){0,5}${ipv4_body}(%[A-Za-z0-9_.-]+)?([^0-9.]|\$)#\\1[REDACTED-IP]\\7#g" \
    -e 's#(^|[^[:alnum:]_])([0-9A-Fa-f]{1,4}:){3,7}[0-9A-Fa-f]{1,4}(%[A-Za-z0-9_.-]+)?#\1[REDACTED-IP]#g' \
    -e 's#(^|[^[:alnum:]_])([0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f:]*(%[A-Za-z0-9_.-]+)?#\1[REDACTED-IP]#g' \
    -e 's#(^|[^[:alnum:]_])::[0-9A-Fa-f][0-9A-Fa-f:]*(%[A-Za-z0-9_.-]+)?#\1[REDACTED-IP]#g' \
    -e "s#(^|[^0-9.])${ipv4_body}(:[0-9]{1,5})?([^0-9.]|\$)#\\1[REDACTED-IP]\\6#g" \
    -e "s#(^|[^0-9.])${ipv4_body}(:[0-9]{1,5})?([^0-9.]|\$)#\\1[REDACTED-IP]\\6#g" \
    -e 's#(^|[^[:alnum:]_.-])/(Users|Volumes|home|root|volume[0-9]*|share|mnt|srv|opt|etc|var|tmp|private|data|media)/[^[:space:]"'\''<>(){},;]+#\1[REDACTED-PATH]#g' \
    -e 's#(^|[^[:alnum:]_.-])/(Users|Volumes|home|root|volume[0-9]*|share|mnt|srv|opt|etc|var|tmp|private|data|media)/[^[:space:]"'\''<>(){},;]+#\1[REDACTED-PATH]#g' \
    -e 's#(^|[^[:alnum:]_.-])[A-Za-z]:\\[^[:space:]"'\''<>(){},;]+#\1[REDACTED-PATH]#g' \
    -e 's#(^|[^[:alnum:]_.-])[A-Za-z]:\\[^[:space:]"'\''<>(){},;]+#\1[REDACTED-PATH]#g' \
    -e 's/[[:space:]]+/ /g' \
    -e 's/^ //; s/ $//')"

  printf '%s' "$text"
}

json_escape() {
  awk '
    BEGIN { ORS = "" }
    {
      if (NR > 1) printf "\\n"
      line = $0
      gsub(/\\/, "\\\\", line)
      gsub(/"/, "\\\"", line)
      gsub(/\t/, "\\t", line)
      gsub(/\r/, "\\r", line)
      printf "%s", line
    }
  ' <<< "$1"
}

detect_os_version() {
  local raw_os="$1"
  local detected=""

  if [[ "$raw_os" == "Darwin" ]]; then
    if command -v sw_vers >/dev/null 2>&1; then
      local prod_ver
      prod_ver="$(sw_vers -productVersion 2>/dev/null || true)"
      if [[ -n "$prod_ver" ]]; then
        detected="Darwin (macOS ${prod_ver})"
      fi
    fi
    if [[ -z "$detected" ]]; then
      detected="Darwin $(uname -r 2>/dev/null || printf 'unknown')"
    fi
  elif [[ "$raw_os" == "Linux" ]]; then
    if [[ -r /etc/os-release ]]; then
      local pretty
      pretty="$(awk -F= '/^PRETTY_NAME=/{val=$2; gsub(/^["'\'']|["'\'']$/, "", val); print val; exit}' /etc/os-release 2>/dev/null || true)"
      if [[ -n "$pretty" ]]; then
        detected="$pretty"
      fi
    fi
    if [[ -z "$detected" && -r /etc.defaults/VERSION ]]; then
      local dsm_ver
      dsm_ver="$(awk -F= '/^productversion=/{val=$2; gsub(/^["'\'']|["'\'']$/, "", val); print val; exit}' /etc.defaults/VERSION 2>/dev/null || true)"
      if [[ -n "$dsm_ver" ]]; then
        detected="Synology DSM ${dsm_ver}"
      fi
    fi
    if [[ -z "$detected" ]]; then
      local kver
      kver="$(uname -r 2>/dev/null | cut -d- -f1 || printf 'unknown')"
      detected="Linux ${kver}"
    fi
  else
    detected="$raw_os"
  fi

  sanitize_text "$detected"
}

normalize_arch() {
  case "$1" in
    x86_64|amd64)
      printf 'amd64'
      ;;
    arm64|aarch64)
      printf 'arm64'
      ;;
    *)
      sanitize_text "$1"
      ;;
  esac
}

# Resolve ${VAR:-default} or ${VAR-default} from Compose image lines.
resolve_compose_image_expr() {
  local expr="$1"
  # Strip comments, whitespace, and wrapping quotes.
  expr="$(printf '%s' "$expr" | sed -E 's/[[:space:]]+#.*$//; s/^[[:space:]]+//; s/[[:space:]]+$//; s/^["'\'']//; s/["'\'']$//')"

  local re_colon_default='^\$\{([A-Za-z_][A-Za-z0-9_]*):-(.+)\}$'
  if [[ "$expr" =~ $re_colon_default ]]; then
    local var_name="${BASH_REMATCH[1]}"
    local default_val="${BASH_REMATCH[2]}"
    local current_val=""
    case "$var_name" in
      CVN_API_IMAGE) current_val="${CVN_API_IMAGE:-}" ;;
      CVN_WEB_IMAGE) current_val="${CVN_WEB_IMAGE:-}" ;;
    esac
    if [[ -n "$current_val" ]]; then
      printf '%s' "$current_val"
    else
      printf '%s' "$default_val"
    fi
    return 0
  fi

  local re_dash_default='^\$\{([A-Za-z_][A-Za-z0-9_]*)-(.+)\}$'
  if [[ "$expr" =~ $re_dash_default ]]; then
    local var_name="${BASH_REMATCH[1]}"
    local default_val="${BASH_REMATCH[2]}"
    case "$var_name" in
      CVN_API_IMAGE)
        if [[ -n "${CVN_API_IMAGE+x}" ]]; then
          printf '%s' "${CVN_API_IMAGE}"
          return 0
        fi
        ;;
      CVN_WEB_IMAGE)
        if [[ -n "${CVN_WEB_IMAGE+x}" ]]; then
          printf '%s' "${CVN_WEB_IMAGE}"
          return 0
        fi
        ;;
    esac
    printf '%s' "$default_val"
    return 0
  fi

  printf '%s' "$expr"
}

extract_image_tag() {
  local ref="$1"
  # Strip digest if present.
  ref="${ref%%@*}"
  local last_segment="${ref##*/}"
  if [[ "$last_segment" == *:* ]]; then
    printf '%s' "${last_segment##*:}"
  else
    printf ''
  fi
}

extract_compose_images() {
  local compose_path="$1"
  API_IMAGE=""
  WEB_IMAGE=""
  API_TAG=""
  WEB_TAG=""

  if [[ ! -r "$compose_path" ]]; then
    return 0
  fi

  local raw_expr resolved
  while IFS= read -r raw_expr; do
    [[ -n "$raw_expr" ]] || continue
    resolved="$(resolve_compose_image_expr "$raw_expr")"
    case "$resolved" in
      *channel-vault-nas-api*)
        API_IMAGE="$resolved"
        API_TAG="$(extract_image_tag "$resolved")"
        ;;
      *channel-vault-nas-web*)
        WEB_IMAGE="$resolved"
        WEB_TAG="$(extract_image_tag "$resolved")"
        ;;
    esac
  done < <(awk '/^[[:space:]]*image:[[:space:]]*/ { sub(/^[[:space:]]*image:[[:space:]]*/, ""); print }' "$compose_path")
}

# Escape a value for a double-quoted curl -K config entry (\\, \", \t; strip CR/LF).
curl_config_escape() {
  local stripped
  stripped="$(printf '%s' "$1" | tr -d '\r\n')"
  printf '%s\n' "$stripped" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e $'s/\t/\\\\t/g'
}

# Perform HTTP probe without exposing URL, credentials, or auth tokens on argv.
http_probe() {
  local url="$1"
  local body_file="$2"
  local status=""
  local rc=0
  local escaped_url config_payload

  case "$url" in
    http://*|https://*) ;;
    *)
      printf '000'
      return 0
      ;;
  esac

  escaped_url="$(curl_config_escape "$url")"
  config_payload="url = \"${escaped_url}\""

  if [[ -n "$AUTH_TOKEN" ]]; then
    local escaped_token
    escaped_token="$(curl_config_escape "$AUTH_TOKEN")"
    config_payload="${config_payload}"$'\n'"header = \"Authorization: Bearer ${escaped_token}\""
  fi

  status="$(printf '%s\n' "$config_payload" | \
    curl -s --proto '=http,https' --connect-timeout "$CONNECT_TIMEOUT" --max-time "$MAX_TIME" \
      -o "$body_file" -w '%{http_code}' -K - 2>/dev/null)" || rc=$?

  if [[ -z "$status" || ( "$rc" -ne 0 && "$status" == "000" ) ]]; then
    status="000"
  fi

  printf '%s' "$status"
}

manifest_has_platform() {
  local manifest_compact="$1"
  local os_name="$2"
  local arch_name="$3"

  if [[ "$manifest_compact" == *"\"architecture\":\"${arch_name}\",\"os\":\"${os_name}\""* ]] || \
     [[ "$manifest_compact" == *"\"os\":\"${os_name}\",\"architecture\":\"${arch_name}\""* ]]; then
    return 0
  fi
  return 1
}

# System metadata (strictly redacted; never collects hostname, IPs, username, or paths).
RAW_OS="$(uname -s 2>/dev/null || printf 'unknown')"
RAW_ARCH="$(uname -m 2>/dev/null || printf 'unknown')"
OS_VERSION="$(detect_os_version "$RAW_OS")"
CPU_ARCH="$(normalize_arch "$RAW_ARCH")"

if [[ -n "$HOST_LABEL" ]]; then
  HOST_MODEL="$(sanitize_text "$HOST_LABEL")"
  if [[ -z "$HOST_MODEL" ]]; then
    HOST_MODEL="$(sanitize_text "${RAW_OS} ${RAW_ARCH}")"
  fi
else
  HOST_MODEL="$(sanitize_text "${RAW_OS} ${RAW_ARCH}")"
fi

INSTALL_PATH_SAFE="$(sanitize_text "$INSTALL_PATH")"
if [[ -z "$INSTALL_PATH_SAFE" ]]; then
  INSTALL_PATH_SAFE="Docker Compose"
fi

# Check state trackers.
COMPOSE_STATUS="skipped"
COMPOSE_DETAIL="not run"
WEB_ROOT_STATUS="skipped"
WEB_ROOT_DETAIL="not run"
API_HEALTH_STATUS="skipped"
API_HEALTH_DETAIL="not run"
MANIFEST_STATUS="skipped"
MANIFEST_DETAIL="not requested"

HAS_FAILURE="false"
HAS_SKIPPED_CORE="false"
NOTES_LIST=""

add_note() {
  local msg="$1"
  if [[ -z "$NOTES_LIST" ]]; then
    NOTES_LIST="$msg"
  else
    NOTES_LIST="${NOTES_LIST}; ${msg}"
  fi
}

# 1. Validate Compose file and extract image versions.
API_IMAGE=""
WEB_IMAGE=""
API_TAG=""
WEB_TAG=""

if [[ ! -f "$COMPOSE_FILE" || ! -r "$COMPOSE_FILE" ]]; then
  COMPOSE_STATUS="failed"
  COMPOSE_DETAIL="compose file not found"
  HAS_FAILURE="true"
  add_note "compose file could not be read"
else
  extract_compose_images "$COMPOSE_FILE"

  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    if docker compose -f "$COMPOSE_FILE" config --quiet >/dev/null 2>&1; then
      COMPOSE_STATUS="pass"
      COMPOSE_DETAIL="docker compose config ok"
    else
      COMPOSE_STATUS="failed"
      COMPOSE_DETAIL="invalid compose syntax or config"
      HAS_FAILURE="true"
      add_note "docker compose config validation failed"
    fi
  elif command -v docker-compose >/dev/null 2>&1; then
    if docker-compose -f "$COMPOSE_FILE" config -q >/dev/null 2>&1; then
      COMPOSE_STATUS="pass"
      COMPOSE_DETAIL="docker-compose config ok"
    else
      COMPOSE_STATUS="failed"
      COMPOSE_DETAIL="invalid compose syntax or config"
      HAS_FAILURE="true"
      add_note "docker-compose config validation failed"
    fi
  else
    COMPOSE_STATUS="skipped"
    COMPOSE_DETAIL="docker unavailable"
    HAS_SKIPPED_CORE="true"
    add_note "compose_config skipped (docker unavailable)"
  fi
fi

# Determine Channel Vault version from Compose images.
CHANNEL_VAULT_VERSION="unknown"
if [[ -n "$API_TAG" && -n "$WEB_TAG" ]]; then
  if [[ "$API_TAG" == "$WEB_TAG" ]]; then
    CHANNEL_VAULT_VERSION="$API_TAG"
  else
    CHANNEL_VAULT_VERSION="api:${API_TAG}, web:${WEB_TAG}"
    add_note "api and web image tags differ"
  fi
elif [[ -n "$API_TAG" ]]; then
  CHANNEL_VAULT_VERSION="$API_TAG"
elif [[ -n "$WEB_TAG" ]]; then
  CHANNEL_VAULT_VERSION="$WEB_TAG"
fi
CHANNEL_VAULT_VERSION="$(sanitize_text "$CHANNEL_VAULT_VERSION")"

# 2. Live HTTP probes (unless --dry-run or --skip-live).
if [[ "$DRY_RUN" == "true" ]]; then
  WEB_ROOT_STATUS="skipped"
  WEB_ROOT_DETAIL="--dry-run"
  API_HEALTH_STATUS="skipped"
  API_HEALTH_DETAIL="--dry-run"
  HAS_SKIPPED_CORE="true"
  add_note "dry-run mode (live HTTP and registry probes skipped)"
elif [[ "$SKIP_LIVE" == "true" ]]; then
  WEB_ROOT_STATUS="skipped"
  WEB_ROOT_DETAIL="--skip-live"
  API_HEALTH_STATUS="skipped"
  API_HEALTH_DETAIL="--skip-live"
  HAS_SKIPPED_CORE="true"
  add_note "live HTTP probes skipped (--skip-live)"
else
  if ! command -v curl >/dev/null 2>&1; then
    WEB_ROOT_STATUS="failed"
    WEB_ROOT_DETAIL="curl unavailable"
    API_HEALTH_STATUS="failed"
    API_HEALTH_DETAIL="curl unavailable"
    HAS_FAILURE="true"
    add_note "curl is required for live HTTP probes"
  else
    TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/cvn-compat.XXXXXX")"
    BASE_URL="${WEB_URL%/}"

    ROOT_BODY="${TMP_DIR}/root.body"
    ROOT_CODE="$(http_probe "${BASE_URL}/" "$ROOT_BODY")"
    if [[ "$ROOT_CODE" == "200" ]]; then
      WEB_ROOT_STATUS="pass"
      WEB_ROOT_DETAIL="HTTP 200"
    elif [[ "$ROOT_CODE" == "000" ]]; then
      WEB_ROOT_STATUS="failed"
      WEB_ROOT_DETAIL="connection failed"
      HAS_FAILURE="true"
      add_note "web root unreachable"
    else
      WEB_ROOT_STATUS="failed"
      WEB_ROOT_DETAIL="HTTP ${ROOT_CODE}"
      HAS_FAILURE="true"
      add_note "web root returned HTTP ${ROOT_CODE}"
    fi

    HEALTH_BODY="${TMP_DIR}/health.body"
    HEALTH_CODE="$(http_probe "${BASE_URL}/api/health" "$HEALTH_BODY")"
    if [[ "$HEALTH_CODE" == "200" ]]; then
      if grep -Eq '"status"[[:space:]]*:[[:space:]]*"(ok|healthy)"' "$HEALTH_BODY"; then
        API_HEALTH_STATUS="pass"
        API_HEALTH_DETAIL="HTTP 200, status ok"
        # Fall back to reported version if compose tag was unknown.
        if [[ "$CHANNEL_VAULT_VERSION" == "unknown" ]]; then
          HEALTH_VER="$(sed -nE 's/.*"version"[[:space:]]*:[[:space:]]*"([0-9A-Za-z._+-]+)".*/\1/p' "$HEALTH_BODY" | head -n 1 || true)"
          if [[ -n "$HEALTH_VER" ]]; then
            CHANNEL_VAULT_VERSION="$(sanitize_text "$HEALTH_VER")"
          fi
        fi
      else
        API_HEALTH_STATUS="failed"
        API_HEALTH_DETAIL="HTTP 200, missing status=ok JSON"
        HAS_FAILURE="true"
        add_note "/api/health did not return expected JSON status"
      fi
    elif [[ "$HEALTH_CODE" == "000" ]]; then
      API_HEALTH_STATUS="failed"
      API_HEALTH_DETAIL="connection failed"
      HAS_FAILURE="true"
      add_note "/api/health unreachable"
    else
      API_HEALTH_STATUS="failed"
      API_HEALTH_DETAIL="HTTP ${HEALTH_CODE}"
      HAS_FAILURE="true"
      add_note "/api/health returned HTTP ${HEALTH_CODE}"
    fi
  fi
fi

# 3. Optional multi-architecture manifest check (--check-manifests).
if [[ "$CHECK_MANIFESTS" == "true" ]]; then
  if [[ "$DRY_RUN" == "true" ]]; then
    MANIFEST_STATUS="skipped"
    MANIFEST_DETAIL="--dry-run"
  elif ! command -v docker >/dev/null 2>&1; then
    MANIFEST_STATUS="failed"
    MANIFEST_DETAIL="docker unavailable"
    HAS_FAILURE="true"
    add_note "manifest inspection failed (docker unavailable)"
  else
    MANIFEST_TAG="${API_TAG:-$CHANNEL_VAULT_VERSION}"
    TARGET_API_IMAGE="${API_IMAGE:-modenaf360/channel-vault-nas-api:${MANIFEST_TAG}}"
    TARGET_WEB_IMAGE="${WEB_IMAGE:-modenaf360/channel-vault-nas-web:${MANIFEST_TAG}}"

    if [[ -z "$TARGET_API_IMAGE" || -z "$TARGET_WEB_IMAGE" || "$MANIFEST_TAG" == "unknown" ]]; then
      MANIFEST_STATUS="failed"
      MANIFEST_DETAIL="unable to determine release image tags"
      HAS_FAILURE="true"
      add_note "manifest inspection could not resolve release image tags"
    else
      MANIFEST_ERRORS=""
      for pair in "api|${TARGET_API_IMAGE}" "web|${TARGET_WEB_IMAGE}"; do
        role="${pair%%|*}"
        img="${pair#*|}"
        manifest_raw=""
        if ! manifest_raw="$(docker manifest inspect "$img" 2>/dev/null)"; then
          MANIFEST_ERRORS="${MANIFEST_ERRORS:+${MANIFEST_ERRORS}, }${role} inspect failed"
          continue
        fi
        manifest_compact="$(printf '%s' "$manifest_raw" | tr -d ' \t\r\n')"
        if ! manifest_has_platform "$manifest_compact" "linux" "amd64"; then
          MANIFEST_ERRORS="${MANIFEST_ERRORS:+${MANIFEST_ERRORS}, }${role} missing linux/amd64"
        fi
        if ! manifest_has_platform "$manifest_compact" "linux" "arm64"; then
          MANIFEST_ERRORS="${MANIFEST_ERRORS:+${MANIFEST_ERRORS}, }${role} missing linux/arm64"
        fi
      done

      if [[ -z "$MANIFEST_ERRORS" ]]; then
        MANIFEST_STATUS="pass"
        MANIFEST_DETAIL="api + web: linux/amd64, linux/arm64"
      else
        MANIFEST_STATUS="failed"
        MANIFEST_DETAIL="$MANIFEST_ERRORS"
        HAS_FAILURE="true"
        add_note "manifest check failed (${MANIFEST_ERRORS})"
      fi
    fi
  fi
fi

# Determine overall Discussion #7 result and exit code.
RESULT="working"
EXIT_CODE=0
if [[ "$HAS_FAILURE" == "true" ]]; then
  RESULT="blocked"
  EXIT_CODE=1
elif [[ "$HAS_SKIPPED_CORE" == "true" ]]; then
  RESULT="working with notes"
  EXIT_CODE=0
fi

if [[ -z "$NOTES_LIST" ]]; then
  NOTES_LIST="None"
fi

COMPOSE_LINE="${COMPOSE_STATUS} (${COMPOSE_DETAIL})"
WEB_ROOT_LINE="${WEB_ROOT_STATUS} (${WEB_ROOT_DETAIL})"
API_HEALTH_LINE="${API_HEALTH_STATUS} (${API_HEALTH_DETAIL})"
MANIFEST_LINE="${MANIFEST_STATUS} (${MANIFEST_DETAIL})"

PRIVACY_REMINDER="Review this report before posting to https://github.com/hyeonsangjeon/channel-vault-nas/discussions/7. Never paste access tokens, passwords, IP addresses, host paths, or private channel URLs."

MARKDOWN_REPORT="$(cat <<EOF
### NAS Compatibility Report (Redacted)

- NAS / host model: ${HOST_MODEL}
- OS and version: ${OS_VERSION}
- CPU architecture: ${CPU_ARCH}
- Install path: ${INSTALL_PATH_SAFE}
- Channel Vault version: ${CHANNEL_VAULT_VERSION}
- Checks:
  - compose_config: ${COMPOSE_LINE}
  - web_root: ${WEB_ROOT_LINE}
  - api_health: ${API_HEALTH_LINE}
  - manifests: ${MANIFEST_LINE}
- Result: ${RESULT}
- Notes or logs with secrets removed: ${NOTES_LIST}

> Privacy reminder: ${PRIVACY_REMINDER}
EOF
)"

if [[ "$OUTPUT_JSON" == "true" ]]; then
  cat <<EOF
{
  "host_model": "$(json_escape "$HOST_MODEL")",
  "os_version": "$(json_escape "$OS_VERSION")",
  "cpu_architecture": "$(json_escape "$CPU_ARCH")",
  "install_path": "$(json_escape "$INSTALL_PATH_SAFE")",
  "channel_vault_version": "$(json_escape "$CHANNEL_VAULT_VERSION")",
  "result": "$(json_escape "$RESULT")",
  "checks": {
    "compose_config": {
      "status": "$(json_escape "$COMPOSE_STATUS")",
      "detail": "$(json_escape "$COMPOSE_DETAIL")"
    },
    "web_root": {
      "status": "$(json_escape "$WEB_ROOT_STATUS")",
      "detail": "$(json_escape "$WEB_ROOT_DETAIL")"
    },
    "api_health": {
      "status": "$(json_escape "$API_HEALTH_STATUS")",
      "detail": "$(json_escape "$API_HEALTH_DETAIL")"
    },
    "manifests": {
      "status": "$(json_escape "$MANIFEST_STATUS")",
      "detail": "$(json_escape "$MANIFEST_DETAIL")"
    }
  },
  "notes": "$(json_escape "$NOTES_LIST")",
  "privacy_reminder": "$(json_escape "$PRIVACY_REMINDER")",
  "markdown_report": "$(json_escape "$MARKDOWN_REPORT")"
}
EOF
else
  printf '%s\n' "$MARKDOWN_REPORT"
fi

exit "$EXIT_CODE"
