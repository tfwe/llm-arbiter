"""HTTP server, GPU-aware state machine, background loops, and proxy routing."""

from __future__ import annotations

import http.client
import json
import math
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import gpu
from .cloud import CloudFallbackError, configured_cloud_backends, open_cloud_stream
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
    clock: Callable[[], float] = time.time
    sleeper: Callable[[float], None] = time.sleep

    def _refresh_mode_locked(self, now: float | None = None) -> None:
        current = self.clock() if now is None else now
        if (
            self.state.mode != "auto"
            and self.state.mode_expires_at is not None
            and current >= self.state.mode_expires_at
        ):
            gpu.log(f"Mode '{self.state.mode}' TTL expired; reverting to 'auto'.")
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
        """Validate and set arbiter mode, evicting local backends on gaming/cloud."""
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
                        f"for LM Studio model '{model_name}'; evicting Strata."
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
        """Start daemon Game Guard and idle reaper threads."""
        threading.Thread(target=self.game_guard_loop, daemon=True).start()
        threading.Thread(target=self.idle_reaper_loop, daemon=True).start()

    def stop(self) -> None:
        """Signal background loops to exit."""
        self.stop_event.set()


class ArbiterHandler(BaseHTTPRequestHandler):
    """OpenAI-compatible HTTP proxy handler with GPU-aware cloud failover."""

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

    def do_GET(self) -> None:
        path_only = self.path.split("?", 1)[0]
        rt = self.runtime
        cfg = rt.cfg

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
            mode, gaming_active, detected_game = rt.current_routing_state()

            if mode in ("gaming", "cloud") or (mode == "auto" and gaming_active):
                if allow_cloud and (cfg.cloud_fallback_enabled or mode == "cloud"):
                    self._proxy_cloud(body)
                    return
                reason = (
                    f"Gaming mode active ({detected_game}); GPU reserved."
                    if gaming_active
                    else f"Manual mode '{mode}' active; local GPU skipped."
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
            result = self.runtime.set_mode(mode, ttl_sec=ttl_sec)
        except ValueError as exc:
            self._send_error_json(400, str(exc), err_type="invalid_request_error")
            return
        self.send_json(200, result)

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
    ) -> None:
        """Proxy a request to a local HTTP backend (Strata or LM Studio)."""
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
                self.path,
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

