#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

OUT_DIR="/usr/local/share/llm-arbiter"
OUT_LINK="${OUT_DIR}/current"
ENV_DIR="/etc/llm-arbiter"
ENV_FILE="${ENV_DIR}/arbiter.env"
UNIT_FILE="/etc/systemd/system/llm-arbiter.service"
SERVICE_USER="${ARBITER_SERVICE_USER:-$(id -un)}"

export SOPS_AGE_KEY_FILE="${SOPS_AGE_KEY_FILE:-$HOME/.config/sops/age/keys.txt}"

TMP_FILES=()
cleanup() {
  if (( ${#TMP_FILES[@]} > 0 )); then
    rm -f "${TMP_FILES[@]}"
  fi
}
trap cleanup EXIT

ACTION=""
SOPS_FILE=""
SOPS_FILE_EXPLICIT=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: scripts/install-wsl.sh (--install | --verify) [--sops-file <path>] [--dry-run]

Options:
  --install           Build .#default, populate /etc/llm-arbiter/arbiter.env (0600),
                      write llm-arbiter.service, and reload/restart systemd.
  --verify            Verify systemd active state, arbiter.env permissions, and /health JSON.
  --sops-file <path>  Decrypt secrets from SOPS YAML into /etc/llm-arbiter/arbiter.env
                      (defaults to <repo>/secrets/wsl.yaml if present).
  --dry-run           Validate SOPS decryption and print planned actions without
                      modifying system files or restarting systemd.
EOF
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --install)
        if [[ -n "${ACTION}" && "${ACTION}" != "install" ]]; then
          echo "ERROR: Cannot combine --install and --verify." >&2
          usage >&2
          exit 2
        fi
        ACTION="install"
        shift
        ;;
      --verify)
        if [[ -n "${ACTION}" && "${ACTION}" != "verify" ]]; then
          echo "ERROR: Cannot combine --install and --verify." >&2
          usage >&2
          exit 2
        fi
        ACTION="verify"
        shift
        ;;
      --sops-file)
        if [[ $# -lt 2 || -z "$2" ]]; then
          echo "ERROR: --sops-file requires a path argument." >&2
          usage >&2
          exit 2
        fi
        SOPS_FILE="$2"
        SOPS_FILE_EXPLICIT=1
        shift 2
        ;;
      --sops-file=*)
        SOPS_FILE="${1#--sops-file=}"
        if [[ -z "${SOPS_FILE}" ]]; then
          echo "ERROR: --sops-file requires a non-empty path." >&2
          usage >&2
          exit 2
        fi
        SOPS_FILE_EXPLICIT=1
        shift
        ;;
      --dry-run)
        DRY_RUN=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        echo "ERROR: Unknown option: $1" >&2
        usage >&2
        exit 2
        ;;
    esac
  done

  if [[ -z "${ACTION}" ]]; then
    usage >&2
    exit 2
  fi
}

decrypt_sops_env() {
  if [[ ! -f "${SOPS_FILE}" || ! -r "${SOPS_FILE}" ]]; then
    echo "ERROR: SOPS file not found or unreadable: ${SOPS_FILE}" >&2
    return 1
  fi
  if ! command -v sops >/dev/null 2>&1; then
    echo "ERROR: 'sops' binary not found in PATH." >&2
    return 1
  fi

  local tmp_env
  tmp_env="$(mktemp)"
  TMP_FILES+=("${tmp_env}")
  chmod 0600 "${tmp_env}"

  if ! sops -d --output-type dotenv "${SOPS_FILE}" >"${tmp_env}"; then
    echo "ERROR: Failed to decrypt SOPS file: ${SOPS_FILE}" >&2
    return 1
  fi
  if [[ ! -s "${tmp_env}" ]]; then
    echo "ERROR: Decrypted SOPS file is empty: ${SOPS_FILE}" >&2
    return 1
  fi

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Verified SOPS decryption for ${SOPS_FILE} (contents redacted)."
    return 0
  fi

  sudo install -d -m 0755 "${ENV_DIR}"
  local stage_env="${ENV_FILE}.tmp.$$"
  sudo install -m 0600 -o root -g root "${tmp_env}" "${stage_env}"
  sudo mv -f "${stage_env}" "${ENV_FILE}"
  echo "Installed decrypted SOPS secrets to ${ENV_FILE} (0600 root:root)."
}

write_env_template_if_missing() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Would ensure Tier-1 template ${ENV_FILE} (0600 root:root) if missing."
    return 0
  fi

  sudo install -d -m 0755 "${ENV_DIR}"
  if sudo test -f "${ENV_FILE}"; then
    echo "Keeping existing ${ENV_FILE} (never overwriting secrets)."
    sudo chmod 0600 "${ENV_FILE}"
    return 0
  fi

  local tmp_env
  tmp_env="$(mktemp)"
  TMP_FILES+=("${tmp_env}")
  chmod 0600 "${tmp_env}"
  cat >"${tmp_env}" <<'EOF'
# Tier-1 host paths & secrets for llm-arbiter (mode 0600, never commit to Git).
# All routing, models, thresholds, embeddings, and Game Guard processes live in config/arbiter.toml.
ARBITER_BIND_HOST=127.0.0.1
ARBITER_BIND_PORT=8081

# Local Windows executable / preset paths
# STRATA_PS1=C:\Users\<windows-user>\start-strata-qwen4.ps1
# STRATA_PRESET_JSON=/mnt/c/Users/<windows-user>/AppData/Roaming/strata/launch-presets/qwen4.json
# LMS_EXE=/mnt/c/Users/<windows-user>/.lmstudio/bin/lms.exe

