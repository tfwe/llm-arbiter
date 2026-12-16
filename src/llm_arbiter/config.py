"""Declarative TOML and environment-driven configuration for llm-arbiter."""

from __future__ import annotations

import os
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_GAME_PROCESSES: frozenset[str] = frozenset(
    {
        "valorant-win64-shipping.exe",
        "r5apex.exe",
        "project8.exe",
        "deadlock.exe",
        "wow.exe",
        "wowclassic.exe",
        "ksp_x64.exe",
        "ggst-win64-shipping.exe",
        "cs2.exe",
        "overwatch.exe",
        "eldenring.exe",
        "cyberpunk2077.exe",
    }
)


def _split_csv_lower(raw: str) -> tuple[str, ...]:
    return tuple(item.strip().lower() for item in raw.split(",") if item.strip())


def _split_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _default_config_candidates() -> list[Path]:
    here = Path(__file__).resolve()
    candidates: list[Path] = []
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "config" / "arbiter.toml")
    if len(here.parents) > 4:
        candidates.append(here.parents[4] / "share" / "llm-arbiter" / "arbiter.toml")
    candidates.append(Path(sys.prefix) / "share" / "llm-arbiter" / "arbiter.toml")
    candidates.append(Path.cwd() / "config" / "arbiter.toml")
    return candidates


def _load_toml_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Config TOML not found: {path}")
    if not path.is_file():
        raise ValueError(f"Config TOML path is not a file: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = tomllib.loads(raw)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Failed to parse config TOML {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Config TOML root must be a table: {path}")
    return parsed


def _resolve_toml_config(src: Mapping[str, str]) -> tuple[dict[str, Any], str]:
    explicit = src.get("ARBITER_CONFIG_TOML", "").strip()
    if explicit:
        return _load_toml_file(Path(explicit)), explicit
    for candidate in _default_config_candidates():
        if candidate.is_file():
            return _load_toml_file(candidate), str(candidate)
    return {}, ""


def _get_table(root: Mapping[str, Any], *keys: str) -> Mapping[str, Any]:
    curr: Any = root
    for key in keys:
        if not isinstance(curr, Mapping):
            raise ValueError(f"Expected TOML table while reading {'.'.join(keys)!r}")
        if key not in curr:
            return {}
        curr = curr[key]
    if not isinstance(curr, Mapping):
        raise ValueError(f"Expected TOML table at {'.'.join(keys)!r}")
    return curr


def _env_non_empty(src: Mapping[str, str], key: str) -> str | None:
    raw = src.get(key)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def _resolve_str(
    src: Mapping[str, str],
    env_key: str,
    table: Mapping[str, Any],
    toml_key: str,
    default: str,
) -> str:
    env_val = _env_non_empty(src, env_key)
    if env_val is not None:
        return env_val
    if toml_key in table:
        val = table[toml_key]
        if not isinstance(val, str):
            raise ValueError(f"Expected string for TOML key {toml_key!r}")
        return val.strip() or default
    return default


def _resolve_int(
    src: Mapping[str, str],
    env_key: str,
    table: Mapping[str, Any],
    toml_key: str,
    default: int,
) -> int:
    env_val = _env_non_empty(src, env_key)
    if env_val is not None:
        return int(env_val)
    if toml_key in table:
        val = table[toml_key]
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError(f"Expected integer for TOML key {toml_key!r}")
        return val
    return default


def _resolve_float(
    src: Mapping[str, str],
    env_key: str,
    table: Mapping[str, Any],
    toml_key: str,
    default: float,
) -> float:
    env_val = _env_non_empty(src, env_key)
    if env_val is not None:
        return float(env_val)
    if toml_key in table:
        val = table[toml_key]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"Expected number for TOML key {toml_key!r}")
        return float(val)
    return default


def _resolve_bool(
    src: Mapping[str, str],
    env_key: str,
    table: Mapping[str, Any],
    toml_key: str,
    default: bool,
) -> bool:
    env_val = _env_non_empty(src, env_key)
    if env_val is not None:
        return _parse_bool(env_val, default)
    if toml_key in table:
        val = table[toml_key]
        if not isinstance(val, bool):
            raise ValueError(f"Expected boolean for TOML key {toml_key!r}")
        return val
    return default


