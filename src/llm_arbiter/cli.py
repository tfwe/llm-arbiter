"""CLI entrypoints for llm-arbiter and llm-arbiter-mode."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import urllib.error
import urllib.request

from .config import ArbiterConfig
from .gpu import log
from .server import VALID_MODES, ArbiterRuntime, create_servers


def main(argv: list[str] | None = None) -> int:
    """Run the llm-arbiter HTTP server."""
    parser = argparse.ArgumentParser(
        prog="llm-arbiter",
        description="GPU-aware OpenAI arbiter with cloud failover and Wake-on-LAN.",
    )
    parser.parse_args(argv)

    cfg = ArbiterConfig.from_env()
    runtime = ArbiterRuntime(cfg=cfg)
    runtime.start_background_threads()
    servers = create_servers(runtime)
    bound = ", ".join(
        f"http://{srv.server_address[0]}:{srv.server_address[1]}" for srv in servers
    )
    if cfg.role == "gateway":
        log(
            f"Gateway listening on {bound} "
            f"(worker={cfg.worker_url or '<unset>'}, wol={cfg.wol_enabled}, "
            f"sleep_on_idle={cfg.wol_sleep_on_idle})"
        )
    else:
        log(
            f"Worker listening on {bound} "
            f"(Strata={cfg.strata_host}:{cfg.strata_port}, "
            f"LMStudio={cfg.lms_host}:{cfg.lms_port}, allow_sleep={cfg.allow_sleep})"
        )
    try:
        for srv in servers[1:]:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        runtime.stop()
        for srv in servers:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
    return 0


def mode_main(argv: list[str] | None = None) -> int:
    """Query or update the running arbiter mode via HTTP."""
    parser = argparse.ArgumentParser(
        prog="llm-arbiter-mode",
        description="Inspect or switch llm-arbiter routing mode.",
    )
    parser.add_argument(
        "mode",
        nargs="?",
        default="status",
        choices=("status", *VALID_MODES),
        help="Target mode or 'status' to query /health (default: status).",
    )
    parser.add_argument(
        "--ttl",
        type=float,
        default=None,
        help="Optional positive TTL in seconds for non-auto modes.",
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("ARBITER_URL", "http://127.0.0.1:8081"),
        help="Base URL of llm-arbiter (default: $ARBITER_URL or http://127.0.0.1:8081).",
    )
    args = parser.parse_args(argv)

    base = args.url.rstrip("/")
    if args.mode == "status":
        req = urllib.request.Request(f"{base}/health", method="GET")
    else:
        payload: dict[str, object] = {"mode": args.mode}
        if args.ttl is not None:
            payload["ttl_sec"] = args.ttl
        req = urllib.request.Request(
            f"{base}/arbiter/mode",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            print(raw)
            return 0
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(body or f"HTTP {exc.code}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Request failed: {exc}", file=sys.stderr)
        return 1
