"""CLI entrypoints for llm-arbiter and llm-arbiter-mode."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

from .config import ArbiterConfig
from .gpu import log
from .server import VALID_MODES, ArbiterRuntime, create_server


def main(argv: list[str] | None = None) -> int:
    """Run the llm-arbiter HTTP server."""
    parser = argparse.ArgumentParser(
        prog="llm-arbiter",
        description="GPU-aware OpenAI arbiter with cloud failover.",
    )
    parser.parse_args(argv)

    cfg = ArbiterConfig.from_env()
    runtime = ArbiterRuntime(cfg=cfg)
    runtime.start_background_threads()
    server = create_server(runtime)
    log(
        f"Listening on http://{cfg.bind_host}:{cfg.bind_port} "
        f"(Strata={cfg.strata_host}:{cfg.strata_port}, "
        f"LMStudio={cfg.lms_host}:{cfg.lms_port})"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        runtime.stop()
        server.server_close()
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

