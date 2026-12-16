"""Offline tests for Pi gateway role, Wake-on-LAN, sleep-only-if-woken, and multi-bind."""

from __future__ import annotations

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import pytest
from test_arbiter_routing import MockBackendServer, _http_request

from llm_arbiter import wol
from llm_arbiter.config import ArbiterConfig
from llm_arbiter.server import ArbiterRuntime, create_server, create_servers


def test_normalize_mac_and_magic_packet(monkeypatch: pytest.MonkeyPatch) -> None:
    assert wol.normalize_mac("aa:bb:cc:dd:ee:ff") == bytes.fromhex("aabbccddeeff")
    assert wol.normalize_mac("AA-BB-CC-DD-EE-FF") == bytes.fromhex("aabbccddeeff")
    assert wol.normalize_mac("AABBCCDDEEFF") == bytes.fromhex("aabbccddeeff")
    with pytest.raises(ValueError):
        wol.normalize_mac("not-a-mac")

    sent: list[tuple[bytes, tuple[str, int]]] = []

    class FakeSock:
        def __enter__(self) -> FakeSock:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def setsockopt(self, *args: object) -> None:
            return None

        def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
            sent.append((data, addr))
            return len(data)

    monkeypatch.setattr(wol.socket, "socket", lambda *a, **kw: FakeSock())
    wol.send_magic_packet("11:22:33:44:55:66", "192.0.2.255", 9)
    expected_pkt = b"\xff" * 6 + bytes.fromhex("112233445566") * 16
    assert sent[0] == (expected_pkt, ("192.0.2.255", 9))
    assert sent[1] == (expected_pkt, ("255.255.255.255", 9))


def test_parse_quser_idle_seconds() -> None:
    assert (
        wol.parse_quser_idle_seconds(
            " USERNAME              SESSIONNAME        ID  STATE   IDLE TIME  LOGON TIME\n"
            ">user1                 console             1  Active      none   2026-12-15 8:00 AM\n"
        )
        == 0
    )
    assert (
        wol.parse_quser_idle_seconds(
            " USERNAME              SESSIONNAME        ID  STATE   IDLE TIME  LOGON TIME\n"
            ">user1                 console             1  Active         .   2026-12-15 8:00 AM\n"
        )
        == 0
    )
    assert (
        wol.parse_quser_idle_seconds(
            " USERNAME              SESSIONNAME        ID  STATE   IDLE TIME  LOGON TIME\n"
            ">user1                 console             1  Active         5   2026-12-15 8:00 AM\n"
        )
        == 300
    )
    assert (
        wol.parse_quser_idle_seconds(
            " USERNAME              SESSIONNAME        ID  STATE   IDLE TIME  LOGON TIME\n"
            ">user1                 console             1  Active      1:15   2026-12-15 8:00 AM\n"
        )
        == 4500
    )
    assert (
        wol.parse_quser_idle_seconds(
            " USERNAME              SESSIONNAME        ID  STATE   IDLE TIME  LOGON TIME\n"
            ">user1                 console             1  Active    2+03:10  2026-12-15 8:00 AM\n"
        )
        == ((2 * 24 + 3) * 60 + 10) * 60
    )
    assert (
        wol.parse_quser_idle_seconds(
            " USERNAME              SESSIONNAME        ID  STATE   IDLE TIME  LOGON TIME\n"
            " user1                                     1  Disc        1:00   2026-12-15 8:00 AM\n"
        )
        is None
    )
    assert (
        wol.parse_quser_idle_seconds(
            " USERNAME              SESSIONNAME        ID  STATE   IDLE TIME  LOGON TIME\n"
            ">user1                 console             1  Active      ???    2026-12-15 8:00 AM\n"
        )
        == 0
    )

    cfg = ArbiterConfig.from_env({})
    assert wol.get_windows_user_idle_sec(cfg, runner=lambda *_: None) == 0
    assert (
        wol.get_windows_user_idle_sec(
            cfg,
            runner=lambda cmd, _t: subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="No User exists for *"
            ),
        )
        is None
    )