# Cloud failover API keys (Hopscotch -> OpenRouter)
# HOPSCOTCH_API_KEY=replace-with-hopscotch-key
# OPENROUTER_API_KEY=replace-with-openrouter-key

# Optional remote sleep control from Pi gateway (only when Pi woke the PC)
# ARBITER_ALLOW_SLEEP=true
# ARBITER_CONTROL_TOKEN=replace-with-shared-bearer-token
EOF
  sudo install -m 0600 -o root -g root "${tmp_env}" "${ENV_FILE}"
  echo "Created Tier-1 template ${ENV_FILE} with mode 0600. Populate secrets before use."
}

do_install() {
  local use_sops=0
  if [[ "${SOPS_FILE_EXPLICIT}" -eq 1 ]]; then
    use_sops=1
  elif [[ -f "${REPO_ROOT}/secrets/wsl.yaml" ]]; then
    SOPS_FILE="${REPO_ROOT}/secrets/wsl.yaml"
    use_sops=1
  fi

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Would build ${REPO_ROOT}#default -> ${OUT_LINK}"
    if [[ "${use_sops}" -eq 1 ]]; then
      decrypt_sops_env
    else
      write_env_template_if_missing
    fi
    echo "[dry-run] Would write ${UNIT_FILE} with ARBITER_CONFIG_TOML=${OUT_LINK}/share/llm-arbiter/arbiter.toml and restart llm-arbiter.service."
    return 0
  fi

  sudo install -d -o "$(id -un)" -g "$(id -gn)" "${OUT_DIR}"
  nix build "${REPO_ROOT}#default" --out-link "${OUT_LINK}"

  if [[ "${use_sops}" -eq 1 ]]; then
    decrypt_sops_env
  else
    write_env_template_if_missing
  fi

  local tmp_unit
  tmp_unit="$(mktemp)"
  TMP_FILES+=("${tmp_unit}")
  cat >"${tmp_unit}" <<EOF
[Unit]
Description=Declarative GPU-Aware LLM Arbiter (Strata + LM Studio + Cloud Failover)
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
Environment="ARBITER_CONFIG_TOML=${OUT_LINK}/share/llm-arbiter/arbiter.toml"
EnvironmentFile=${ENV_FILE}
ExecStart=${OUT_LINK}/bin/llm-arbiter
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

  sudo install -m 0644 -o root -g root "${tmp_unit}" "${UNIT_FILE}"
  sudo systemctl daemon-reload
  sudo systemctl enable llm-arbiter.service
  sudo systemctl restart llm-arbiter.service
  echo "Installed and started llm-arbiter.service via ${OUT_LINK}/bin/llm-arbiter."
}

do_verify() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Would verify llm-arbiter.service active state, ${ENV_FILE} mode 600, and /health JSON."
    return 0
  fi

  if ! systemctl is-active --quiet llm-arbiter.service; then
    echo "ERROR: llm-arbiter.service is not active." >&2
    return 1
  fi

  local perms
  perms="$(sudo stat -c '%a' "${ENV_FILE}")"
  if [[ "${perms}" != "600" ]]; then
    echo "ERROR: Expected ${ENV_FILE} permissions 600, found ${perms}." >&2
    return 1
  fi

  local bind_host bind_port health_url
  if [[ -n "${ARBITER_URL:-}" ]]; then
    health_url="${ARBITER_URL%/}/health"
  else
    bind_host="$(sudo awk -F= '/^ARBITER_BIND_HOST=/{val=$2; gsub(/^[ \t]+|[ \t]+$/, "", val); gsub(/^["'\'']|["'\'']$/, "", val); print val; exit}' "${ENV_FILE}" || true)"
    bind_port="$(sudo awk -F= '/^ARBITER_BIND_PORT=/{val=$2; gsub(/^[ \t]+|[ \t]+$/, "", val); gsub(/^["'\'']|["'\'']$/, "", val); print val; exit}' "${ENV_FILE}" || true)"
    bind_host="${bind_host:-127.0.0.1}"
    bind_port="${bind_port:-8081}"
    health_url="http://${bind_host}:${bind_port}/health"
  fi

  python3 - "${health_url}" <<'PY'
import json
import sys
import time
import urllib.error
import urllib.request

url = sys.argv[1]
last_err: Exception | None = None
data = None
for attempt in range(15):
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            if resp.status != 200:
                raise SystemExit(f"Unexpected status {resp.status} from {url}")
            data = json.loads(resp.read().decode("utf-8"))
        break
    except (urllib.error.URLError, OSError) as exc:
        last_err = exc
        if attempt < 14:
            time.sleep(0.5)
else:
    raise SystemExit(f"Failed to reach {url} after 15 attempts: {last_err}")

required = {
    "status",
    "strata_up",
    "lmstudio_up",
    "free_vram_mb",
    "free_ram_mb",
    "thresholds",
    "state",
    "mode",
    "mode_expires_at",
    "gpu_busy",
    "gpu_busy_reason",
    "cloud_backends",
    "cloud_models",
    "preferred_backend",
    "config_path",
}
missing = sorted(required - set(data.keys()))
if missing:
    raise SystemExit(f"Missing required /health keys: {missing}")
if not isinstance(data["cloud_models"], dict):
    raise SystemExit("Expected /health 'cloud_models' to be a JSON object")
if not isinstance(data["config_path"], str):
    raise SystemExit("Expected /health 'config_path' to be a string")
print(json.dumps(data, indent=2))
PY
}

parse_args "$@"
case "${ACTION}" in
  install)
    do_install
    ;;
  verify)
    do_verify
    ;;
esac
