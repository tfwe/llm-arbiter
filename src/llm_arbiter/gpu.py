"""GPU, RAM, game-guard, Strata, and LM Studio probes and process controls."""

from __future__ import annotations

import csv
import io
import json
import subprocess
import time
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

from .config import ArbiterConfig

CmdRunner = Callable[[Sequence[str], float], Any]
JsonGetter = Callable[[str, int, str, float], Any]
Sleeper = Callable[[float], None]


def log(msg: str) -> None:
    """Emit a timestamped arbiter log line."""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [arbiter] {msg}", flush=True)


def run_cmd(cmd: Sequence[str], timeout: float = 15) -> subprocess.CompletedProcess[str] | None:
    """Run a subprocess safely with stdin closed, returning None on failure."""
    try:
        return subprocess.run(
            list(cmd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as exc:
        log(f"cmd failed ({cmd}): {exc}")
        return None


def http_get_json(host: str, port: int, path: str, timeout: float = 2.0) -> Any:
    """Perform a local HTTP GET and parse JSON when status is 200."""
    url = f"http://{host}:{port}{path}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        pass
    return None


def get_free_vram_mb(cfg: ArbiterConfig, runner: CmdRunner = run_cmd) -> int | None:
    """Query free GPU VRAM in MiB via nvidia-smi."""
    if not cfg.nvidia_smi:
        return None
    res = runner(
        [cfg.nvidia_smi, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
        5,
    )
    if res and res.returncode == 0 and res.stdout.strip():
        try:
            return int(res.stdout.strip().splitlines()[0].strip())
        except ValueError:
            pass
    return None


def get_free_ram_mb(cfg: ArbiterConfig, runner: CmdRunner = run_cmd) -> int | None:
    """Query free Windows host RAM in MiB via PowerShell CIM."""
    if not cfg.powershell:
        return None
    res = runner(
        [
            cfg.powershell,
            "-NoProfile",
            "-Command",
            "(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory",
        ],
        8,
    )
    if res and res.returncode == 0 and res.stdout.strip():
        try:
            return int(res.stdout.strip().splitlines()[0].strip()) // 1024
        except ValueError:
            pass
    return None


def detect_running_game(cfg: ArbiterConfig, runner: CmdRunner = run_cmd) -> str | None:
    """Return the matching lowercase game executable name if a game is running."""
    if not cfg.game_processes or not cfg.tasklist:
        return None
    res = runner([cfg.tasklist, "/FO", "CSV", "/NH"], 5)
    if not res or res.returncode != 0:
        return None
    reader = csv.reader(io.StringIO(res.stdout))
    for row in reader:
        if not row:
            continue
        exe = row[0].strip().lower()
        if exe in cfg.game_processes:
            return exe
    return None


def get_strata_api_key(cfg: ArbiterConfig) -> str:
    """Resolve the Strata API key from config or preset JSON."""
    env_key = cfg.strata_api_key.strip()
    if env_key:
        return env_key
    preset_path = cfg.strata_preset_json.strip()
    if not preset_path:
        return ""
    try:
        with open(preset_path, encoding="utf-8") as fh:
            data = json.load(fh)
        key = str(data.get("api_key") or "").strip()
        if key:
            return key
    except Exception:
        pass
    return ""


def get_strata_health(cfg: ArbiterConfig, getter: JsonGetter = http_get_json) -> Any:
    """Query Strata /health endpoint."""
    return getter(cfg.strata_host, cfg.strata_port, "/health", 1.5)


def is_strata_up(cfg: ArbiterConfig, getter: JsonGetter = http_get_json) -> bool:
    """Return True only when Strata /health reports status=='ok' and loaded."""
    data = get_strata_health(cfg, getter=getter)
    return (
        isinstance(data, dict)
        and data.get("status") == "ok"
        and bool(data.get("loaded", True))
    )


def get_strata_model_id(cfg: ArbiterConfig, getter: JsonGetter = http_get_json) -> str:
    """Return the active Strata model ID or configured fallback."""
    data = get_strata_health(cfg, getter=getter)
    if isinstance(data, dict):
        model_id = str(data.get("model") or "").strip()
        if model_id:
            return model_id
    return cfg.strata_model


def is_lms_up(cfg: ArbiterConfig, getter: JsonGetter = http_get_json) -> bool:
    """Return True if LM Studio responds on /v1/models."""
    return getter(cfg.lms_host, cfg.lms_port, "/v1/models", 1.5) is not None


def ensure_lms_server_up(
    cfg: ArbiterConfig,
    runner: CmdRunner = run_cmd,
    getter: JsonGetter = http_get_json,
    sleeper: Sleeper = time.sleep,
) -> bool:
    """Start the LM Studio local server if needed and wait briefly for readiness."""
    if is_lms_up(cfg, getter=getter):
        return True
    if not cfg.lms_exe:
        return False
    log("LM Studio server not reachable; starting via lms.exe server start...")
    runner([cfg.lms_exe, "server", "start"], 20)
    for _ in range(10):
        if is_lms_up(cfg, getter=getter):
            return True
        sleeper(1.0)
    return is_lms_up(cfg, getter=getter)


def stop_strata(
    cfg: ArbiterConfig,
    runner: CmdRunner = run_cmd,
    getter: JsonGetter = http_get_json,
    sleeper: Sleeper = time.sleep,
) -> None:
    """Surgically stop Strata engine and control/serve.server wrappers."""
    log("Stopping Strata (engine + control/serve.server wrappers)...")
    ps_kill = (
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
        "Where-Object { "
        r"($_.ExecutablePath -like '*\AppData\Local\Strata\*') -or "
        r"($_.CommandLine -match 'strata_control\.runtime|serve\.server.*--engine\s+strata') "
        "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    if cfg.powershell:
        runner([cfg.powershell, "-NoProfile", "-Command", ps_kill], 15)
    if cfg.taskkill:
        for img in ("strata.exe", "strata-q4-lite.exe"):
            runner([cfg.taskkill, "/F", "/IM", img], 10)
    for _ in range(20):
        if get_strata_health(cfg, getter=getter) is None:
            break
        sleeper(0.5)
    sleeper(1.5)


def unload_lmstudio(
    cfg: ArbiterConfig,
    runner: CmdRunner = run_cmd,
    sleeper: Sleeper = time.sleep,
) -> None:
    """Unload all LM Studio models."""
    if not cfg.lms_exe:
        return
    log("Unloading LM Studio models (lms unload --all)...")
    runner([cfg.lms_exe, "unload", "--all"], 15)
    sleeper(2.0)


def launch_strata(cfg: ArbiterConfig, runner: CmdRunner = run_cmd) -> bool:
    """Launch Strata via configured PowerShell wrapper script."""
    if not cfg.strata_ps1 or not cfg.powershell:
        return False
    log(f"Launching Strata via {cfg.strata_ps1}...")
    ps_cmd = (
        "Start-Process powershell.exe -WindowStyle Hidden "
        f"-ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','{cfg.strata_ps1}'"
    )
    runner([cfg.powershell, "-NoProfile", "-Command", ps_cmd], 15)
    return True


def is_strata_model(cfg: ArbiterConfig, model_name: str) -> bool:
    """Return True if the requested model name targets Strata."""
    if not model_name:
        return False
    m = model_name.strip().lower()
    if m == cfg.strata_model.lower():
        return True
    return any(m.startswith(prefix) for prefix in cfg.strata_prefixes)


def is_embed_model(cfg: ArbiterConfig, model_name: str) -> bool:
    """Return True if the requested model name is an embedding or rerank model."""
    m = (model_name or "").strip().lower()
    return any(keyword in m for keyword in cfg.embed_keywords)
