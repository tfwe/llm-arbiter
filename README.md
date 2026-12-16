# llm-arbiter

Declarative GPU-aware OpenAI-compatible HTTP arbiter for WSL2 + Windows hosts. It arbitrates local GPU/RAM between **Strata** and **LM Studio**, protects gaming sessions via **Game Guard**, and automatically fails over chat completions to **Hopscotch** and **OpenRouter** when the local GPU is busy or unavailable.

## Architecture

- **Zero third-party runtime dependencies:** Built purely on the Python 3 standard library (`tomllib`, `http.server`, `http.client`, `urllib.request`, `ssl`, `subprocess`, `threading`, `json`, `csv`, `dataclasses`).
- **Declarative Policy (`config/arbiter.toml`):**
  - Bundled into the Nix output at `$out/share/llm-arbiter/arbiter.toml` and loaded by default (or via `ARBITER_CONFIG_TOML`).
  - Defines `[routing]`, `[backends.*]`, `[thresholds]`, `[game_guard]`, and `[embeddings]`.
  - Precedence per field: **explicit non-empty env var > `arbiter.toml` > built-in fallback default**. Setting `ARBITER_CONFIG_TOML` to a missing or invalid file fails closed.
- **GPU & RAM Arbitration (`gpu.py`, `server.py`):**
  - Lazily starts Strata when a Strata-prefixed model is requested and free VRAM (`min_vram_mb`) / host RAM (`min_ram_mb`) pass thresholds.
  - Supports VRAM-aware coexistence with LM Studio (`lms_coexist_vram_mb`) and never evicts Strata for embedding/rerank models (`[embeddings].keywords`).
  - Polls Windows `tasklist.exe` (`game_poll_sec`) and immediately evicts local LLMs when a configured game in `[game_guard].processes` starts.
  - Reaps idle local models after `idle_timeout_sec`.
- **Cloud Failover & Telemetry (`cloud.py`, `server.py`):**
  - Ordered provider chain (`[routing].cloud_fallback_order`, default `["hopscotch", "openrouter"]`).
  - Rewrites JSON `"model"` to the target provider `fallback_model` and replaces `Authorization` with the provider API key.
  - Forces `User-Agent: curl/8.7.1` on Hopscotch requests to avoid Cloudflare 403 code 1010.
  - Retries the next provider on socket/SSL errors, timeouts, or HTTP `402`, `429`, `500`, `502`, `503`, `504` before headers are sent.
  - Logs each completed cloud route as `Routed POST <path> -> <backend> (<model>) [<status>]`.
  - Never routes embedding models or non-`/v1/chat/completions` paths to cloud chat backends.
  - Emits `X-Arbiter-Backend` and `X-Arbiter-Model` response headers on all proxied responses, streaming SSE chunks with `resp.read1(4096)` and `Connection: close`.

## Declarative Policy (`config/arbiter.toml`) & Tier-1 Secrets (`/etc/llm-arbiter/arbiter.env`)

Edit `config/arbiter.toml` for non-secret routing, backend models/URLs, thresholds, Game Guard executables, and embedding keywords. Keep all host-specific Tailscale IPs, Windows paths, and API keys strictly in `/etc/llm-arbiter/arbiter.env` (`0600`) or encrypted with SOPS, never in plaintext in Git:

```ini
ARBITER_BIND_HOST=<tailnet-or-loopback-ip>
ARBITER_BIND_PORT=8081

STRATA_PS1=C:\Users\<windows-user>\start-strata-qwen4.ps1
STRATA_PRESET_JSON=/mnt/c/Users/<windows-user>/AppData/Roaming/strata/launch-presets/qwen4.json
LMS_EXE=/mnt/c/Users/<windows-user>/.lmstudio/bin/lms.exe

HOPSCOTCH_API_KEY=<hopscotch-api-key>
OPENROUTER_API_KEY=<openrouter-api-key>
```

### SOPS + `age` Secret Workflow

The Nix dev shell includes `sops` and `age`:

