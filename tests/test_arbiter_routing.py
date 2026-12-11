"""Offline tests for local routing, mode switching, Game Guard, /health, and Tier-1 hygiene."""

from __future__ import annotations

import http.client
import json
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from llm_arbiter import gpu
from llm_arbiter.config import ArbiterConfig
from llm_arbiter.server import ArbiterRuntime, create_server


class MockBackendServer:
    """Ephemeral local HTTP server recording incoming requests for offline tests."""

    def __init__(self, handler_fn: Any) -> None:
        self.requests: list[dict[str, Any]] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parent.requests.append(
                    {
                        "method": "GET",
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "body": b"",
                    }
                )
                handler_fn(self, "GET", self.path, dict(self.headers.items()), b"")

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(length) if length > 0 else b""
                parent.requests.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "body": body,
                    }
                )
                handler_fn(self, "POST", self.path, dict(self.headers.items()), body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _http_request(
    port: int,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        req_headers = dict(headers or {})
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
            req_headers["Content-Length"] = str(len(body))
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw
    finally:
        conn.close()


def test_config_from_env_defaults_and_overrides() -> None:
    cfg = ArbiterConfig.from_env({})
    assert cfg.bind_host == "127.0.0.1"
    assert cfg.bind_port == 8081
    assert cfg.strata_ps1 == ""
    assert cfg.strata_preset_json == ""
    assert cfg.hopscotch_api_key == ""
    assert cfg.openrouter_api_key == ""
    assert cfg.hopscotch_user_agent == "curl/8.7.1"
    assert cfg.cloud_fallback_order == ("hopscotch", "openrouter")
    assert len(cfg.game_processes) == 12
    assert "valorant-win64-shipping.exe" in cfg.game_processes

    override = ArbiterConfig.from_env(
        {
            "ARBITER_BIND_HOST": "127.0.0.1",
            "ARBITER_BIND_PORT": "9090",
            "CLOUD_FALLBACK_ENABLED": "0",
            "CLOUD_FALLBACK_ORDER": "openrouter,hopscotch",
            "MIN_VRAM_MB": "14000",
        }
    )
    assert override.bind_port == 9090
    assert override.cloud_fallback_enabled is False
    assert override.cloud_fallback_order == ("openrouter", "hopscotch")
    assert override.min_vram_mb == 14000


def test_gpu_probes_and_stop_strata_no_warnings() -> None:
    cfg = ArbiterConfig.from_env({})

    def fake_runner(cmd: Any, timeout: float = 15) -> subprocess.CompletedProcess[str]:
        if "--query-gpu=memory.free" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="18432\n", stderr="")
        if "FreePhysicalMemory" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="33554432\n", stderr="")
        if "/FO" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='"explorer.exe","100","Console","1","50,000 K"\n'
                '"VALORANT-Win64-Shipping.exe","200","Console","1","1,000 K"\n',
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    assert gpu.get_free_vram_mb(cfg, runner=fake_runner) == 18432
    assert gpu.get_free_ram_mb(cfg, runner=fake_runner) == 32768
    assert gpu.detect_running_game(cfg, runner=fake_runner) == "valorant-win64-shipping.exe"
    assert gpu.is_strata_model(cfg, "qwen4-35b-a3b-gsq-rco-iq3_xxs") is True
    assert gpu.is_embed_model(cfg, "nomic-embed-text-v1.5") is True
    assert gpu.is_embed_model(cfg, "qwen4-35b") is False

    calls: list[list[str]] = []

    def stop_runner(cmd: Any, timeout: float = 15) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    gpu.stop_strata(
        cfg,
        runner=stop_runner,
        getter=lambda h, p, path, t: None,
        sleeper=lambda _: None,
    )
    assert len(calls) == 3
    assert "strata_control" in calls[0][-1]


