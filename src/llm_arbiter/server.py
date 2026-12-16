"""HTTP server, GPU-aware state machine, WoL gateway, and proxy routing."""

from __future__ import annotations

import hmac
import http.client
import json
import math
import os
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import gpu, wol
from .cloud import (
    CloudFallbackError,
    build_upstream_path,
    configured_cloud_backends,
    open_cloud_stream,
)
from .config import ArbiterConfig

VALID_MODES: tuple[str, ...] = ("auto", "gaming", "cloud", "local")

_HOP_BY_HOP_RESPONSE_HEADERS: frozenset[str] = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "upgrade",
    }
)


def default_worker_health(cfg: ArbiterConfig) -> dict[str, Any] | None:
    """Query the PC worker's /health endpoint, returning None when unreachable."""
    if not cfg.worker_url:
        return None
    parsed = urllib.parse.urlsplit(cfg.worker_url)
    host = parsed.hostname
    if not host or parsed.scheme.lower() != "http":
        return None
    port = parsed.port or 80
    path = build_upstream_path(parsed.path, "/health")
    data = gpu.http_get_json(host, port, path, timeout=2.0)
    return data if isinstance(data, dict) else None


def default_worker_post_json(
    cfg: ArbiterConfig,
    path: str,
    payload: dict[str, Any],
    headers: Mapping[str, str],
    timeout: float,
) -> tuple[int, dict[str, Any] | None]:
    """Send a JSON POST to the PC worker and return (status, parsed_json_or_none)."""
    if not cfg.worker_url:
        raise ValueError("ARBITER_WORKER_URL is not configured.")
    parsed = urllib.parse.urlsplit(cfg.worker_url)
    host = parsed.hostname
    if not host or parsed.scheme.lower() != "http":
        raise ValueError(f"Unsupported worker URL: {cfg.worker_url!r}")
    port = parsed.port or 80
    upstream_path = build_upstream_path(parsed.path, path)
    body = json.dumps(payload).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "Connection": "close",
    }
    for k, v in headers.items():
        req_headers[k] = v
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("POST", upstream_path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            data = None
        return resp.status, data if isinstance(data, dict) else None
    finally:
        conn.close()


@dataclass
class ArbiterState:
    """Mutable runtime state guarded by state_lock."""

    active_backend: str | None = None
    active_requests: int = 0
    last_strata_use: float = 0.0
    last_lms_use: float = 0.0
    gaming_active: bool = False
    detected_game: str | None = None
    mode: str = "auto"
    mode_expires_at: float | None = None
    woke_by_arbiter: bool = False
    woke_at: float | None = None
    last_pc_use: float = 0.0
    wake_in_progress: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        """Return backward-compatible status state payload."""
        return {
            "active_backend": self.active_backend,
            "active_requests": self.active_requests,
            "last_strata_use": self.last_strata_use,
            "last_lms_use": self.last_lms_use,
            "gaming_active": self.gaming_active,
            "detected_game": self.detected_game,
        }


@dataclass
class ArbiterRuntime:
    """Isolated runtime holding arbiter locks, state, and injectable probes."""

    cfg: ArbiterConfig
    arbiter_lock: threading.Lock = field(default_factory=threading.Lock)
    state_lock: threading.Lock = field(default_factory=threading.Lock)
    wake_lock: threading.Lock = field(default_factory=threading.Lock)
    state: ArbiterState = field(default_factory=ArbiterState)
    stop_event: threading.Event = field(default_factory=threading.Event)

    free_vram_fn: Callable[[ArbiterConfig], int | None] = gpu.get_free_vram_mb
    free_ram_fn: Callable[[ArbiterConfig], int | None] = gpu.get_free_ram_mb
    detect_game_fn: Callable[[ArbiterConfig], str | None] = gpu.detect_running_game
    strata_key_fn: Callable[[ArbiterConfig], str] = gpu.get_strata_api_key
    strata_health_fn: Callable[[ArbiterConfig], Any] = gpu.get_strata_health
    strata_up_fn: Callable[[ArbiterConfig], bool] = gpu.is_strata_up
    strata_model_id_fn: Callable[[ArbiterConfig], str] = gpu.get_strata_model_id
    lms_up_fn: Callable[[ArbiterConfig], bool] = gpu.is_lms_up
    ensure_lms_fn: Callable[[ArbiterConfig], bool] = gpu.ensure_lms_server_up
    stop_strata_fn: Callable[[ArbiterConfig], None] = gpu.stop_strata
    unload_lms_fn: Callable[[ArbiterConfig], None] = gpu.unload_lmstudio
    launch_strata_fn: Callable[[ArbiterConfig], bool] = gpu.launch_strata

    wol_send_fn: Callable[[str, str, int], None] = wol.send_magic_packet
    worker_health_fn: Callable[[ArbiterConfig], dict[str, Any] | None] = default_worker_health
    worker_post_json_fn: Callable[
        [ArbiterConfig, str, dict[str, Any], Mapping[str, str], float],
        tuple[int, dict[str, Any] | None],
    ] = default_worker_post_json
    user_idle_fn: Callable[[ArbiterConfig], int | None] = wol.get_windows_user_idle_sec
    trigger_sleep_fn: Callable[[ArbiterConfig], bool] = wol.trigger_windows_sleep

    clock: Callable[[], float] = time.time
    sleeper: Callable[[float], None] = time.sleep

    def __post_init__(self) -> None:
        self._load_state()

    def _load_state(self) -> None:
        if not self.cfg.state_file:
            return
        path = Path(self.cfg.state_file)
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            gpu.log(f"Ignoring unreadable state file {path}: {exc}")
            return
        if not isinstance(data, dict):
            return
        with self.state_lock:
            if isinstance(data.get("woke_by_arbiter"), bool):
                self.state.woke_by_arbiter = data["woke_by_arbiter"]
            woke_at = data.get("woke_at")
            if isinstance(woke_at, (int, float)) and not isinstance(woke_at, bool):
                self.state.woke_at = float(woke_at)
            elif woke_at is None:
                self.state.woke_at = None
            last_pc_use = data.get("last_pc_use")
            if isinstance(last_pc_use, (int, float)) and not isinstance(last_pc_use, bool):
                self.state.last_pc_use = float(last_pc_use)

    def _persist_state(
        self,
        woke_by_arbiter: bool,
        woke_at: float | None,
        last_pc_use: float,
    ) -> None:
        if not self.cfg.state_file:
            return
        path = Path(self.cfg.state_file)
        payload = {
            "woke_by_arbiter": woke_by_arbiter,
            "woke_at": woke_at,
            "last_pc_use": last_pc_use,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:
            gpu.log(f"Failed to persist state file {path}: {exc}")

    def _clear_woke_flag(self, reason_log: str | None = None) -> None:
        with self.state_lock:
            changed = self.state.woke_by_arbiter or self.state.woke_at is not None
            self.state.woke_by_arbiter = False
            self.state.woke_at = None
            last_pc_use = self.state.last_pc_use
        if reason_log:
            gpu.log(reason_log)
        if changed:
            self._persist_state(False, None, last_pc_use)

    def touch_pc_use(self) -> None:
        """Refresh last_pc_use only when this PC boot was woken by the arbiter."""
        now = self.clock()
        with self.state_lock:
            if not self.state.woke_by_arbiter:
                return
            self.state.last_pc_use = now
            woke_at = self.state.woke_at
        self._persist_state(True, woke_at, now)

    def _refresh_mode_locked(self, now: float | None = None) -> None:
        current = self.clock() if now is None else now
        if (
            self.state.mode != "auto"
            and self.state.mode_expires_at is not None
            and current >= self.state.mode_expires_at
        ):
            gpu.log(f"Mode {self.state.mode!r} TTL expired; reverting to 'auto'.")
            self.state.mode = "auto"
            self.state.mode_expires_at = None

    def current_routing_state(self) -> tuple[str, bool, str | None]:
        """Refresh expired mode TTL and return (mode, gaming_active, detected_game)."""
        with self.state_lock:
            self._refresh_mode_locked()
            return (
                self.state.mode,
                self.state.gaming_active,
                self.state.detected_game,
            )

    def evict_local_backends(self) -> None:
        """Evict Strata and LM Studio outside state_lock."""
        with self.arbiter_lock:
            if (
                self.strata_up_fn(self.cfg)
                or self.strata_health_fn(self.cfg) is not None
            ):
                self.stop_strata_fn(self.cfg)
            if self.lms_up_fn(self.cfg):
                self.unload_lms_fn(self.cfg)
        with self.state_lock:
            self.state.active_backend = None
            self.state.last_strata_use = 0.0
            self.state.last_lms_use = 0.0

    def _compute_busy_and_preferred(
        self,
        *,
        mode: str,
        gaming_active: bool,
        detected_game: str | None,
        strata_up: bool,
        free_vram_mb: int | None,
        cloud_names: list[str],
    ) -> tuple[bool, str | None, str]:
        if gaming_active:
            gpu_busy = True
            gpu_busy_reason: str | None = f"game:{detected_game or 'unknown'}"
        elif mode in ("gaming", "cloud"):
            gpu_busy = True
            gpu_busy_reason = f"manual:{mode}"
        elif (
            not strata_up
            and free_vram_mb is not None
            and free_vram_mb < self.cfg.min_vram_mb
        ):
            gpu_busy = True
            gpu_busy_reason = f"vram_low:{free_vram_mb}MB<{self.cfg.min_vram_mb}MB"
        else:
            gpu_busy = False
            gpu_busy_reason = None

        if mode in ("gaming", "cloud") or (mode == "auto" and gaming_active):
            preferred = cloud_names[0] if cloud_names else "unavailable"
        elif mode == "local":
            preferred = "strata" if (strata_up or not gpu_busy) else "unavailable"
        else:
            if strata_up or not gpu_busy:
                preferred = "strata"
            elif self.cfg.cloud_fallback_enabled and cloud_names:
                preferred = cloud_names[0]
            else:
                preferred = "unavailable"

        return gpu_busy, gpu_busy_reason, preferred

    def set_mode(
        self,
        mode: str,
        ttl_sec: int | float | None = None,
    ) -> dict[str, Any]:
        """Validate and set arbiter mode, evicting local backends on worker."""
        if not isinstance(mode, str) or mode not in VALID_MODES:
            raise ValueError(
                f"Invalid mode {mode!r}; expected one of {', '.join(VALID_MODES)}."
            )
        if ttl_sec is not None:
            if (
                isinstance(ttl_sec, bool)
                or not isinstance(ttl_sec, (int, float))
                or not math.isfinite(ttl_sec)
                or ttl_sec <= 0
            ):
                raise ValueError("ttl_sec must be a positive number.")

        now = self.clock()
        expires_at = (
            now + float(ttl_sec) if (ttl_sec is not None and mode != "auto") else None
        )
        with self.state_lock:
            self.state.mode = mode
            self.state.mode_expires_at = expires_at
            gaming_active = self.state.gaming_active
            detected_game = self.state.detected_game

        if self.cfg.role == "gateway":
            if self.cfg.worker_url:
                health = self.worker_health_fn(self.cfg)
                if isinstance(health, dict) and health.get("status") == "ok":
                    payload: dict[str, Any] = {"mode": mode}
                    if ttl_sec is not None:
                        payload["ttl_sec"] = ttl_sec
                    try:
                        self.worker_post_json_fn(
                            self.cfg, "/arbiter/mode", payload, {}, 5.0
                        )
                    except Exception as exc:
                        gpu.log(f"Best-effort worker mode sync failed: {exc}")
            snap = self.gateway_health_snapshot()
            return {
                "status": "ok",
                "mode": snap["mode"],
                "mode_expires_at": snap["mode_expires_at"],
                "gpu_busy": snap["gpu_busy"],
                "gpu_busy_reason": snap["gpu_busy_reason"],
                "cloud_backends": snap["cloud_backends"],
                "preferred_backend": snap["preferred_backend"],
            }

        if mode in ("gaming", "cloud"):
            self.evict_local_backends()

        strata_up = self.strata_up_fn(self.cfg)
        free_vram_mb = self.free_vram_fn(self.cfg)
        cloud_names = [b.name for b in configured_cloud_backends(self.cfg)]
        gpu_busy, gpu_busy_reason, preferred = self._compute_busy_and_preferred(
            mode=mode,
            gaming_active=gaming_active,
            detected_game=detected_game,
            strata_up=strata_up,
            free_vram_mb=free_vram_mb,
            cloud_names=cloud_names,
        )
        return {
            "status": "ok",
            "mode": mode,
            "mode_expires_at": expires_at,
            "gpu_busy": gpu_busy,
            "gpu_busy_reason": gpu_busy_reason,
            "cloud_backends": cloud_names,
            "preferred_backend": preferred,
        }

    def health_snapshot(self) -> dict[str, Any]:
        """Build the /health and /arbiter/status JSON payload."""
        if self.cfg.role == "gateway":
            return self.gateway_health_snapshot()

        with self.state_lock:
            self._refresh_mode_locked()
            snap = self.state.to_public_dict()
            mode = self.state.mode
            mode_expires_at = self.state.mode_expires_at
            gaming_active = self.state.gaming_active
            detected_game = self.state.detected_game

        strata_up = self.strata_up_fn(self.cfg)
        lmstudio_up = self.lms_up_fn(self.cfg)
        free_vram_mb = self.free_vram_fn(self.cfg)
        free_ram_mb = self.free_ram_fn(self.cfg)
        cloud_backends = configured_cloud_backends(self.cfg)
        cloud_names = [b.name for b in cloud_backends]
        cloud_models = {b.name: b.model for b in cloud_backends}
        gpu_busy, gpu_busy_reason, preferred = self._compute_busy_and_preferred(
            mode=mode,
            gaming_active=gaming_active,
            detected_game=detected_game,
            strata_up=strata_up,
            free_vram_mb=free_vram_mb,
            cloud_names=cloud_names,
        )
        return {
            "status": "ok",
            "role": "worker",
            "strata_up": strata_up,
            "lmstudio_up": lmstudio_up,
            "free_vram_mb": free_vram_mb,
            "free_ram_mb": free_ram_mb,
            "thresholds": {
                "min_vram_mb": self.cfg.min_vram_mb,
                "min_ram_mb": self.cfg.min_ram_mb,
                "lms_coexist_vram_mb": self.cfg.lms_coexist_vram_mb,
                "idle_timeout_sec": self.cfg.idle_timeout_sec,
            },
            "state": snap,
            "mode": mode,
            "mode_expires_at": mode_expires_at,
            "gpu_busy": gpu_busy,
            "gpu_busy_reason": gpu_busy_reason,
            "cloud_backends": cloud_names,
            "cloud_models": cloud_models,
            "preferred_backend": preferred,
            "config_path": self.cfg.config_path,
        }

    def gateway_health_snapshot(self) -> dict[str, Any]:
        """Build read-only gateway /health snapshot without ever sending WoL."""
        with self.state_lock:
            self._refresh_mode_locked()
            snap = self.state.to_public_dict()
            mode = self.state.mode
            mode_expires_at = self.state.mode_expires_at
            woke_by_arbiter = self.state.woke_by_arbiter
            woke_at = self.state.woke_at
            wake_in_progress = self.state.wake_in_progress

        pc_health = self.worker_health_fn(self.cfg)
        pc_reachable = isinstance(pc_health, dict) and pc_health.get("status") == "ok"
        cloud_backends = configured_cloud_backends(self.cfg)
        cloud_names = [b.name for b in cloud_backends]
        cloud_models = {b.name: b.model for b in cloud_backends}
        wol_configured = bool(self.cfg.wol_enabled and self.cfg.wol_mac)

        if pc_reachable and isinstance(pc_health, dict):
            strata_up = bool(pc_health.get("strata_up", False))
            lmstudio_up = bool(pc_health.get("lmstudio_up", False))
            free_vram_mb = pc_health.get("free_vram_mb")
            free_ram_mb = pc_health.get("free_ram_mb")
            w_state = pc_health.get("state")
            if isinstance(w_state, dict):
                snap["active_backend"] = w_state.get("active_backend")
                snap["last_strata_use"] = w_state.get("last_strata_use", 0.0)
                snap["last_lms_use"] = w_state.get("last_lms_use", 0.0)
                snap["gaming_active"] = bool(w_state.get("gaming_active", False))
                snap["detected_game"] = w_state.get("detected_game")
            w_gpu_busy = bool(pc_health.get("gpu_busy", False))
            w_gpu_reason = pc_health.get("gpu_busy_reason")
        else:
            pc_health = None
            strata_up = False
            lmstudio_up = False
            free_vram_mb = None
            free_ram_mb = None
            w_gpu_busy = False
            w_gpu_reason = None

        if mode in ("gaming", "cloud"):
            gpu_busy = True
            gpu_busy_reason: str | None = f"manual:{mode}"
            preferred = cloud_names[0] if cloud_names else "unavailable"
        elif pc_reachable and isinstance(pc_health, dict):
            if w_gpu_busy or snap["gaming_active"]:
                gpu_busy = True
                gpu_busy_reason = (
                    str(w_gpu_reason)
                    if w_gpu_reason
                    else f"game:{snap['detected_game'] or 'unknown'}"
                )
                if mode == "auto" and self.cfg.cloud_fallback_enabled and cloud_names:
                    preferred = cloud_names[0]
                else:
                    preferred = "unavailable"
            else:
                gpu_busy = False
                gpu_busy_reason = None
                preferred = str(pc_health.get("preferred_backend") or "strata")
        else:
            gpu_busy = False
            gpu_busy_reason = "pc_offline"
            if mode == "local":
                preferred = "strata" if wol_configured else "unavailable"
            elif wol_configured:
                preferred = "strata"
            elif self.cfg.cloud_fallback_enabled and cloud_names:
                preferred = cloud_names[0]
            else:
                preferred = "unavailable"

        return {
            "status": "ok",
            "role": "gateway",
            "pc_reachable": pc_reachable,
            "wol_configured": wol_configured,
            "woke_by_arbiter": woke_by_arbiter,
            "woke_at": woke_at,
            "wake_in_progress": wake_in_progress,
            "sleep_on_idle": self.cfg.wol_sleep_on_idle,
            "sleep_idle_sec": self.cfg.wol_sleep_idle_sec,
            "pc_health": pc_health,
            "strata_up": strata_up,
            "lmstudio_up": lmstudio_up,
            "free_vram_mb": free_vram_mb,
            "free_ram_mb": free_ram_mb,
            "thresholds": {
                "min_vram_mb": self.cfg.min_vram_mb,
                "min_ram_mb": self.cfg.min_ram_mb,
                "lms_coexist_vram_mb": self.cfg.lms_coexist_vram_mb,
                "idle_timeout_sec": self.cfg.idle_timeout_sec,
            },
            "state": snap,
            "mode": mode,
            "mode_expires_at": mode_expires_at,
            "gpu_busy": gpu_busy,
            "gpu_busy_reason": gpu_busy_reason,
            "cloud_backends": cloud_names,
            "cloud_models": cloud_models,
            "preferred_backend": preferred,
            "config_path": self.cfg.config_path,
        }

    def _poll_until_worker_ready(self, start: float) -> tuple[bool, str, dict[str, Any] | None]:
        resent = False
        deadline = start + max(0.0, float(self.cfg.wol_timeout_sec))
        poll_iv = max(0.05, float(self.cfg.wol_poll_interval_sec))
        try:
            while not self.stop_event.is_set():
                now = self.clock()
                if now >= deadline:
                    break
                if (
                    not resent
                    and self.cfg.wol_resend_after_sec > 0
                    and (now - start) >= self.cfg.wol_resend_after_sec
                ):
                    resent = True
                    gpu.log("Resending Wake-on-LAN magic packet...")
                    self.wol_send_fn(
                        self.cfg.wol_mac, self.cfg.wol_broadcast, self.cfg.wol_port
                    )
                self.sleeper(min(poll_iv, max(0.01, deadline - now)))
                health = self.worker_health_fn(self.cfg)
                if isinstance(health, dict) and health.get("status") == "ok":
                    ready_at = self.clock()
                    with self.state_lock:
                        self.state.woke_by_arbiter = True
                        self.state.woke_at = ready_at
                        self.state.last_pc_use = ready_at
                        self.state.wake_in_progress = False
                    self._persist_state(True, ready_at, ready_at)
                    gpu.log(f"PC woke and worker ready in {ready_at - start:.1f}s.")
                    return True, "woken", health
        finally:
            with self.state_lock:
                self.state.wake_in_progress = False

        return False, f"PC did not wake within {self.cfg.wol_timeout_sec:.0f}s.", None

    def ensure_pc_awake(self, wait: bool = True) -> tuple[bool, str, dict[str, Any] | None]:
        """Ensure PC worker is reachable, waking it via WoL only if offline."""
        health = self.worker_health_fn(self.cfg)
        if isinstance(health, dict) and health.get("status") == "ok":
            self.touch_pc_use()
            return True, "already_awake", health

        if not (self.cfg.wol_enabled and self.cfg.wol_mac):
            return False, "PC offline and Wake-on-LAN is not configured.", None

        with self.wake_lock:
            health = self.worker_health_fn(self.cfg)
            if isinstance(health, dict) and health.get("status") == "ok":
                self.touch_pc_use()
                return True, "already_awake", health

            with self.state_lock:
                self.state.wake_in_progress = True

            start = self.clock()
            try:
                gpu.log(
                    "PC offline; sending Wake-on-LAN magic packet "
                    f"(wait={wait}, timeout={self.cfg.wol_timeout_sec:.0f}s)..."
                )
                self.wol_send_fn(
                    self.cfg.wol_mac, self.cfg.wol_broadcast, self.cfg.wol_port
                )
            except Exception as exc:
                with self.state_lock:
                    self.state.wake_in_progress = False
                return False, f"Wake-on-LAN failed: {exc}", None

            if not wait:
                threading.Thread(
                    target=self._poll_until_worker_ready,
                    args=(start,),
                    daemon=True,
                ).start()
                return False, "wol_sent", None

            return self._poll_until_worker_ready(start)

    def wol_sleep_reaper_step(self) -> str:
        """Sleep the PC after idle ONLY if the arbiter woke it from sleep."""
        now = self.clock()
        with self.state_lock:
            self._refresh_mode_locked(now)
            if self.cfg.role != "gateway" or not self.cfg.wol_sleep_on_idle:
                return "noop"
            if not self.state.woke_by_arbiter:
                return "noop"
            if self.state.active_requests > 0 or self.state.wake_in_progress:
                return "noop"
            if self.state.last_pc_use <= 0:
                return "noop"
            if (now - self.state.last_pc_use) < self.cfg.wol_sleep_idle_sec:
                return "noop"

        health = self.worker_health_fn(self.cfg)
        if not isinstance(health, dict) or health.get("status") != "ok":
            self._clear_woke_flag(
                "PC already offline; clearing woke_by_arbiter flag."
            )
            return "already_asleep"

        w_state = health.get("state")
        w_gaming = isinstance(w_state, dict) and bool(w_state.get("gaming_active"))
        if w_gaming or health.get("mode") == "gaming":
            self._clear_woke_flag(
                "Gaming active on PC; clearing woke_by_arbiter (will not auto-sleep)."
            )
            return "cleared_gaming"

        if isinstance(w_state, dict) and int(w_state.get("active_requests") or 0) > 0:
            self.touch_pc_use()
            return "deferred_busy"

        auth_headers = (
            {"Authorization": f"Bearer {self.cfg.control_token}"}
            if self.cfg.control_token
            else {}
        )
        try:
            status, resp_data = self.worker_post_json_fn(
                self.cfg,
                "/arbiter/sleep",
                {"min_user_idle_sec": self.cfg.min_user_idle_sec},
                auth_headers,
                15.0,
            )
        except Exception as exc:
            gpu.log(f"PC sleep request failed: {exc}")
            return "error"

        if status == 200:
            with self.state_lock:
                self.state.woke_by_arbiter = False
                self.state.woke_at = None
                self.state.last_pc_use = 0.0
            self._persist_state(False, None, 0.0)
            gpu.log("Put arbiter-woken PC back to sleep after idle.")
            return "slept"

        err_code = None
        if isinstance(resp_data, dict):
            err = resp_data.get("error")
            if isinstance(err, dict):
                err_code = err.get("code")

        if status == 409 and err_code in ("user_active", "gaming_active"):
            self._clear_woke_flag(
                f"PC sleep declined ({err_code}); handing PC ownership back to user."
            )
            return "cleared_user_active"

        if status == 409 and err_code == "worker_busy":
            self.touch_pc_use()
            return "deferred_busy"

        gpu.log(f"Unexpected /arbiter/sleep response HTTP {status} ({err_code}).")
        return "error"

    def wol_sleep_reaper_loop(self) -> None:
        """Periodically evaluate sleep-only-if-woken on the Pi gateway."""
        while not self.stop_event.wait(30):
            self.wol_sleep_reaper_step()

    def handle_sleep_request(
        self,
        auth_header: str,
        min_user_idle_sec: int | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Authenticate and execute a safe remote sleep request on the PC worker."""
        if self.cfg.role != "worker":
            return 400, {
                "error": {
                    "message": "/arbiter/sleep is only supported on worker nodes.",
                    "type": "invalid_request_error",
                    "code": "wrong_role",
                }
            }
        if not self.cfg.allow_sleep:
            return 403, {
                "error": {
                    "message": "Remote sleep disabled on worker.",
                    "type": "permission_error",
                    "code": "sleep_disabled",
                }
            }
        if not self.cfg.control_token:
            return 401, {
                "error": {
                    "message": "Worker control token not configured.",
                    "type": "authentication_error",
                    "code": "unauthorized",
                }
            }

        provided = ""
        raw_auth = (auth_header or "").strip()
        if raw_auth.lower().startswith("bearer "):
            provided = raw_auth[7:].strip()
        if not provided or not hmac.compare_digest(provided, self.cfg.control_token):
            return 401, {
                "error": {
                    "message": "Unauthorized sleep request.",
                    "type": "authentication_error",
                    "code": "unauthorized",
                }
            }

        with self.state_lock:
            active_reqs = self.state.active_requests
            gaming_active = self.state.gaming_active

        if active_reqs > 0:
            return 409, {
                "error": {
                    "message": "Worker has active inference requests.",
                    "type": "conflict",
                    "code": "worker_busy",
                }
            }
        if gaming_active or self.detect_game_fn(self.cfg) is not None:
            return 409, {
                "error": {
                    "message": "Gaming active on PC; refusing sleep.",
                    "type": "conflict",
                    "code": "gaming_active",
                }
            }

        effective_min_idle = (
            self.cfg.min_user_idle_sec
            if min_user_idle_sec is None
            else max(0, int(min_user_idle_sec))
        )
        idle_sec = self.user_idle_fn(self.cfg)
        if idle_sec is not None and idle_sec < effective_min_idle:
            return 409, {
                "error": {
                    "message": (
                        f"Interactive user active (idle {idle_sec}s < {effective_min_idle}s)."
                    ),
                    "type": "conflict",
                    "code": "user_active",
                }
            }

        self.evict_local_backends()
        if not self.trigger_sleep_fn(self.cfg):
            return 500, {
                "error": {
                    "message": "Failed to trigger Windows sleep.",
                    "type": "internal_error",
                    "code": "sleep_failed",
                }
            }
        return 200, {"status": "sleeping", "delay_sec": self.cfg.sleep_delay_sec}

    def start_strata_if_needed(self) -> tuple[bool, str]:
        """Ensure Strata is up if GPU/RAM thresholds and mode allow it."""
        mode, gaming_active, detected_game = self.current_routing_state()
        if gaming_active:
            return False, f"Gaming mode active ({detected_game}); GPU reserved."
        if mode in ("gaming", "cloud"):
            return False, f"Manual mode '{mode}' active; local GPU skipped."

        if self.strata_up_fn(self.cfg):
            return True, "already running"

        with self.arbiter_lock:
            if self.strata_up_fn(self.cfg):
                return True, "already running"

            free_vram = self.free_vram_fn(self.cfg)
            if free_vram is not None and free_vram < self.cfg.min_vram_mb:
                gpu.log(
                    f"Free VRAM ({free_vram}MB) < {self.cfg.min_vram_mb}MB; "
                    "evicting LM Studio before Strata start."
                )
                self.unload_lms_fn(self.cfg)
                free_vram = self.free_vram_fn(self.cfg)

            free_ram = self.free_ram_fn(self.cfg)
            gpu.log(
                f"Resource check before Strata start: free_vram={free_vram}MB "
                f"(min {self.cfg.min_vram_mb}), free_ram={free_ram}MB "
                f"(min {self.cfg.min_ram_mb})"
            )

            if free_vram is not None and free_vram < self.cfg.min_vram_mb:
                return (
                    False,
                    f"Insufficient free VRAM for Strata: {free_vram} MB available, "
                    f"need >= {self.cfg.min_vram_mb} MB.",
                )
            if free_ram is not None and free_ram < self.cfg.min_ram_mb:
                return (
                    False,
                    f"Insufficient free Windows RAM for Strata: {free_ram} MB available, "
                    f"need >= {self.cfg.min_ram_mb} MB.",
                )

            if self.strata_health_fn(self.cfg) is not None:
                gpu.log(
                    "Stale unloaded Strata server detected on port "
                    f"{self.cfg.strata_port}; cleaning up before relaunch..."
                )
                self.stop_strata_fn(self.cfg)

            if not self.launch_strata_fn(self.cfg):
                return False, "STRATA_PS1 is not configured; cannot launch Strata."

            deadline = self.clock() + self.cfg.startup_timeout_sec
            while self.clock() < deadline:
                if self.strata_up_fn(self.cfg):
                    gpu.log("Strata is ready.")
                    with self.state_lock:
                        self.state.active_backend = "strata"
                        self.state.last_strata_use = self.clock()
                    return True, "started"
                self.sleeper(1.5)

            return (
                False,
                f"Strata failed to become ready within {self.cfg.startup_timeout_sec}s.",
            )

    def prepare_lmstudio(self, model_name: str) -> tuple[bool, str]:
        """Prepare LM Studio, coexisting with Strata when VRAM allows."""
        mode, gaming_active, detected_game = self.current_routing_state()
        if gaming_active:
            return False, f"Gaming mode active ({detected_game}); GPU reserved."
        if mode in ("gaming", "cloud"):
            return False, f"Manual mode '{mode}' active; local GPU skipped."

        with self.arbiter_lock:
            if not self.ensure_lms_fn(self.cfg):
                return False, "LM Studio server unavailable."
            if self.strata_up_fn(self.cfg) and not gpu.is_embed_model(
                self.cfg, model_name
            ):
                free_vram = self.free_vram_fn(self.cfg)
                if free_vram is None or free_vram < self.cfg.lms_coexist_vram_mb:
                    gpu.log(
                        f"Free VRAM ({free_vram}MB) < {self.cfg.lms_coexist_vram_mb}MB "
                        f"for LM Studio model {model_name!r}; evicting Strata."
                    )
                    self.stop_strata_fn(self.cfg)
                else:
                    gpu.log(
                        f"Coexisting: free VRAM ({free_vram}MB) >= "
                        f"{self.cfg.lms_coexist_vram_mb}MB; keeping Strata loaded "
                        "alongside LM Studio."
                    )

            strata_now_up = self.strata_up_fn(self.cfg)
            with self.state_lock:
                if not strata_now_up:
                    self.state.active_backend = "lmstudio"
                self.state.last_lms_use = self.clock()
        return True, "ready"

    def game_guard_step(self, evicted_for_current_game: bool) -> bool:
        """Run one Game Guard poll cycle; returns updated eviction flag."""
        game = self.detect_game_fn(self.cfg)
        if game:
            with self.state_lock:
                was_gaming = self.state.gaming_active
                self.state.gaming_active = True
                self.state.detected_game = game
            if not was_gaming or not evicted_for_current_game:
                gpu.log(
                    f"Game detected ({game})! Evicting all local LLMs to protect GPU/RAM."
                )
                self.evict_local_backends()
                return True
            return evicted_for_current_game

        with self.state_lock:
            was_gaming = self.state.gaming_active
            prev_game = self.state.detected_game
            self.state.gaming_active = False
            self.state.detected_game = None
        if was_gaming:
            gpu.log(
                f"Game exited ({prev_game}); resuming normal LLM arbiter operation."
            )
        return False

    def game_guard_loop(self) -> None:
        """Continuously poll Windows tasklist for running games."""
        evicted_for_current_game = False
        while not self.stop_event.wait(self.cfg.game_poll_sec):
            evicted_for_current_game = self.game_guard_step(evicted_for_current_game)

    def idle_reaper_step(self) -> None:
        """Run one idle-reaper pass to unload idle local models."""
        now = self.clock()
        with self.state_lock:
            self._refresh_mode_locked(now)
            active_reqs = self.state.active_requests
            last_s = self.state.last_strata_use
            last_l = self.state.last_lms_use

        if active_reqs > 0:
            return

        if (
            last_s > 0
            and (now - last_s) >= self.cfg.idle_timeout_sec
            and self.strata_up_fn(self.cfg)
        ):
            with self.arbiter_lock:
                with self.state_lock:
                    should_stop_strata = (
                        self.state.active_requests == 0
                        and self.state.last_strata_use > 0
                        and (self.clock() - self.state.last_strata_use)
                        >= self.cfg.idle_timeout_sec
                    )
                if should_stop_strata:
                    gpu.log(
                        f"Strata idle for >= {self.cfg.idle_timeout_sec}s; auto-unloading."
                    )
                    self.stop_strata_fn(self.cfg)
                    with self.state_lock:
                        if self.state.active_requests == 0:
                            self.state.last_strata_use = 0.0
                            if self.state.active_backend == "strata":
                                self.state.active_backend = None

        if (
            self.cfg.auto_unload_lms
            and last_l > 0
            and (now - last_l) >= self.cfg.idle_timeout_sec
        ):
            with self.arbiter_lock:
                with self.state_lock:
                    should_unload_lms = (
                        self.state.active_requests == 0
                        and self.state.last_lms_use > 0
                        and (self.clock() - self.state.last_lms_use)
                        >= self.cfg.idle_timeout_sec
                    )
                if should_unload_lms:
                    gpu.log(
                        f"LM Studio idle for >= {self.cfg.idle_timeout_sec}s; auto-unloading."
                    )
                    self.unload_lms_fn(self.cfg)
                    with self.state_lock:
                        if self.state.active_requests == 0:
                            self.state.last_lms_use = 0.0
                            if self.state.active_backend == "lmstudio":
                                self.state.active_backend = None

    def idle_reaper_loop(self) -> None:
        """Periodically unload idle local models."""
        while not self.stop_event.wait(30):
            self.idle_reaper_step()

    def start_background_threads(self) -> None:
        """Start role-appropriate background daemon threads."""
        if self.cfg.role == "gateway":
            threading.Thread(target=self.wol_sleep_reaper_loop, daemon=True).start()
            return
        threading.Thread(target=self.game_guard_loop, daemon=True).start()
        threading.Thread(target=self.idle_reaper_loop, daemon=True).start()

    def stop(self) -> None:
        """Signal background loops to exit."""
        self.stop_event.set()


class ArbiterHandler(BaseHTTPRequestHandler):
    """OpenAI-compatible HTTP proxy handler with GPU-aware cloud failover and WoL."""

    protocol_version = "HTTP/1.1"
    runtime: ArbiterRuntime

    def log_message(self, fmt: str, *args: Any) -> None:
        gpu.log(f"{self.address_string()} - {fmt % args}")

    def send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(raw)

    def _send_error_json(
        self,
        status: int,
        message: str,
        err_type: str = "resource_exhausted",
        code: str | None = None,
    ) -> None:
        err: dict[str, Any] = {"message": message, "type": err_type}
        if code is not None:
            err["code"] = code
        self.send_json(status, {"error": err})

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length > 0 else b""

    def _do_gateway_get(self, path_only: str) -> None:
        rt = self.runtime
        cfg = rt.cfg
        if path_only in ("/health", "/arbiter/status"):
            self.send_json(200, rt.gateway_health_snapshot())
            return

        if path_only == "/v1/models":
            models: list[dict[str, Any]] = [
                {
                    "id": cfg.strata_model,
                    "object": "model",
                    "owned_by": "strata-wol-lazy",
                }
            ]
            mode, _, _ = rt.current_routing_state()
            if mode not in ("gaming", "cloud") and cfg.worker_url:
                health = rt.worker_health_fn(cfg)
                if isinstance(health, dict) and health.get("status") == "ok":
                    parsed = urllib.parse.urlsplit(cfg.worker_url)
                    if parsed.hostname and parsed.scheme.lower() == "http":
                        upstream = gpu.http_get_json(
                            parsed.hostname,
                            parsed.port or 80,
                            build_upstream_path(parsed.path, "/v1/models"),
                            timeout=3.0,
                        )
                        if upstream and isinstance(upstream.get("data"), list):
                            self.send_json(200, upstream)
                            return
            self.send_json(200, {"object": "list", "data": models})
            return

        if path_only.startswith("/v1/models/"):
            req_model = urllib.parse.unquote(path_only[len("/v1/models/") :])
            if gpu.is_strata_model(cfg, req_model):
                self.send_json(
                    200,
                    {
                        "id": cfg.strata_model,
                        "object": "model",
                        "owned_by": "strata-wol-lazy",
                    },
                )
                return

        if cfg.worker_url:
            health = rt.worker_health_fn(cfg)
            if isinstance(health, dict) and health.get("status") == "ok":
                parsed = urllib.parse.urlsplit(cfg.worker_url)
                if parsed.hostname and parsed.scheme.lower() == "http":
                    self.proxy_local_request(
                        "worker",
                        parsed.hostname,
                        parsed.port or 80,
                        b"",
                        upstream_model="worker",
                        upstream_path=build_upstream_path(parsed.path, self.path),
                    )
                    return

        self._send_error_json(
            503,
            "PC offline (read-only GET does not wake PC).",
            err_type="resource_exhausted",
            code="pc_offline",
        )

    def do_GET(self) -> None:
        path_only = self.path.split("?", 1)[0]
        rt = self.runtime
        cfg = rt.cfg

        if cfg.role == "gateway":
            self._do_gateway_get(path_only)
            return

        if path_only in ("/health", "/arbiter/status"):
            self.send_json(200, rt.health_snapshot())
            return

        if path_only == "/v1/models":
            current_strata_model = rt.strata_model_id_fn(cfg)
            models: list[dict[str, Any]] = [
                {
                    "id": current_strata_model,
                    "object": "model",
                    "owned_by": "strata-lazy",
                }
            ]
            seen = {current_strata_model}
            mode, gaming_active, _ = rt.current_routing_state()
            if not gaming_active and mode not in ("gaming", "cloud"):
                if not rt.lms_up_fn(cfg):
                    rt.ensure_lms_fn(cfg)
                lms_data = gpu.http_get_json(
                    cfg.lms_host, cfg.lms_port, "/v1/models", timeout=2.5
                )
                if lms_data and isinstance(lms_data.get("data"), list):
                    for item in lms_data["data"]:
                        mid = item.get("id")
                        if mid and mid not in seen:
                            seen.add(mid)
                            models.append(item)
            self.send_json(200, {"object": "list", "data": models})
            return

        if path_only.startswith("/v1/models/"):
            req_model = urllib.parse.unquote(path_only[len("/v1/models/") :])
            if gpu.is_strata_model(cfg, req_model):
                self.send_json(
                    200,
                    {
                        "id": rt.strata_model_id_fn(cfg),
                        "object": "model",
                        "owned_by": "strata-lazy",
                    },
                )
                return

        self.proxy_local_request(
            "lmstudio",
            cfg.lms_host,
            cfg.lms_port,
            b"",
            upstream_model="lmstudio",
        )

    def do_POST(self) -> None:
        path_only = self.path.split("?", 1)[0]
        body = self._read_body()
        rt = self.runtime
        cfg = rt.cfg

        if path_only == "/arbiter/mode":
            self._handle_set_mode(body)
            return
        if path_only == "/arbiter/wake":
            self._handle_wake(body)
            return
        if path_only == "/arbiter/sleep":
            self._handle_sleep(body)
            return

        model_name = ""
        if body:
            try:
                parsed = json.loads(body.decode("utf-8"))
                if isinstance(parsed, dict):
                    model_name = str(parsed.get("model", ""))
            except Exception:
                pass

        is_chat_completions = path_only == "/v1/chat/completions"
        is_embed = gpu.is_embed_model(cfg, model_name)
        allow_cloud = is_chat_completions and not is_embed

        with rt.state_lock:
            rt.state.active_requests += 1

        try:
            if cfg.role == "gateway":
                self._do_gateway_post(body, model_name, allow_cloud)
                return

            mode, gaming_active, detected_game = rt.current_routing_state()

            if mode in ("gaming", "cloud") or (mode == "auto" and gaming_active):
                if allow_cloud and (cfg.cloud_fallback_enabled or mode == "cloud"):
                    self._proxy_cloud(body)
                    return
                reason = (
                    f"Gaming mode active ({detected_game}); GPU reserved."
                    if gaming_active
                    else f"Manual mode {mode!r} active; local GPU skipped."
                )
                self._send_error_json(
                    503,
                    reason,
                    err_type="resource_exhausted",
                    code="gpu_unavailable",
                )
                return

            if gpu.is_strata_model(cfg, model_name):
                ok, reason = rt.start_strata_if_needed()
                if ok:
                    with rt.state_lock:
                        rt.state.last_strata_use = rt.clock()
                    upstream_model = model_name or rt.strata_model_id_fn(cfg)
                    self.proxy_local_request(
                        "strata",
                        cfg.strata_host,
                        cfg.strata_port,
                        body,
                        upstream_model=upstream_model,
                    )
                    with rt.state_lock:
                        rt.state.last_strata_use = rt.clock()
                    return

                if (
                    mode == "auto"
                    and allow_cloud
                    and cfg.cloud_fallback_enabled
                    and configured_cloud_backends(cfg)
                ):
                    gpu.log(
                        f"Local Strata unavailable ({reason}); falling back to cloud."
                    )
                    self._proxy_cloud(body)
                    return

                self._send_error_json(
                    503,
                    reason,
                    err_type="resource_exhausted",
                    code="strata_unavailable",
                )
                return

            ok, reason = rt.prepare_lmstudio(model_name)
            if ok:
                upstream_model = model_name or "lmstudio"
                self.proxy_local_request(
                    "lmstudio",
                    cfg.lms_host,
                    cfg.lms_port,
                    body,
                    upstream_model=upstream_model,
                )
                with rt.state_lock:
                    rt.state.last_lms_use = rt.clock()
                return

            if (
                mode == "auto"
                and allow_cloud
                and cfg.cloud_fallback_enabled
                and configured_cloud_backends(cfg)
            ):
                gpu.log(
                    f"Local LM Studio unavailable ({reason}); falling back to cloud."
                )
                self._proxy_cloud(body)
                return

            self._send_error_json(
                503,
                reason,
                err_type="resource_exhausted",
                code="lmstudio_unavailable",
            )
        finally:
            with rt.state_lock:
                rt.state.active_requests = max(0, rt.state.active_requests - 1)

    def _do_gateway_post(
        self,
        body: bytes,
        model_name: str,
        allow_cloud: bool,
    ) -> None:
        rt = self.runtime
        cfg = rt.cfg
        mode, _, _ = rt.current_routing_state()

        if mode in ("gaming", "cloud"):
            if allow_cloud and (cfg.cloud_fallback_enabled or mode == "cloud"):
                self._proxy_cloud(body)
                return
            self._send_error_json(
                503,
                f"Manual mode {mode!r} active; local GPU skipped.",
                err_type="resource_exhausted",
                code="gpu_unavailable",
            )
            return

        ok, reason, worker_health = rt.ensure_pc_awake(wait=True)
        if not ok:
            if (
                mode == "auto"
                and allow_cloud
                and cfg.cloud_fallback_enabled
                and configured_cloud_backends(cfg)
            ):
                gpu.log(f"PC unavailable ({reason}); falling back to cloud.")
                self._proxy_cloud(body)
                return
            self._send_error_json(
                503,
                reason,
                err_type="resource_exhausted",
                code="pc_unavailable",
            )
            return

        if isinstance(worker_health, dict):
            w_state = worker_health.get("state")
            w_gaming = isinstance(w_state, dict) and bool(w_state.get("gaming_active"))
            if (worker_health.get("gpu_busy") or w_gaming) and (
                mode == "auto"
                and allow_cloud
                and cfg.cloud_fallback_enabled
                and configured_cloud_backends(cfg)
            ):
                gpu.log(
                    "PC worker GPU busy "
                    f"({worker_health.get('gpu_busy_reason')}); failing over to cloud."
                )
                self._proxy_cloud(body)
                return

        if not cfg.worker_url:
            self._send_error_json(
                503,
                "ARBITER_WORKER_URL is not configured.",
                err_type="resource_exhausted",
                code="worker_unconfigured",
            )
            return

        parsed = urllib.parse.urlsplit(cfg.worker_url)
        if not parsed.hostname or parsed.scheme.lower() != "http":
            self._send_error_json(
                502,
                f"Invalid ARBITER_WORKER_URL: {cfg.worker_url!r}",
                err_type="bad_gateway",
                code="worker_invalid",
            )
            return

        upstream_path = build_upstream_path(parsed.path, self.path)
        worker_timeout = max(180.0, float(cfg.cloud_timeout_sec) + float(cfg.startup_timeout_sec))
        conn = http.client.HTTPConnection(
            parsed.hostname,
            parsed.port or 80,
            timeout=worker_timeout,
        )
        can_failover = (
            mode == "auto"
            and allow_cloud
            and cfg.cloud_fallback_enabled
            and bool(configured_cloud_backends(cfg))
        )
        try:
            fwd_headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in ("host", "connection", "content-length")
            }
            fwd_headers["Connection"] = "close"
            if body:
                fwd_headers["Content-Length"] = str(len(body))
            conn.request(
                self.command,
                upstream_path,
                body=body if body else None,
                headers=fwd_headers,
            )
            resp = conn.getresponse()
            if resp.status in (502, 503) and can_failover:
                resp.read(512)
                conn.close()
                gpu.log(f"Worker returned HTTP {resp.status}; falling back to cloud.")
                self._proxy_cloud(body)
                return

            w_backend = resp.getheader("X-Arbiter-Backend") or "worker"
            w_model = resp.getheader("X-Arbiter-Model") or (model_name or "worker")
            self._stream_upstream_response(resp, w_backend, w_model)
            rt.touch_pc_use()
        except Exception as exc:
            if can_failover:
                gpu.log(f"Worker proxy error ({exc}); falling back to cloud.")
                self._proxy_cloud(body)
                return
            gpu.log(f"Proxy error to worker {cfg.worker_url}: {exc}")
            try:
                self._send_error_json(
                    502,
                    f"Worker proxy error: {exc}",
                    err_type="bad_gateway",
                )
            except Exception:
                pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _handle_set_mode(self, body: bytes) -> None:
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except Exception:
            self._send_error_json(
                400, "Invalid JSON request body.", err_type="invalid_request_error"
            )
            return
        if not isinstance(payload, dict):
            self._send_error_json(
                400, "Request body must be a JSON object.", err_type="invalid_request_error"
            )
            return
        mode = payload.get("mode")
        ttl_sec = payload.get("ttl_sec")
        try:
            result = self.runtime.set_mode(mode, ttl_sec=ttl_sec)  # type: ignore[arg-type]
        except ValueError as exc:
            self._send_error_json(400, str(exc), err_type="invalid_request_error")
            return
        self.send_json(200, result)

    def _handle_wake(self, body: bytes) -> None:
        rt = self.runtime
        if rt.cfg.role != "gateway":
            self._send_error_json(
                400,
                "/arbiter/wake is only supported on gateway nodes.",
                err_type="invalid_request_error",
                code="wrong_role",
            )
            return
        wait = True
        if body:
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception:
                self._send_error_json(
                    400, "Invalid JSON request body.", err_type="invalid_request_error"
                )
                return
            if not isinstance(payload, dict):
                self._send_error_json(
                    400, "Request body must be a JSON object.", err_type="invalid_request_error"
                )
                return
            if "wait" in payload:
                wait = bool(payload["wait"])

        ok, reason, _ = rt.ensure_pc_awake(wait=wait)
        with rt.state_lock:
            woke_by_arbiter = rt.state.woke_by_arbiter
            wake_in_progress = rt.state.wake_in_progress

        if ok:
            self.send_json(
                200,
                {
                    "status": "awake",
                    "reason": reason,
                    "woke_by_arbiter": woke_by_arbiter,
                    "wake_in_progress": wake_in_progress,
                },
            )
            return
        if reason == "wol_sent":
            self.send_json(
                202,
                {
                    "status": "waking",
                    "reason": reason,
                    "woke_by_arbiter": woke_by_arbiter,
                    "wake_in_progress": wake_in_progress,
                },
            )
            return
        self._send_error_json(
            503,
            reason,
            err_type="resource_exhausted",
            code="pc_wake_failed",
        )

    def _handle_sleep(self, body: bytes) -> None:
        min_user_idle_sec: int | None = None
        if body:
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception:
                self._send_error_json(
                    400, "Invalid JSON request body.", err_type="invalid_request_error"
                )
                return
            if not isinstance(payload, dict):
                self._send_error_json(
                    400, "Request body must be a JSON object.", err_type="invalid_request_error"
                )
                return
            if "min_user_idle_sec" in payload and payload["min_user_idle_sec"] is not None:
                raw_idle = payload["min_user_idle_sec"]
                if isinstance(raw_idle, bool) or not isinstance(raw_idle, int):
                    self._send_error_json(
                        400,
                        "min_user_idle_sec must be an integer.",
                        err_type="invalid_request_error",
                    )
                    return
                min_user_idle_sec = raw_idle

        status, resp_payload = self.runtime.handle_sleep_request(
            self.headers.get("Authorization", ""),
            min_user_idle_sec=min_user_idle_sec,
        )
        self.send_json(status, resp_payload)

    def _proxy_cloud(self, body: bytes) -> None:
        cfg = self.runtime.cfg
        backends = configured_cloud_backends(cfg)
        if not backends:
            self._send_error_json(
                503,
                "No cloud fallback backends configured with API keys.",
                err_type="resource_exhausted",
                code="cloud_unavailable",
            )
            return
        try:
            backend, conn, resp = open_cloud_stream(
                cfg, backends, self.path, body, self.headers
            )
        except CloudFallbackError as exc:
            gpu.log(f"All cloud fallback backends failed: {exc}")
            self._send_error_json(
                502,
                f"Cloud fallback failed: {exc}",
                err_type="bad_gateway",
                code="cloud_fallback_failed",
            )
            return

        gpu.log(
            f"Routed {self.command} {self.path} -> "
            f"{backend.name} ({backend.model}) [{resp.status}]"
        )
        try:
            self._stream_upstream_response(resp, backend.name, backend.model)
        except Exception as exc:
            gpu.log(f"Cloud stream error ({backend.name}): {exc}")
        finally:
            conn.close()

    def proxy_local_request(
        self,
        backend_name: str,
        target_host: str,
        target_port: int,
        body: bytes,
        *,
        upstream_model: str,
        upstream_path: str | None = None,
    ) -> None:
        """Proxy a request to a local HTTP backend (Strata, LM Studio, or worker)."""
        rt = self.runtime
        cfg = rt.cfg
        conn = http.client.HTTPConnection(target_host, target_port, timeout=600)
        try:
            fwd_headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in ("host", "connection", "content-length")
            }
            if backend_name == "strata":
                strata_key = rt.strata_key_fn(cfg)
                if strata_key:
                    fwd_headers = {
                        k: v
                        for k, v in fwd_headers.items()
                        if k.lower() != "authorization"
                    }
                    fwd_headers["Authorization"] = f"Bearer {strata_key}"
            if body:
                fwd_headers["Content-Length"] = str(len(body))
            conn.request(
                self.command,
                self.path if upstream_path is None else upstream_path,
                body=body if body else None,
                headers=fwd_headers,
            )
            resp = conn.getresponse()
            self._stream_upstream_response(resp, backend_name, upstream_model)
        except Exception as exc:
            gpu.log(f"Proxy error to {target_host}:{target_port}: {exc}")
            try:
                self._send_error_json(
                    502,
                    f"Upstream {target_host}:{target_port} error: {exc}",
                    err_type="bad_gateway",
                )
            except Exception:
                pass
        finally:
            conn.close()

    def _stream_upstream_response(
        self,
        resp: http.client.HTTPResponse,
        backend_name: str,
        upstream_model: str,
    ) -> None:
        self.send_response(resp.status, resp.reason)
        is_chunked = False
        for k, v in resp.getheaders():
            kl = k.lower()
            if kl == "transfer-encoding" and "chunked" in v.lower():
                is_chunked = True
            if kl in _HOP_BY_HOP_RESPONSE_HEADERS or kl in (
                "x-arbiter-backend",
                "x-arbiter-model",
            ):
                continue
            self.send_header(k, v)
        self.send_header("X-Arbiter-Backend", backend_name)
        self.send_header("X-Arbiter-Model", upstream_model)
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()

        while True:
            chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
            if not chunk:
                break
            if is_chunked:
                self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
            else:
                self.wfile.write(chunk)
            self.wfile.flush()

        if is_chunked:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()


class ArbiterHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server configured for clean socket reuse."""

    daemon_threads = True
    allow_reuse_address = True


def create_server(
    runtime: ArbiterRuntime,
    host: str | None = None,
    port: int | None = None,
) -> ArbiterHTTPServer:
    """Create a ThreadingHTTPServer bound to the given ArbiterRuntime."""

    class _BoundHandler(ArbiterHandler):
        pass

    _BoundHandler.runtime = runtime
    bind_host = runtime.cfg.bind_host if host is None else host
    bind_port = runtime.cfg.bind_port if port is None else port
    return ArbiterHTTPServer((bind_host, bind_port), _BoundHandler)


def create_servers(
    runtime: ArbiterRuntime,
    hosts: Sequence[str] | None = None,
    port: int | None = None,
) -> list[ArbiterHTTPServer]:
    """Create one ThreadingHTTPServer per configured bind host (deduplicated)."""
    target_hosts = list(dict.fromkeys(runtime.cfg.bind_hosts if hosts is None else hosts))
    if not target_hosts:
        target_hosts = [runtime.cfg.bind_host]
    bind_port = runtime.cfg.bind_port if port is None else port
    servers: list[ArbiterHTTPServer] = []
    try:
        for host in target_hosts:
            servers.append(create_server(runtime, host=host, port=bind_port))
    except Exception:
        for srv in servers:
            try:
                srv.server_close()
            except Exception:
                pass
        raise
    return servers
