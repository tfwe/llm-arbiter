"""Offline tests for cloud failover chain, URL path joining, and CLI mode control."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler
from typing import Any

import pytest
from test_arbiter_routing import MockBackendServer, _http_request

from llm_arbiter.cli import mode_main
from llm_arbiter.cloud import (
    build_upstream_path,
    configured_cloud_backends,
    rewrite_model_in_body,
)
from llm_arbiter.config import ArbiterConfig
from llm_arbiter.server import ArbiterRuntime, create_server


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.parametrize("retry_status", [402, 429, 500, 502, 503, 504])
def test_hopscotch_retryable_statuses_failover_to_openrouter(retry_status: int) -> None:
    def hopscotch_fail(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        raw = json.dumps({"error": "rate_limited"}).encode("utf-8")
        handler.send_response(retry_status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    def openrouter_ok(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        assert method == "POST"
        assert path == "/v1/chat/completions"
        assert headers.get("Authorization") == "Bearer or-secret"
        parsed = json.loads(body.decode("utf-8"))
        assert parsed["model"] == "deepseek/deepseek-v4.1-flash"
        raw = json.dumps({"id": "or-ok", "model": parsed["model"]}).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    hopscotch = MockBackendServer(hopscotch_fail)
    openrouter = MockBackendServer(openrouter_ok)
    try:
        cfg = ArbiterConfig.from_env(
            {
                "HOPSCOTCH_BASE_URL": hopscotch.base_url,
                "HOPSCOTCH_API_KEY": "hop-secret",
                "OPENROUTER_BASE_URL": openrouter.base_url,
                "OPENROUTER_API_KEY": "or-secret",
            }
        )
        rt = ArbiterRuntime(cfg=cfg, strata_up_fn=lambda _: False, lms_up_fn=lambda _: False)
        rt.set_mode("cloud")

        srv = create_server(rt, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            status, headers, raw = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert status == 200
            assert headers.get("x-arbiter-backend") == "openrouter"
            assert headers.get("x-arbiter-model") == "deepseek/deepseek-v4.1-flash"
            assert json.loads(raw.decode("utf-8"))["id"] == "or-ok"
            assert len(hopscotch.requests) == 1
            assert len(openrouter.requests) == 1
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        hopscotch.close()
        openrouter.close()


def test_hopscotch_transport_error_failover_to_openrouter() -> None:
    dead_port = _unused_port()

    def openrouter_ok(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        raw = json.dumps({"id": "or-after-conn-err"}).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    openrouter = MockBackendServer(openrouter_ok)
    try:
        cfg = ArbiterConfig.from_env(
            {
                "HOPSCOTCH_BASE_URL": f"http://127.0.0.1:{dead_port}/v1",
                "HOPSCOTCH_API_KEY": "hop-secret",
                "OPENROUTER_BASE_URL": openrouter.base_url,
                "OPENROUTER_API_KEY": "or-secret",
            }
        )
        rt = ArbiterRuntime(cfg=cfg, strata_up_fn=lambda _: False, lms_up_fn=lambda _: False)
        rt.state.gaming_active = True
        rt.state.detected_game = "r5apex.exe"

        srv = create_server(rt, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            status, headers, raw = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b", "messages": []},
            )
            assert status == 200
            assert headers.get("x-arbiter-backend") == "openrouter"
            assert json.loads(raw.decode("utf-8"))["id"] == "or-after-conn-err"
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        openrouter.close()


def test_auto_mode_strata_failure_falls_back_to_cloud_and_respects_disabled() -> None:
    def hopscotch_ok(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        raw = json.dumps({"id": "hop-fallback"}).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    hopscotch = MockBackendServer(hopscotch_ok)
    try:
        # 1) Enabled fallback: low VRAM causes Strata start to fail -> routes to Hopscotch
        cfg_enabled = ArbiterConfig.from_env(
            {
                "CLOUD_FALLBACK_ENABLED": "1",
                "HOPSCOTCH_BASE_URL": hopscotch.base_url,
                "HOPSCOTCH_API_KEY": "hop-secret",
                "MIN_VRAM_MB": "12000",
            }
        )
        rt_enabled = ArbiterRuntime(
            cfg=cfg_enabled,
            strata_up_fn=lambda _: False,
            strata_health_fn=lambda _: None,
            lms_up_fn=lambda _: False,
            free_vram_fn=lambda _: 2000,
            free_ram_fn=lambda _: 32000,
            unload_lms_fn=lambda _: None,
        )
        srv = create_server(rt_enabled, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            status, headers, raw = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b", "messages": []},
            )
            assert status == 200
            assert headers.get("x-arbiter-backend") == "hopscotch"
            assert json.loads(raw.decode("utf-8"))["id"] == "hop-fallback"
        finally:
            srv.shutdown()
            srv.server_close()

        # 2) Disabled fallback: returns 503 and does not touch Hopscotch
        before_count = len(hopscotch.requests)
        cfg_disabled = ArbiterConfig.from_env(
            {
                "CLOUD_FALLBACK_ENABLED": "0",
                "HOPSCOTCH_BASE_URL": hopscotch.base_url,
                "HOPSCOTCH_API_KEY": "hop-secret",
                "MIN_VRAM_MB": "12000",
            }
        )
        rt_disabled = ArbiterRuntime(
            cfg=cfg_disabled,
            strata_up_fn=lambda _: False,
            strata_health_fn=lambda _: None,
            lms_up_fn=lambda _: False,
            free_vram_fn=lambda _: 2000,
            free_ram_fn=lambda _: 32000,
            unload_lms_fn=lambda _: None,
        )
        srv2 = create_server(rt_disabled, host="127.0.0.1", port=0)
        port2 = srv2.server_address[1]
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        try:
            status2, _, _ = _http_request(
                port2,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b", "messages": []},
            )
            assert status2 == 503
            assert len(hopscotch.requests) == before_count
        finally:
            srv2.shutdown()
            srv2.server_close()
    finally:
        hopscotch.close()


def test_all_cloud_backends_fail_returns_502() -> None:
    def fail_503(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        raw = json.dumps({"error": "unavailable"}).encode("utf-8")
        handler.send_response(503)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    hopscotch = MockBackendServer(fail_503)
    openrouter = MockBackendServer(fail_503)
    try:
        cfg = ArbiterConfig.from_env(
            {
                "HOPSCOTCH_BASE_URL": hopscotch.base_url,
                "HOPSCOTCH_API_KEY": "hop-secret",
                "OPENROUTER_BASE_URL": openrouter.base_url,
                "OPENROUTER_API_KEY": "or-secret",
            }
        )
        rt = ArbiterRuntime(cfg=cfg, strata_up_fn=lambda _: False, lms_up_fn=lambda _: False)
        rt.set_mode("cloud")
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
            assert status == 502
            data = json.loads(raw.decode("utf-8"))
            assert data["error"]["code"] == "cloud_fallback_failed"
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        hopscotch.close()
        openrouter.close()


def test_cloud_order_rewrite_and_path_joining() -> None:
    cfg = ArbiterConfig.from_env(
        {
            "CLOUD_FALLBACK_ORDER": "openrouter,hopscotch,openrouter",
            "HOPSCOTCH_API_KEY": "",
            "OPENROUTER_API_KEY": "or-key",
        }
    )
    backends = configured_cloud_backends(cfg)
    assert [b.name for b in backends] == ["openrouter"]

    assert build_upstream_path("/v1", "/v1/chat/completions") == "/v1/chat/completions"
    assert build_upstream_path("/api/v1", "/v1/chat/completions") == "/api/v1/chat/completions"
    assert build_upstream_path("/v1", "/v1/chat/completions?foo=1") == "/v1/chat/completions?foo=1"

    rewritten = rewrite_model_in_body(
        json.dumps({"model": "qwen4-35b", "temperature": 0.2}).encode("utf-8"),
        "relace/glm-5.3-flash",
    )
    assert json.loads(rewritten.decode("utf-8")) == {
        "model": "relace/glm-5.3-flash",
        "temperature": 0.2,
    }


def test_cli_mode_main_status_and_set(capsys: Any) -> None:
    cfg = ArbiterConfig.from_env({"HOPSCOTCH_API_KEY": "hop-key"})
    rt = ArbiterRuntime(
        cfg=cfg,
        strata_up_fn=lambda _: False,
        lms_up_fn=lambda _: False,
        free_vram_fn=lambda _: 20000,
        free_ram_fn=lambda _: 32000,
    )
    srv = create_server(rt, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        capsys.readouterr()
        rc1 = mode_main(["--url", base_url, "cloud", "--ttl", "45"])
        assert rc1 == 0
        lines1 = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("{")]
        out1 = json.loads(lines1[-1])
        assert out1["mode"] == "cloud"

        rc2 = mode_main(["--url", base_url, "status"])
        assert rc2 == 0
        lines2 = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("{")]
        out2 = json.loads(lines2[-1])
        assert out2["mode"] == "cloud"
        assert out2["gpu_busy"] is True
    finally:
        srv.shutdown()
        srv.server_close()