def test_local_strata_routing_sse_and_auth_swap() -> None:
    def strata_handler(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        assert method == "POST"
        assert path == "/v1/chat/completions"
        assert headers.get("Authorization") == "Bearer strata-secret"
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        for line in (b"data: {\"delta\":\"hi\"}\n\n", b"data: [DONE]\n\n"):
            handler.wfile.write(f"{len(line):x}\r\n".encode("ascii") + line + b"\r\n")
            handler.wfile.flush()
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()

    strata = MockBackendServer(strata_handler)
    try:
        cfg = ArbiterConfig.from_env(
            {
                "STRATA_HOST": "127.0.0.1",
                "STRATA_PORT": str(strata.port),
                "STRATA_API_KEY": "strata-secret",
            }
        )
        rt = ArbiterRuntime(
            cfg=cfg,
            strata_up_fn=lambda _: True,
            lms_up_fn=lambda _: False,
            free_vram_fn=lambda _: 20000,
            free_ram_fn=lambda _: 32000,
        )
        srv = create_server(rt, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            status, headers, raw = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b-a3b-gsq-rco-iq3_xxs", "stream": True},
                headers={"Authorization": "Bearer caller-token"},
            )
            assert status == 200
            assert headers.get("x-arbiter-backend") == "strata"
            assert headers.get("x-arbiter-model") == "qwen4-35b-a3b-gsq-rco-iq3_xxs"
            assert headers.get("connection") == "close"
            assert b"data: [DONE]" in raw
            assert len(strata.requests) == 1
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        strata.close()


def test_gaming_active_skips_strata_and_routes_to_hopscotch() -> None:
    strata = MockBackendServer(lambda h, *_: h.send_error(500))

    def hopscotch_handler(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        parsed = json.loads(body.decode("utf-8"))
        assert parsed["model"] == "relace/glm-5.3-flash"
        assert headers.get("Authorization") == "Bearer hop-key"
        assert headers.get("User-Agent") == "curl/8.7.1"
        payload = json.dumps({"id": "chatcmpl-hop", "model": parsed["model"]}).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    hopscotch = MockBackendServer(hopscotch_handler)
    try:
        cfg = ArbiterConfig.from_env(
            {
                "STRATA_HOST": "127.0.0.1",
                "STRATA_PORT": str(strata.port),
                "HOPSCOTCH_BASE_URL": hopscotch.base_url,
                "HOPSCOTCH_API_KEY": "hop-key",
            }
        )
        rt = ArbiterRuntime(
            cfg=cfg,
            strata_up_fn=lambda _: True,
            lms_up_fn=lambda _: False,
            free_vram_fn=lambda _: 4000,
            free_ram_fn=lambda _: 16000,
        )
        rt.state.gaming_active = True
        rt.state.detected_game = "valorant-win64-shipping.exe"

        srv = create_server(rt, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            status, headers, raw = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b-a3b-gsq-rco-iq3_xxs", "messages": []},
                headers={"User-Agent": "python-httpx/0.27", "Authorization": "Bearer caller"},
            )
            assert status == 200
            assert headers.get("x-arbiter-backend") == "hopscotch"
            assert headers.get("x-arbiter-model") == "relace/glm-5.3-flash"
            assert json.loads(raw.decode("utf-8"))["id"] == "chatcmpl-hop"
            assert len(strata.requests) == 0
            assert len(hopscotch.requests) == 1
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        strata.close()
        hopscotch.close()


def test_mode_local_never_calls_cloud_when_gaming() -> None:
    hopscotch = MockBackendServer(lambda h, *_: h.send_error(500))
    try:
        cfg = ArbiterConfig.from_env(
            {
                "HOPSCOTCH_BASE_URL": hopscotch.base_url,
                "HOPSCOTCH_API_KEY": "hop-key",
            }
        )
        rt = ArbiterRuntime(
            cfg=cfg,
            strata_up_fn=lambda _: False,
            lms_up_fn=lambda _: False,
            free_vram_fn=lambda _: 20000,
            free_ram_fn=lambda _: 32000,
        )
        rt.set_mode("local")
        rt.state.gaming_active = True
        rt.state.detected_game = "cs2.exe"

        srv = create_server(rt, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            status, _, raw = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b", "messages": []},
            )
            assert status == 503
            assert "cs2.exe" in json.loads(raw.decode("utf-8"))["error"]["message"]
            assert len(hopscotch.requests) == 0
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        hopscotch.close()


def test_post_arbiter_mode_eviction_validation_and_ttl_expiry() -> None:
    now = [1000.0]
    evictions: list[str] = []

    cfg = ArbiterConfig.from_env({"HOPSCOTCH_API_KEY": "hop-key"})
    rt = ArbiterRuntime(
        cfg=cfg,
        strata_up_fn=lambda _: True,
        lms_up_fn=lambda _: True,
        free_vram_fn=lambda _: 20000,
        free_ram_fn=lambda _: 32000,
        stop_strata_fn=lambda _: evictions.append("strata"),
        unload_lms_fn=lambda _: evictions.append("lms"),
        clock=lambda: now[0],
    )
    srv = create_server(rt, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        bad_status, _, _ = _http_request(
            port, "POST", "/arbiter/mode", payload={"mode": "bogus"}
        )
        assert bad_status == 400

        bad_ttl, _, _ = _http_request(
            port, "POST", "/arbiter/mode", payload={"mode": "gaming", "ttl_sec": -5}
        )
        assert bad_ttl == 400

        ok_status, _, ok_raw = _http_request(
            port, "POST", "/arbiter/mode", payload={"mode": "gaming", "ttl_sec": 60}
        )
        assert ok_status == 200
        ok_data = json.loads(ok_raw.decode("utf-8"))
        assert ok_data["mode"] == "gaming"
        assert ok_data["mode_expires_at"] == 1060.0
        assert ok_data["gpu_busy"] is True
        assert ok_data["gpu_busy_reason"] == "manual:gaming"
        assert ok_data["preferred_backend"] == "hopscotch"
        assert evictions == ["strata", "lms"]

        now[0] = 1061.0
        h_status, _, h_raw = _http_request(port, "GET", "/health")
        assert h_status == 200
        h_data = json.loads(h_raw.decode("utf-8"))
        assert h_data["mode"] == "auto"
        assert h_data["mode_expires_at"] is None
        assert h_data["gpu_busy"] is False
        assert h_data["preferred_backend"] == "strata"
    finally:
        srv.shutdown()
        srv.server_close()


def test_embed_models_and_non_chat_paths_never_failover_to_cloud() -> None:
    hopscotch = MockBackendServer(lambda h, *_: h.send_error(500))
    try:
        cfg = ArbiterConfig.from_env(
            {
                "HOPSCOTCH_BASE_URL": hopscotch.base_url,
                "HOPSCOTCH_API_KEY": "hop-key",
            }
        )
        rt = ArbiterRuntime(
            cfg=cfg,
            strata_up_fn=lambda _: False,
            lms_up_fn=lambda _: False,
            ensure_lms_fn=lambda _: False,
            free_vram_fn=lambda _: 20000,
            free_ram_fn=lambda _: 32000,
        )
        rt.state.gaming_active = True
        rt.state.detected_game = "cs2.exe"

        srv = create_server(rt, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            st1, _, _ = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "nomic-embed-text", "messages": []},
            )
            assert st1 == 503

            st2, _, _ = _http_request(
                port,
                "POST",
                "/v1/embeddings",
                payload={"model": "nomic-embed-text", "input": "hello"},
            )
            assert st2 == 503

            st3, _, _ = _http_request(
                port,
                "POST",
                "/v1/completions",
                payload={"model": "qwen4-35b", "prompt": "hi"},
            )
            assert st3 == 503
            assert len(hopscotch.requests) == 0
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        hopscotch.close()


def test_health_and_status_backward_compatible_and_new_fields() -> None:
    cfg = ArbiterConfig.from_env(
        {
            "HOPSCOTCH_API_KEY": "hop-key",
            "OPENROUTER_API_KEY": "or-key",
            "MIN_VRAM_MB": "12000",
        }
    )
    rt = ArbiterRuntime(
        cfg=cfg,
        strata_up_fn=lambda _: False,
        lms_up_fn=lambda _: True,
        free_vram_fn=lambda _: 4120,
        free_ram_fn=lambda _: 24000,
    )
    srv = create_server(rt, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for path in ("/health", "/arbiter/status"):
            status, _, raw = _http_request(port, "GET", path)
            assert status == 200
            data = json.loads(raw.decode("utf-8"))
            for key in (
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
            ):
                assert key in data
            assert data["gpu_busy"] is True
            assert data["gpu_busy_reason"] == "vram_low:4120MB<12000MB"
            assert data["cloud_backends"] == ["hopscotch", "openrouter"]
            assert data["preferred_backend"] == "hopscotch"
            assert set(data["state"].keys()) == {
                "active_backend",
                "active_requests",
                "last_strata_use",
                "last_lms_use",
                "gaming_active",
                "detected_game",
            }
    finally:
        srv.shutdown()
        srv.server_close()


def test_tier1_hygiene_no_secrets_or_personal_identifiers() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    patterns = [
        re.compile("100" + r"\.[0-9]+\.[0-9]+\.[0-9]+"),
        re.compile("sk-" + "or-"),
        re.compile("ub_" + "live_"),
        re.compile(r"Users[/\\]+" + "Car" + "lo", re.IGNORECASE),
    ]
    ignored_dirs = {".git", "__pycache__", ".pytest_cache", ".ruff_cache", "result"}
    targets: list[Path] = []
    for sub in ("src", "scripts", "tests"):
        sub_path = repo_root / sub
        if sub_path.exists():
            for p in sub_path.rglob("*"):
                if p.is_file() and not any(part in ignored_dirs for part in p.parts):
                    targets.append(p)
    for top in ("flake.nix", "README.md", "pyproject.toml"):
        top_path = repo_root / top
        if top_path.exists():
            targets.append(top_path)

    hits: list[str] = []
    for path in targets:
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for pat in patterns:
                if pat.search(line):
                    hits.append(f"{path.relative_to(repo_root)}:{lineno}")
    assert hits == [], f"Tier-1 leak matches found: {hits}"
    assert time.monotonic() >= 0

