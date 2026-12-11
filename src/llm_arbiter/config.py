"""Environment-driven configuration for llm-arbiter."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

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


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class ArbiterConfig:
    """Immutable runtime configuration loaded from environment variables."""

    bind_host: str = "127.0.0.1"
    bind_port: int = 8081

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

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ArbiterConfig:
        """Build an ArbiterConfig from the given mapping or os.environ."""
        src = os.environ if env is None else env
        default_games = ",".join(sorted(DEFAULT_GAME_PROCESSES))
        raw_games = src.get("GAME_PROCESSES", default_games)
        return cls(
            bind_host=src.get("ARBITER_BIND_HOST", "127.0.0.1").strip() or "127.0.0.1",
            bind_port=int(src.get("ARBITER_BIND_PORT", "8081")),
            strata_host=src.get("STRATA_HOST", "127.0.0.1").strip() or "127.0.0.1",
            strata_port=int(src.get("STRATA_PORT", "8080")),
            strata_model=(
                src.get("STRATA_MODEL", "qwen4-35b-a3b-gsq-rco-iq3_xxs").strip()
                or "qwen4-35b-a3b-gsq-rco-iq3_xxs"
            ),
            strata_prefixes=_split_csv_lower(src.get("STRATA_PREFIXES", "qwen4")),
            strata_preset_json=src.get("STRATA_PRESET_JSON", "").strip(),
            strata_api_key=src.get("STRATA_API_KEY", "").strip(),
            strata_ps1=src.get("STRATA_PS1", "").strip(),
            lms_host=src.get("LMS_HOST", "127.0.0.1").strip() or "127.0.0.1",
            lms_port=int(src.get("LMS_PORT", "1234")),
            lms_exe=src.get("LMS_EXE", "").strip(),
            auto_unload_lms=_parse_bool(src.get("AUTO_UNLOAD_LMS"), True),
            nvidia_smi=src.get("NVIDIA_SMI", "/usr/lib/wsl/lib/nvidia-smi").strip(),
            powershell=src.get(
                "POWERSHELL",
                "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
            ).strip(),
            taskkill=src.get(
                "TASKKILL", "/mnt/c/Windows/System32/taskkill.exe"
            ).strip(),
            tasklist=src.get(
                "TASKLIST", "/mnt/c/Windows/System32/tasklist.exe"
            ).strip(),
            min_vram_mb=int(src.get("MIN_VRAM_MB", "12000")),
            min_ram_mb=int(src.get("MIN_RAM_MB", "16000")),
            lms_coexist_vram_mb=int(src.get("LMS_COEXIST_VRAM_MB", "4000")),
            idle_timeout_sec=int(src.get("IDLE_TIMEOUT_SEC", "600")),
            startup_timeout_sec=int(src.get("STARTUP_TIMEOUT_SEC", "90")),
            game_poll_sec=int(src.get("GAME_POLL_SEC", "5")),
            embed_keywords=_split_csv_lower(
                src.get("EMBED_KEYWORDS", "embed,rerank,nomic,bge")
            ),
            game_processes=frozenset(_split_csv_lower(raw_games)),
            cloud_fallback_enabled=_parse_bool(
                src.get("CLOUD_FALLBACK_ENABLED"), True
            ),
            cloud_fallback_order=_split_csv_lower(
                src.get("CLOUD_FALLBACK_ORDER", "hopscotch,openrouter")
            ),
            hopscotch_base_url=src.get(
                "HOPSCOTCH_BASE_URL", "https://api.hopscotchlabs.ai/v1"
            ).strip(),
            hopscotch_api_key=src.get("HOPSCOTCH_API_KEY", "").strip(),
            hopscotch_fallback_model=src.get(
                "HOPSCOTCH_FALLBACK_MODEL", "relace/glm-5.3-flash"
            ).strip(),
            hopscotch_user_agent=(
                src.get("HOPSCOTCH_USER_AGENT", "curl/8.7.1").strip() or "curl/8.7.1"
            ),
            openrouter_base_url=src.get(
                "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"
            ).strip(),
            openrouter_api_key=src.get("OPENROUTER_API_KEY", "").strip(),
            openrouter_fallback_model=src.get(
                "OPENROUTER_FALLBACK_MODEL", "deepseek/deepseek-v4.1-flash"
            ).strip(),
            cloud_timeout_sec=float(src.get("CLOUD_TIMEOUT_SEC", "120")),
        )