1. Copy `.sops.yaml.example` to `.sops.yaml` and replace `age1REPLACE_WITH_YOUR_PUBLIC_KEY` with your `age` recipient (`age-keygen -o ~/.config/sops/age/keys.txt`).
2. Encrypt your Tier-1 dotenv secrets into `secrets/wsl.yaml`:
   ```bash
   sops -e --input-type dotenv --output-type yaml /tmp/wsl.env > secrets/wsl.yaml
   ```
3. Dry-run or install on WSL2 (`SOPS_AGE_KEY_FILE` defaults to `$HOME/.config/sops/age/keys.txt`):
   ```bash
   ./scripts/install-wsl.sh --install --sops-file secrets/wsl.yaml --dry-run
   ./scripts/install-wsl.sh --install --sops-file secrets/wsl.yaml
   ```

## Two-Tier Pi Gateway + Wake-on-LAN (`role = "gateway"`)

`llm-arbiter` also exposes `nixosModules.default` (`services.llm-arbiter`) for an always-on NixOS host (e.g., Raspberry Pi):

- **`role = "gateway"` (Pi):** Binds `ARBITER_BIND_HOSTS` (e.g., `127.0.0.1,<pi-tailnet-ip>`). `GET /health` and `GET /v1/models` stay read-only and never wake the PC. On `POST /v1/*` inference in `auto` / `local` mode, if the PC worker (`ARBITER_WORKER_URL`) is offline, the gateway sends a single-flight UDP Wake-on-LAN magic packet, waits up to `timeout_sec` (default `60s`), and proxies to the woken PC worker (or fails over to Hopscotch/OpenRouter on timeout/busy in `auto` mode).
- **Sleep-only-if-woken:** The gateway records `woke_by_arbiter` (persisted across restarts in `ARBITER_STATE_FILE`) only when it actually woke an offline PC. After `sleep_idle_sec` of inactivity, it sends an authenticated `POST /arbiter/sleep` to the worker—and never sleeps a PC that was already awake or has an active user/game (`quser.exe` + Game Guard).

## Mode Control & Health API

### `GET /health` and `GET /arbiter/status`

Returns all existing status fields (`status`, `strata_up`, `lmstudio_up`, `free_vram_mb`, `free_ram_mb`, `thresholds`, `state`) plus:
- `mode`: `"auto" | "gaming" | "cloud" | "local"`
- `mode_expires_at`: epoch seconds or `null`
- `gpu_busy`: `bool`
- `gpu_busy_reason`: e.g. `"game:valorant-win64-shipping.exe"`, `"manual:gaming"`, `"vram_low:4120MB<12000MB"`, or `null`
- `cloud_backends`: configured cloud backend names (e.g. `["hopscotch", "openrouter"]`)
- `cloud_models`: map of configured cloud backend name to active fallback model (e.g. `{"hopscotch": "relace/glm-5.3-flash", "openrouter": "deepseek/deepseek-v4.1-flash"}`)
- `preferred_backend`: `"strata" | "hopscotch" | "openrouter" | "unavailable"`
- `config_path`: resolved path of the loaded `arbiter.toml`

### `POST /arbiter/mode` and `llm-arbiter-mode`

Switch routing mode dynamically (optional `ttl_sec` automatically reverts to `"auto"` on expiry):

```bash
curl -sS -X POST http://127.0.0.1:8081/arbiter/mode \
  -H 'Content-Type: application/json' \
  -d '{"mode":"gaming","ttl_sec":7200}'

# Or via CLI:
llm-arbiter-mode gaming --ttl 7200
llm-arbiter-mode auto
llm-arbiter-mode status
```

## Development & WSL2 Installation

```bash
# Run lint, tests, and flake check
nix develop --command ruff check src tests
nix develop --command pytest -q
nix flake check

# Install systemd unit and Nix build symlink on WSL2 (or pass --sops-file)
./scripts/install-wsl.sh --install --dry-run
./scripts/install-wsl.sh --install
./scripts/install-wsl.sh --verify
```
