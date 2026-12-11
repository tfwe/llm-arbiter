# llm-arbiter

Declarative GPU-aware OpenAI-compatible HTTP arbiter for WSL2 + Windows hosts. It arbitrates local GPU/RAM between **Strata** and **LM Studio**, protects gaming sessions via **Game Guard**, and automatically fails over chat completions to **Hopscotch** and **OpenRouter** when the local GPU is busy or unavailable.

## Architecture

- **Zero third-party runtime dependencies:** Built purely on the Python 3 standard library (`http.server`, `http.client`, `urllib.request`, `ssl`, `subprocess`, `threading`, `json`, `csv`, `dataclasses`).
- **GPU & RAM Arbitration (`gpu.py`, `server.py`):**
  - Lazily starts Strata when a Strata-prefixed model is requested and free VRAM (`MIN_VRAM_MB`) / host RAM (`MIN_RAM_MB`) pass thresholds.
  - Supports VRAM-aware coexistence with LM Studio (`LMS_COEXIST_VRAM_MB`) and never evicts Strata for embedding/rerank models (`EMBED_KEYWORDS`).
  - Polls Windows `tasklist.exe` (`GAME_POLL_SEC`) and immediately evicts local LLMs when a configured game starts.
  - Reaps idle local models after `IDLE_TIMEOUT_SEC`.
- **Cloud Failover (`cloud.py`):**
  - Ordered provider chain (`CLOUD_FALLBACK_ORDER`, default `hopscotch,openrouter`).
  - Rewrites JSON `"model"` to the target provider fallback model and replaces `Authorization` with the provider API key.
  - Forces `User-Agent: curl/8.7.1` (`HOPSCOTCH_USER_AGENT`) on Hopscotch requests to avoid Cloudflare 403 code 1010.
  - Retries the next provider on socket/SSL errors, timeouts, or HTTP `402`, `429`, `500`, `502`, `503`, `504` before headers are sent.
  - Never routes embedding models or non-`/v1/chat/completions` paths to cloud chat backends.
  - Emits `X-Arbiter-Backend` and `X-Arbiter-Model` response headers on all proxied responses, streaming SSE chunks with `resp.read1(4096)` and `Connection: close`.

## Runtime Configuration (`/etc/llm-arbiter/arbiter.env`)

Keep all host-specific Tailscale IPs, Windows paths, and API keys strictly in `/etc/llm-arbiter/arbiter.env` (`0600`), never in Git:

```ini
ARBITER_BIND_HOST=<tailnet-or-loopback-ip>
ARBITER_BIND_PORT=8081

STRATA_HOST=127.0.0.1
STRATA_PORT=8080
STRATA_MODEL=qwen4-35b-a3b-gsq-rco-iq3_xxs
STRATA_PREFIXES=qwen4
STRATA_PS1=C:\Users\<windows-user>\start-strata-qwen4.ps1
STRATA_PRESET_JSON=/mnt/c/Users/<windows-user>/AppData/Roaming/strata/launch-presets/qwen4.json
# STRATA_API_KEY=<optional-override>

LMS_HOST=127.0.0.1
LMS_PORT=1234
LMS_EXE=/mnt/c/Users/<windows-user>/.lmstudio/bin/lms.exe
AUTO_UNLOAD_LMS=1

CLOUD_FALLBACK_ENABLED=1
CLOUD_FALLBACK_ORDER=hopscotch,openrouter
HOPSCOTCH_BASE_URL=https://api.hopscotchlabs.ai/v1
HOPSCOTCH_API_KEY=<hopscotch-api-key>
HOPSCOTCH_FALLBACK_MODEL=relace/glm-5.3-flash
HOPSCOTCH_USER_AGENT=curl/8.7.1
OPENROUTER_BASE_URL=https://openrouter.ai/api/v1
OPENROUTER_API_KEY=<openrouter-api-key>
OPENROUTER_FALLBACK_MODEL=deepseek/deepseek-v4.1-flash
CLOUD_TIMEOUT_SEC=120
```

## Mode Control & Health API

### `GET /health` and `GET /arbiter/status`

Returns all existing status fields (`status`, `strata_up`, `lmstudio_up`, `free_vram_mb`, `free_ram_mb`, `thresholds`, `state`) plus:
- `mode`: `"auto" | "gaming" | "cloud" | "local"`
- `mode_expires_at`: epoch seconds or `null`
- `gpu_busy`: `bool`
- `gpu_busy_reason`: e.g. `"game:valorant-win64-shipping.exe"`, `"manual:gaming"`, `"vram_low:4120MB<12000MB"`, or `null`
- `cloud_backends`: configured cloud backend names (e.g. `["hopscotch", "openrouter"]`)
- `preferred_backend`: `"strata" | "hopscotch" | "openrouter" | "unavailable"`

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

# Install systemd unit and Nix build symlink on WSL2
./scripts/install-wsl.sh --install
./scripts/install-wsl.sh --verify
```

