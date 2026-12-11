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

usage() {
  cat <<'EOF'
Usage: scripts/install-wsl.sh [--install | --verify]

Options:
  --install   Build .#default, seed /etc/llm-arbiter/arbiter.env (0600) if missing,
              write llm-arbiter.service, and reload/restart systemd.
  --verify    Verify systemd active state, arbiter.env permissions, and /health JSON.
EOF
}

write_env_template_if_missing() {
  sudo install -d -m 0755 "${ENV_DIR}"
  if sudo test -f "${ENV_FILE}"; then
    echo "Keeping existing ${ENV_FILE} (never overwriting secrets)."
    sudo chmod 0600 "${ENV_FILE}"
    return 0
  fi

  local tmp_env
  tmp_env="$(mktemp)"
  trap 'rm -f "${tmp_env}"' RETURN
  cat >"${tmp_env}" <<'EOF'
# Runtime configuration for llm-arbiter (mode 0600, never commit to Git)
ARBITER_BIND_HOST=127.0.0.1
ARBITER_BIND_PORT=8081

# Local Strata / LM Studio settings
STRATA_HOST=127.0.0.1
STRATA_PORT=8080
STRATA_MODEL=qwen4-35b-a3b-gsq-rco-iq3_xxs
STRATA_PREFIXES=qwen4
# STRATA_PS1=C:\Users\<windows-user>\start-strata-qwen4.ps1
# STRATA_PRESET_JSON=/mnt/c/Users/<windows-user>/AppData/Roaming/strata/launch-presets/qwen4.json
# STRATA_API_KEY=replace-with-strata-key
LMS_HOST=127.0.0.1
LMS_PORT=1234
# LMS_EXE=/mnt/c/Users/<windows-user>/.lmstudio/bin/lms.exe
AUTO_UNLOAD_LMS=1

# Host tool paths & resource thresholds
NVIDIA_SMI=/usr/lib/wsl/lib/nvidia-smi
POWERSHELL=/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe
TASKKILL=/mnt/c/Windows/System32/taskkill.exe
TASKLIST=/mnt/c/Windows/System32/tasklist.exe
MIN_VRAM_MB=12000
MIN_RAM_MB=16000
LMS_COEXIST_VRAM_MB=4000
IDLE_TIMEOUT_SEC=600
STARTUP_TIMEOUT_SEC=90
GAME_POLL_SEC=5

# Cloud failover (Hopscotch -> OpenRouter)
CLOUD_FALLBACK_ENABLED=1
CLOUD_FALLBACK_ORDER=hopscotch,openrouter
HOPSCOTCH_BASE_URL=https://api.hopscotchlabs.ai/v1
# HOPSCOTCH_API_KEY=replace-with-hopscotch-key
HOPSCOTCH_FALLBACK_MODEL=relace/glm-5.3-flash
HOPSCOTCH_USER_AGENT=curl/8.7.1
OPENROUTER_BASE_URL=https://openrouter.ai/api/v1
# OPENROUTER_API_KEY=replace-with-openrouter-key
OPENROUTER_FALLBACK_MODEL=deepseek/deepseek-v4.1-flash
CLOUD_TIMEOUT_SEC=120
EOF
  sudo install -m 0600 -o root -g root "${tmp_env}" "${ENV_FILE}"
  echo "Created template ${ENV_FILE} with mode 0600. Populate API keys before use."
}

do_install() {
  sudo install -d -o "$(id -un)" -g "$(id -gn)" "${OUT_DIR}"
  nix build "${REPO_ROOT}#default" --out-link "${OUT_LINK}"

  write_env_template_if_missing

  local tmp_unit
  tmp_unit="$(mktemp)"
  trap 'rm -f "${tmp_unit}"' RETURN
  cat >"${tmp_unit}" <<EOF
[Unit]
Description=Declarative GPU-Aware LLM Arbiter (Strata + LM Studio + Cloud Failover)
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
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
    "preferred_backend",
}
missing = sorted(required - set(data.keys()))
if missing:
    raise SystemExit(f"Missing required /health keys: {missing}")
print(json.dumps(data, indent=2))
PY
}

case "${1:-}" in
  --install)
    do_install
    ;;
  --verify)
    do_verify
    ;;
  -h|--help)
    usage
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac

