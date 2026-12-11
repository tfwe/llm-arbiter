"""Tests for declarative arbiter.toml loading, telemetry, SOPS install script, and hygiene."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
from test_arbiter_routing import MockBackendServer, _http_request

from llm_arbiter import gpu
from llm_arbiter.config import ArbiterConfig
from llm_arbiter.server import ArbiterRuntime, create_server

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_from_env_loads_bundled_arbiter_toml() -> None:
    cfg = ArbiterConfig.from_env({})
    assert cfg.config_path != ""
    loaded = Path(cfg.config_path)
    assert loaded.is_file()
    assert loaded.name == "arbiter.toml"

    assert cfg.cloud_fallback_enabled is True
    assert cfg.cloud_fallback_order == ("hopscotch", "openrouter")
    assert cfg.strata_host == "127.0.0.1"
    assert cfg.strata_port == 8080
    assert cfg.strata_model == "qwen4-35b-a3b-gsq-rco-iq3_xxs"
    assert cfg.strata_prefixes == ("qwen4",)
    assert cfg.lms_host == "127.0.0.1"
    assert cfg.lms_port == 1234
    assert cfg.auto_unload_lms is True
    assert cfg.hopscotch_base_url == "https://api.hopscotchlabs.ai/v1"
    assert cfg.hopscotch_fallback_model == "relace/glm-5.3-flash"
    assert cfg.hopscotch_user_agent == "curl/8.7.1"
    assert cfg.openrouter_base_url == "https://openrouter.ai/api/v1"
    assert cfg.openrouter_fallback_model == "deepseek/deepseek-v4.1-flash"
    assert cfg.min_vram_mb == 12000
    assert cfg.min_ram_mb == 16000
    assert cfg.lms_coexist_vram_mb == 4000
    assert cfg.idle_timeout_sec == 600
    assert cfg.startup_timeout_sec == 90
    assert cfg.game_poll_sec == 5
    assert cfg.cloud_timeout_sec == 120.0
    assert len(cfg.game_processes) == 12
    assert "valorant-win64-shipping.exe" in cfg.game_processes
    assert cfg.embed_keywords == ("embed", "rerank", "nomic", "bge")


def test_from_env_custom_toml_and_env_precedence(tmp_path: Path) -> None:
    custom_toml = tmp_path / "custom.toml"
    custom_toml.write_text(
        """
[routing]
cloud_fallback_enabled = false
cloud_fallback_order = ["openrouter", "hopscotch"]

[backends.strata]
host = "127.0.0.2"
port = 18080
model = "custom-strata-model"
prefixes = ["custom", "qwen"]

[backends.lmstudio]
host = "127.0.0.3"
port = 11234
auto_unload = false

[backends.hopscotch]
base_url = "https://hop.example.invalid/v1"
fallback_model = "hop/custom-flash"
user_agent = "custom-ua/1.0"

[backends.openrouter]
base_url = "https://or.example.invalid/api/v1"
fallback_model = "or/custom-flash"

[thresholds]
min_vram_mb = 14000
min_ram_mb = 24000
lms_coexist_vram_mb = 6000
idle_timeout_sec = 900
startup_timeout_sec = 45
game_poll_sec = 10
cloud_timeout_sec = 75.5

[game_guard]
processes = ["CustomGame.exe", "Other.exe"]

[embeddings]
keywords = ["embed", "vector"]
""".lstrip(),
        encoding="utf-8",
    )

    cfg = ArbiterConfig.from_env(
        {
            "ARBITER_CONFIG_TOML": str(custom_toml),
            "STRATA_HOST": "",
            "MIN_VRAM_MB": "   ",
            "CLOUD_FALLBACK_ORDER": "",
        }
    )
    assert cfg.config_path == str(custom_toml)
    assert cfg.cloud_fallback_enabled is False
    assert cfg.cloud_fallback_order == ("openrouter", "hopscotch")
    assert cfg.strata_host == "127.0.0.2"
    assert cfg.strata_port == 18080
    assert cfg.strata_model == "custom-strata-model"
    assert cfg.strata_prefixes == ("custom", "qwen")
    assert cfg.lms_host == "127.0.0.3"
    assert cfg.lms_port == 11234
    assert cfg.auto_unload_lms is False
    assert cfg.hopscotch_base_url == "https://hop.example.invalid/v1"
    assert cfg.hopscotch_fallback_model == "hop/custom-flash"
    assert cfg.hopscotch_user_agent == "custom-ua/1.0"
    assert cfg.openrouter_base_url == "https://or.example.invalid/api/v1"
    assert cfg.openrouter_fallback_model == "or/custom-flash"
    assert cfg.min_vram_mb == 14000
    assert cfg.min_ram_mb == 24000
    assert cfg.lms_coexist_vram_mb == 6000
    assert cfg.idle_timeout_sec == 900
    assert cfg.startup_timeout_sec == 45
    assert cfg.game_poll_sec == 10
    assert cfg.cloud_timeout_sec == 75.5
    assert cfg.game_processes == frozenset({"customgame.exe", "other.exe"})
    assert cfg.embed_keywords == ("embed", "vector")

    overridden = ArbiterConfig.from_env(
        {
            "ARBITER_CONFIG_TOML": str(custom_toml),
            "CLOUD_FALLBACK_ENABLED": "1",
            "CLOUD_FALLBACK_ORDER": "hopscotch",
            "STRATA_PORT": "28080",
            "MIN_VRAM_MB": "10000",
            "HOPSCOTCH_FALLBACK_MODEL": "override/model",
            "GAME_PROCESSES": "override.exe",
            "EMBED_KEYWORDS": "nomic",
        }
    )
    assert overridden.cloud_fallback_enabled is True
    assert overridden.cloud_fallback_order == ("hopscotch",)
    assert overridden.strata_port == 28080
    assert overridden.min_vram_mb == 10000
    assert overridden.hopscotch_fallback_model == "override/model"
    assert overridden.game_processes == frozenset({"override.exe"})
    assert overridden.embed_keywords == ("nomic",)


def test_from_env_explicit_missing_or_invalid_toml_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.toml"
    with pytest.raises(FileNotFoundError):
        ArbiterConfig.from_env({"ARBITER_CONFIG_TOML": str(missing)})

    malformed = tmp_path / "bad.toml"
    malformed.write_text("[routing\nbroken = true\n", encoding="utf-8")
    with pytest.raises(ValueError):
        ArbiterConfig.from_env({"ARBITER_CONFIG_TOML": str(malformed)})

    bad_types = tmp_path / "bad_types.toml"
    bad_types.write_text('[backends.strata]\nport = "not-an-int"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        ArbiterConfig.from_env({"ARBITER_CONFIG_TOML": str(bad_types)})


def test_health_and_status_expose_cloud_models_and_config_path() -> None:
    cfg = ArbiterConfig.from_env(
        {
            "HOPSCOTCH_API_KEY": "hop-test",
            "OPENROUTER_API_KEY": "or-test",
        }
    )
    rt = ArbiterRuntime(
        cfg=cfg,
        free_vram_fn=lambda _: 20000,
        free_ram_fn=lambda _: 32000,
        strata_up_fn=lambda _: False,
        lms_up_fn=lambda _: False,
    )
    srv = create_server(rt, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for endpoint in ("/health", "/arbiter/status"):
            status, _, raw = _http_request(port, "GET", endpoint)
            assert status == 200
            data = json.loads(raw.decode("utf-8"))
            assert data["cloud_backends"] == ["hopscotch", "openrouter"]
            assert data["cloud_models"] == {
                "hopscotch": "relace/glm-5.3-flash",
                "openrouter": "deepseek/deepseek-v4.1-flash",
            }
            assert data["config_path"] == cfg.config_path
            assert data["preferred_backend"] == "strata"
    finally:
        srv.shutdown()
        srv.server_close()


def test_proxy_cloud_logs_routed_line(monkeypatch: pytest.MonkeyPatch) -> None:
    logged: list[str] = []
    monkeypatch.setattr(gpu, "log", lambda msg: logged.append(msg))

    def hopscotch_ok(
        handler: BaseHTTPRequestHandler,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        raw = json.dumps({"id": "hop-ok", "choices": []}).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    hopscotch = MockBackendServer(hopscotch_ok)
    try:
        cfg = ArbiterConfig.from_env(
            {
                "HOPSCOTCH_BASE_URL": hopscotch.base_url,
                "HOPSCOTCH_API_KEY": "hop-secret",
            }
        )
        rt = ArbiterRuntime(cfg=cfg, strata_up_fn=lambda _: False, lms_up_fn=lambda _: False)
        rt.set_mode("cloud")
        srv = create_server(rt, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            status, headers, _ = _http_request(
                port,
                "POST",
                "/v1/chat/completions",
                payload={"model": "qwen4-35b", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert status == 200
            assert headers.get("x-arbiter-backend") == "hopscotch"
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        hopscotch.close()

    expected = "Routed POST /v1/chat/completions -> hopscotch (relace/glm-5.3-flash) [200]"
    assert any(expected in entry for entry in logged), f"Missing log line in {logged}"


def _write_fake_sops(bin_dir: Path, stdout_body: str, exit_code: int = 0) -> None:
    fake_sops = bin_dir / "sops"
    fake_sops.write_text(
        f"""#!/bin/sh
set -eu
if [ "$1" != "-d" ] || [ "$2" != "--output-type" ] || [ "$3" != "dotenv" ]; then
  echo "unexpected args: $*" >&2
  exit 99
fi
printf '%s' {json.dumps(stdout_body)}
exit {exit_code}
""",
        encoding="utf-8",
    )
    fake_sops.chmod(0o755)


def test_install_script_missing_sops_file_fails_closed(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "install-wsl.sh"
    missing = tmp_path / "nonexistent.yaml"
    proc = subprocess.run(
        ["bash", str(script), "--install", "--sops-file", str(missing), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "not found" in proc.stderr.lower()


def test_install_script_sops_dry_run_no_secret_leak(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "install-wsl.sh"
    sops_yaml = tmp_path / "wsl.yaml"
    sops_yaml.write_text("enc: dummy\n", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sentinel_hop = "SENTINEL_HOP_SECRET_987654"
    sentinel_or = "SENTINEL_OR_SECRET_123456"
    _write_fake_sops(
        bin_dir,
        f"ARBITER_BIND_HOST=127.0.0.1\n"
        f"HOPSCOTCH_API_KEY={sentinel_hop}\n"
        f"OPENROUTER_API_KEY={sentinel_or}\n",
        exit_code=0,
    )

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    proc = subprocess.run(
        ["bash", str(script), "--install", "--sops-file", str(sops_yaml), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    combined = proc.stdout + "\n" + proc.stderr
    assert sentinel_hop not in combined
    assert sentinel_or not in combined


def test_install_script_sops_empty_or_failing_sops_fails_closed(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "install-wsl.sh"
    sops_yaml = tmp_path / "wsl.yaml"
    sops_yaml.write_text("enc: dummy\n", encoding="utf-8")

    bin_empty = tmp_path / "bin_empty"
    bin_empty.mkdir()
    _write_fake_sops(bin_empty, "", exit_code=0)
    env_empty = dict(os.environ)
    env_empty["PATH"] = f"{bin_empty}:{env_empty.get('PATH', '')}"
    proc_empty = subprocess.run(
        ["bash", str(script), "--install", "--sops-file", str(sops_yaml), "--dry-run"],
        env=env_empty,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_empty.returncode != 0

    bin_fail = tmp_path / "bin_fail"
    bin_fail.mkdir()
    _write_fake_sops(bin_fail, "HOPSCOTCH_API_KEY=nope\n", exit_code=1)
    env_fail = dict(os.environ)
    env_fail["PATH"] = f"{bin_fail}:{env_fail.get('PATH', '')}"
    proc_fail = subprocess.run(
        ["bash", str(script), "--install", "--sops-file", str(sops_yaml), "--dry-run"],
        env=env_fail,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_fail.returncode != 0


def test_new_files_have_no_tier1_secrets() -> None:
    patterns = [
        re.compile("100" + r"\.[0-9]+\.[0-9]+\.[0-9]+"),
        re.compile("sk-" + "or-"),
        re.compile("ub_" + "live_"),
        re.compile(r"Users[/\\]+" + "Car" + "lo", re.IGNORECASE),
        re.compile("age" + "1[0-9a-z]{50,}"),
    ]
    targets = [
        REPO_ROOT / "config" / "arbiter.toml",
        REPO_ROOT / ".sops.yaml.example",
        REPO_ROOT / "scripts" / "install-wsl.sh",
    ]
    hits: list[str] = []
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for pat in patterns:
                if pat.search(line):
                    hits.append(f"{path.relative_to(REPO_ROOT)}:{lineno}")
    assert hits == [], f"Tier-1 leak matches found: {hits}"