def test_gateway_readonly_gets_never_wake_pc() -> None:
    wol_calls: list[tuple[str, str, int]] = []
    cfg = ArbiterConfig.from_env(
        {
            "ARBITER_ROLE": "gateway",
            "ARBITER_WOL_ENABLED": "true",
            "ARBITER_WOL_MAC": "11:22:33:44:55:66",
            "HOPSCOTCH_API_KEY": "hop-key",
        }
    )
    rt = ArbiterRuntime(
        cfg=cfg,
        worker_health_fn=lambda _: None,
        wol_send_fn=lambda m, b, p: wol_calls.append((m, b, p)),
    )
    srv = create_server(rt, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for path in ("/health", "/arbiter/status", "/v1/models", "/v1/models/qwen4-35b"):
            st, _, raw = _http_request(port, "GET", path)
            assert st == 200
            data = json.loads(raw.decode("utf-8"))
            if path in ("/health", "/arbiter/status"):
                assert data["role"] == "gateway"
                assert data["pc_reachable"] is False
                assert data["woke_by_arbiter"] is False
        st_mode, _, _ = _http_request(port, "POST", "/arbiter/mode", payload={"mode": "cloud"})
        assert st_mode == 200
        assert wol_calls == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_gateway_awake_pc_routes_without_wol_or_woke_flag() -> None:
    def worker_handler(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        if method == "GET" and path == "/health":
            raw = json.dumps(
                {"status": "ok", "gpu_busy": False, "state": {"gaming_active": False}}
            ).encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(raw)))
            handler.end_headers()
            handler.wfile.write(raw)
            return
        raw = json.dumps({"id": "worker-ok"}).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("X-Arbiter-Backend", "strata")
        handler.send_header("X-Arbiter-Model", "qwen4-35b")
        handler.end_headers()
        handler.wfile.write(raw)

    worker = MockBackendServer(worker_handler)
    wol_calls: list[str] = []
    try:
        cfg = ArbiterConfig.from_env(
            {
                "ARBITER_ROLE": "gateway",
                "ARBITER_WORKER_URL": f"http://127.0.0.1:{worker.port}",
                "ARBITER_WOL_ENABLED": "true",
                "ARBITER_WOL_MAC": "11:22:33:44:55:66",
            }
        )
        rt = ArbiterRuntime(
            cfg=cfg,
            wol_send_fn=lambda m, b, p: wol_calls.append(m),
        )
        srv = create_server(rt, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            st, hdrs, raw = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert st == 200
            assert hdrs.get("x-arbiter-backend") == "strata"
            assert hdrs.get("x-arbiter-model") == "qwen4-35b"
            assert json.loads(raw.decode("utf-8"))["id"] == "worker-ok"
            assert wol_calls == []
            assert rt.state.woke_by_arbiter is False
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        worker.close()


def test_gateway_wakes_asleep_pc_single_flight_and_routes() -> None:
    pc_awake = False

    def worker_handler(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        raw = json.dumps({"id": "woken-chat"}).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("X-Arbiter-Backend", "strata")
        handler.send_header("X-Arbiter-Model", "qwen4-35b")
        handler.end_headers()
        handler.wfile.write(raw)

    worker = MockBackendServer(worker_handler)
    wol_calls: list[str] = []

    def send_wol(mac: str, bcast: str, port: int) -> None:
        nonlocal pc_awake
        wol_calls.append(mac)
        pc_awake = True

    def health_probe(_: ArbiterConfig) -> dict[str, Any] | None:
        if not pc_awake:
            return None
        return {"status": "ok", "gpu_busy": False, "state": {"gaming_active": False}}

    try:
        cfg = ArbiterConfig.from_env(
            {
                "ARBITER_ROLE": "gateway",
                "ARBITER_WORKER_URL": f"http://127.0.0.1:{worker.port}",
                "ARBITER_WOL_ENABLED": "true",
                "ARBITER_WOL_MAC": "11:22:33:44:55:66",
                "ARBITER_WOL_TIMEOUT_SEC": "5",
                "ARBITER_WOL_POLL_INTERVAL_SEC": "0.05",
            }
        )
        rt = ArbiterRuntime(
            cfg=cfg,
            worker_health_fn=health_probe,
            wol_send_fn=send_wol,
            sleeper=lambda _: None,
        )
        srv = create_server(rt, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            results: list[int] = []

            def do_call() -> None:
                st, _, _ = _http_request(
                    port,
                    "POST",
                    "/v1/chat/completions",
                    payload={"model": "qwen4-35b", "messages": []},
                )
                results.append(st)

            t1 = threading.Thread(target=do_call)
            t2 = threading.Thread(target=do_call)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)
            assert results == [200, 200]
            assert len(wol_calls) == 1
            assert rt.state.woke_by_arbiter is True
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        worker.close()


def test_gateway_wake_timeout_falls_back_to_cloud_and_respects_local_mode() -> None:
    def hop_ok(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        raw = json.dumps({"id": "cloud-after-wol-timeout"}).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    hop = MockBackendServer(hop_ok)
    now = [100.0]

    def fake_sleep(dt: float) -> None:
        now[0] += dt

    try:
        cfg = ArbiterConfig.from_env(
            {
                "ARBITER_ROLE": "gateway",
                "ARBITER_WOL_ENABLED": "true",
                "ARBITER_WOL_MAC": "11:22:33:44:55:66",
                "ARBITER_WOL_TIMEOUT_SEC": "0.2",
                "ARBITER_WOL_POLL_INTERVAL_SEC": "0.05",
                "HOPSCOTCH_BASE_URL": hop.base_url,
                "HOPSCOTCH_API_KEY": "hop-secret",
            }
        )
        rt = ArbiterRuntime(
            cfg=cfg,
            worker_health_fn=lambda _: None,
            wol_send_fn=lambda *_: None,
            clock=lambda: now[0],
            sleeper=fake_sleep,
        )
        srv = create_server(rt, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            st, hdrs, raw = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b", "messages": []},
            )
            assert st == 200
            assert hdrs.get("x-arbiter-backend") == "hopscotch"
            assert json.loads(raw.decode("utf-8"))["id"] == "cloud-after-wol-timeout"
            assert rt.state.woke_by_arbiter is False

            rt.set_mode("local")
            st2, _, _ = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b", "messages": []},
            )
            assert st2 == 503
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        hop.close()


def test_sleep_only_if_woken_reaper_and_state_persistence(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    now = [1000.0]
    sleep_calls: list[dict[str, Any]] = []
    worker_state: dict[str, Any] = {
        "status": "ok",
        "mode": "auto",
        "state": {"active_requests": 0, "gaming_active": False},
    }
    sleep_resp: list[tuple[int, dict[str, Any] | None]] = [(200, {"status": "sleeping"})]

    def fake_post(
        cfg: ArbiterConfig,
        path: str,
        payload: dict[str, Any],
        headers: Any,
        timeout: float,
    ) -> tuple[int, dict[str, Any] | None]:
        sleep_calls.append({"path": path, "payload": payload, "headers": dict(headers)})
        return sleep_resp[0]

    cfg = ArbiterConfig.from_env(
        {
            "ARBITER_ROLE": "gateway",
            "ARBITER_STATE_FILE": str(state_file),
            "ARBITER_CONTROL_TOKEN": "tok-123",
            "ARBITER_WOL_SLEEP_ON_IDLE": "true",
            "ARBITER_WOL_SLEEP_IDLE_SEC": "900",
        }
    )

    # 1) PC NOT woken by arbiter -> reaper must NEVER sleep it
    rt1 = ArbiterRuntime(
        cfg=cfg,
        worker_health_fn=lambda _: worker_state,
        worker_post_json_fn=fake_post,
        clock=lambda: now[0],
    )
    rt1.state.last_pc_use = 10.0
    assert rt1.wol_sleep_reaper_step() == "noop"
    assert sleep_calls == []

    # 2) PC woken by arbiter -> persists to state_file and survives restart
    rt1.state.woke_by_arbiter = True
    rt1.state.woke_at = 100.0
    rt1.state.last_pc_use = 100.0
    rt1._persist_state(True, 100.0, 100.0)

    rt2 = ArbiterRuntime(
        cfg=cfg,
        worker_health_fn=lambda _: worker_state,
        worker_post_json_fn=fake_post,
        clock=lambda: now[0],
    )
    assert rt2.state.woke_by_arbiter is True
    now[0] = 100.0 + 901.0
    assert rt2.wol_sleep_reaper_step() == "slept"
    assert len(sleep_calls) == 1
    assert sleep_calls[0]["headers"]["Authorization"] == "Bearer tok-123"
    assert rt2.state.woke_by_arbiter is False

    # 3) 409 user_active clears ownership flag
    rt2.state.woke_by_arbiter = True
    rt2.state.last_pc_use = 100.0
    sleep_resp[0] = (409, {"error": {"code": "user_active"}})
    assert rt2.wol_sleep_reaper_step() == "cleared_user_active"
    assert rt2.state.woke_by_arbiter is False

    # 4) 409 worker_busy defers and preserves flag
    rt2.state.woke_by_arbiter = True
    rt2.state.last_pc_use = 100.0
    sleep_resp[0] = (409, {"error": {"code": "worker_busy"}})
    assert rt2.wol_sleep_reaper_step() == "deferred_busy"
    assert rt2.state.woke_by_arbiter is True
    assert rt2.state.last_pc_use == now[0]

    # 5) gaming_active on worker clears ownership flag without calling /arbiter/sleep
    before = len(sleep_calls)
    rt2.state.last_pc_use = 100.0
    worker_state["state"]["gaming_active"] = True
    assert rt2.wol_sleep_reaper_step() == "cleared_gaming"
    assert rt2.state.woke_by_arbiter is False
    assert len(sleep_calls) == before


def test_worker_sleep_endpoint_auth_and_safety_guards() -> None:
    slept: list[bool] = []
    evicted: list[bool] = []
    idle_val: list[int | None] = [600]
    game_val: list[str | None] = [None]

    cfg_disabled = ArbiterConfig.from_env(
        {
            "ARBITER_ROLE": "worker",
            "ARBITER_ALLOW_SLEEP": "false",
            "ARBITER_CONTROL_TOKEN": "secret-tok",
        }
    )
    rt_disabled = ArbiterRuntime(
        cfg=cfg_disabled,
        strata_up_fn=lambda _: False,
        strata_health_fn=lambda _: None,
        lms_up_fn=lambda _: False,
    )
    st_dis, _ = rt_disabled.handle_sleep_request("Bearer secret-tok")
    assert st_dis == 403

    cfg = ArbiterConfig.from_env(
        {
            "ARBITER_ROLE": "worker",
            "ARBITER_ALLOW_SLEEP": "true",
            "ARBITER_CONTROL_TOKEN": "secret-tok",
            "ARBITER_MIN_USER_IDLE_SEC": "300",
        }
    )
    rt = ArbiterRuntime(
        cfg=cfg,
        strata_up_fn=lambda _: False,
        strata_health_fn=lambda _: None,
        lms_up_fn=lambda _: False,
        stop_strata_fn=lambda _: evicted.append(True),
        unload_lms_fn=lambda _: None,
        detect_game_fn=lambda _: game_val[0],
        user_idle_fn=lambda _: idle_val[0],
        trigger_sleep_fn=lambda _: (slept.append(True) or True),
    )

    assert rt.handle_sleep_request("Bearer wrong")[0] == 401

    rt.state.active_requests = 1
    assert rt.handle_sleep_request("Bearer secret-tok")[0] == 409
    rt.state.active_requests = 0

    game_val[0] = "cs2.exe"
    assert rt.handle_sleep_request("Bearer secret-tok")[0] == 409
    game_val[0] = None

    idle_val[0] = 30
    assert rt.handle_sleep_request("Bearer secret-tok")[0] == 409

    idle_val[0] = 600
    srv = create_server(rt, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        st, _, raw = _http_request(
            port,
            "POST",
            "/arbiter/sleep",
            payload={"min_user_idle_sec": 300},
            headers={"Authorization": "Bearer secret-tok"},
        )
        assert st == 200
        assert json.loads(raw.decode("utf-8"))["status"] == "sleeping"
        assert slept == [True]
    finally:
        srv.shutdown()
        srv.server_close()


def test_create_servers_multibind_dedup() -> None:
    cfg = ArbiterConfig.from_env({"ARBITER_BIND_HOSTS": "127.0.0.1,127.0.0.1"})
    assert cfg.bind_hosts == ("127.0.0.1", "127.0.0.1")
    rt = ArbiterRuntime(cfg=cfg, strata_up_fn=lambda _: False, lms_up_fn=lambda _: False)
    srvs = create_servers(rt, port=0)
    try:
        assert len(srvs) == 1
        assert srvs[0].server_address[0] == "127.0.0.1"
    finally:
        for srv in srvs:
            srv.server_close()