def _resolve_list_lower(
    src: Mapping[str, str],
    env_key: str,
    table: Mapping[str, Any],
    toml_key: str,
    default: tuple[str, ...],
) -> tuple[str, ...]:
    env_val = _env_non_empty(src, env_key)
    if env_val is not None:
        return _split_csv_lower(env_val)
    if toml_key in table:
        val = table[toml_key]
        if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
            raise ValueError(f"Expected string list for TOML key {toml_key!r}")
        return tuple(item.strip().lower() for item in val if item.strip())
    return default


@dataclass(frozen=True)
class ArbiterConfig:
    """Immutable runtime configuration loaded from TOML policy and environment variables."""

    role: str = "worker"
    bind_host: str = "127.0.0.1"
    bind_hosts: tuple[str, ...] = ("127.0.0.1",)
    bind_port: int = 8081

    worker_url: str = ""
    control_token: str = ""
    state_file: str = ""

    wol_enabled: bool = False
    wol_mac: str = ""
    wol_broadcast: str = "255.255.255.255"
    wol_port: int = 9
    wol_timeout_sec: float = 60.0
    wol_poll_interval_sec: float = 2.0
    wol_resend_after_sec: float = 15.0
    wol_sleep_on_idle: bool = True
    wol_sleep_idle_sec: int = 900
    min_user_idle_sec: int = 300
    allow_sleep: bool = False
    sleep_delay_sec: float = 2.0

    strata_host: str = "127.0.0.1"
    strata_port: int = 8080
    strata_model: str = "qwen4-35b-a3b-gsq-rco-iq3_xxs"
    strata_prefixes: tuple[str, ...] = ("qwen4",)
    strata_preset_json: str = ""
    strata_api_key: str = ""
    strata_ps1: str = ""

    lms_host: str = "127.0.0.1"
    lms_port: int = 1234
    lms_exe: str = ""
    auto_unload_lms: bool = True

    nvidia_smi: str = "/usr/lib/wsl/lib/nvidia-smi"
    powershell: str = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    taskkill: str = "/mnt/c/Windows/System32/taskkill.exe"
    tasklist: str = "/mnt/c/Windows/System32/tasklist.exe"
    quser: str = "/mnt/c/Windows/System32/quser.exe"

    min_vram_mb: int = 12000
    min_ram_mb: int = 16000
    lms_coexist_vram_mb: int = 4000
    idle_timeout_sec: int = 600
    startup_timeout_sec: int = 90
    game_poll_sec: int = 5
    embed_keywords: tuple[str, ...] = ("embed", "rerank", "nomic", "bge")
    game_processes: frozenset[str] = DEFAULT_GAME_PROCESSES

    cloud_fallback_enabled: bool = True
    cloud_fallback_order: tuple[str, ...] = ("hopscotch", "openrouter")
    hopscotch_base_url: str = "https://api.hopscotchlabs.ai/v1"
    hopscotch_api_key: str = ""
    hopscotch_fallback_model: str = "relace/glm-5.3-flash"
    hopscotch_user_agent: str = "curl/8.7.1"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_api_key: str = ""
    openrouter_fallback_model: str = "deepseek/deepseek-v4.1-flash"
    cloud_timeout_sec: float = 120.0
    config_path: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ArbiterConfig:
        """Build an ArbiterConfig from arbiter.toml and env overrides."""
        src = os.environ if env is None else env
        toml_data, config_path = _resolve_toml_config(src)

        arbiter_tbl = _get_table(toml_data, "arbiter")
        routing = _get_table(toml_data, "routing")
        strata = _get_table(toml_data, "backends", "strata")
        lmstudio = _get_table(toml_data, "backends", "lmstudio")
        hopscotch = _get_table(toml_data, "backends", "hopscotch")
        openrouter = _get_table(toml_data, "backends", "openrouter")
        thresholds = _get_table(toml_data, "thresholds")
        wol_tbl = _get_table(toml_data, "wol")
        power_tbl = _get_table(toml_data, "power")
        game_guard = _get_table(toml_data, "game_guard")
        embeddings = _get_table(toml_data, "embeddings")

        role = _resolve_str(src, "ARBITER_ROLE", arbiter_tbl, "role", "worker").lower()
        if role not in ("worker", "gateway"):
            raise ValueError(f"Invalid arbiter role {role!r}; expected 'worker' or 'gateway'.")

        single_bind = _env_non_empty(src, "ARBITER_BIND_HOST") or "127.0.0.1"
        multi_raw = _env_non_empty(src, "ARBITER_BIND_HOSTS")
        if multi_raw is not None:
            bind_hosts = _split_csv(multi_raw)
            if not bind_hosts:
                raise ValueError("ARBITER_BIND_HOSTS produced an empty host list.")
        else:
            bind_hosts = (single_bind,)

        wol_default_min_idle = _resolve_int(
            src, "ARBITER_MIN_USER_IDLE_SEC", wol_tbl, "min_user_idle_sec", 300
        )
        min_user_idle_sec = _resolve_int(
            src,
            "ARBITER_MIN_USER_IDLE_SEC",
            power_tbl,
            "min_user_idle_sec",
            wol_default_min_idle,
        )

        default_games = tuple(sorted(DEFAULT_GAME_PROCESSES))

        return cls(
            role=role,
            bind_host=bind_hosts[0],
            bind_hosts=bind_hosts,
            bind_port=int(_env_non_empty(src, "ARBITER_BIND_PORT") or "8081"),
            worker_url=(_env_non_empty(src, "ARBITER_WORKER_URL") or "").rstrip("/"),
            control_token=_env_non_empty(src, "ARBITER_CONTROL_TOKEN") or "",
            state_file=_env_non_empty(src, "ARBITER_STATE_FILE") or "",
            wol_enabled=_resolve_bool(src, "ARBITER_WOL_ENABLED", wol_tbl, "enabled", False),
            wol_mac=(
                _env_non_empty(src, "ARBITER_WOL_MAC")
                or _env_non_empty(src, "PC_MAC")
                or ""
            ),
            wol_broadcast=(
                _env_non_empty(src, "ARBITER_WOL_BROADCAST")
                or _env_non_empty(src, "PC_BROADCAST")
                or "255.255.255.255"
            ),
            wol_port=_resolve_int(src, "ARBITER_WOL_PORT", wol_tbl, "port", 9),
            wol_timeout_sec=_resolve_float(
                src, "ARBITER_WOL_TIMEOUT_SEC", wol_tbl, "timeout_sec", 60.0
            ),
            wol_poll_interval_sec=_resolve_float(
                src, "ARBITER_WOL_POLL_INTERVAL_SEC", wol_tbl, "poll_interval_sec", 2.0
            ),
            wol_resend_after_sec=_resolve_float(
                src, "ARBITER_WOL_RESEND_AFTER_SEC", wol_tbl, "resend_after_sec", 15.0
            ),
            wol_sleep_on_idle=_resolve_bool(
                src, "ARBITER_WOL_SLEEP_ON_IDLE", wol_tbl, "sleep_on_idle", True
            ),
            wol_sleep_idle_sec=_resolve_int(
                src, "ARBITER_WOL_SLEEP_IDLE_SEC", wol_tbl, "sleep_idle_sec", 900
            ),
            min_user_idle_sec=min_user_idle_sec,
            allow_sleep=_resolve_bool(
                src, "ARBITER_ALLOW_SLEEP", power_tbl, "allow_sleep", False
            ),
            sleep_delay_sec=_resolve_float(
                src, "ARBITER_SLEEP_DELAY_SEC", power_tbl, "sleep_delay_sec", 2.0
            ),
            strata_host=_resolve_str(src, "STRATA_HOST", strata, "host", "127.0.0.1"),
            strata_port=_resolve_int(src, "STRATA_PORT", strata, "port", 8080),
            strata_model=_resolve_str(
                src,
                "STRATA_MODEL",
                strata,
                "model",
                "qwen4-35b-a3b-gsq-rco-iq3_xxs",
            ),
            strata_prefixes=_resolve_list_lower(
                src, "STRATA_PREFIXES", strata, "prefixes", ("qwen4",)
            ),
            strata_preset_json=src.get("STRATA_PRESET_JSON", "").strip(),
            strata_api_key=src.get("STRATA_API_KEY", "").strip(),
            strata_ps1=src.get("STRATA_PS1", "").strip(),
            lms_host=_resolve_str(src, "LMS_HOST", lmstudio, "host", "127.0.0.1"),
            lms_port=_resolve_int(src, "LMS_PORT", lmstudio, "port", 1234),
            lms_exe=src.get("LMS_EXE", "").strip(),
            auto_unload_lms=_resolve_bool(
                src, "AUTO_UNLOAD_LMS", lmstudio, "auto_unload", True
            ),
            nvidia_smi=_env_non_empty(src, "NVIDIA_SMI") or "/usr/lib/wsl/lib/nvidia-smi",
            powershell=(
                _env_non_empty(src, "POWERSHELL")
                or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
            ),
            taskkill=(
                _env_non_empty(src, "TASKKILL")
                or "/mnt/c/Windows/System32/taskkill.exe"
            ),
            tasklist=(
                _env_non_empty(src, "TASKLIST")
                or "/mnt/c/Windows/System32/tasklist.exe"
            ),
            quser=(
                _env_non_empty(src, "QUSER")
                or "/mnt/c/Windows/System32/quser.exe"
            ),
            min_vram_mb=_resolve_int(src, "MIN_VRAM_MB", thresholds, "min_vram_mb", 12000),
            min_ram_mb=_resolve_int(src, "MIN_RAM_MB", thresholds, "min_ram_mb", 16000),
            lms_coexist_vram_mb=_resolve_int(
                src, "LMS_COEXIST_VRAM_MB", thresholds, "lms_coexist_vram_mb", 4000
            ),
            idle_timeout_sec=_resolve_int(
                src, "IDLE_TIMEOUT_SEC", thresholds, "idle_timeout_sec", 600
            ),
            startup_timeout_sec=_resolve_int(
                src, "STARTUP_TIMEOUT_SEC", thresholds, "startup_timeout_sec", 90
            ),
            game_poll_sec=_resolve_int(
                src, "GAME_POLL_SEC", thresholds, "game_poll_sec", 5
            ),
            embed_keywords=_resolve_list_lower(
                src,
                "EMBED_KEYWORDS",
                embeddings,
                "keywords",
                ("embed", "rerank", "nomic", "bge"),
            ),
            game_processes=frozenset(
                _resolve_list_lower(
                    src, "GAME_PROCESSES", game_guard, "processes", default_games
                )
            ),
            cloud_fallback_enabled=_resolve_bool(
                src, "CLOUD_FALLBACK_ENABLED", routing, "cloud_fallback_enabled", True
            ),
            cloud_fallback_order=_resolve_list_lower(
                src,
                "CLOUD_FALLBACK_ORDER",
                routing,
                "cloud_fallback_order",
                ("hopscotch", "openrouter"),
            ),
            hopscotch_base_url=_resolve_str(
                src,
                "HOPSCOTCH_BASE_URL",
                hopscotch,
                "base_url",
                "https://api.hopscotchlabs.ai/v1",
            ),
            hopscotch_api_key=src.get("HOPSCOTCH_API_KEY", "").strip(),
            hopscotch_fallback_model=_resolve_str(
                src,
                "HOPSCOTCH_FALLBACK_MODEL",
                hopscotch,
                "fallback_model",
                "relace/glm-5.3-flash",
            ),
            hopscotch_user_agent=_resolve_str(
                src, "HOPSCOTCH_USER_AGENT", hopscotch, "user_agent", "curl/8.7.1"
            ),
            openrouter_base_url=_resolve_str(
                src,
                "OPENROUTER_BASE_URL",
                openrouter,
                "base_url",
                "https://openrouter.ai/api/v1",
            ),
            openrouter_api_key=src.get("OPENROUTER_API_KEY", "").strip(),
            openrouter_fallback_model=_resolve_str(
                src,
                "OPENROUTER_FALLBACK_MODEL",
                openrouter,
                "fallback_model",
                "deepseek/deepseek-v4.1-flash",
            ),
            cloud_timeout_sec=_resolve_float(
                src, "CLOUD_TIMEOUT_SEC", thresholds, "cloud_timeout_sec", 120.0
            ),
            config_path=config_path,
        )
