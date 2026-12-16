"""Wake-on-LAN magic packet sender and Windows idle/suspend helpers."""

from __future__ import annotations

import base64
import re
import socket

from . import gpu
from .config import ArbiterConfig

_QUSER_ROW_RE = re.compile(
    r"(?:^|\s)\d+\s+(Active|Disc|Conn|Listen|Down|Idle)\s+(\S+)",
    re.IGNORECASE,
)
_HHMM_RE = re.compile(r"^(\d+):(\d{2})$")
_D_HHMM_RE = re.compile(r"^(\d+)\+(\d+):(\d{2})$")


def normalize_mac(mac: str) -> bytes:
    """Parse a MAC address (colon, hyphen, or bare hex) into 6 raw bytes."""
    cleaned = mac.strip().replace(":", "").replace("-", "")
    if len(cleaned) != 12:
        raise ValueError(f"Invalid MAC address: {mac!r}")
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid MAC address: {mac!r}") from exc
    if len(raw) != 6:
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return raw


def send_magic_packet(
    mac: str,
    broadcast: str = "255.255.255.255",
    port: int = 9,
) -> None:
    """Send a Wake-on-LAN magic packet over UDP broadcast."""
    mac_bytes = normalize_mac(mac)
    packet = b"\xff" * 6 + mac_bytes * 16
    target_broadcast = (broadcast or "").strip() or "255.255.255.255"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (target_broadcast, int(port)))
        if target_broadcast != "255.255.255.255":
            try:
                sock.sendto(packet, ("255.255.255.255", int(port)))
            except OSError:
                pass


def _parse_idle_token(token: str) -> int:
    tok = token.strip().lower()
    if tok in ("none", "."):
        return 0
    if tok.isdigit():
        return int(tok) * 60
    m = _HHMM_RE.match(tok)
    if m:
        return (int(m.group(1)) * 60 + int(m.group(2))) * 60
    m = _D_HHMM_RE.match(tok)
    if m:
        days = int(m.group(1))
        hours = int(m.group(2))
        mins = int(m.group(3))
        return ((days * 24 + hours) * 60 + mins) * 60
    # Fail-safe: unparseable active idle token means treat user as active.
    return 0


def parse_quser_idle_seconds(output: str) -> int | None:
    """Return minimum idle seconds across Active quser sessions, or None if none Active."""
    active_idles: list[int] = []
    for line in output.splitlines():
        match = _QUSER_ROW_RE.search(line)
        if not match:
            continue
        state, idle_tok = match.group(1), match.group(2)
        if state.lower() == "active":
            active_idles.append(_parse_idle_token(idle_tok))
    if not active_idles:
        return None
    return min(active_idles)


def get_windows_user_idle_sec(
    cfg: ArbiterConfig,
    runner: gpu.CmdRunner = gpu.run_cmd,
) -> int | None:
    """Probe Windows interactive session idle time via quser.exe (fail-safe 0 on error)."""
    if not cfg.quser:
        return 0
    res = runner([cfg.quser], 5)
    if res is None:
        return 0
    if res.returncode != 0:
        combined = f"{res.stderr or ''}\n{res.stdout or ''}".lower()
        if "no user exists" in combined:
            return None
        return 0
    return parse_quser_idle_seconds(res.stdout or "")


def trigger_windows_sleep(
    cfg: ArbiterConfig,
    runner: gpu.CmdRunner = gpu.run_cmd,
) -> bool:
    """Detached-launch Windows S3 suspend via PowerShell after cfg.sleep_delay_sec."""
    if not cfg.powershell:
        return False
    delay = max(0.0, float(cfg.sleep_delay_sec))
    inner = (
        f"Start-Sleep -Seconds {delay:.1f}; "
        "Add-Type -AssemblyName System.Windows.Forms; "
        "[System.Windows.Forms.Application]::SetSuspendState("
        "[System.Windows.Forms.PowerState]::Suspend, $false, $false)"
    )
    encoded = base64.b64encode(inner.encode("utf-16-le")).decode("ascii")
    ps_cmd = (
        "Start-Process powershell.exe -WindowStyle Hidden "
        f"-ArgumentList '-NoProfile','-WindowStyle','Hidden','-EncodedCommand','{encoded}'"
    )
    res = runner([cfg.powershell, "-NoProfile", "-Command", ps_cmd], 10)
    return bool(res and res.returncode == 0)
