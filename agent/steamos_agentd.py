#!/usr/bin/env python3
"""steamos-agentd: Zero-dependency Python stdlib on-device daemon for steamos-mcp.

Installs under ~/.local/share/steamos-mcp/ (survives SteamOS A/B OS updates) and
listens on /run/user/1000/steamos-mcp.sock using length-prefixed JSON-RPC 2.0.
"""

from __future__ import annotations

import argparse
import base64
import csv
import fcntl
import hashlib
import http.client
import json
import math
import os
import re
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants & Timezone Helpers
# ---------------------------------------------------------------------------

MAX_FRAME_BYTES = 32 * 1024 * 1024  # 32 MiB ceiling for base64 image payloads
PNG_IEND = b"IEND\xaeB`\x82"
DEFAULT_PRESERVE_SAVE_FILES = ("option.sav", "config.sav", "settings.ini", "graphics.ini", "controls.ini")
STEAMID64_BASE = 76561197960265728
ROGUE_COMPILER_NAMES = frozenset(
    {
        "zig",
        "clang",
        "clang++",
        "cc1",
        "cc1plus",
        "rustc",
        "cargo",
        "lld",
        "ld.lld",
        "ninja",
        "gcc",
        "g++",
        "cmake",
        "mold",
    }
)
HYBRID_CPU_CLUSTERS = {"p": range(0, 2), "e": range(2, 10), "lpe": range(10, 14)}

READ_ONLY_METHODS = frozenset(
    {
        "ping",
        "status",
        "screen_capture",
        "screen_wait_change",
        "steam_list_apps",
        "perf_sample",
        "bg_status",
        "power_status",
        "shader_cache_audit",
        "save_inspect",
        "device_lease",
        "gamepad_mode",
    }
)


def cst_now_iso(now_utc: datetime | None = None) -> str:
    """Return an ISO-8601 timestamp in US Central Time (America/Chicago if zoneinfo works)."""
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("America/Chicago")
    except Exception:
        tz = timezone(timedelta(hours=-6), name="CST")
    dt = now_utc if now_utc is not None else datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Framing & RPC Errors
# ---------------------------------------------------------------------------


class RpcError(Exception):
    """Structured JSON-RPC error returned cleanly to the host MCP server."""

    def __init__(self, code: str, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "data": self.data}


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Socket closed while reading frame")
        buf.extend(chunk)
    return bytes(buf)


def read_rpc_frame(sock: socket.socket) -> dict[str, Any]:
    """Read one 4-byte big-endian length-prefixed JSON frame."""
    header = _recv_exact(sock, 4)
    (length,) = struct.unpack("!I", header)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ValueError(f"Invalid RPC frame length: {length}")
    payload = _recv_exact(sock, length)
    obj = json.loads(payload.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("RPC frame must decode to a JSON object")
    return obj


def write_rpc_frame(sock: socket.socket, payload: dict[str, Any]) -> None:
    """Write one 4-byte big-endian length-prefixed JSON frame."""
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_FRAME_BYTES:
        raise ValueError(f"RPC frame exceeds max size ({len(raw)} > {MAX_FRAME_BYTES})")
    sock.sendall(struct.pack("!I", len(raw)) + raw)


# ---------------------------------------------------------------------------
# System Environment Abstraction (Enables 100% Mocked Mac Unit Tests)
# ---------------------------------------------------------------------------


@dataclass
class CmdResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    stdout_bytes: bytes = b""


def default_run_cmd(
    argv: list[str],
    timeout: float = 15.0,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    binary: bool = False,
) -> CmdResult:
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return CmdResult(returncode=127, stderr=str(exc))
    except OSError as exc:
        return CmdResult(returncode=126, stderr=str(exc))

    try:
        out_bytes, err_bytes = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        return CmdResult(returncode=124, stderr=f"Timed out after {timeout}s: {exc}")

    stderr_str = err_bytes.decode("utf-8", errors="replace")
    if binary:
        return CmdResult(
            returncode=proc.returncode,
            stdout_bytes=out_bytes,
            stderr=stderr_str,
        )
    return CmdResult(
        returncode=proc.returncode,
        stdout=out_bytes.decode("utf-8", errors="replace"),
        stderr=stderr_str,
        stdout_bytes=out_bytes,
    )


@dataclass
class SystemEnv:
    home_dir: Path = field(default_factory=lambda: Path.home())
    runtime_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    )
    state_dir: Path = field(
        default_factory=lambda: Path.home() / ".local" / "state" / "steamos-mcp"
    )
    proc_root: Path = field(default_factory=lambda: Path("/proc"))
    sysfs_root: Path = field(default_factory=lambda: Path("/sys"))
    cgroup_root: Path = field(
        default_factory=lambda: Path(
            f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service"
        )
    )
    steam_dir: Path = field(default_factory=lambda: Path.home() / ".local" / "share" / "Steam")
    cef_host: str = "127.0.0.1"
    cef_port: int = 8080
    mode: str = field(default_factory=lambda: os.environ.get("STEAMOS_MCP_MODE", "supervised"))
    run_cmd: Callable[..., CmdResult] = default_run_cmd
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    pid_alive: Callable[[int], bool] | None = None

    def is_pid_alive(self, pid: int) -> bool:
        if self.pid_alive is not None:
            return self.pid_alive(pid)
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def read_text(self, path: Path, default: str = "") -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return default

    def read_int(self, path: Path, default: int = 0) -> int:
        raw = self.read_text(path)
        try:
            return int(raw)
        except ValueError:
            return default

    def gamescope_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["XDG_RUNTIME_DIR"] = str(self.runtime_dir)
        env.setdefault("DISPLAY", ":0")
        try:
            sockets = sorted(
                name
                for name in os.listdir(self.runtime_dir)
                if name.startswith("gamescope-") and name[10:].isdigit()
            )
        except OSError:
            sockets = []
        display = sockets[0] if sockets else "gamescope-0"
        env["WAYLAND_DISPLAY"] = display
        env["GAMESCOPE_WAYLAND_DISPLAY"] = display
        return env


# ---------------------------------------------------------------------------
# Pure-Stdlib RFC 6455 WebSocket + Steam CEF SharedJSContext Client
# ---------------------------------------------------------------------------


def _ws_encode_client_frame(opcode: int, payload: bytes, mask_key: bytes | None = None) -> bytes:
    """Encode a masked RFC 6455 client frame."""
    key = mask_key if mask_key is not None else secrets.token_bytes(4)
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(key)
    masked = bytes(b ^ key[i & 3] for i, b in enumerate(payload))
    return bytes(header) + masked


def _ws_decode_frame(recv_fn: Callable[[int], bytes]) -> tuple[bool, int, bytes]:
    """Decode a single RFC 6455 frame from a byte reader."""
    b1, b2 = recv_fn(2)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", recv_fn(2))
    elif length == 127:
        (length,) = struct.unpack("!Q", recv_fn(8))
    mask_key = recv_fn(4) if masked else None
    data = recv_fn(length) if length else b""
    if mask_key is not None:
        data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
    return fin, opcode, data


class MinimalWebSocket:
    """Zero-dependency RFC 6455 WebSocket client over stdlib socket."""

    WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, url: str, timeout: float = 15.0) -> None:
        self.url = url
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = bytearray()

    def connect(self) -> None:
        parsed = urllib.parse.urlparse(self.url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        sock = socket.create_connection((host, port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + self.WS_GUID).encode("ascii")).digest()
        ).decode("ascii")

        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)

        raw = bytearray()
        while b"\r\n\r\n" not in raw:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise ConnectionError("WebSocket handshake closed before headers")
            raw.extend(chunk)
            if len(raw) > 65536:
                sock.close()
                raise ConnectionError("WebSocket handshake headers too large")

        head, _, rest = bytes(raw).partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        if not lines or "101" not in lines[0]:
            sock.close()
            raise ConnectionError(f"WebSocket upgrade rejected: {lines[0] if lines else ''}")

        headers = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != expected_accept:
            sock.close()
            raise ConnectionError("Invalid Sec-WebSocket-Accept header")

        self._sock = sock
        self._buf = bytearray(rest)

    def _read_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_text(self, text: str) -> None:
        if self._sock is None:
            raise ConnectionError("WebSocket not connected")
        self._sock.sendall(_ws_encode_client_frame(0x1, text.encode("utf-8")))

    def recv_text(self, timeout: float | None = None) -> str:
        if self._sock is None:
            raise ConnectionError("WebSocket not connected")
        if timeout is not None:
            self._sock.settimeout(timeout)
        fragments = bytearray()
        while True:
            fin, opcode, data = _ws_decode_frame(self._read_exact)
            if opcode == 0x9:  # ping -> pong
                self._sock.sendall(_ws_encode_client_frame(0xA, data))
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                self.close()
                raise EOFError("WebSocket closed by remote peer")
            if opcode in (0x1, 0x2, 0x0):
                fragments.extend(data)
                if fin:
                    return fragments.decode("utf-8", errors="replace")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.sendall(_ws_encode_client_frame(0x8, b""))
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


class SteamCdpClient:
    """Persistent CEF DevTools client targeting Steam's SharedJSContext (127.0.0.1:8080)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8080, timeout: float = 20.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._lock = threading.Lock()
        self._ws: MinimalWebSocket | None = None
        self._next_id = 1

    def _discover_ws_url(self, target_title: str = "SharedJSContext") -> str:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5.0)
        try:
            conn.request("GET", "/json")
            resp = conn.getresponse()
            if resp.status != 200:
                raise RpcError("ERR_CEF_UNAVAILABLE", f"Steam CEF /json HTTP {resp.status}")
            tabs = json.loads(resp.read().decode("utf-8"))
        except RpcError:
            raise
        except Exception as exc:
            raise RpcError("ERR_CEF_UNAVAILABLE", f"Cannot reach Steam CEF {self.host}:{self.port}: {exc}") from exc
        finally:
            conn.close()

        for tab in tabs:
            if tab.get("title") == target_title and tab.get("webSocketDebuggerUrl"):
                return str(tab["webSocketDebuggerUrl"])
        raise RpcError("ERR_CEF_TARGET_MISSING", f"CEF target '{target_title}' not found")

    def _ensure_connected(self) -> MinimalWebSocket:
        if self._ws is None:
            ws_url = self._discover_ws_url()
            ws = MinimalWebSocket(ws_url, timeout=self.timeout)
            ws.connect()
            self._ws = ws
        return self._ws

    def close(self) -> None:
        with self._lock:
            if self._ws is not None:
                self._ws.close()
                self._ws = None

    def evaluate(self, expression: str, await_promise: bool = True, timeout: float = 30.0) -> Any:
        with self._lock:
            last_err: Exception | None = None
            for attempt in range(2):
                try:
                    ws = self._ensure_connected()
                    msg_id = self._next_id
                    self._next_id += 1
                    ws.send_text(
                        json.dumps(
                            {
                                "id": msg_id,
                                "method": "Runtime.evaluate",
                                "params": {
                                    "expression": expression,
                                    "awaitPromise": await_promise,
                                    "returnByValue": True,
                                },
                            }
                        )
                    )
                    deadline = time.monotonic() + timeout
                    while True:
                        remaining = max(0.1, deadline - time.monotonic())
                        raw = ws.recv_text(timeout=remaining)
                        msg = json.loads(raw)
                        if msg.get("id") != msg_id:
                            continue
                        if "error" in msg:
                            raise RpcError("ERR_CEF_RPC", str(msg["error"]))
                        res = msg.get("result", {})
                        if "exceptionDetails" in res:
                            exc_text = res["exceptionDetails"].get("exception", {}).get(
                                "description"
                            ) or str(res["exceptionDetails"])
                            raise RpcError("ERR_CEF_EXCEPTION", exc_text)
                        return res.get("result", {}).get("value")
                except RpcError:
                    raise
                except Exception as exc:
                    last_err = exc
                    if self._ws is not None:
                        self._ws.close()
                        self._ws = None
                    if attempt == 1:
                        raise RpcError("ERR_CEF_DISCONNECTED", f"Steam CEF RPC failed: {exc}") from exc
            raise RpcError("ERR_CEF_DISCONNECTED", f"Steam CEF RPC failed: {last_err}")


# ---------------------------------------------------------------------------
# Gamescope XProp & Telemetry Parsers
# ---------------------------------------------------------------------------


def parse_xprop_root(output: str) -> dict[str, Any]:
    """Parse `DISPLAY=:0 xprop -root` Gamescope atoms cleanly."""
    result: dict[str, Any] = {
        "focused_appid": None,
        "focused_window": None,
        "gamescope_fps_limit": None,
        "limiter_feedback": None,
        "panel_refresh_hz": None,
        "steam_ui_focused": False,
    }
    patterns = {
        "focused_appid": r"GAMESCOPE_FOCUSED_APP\([^)]+\)\s*=\s*(\d+)",
        "focused_window": r"GAMESCOPE_FOCUSED_WINDOW\([^)]+\)\s*=\s*(0x[0-9a-fA-F]+|\d+)",
        "gamescope_fps_limit": r"GAMESCOPE_FPS_LIMIT\([^)]+\)\s*=\s*(\d+)",
        "limiter_feedback": r"GAMESCOPE_LIMITER_FEEDBACK\([^)]+\)\s*=\s*(\d+)",
        "panel_refresh_hz": r"GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK\([^)]+\)\s*=\s*(\d+)",
    }
    for key, pat in patterns.items():
        m = re.search(pat, output)
        if not m:
            continue
        val = m.group(1)
        result[key] = int(val, 16) if val.startswith("0x") else int(val)
    result["steam_ui_focused"] = result["focused_appid"] == 769
    return result


def compute_rapl_watts(prev_uj: int, cur_uj: int, max_range_uj: int, dt: float) -> float:
    """Compute watts from two RAPL microjoule counter readings with counter wraparound."""
    if dt <= 0:
        return 0.0
    delta = cur_uj - prev_uj
    if delta < 0:
        wrap = max_range_uj if max_range_uj > 0 else (1 << 62)
        delta += wrap
    return round(delta / dt / 1e6, 3)


def compute_xe_fdinfo_busy_pct(
    prev_cycles: dict[str, tuple[int, int]],
    cur_cycles: dict[str, tuple[int, int]],
) -> float:
    """Compute Intel Xe RCS GPU busy % from two snapshots of {client_id: (rcs, total)}."""
    total_pct = 0.0
    for cid, (cur_rcs, cur_tot) in cur_cycles.items():
        prev = prev_cycles.get(cid)
        if prev is None:
            continue
        d_rcs = cur_rcs - prev[0]
        d_tot = cur_tot - prev[1]
        if d_tot > 0 and d_rcs >= 0:
            total_pct += 100.0 * d_rcs / d_tot
    return round(min(100.0, total_pct), 1)


def compute_amdgpu_fdinfo_busy_pct(
    prev_ns: dict[str, int],
    cur_ns: dict[str, int],
    dt: float,
) -> float:
    """Compute AMD RDNA / DRM engine busy % from cumulative nanosecond deltas over dt seconds."""
    if dt <= 0:
        return 0.0
    window_ns = dt * 1_000_000_000.0
    total_pct = 0.0
    for cid, cur_val in cur_ns.items():
        prev_val = prev_ns.get(cid)
        if prev_val is None:
            continue
        delta = cur_val - prev_val
        if delta >= 0:
            total_pct += 100.0 * (delta / window_ns)
    return round(min(100.0, total_pct), 1)


def parse_amdgpu_pp_dpm_sclk(text: str) -> dict[str, int | None]:
    """Parse amdgpu pp_dpm_sclk levels (e.g. '1: 1040Mhz *') into act/min/max MHz."""
    levels: list[int] = []
    act_mhz: int | None = None
    for line in text.splitlines():
        m = re.search(r":\s*(\d+)\s*mhz(\s*\*)?", line.strip(), re.IGNORECASE)
        if not m:
            continue
        mhz = int(m.group(1))
        levels.append(mhz)
        if m.group(2):
            act_mhz = mhz
    return {
        "act_mhz": act_mhz,
        "min_mhz": min(levels) if levels else None,
        "max_mhz": max(levels) if levels else None,
    }


def _percentile(sorted_vals: list[float], p: float) -> float:
    """Nearest-rank/linear-interpolated percentile (p in 0..100)."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def parse_mangohud_csv(csv_text: str) -> dict[str, Any]:
    """Parse a MangoHud/mangoapp CSV log into avg/1%/0.1% lows and frametime percentiles."""
    lines = [ln.strip() for ln in csv_text.splitlines() if ln.strip()]
    header_idx = None
    for idx, line in enumerate(lines):
        low = line.lower()
        if "fps" in low and ("frametime" in low or "cpu_load" in low):
            header_idx = idx
            break
    if header_idx is None:
        return {"sample_count": 0, "fps_avg": 0.0, "fps_1pct_low": 0.0, "fps_0_1pct_low": 0.0}

    reader = csv.DictReader(lines[header_idx:])
    fps_vals: list[float] = []
    ft_vals: list[float] = []
    cpu_loads: list[float] = []
    gpu_loads: list[float] = []
    for row in reader:
        norm = {k.strip().lower(): (v.strip() if v is not None else "") for k, v in row.items() if k}
        try:
            fps = float(norm["fps"]) if norm.get("fps") else 0.0
            ft = float(norm["frametime"]) if norm.get("frametime") else (1000.0 / fps if fps > 0 else 0.0)
        except ValueError:
            continue
        if ft > 0:
            ft_vals.append(ft)
            fps_vals.append(fps if fps > 0 else 1000.0 / ft)
        if norm.get("cpu_load"):
            try:
                cpu_loads.append(float(norm["cpu_load"]))
            except ValueError:
                pass
        if norm.get("gpu_load"):
            try:
                gpu_loads.append(float(norm["gpu_load"]))
            except ValueError:
                pass

    if not ft_vals:
        return {"sample_count": 0, "fps_avg": 0.0, "fps_1pct_low": 0.0, "fps_0_1pct_low": 0.0}

    ft_sorted = sorted(ft_vals)
    avg_ft = sum(ft_vals) / len(ft_vals)
    p50 = _percentile(ft_sorted, 50.0)
    p95 = _percentile(ft_sorted, 95.0)
    p99 = _percentile(ft_sorted, 99.0)
    p99_9 = _percentile(ft_sorted, 99.9)

    # Industry-standard 1% / 0.1% lows from worst 1% / 0.1% frametime tail
    n_1pct = max(1, int(math.ceil(len(ft_sorted) * 0.01)))
    n_01pct = max(1, int(math.ceil(len(ft_sorted) * 0.001)))
    worst_1pct_avg_ft = sum(ft_sorted[-n_1pct:]) / n_1pct
    worst_01pct_avg_ft = sum(ft_sorted[-n_01pct:]) / n_01pct

    return {
        "sample_count": len(ft_vals),
        "fps_avg": round(1000.0 / avg_ft, 2) if avg_ft > 0 else 0.0,
        "fps_1pct_low": round(1000.0 / worst_1pct_avg_ft, 2) if worst_1pct_avg_ft > 0 else 0.0,
        "fps_0_1pct_low": round(1000.0 / worst_01pct_avg_ft, 2) if worst_01pct_avg_ft > 0 else 0.0,
        "frametime_avg_ms": round(avg_ft, 2),
        "frametime_p50_ms": round(p50, 2),
        "frametime_p95_ms": round(p95, 2),
        "frametime_p99_ms": round(p99, 2),
        "frametime_p99_9_ms": round(p99_9, 2),
        "cpu_load_avg_pct": round(sum(cpu_loads) / len(cpu_loads), 1) if cpu_loads else None,
        "gpu_load_avg_pct": round(sum(gpu_loads) / len(gpu_loads), 1) if gpu_loads else None,
    }


# ---------------------------------------------------------------------------
# Lease Manager (Typed TTL Leases + Lock File Mirroring)
# ---------------------------------------------------------------------------


@dataclass
class Lease:
    lease_id: str
    kind: str  # "observe" | "bg_build" | "interactive_game" | "maintenance"
    owner: str
    reason: str
    created_at: float
    expires_at: float
    pid: int | None = None
    launched_appids: list[int] = field(default_factory=list)

    def to_dict(self, now: float) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "kind": self.kind,
            "owner": self.owner,
            "reason": self.reason,
            "pid": self.pid,
            "remaining_seconds": round(max(0.0, self.expires_at - now), 1),
            "launched_appids": list(self.launched_appids),
        }


class LeaseManager:
    VALID_KINDS = ("observe", "bg_build", "interactive_game", "maintenance")

    def __init__(self, env: SystemEnv) -> None:
        self.env = env
        self._lock = threading.Lock()
        self._leases: dict[str, Lease] = {}
        self._leases_file = env.runtime_dir / "steamos-mcp" / "leases.json"
        self._legacy_lock_dir = Path(
            os.environ.get("STEAMOS_MCP_LOCK_DIR", str(env.home_dir / ".steamos-mcp-lock"))
        )

    def _reap_locked(self, now: float) -> list[str]:
        expired = []
        for lid, lease in list(self._leases.items()):
            dead_pid = lease.pid is not None and not self.env.is_pid_alive(lease.pid)
            if now >= lease.expires_at or dead_pid:
                del self._leases[lid]
                expired.append(lid)
        if expired:
            self._persist_locked()
            self._sync_legacy_lock_locked()
        self._reap_stale_legacy_lock_locked()
        return expired

    def _persist_locked(self) -> None:
        try:
            self._leases_file.parent.mkdir(parents=True, exist_ok=True)
            now = self.env.clock()
            data = [lease.to_dict(now) for lease in self._leases.values()]
            self._leases_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _sync_legacy_lock_locked(self) -> None:
        exclusive = next(
            (lease for lease in self._leases.values() if lease.kind in ("interactive_game", "maintenance")),
            None,
        )
        owner_file = self._legacy_lock_dir / "owner"
        if exclusive is not None:
            try:
                self._legacy_lock_dir.mkdir(parents=True, exist_ok=True)
                line = f"{exclusive.owner} | {cst_now_iso()} | {exclusive.reason} | lease={exclusive.lease_id}\n"
                owner_file.write_text(line, encoding="utf-8")
            except OSError:
                pass
        elif owner_file.exists():
            content = self.env.read_text(owner_file)
            if "lease=" in content:
                try:
                    owner_file.unlink()
                    self._legacy_lock_dir.rmdir()
                except OSError:
                    pass

    def _reap_stale_legacy_lock_locked(self) -> None:
        owner_file = self._legacy_lock_dir / "owner"
        if not owner_file.exists():
            return
        content = self.env.read_text(owner_file)
        m = re.search(r"lease=(lease_[a-zA-Z0-9_]+)", content)
        if m and m.group(1) not in self._leases:
            try:
                owner_file.unlink()
                self._legacy_lock_dir.rmdir()
            except OSError:
                pass

    def has_active_interactive_lease(self) -> bool:
        with self._lock:
            now = self.env.clock()
            self._reap_locked(now)
            return any(lease.kind == "interactive_game" for lease in self._leases.values())

    def get_lease(self, lease_id: str | None) -> Lease | None:
        if not lease_id:
            return None
        with self._lock:
            now = self.env.clock()
            self._reap_locked(now)
            return self._leases.get(lease_id)

    def record_launched_app(self, lease_id: str | None, appid: int) -> None:
        if not lease_id:
            return
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease and appid not in lease.launched_appids:
                lease.launched_appids.append(appid)
                self._persist_locked()

    def acquire(
        self,
        *,
        kind: str,
        owner: str,
        reason: str = "",
        ttl_seconds: float = 900.0,
        pid: int | None = None,
        human_game_active: bool = False,
        attach_to_live_game: bool = False,
    ) -> dict[str, Any]:
        if kind not in self.VALID_KINDS:
            raise RpcError("ERR_INVALID_LEASE_KIND", f"Invalid lease kind '{kind}'")
        ttl = max(5.0, min(float(ttl_seconds), 86400.0))
        with self._lock:
            now = self.env.clock()
            self._reap_locked(now)
            if kind in ("interactive_game", "maintenance"):
                existing = next(
                    (lease for lease in self._leases.values() if lease.kind in ("interactive_game", "maintenance")),
                    None,
                )
                if existing is not None:
                    raise RpcError(
                        "ERR_LEASE_CONFLICT",
                        f"Exclusive {existing.kind} lease already held by '{existing.owner}' ({existing.lease_id})",
                        {"existing_lease": existing.to_dict(now)},
                    )
                if kind == "interactive_game" and human_game_active and not attach_to_live_game:
                    raise RpcError(
                        "ERR_HUMAN_SESSION_ACTIVE",
                        "Foreground game is running without an agent lease; pass attach_to_live_game=true only with explicit approval.",
                    )
            lease_id = f"lease_{kind}_{uuid.uuid4().hex[:10]}"
            lease = Lease(
                lease_id=lease_id,
                kind=kind,
                owner=owner,
                reason=reason,
                created_at=now,
                expires_at=now + ttl,
                pid=pid,
            )
            self._leases[lease_id] = lease
            self._persist_locked()
            self._sync_legacy_lock_locked()
            return lease.to_dict(now)

    def renew(self, lease_id: str, ttl_seconds: float = 900.0) -> dict[str, Any]:
        with self._lock:
            now = self.env.clock()
            self._reap_locked(now)
            lease = self._leases.get(lease_id)
            if lease is None:
                raise RpcError("ERR_LEASE_NOT_FOUND", f"Lease '{lease_id}' not found or expired")
            lease.expires_at = now + max(5.0, min(float(ttl_seconds), 86400.0))
            self._persist_locked()
            return lease.to_dict(now)

    def release(self, lease_id: str) -> dict[str, Any]:
        with self._lock:
            now = self.env.clock()
            self._reap_locked(now)
            lease = self._leases.pop(lease_id, None)
            self._persist_locked()
            self._sync_legacy_lock_locked()
            return {"released": lease is not None, "lease_id": lease_id}

    def status(self) -> dict[str, Any]:
        with self._lock:
            now = self.env.clock()
            reaped = self._reap_locked(now)
            legacy_file = self._legacy_lock_dir / "owner"
            return {
                "active_leases": [lease.to_dict(now) for lease in self._leases.values()],
                "reaped_count": len(reaped),
                "legacy_lock_present": legacy_file.exists(),
                "legacy_lock_owner": self.env.read_text(legacy_file) if legacy_file.exists() else None,
            }


# ---------------------------------------------------------------------------
# 250ms Workload & TDP Arbiter (Cgroup v2 Freezer + Rogue Compiler Guard)
# ---------------------------------------------------------------------------


class WorkloadArbiter:
    """Watches foreground game activity and freezes steamos-mcp-bg.slice (<10ms, 0.00W)."""

    def __init__(
        self,
        env: SystemEnv,
        leases: LeaseManager,
        *,
        poll_interval: float = 0.25,
        debounce_seconds: float = 10.0,
        policy: str = "warn",  # "warn" | "strict"
        slice_name: str = "steamos-mcp-bg.slice",
    ) -> None:
        self.env = env
        self.leases = leases
        self.poll_interval = poll_interval
        self.debounce_seconds = debounce_seconds
        self.policy = policy
        self.slice_name = slice_name

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self.frozen: bool = False
        self.game_active: bool = False
        self.game_reasons: list[str] = []
        self.focused_appid: int | None = None
        self.rogue_compilers: list[dict[str, Any]] = []
        self._inactive_since: float | None = None
        self._stopped_rogue_pids: set[int] = set()
        self.last_transition_cst: str | None = None
        self._uid: int = os.getuid()
        self.frozen = self._read_kernel_frozen()

    @staticmethod
    def _hierarchical_slice_relpath(slice_name: str) -> Path:
        """Convert systemd slice name (e.g. steamos-mcp-bg.slice) to nested cgroup path."""
        stem = slice_name[:-6] if slice_name.endswith(".slice") else slice_name
        parts = [p for p in stem.split("-") if p]
        if len(parts) <= 1:
            return Path(slice_name)
        rel = Path()
        acc: list[str] = []
        for part in parts:
            acc.append(part)
            rel = rel / ("-".join(acc) + ".slice")
        return rel

    @property
    def freeze_path(self) -> Path:
        hier = self.env.cgroup_root / self._hierarchical_slice_relpath(self.slice_name) / "cgroup.freeze"
        if hier.exists():
            return hier
        flat = self.env.cgroup_root / self.slice_name / "cgroup.freeze"
        if flat.exists():
            return flat
        return hier

    def _slice_has_tasks(self) -> bool:
        events_file = self.freeze_path.parent / "cgroup.events"
        try:
            text = events_file.read_text(encoding="utf-8", errors="replace")
            for line in text.splitlines():
                if line.startswith("populated "):
                    return line.split()[1] != "0"
        except OSError:
            pass
        return False

    def _read_xprop(self) -> dict[str, Any]:
        res = self.env.run_cmd(
            ["xprop", "-root", "GAMESCOPE_FOCUSED_APP"],
            timeout=2.0,
            env=self.env.gamescope_env(),
        )
        if res.returncode != 0:
            return {"focused_appid": None, "steam_ui_focused": False}
        return parse_xprop_root(res.stdout)

    def _iter_user_proc_entries(self) -> list[str]:
        try:
            entries = os.listdir(self.env.proc_root)
        except OSError:
            return []
        real_proc = self.env.proc_root == Path("/proc")
        out: list[str] = []
        for entry in entries:
            if not entry.isdigit():
                continue
            if real_proc:
                try:
                    if os.stat(f"/proc/{entry}").st_uid != self._uid:
                        continue
                except OSError:
                    continue
            out.append(entry)
        return out

    def _find_steam_game_processes(self) -> list[dict[str, Any]]:
        found = []
        for entry in self._iter_user_proc_entries():
            pid = int(entry)
            cmdline_raw = self.env.read_text(self.env.proc_root / entry / "cmdline")
            if not cmdline_raw:
                continue
            cmdline = cmdline_raw.replace("\x00", " ")
            if "SteamLaunch AppId=" in cmdline or (
                "/reaper " in cmdline and "AppId=" in cmdline
            ):
                m = re.search(r"AppId=(\d+)", cmdline)
                found.append({"pid": pid, "appid": int(m.group(1)) if m else None, "cmdline": cmdline[:160]})
        return found

    def scan_rogue_compilers(self) -> list[dict[str, Any]]:
        """Detect compiler/build processes running outside steamos-mcp-bg.slice."""
        rogues = []
        for entry in self._iter_user_proc_entries():
            comm = self.env.read_text(self.env.proc_root / entry / "comm")
            if comm not in ROGUE_COMPILER_NAMES:
                continue
            cgroup = self.env.read_text(self.env.proc_root / entry / "cgroup")
            if self.slice_name in cgroup:
                continue
            cmdline = self.env.read_text(self.env.proc_root / entry / "cmdline").replace("\x00", " ").strip()
            rogues.append(
                {
                    "pid": int(entry),
                    "comm": comm,
                    "cgroup": cgroup,
                    "cmdline": cmdline[:160],
                }
            )
        return rogues

    def _read_kernel_frozen(self) -> bool:
        fpath = self.freeze_path
        if not fpath.exists():
            return False
        return self.env.read_int(fpath, 0) == 1

    def _write_freeze(self, freeze: bool) -> bool:
        val = "1\n" if freeze else "0\n"
        try:
            self.freeze_path.write_text(val, encoding="utf-8")
            return True
        except OSError:
            return False

    def _resume_stopped_rogues_locked(self) -> None:
        for pid in list(self._stopped_rogue_pids):
            try:
                os.kill(pid, signal.SIGCONT)
            except OSError:
                pass
            self._stopped_rogue_pids.discard(pid)

    def recover_startup_state(self) -> bool:
        """Guarantee stale cgroup.freeze=1 from a prior crash/restart is thawed if no game is running."""
        game_active, reasons, focused_appid = self.detect_game_state()
        with self._lock:
            self.game_active = game_active
            self.game_reasons = reasons
            self.focused_appid = focused_appid
            kernel_frozen = self._read_kernel_frozen()
            if kernel_frozen and not game_active:
                if self._write_freeze(False) or not self.freeze_path.exists():
                    self.frozen = False
                    self._inactive_since = None
                    self.last_transition_cst = cst_now_iso()
                    return True
            self.frozen = kernel_frozen
            return False

    def detect_game_state(self) -> tuple[bool, list[str], int | None]:
        reasons: list[str] = []
        xprop = self._read_xprop()
        focused_appid = xprop.get("focused_appid")
        if focused_appid is not None and focused_appid not in (0, 769):
            reasons.append(f"gamescope_focused_appid:{focused_appid}")

        reapers = self._find_steam_game_processes()
        if reapers:
            appids = [r["appid"] for r in reapers if r["appid"] is not None]
            reasons.append(f"steam_reaper:{appids or len(reapers)}")

        if self.leases.has_active_interactive_lease():
            reasons.append("interactive_game_lease")

        return bool(reasons), reasons, focused_appid

    def tick(self) -> dict[str, Any]:
        """Run one deterministic arbiter step (called every 250ms or directly in tests)."""
        now = self.env.clock()
        game_active, reasons, focused_appid = self.detect_game_state()
        rogues = self.scan_rogue_compilers()

        with self._lock:
            self.game_active = game_active
            self.game_reasons = reasons
            self.focused_appid = focused_appid
            self.rogue_compilers = rogues
            file_exists = self.freeze_path.exists()
            kernel_frozen = self._read_kernel_frozen()

            if game_active:
                self._inactive_since = None
                if not self.frozen or (file_exists and not kernel_frozen):
                    ok = self._write_freeze(True)
                    if ok or not file_exists:
                        self.frozen = True
                        self.last_transition_cst = cst_now_iso()
                if self.policy == "strict":
                    for r in rogues:
                        pid = r["pid"]
                        if pid not in self._stopped_rogue_pids:
                            try:
                                os.kill(pid, signal.SIGSTOP)
                                self._stopped_rogue_pids.add(pid)
                            except OSError:
                                pass
            else:
                if kernel_frozen and not self.frozen:
                    self.frozen = True
                if self.frozen:
                    if self._inactive_since is None:
                        self._inactive_since = now
                    elif (now - self._inactive_since) >= self.debounce_seconds:
                        ok = self._write_freeze(False)
                        if ok or not file_exists:
                            self.frozen = False
                            self._inactive_since = None
                            self.last_transition_cst = cst_now_iso()
                            self._resume_stopped_rogues_locked()
                else:
                    self._inactive_since = None

            return self.status_locked(now)

    def status_locked(self, now: float) -> dict[str, Any]:
        cooldown_rem = 0.0
        if self.frozen and not self.game_active and self._inactive_since is not None:
            cooldown_rem = max(0.0, self.debounce_seconds - (now - self._inactive_since))
        return {
            "slice": self.slice_name,
            "frozen": self.frozen,
            "freeze_path": str(self.freeze_path),
            "freeze_file_exists": self.freeze_path.exists(),
            "game_active": self.game_active,
            "game_reasons": list(self.game_reasons),
            "focused_appid": self.focused_appid,
            "cooldown_remaining_s": round(cooldown_rem, 2),
            "rogue_compilers": list(self.rogue_compilers),
            "policy": self.policy,
            "last_transition_cst": self.last_transition_cst,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self.status_locked(self.env.clock())

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self.recover_startup_state()
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    self.tick()
                except Exception:
                    pass
                fast = self.frozen or self.game_active or self._slice_has_tasks()
                delay = self.poll_interval if fast else max(self.poll_interval, 1.0)
                self._stop_event.wait(delay)

        self._thread = threading.Thread(target=_loop, name="steamos-arbiter", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        with self._lock:
            if self.frozen or self._read_kernel_frozen():
                self._write_freeze(False)
                self.frozen = False
                self._inactive_since = None
                self.last_transition_cst = cst_now_iso()
            self._resume_stopped_rogues_locked()


# ---------------------------------------------------------------------------
# Background Build Runner (Inside steamos-mcp-bg.slice)
# ---------------------------------------------------------------------------


class BgJobManager:
    def __init__(self, env: SystemEnv, arbiter: WorkloadArbiter) -> None:
        self.env = env
        self.arbiter = arbiter
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._log_dir = env.runtime_dir / "steamos-mcp" / "bg-logs"

    def run_job(
        self,
        *,
        command: list[str],
        cwd: str | None = None,
        nice: int = 19,
        memory_max: str = "16G",
        wait_seconds: float = 2.0,
    ) -> dict[str, Any]:
        if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
            raise RpcError("ERR_INVALID_ARGS", "command must be a non-empty list of non-empty strings")
        if not re.match(r"^(?:\d+(?:\.\d+)?[KMGTP]?|infinity)$", str(memory_max)):
            raise RpcError("ERR_INVALID_ARGS", f"Invalid MemoryMax value: {memory_max!r}")
        if cwd is not None:
            if any(c in cwd for c in ("\x00", "\n", "\r")) or not Path(cwd).is_dir():
                raise RpcError("ERR_INVALID_ARGS", f"Invalid or missing working directory: {cwd!r}")
        clamped_nice = max(0, min(int(nice), 19))
        self._log_dir.mkdir(parents=True, exist_ok=True)
        job_id = f"bg_{uuid.uuid4().hex[:8]}"
        unit = f"steamos-{job_id}.service"
        log_path = self._log_dir / f"{job_id}.log"

        cmd = [
            "systemd-run",
            "--user",
            "--no-block",
            f"--slice={self.arbiter.slice_name}",
            f"--unit={unit}",
            "-p",
            f"Nice={clamped_nice}",
            "-p",
            "IOSchedulingClass=idle",
            "-p",
            f"MemoryMax={memory_max}",
            "-p",
            f"StandardOutput=append:{log_path}",
            "-p",
            f"StandardError=append:{log_path}",
            "--collect",
        ]
        if cwd:
            cmd.append(f"--working-directory={cwd}")
        cmd.extend(["--", *command])

        res = self.env.run_cmd(cmd, timeout=10.0)
        pid: int | None = None
        if res.returncode == 0:
            pid = self._query_unit_pid(unit)

        job = {
            "job_id": job_id,
            "unit": unit,
            "command": command,
            "cwd": cwd,
            "pid": pid,
            "log_path": str(log_path),
            "started_at_cst": cst_now_iso(),
            "launch_rc": res.returncode,
            "launch_err": res.stderr.strip() or None,
        }
        with self._lock:
            self._jobs[job_id] = job

        if wait_seconds > 0:
            self.env.sleep(min(wait_seconds, 10.0))
            if pid is None and res.returncode == 0:
                pid = self._query_unit_pid(unit)
                job["pid"] = pid

        arb = self.arbiter.status()
        alive = self._is_unit_or_pid_alive(unit, pid)
        state = "frozen_for_gameplay" if (alive and arb["frozen"]) else ("running" if alive else "exited")
        tail = self._read_log_tail(log_path)
        return {**job, "state": state, "log_tail": tail, "arbiter": arb}

    def _query_unit_pid(self, unit: str) -> int | None:
        show = self.env.run_cmd(
            ["systemctl", "--user", "show", "-p", "MainPID", "--value", unit],
            timeout=3.0,
        )
        if show.returncode == 0:
            val = show.stdout.strip()
            if val.isdigit() and int(val) > 0:
                return int(val)
        return None

    def _is_unit_or_pid_alive(self, unit: str, pid: int | None) -> bool:
        if pid and self.env.is_pid_alive(pid):
            return True
        st = self.env.run_cmd(["systemctl", "--user", "is-active", unit], timeout=3.0)
        return st.returncode == 0 and st.stdout.strip() in ("active", "activating")

    @staticmethod
    def _shell_quote(s: str) -> str:
        return "'" + s.replace("'", "'\"'\"'") + "'"

    @staticmethod
    def _read_log_tail(path: Path, max_bytes: int = 4096) -> str:
        try:
            data = path.read_bytes()
            return data[-max_bytes:].decode("utf-8", errors="replace")
        except OSError:
            return ""

    def status(self, job_id: str | None = None) -> dict[str, Any]:
        arb = self.arbiter.status()
        with self._lock:
            items = [self._jobs[job_id]] if (job_id and job_id in self._jobs) else list(self._jobs.values())
        enriched = []
        for j in items:
            pid = j.get("pid")
            alive = self._is_unit_or_pid_alive(j["unit"], pid)
            state = "frozen_for_gameplay" if (alive and arb["frozen"]) else ("running" if alive else "exited")
            enriched.append({**j, "state": state, "log_tail": self._read_log_tail(Path(j["log_path"]), 1024)})
        return {"arbiter": arb, "jobs": enriched}


# ---------------------------------------------------------------------------
# Dual-Path Controller Driver (InputPlumber P1 Default + Persistent /dev/uinput)
# ---------------------------------------------------------------------------

INPUTPLUMBER_BUTTON_MAP: dict[str, str] = {
    "a": "Gamepad:Button:South",
    "south": "Gamepad:Button:South",
    "b": "Gamepad:Button:East",
    "east": "Gamepad:Button:East",
    "x": "Gamepad:Button:West",
    "west": "Gamepad:Button:West",
    "y": "Gamepad:Button:North",
    "north": "Gamepad:Button:North",
    "lb": "Gamepad:Button:LeftBumper",
    "l1": "Gamepad:Button:LeftBumper",
    "rb": "Gamepad:Button:RightBumper",
    "r1": "Gamepad:Button:RightBumper",
    "select": "Gamepad:Button:Select",
    "back": "Gamepad:Button:Select",
    "view": "Gamepad:Button:Select",
    "start": "Gamepad:Button:Start",
    "menu": "Gamepad:Button:Start",
    "guide": "Gamepad:Button:Guide",
    "steam": "Gamepad:Button:Guide",
    "quick_access": "Gamepad:Button:QuickAccess",
    "qam": "Gamepad:Button:QuickAccess",
    "l3": "Gamepad:Button:LeftStick",
    "r3": "Gamepad:Button:RightStick",
    "l4": "Gamepad:Button:LeftPaddle1",
    "r4": "Gamepad:Button:RightPaddle1",
    "l5": "Gamepad:Button:LeftPaddle2",
    "r5": "Gamepad:Button:RightPaddle2",
    "up": "Gamepad:Button:DPadUp",
    "dpad_up": "Gamepad:Button:DPadUp",
    "down": "Gamepad:Button:DPadDown",
    "dpad_down": "Gamepad:Button:DPadDown",
    "left": "Gamepad:Button:DPadLeft",
    "dpad_left": "Gamepad:Button:DPadLeft",
    "right": "Gamepad:Button:DPadRight",
    "dpad_right": "Gamepad:Button:DPadRight",
}

INPUTPLUMBER_TRIGGER_MAP: dict[str, str] = {
    "lt": "Gamepad:Trigger:LeftTrigger",
    "l2": "Gamepad:Trigger:LeftTrigger",
    "rt": "Gamepad:Trigger:RightTrigger",
    "r2": "Gamepad:Trigger:RightTrigger",
}

INPUTPLUMBER_AXIS_MAP: dict[str, str] = {
    "left": "Gamepad:Axis:LeftStick",
    "right": "Gamepad:Axis:RightStick",
}

# Linux input event constants for persistent /dev/uinput Xbox 360 fallback
_EV_SYN = 0x00
_EV_KEY = 0x01
_EV_ABS = 0x03
_SYN_REPORT = 0
_UI_SET_EVBIT = 0x40045564
_UI_SET_KEYBIT = 0x40045565
_UI_SET_ABSBIT = 0x40045567
_UI_DEV_CREATE = 0x5501
_UI_DEV_DESTROY = 0x5502
_UI_DEV_SETUP = 0x405C5503
_UI_ABS_SETUP = 0x401C5504
_BUS_USB = 0x03

_UINPUT_BTN_CODES: dict[str, int] = {
    "a": 0x130,
    "south": 0x130,
    "b": 0x131,
    "east": 0x131,
    "x": 0x133,
    "west": 0x133,
    "y": 0x134,
    "north": 0x134,
    "lb": 0x136,
    "l1": 0x136,
    "rb": 0x137,
    "r1": 0x137,
    "select": 0x13A,
    "back": 0x13A,
    "view": 0x13A,
    "start": 0x13B,
    "menu": 0x13B,
    "guide": 0x13C,
    "steam": 0x13C,
    "l3": 0x13D,
    "r3": 0x13E,
    "up": 0x220,
    "dpad_up": 0x220,
    "down": 0x221,
    "dpad_down": 0x221,
    "left": 0x222,
    "dpad_left": 0x222,
    "right": 0x223,
    "dpad_right": 0x223,
}
_UINPUT_ABS_X = 0x00
_UINPUT_ABS_Y = 0x01
_UINPUT_ABS_Z = 0x02   # LT
_UINPUT_ABS_RX = 0x03
_UINPUT_ABS_RY = 0x04
_UINPUT_ABS_RZ = 0x05  # RT


class PersistentUinputPad:
    """Zero-dependency persistent Linux /dev/uinput Xbox 360 (045e:028e) virtual gamepad."""

    def __init__(self, profile: str = "xbox360", device_path: str = "/dev/uinput") -> None:
        self.profile = profile
        self.device_path = device_path
        self._fd: int | None = None

    @property
    def connected(self) -> bool:
        return self._fd is not None

    def open(self) -> None:
        if self._fd is not None:
            return
        if sys.platform != "linux":
            raise RpcError("ERR_UINPUT_UNSUPPORTED", "/dev/uinput is only available on Linux")
        fd = os.open(self.device_path, os.O_WRONLY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_KEY)
            fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_ABS)
            fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_SYN)
            for code in sorted(set(_UINPUT_BTN_CODES.values())):
                fcntl.ioctl(fd, _UI_SET_KEYBIT, code)
            for abs_code, lo, hi in (
                (_UINPUT_ABS_X, -32768, 32767),
                (_UINPUT_ABS_Y, -32768, 32767),
                (_UINPUT_ABS_RX, -32768, 32767),
                (_UINPUT_ABS_RY, -32768, 32767),
                (_UINPUT_ABS_Z, 0, 255),
                (_UINPUT_ABS_RZ, 0, 255),
            ):
                fcntl.ioctl(fd, _UI_SET_ABSBIT, abs_code)
                # struct uinput_abs_setup { u16 code; u16 pad; struct input_absinfo (6 x s32) }
                abs_setup = struct.pack("HHiiiiii", abs_code, 0, 0, lo, hi, 16, 128, 0)
                fcntl.ioctl(fd, _UI_ABS_SETUP, abs_setup)

            vendor, product, name = (
                (0x045E, 0x028E, b"Microsoft X-Box 360 pad")
                if self.profile == "xbox360"
                else (0x054C, 0x0CE6, b"Sony DualSense Controller")
            )
            # struct uinput_setup { input_id (4 x u16), name[80], ff_effects_max (u32) }
            dev_setup = struct.pack("HHHH80sI", _BUS_USB, vendor, product, 0x0110, name[:79], 0)
            fcntl.ioctl(fd, _UI_DEV_SETUP, dev_setup)
            fcntl.ioctl(fd, _UI_DEV_CREATE)
            self._fd = fd
        except Exception:
            os.close(fd)
            raise

    def _emit(self, ev_type: int, code: int, value: int) -> None:
        if self._fd is None:
            self.open()
        assert self._fd is not None
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        os.write(self._fd, struct.pack("llHHi", sec, usec, ev_type, code, value))

    def _syn(self) -> None:
        self._emit(_EV_SYN, _SYN_REPORT, 0)

    def set_button(self, button: str, pressed: bool) -> None:
        code = _UINPUT_BTN_CODES.get(button)
        if code is not None:
            self._emit(_EV_KEY, code, 1 if pressed else 0)
            self._syn()

    def set_trigger(self, trigger: str, value: float) -> None:
        code = _UINPUT_ABS_Z if trigger in ("lt", "l2") else _UINPUT_ABS_RZ
        self._emit(_EV_ABS, code, max(0, min(255, int(round(value * 255)))))
        self._syn()

    def set_stick(self, stick: str, x: float, y: float) -> None:
        ix = max(-32768, min(32767, int(round(x * 32767))))
        iy = max(-32768, min(32767, int(round(y * 32767))))
        if stick == "left":
            self._emit(_EV_ABS, _UINPUT_ABS_X, ix)
            self._emit(_EV_ABS, _UINPUT_ABS_Y, iy)
        else:
            self._emit(_EV_ABS, _UINPUT_ABS_RX, ix)
            self._emit(_EV_ABS, _UINPUT_ABS_RY, iy)
        self._syn()

    def close(self) -> None:
        if self._fd is not None:
            try:
                fcntl.ioctl(self._fd, _UI_DEV_DESTROY)
            except OSError:
                pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


class GamepadController:
    """Drives Player 1 via InputPlumber D-Bus (zero sudo) or persistent /dev/uinput."""

    BUS_DEST = "org.shadowblip.InputPlumber"
    BUS_PATH = "/org/shadowblip/InputPlumber/CompositeDevice0"
    BUS_IFACE = "org.shadowblip.Input.CompositeDevice"

    def __init__(
        self,
        env: SystemEnv,
        uinput_pad: PersistentUinputPad | None = None,
    ) -> None:
        self.env = env
        self.mode: str = "player1_composite"  # "player1_composite" | "virtual_uinput"
        self.uinput_pad = uinput_pad or PersistentUinputPad()
        self._lock = threading.Lock()
        self._io_lock = threading.RLock()
        self._exec_lock = threading.RLock()
        self._abort_event = threading.Event()
        self._held_buttons: set[str] = set()
        self._held_triggers: set[str] = set()
        self._active_sticks: set[str] = set()
        self._active_inputs_file = env.runtime_dir / "steamos-mcp" / "active_inputs.json"
        self.last_recovered_inputs = self.recover_stale_inputs()

    @staticmethod
    def resolve_capability(name: str) -> tuple[str, str]:
        """Return (kind, capability_string) for a canonical button/trigger name."""
        key = name.strip().lower()
        if key in INPUTPLUMBER_BUTTON_MAP:
            return "button", INPUTPLUMBER_BUTTON_MAP[key]
        if key in INPUTPLUMBER_TRIGGER_MAP:
            return "trigger", INPUTPLUMBER_TRIGGER_MAP[key]
        raise RpcError("ERR_UNKNOWN_BUTTON", f"Unknown gamepad button/trigger '{name}'")

    @staticmethod
    def resolve_stick(stick: str) -> list[str]:
        key = stick.strip().lower()
        if key == "both":
            return ["left", "right"]
        if key in INPUTPLUMBER_AXIS_MAP:
            return [key]
        raise RpcError("ERR_UNKNOWN_STICK", f"Unknown stick '{stick}' (expected left, right, or both)")

    def _busctl_send_button(self, cap: str, pressed: bool) -> None:
        res = self.env.run_cmd(
            [
                "busctl",
                "--system",
                "call",
                self.BUS_DEST,
                self.BUS_PATH,
                self.BUS_IFACE,
                "SendEvent",
                "sv",
                cap,
                "b",
                "true" if pressed else "false",
            ],
            timeout=5.0,
        )
        if res.returncode != 0:
            raise RpcError("ERR_INPUTPLUMBER", f"InputPlumber SendEvent failed: {res.stderr.strip()}")

    def _busctl_send_trigger(self, cap: str, value: float) -> None:
        clamped = max(0.0, min(1.0, float(value)))
        res = self.env.run_cmd(
            [
                "busctl",
                "--system",
                "call",
                self.BUS_DEST,
                self.BUS_PATH,
                self.BUS_IFACE,
                "SendEvent",
                "sv",
                cap,
                "d",
                f"{clamped:.4f}",
            ],
            timeout=5.0,
        )
        if res.returncode != 0:
            raise RpcError("ERR_INPUTPLUMBER", f"InputPlumber trigger SendEvent failed: {res.stderr.strip()}")

    def _busctl_send_stick(self, cap: str, x: float, y: float) -> None:
        cx = max(-1.0, min(1.0, float(x)))
        cy = max(-1.0, min(1.0, float(y)))
        res = self.env.run_cmd(
            [
                "busctl",
                "--system",
                "call",
                self.BUS_DEST,
                self.BUS_PATH,
                self.BUS_IFACE,
                "SendEvent",
                "sv",
                cap,
                "ad",
                "2",
                f"{cx:.4f}",
                f"{cy:.4f}",
            ],
            timeout=5.0,
        )
        if res.returncode != 0:
            raise RpcError("ERR_INPUTPLUMBER", f"InputPlumber stick SendEvent failed: {res.stderr.strip()}")

    def _busctl_send_chord(self, caps: list[str]) -> None:
        res = self.env.run_cmd(
            [
                "busctl",
                "--system",
                "call",
                self.BUS_DEST,
                self.BUS_PATH,
                self.BUS_IFACE,
                "SendButtonChord",
                "as",
                str(len(caps)),
                *caps,
            ],
            timeout=5.0,
        )
        if res.returncode != 0:
            raise RpcError("ERR_INPUTPLUMBER", f"InputPlumber SendButtonChord failed: {res.stderr.strip()}")

    def _persist_active_inputs(self) -> None:
        if self.mode != "player1_composite":
            return
        try:
            if not (self._held_buttons or self._held_triggers or self._active_sticks):
                if self._active_inputs_file.exists():
                    self._active_inputs_file.unlink()
                return
            self._active_inputs_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "buttons": sorted(self._held_buttons),
                "triggers": sorted(self._held_triggers),
                "sticks": sorted(self._active_sticks),
            }
            self._active_inputs_file.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def recover_stale_inputs(self) -> dict[str, list[str]]:
        """Release any InputPlumber buttons/triggers/sticks left active by a prior crash/SIGKILL."""
        recovered: dict[str, list[str]] = {"buttons": [], "triggers": [], "sticks": []}
        if not self._active_inputs_file.is_file():
            return recovered
        try:
            data = json.loads(self._active_inputs_file.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        for btn in data.get("buttons", []):
            try:
                _, cap = self.resolve_capability(str(btn))
                self._busctl_send_button(cap, False)
                recovered["buttons"].append(str(btn))
            except Exception:
                pass
        for trig in data.get("triggers", []):
            try:
                _, cap = self.resolve_capability(str(trig))
                self._busctl_send_trigger(cap, 0.0)
                recovered["triggers"].append(str(trig))
            except Exception:
                pass
        for stk in data.get("sticks", []):
            if stk in INPUTPLUMBER_AXIS_MAP:
                try:
                    self._busctl_send_stick(INPUTPLUMBER_AXIS_MAP[stk], 0.0, 0.0)
                    recovered["sticks"].append(str(stk))
                except Exception:
                    pass
        try:
            self._active_inputs_file.unlink()
        except OSError:
            pass
        return recovered

    def _set_input(self, name: str, active: bool) -> None:
        kind, cap = self.resolve_capability(name)
        key = name.strip().lower()
        with self._io_lock:
            if self.mode != "player1_composite" and kind == "button" and key not in _UINPUT_BTN_CODES:
                raise RpcError(
                    "ERR_UNSUPPORTED_UINPUT_BUTTON",
                    f"Button '{name}' is only supported in player1_composite (InputPlumber) mode",
                )

            # Record active state BEFORE sending so mid-command timeouts/crashes are always cleaned up
            if active:
                if kind == "button":
                    self._held_buttons.add(key)
                else:
                    self._held_triggers.add(key)
                self._persist_active_inputs()

            if self.mode == "player1_composite":
                if kind == "button":
                    self._busctl_send_button(cap, active)
                else:
                    self._busctl_send_trigger(cap, 1.0 if active else 0.0)
            else:
                if kind == "button":
                    self.uinput_pad.set_button(key, active)
                else:
                    self.uinput_pad.set_trigger(key, 1.0 if active else 0.0)

            if not active:
                if kind == "button":
                    self._held_buttons.discard(key)
                else:
                    self._held_triggers.discard(key)
                self._persist_active_inputs()

    def _set_stick(self, stick: str, x: float, y: float) -> None:
        cap = INPUTPLUMBER_AXIS_MAP[stick]
        recentering = x == 0.0 and y == 0.0
        with self._io_lock:
            if not recentering:
                self._active_sticks.add(stick)
                self._persist_active_inputs()
            if self.mode == "player1_composite":
                self._busctl_send_stick(cap, x, y)
            else:
                self.uinput_pad.set_stick(stick, x, y)
            if recentering:
                self._active_sticks.discard(stick)
                self._persist_active_inputs()

    def _sleep_interruptible(self, seconds: float) -> bool:
        """Sleep up to seconds; return True if aborted early."""
        if seconds <= 0:
            return self._abort_event.is_set()
        if self.env.sleep is time.sleep:
            return self._abort_event.wait(seconds)
        # In deterministic mock-clock tests, check abort before/after custom sleep
        if self._abort_event.is_set():
            return True
        self.env.sleep(seconds)
        return self._abort_event.is_set()

    def release_all(self) -> dict[str, Any]:
        """Release EVERY held button, trigger, and stick safely (never raises on cleanup)."""
        with self._io_lock:
            released_buttons: list[str] = []
            released_triggers: list[str] = []
            recentered_sticks: list[str] = []
            for btn in list(self._held_buttons):
                try:
                    self._set_input(btn, False)
                except Exception:
                    self._held_buttons.discard(btn)
                released_buttons.append(btn)
            for trig in list(self._held_triggers):
                try:
                    self._set_input(trig, False)
                except Exception:
                    self._held_triggers.discard(trig)
                released_triggers.append(trig)
            for stk in list(self._active_sticks):
                try:
                    self._set_stick(stk, 0.0, 0.0)
                except Exception:
                    self._active_sticks.discard(stk)
                recentered_sticks.append(stk)
            self._persist_active_inputs()
            return {
                "released_buttons": released_buttons,
                "released_triggers": released_triggers,
                "recentered_sticks": recentered_sticks,
            }

    def automation_stop(self) -> dict[str, Any]:
        """Hard killswitch: aborts running macros/holds and releases every virtual input."""
        self._abort_event.set()
        cleanup = self.release_all()
        return {"aborted": True, **cleanup}

    def set_mode(self, mode: str | None = None, uinput_profile: str = "xbox360") -> dict[str, Any]:
        with self._lock:
            if mode is not None:
                if mode not in ("player1_composite", "virtual_uinput"):
                    raise RpcError("ERR_INVALID_MODE", f"Invalid gamepad mode '{mode}'")
                if mode != self.mode:
                    self.release_all()
                    if mode == "virtual_uinput":
                        self.uinput_pad.profile = uinput_profile
                        self.uinput_pad.open()
                    elif self.uinput_pad.connected:
                        self.uinput_pad.close()
                    self.mode = mode
            return {
                "mode": self.mode,
                "device_path": self.BUS_PATH if self.mode == "player1_composite" else self.uinput_pad.device_path,
                "uinput_connected": self.uinput_pad.connected,
                "uinput_profile": self.uinput_pad.profile,
                "held_buttons": sorted(self._held_buttons),
                "held_triggers": sorted(self._held_triggers),
                "active_sticks": sorted(self._active_sticks),
            }

    def press(
        self,
        buttons: list[str],
        *,
        chord: bool = False,
        hold_ms: int = 110,
        gap_ms: int = 250,
        repeat: int = 1,
        _clear_abort: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(buttons, list) or not buttons or not all(isinstance(b, str) for b in buttons):
            raise RpcError("ERR_INVALID_ARGS", "buttons must be a non-empty list of strings")
        hold_s = max(0.02, min(hold_ms / 1000.0, 10.0))
        gap_s = max(0.0, min(gap_ms / 1000.0, 10.0))
        repeat = max(1, min(int(repeat), 50))
        # Validate all capabilities before executing anything
        resolved = [self.resolve_capability(b) for b in buttons]

        with self._exec_lock:
            if _clear_abort:
                self._abort_event.clear()
            events = 0
            t0 = self.env.clock()
            try:
                for r in range(repeat):
                    if self._abort_event.is_set():
                        break
                    if chord and len(buttons) > 1:
                        if self.mode == "player1_composite" and all(k == "button" for k, _ in resolved):
                            self._busctl_send_chord([cap for _, cap in resolved])
                            events += len(resolved)
                        else:
                            for b in buttons:
                                self._set_input(b, True)
                                events += 1
                            self._sleep_interruptible(hold_s)
                            for b in reversed(buttons):
                                self._set_input(b, False)
                                events += 1
                    else:
                        for idx, b in enumerate(buttons):
                            if self._abort_event.is_set():
                                break
                            self._set_input(b, True)
                            events += 1
                            aborted = self._sleep_interruptible(hold_s)
                            self._set_input(b, False)
                            events += 1
                            if aborted:
                                break
                            if idx < len(buttons) - 1 and gap_s > 0:
                                self._sleep_interruptible(gap_s)
                    if r < repeat - 1 and gap_s > 0 and not self._abort_event.is_set():
                        self._sleep_interruptible(gap_s)
            finally:
                self.release_all()
            return {
                "mode": self.mode,
                "executed_events": events,
                "aborted": self._abort_event.is_set(),
                "elapsed_ms": round((self.env.clock() - t0) * 1000.0, 1),
            }

    def hold(self, buttons: list[str], duration_ms: int = 1000, *, _clear_abort: bool = True) -> dict[str, Any]:
        if not isinstance(buttons, list) or not buttons or not all(isinstance(b, str) for b in buttons):
            raise RpcError("ERR_INVALID_ARGS", "buttons must be non-empty list of strings")
        for b in buttons:
            self.resolve_capability(b)
        dur_s = max(0.02, min(duration_ms / 1000.0, 30.0))
        with self._exec_lock:
            if _clear_abort:
                self._abort_event.clear()
            t0 = self.env.clock()
            try:
                for b in buttons:
                    if self._abort_event.is_set():
                        break
                    self._set_input(b, True)
                if not self._abort_event.is_set():
                    self._sleep_interruptible(dur_s)
            finally:
                self.release_all()
            return {
                "mode": self.mode,
                "buttons": buttons,
                "aborted": self._abort_event.is_set(),
                "elapsed_ms": round((self.env.clock() - t0) * 1000.0, 1),
            }

    def stick(
        self,
        stick: str = "right",
        x: float = 0.0,
        y: float = 0.0,
        duration_ms: int = 1000,
        trajectory: str = "constant",
        steps: int = 20,
        *,
        _clear_abort: bool = True,
    ) -> dict[str, Any]:
        sticks = self.resolve_stick(stick)
        dur_s = max(0.02, min(duration_ms / 1000.0, 30.0))
        if trajectory not in ("constant", "pan_sweep", "circle"):
            raise RpcError("ERR_INVALID_TRAJECTORY", f"Unknown trajectory '{trajectory}'")
        with self._exec_lock:
            if _clear_abort:
                self._abort_event.clear()
            t0 = self.env.clock()
            updates = 0
            try:
                if trajectory == "constant":
                    if not self._abort_event.is_set():
                        for s in sticks:
                            self._set_stick(s, x, y)
                            updates += 1
                        self._sleep_interruptible(dur_s)
                else:
                    n = max(4, min(int(steps), 240))
                    dt = dur_s / n
                    amp_x = x if x != 0.0 else 0.75
                    amp_y = y if y != 0.0 else 0.75
                    for i in range(n):
                        if self._abort_event.is_set():
                            break
                        theta = 2.0 * math.pi * (i / n)
                        if trajectory == "pan_sweep":
                            sx, sy = amp_x * math.sin(theta), 0.0
                        else:
                            sx, sy = amp_x * math.cos(theta), amp_y * math.sin(theta)
                        for s in sticks:
                            self._set_stick(s, sx, sy)
                            updates += 1
                        if self._sleep_interruptible(dt):
                            break
            finally:
                self.release_all()
            return {
                "mode": self.mode,
                "stick": stick,
                "trajectory": trajectory,
                "updates": updates,
                "aborted": self._abort_event.is_set(),
                "elapsed_ms": round((self.env.clock() - t0) * 1000.0, 1),
            }

    def run_macro(
        self,
        steps: list[dict[str, Any]],
        capture_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        wait_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(steps, list) or not steps:
            raise RpcError("ERR_INVALID_ARGS", "steps must be a non-empty list")
        with self._exec_lock:
            self._abort_event.clear()
            completed = 0
            shots: list[dict[str, Any]] = []
            try:
                for step in steps:
                    if self._abort_event.is_set():
                        break
                    if not isinstance(step, dict):
                        raise RpcError("ERR_INVALID_ARGS", "Each macro step must be an object")
                    op = step.get("op")
                    if op == "press":
                        self.press(
                            step.get("buttons", ["a"]),
                            chord=bool(step.get("chord", False)),
                            hold_ms=int(step.get("hold_ms", 110)),
                            gap_ms=int(step.get("gap_ms", 250)),
                            repeat=int(step.get("repeat", 1)),
                            _clear_abort=False,
                        )
                    elif op == "hold":
                        self.hold(
                            step.get("buttons", ["a"]),
                            duration_ms=int(step.get("duration_ms", 500)),
                            _clear_abort=False,
                        )
                    elif op == "stick":
                        self.stick(
                            stick=str(step.get("stick", "right")),
                            x=float(step.get("x", 0.75)),
                            y=float(step.get("y", 0.0)),
                            duration_ms=int(step.get("duration_ms", 1000)),
                            trajectory=str(step.get("trajectory", "constant")),
                            _clear_abort=False,
                        )
                    elif op == "wait_ms":
                        ms = max(0, min(int(step.get("ms", 250)), 60000))
                        self._sleep_interruptible(ms / 1000.0)
                    elif op in ("capture", "shot") and capture_fn is not None:
                        cap = capture_fn({"fmt": step.get("format", "jpeg"), "max_width": step.get("max_width", 1280)})
                        cap["label"] = step.get("label", f"shot_{len(shots) + 1}")
                        shots.append(cap)
                    elif op == "wait_screen_settled" and wait_fn is not None:
                        wait_fn(
                            {
                                "condition": "scene_settled",
                                "timeout_seconds": float(step.get("timeout_s", 15.0)),
                                "settle_seconds": float(step.get("settle_s", 1.5)),
                            }
                        )
                    else:
                        raise RpcError("ERR_UNKNOWN_MACRO_OP", f"Unknown macro op '{op}'")
                    if self._abort_event.is_set():
                        break
                    completed += 1
            finally:
                self.release_all()
            return {
                "steps_completed": completed,
                "steps_total": len(steps),
                "aborted": self._abort_event.is_set(),
                "shots": shots,
            }


# ---------------------------------------------------------------------------
# Screen Capture (PipeWire gamescope on-demand ring + gamescopectl fallback)
# ---------------------------------------------------------------------------


class ScreenCaptureManager:
    """On-demand PipeWire `gamescope` capture (15s idle teardown) + `gamescopectl` fallback."""

    def __init__(self, env: SystemEnv, idle_teardown_seconds: float = 15.0) -> None:
        self.env = env
        self.idle_teardown_seconds = idle_teardown_seconds
        self._lock = threading.Lock()
        self._ring_dir = env.runtime_dir / "steamos-mcp" / "pw-ring"
        self._shots_dir = env.runtime_dir / "steamos-mcp" / "shots"
        self._gst_proc: subprocess.Popen[bytes] | None = None
        self._last_use: float = 0.0
        self._idle_timer: threading.Timer | None = None

    def _schedule_idle_teardown(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        timer = threading.Timer(self.idle_teardown_seconds, self._check_idle_teardown)
        timer.daemon = True
        timer.start()
        self._idle_timer = timer

    def _check_idle_teardown(self) -> None:
        with self._lock:
            if self._gst_proc is not None and (self.env.clock() - self._last_use) >= self.idle_teardown_seconds:
                self.stop_pipewire_stream_locked()

    def stop_pipewire_stream_locked(self) -> None:
        proc = self._gst_proc
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            self._gst_proc = None

    def stop(self) -> None:
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            self.stop_pipewire_stream_locked()

    def _find_gamescope_pw_node_info(self) -> tuple[str | None, int, int]:
        now = self.env.clock()
        cached = getattr(self, "_pw_node_cache", None)
        if cached is not None and (now - cached[0]) < 30.0:
            return cached[1], cached[2], cached[3]
        res = self.env.run_cmd(["pw-dump"], timeout=4.0, env=self.env.gamescope_env())
        if res.returncode != 0 or not res.stdout.strip():
            return None, 0, 0
        try:
            objs = json.loads(res.stdout)
        except json.JSONDecodeError:
            return None, 0, 0
        for obj in objs:
            info = obj.get("info", {})
            props = info.get("props", {})
            if props.get("node.name") == "gamescope":
                nid = str(obj.get("id"))
                w = h = 0
                for fmt_obj in info.get("params", {}).get("EnumFormat", []):
                    sz = fmt_obj.get("size")
                    if isinstance(sz, dict) and sz.get("width") and sz.get("height"):
                        w = int(sz["width"])
                        h = int(sz["height"])
                        break
                self._pw_node_cache = (now, nid, w, h)
                return nid, w, h
        return None, 0, 0

    def _find_gamescope_pw_node(self) -> str | None:
        nid, _, _ = self._find_gamescope_pw_node_info()
        return nid

    def _run_gst_pipeline_locked(self, pipeline: list[str], timeout: float = 5.0) -> CmdResult:
        if self.env.run_cmd is not default_run_cmd:
            return self.env.run_cmd(pipeline, timeout=timeout, env=self.env.gamescope_env())
        try:
            proc = subprocess.Popen(
                pipeline,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.env.gamescope_env(),
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            return CmdResult(returncode=127, stderr=str(exc))
        except OSError as exc:
            return CmdResult(returncode=126, stderr=str(exc))
        self._gst_proc = proc
        try:
            out_b, err_b = proc.communicate(timeout=timeout)
            self._gst_proc = None
            return CmdResult(
                returncode=proc.returncode,
                stdout=out_b.decode("utf-8", errors="replace"),
                stderr=err_b.decode("utf-8", errors="replace"),
                stdout_bytes=out_b,
            )
        except subprocess.TimeoutExpired as exc:
            self.stop_pipewire_stream_locked()
            return CmdResult(returncode=124, stderr=f"gst-launch-1.0 timed out after {timeout}s: {exc}")

    def _capture_pipewire(self, fmt: str, max_width: int) -> tuple[Path, str] | None:
        if shutil.which("gst-launch-1.0") is None:
            return None
        self._ring_dir.mkdir(parents=True, exist_ok=True)
        out_ext = "png" if fmt == "png" else "jpg"
        out_path = self._ring_dir / f"latest.{out_ext}"
        tmp_path = self._ring_dir / f"tmp_{uuid.uuid4().hex[:8]}.{out_ext}"
        node_id, native_w, native_h = self._find_gamescope_pw_node_info()
        target_arg = f"target-object={node_id}" if node_id else "target-object=gamescope"
        scale_stage = ""
        if max_width and max_width > 0 and native_w > max_width and native_h > 0:
            target_h = max(2, int(round(native_h * max_width / native_w)) & ~1)
            scale_stage = f"videoscale ! video/x-raw,width={max_width},height={target_h} !"
        enc = "pngenc snapshot=true" if out_ext == "png" else "jpegenc quality=82 snapshot=true"
        pipeline = [
            "gst-launch-1.0",
            "-q",
            "pipewiresrc",
            target_arg,
            "num-buffers=1",
            "!",
            "videoconvert",
            "!",
            *(scale_stage.split() if scale_stage else []),
            *enc.split(),
            "!",
            "filesink",
            f"location={tmp_path}",
        ]
        res = self._run_gst_pipeline_locked(pipeline, timeout=5.0)
        self._last_use = self.env.clock()
        self._schedule_idle_teardown()
        if res.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 100:
            os.replace(tmp_path, out_path)
            return out_path, "pipewire_gamescope"
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._pw_node_cache = None
        return None

    def _wait_png_iend(self, path: Path, timeout: float = 3.5) -> bool:
        deadline = self.env.clock() + timeout
        while self.env.clock() < deadline:
            try:
                if path.exists() and path.stat().st_size >= len(PNG_IEND):
                    with path.open("rb") as f:
                        f.seek(-len(PNG_IEND), os.SEEK_END)
                        if f.read() == PNG_IEND:
                            return True
            except OSError:
                pass
            self.env.sleep(0.05)
        return False

    def _capture_gamescopectl(self, fmt: str, max_width: int) -> tuple[Path, str]:
        self._shots_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")[:19]
        png_path = self._shots_dir / f"cap_{stamp}.png"
        res = self.env.run_cmd(
            ["gamescopectl", "screenshot", str(png_path)],
            timeout=6.0,
            env=self.env.gamescope_env(),
        )
        if res.returncode != 0 or not self._wait_png_iend(png_path):
            raise RpcError(
                "ERR_SCREEN_CAPTURE",
                f"gamescopectl screenshot failed: {res.stderr.strip() or 'PNG IEND not written'}",
            )
        out_path = png_path
        if fmt == "jpeg" or (max_width and max_width > 0):
            target = png_path.with_suffix(".jpg" if fmt == "jpeg" else ".scaled.png")
            vf = f"scale='min({max_width},iw)':-2" if max_width and max_width > 0 else "null"
            ff_cmd = ["nice", "-n", "10", "ffmpeg", "-loglevel", "error", "-y", "-i", str(png_path), "-vf", vf]
            if fmt == "jpeg":
                ff_cmd.extend(["-q:v", "4", str(target)])
            else:
                ff_cmd.append(str(target))
            ff_res = self.env.run_cmd(ff_cmd, timeout=15.0)
            if ff_res.returncode == 0 and target.exists():
                try:
                    png_path.unlink()
                except OSError:
                    pass
                out_path = target
        self._prune_shots_locked(keep=20)
        return out_path, "gamescopectl"

    def _prune_shots_locked(self, keep: int = 20) -> None:
        try:
            files = sorted(
                (p for p in self._shots_dir.iterdir() if p.is_file()),
                key=lambda p: p.stat().st_mtime,
            )
            for stale in files[:-keep]:
                try:
                    stale.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def capture(
        self,
        *,
        fmt: str = "jpeg",
        max_width: int = 1280,
        prefer_pipewire: bool = True,
    ) -> dict[str, Any]:
        fmt = "png" if fmt == "png" else "jpeg"
        with self._lock:
            path_backend = self._capture_pipewire(fmt, max_width) if prefer_pipewire else None
            if path_backend is None:
                path_backend = self._capture_gamescopectl(fmt, max_width)
            path, backend = path_backend
            raw = path.read_bytes()
        xprop_res = self.env.run_cmd(["xprop", "-root"], timeout=2.0, env=self.env.gamescope_env())
        xprop = parse_xprop_root(xprop_res.stdout) if xprop_res.returncode == 0 else {}
        capture_id = f"cap_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
        return {
            "capture_id": capture_id,
            "backend": backend,
            "format": fmt,
            "mime_type": "image/png" if fmt == "png" else "image/jpeg",
            "remote_path": str(path),
            "size_bytes": len(raw),
            "image_b64": base64.b64encode(raw).decode("ascii"),
            "focused_appid": xprop.get("focused_appid"),
            "steam_ui_focused": xprop.get("steam_ui_focused", False),
        }

    def _luma_grid_16x10(self, img_path: Path) -> list[int]:
        """Downsample captured frame to 16x10 8-bit grayscale via ffmpeg (fallback: byte histogram)."""
        res = self.env.run_cmd(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-i",
                str(img_path),
                "-vf",
                "scale=16:10,format=gray",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            timeout=5.0,
            binary=True,
        )
        if res.returncode == 0 and len(res.stdout_bytes) >= 160:
            return list(res.stdout_bytes[:160])
        raw = img_path.read_bytes()[:160]
        return list(raw) + [0] * max(0, 160 - len(raw))

    @staticmethod
    def grid_mad_pct(a: list[int], b: list[int]) -> float:
        if not a or len(a) != len(b):
            return 100.0
        mad = sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a)
        return round(100.0 * mad / 255.0, 2)

    def wait_change(
        self,
        *,
        condition: str = "scene_settled",
        threshold_pct: float = 3.5,
        settle_seconds: float = 1.5,
        timeout_seconds: float = 30.0,
        poll_interval: float = 0.25,
    ) -> dict[str, Any]:
        if condition not in ("scene_changed", "scene_settled", "not_black"):
            raise RpcError("ERR_INVALID_CONDITION", f"Unsupported condition '{condition}'")
        t0 = self.env.clock()
        deadline = t0 + max(0.5, min(timeout_seconds, 120.0))
        first_grid: list[int] | None = None
        prev_grid: list[int] | None = None
        quiet_since: float | None = None
        last_cap: dict[str, Any] | None = None

        while self.env.clock() < deadline:
            cap = self.capture(fmt="jpeg", max_width=640)
            last_cap = cap
            grid = self._luma_grid_16x10(Path(cap["remote_path"]))
            mean_luma = sum(grid) / len(grid) if grid else 0.0
            now = self.env.clock()

            if first_grid is None:
                first_grid = grid
                prev_grid = grid
                if condition == "not_black" and mean_luma >= 8.0:
                    return {"matched": True, "elapsed_seconds": round(now - t0, 2), "mean_luma": round(mean_luma, 1), "final_capture": cap}
                self.env.sleep(poll_interval)
                continue

            if condition == "not_black" and mean_luma >= 8.0:
                return {"matched": True, "elapsed_seconds": round(now - t0, 2), "mean_luma": round(mean_luma, 1), "final_capture": cap}

            if condition == "scene_changed":
                delta = self.grid_mad_pct(first_grid, grid)
                if delta >= threshold_pct:
                    return {"matched": True, "elapsed_seconds": round(now - t0, 2), "delta_pct": delta, "final_capture": cap}

            if condition == "scene_settled":
                delta = self.grid_mad_pct(prev_grid or grid, grid)
                if delta < threshold_pct:
                    if quiet_since is None:
                        quiet_since = now
                    elif (now - quiet_since) >= settle_seconds:
                        return {"matched": True, "elapsed_seconds": round(now - t0, 2), "delta_pct": delta, "final_capture": cap}
                else:
                    quiet_since = None

            prev_grid = grid
            self.env.sleep(poll_interval)

        return {
            "matched": False,
            "elapsed_seconds": round(self.env.clock() - t0, 2),
            "final_capture": last_cap,
        }


# ---------------------------------------------------------------------------
# Steam Shortcuts, Pre-Flight Validator, VDF Backup & Artwork
# ---------------------------------------------------------------------------


def validate_shortcut_preflight(
    exe: str,
    start_dir: str,
    compat_tool: str = "native",
) -> dict[str, Any]:
    """Glitchless-style pre-flight validator for Steam Non-Steam shortcuts.

    Catches: missing exe, non-executable bit, CRLF in #! scripts, Proton accidentally
    enabled on native Linux .sh/ELF binaries, and native mode on raw Windows PE .exe.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if any(c in exe for c in ("\x00", "\n", "\r", '"')) or any(c in start_dir for c in ("\x00", "\n", "\r", '"')):
        errors.append("exe and start_dir must not contain quotes, newlines, or NUL bytes")
        return {"ok": False, "errors": errors, "warnings": warnings, "binary_kind": "invalid", "resolved_compat_tool": ""}
    exe_path = Path(exe)
    start_path = Path(start_dir) if start_dir else exe_path.parent

    if not exe_path.exists():
        errors.append(f"Executable does not exist: {exe}")
        return {"ok": False, "errors": errors, "warnings": warnings, "binary_kind": "missing", "resolved_compat_tool": ""}
    if not exe_path.is_file():
        errors.append(f"Executable path is not a regular file: {exe}")

    if not start_path.exists() or not start_path.is_dir():
        warnings.append(f"start_dir does not exist or is not a directory: {start_path}")

    header = b""
    try:
        header = exe_path.read_bytes()[:4096]
    except OSError as exc:
        errors.append(f"Cannot read executable header: {exc}")

    binary_kind = "unknown"
    if header.startswith(b"#!"):
        binary_kind = "linux_script"
        if b"\r\n" in header:
            errors.append(f"CRLF line endings detected in shell script '{exe}' (convert to LF with dos2unix/sed)")
    elif header.startswith(b"\x7fELF"):
        binary_kind = "linux_elf"
    elif header.startswith(b"MZ"):
        binary_kind = "windows_pe"

    if binary_kind in ("linux_script", "linux_elf") and not os.access(exe_path, os.X_OK):
        errors.append(f"Executable lacks +x permission (run chmod +x): {exe}")

    norm_compat = "" if compat_tool.strip().lower() in ("", "native", "none") else compat_tool.strip()

    if binary_kind in ("linux_script", "linux_elf"):
        if norm_compat != "":
            errors.append(
                f"Refusing compat_tool='{norm_compat}' on native Linux {binary_kind} '{exe}'. "
                "Use compat_tool='native' so Steam does not call SpecifyCompatTool with Proton on native launchers."
            )
    elif binary_kind == "windows_pe":
        if norm_compat == "":
            errors.append(
                f"Windows PE executable '{exe}' requires a Proton compat_tool (e.g. 'GE-Proton10-4' or 'proton_experimental'), not native."
            )

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "binary_kind": binary_kind,
        "resolved_compat_tool": norm_compat,
    }


def discover_steam_userdata_dirs(steam_dir: Path) -> list[Path]:
    """Auto-discover numeric Steam3 userdata/<id> directories, ordered by MostRecent login then mtime."""
    userdata = steam_dir / "userdata"
    if not userdata.is_dir():
        return []

    most_recent_ids: list[str] = []
    loginusers = steam_dir / "config" / "loginusers.vdf"
    if loginusers.is_file():
        try:
            text = loginusers.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r'"(7656119\d{10})"\s*\{([^}]*)\}', text, re.S):
                steamid64 = int(m.group(1))
                body = m.group(2)
                if re.search(r'"mostrecent"\s+"1"', body, re.IGNORECASE):
                    account_id = steamid64 - STEAMID64_BASE
                    if account_id > 0:
                        most_recent_ids.append(str(account_id))
        except (OSError, ValueError):
            pass

    candidates: list[tuple[int, float, int, Path]] = []
    for entry in userdata.iterdir():
        if not entry.is_dir() or not entry.name.isdigit():
            continue
        uid_int = int(entry.name)
        if uid_int <= 0:
            continue
        priority = 0 if entry.name in most_recent_ids else 1
        config_mtimes: list[float] = []
        for probe in (
            entry / "config" / "localconfig.vdf",
            entry / "config" / "shortcuts.vdf",
        ):
            try:
                if probe.is_file():
                    config_mtimes.append(probe.stat().st_mtime)
            except OSError:
                pass
        if config_mtimes:
            mtime = max(config_mtimes)
        else:
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                mtime = 0.0
        candidates.append((priority, -mtime, uid_int, entry))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in candidates]


def discover_active_steam_userid(steam_dir: Path) -> str | None:
    """Return the active or most recently modified Steam3 numeric userdata ID."""
    dirs = discover_steam_userdata_dirs(steam_dir)
    return dirs[0].name if dirs else None


def backup_shortcuts_vdf(steam_dir: Path, backup_root: Path) -> list[dict[str, Any]]:
    """Back up every discovered userdata/<uid>/config/shortcuts.vdf with timestamp + SHA-256."""
    uid_dirs = discover_steam_userdata_dirs(steam_dir)
    if not uid_dirs:
        return []
    backup_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    backups: list[dict[str, Any]] = []
    for uid_dir in uid_dirs:
        vdf = uid_dir / "config" / "shortcuts.vdf"
        if not vdf.is_file():
            continue
        raw = vdf.read_bytes()
        # Basic binary VDF structural sanity check (header contains 'shortcuts', ends with 0x08 0x08)
        vdf_valid = (len(raw) == 0) or (b"shortcuts\x00" in raw[:64] and raw.endswith(b"\x08\x08"))
        sha = hashlib.sha256(raw).hexdigest()
        dest = backup_root / f"shortcuts_{uid_dir.name}_{stamp}_{sha[:8]}.vdf"
        dest.write_bytes(raw)
        backups.append(
            {
                "uid": uid_dir.name,
                "source": str(vdf),
                "backup_path": str(dest),
                "size_bytes": len(raw),
                "sha256": sha,
                "vdf_structure_valid": vdf_valid,
            }
        )
    return backups


def backup_config_vdf(steam_dir: Path, backup_root: Path) -> dict[str, Any] | None:
    """Back up Steam/config/config.vdf before SpecifyCompatTool mutates CompatToolMapping."""
    cfg_vdf = steam_dir / "config" / "config.vdf"
    if not cfg_vdf.is_file():
        return None
    backup_root.mkdir(parents=True, exist_ok=True)
    raw = cfg_vdf.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    dest = backup_root / f"config_{stamp}_{sha[:8]}.vdf"
    dest.write_bytes(raw)
    return {
        "source": str(cfg_vdf),
        "backup_path": str(dest),
        "size_bytes": len(raw),
        "sha256": sha,
    }


class SteamManager:
    def __init__(self, env: SystemEnv, cdp: SteamCdpClient) -> None:
        self.env = env
        self.cdp = cdp

    def list_apps(self, app_filter: str = "all", query: str | None = None) -> dict[str, Any]:
        js = f"""(async () => {{
          const filter = {json.dumps(app_filter)};
          const query = {json.dumps((query or "").lower())};
          const running = new Set();
          try {{
            for (const r of (SteamUIStore?.RunningApps || [])) running.add(r.appid);
          }} catch {{}}
          const out = [];
          for (const app of (appStore?.allApps || [])) {{
            const isShortcut = app.app_type === 1073741824 || app.BIsShortcut?.();
            const isRunning = running.has(app.appid);
            if (filter === 'shortcuts' && !isShortcut) continue;
            if (filter === 'installed' && !app.installed && !isShortcut) continue;
            if (filter === 'running' && !isRunning) continue;
            if (query && !(app.display_name || '').toLowerCase().includes(query)) continue;
            out.push({{
              appid: app.appid,
              gameid: String(app.m_gameid || app.appid),
              name: app.display_name || '',
              is_shortcut: Boolean(isShortcut),
              installed: Boolean(app.installed),
              running: isRunning,
              playtime_minutes: app.minutes_playtime_forever || 0,
            }});
          }}
          return out;
        }})()"""
        apps = self.cdp.evaluate(js)
        return {
            "count": len(apps or []),
            "active_userid": discover_active_steam_userid(self.env.steam_dir),
            "apps": apps or [],
        }

    def upsert_shortcut(
        self,
        *,
        name: str,
        exe: str,
        start_dir: str = "",
        icon: str = "",
        launch_options: str | None = None,
        compat_tool: str = "native",
        resolution_override: str = "",
        disable_gamescope_framelimit: bool = False,
        skip_preflight: bool = False,
    ) -> dict[str, Any]:
        eff_start_dir = start_dir or str(Path(exe).parent)
        preflight = validate_shortcut_preflight(exe, eff_start_dir, compat_tool)
        if not skip_preflight and not preflight["ok"]:
            raise RpcError("ERR_PREFLIGHT_FAILED", "; ".join(preflight["errors"]), {"preflight": preflight})

        backups = backup_shortcuts_vdf(self.env.steam_dir, self.env.state_dir / "backups" / "shortcuts")
        if not backups:
            # Create empty marker backup info only if userdata exists; warn otherwise
            preflight["warnings"].append("No existing shortcuts.vdf found to back up before mutation.")

        resolved_compat = preflight["resolved_compat_tool"]
        config_backup = (
            backup_config_vdf(self.env.steam_dir, self.env.state_dir / "backups" / "config")
            if resolved_compat
            else None
        )
        js = f"""(async () => {{
          const name = {json.dumps(name)};
          const exe = {json.dumps(exe)};
          const startDir = {json.dumps(eff_start_dir)};
          const icon = {json.dumps(icon)};
          const launchOpts = {json.dumps(launch_options)};
          const compatTool = {json.dumps(resolved_compat)};
          const resOverride = {json.dumps(resolution_override)};

          let existing = null;
          for (const app of (appStore?.allApps || [])) {{
            const isShortcut = app.app_type === 1073741824 || app.BIsShortcut?.();
            if (isShortcut && app.display_name === name) {{ existing = app.appid; break; }}
          }}
          const appid = existing || await SteamClient.Apps.AddShortcut(name, exe, '', '');
          for (let i = 0; i < 50 && !appStore.GetAppOverviewByAppID(appid); i++) {{
            await new Promise(r => setTimeout(r, 100));
          }}
          const ov = appStore.GetAppOverviewByAppID(appid);
          if (!ov) throw Error('Shortcut not registered after AddShortcut: ' + name);

          const quotedExe = exe.startsWith('"') ? exe : '"' + exe + '"';
          const quotedStartDir = startDir.startsWith('"') ? startDir : '"' + startDir + '"';
          await SteamClient.Apps.SetShortcutName(appid, name);
          await SteamClient.Apps.SetShortcutExe(appid, quotedExe);
          await SteamClient.Apps.SetShortcutStartDir(appid, quotedStartDir);
          if (icon) await SteamClient.Apps.SetShortcutIcon(appid, icon);
          if (launchOpts !== null) {{
            await SteamClient.Apps.SetShortcutLaunchOptions(appid, launchOpts);
          }}
          // Only invoke SpecifyCompatTool when an explicit Proton/compat tool is requested.
          // Calling SpecifyCompatTool(appid, "") on a native Linux shortcut triggers Steam's
          // `Tool 0 "" is unknown` (AppError_51) failure on SteamOS.
          if (compatTool) {{
            await SteamClient.Apps.SpecifyCompatTool(appid, compatTool);
          }}
          if (resOverride) await SteamClient.Apps.SetAppResolutionOverride(appid, resOverride);
          return {{
            created: !existing,
            appid,
            gameid: String(ov.m_gameid),
            name,
            exe,
            start_dir: startDir,
            compat_verified: compatTool === '' ? 'native' : compatTool,
            resolution: resOverride ? await SteamClient.Apps.GetResolutionOverrideForApp(appid) : '',
          }};
        }})()"""
        result = self.cdp.evaluate(js)
        return {
            **result,
            "vdf_backups": backups,
            "config_vdf_backup": config_backup,
            "preflight_warnings": preflight["warnings"],
            "disable_gamescope_framelimit_requested": disable_gamescope_framelimit,
        }

    def set_artwork(
        self,
        *,
        appid: int,
        slots: list[dict[str, Any]],
        logo_position: dict[str, Any] | None = None,
        icon_path: str | None = None,
    ) -> dict[str, Any]:
        vdf_backups = (
            backup_shortcuts_vdf(self.env.steam_dir, self.env.state_dir / "backups" / "shortcuts")
            if icon_path
            else []
        )
        pos_obj = logo_position or {"pinnedPosition": "BottomLeft", "nWidthPct": 34, "nHeightPct": 68}
        logo_pos_json = json.dumps({"nVersion": 1, "logoPosition": pos_obj})
        js = f"""(async () => {{
          const appid = {int(appid)};
          const slots = {json.dumps(slots)};
          const iconPath = {json.dumps(icon_path or "")};
          const logoPosJson = {json.dumps(logo_pos_json)};
          const applied = [];
          for (const s of slots) {{
            await SteamClient.Apps.SetCustomArtworkForApp(appid, s.data_b64, s.format, s.slot);
            applied.push(s.slot);
          }}
          if (applied.includes(2)) {{
            await SteamClient.Apps.SetCustomLogoPositionForApp(appid, logoPosJson);
          }}
          if (iconPath) {{
            await SteamClient.Apps.SetShortcutIcon(appid, iconPath);
          }}
          return {{ appid, applied_slots: applied, logo_position_applied: applied.includes(2) }};
        }})()"""
        res = self.cdp.evaluate(js, timeout=45.0)
        if vdf_backups:
            res = {**res, "vdf_backups": vdf_backups}
        return res

    def launch(self, appid: int) -> dict[str, Any]:
        js = f"""(async () => {{
          const ov = appStore.GetAppOverviewByAppID({int(appid)});
          if (!ov) throw Error('Unknown appid: {int(appid)}');
          const gameid = String(ov.m_gameid);
          await SteamClient.Apps.RunGame(gameid, '', -1, 100);
          return {{ appid: {int(appid)}, gameid, name: ov.display_name || '' }};
        }})()"""
        return self.cdp.evaluate(js)

    def _find_appid_pids(self, appid: int) -> list[int]:
        """Find all user PIDs belonging to a SteamLaunch AppId=<appid> tree (reaper + descendants)."""
        roots: set[int] = set()
        children: dict[int, list[int]] = {}
        marker = f"AppId={int(appid)}"
        try:
            entries = os.listdir(self.env.proc_root)
        except OSError:
            return []
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            raw_stat = self.env.read_text(self.env.proc_root / entry / "stat")
            if ")" in raw_stat:
                parts = raw_stat.rsplit(")", 1)[1].split()
                if len(parts) >= 2 and parts[1].isdigit():
                    children.setdefault(int(parts[1]), []).append(pid)
            cmdline = self.env.read_text(self.env.proc_root / entry / "cmdline").replace("\x00", " ")
            if marker in cmdline and ("SteamLaunch" in cmdline or "/reaper " in cmdline):
                roots.add(pid)
        # BFS descendants so child game/wine processes are terminated cleanly alongside reaper
        all_pids: list[int] = []
        queue = list(roots)
        seen: set[int] = set()
        while queue:
            cur = queue.pop(0)
            if cur in seen:
                continue
            seen.add(cur)
            all_pids.append(cur)
            queue.extend(children.get(cur, []))
        return all_pids

    def stop(self, appid: int, force: bool = False) -> dict[str, Any]:
        js = f"""(async () => {{
          const ov = appStore.GetAppOverviewByAppID({int(appid)});
          if (!ov) throw Error('Unknown appid: {int(appid)}');
          const gameid = String(ov.m_gameid);
          await SteamClient.Apps.TerminateApp(gameid, {json.dumps(bool(force))});
          return {{ appid: {int(appid)}, gameid, terminated: true }};
        }})()"""
        res = self.cdp.evaluate(js)
        # Some Non-Steam wrappers/recomps ignore SteamClient.Apps.TerminateApp; verify and signal if lingering.
        signaled: list[int] = []
        if self.env.proc_root == Path("/proc"):
            deadline = self.env.clock() + 2.0
            while self.env.clock() < deadline:
                if not self._find_appid_pids(appid):
                    break
                self.env.sleep(0.25)
            lingering = self._find_appid_pids(appid)
            if lingering:
                for pid in reversed(lingering):
                    try:
                        os.kill(pid, signal.SIGTERM)
                        signaled.append(pid)
                    except OSError:
                        pass
                if force:
                    self.env.sleep(1.5)
                    for pid in reversed(self._find_appid_pids(appid)):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
        if signaled:
            res["fallback_signaled_pids"] = signaled
        return res


# ---------------------------------------------------------------------------
# Zero-Sudo Telemetry, Power Status & Automated Benchmark Runner
# ---------------------------------------------------------------------------


class TelemetryManager:
    def __init__(self, env: SystemEnv, cdp: SteamCdpClient, arbiter: WorkloadArbiter) -> None:
        self.env = env
        self.cdp = cdp
        self.arbiter = arbiter

    def _rapl_snapshot(self) -> dict[str, tuple[int, int]]:
        base = self.env.sysfs_root / "class" / "powercap"
        out: dict[str, tuple[int, int]] = {}
        for key, domain in (
            ("pkg", "intel-rapl:0"),
            ("pkg_mmio", "intel-rapl-mmio:0"),
            ("pp0", "intel-rapl:0:0"),
            ("pp1", "intel-rapl:0:1"),
            ("dram", "intel-rapl:0:2"),
            ("psys", "intel-rapl:1"),
        ):
            e_path = base / domain / "energy_uj"
            m_path = base / domain / "max_energy_range_uj"
            if e_path.exists():
                out[key] = (self.env.read_int(e_path), self.env.read_int(m_path, 1 << 62))
        return out

    def _discover_drm_gpu(self) -> tuple[str, Path] | None:
        """Auto-detect AMD RDNA (amdgpu) or Intel (xe / i915) DRM card in sysfs."""
        drm_root = self.env.sysfs_root / "class" / "drm"
        if not drm_root.is_dir():
            return None
        preferred: list[tuple[int, str, Path]] = []
        try:
            cards = sorted(p for p in drm_root.iterdir() if re.fullmatch(r"card\d+", p.name))
        except OSError:
            return None

        for card in cards:
            dev = card / "device"
            drv = ""
            drv_link = dev / "driver"
            if drv_link.is_symlink():
                try:
                    drv = Path(os.readlink(drv_link)).name.lower()
                except OSError:
                    drv = ""
            if not drv:
                uevent = self.env.read_text(dev / "uevent")
                m = re.search(r"^DRIVER=([a-zA-Z0-9_-]+)", uevent, re.M)
                if m:
                    drv = m.group(1).lower()
            if not drv:
                if (dev / "gpu_busy_percent").exists() or (dev / "pp_dpm_sclk").exists():
                    drv = "amdgpu"
                elif (dev / "tile0" / "gt0").exists():
                    drv = "xe"
                elif (card / "gt" / "gt0").exists() or (card / "gt_cur_freq_mhz").exists():
                    drv = "i915"

            if drv == "amdgpu":
                preferred.append((0, "amdgpu", card))
            elif drv == "xe":
                preferred.append((1, "xe", card))
            elif drv == "i915":
                preferred.append((2, "i915", card))

        if not preferred:
            return None
        preferred.sort(key=lambda item: (item[0], item[2].name))
        return preferred[0][1], preferred[0][2]

    def _read_xe_gt0(self, card: Path | None = None, driver: str = "xe") -> dict[str, Any]:
        eff_card = card or (self.env.sysfs_root / "class" / "drm" / "card0")
        if driver == "i915" and not (eff_card / "device" / "tile0" / "gt0").exists():
            gt_i915 = eff_card / "gt" / "gt0"
            act = self.env.read_int(gt_i915 / "rps_act_freq_mhz") or self.env.read_int(eff_card / "gt_act_freq_mhz")
            mn = self.env.read_int(gt_i915 / "rps_min_freq_mhz") or self.env.read_int(eff_card / "gt_min_freq_mhz")
            mx = self.env.read_int(gt_i915 / "rps_max_freq_mhz") or self.env.read_int(eff_card / "gt_max_freq_mhz")
            idle_ms = self.env.read_int(gt_i915 / "rc6_residency_ms")
            return {
                "gt0_act_mhz": act,
                "gt0_min_mhz": mn,
                "gt0_max_mhz": mx,
                "idle_residency_ms": idle_ms,
                "throttle_reasons": [],
            }

        gt0 = eff_card / "device" / "tile0" / "gt0"
        freq = gt0 / "freq0"
        throttle_dir = freq / "throttle"
        reasons: list[str] = []
        if self.env.read_text(throttle_dir / "status") == "1":
            try:
                for p in sorted(throttle_dir.iterdir()):
                    if p.name.startswith("reason_") and self.env.read_text(p) == "1":
                        reasons.append(p.name[7:])
            except OSError:
                pass
        return {
            "gt0_act_mhz": self.env.read_int(freq / "act_freq"),
            "gt0_min_mhz": self.env.read_int(freq / "min_freq"),
            "gt0_max_mhz": self.env.read_int(freq / "max_freq"),
            "idle_residency_ms": self.env.read_int(gt0 / "gtidle" / "idle_residency_ms"),
            "throttle_reasons": reasons,
        }

    def _read_amdgpu(self, card: Path) -> dict[str, Any]:
        """Read zero-sudo AMD RDNA telemetry (Steam Deck, ROG Ally, Legion Go, Bazzite)."""
        dev = card / "device"
        dpm = parse_amdgpu_pp_dpm_sclk(self.env.read_text(dev / "pp_dpm_sclk"))
        busy_raw = self.env.read_text(dev / "gpu_busy_percent")
        busy_pct = float(int(busy_raw)) if busy_raw.isdigit() else None

        ppt_w: float | None = None
        ppt_cap_w: float | None = None
        temp_c: float | None = None
        hwmon_sclk_mhz: int | None = None
        hwmon_root = dev / "hwmon"
        if hwmon_root.is_dir():
            try:
                hwmons = sorted(p for p in hwmon_root.iterdir() if p.is_dir())
            except OSError:
                hwmons = []
            for hm in hwmons:
                p_uw = self.env.read_int(hm / "power1_average", -1)
                if p_uw < 0:
                    p_uw = self.env.read_int(hm / "power1_input", -1)
                if p_uw >= 0:
                    ppt_w = round(p_uw / 1e6, 2)
                cap_uw = self.env.read_int(hm / "power1_cap", -1)
                if cap_uw > 0:
                    ppt_cap_w = round(cap_uw / 1e6, 2)
                freq_hz = self.env.read_int(hm / "freq1_input", -1)
                if freq_hz > 0:
                    hwmon_sclk_mhz = int(round(freq_hz / 1_000_000.0))
                t_mc = self.env.read_int(hm / "temp1_input", -1)
                if t_mc > 0:
                    temp_c = round(t_mc / 1000.0, 1)
                break

        vram_used_b = self.env.read_int(dev / "mem_info_vram_used", -1)
        vram_total_b = self.env.read_int(dev / "mem_info_vram_total", -1)
        act_mhz = dpm["act_mhz"] if dpm["act_mhz"] is not None else hwmon_sclk_mhz
        return {
            "driver": "amdgpu",
            "card": card.name,
            "sclk_mhz": act_mhz or 0,
            "min_mhz": dpm["min_mhz"] or 0,
            "max_mhz": dpm["max_mhz"] or 0,
            "gpu_busy_pct": busy_pct,
            "ppt_w": ppt_w,
            "ppt_cap_w": ppt_cap_w,
            "temp_c": temp_c,
            "vram_used_mb": round(vram_used_b / (1024 * 1024), 1) if vram_used_b >= 0 else None,
            "vram_total_mb": round(vram_total_b / (1024 * 1024), 1) if vram_total_b >= 0 else None,
        }

    def _read_fdinfo_gpu(self, pid: int | None) -> tuple[dict[str, tuple[int, int]], dict[str, int]]:
        """Read per-process DRM fdinfo counters for Intel (xe/i915) and AMD (amdgpu)."""
        if not pid:
            return {}, {}
        fdinfo_dir = self.env.proc_root / str(pid) / "fdinfo"
        xe_cycles: dict[str, tuple[int, int]] = {}
        engine_ns: dict[str, int] = {}
        try:
            entries = sorted(fdinfo_dir.iterdir())
        except OSError:
            return xe_cycles, engine_ns
        for fpath in entries:
            info: dict[str, str] = {}
            for line in self.env.read_text(fpath).splitlines():
                k, _, v = line.partition(":")
                info[k.strip()] = v.strip()
            drv = info.get("drm-driver", "")
            cid = info.get("drm-client-id")
            if not cid:
                continue
            if drv in ("xe", "i915") and "drm-cycles-rcs" in info and "drm-total-cycles-rcs" in info:
                try:
                    xe_cycles[cid] = (int(info["drm-cycles-rcs"]), int(info["drm-total-cycles-rcs"]))
                except ValueError:
                    pass
            for eng_key in ("drm-engine-gfx", "drm-engine-render"):
                if eng_key in info:
                    m_ns = re.match(r"(\d+)\s*ns", info[eng_key])
                    if m_ns:
                        engine_ns[cid] = int(m_ns.group(1))
                        break
        return xe_cycles, engine_ns

    def _read_cpu_hybrid(self) -> dict[str, Any]:
        cpu_root = self.env.sysfs_root / "devices" / "system" / "cpu"
        freqs: dict[int, float] = {}
        caps: dict[int, float] = {}
        core_indices: list[int] = []
        if cpu_root.is_dir():
            try:
                for p in cpu_root.iterdir():
                    if p.name.startswith("cpu") and p.name[3:].isdigit():
                        core_indices.append(int(p.name[3:]))
            except OSError:
                pass
        if not core_indices:
            core_indices = list(range(16))
        core_indices.sort()

        for i in core_indices:
            f = self.env.read_int(cpu_root / f"cpu{i}" / "cpufreq" / "scaling_cur_freq")
            c = self.env.read_int(cpu_root / f"cpu{i}" / "cpufreq" / "scaling_max_freq")
            if f > 0:
                freqs[i] = round(f / 1000.0, 1)
            if c > 0:
                caps[i] = round(c / 1000.0, 1)

        def _avg(rng: range) -> float | None:
            vals = [freqs[i] for i in rng if i in freqs]
            return round(sum(vals) / len(vals), 1) if vals else None

        temp_c = None
        hwmon = self.env.sysfs_root / "class" / "hwmon"
        if hwmon.exists():
            try:
                hwmons = sorted(hwmon.iterdir())
            except OSError:
                hwmons = []
            for h in hwmons:
                hname = self.env.read_text(h / "name")
                if hname in ("coretemp", "k10temp", "zenpower", "acpitz"):
                    t_raw = self.env.read_int(h / "temp1_input", -1)
                    if t_raw > 0:
                        temp_c = round(t_raw / 1000.0, 1)
                        break

        all_vals = list(freqs.values())
        no_turbo = self.env.read_text(cpu_root / "intel_pstate" / "no_turbo")
        cpufreq_boost = self.env.read_text(cpu_root / "cpufreq" / "boost")
        return {
            "core_count": len(freqs),
            "avg_mhz": round(sum(all_vals) / len(all_vals), 1) if all_vals else None,
            "max_core_mhz": max(all_vals) if all_vals else None,
            "p_cores_0_1_mhz": [freqs[i] for i in HYBRID_CPU_CLUSTERS["p"] if i in freqs],
            "e_cores_2_9_avg_mhz": _avg(HYBRID_CPU_CLUSTERS["e"]),
            "lpe_cores_10_13_avg_mhz": _avg(HYBRID_CPU_CLUSTERS["lpe"]),
            "p_cap_mhz": caps.get(0),
            "e_cap_mhz": caps.get(2),
            "lpe_cap_mhz": caps.get(10),
            "epp": self.env.read_text(cpu_root / "cpu0" / "cpufreq" / "energy_performance_preference"),
            "governor": self.env.read_text(cpu_root / "cpu0" / "cpufreq" / "scaling_governor"),
            "no_turbo": no_turbo,
            "boost": cpufreq_boost or None,
            "temp_pkg_c": temp_c,
        }

    def _read_proc_jiffies(self) -> dict[int, tuple[int, str, str]]:
        out: dict[int, tuple[int, str, str]] = {}
        try:
            entries = os.listdir(self.env.proc_root)
        except OSError:
            return out
        for entry in entries:
            if not entry.isdigit():
                continue
            raw = self.env.read_text(self.env.proc_root / entry / "stat")
            if ")" not in raw:
                continue
            comm = raw[raw.find("(") + 1 : raw.rfind(")")]
            parts = raw.rsplit(")", 1)[1].split()
            if len(parts) < 13:
                continue
            try:
                ticks = int(parts[11]) + int(parts[12])
            except ValueError:
                continue
            cg = self.env.read_text(self.env.proc_root / entry / "cgroup")
            out[int(entry)] = (ticks, comm, cg)
        return out

    def _find_tracked_game_pid(self) -> int | None:
        # 1. Check mangoapp fd link first (exact tracked game PID when MangoHud is active)
        try:
            entries = os.listdir(self.env.proc_root)
        except OSError:
            return None
        reaper_roots: list[int] = []
        children: dict[int, list[int]] = {}
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            comm = self.env.read_text(self.env.proc_root / entry / "comm")
            if comm.startswith("mangoapp"):
                fd_dir = self.env.proc_root / entry / "fd"
                try:
                    for fd in os.listdir(fd_dir):
                        target = os.readlink(fd_dir / fd)
                        m = re.match(r"/proc/(\d+)/fdinfo/", target)
                        if m and int(m.group(1)) != pid:
                            return int(m.group(1))
                except OSError:
                    pass
            raw_stat = self.env.read_text(self.env.proc_root / entry / "stat")
            if ")" in raw_stat:
                parts = raw_stat.rsplit(")", 1)[1].split()
                if len(parts) >= 2 and parts[1].isdigit():
                    children.setdefault(int(parts[1]), []).append(pid)
            cmdline = self.env.read_text(self.env.proc_root / entry / "cmdline").replace("\x00", " ")
            if "SteamLaunch AppId=" in cmdline or ("/reaper " in cmdline and "AppId=" in cmdline):
                reaper_roots.append(pid)

        # 2. Fallback when MangoHud is off: pick deepest descendant of Steam reaper with DRM fdinfo
        if reaper_roots:
            queue = list(reaper_roots)
            seen: set[int] = set()
            descendants: list[int] = []
            while queue:
                cur = queue.pop(0)
                if cur in seen:
                    continue
                seen.add(cur)
                descendants.append(cur)
                queue.extend(children.get(cur, []))
            for cand in reversed(descendants):
                xe_c, eng_ns = self._read_fdinfo_gpu(cand)
                if xe_c or eng_ns:
                    return cand
        return None

    def mangohud_log_session(self, enable: bool) -> bool:
        """Toggle mangoapp CSV session logging over @mangohud without mutating mangohud.config."""
        res = self.env.run_cmd(
            ["mangohudctl", "set", "log_session", "1" if enable else "0"],
            timeout=3.0,
            env=self.env.gamescope_env(),
        )
        return res.returncode == 0

    def _latest_mangohud_csv(self, after_mtime: float) -> Path | None:
        candidates: list[Path] = []
        for folder in (self.env.home_dir, self.env.home_dir / "mangohud_logs", Path("/tmp")):
            if not folder.exists():
                continue
            for p in folder.glob("*.csv"):
                try:
                    if p.stat().st_mtime >= after_mtime:
                        candidates.append(p)
                except OSError:
                    pass
        if not candidates:
            return None
        return max(candidates, key=lambda p: p.stat().st_mtime)

    def _find_battery_sysfs(self) -> Path:
        ps_root = self.env.sysfs_root / "class" / "power_supply"
        if ps_root.is_dir():
            for name in ("BAT0", "BAT1", "BATT"):
                cand = ps_root / name
                if cand.exists():
                    return cand
        return ps_root / "BAT0"

    def perf_sample(
        self,
        *,
        window_seconds: float = 2.0,
        include_mangohud_csv: bool = False,
        game_pid: int | None = None,
    ) -> dict[str, Any]:
        win = max(0.1, min(float(window_seconds), 60.0))
        tracked_pid = game_pid or self._find_tracked_game_pid()
        gpu_detected = self._discover_drm_gpu()
        gpu_driver = gpu_detected[0] if gpu_detected else "none"
        gpu_card = gpu_detected[1] if gpu_detected else None

        csv_start_wall = time.time()
        mango_started = self.mangohud_log_session(True) if include_mangohud_csv else False

        t0 = self.env.clock()
        rapl0 = self._rapl_snapshot()
        xe0 = self._read_xe_gt0(gpu_card, gpu_driver) if gpu_driver in ("xe", "i915", "none") else None
        fd_xe0, fd_ns0 = self._read_fdinfo_gpu(tracked_pid)
        procs0 = self._read_proc_jiffies()

        self.env.sleep(win)

        t1 = self.env.clock()
        dt = max(0.01, t1 - t0)
        rapl1 = self._rapl_snapshot()
        xe1 = self._read_xe_gt0(gpu_card, gpu_driver) if gpu_driver in ("xe", "i915", "none") else None
        amd1 = self._read_amdgpu(gpu_card) if (gpu_driver == "amdgpu" and gpu_card is not None) else None
        fd_xe1, fd_ns1 = self._read_fdinfo_gpu(tracked_pid)
        procs1 = self._read_proc_jiffies()

        if mango_started:
            self.mangohud_log_session(False)

        xprop_res = self.env.run_cmd(["xprop", "-root"], timeout=2.0, env=self.env.gamescope_env())
        compositor = parse_xprop_root(xprop_res.stdout) if xprop_res.returncode == 0 else {}

        # RAPL watts + PL1 MMIO/MSR sync
        rapl_base = self.env.sysfs_root / "class" / "powercap"
        pl1_msr = round(self.env.read_int(rapl_base / "intel-rapl:0" / "constraint_0_power_limit_uw") / 1e6, 2)
        pl1_mmio = round(self.env.read_int(rapl_base / "intel-rapl-mmio:0" / "constraint_0_power_limit_uw") / 1e6, 2)
        bat_base = self._find_battery_sysfs()
        battery_pct = self.env.read_int(bat_base / "capacity", -1)
        battery_status = self.env.read_text(bat_base / "status")

        def _watts(key: str) -> float | None:
            if key in rapl0 and key in rapl1:
                return compute_rapl_watts(rapl0[key][0], rapl1[key][0], rapl1[key][1], dt)
            return None

        pkg_msr_w = _watts("pkg")
        pkg_mmio_w = _watts("pkg_mmio")
        pkg_w = pkg_mmio_w if (pkg_mmio_w is not None and (pkg_msr_w is None or pkg_msr_w == 0.0)) else pkg_msr_w
        power_rapl = {
            "pkg_w": pkg_w,
            "pkg_mmio_w": pkg_mmio_w,
            "cpu_core_pp0_w": _watts("pp0"),
            "gpu_uncore_pp1_w": _watts("pp1"),
            "dram_w": _watts("dram"),
            "psys_w": _watts("psys"),
            "pl1_msr_w": pl1_msr,
            "pl1_mmio_w": pl1_mmio,
            "pl1_synced": (pl1_mmio == 0.0) or (abs(pl1_msr - pl1_mmio) < 0.5),
            "battery_pct": battery_pct,
            "battery_status": battery_status,
        }

        xe_fd_busy = compute_xe_fdinfo_busy_pct(fd_xe0, fd_xe1) if (fd_xe0 and fd_xe1) else None
        ns_fd_busy = compute_amdgpu_fdinfo_busy_pct(fd_ns0, fd_ns1, dt) if (fd_ns0 and fd_ns1) else None

        gpu_xe: dict[str, Any] | None = None
        gpu_amd: dict[str, Any] | None = None
        if amd1 is not None:
            amd1["gfx_fdinfo_busy_pct"] = ns_fd_busy
            gpu_amd = amd1
            unified_gpu = {
                "vendor": "amd",
                "driver": "amdgpu",
                "card": amd1["card"],
                "act_mhz": amd1["sclk_mhz"],
                "min_mhz": amd1["min_mhz"],
                "max_mhz": amd1["max_mhz"],
                "busy_pct": amd1["gpu_busy_pct"] if amd1["gpu_busy_pct"] is not None else ns_fd_busy,
                "fdinfo_busy_pct": ns_fd_busy,
                "power_w": amd1["ppt_w"],
                "power_cap_w": amd1["ppt_cap_w"],
                "temp_c": amd1["temp_c"],
                "vram_used_mb": amd1["vram_used_mb"],
                "vram_total_mb": amd1["vram_total_mb"],
                "throttle_reasons": [],
            }
            gpu_xe = {
                "gt0_act_mhz": 0,
                "gt0_min_mhz": 0,
                "gt0_max_mhz": 0,
                "rcs_busy_pct": None,
                "gt_c6_residency_pct": 0.0,
                "throttle_reasons": [],
            }
        else:
            assert xe0 is not None and xe1 is not None
            c6_pct = round(
                min(100.0, max(0.0, 100.0 * (xe1["idle_residency_ms"] - xe0["idle_residency_ms"]) / (dt * 1000.0))),
                1,
            )
            eff_rcs_busy = xe_fd_busy if xe_fd_busy is not None else ns_fd_busy
            gpu_xe = {
                "gt0_act_mhz": xe1["gt0_act_mhz"],
                "gt0_min_mhz": xe1["gt0_min_mhz"],
                "gt0_max_mhz": xe1["gt0_max_mhz"],
                "rcs_busy_pct": eff_rcs_busy,
                "gt_c6_residency_pct": c6_pct,
                "throttle_reasons": xe1["throttle_reasons"],
            }
            unified_gpu = {
                "vendor": "intel" if gpu_driver in ("xe", "i915") else "unknown",
                "driver": gpu_driver,
                "card": gpu_card.name if gpu_card is not None else None,
                "act_mhz": xe1["gt0_act_mhz"],
                "min_mhz": xe1["gt0_min_mhz"],
                "max_mhz": xe1["gt0_max_mhz"],
                "busy_pct": eff_rcs_busy,
                "fdinfo_busy_pct": eff_rcs_busy,
                "power_w": power_rapl["gpu_uncore_pp1_w"],
                "power_cap_w": pl1_msr if pl1_msr > 0 else None,
                "temp_c": None,
                "vram_used_mb": None,
                "vram_total_mb": None,
                "throttle_reasons": xe1["throttle_reasons"],
            }

        unified_power = {
            "source": "intel_rapl" if pkg_w is not None else ("amdgpu_hwmon" if (gpu_amd and gpu_amd["ppt_w"] is not None) else "none"),
            "pkg_w": pkg_w if pkg_w is not None else (gpu_amd["ppt_w"] if gpu_amd else None),
            "cap_w": pl1_msr if pl1_msr > 0 else (gpu_amd["ppt_cap_w"] if gpu_amd else None),
            "battery_pct": battery_pct,
            "battery_status": battery_status,
        }

        clk_tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        thieves: list[dict[str, Any]] = []
        for pid, (ticks1, comm, cg) in procs1.items():
            if pid == tracked_pid or pid not in procs0:
                continue
            pct = 100.0 * (ticks1 - procs0[pid][0]) / clk_tck / dt
            if pct >= 5.0 and comm not in ("gamescope", "gamescope-wl", "steamwebhelper") and not comm.startswith("mangoapp"):
                thieves.append({"pid": pid, "comm": comm, "cgroup": cg, "cpu_pct": round(pct, 1)})
        thieves.sort(key=lambda x: x["cpu_pct"], reverse=True)

        mangohud_metrics = None
        if mango_started:
            csv_file = self._latest_mangohud_csv(csv_start_wall)
            if csv_file is not None:
                mangohud_metrics = parse_mangohud_csv(csv_file.read_text(encoding="utf-8", errors="replace"))

        flags: list[str] = []
        if any(t["comm"] in ROGUE_COMPILER_NAMES for t in thieves):
            flags.append("ROGUE_BG_BUILD_STARVING_TDP")
        if gpu_xe and "pl1" in gpu_xe["throttle_reasons"]:
            flags.append("GPU_PL1_THROTTLED")
        if not power_rapl["pl1_synced"]:
            flags.append("RAPL_MMIO_MSR_DESYNC")

        cpu_info = self._read_cpu_hybrid()
        out_payload: dict[str, Any] = {
            "window_seconds": round(dt, 2),
            "compositor": compositor,
            "power": unified_power,
            "power_rapl": power_rapl,
            "gpu": unified_gpu,
            "gpu_xe": gpu_xe,
            "cpu": cpu_info,
            "cpu_hybrid": cpu_info,
            "tracked_game_pid": tracked_pid,
            "cpu_thieves": thieves[:10],
            "mangohud": mangohud_metrics,
            "diagnosis_flags": flags,
        }
        if gpu_amd is not None:
            out_payload["gpu_amd"] = gpu_amd
        return out_payload

    def power_status(
        self,
        *,
        action: str = "get",
        appid: str = "default",
        tdp_watts: int | None = None,
        epp: str | None = None,
        cpu_boost: bool | None = None,
        smart_boost: bool | None = None,
    ) -> dict[str, Any]:
        rapl_base = self.env.sysfs_root / "class" / "powercap"
        pl1_msr = round(self.env.read_int(rapl_base / "intel-rapl:0" / "constraint_0_power_limit_uw") / 1e6, 2)
        pl2_msr = round(self.env.read_int(rapl_base / "intel-rapl:0" / "constraint_1_power_limit_uw") / 1e6, 2)
        pl1_mmio = round(self.env.read_int(rapl_base / "intel-rapl-mmio:0" / "constraint_0_power_limit_uw") / 1e6, 2)
        gpu_detected = self._discover_drm_gpu()
        gpu_driver = gpu_detected[0] if gpu_detected else "none"
        gpu_card = gpu_detected[1] if gpu_detected else None
        gt0 = self._read_xe_gt0(gpu_card, gpu_driver) if gpu_driver in ("xe", "i915", "none") else None
        amd_gpu = self._read_amdgpu(gpu_card) if (gpu_driver == "amdgpu" and gpu_card is not None) else None
        cpu = self._read_cpu_hybrid()

        sm_res = self.env.run_cmd(
            ["busctl", "--user", "introspect", "com.steampowered.SteamOSManager1", "/com/steampowered/SteamOSManager1"],
            timeout=2.0,
        )
        has_steamos_tdp = "TdpLimit1" in sm_res.stdout
        if has_steamos_tdp:
            backend = "steamos_manager_amd"
        elif gpu_driver == "amdgpu":
            backend = "amdgpu_hwmon"
        else:
            backend = "simpledeckytdp_intel_rapl"

        applied: dict[str, Any] = {}
        if action in ("set_game_profile", "set_transient"):
            if tdp_watts is not None:
                lo, hi = (3, 30) if (has_steamos_tdp or gpu_driver == "amdgpu") else (8, 50)
                if not (lo <= int(tdp_watts) <= hi):
                    raise RpcError("ERR_TDP_OUT_OF_RANGE", f"tdp_watts={tdp_watts} outside [{lo}, {hi}]")
            if has_steamos_tdp and tdp_watts is not None:
                set_res = self.env.run_cmd(
                    [
                        "busctl",
                        "--user",
                        "set-property",
                        "com.steampowered.SteamOSManager1",
                        "/com/steampowered/SteamOSManager1",
                        "com.steampowered.SteamOSManager1.TdpLimit1",
                        "TDPLimit",
                        "u",
                        str(int(tdp_watts)),
                    ],
                    timeout=3.0,
                )
                applied["steamos_manager_tdp"] = {
                    "ok": set_res.returncode == 0,
                    "tdp_watts": int(tdp_watts),
                    "stderr": set_res.stderr.strip() or None,
                }
            elif not has_steamos_tdp:
                profile_patch: dict[str, Any] = {}
                if tdp_watts is not None:
                    profile_patch["tdp"] = int(tdp_watts)
                if cpu_boost is not None:
                    profile_patch["cpuBoost"] = bool(cpu_boost)
                if smart_boost is not None:
                    profile_patch["smartBoost"] = bool(smart_boost)
                if epp is not None:
                    profile_patch["epp"] = epp
                if profile_patch:
                    js = f"""(async () => {{
                      const store = window.__SIMPLE_DECKY_TDP_STORE__ || window.reduxStore;
                      if (store?.dispatch) {{
                        store.dispatch({{ type: 'settings/updateTdpProfiles', payload: {{ [{json.dumps(str(appid))}]: {json.dumps(profile_patch)} }} }});
                        return {{ redux_dispatched: true }};
                      }}
                      return {{ redux_dispatched: false }};
                    }})()"""
                    try:
                        applied["redux"] = self.cdp.evaluate(js, timeout=10.0)
                    except RpcError as exc:
                        applied["redux_error"] = exc.message
                applied["requested_patch"] = profile_patch

        resp: dict[str, Any] = {
            "backend": backend,
            "pl1_msr_w": pl1_msr,
            "pl2_msr_w": pl2_msr,
            "pl1_mmio_w": pl1_mmio,
            "pl1_synced": (pl1_mmio == 0.0) or (abs(pl1_msr - pl1_mmio) < 0.5),
            "gpu_driver": gpu_driver,
            "gpu_xe": gt0,
            "cpu": cpu,
            "cpu_hybrid": cpu,
            "arbiter": self.arbiter.status(),
            "applied": applied or None,
        }
        if amd_gpu is not None:
            resp["gpu_amd"] = amd_gpu
            resp["ppt_w"] = amd_gpu["ppt_w"]
            resp["ppt_cap_w"] = amd_gpu["ppt_cap_w"]
        return resp

    def bench_run(
        self,
        *,
        label: str,
        measure_seconds: float = 15.0,
        gamepad: GamepadController | None = None,
        screen: ScreenCaptureManager | None = None,
        macro_steps: list[dict[str, Any]] | None = None,
        shader_cache_dir: str | None = None,
        capture_screenshots: bool = True,
    ) -> dict[str, Any]:
        dur = max(1.0, min(float(measure_seconds), 300.0))

        def _dir_kb(path_str: str | None) -> int | None:
            if not path_str:
                return None
            p = Path(path_str)
            if not p.exists():
                return 0
            total = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            return total // 1024

        cache_before = _dir_kb(shader_cache_dir)
        shots: list[dict[str, Any]] = []
        if capture_screenshots and screen is not None:
            try:
                shot_pre = screen.capture(fmt="jpeg", max_width=1280)
                shot_pre["phase"] = "before"
                shots.append(shot_pre)
            except RpcError:
                pass

        # Optionally run camera/walk macro concurrently with telemetry sampling
        macro_result: dict[str, Any] | None = None
        if macro_steps and gamepad is not None:
            macro_thread_res: dict[str, Any] = {}

            def _run_m() -> None:
                try:
                    macro_thread_res["result"] = gamepad.run_macro(macro_steps)
                except Exception as exc:
                    macro_thread_res["error"] = str(exc)

            t = threading.Thread(target=_run_m, daemon=True)
            t.start()
            sample = self.perf_sample(window_seconds=dur, include_mangohud_csv=True)
            t.join(timeout=dur + 10.0)
            macro_result = macro_thread_res
        else:
            sample = self.perf_sample(window_seconds=dur, include_mangohud_csv=True)

        if capture_screenshots and screen is not None:
            try:
                shot_post = screen.capture(fmt="jpeg", max_width=1280)
                shot_post["phase"] = "after"
                shots.append(shot_post)
            except RpcError:
                pass

        cache_after = _dir_kb(shader_cache_dir)
        cache_growth = (cache_after - cache_before) if (cache_before is not None and cache_after is not None) else None
        cold_cache_warning = bool(cache_growth is not None and cache_growth > 64)

        bundle_dir = self.env.state_dir / "benchmarks"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        safe_label = re.sub(r"[^a-zA-Z0-9._-]+", "_", label)[:64]
        summary_path = bundle_dir / f"{safe_label}_{stamp}.json"
        result = {
            "label": label,
            "timestamp_cst": cst_now_iso(),
            "measure_seconds": dur,
            "telemetry": sample,
            "macro": macro_result,
            "shader_cache_kb_before": cache_before,
            "shader_cache_kb_after": cache_after,
            "shader_cache_growth_kb": cache_growth,
            "cold_shader_compile_warning": cold_cache_warning,
            "screenshots": [{k: v for k, v in s.items() if k != "image_b64"} for s in shots],
            "summary_path": str(summary_path),
        }
        summary_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
        return {**result, "screenshots_full": shots}


# ---------------------------------------------------------------------------
# Shader Cache Hygiene Auditor & Safe Save Backup / Swap
# ---------------------------------------------------------------------------


def audit_shader_cache(
    launcher_path: str | None = None,
    cache_dir: str | None = None,
    home_dir: Path | None = None,
    *,
    expected_vk_icd: str | None = None,
    recommended_max_size: str = "10G",
    check_cpu_pinning: bool = False,
) -> dict[str, Any]:
    """Audit a launcher script and/or Mesa shader cache for per-game isolation, cache limits, and layer hygiene."""
    checks: list[dict[str, Any]] = []
    suggested_exports: list[str] = []
    script_text = ""
    home = home_dir or Path.home()

    if launcher_path:
        lp = Path(launcher_path)
        if not lp.is_file():
            return {"ok": False, "checks": [{"rule": "launcher_exists", "status": "fail", "detail": f"Missing {launcher_path}"}]}
        raw_bytes = lp.read_bytes()
        if b"\r\n" in raw_bytes:
            checks.append({"rule": "lf_line_endings", "status": "fail", "detail": "CRLF line endings found"})
        else:
            checks.append({"rule": "lf_line_endings", "status": "pass", "detail": "LF line endings"})
        script_text = raw_bytes.decode("utf-8", errors="replace")

        # Rule 1: Isolated MESA_SHADER_CACHE_DIR (avoid 1 GiB global eviction trap)
        m_dir = re.search(r"MESA_SHADER_CACHE_DIR=[\"']?([^\s\"']+)", script_text)
        if m_dir and "mesa_shader_cache_db" not in m_dir.group(1):
            checks.append({"rule": "isolated_mesa_cache_dir", "status": "pass", "detail": m_dir.group(1)})
            if cache_dir is None:
                resolved = m_dir.group(1)
                var_map: dict[str, str] = {
                    "HOME": str(home),
                    "BASE": str(lp.parent),
                    "DIR": str(lp.parent),
                    "SCRIPT_DIR": str(lp.parent),
                    "APP_DIR": str(lp.parent),
                    "ROOT": str(lp.parent),
                }
                for m_var in re.finditer(r"^(?:export\s+)?([A-Z_][A-Z0-9_]*)=[\"']?([^\"'\n$]+)[\"']?$", script_text, re.M):
                    var_map[m_var.group(1)] = m_var.group(2).strip()
                for k, v in var_map.items():
                    resolved = resolved.replace(f"${{{k}}}", v).replace(f"${k}", v)
                cache_dir = resolved
        else:
            checks.append(
                {
                    "rule": "isolated_mesa_cache_dir",
                    "status": "fail",
                    "detail": "Missing per-game MESA_SHADER_CACHE_DIR (risks global Mesa cache eviction)",
                }
            )
            suggested_exports.append('export MESA_SHADER_CACHE_DIR="$HOME/.cache/mesa-games/<game-slug>"')

        # Rule 2: MESA_SHADER_CACHE_MAX_SIZE + MESA_DISK_CACHE_SINGLE_FILE
        has_size = bool(re.search(r"MESA_SHADER_CACHE_MAX_SIZE=", script_text))
        has_single = "MESA_DISK_CACHE_SINGLE_FILE=1" in script_text
        if has_size and has_single:
            checks.append({"rule": "mesa_cache_size_and_single_file", "status": "pass", "detail": "MAX_SIZE and SINGLE_FILE=1 set"})
        else:
            checks.append(
                {
                    "rule": "mesa_cache_size_and_single_file",
                    "status": "warn",
                    "detail": f"MAX_SIZE={'yes' if has_size else 'no'}, SINGLE_FILE=1={'yes' if has_single else 'no'}",
                }
            )
            if not has_size:
                suggested_exports.append(f"export MESA_SHADER_CACHE_MAX_SIZE={recommended_max_size}")
            if not has_single:
                suggested_exports.append("export MESA_DISK_CACHE_SINGLE_FILE=1")

        # Rule 3: Optional VK_DRIVER_FILES / Mesa ICD verification
        m_vk = re.search(r"VK_DRIVER_FILES=[\"']?([^\s\"']+)", script_text)
        if expected_vk_icd:
            if m_vk and expected_vk_icd in m_vk.group(1):
                checks.append({"rule": "vk_driver_icd", "status": "pass", "detail": m_vk.group(1)})
            else:
                checks.append(
                    {
                        "rule": "vk_driver_icd",
                        "status": "warn",
                        "detail": f"VK_DRIVER_FILES={m_vk.group(1) if m_vk else 'unset'} (expected '{expected_vk_icd}')",
                    }
                )
                suggested_exports.append(f'export VK_DRIVER_FILES="{expected_vk_icd}"')
        elif m_vk:
            checks.append({"rule": "vk_driver_icd", "status": "pass", "detail": m_vk.group(1)})

        # Rule 4: Vulkan layer hygiene on native Linux scripts
        cleans_layers = ("unset" in script_text and "VK_LOADER_LAYERS_ENABLE" in script_text) or (
            "VK_LOADER_LAYERS_ENABLE=" not in script_text
        )
        forces_layer = bool(re.search(r"^(?:export\s+)?VK_LOADER_LAYERS_ENABLE=.+$", script_text, re.M)) and not (
            "unset" in script_text and "VK_LOADER_LAYERS_ENABLE" in script_text
        )
        disables_fossilize = "DISABLE_VK_LAYER_VALVE_steam_fossilize_1=1" in script_text
        if cleans_layers and not forces_layer:
            checks.append(
                {
                    "rule": "vulkan_layer_hygiene",
                    "status": "pass",
                    "detail": f"Clean layer env (disables_fossilize={disables_fossilize})",
                }
            )
        else:
            checks.append(
                {
                    "rule": "vulkan_layer_hygiene",
                    "status": "fail",
                    "detail": f"Forced VK_LOADER_LAYERS_ENABLE without cleanup (disables_fossilize={disables_fossilize})",
                }
            )
            suggested_exports.append("unset VK_ADD_LAYER_PATH VK_LOADER_LAYERS_ENABLE")
            if not disables_fossilize:
                suggested_exports.append("export DISABLE_VK_LAYER_VALVE_steam_fossilize_1=1")

        # Rule 5: Optional hybrid CPU pinning check
        if check_cpu_pinning:
            has_pin = bool(re.search(r"\btaskset\s+-c\b", script_text))
            checks.append(
                {
                    "rule": "hybrid_cpu_pinning",
                    "status": "pass" if has_pin else "warn",
                    "detail": "CPU affinity pinned via taskset" if has_pin else "No taskset -c affinity mask found",
                }
            )

    # Rule 6: Inspect cache directory contents (size & foreign vulkan_pipelines.bin)
    cache_stats: dict[str, Any] | None = None
    if cache_dir:
        cpath = Path(cache_dir)
        if cpath.exists():
            files = [p for p in cpath.rglob("*") if p.is_file()]
            total_bytes = sum(p.stat().st_size for p in files)
            foreign_pipelines = [str(p) for p in files if p.name == "vulkan_pipelines.bin"]
            cache_stats = {
                "path": str(cpath),
                "file_count": len(files),
                "size_mb": round(total_bytes / (1024 * 1024), 2),
                "foreign_vulkan_pipelines": foreign_pipelines,
            }
            if foreign_pipelines:
                checks.append(
                    {
                        "rule": "no_foreign_vulkan_pipelines",
                        "status": "warn",
                        "detail": f"Found foreign pipeline caches: {foreign_pipelines}",
                    }
                )
            else:
                checks.append({"rule": "cache_dir_present", "status": "pass", "detail": f"{cache_stats['size_mb']} MiB across {len(files)} files"})
        else:
            checks.append({"rule": "cache_dir_present", "status": "warn", "detail": f"Cache dir does not exist yet: {cpath}"})

    has_fail = any(c["status"] == "fail" for c in checks)
    return {
        "ok": not has_fail,
        "launcher_path": launcher_path,
        "cache_stats": cache_stats,
        "checks": checks,
        "suggested_env_snippet": "\n".join(suggested_exports) if suggested_exports else None,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class SaveManager:
    def __init__(self, env: SystemEnv) -> None:
        self.env = env
        self.vault_root = env.state_dir / "save-vault"

    def inspect(self, save_dir: str) -> dict[str, Any]:
        root = Path(save_dir)
        if not root.exists():
            raise RpcError("ERR_SAVE_DIR_MISSING", f"Save directory does not exist: {save_dir}")
        files = []
        sync_conflicts = []
        nested_title_ids = []
        title_id_re = re.compile(r"^[0-9a-fA-F]{16}$")

        for p in sorted(root.rglob("*")):
            rel = str(p.relative_to(root))
            if p.is_dir():
                if title_id_re.match(p.name) and title_id_re.match(p.parent.name):
                    nested_title_ids.append(rel)
                continue
            if ".sync-conflict-" in p.name:
                sync_conflicts.append(rel)
            st = p.stat()
            files.append(
                {
                    "rel_path": rel,
                    "size_bytes": st.st_size,
                    "sha256": _sha256_file(p),
                    "mtime_cst": cst_now_iso(datetime.fromtimestamp(st.st_mtime, tz=UTC)),
                }
            )
        return {
            "save_dir": str(root),
            "file_count": len(files),
            "files": files,
            "nested_title_id_bugs": nested_title_ids,
            "sync_conflicts": sync_conflicts,
        }

    def backup(
        self,
        *,
        save_dir: str,
        game_slug: str,
        label: str = "backup",
        allow_live_read: bool = False,
        game_active: bool = False,
    ) -> dict[str, Any]:
        if game_active and not allow_live_read:
            raise RpcError(
                "ERR_GAME_RUNNING",
                "Refusing save backup while game is active (risk of torn save); pass allow_live_read=true to override.",
            )
        root = Path(save_dir)
        if not root.exists() or not root.is_dir():
            raise RpcError("ERR_SAVE_DIR_MISSING", f"Save directory missing: {save_dir}")

        safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", game_slug)[:48]
        safe_label = re.sub(r"[^a-zA-Z0-9._-]+", "_", label)[:48]
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")[:19]
        dest_dir = self.vault_root / safe_slug
        dest_dir.mkdir(parents=True, exist_ok=True)
        archive_path = dest_dir / f"{safe_label}_{stamp}.tar.gz"

        manifest_files: list[dict[str, Any]] = []
        with tarfile.open(archive_path, "w:gz") as tar:
            for p in sorted(root.rglob("*")):
                if p.is_file():
                    rel = str(p.relative_to(root))
                    tar.add(p, arcname=rel)
                    manifest_files.append({"rel_path": rel, "size_bytes": p.stat().st_size, "sha256": _sha256_file(p)})

        archive_sha = _sha256_file(archive_path)
        manifest = {
            "game_slug": safe_slug,
            "label": safe_label,
            "timestamp_cst": cst_now_iso(),
            "source_save_dir": str(root),
            "archive_path": str(archive_path),
            "archive_sha256": archive_sha,
            "file_count": len(manifest_files),
            "files": manifest_files,
        }
        manifest_path = archive_path.with_suffix(".manifest.json")
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return {**manifest, "manifest_path": str(manifest_path)}

    def _validate_swap_paths(self, target: Path, src: Path) -> tuple[Path, Path]:
        if target.is_symlink():
            raise RpcError("ERR_UNSAFE_SAVE_DIR", f"Refusing save_swap on symlink save_dir: {target}")
        target_res = target.resolve()
        src_res = src.resolve()
        home_res = self.env.home_dir.resolve()
        forbidden = {
            Path("/").resolve(),
            Path("/home").resolve(),
            Path("/tmp").resolve(),
            Path("/var").resolve(),
            Path("/usr").resolve(),
            Path("/etc").resolve(),
            Path("/run").resolve(),
            home_res,
            (self.env.home_dir / ".local").resolve(),
            (self.env.home_dir / ".config").resolve(),
            (self.env.home_dir / ".ssh").resolve(),
            self.env.steam_dir.resolve(),
            self.env.state_dir.resolve(),
            self.vault_root.resolve(),
        }
        if target_res in forbidden or home_res.is_relative_to(target_res):
            raise RpcError("ERR_UNSAFE_SAVE_DIR", f"Refusing destructive save_swap on protected path: {target}")
        if target_res == src_res or src_res.is_relative_to(target_res):
            raise RpcError("ERR_UNSAFE_SAVE_DIR", "source_path must not be equal to or inside save_dir")
        return target_res, src_res

    def swap(
        self,
        *,
        save_dir: str,
        source_path: str,
        game_slug: str,
        preserve_files: list[str] | None = None,
        ephemeral_bench_save: bool = False,
        game_active: bool = False,
    ) -> dict[str, Any]:
        if game_active:
            raise RpcError("ERR_GAME_RUNNING", "Refusing save_swap while game is running")
        target = Path(save_dir)
        src = Path(source_path)
        if not target.exists() or not target.is_dir():
            raise RpcError("ERR_SAVE_DIR_MISSING", f"Target save_dir missing: {save_dir}")
        if not src.exists():
            raise RpcError("ERR_SOURCE_MISSING", f"Replacement save source missing: {source_path}")
        target_res, _ = self._validate_swap_paths(target, src)

        if preserve_files is not None:
            for pf in preserve_files:
                cand = (target_res / pf).resolve()
                if not cand.is_relative_to(target_res):
                    raise RpcError("ERR_UNSAFE_ARCHIVE", f"preserve_files entry escapes save_dir: {pf!r}")

        if src.is_symlink() or (src.is_dir() and any(p.is_symlink() for p in src.rglob("*"))):
            raise RpcError("ERR_UNSAFE_ARCHIVE", f"Symlinks are forbidden in save_swap source: {source_path}")

        # 1. Mandatory SHA-256 backup BEFORE touching target
        backup_info = self.backup(
            save_dir=save_dir,
            game_slug=game_slug,
            label="pre_swap",
            allow_live_read=True,
            game_active=False,
        )

        # 2. Stash preserved local config files (option.sav, config.sav, etc.)
        preserve_names = set(preserve_files if preserve_files is not None else DEFAULT_PRESERVE_SAVE_FILES)
        preserved_data: dict[str, bytes] = {}
        for p in sorted(target.rglob("*")):
            if p.is_file() and not p.is_symlink() and (p.name in preserve_names or str(p.relative_to(target)) in preserve_names):
                preserved_data[str(p.relative_to(target))] = p.read_bytes()

        # 3. Stage incoming source into a temp dir first to verify no path traversal / nested title ID bug
        with tempfile.TemporaryDirectory(prefix="steamos-save-stage-") as tmp:
            stage = Path(tmp)
            stage_res = stage.resolve()
            if src.is_dir():
                shutil.copytree(src, stage, symlinks=False, dirs_exist_ok=True)
            elif tarfile.is_tarfile(src):
                with tarfile.open(src, "r:*") as tar:
                    for member in tar.getmembers():
                        if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                            raise RpcError(
                                "ERR_UNSAFE_ARCHIVE",
                                f"Archive contains forbidden symlink/hardlink/special entry: {member.name}",
                            )
                        mpath = (stage / member.name).resolve()
                        if not mpath.is_relative_to(stage_res):
                            raise RpcError("ERR_UNSAFE_ARCHIVE", f"Archive path traversal blocked: {member.name}")
                    tar.extractall(stage, filter="data")
            else:
                shutil.copy2(src, stage / src.name)

            # Check for accidental nested Title ID directory (e.g. target ends in 0100... and stage also contains 0100...)
            title_id_re = re.compile(r"^[0-9a-fA-F]{16}$")
            if title_id_re.match(target.name):
                nested = stage / target.name
                if nested.is_dir():
                    raise RpcError(
                        "ERR_NESTED_TITLE_ID",
                        f"Incoming save contains nested Title-ID folder '{target.name}' inside '{target}'. Refusing swap.",
                    )

            # 4. Clear target non-preserved files and copy staged files in
            for child in list(target.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            shutil.copytree(stage, target, dirs_exist_ok=True)

            # 5. Restore preserved local config files on top!
            restored_preserved: list[str] = []
            for rel, content in preserved_data.items():
                dest = (target_res / rel).resolve()
                if not dest.is_relative_to(target_res):
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
                restored_preserved.append(rel)

        return {
            "save_dir": str(target),
            "source_path": str(src),
            "backup": backup_info,
            "preserved_files_restored": restored_preserved,
            "ephemeral_bench_save": ephemeral_bench_save,
            "inspection_after": self.inspect(save_dir),
        }


# ---------------------------------------------------------------------------
# RPC Dispatcher & Unix Socket Daemon
# ---------------------------------------------------------------------------


class SteamosAgentDaemon:
    def __init__(
        self,
        env: SystemEnv | None = None,
        *,
        cdp: SteamCdpClient | None = None,
        uinput_pad: PersistentUinputPad | None = None,
        arbiter_debounce_seconds: float = 10.0,
    ) -> None:
        self.env = env or SystemEnv()
        self.cdp = cdp or SteamCdpClient(host=self.env.cef_host, port=self.env.cef_port)
        self.leases = LeaseManager(self.env)
        self.arbiter = WorkloadArbiter(
            self.env,
            self.leases,
            debounce_seconds=arbiter_debounce_seconds,
        )
        self.bg_jobs = BgJobManager(self.env, self.arbiter)
        self.gamepad = GamepadController(self.env, uinput_pad=uinput_pad)
        self.screen = ScreenCaptureManager(self.env)
        self.steam = SteamManager(self.env, self.cdp)
        self.telemetry = TelemetryManager(self.env, self.cdp, self.arbiter)
        self.saves = SaveManager(self.env)

    def _require_mutation_access(
        self,
        method: str,
        params: dict[str, Any],
        *,
        allow_bg_lease: bool = False,
    ) -> Lease | None:
        if self.env.mode == "read_only":
            raise RpcError("ERR_READ_ONLY_MODE", f"Method '{method}' is blocked in STEAMOS_MCP_MODE=read_only")
        lease_id = params.get("lease_id")
        lease = self.leases.get_lease(lease_id) if lease_id else None
        if lease_id and lease is None:
            raise RpcError("ERR_LEASE_NOT_FOUND", f"Lease '{lease_id}' is invalid or expired")

        game_active, _, _ = self.arbiter.detect_game_state()
        attach = bool(params.get("attach_to_live_game", False))
        if not allow_bg_lease:
            if game_active and (lease is None or lease.kind != "interactive_game") and not attach:
                raise RpcError(
                    "ERR_HUMAN_SESSION_ACTIVE",
                    f"Foreground game active without an interactive_game lease; refusing '{method}'.",
                )
        return lease

    def dispatch(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        p = params or {}
        if self.env.mode == "read_only" and method not in READ_ONLY_METHODS:
            raise RpcError("ERR_READ_ONLY_MODE", f"Method '{method}' disabled in read_only mode")

        if method == "ping":
            return {"pong": True, "mode": self.env.mode, "pid": os.getpid()}

        if method == "status":
            return {
                "mode": self.env.mode,
                "pid": os.getpid(),
                "arbiter": self.arbiter.status(),
                "leases": self.leases.status(),
                "gamepad": self.gamepad.set_mode(None),
            }

        # --- Vision ---
        if method == "screen_capture":
            return self.screen.capture(
                fmt=str(p.get("format", "jpeg")),
                max_width=int(p.get("max_width", 1280)),
                prefer_pipewire=bool(p.get("prefer_pipewire", True)),
            )

        if method == "screen_wait_change":
            return self.screen.wait_change(
                condition=str(p.get("condition", "scene_settled")),
                threshold_pct=float(p.get("threshold_pct", 3.5)),
                settle_seconds=float(p.get("settle_seconds", 1.5)),
                timeout_seconds=float(p.get("timeout_seconds", 30.0)),
            )

        # --- Gamepad & Input ---
        if method == "gamepad_mode":
            new_mode = p.get("mode")
            if new_mode is not None:
                self._require_mutation_access(method, p)
            return self.gamepad.set_mode(new_mode, uinput_profile=str(p.get("uinput_profile", "xbox360")))

        if method == "gamepad_press":
            self._require_mutation_access(method, p)
            raw_buttons = p.get("buttons", ["a"])
            if not isinstance(raw_buttons, list):
                raise RpcError("ERR_INVALID_ARGS", "buttons must be a JSON array of strings")
            res = self.gamepad.press(
                raw_buttons,
                chord=bool(p.get("chord", False)),
                hold_ms=int(p.get("hold_ms", 110)),
                gap_ms=int(p.get("gap_ms", 250)),
                repeat=int(p.get("repeat", 1)),
            )
            cap_ms = p.get("capture_after_ms")
            if cap_ms is not None:
                self.env.sleep(max(0.0, min(float(cap_ms) / 1000.0, 10.0)))
                res["capture"] = self.screen.capture(fmt="jpeg", max_width=1280)
            return res

        if method == "gamepad_hold":
            self._require_mutation_access(method, p)
            raw_buttons = p.get("buttons", ["a"])
            if not isinstance(raw_buttons, list):
                raise RpcError("ERR_INVALID_ARGS", "buttons must be a JSON array of strings")
            return self.gamepad.hold(raw_buttons, duration_ms=int(p.get("duration_ms", 1000)))

        if method == "gamepad_stick":
            self._require_mutation_access(method, p)
            return self.gamepad.stick(
                stick=str(p.get("stick", "right")),
                x=float(p.get("x", 0.0)),
                y=float(p.get("y", 0.0)),
                duration_ms=int(p.get("duration_ms", 1000)),
                trajectory=str(p.get("trajectory", "constant")),
            )

        if method == "gamepad_macro":
            self._require_mutation_access(method, p)
            raw_steps = p.get("steps", [])
            if not isinstance(raw_steps, list):
                raise RpcError("ERR_INVALID_ARGS", "steps must be a JSON array")
            return self.gamepad.run_macro(
                raw_steps,
                capture_fn=lambda args: self.screen.capture(**args),
                wait_fn=lambda args: self.screen.wait_change(**args),
            )

        if method == "automation_stop":
            return self.gamepad.automation_stop()

        # --- Steam Library, Shortcuts, Artwork ---
        if method == "steam_list_apps":
            return self.steam.list_apps(app_filter=str(p.get("filter", "all")), query=p.get("query"))

        if method == "steam_upsert_shortcut":
            self._require_mutation_access(method, p, allow_bg_lease=True)
            raw_launch_opts = p.get("launch_options")
            return self.steam.upsert_shortcut(
                name=str(p["name"]),
                exe=str(p["exe"]),
                start_dir=str(p.get("start_dir", "")),
                icon=str(p.get("icon", "")),
                launch_options=str(raw_launch_opts) if raw_launch_opts is not None else None,
                compat_tool=str(p.get("compat_tool", "native")),
                resolution_override=str(p.get("resolution_override", "")),
                disable_gamescope_framelimit=bool(p.get("disable_gamescope_framelimit", False)),
                skip_preflight=bool(p.get("skip_preflight", False)),
            )

        if method == "steam_set_artwork":
            self._require_mutation_access(method, p, allow_bg_lease=True)
            return self.steam.set_artwork(
                appid=int(p["appid"]),
                slots=list(p.get("slots", [])),
                logo_position=p.get("logo_position"),
                icon_path=p.get("icon_path"),
            )

        if method == "steam_launch":
            lease = self._require_mutation_access(method, p)
            res = self.steam.launch(int(p["appid"]))
            if lease is not None:
                self.leases.record_launched_app(lease.lease_id, int(p["appid"]))
            return res

        if method == "steam_stop":
            lease = self._require_mutation_access(method, p)
            appid = int(p["appid"])
            force_user = bool(p.get("force_stop_user_game", False))
            if not force_user and (lease is None or appid not in lease.launched_appids):
                # Check if game is running and wasn't started by this lease
                game_active, _, focused = self.arbiter.detect_game_state()
                if game_active and focused == appid:
                    raise RpcError(
                        "ERR_HUMAN_GAME_PROTECTED",
                        f"App {appid} was not launched under this lease; pass force_stop_user_game=true to stop it.",
                    )
            return self.steam.stop(appid, force=bool(p.get("force", False)))

        # --- Telemetry & Benchmark ---
        if method == "perf_sample":
            return self.telemetry.perf_sample(
                window_seconds=float(p.get("window_seconds", 2.0)),
                include_mangohud_csv=bool(p.get("include_mangohud_csv", False)),
                game_pid=p.get("game_pid"),
            )

        if method == "bench_run":
            self._require_mutation_access(method, p)
            return self.telemetry.bench_run(
                label=str(p.get("label", "bench")),
                measure_seconds=float(p.get("measure_seconds", 15.0)),
                gamepad=self.gamepad,
                screen=self.screen,
                macro_steps=p.get("macro_steps"),
                shader_cache_dir=p.get("shader_cache_dir"),
                capture_screenshots=bool(p.get("capture_screenshots", True)),
            )

        # --- Leases, Background Jobs & Power ---
        if method == "device_lease":
            action = str(p.get("action", "status"))
            if action == "status":
                return self.leases.status()
            if self.env.mode == "read_only":
                raise RpcError("ERR_READ_ONLY_MODE", f"device_lease({action}) blocked in read_only mode")
            if action == "acquire":
                game_active, _, _ = self.arbiter.detect_game_state()
                has_agent_lease = self.leases.has_active_interactive_lease()
                return self.leases.acquire(
                    kind=str(p.get("kind", "observe")),
                    owner=str(p.get("owner", "steamos-mcp")),
                    reason=str(p.get("reason", "")),
                    ttl_seconds=float(p.get("ttl_seconds", 900.0)),
                    pid=p.get("pid"),
                    human_game_active=game_active and not has_agent_lease,
                    attach_to_live_game=bool(p.get("attach_to_live_game", False)),
                )
            if action == "renew":
                return self.leases.renew(str(p["lease_id"]), ttl_seconds=float(p.get("ttl_seconds", 900.0)))
            if action == "release":
                return self.leases.release(str(p["lease_id"]))
            raise RpcError("ERR_INVALID_ACTION", f"Unknown device_lease action '{action}'")

        if method == "bg_run":
            self._require_mutation_access(method, p, allow_bg_lease=True)
            raw_cmd = p.get("command", [])
            if not isinstance(raw_cmd, list):
                raise RpcError("ERR_INVALID_ARGS", "command must be a JSON array of strings")
            return self.bg_jobs.run_job(
                command=raw_cmd,
                cwd=p.get("cwd"),
                nice=int(p.get("nice", 19)),
                memory_max=str(p.get("memory_max", "16G")),
                wait_seconds=float(p.get("wait_seconds", 2.0)),
            )

        if method == "bg_status":
            return self.bg_jobs.status(job_id=p.get("job_id"))

        if method == "power_status":
            action = str(p.get("action", "get"))
            if action != "get":
                self._require_mutation_access(method, p)
            return self.telemetry.power_status(
                action=action,
                appid=str(p.get("appid", "default")),
                tdp_watts=p.get("tdp_watts"),
                epp=p.get("epp"),
                cpu_boost=p.get("cpu_boost"),
                smart_boost=p.get("smart_boost"),
            )

        # --- Hygiene & Saves ---
        if method == "shader_cache_audit":
            return audit_shader_cache(
                launcher_path=p.get("launcher_path"),
                cache_dir=p.get("cache_dir"),
                home_dir=self.env.home_dir,
                expected_vk_icd=p.get("expected_vk_icd"),
                recommended_max_size=str(p.get("recommended_max_size", "10G")),
                check_cpu_pinning=bool(p.get("check_cpu_pinning", False)),
            )

        if method == "save_inspect":
            return self.saves.inspect(str(p["save_dir"]))

        if method == "save_backup":
            self._require_mutation_access(method, p, allow_bg_lease=True)
            game_active, _, _ = self.arbiter.detect_game_state()
            return self.saves.backup(
                save_dir=str(p["save_dir"]),
                game_slug=str(p.get("game_slug", Path(str(p["save_dir"])).name)),
                label=str(p.get("label", "backup")),
                allow_live_read=bool(p.get("allow_live_read", False)),
                game_active=game_active,
            )

        if method == "save_swap":
            self._require_mutation_access(method, p, allow_bg_lease=True)
            game_active, _, _ = self.arbiter.detect_game_state()
            return self.saves.swap(
                save_dir=str(p["save_dir"]),
                source_path=str(p["source_path"]),
                game_slug=str(p.get("game_slug", Path(str(p["save_dir"])).name)),
                preserve_files=p.get("preserve_files"),
                ephemeral_bench_save=bool(p.get("ephemeral_bench_save", False)),
                game_active=game_active,
            )

        raise RpcError("ERR_METHOD_NOT_FOUND", f"Unknown RPC method '{method}'")

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params")
        if not isinstance(method, str):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": RpcError("ERR_INVALID_REQUEST", "Missing string 'method'").to_dict(),
                "timestamp_cst": cst_now_iso(),
            }
        try:
            result = self.dispatch(method, params if isinstance(params, dict) else {})
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": result,
                "timestamp_cst": cst_now_iso(),
            }
        except RpcError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": exc.to_dict(),
                "timestamp_cst": cst_now_iso(),
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": RpcError("ERR_INTERNAL", f"{type(exc).__name__}: {exc}").to_dict(),
                "timestamp_cst": cst_now_iso(),
            }


class UnixRpcServer:
    """Multi-client Unix domain socket server hosting SteamosAgentDaemon."""

    _ABORT_ON_DISCONNECT_METHODS = frozenset(
        {"gamepad_press", "gamepad_hold", "gamepad_stick", "gamepad_macro", "bench_run"}
    )

    def __init__(self, daemon: SteamosAgentDaemon, socket_path: Path) -> None:
        self.daemon = daemon
        self.socket_path = socket_path
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._clients_lock = threading.Lock()
        self._client_threads: set[threading.Thread] = set()

    def start_background(self) -> threading.Thread:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        srv.listen(16)
        srv.settimeout(0.5)
        self._sock = srv
        self._stop.clear()
        t = threading.Thread(target=self._accept_loop, name="steamos-rpc-accept", daemon=True)
        t.start()
        return t

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            ct = threading.Thread(target=self._serve_client, args=(conn,), daemon=True)
            with self._clients_lock:
                self._client_threads.add(ct)
            ct.start()

    def _run_with_disconnect_abort(self, conn: socket.socket, req: dict[str, Any]) -> dict[str, Any]:
        if req.get("method") not in self._ABORT_ON_DISCONNECT_METHODS:
            return self.daemon.handle_request(req)
        done_ev = threading.Event()

        def _watch_eof() -> None:
            while not done_ev.wait(0.03) and not self._stop.is_set():
                try:
                    readable, _, _ = select.select([conn], [], [], 0.0)
                    if readable:
                        peek = conn.recv(1, socket.MSG_PEEK)
                        if peek == b"":
                            self.daemon.gamepad.automation_stop()
                            return
                except BlockingIOError:
                    continue
                except (OSError, ValueError):
                    self.daemon.gamepad.automation_stop()
                    return

        watcher = threading.Thread(target=_watch_eof, name="steamos-eof-watch", daemon=True)
        watcher.start()
        try:
            return self.daemon.handle_request(req)
        finally:
            done_ev.set()
            watcher.join(timeout=1.0)

    def _serve_client(self, conn: socket.socket) -> None:
        me = threading.current_thread()
        try:
            conn.settimeout(60.0)
            while not self._stop.is_set():
                try:
                    req = read_rpc_frame(conn)
                except TimeoutError:
                    continue
                except EOFError:
                    break
                resp = self._run_with_disconnect_abort(conn, req)
                write_rpc_frame(conn, resp)
        except Exception:
            pass
        finally:
            # Guarantee no virtual button/stick stays held if client disconnects mid-action
            self.daemon.gamepad.release_all()
            try:
                conn.close()
            except OSError:
                pass
            with self._clients_lock:
                self._client_threads.discard(me)

    def stop(self) -> None:
        self._stop.set()
        # Abort in-flight gamepad holds/macros BEFORE joining client threads so nothing stays stuck
        self.daemon.gamepad.automation_stop()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        with self._clients_lock:
            active_threads = list(self._client_threads)
        for ct in active_threads:
            ct.join(timeout=2.0)
        try:
            if self.socket_path.exists():
                self.socket_path.unlink()
        except OSError:
            pass
        self.daemon.screen.stop()
        self.daemon.arbiter.stop()
        self.daemon.gamepad.release_all()
        self.daemon.gamepad.uinput_pad.close()
        self.daemon.cdp.close()


def emergency_cleanup(env: SystemEnv | None = None, slice_name: str = "steamos-mcp-bg.slice") -> dict[str, Any]:
    """Idempotent ExecStopPost / crash cleanup: thaw cgroup.freeze=0 and release persisted InputPlumber inputs."""
    resolved_env = env or SystemEnv()
    thawed_paths: list[str] = []
    candidates = [
        resolved_env.cgroup_root / WorkloadArbiter._hierarchical_slice_relpath(slice_name) / "cgroup.freeze",
        resolved_env.cgroup_root / slice_name / "cgroup.freeze",
    ]
    seen: set[Path] = set()
    for fpath in candidates:
        if fpath in seen or not fpath.exists():
            continue
        seen.add(fpath)
        try:
            fpath.write_text("0\n", encoding="utf-8")
            thawed_paths.append(str(fpath))
        except OSError:
            pass

    pad = GamepadController(resolved_env)
    return {"thawed_paths": thawed_paths, "recovered_inputs": pad.last_recovered_inputs}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="steamos-agentd: SteamOS user daemon for steamos-mcp")
    default_sock = str(Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "steamos-mcp.sock")
    parser.add_argument("--socket", default=default_sock, help="Unix RPC socket path")
    parser.add_argument("--arbiter-policy", choices=["warn", "strict"], default="warn")
    parser.add_argument("--debounce-seconds", type=float, default=10.0)
    parser.add_argument("--cleanup", action="store_true", help="Emergency ExecStopPost cleanup (thaw slice + release inputs)")
    args = parser.parse_args(argv)

    env = SystemEnv()
    if args.cleanup:
        emergency_cleanup(env)
        return 0

    daemon = SteamosAgentDaemon(env=env, arbiter_debounce_seconds=args.debounce_seconds)
    daemon.arbiter.policy = args.arbiter_policy
    daemon.arbiter.start()

    server = UnixRpcServer(daemon, Path(args.socket))
    server.start_background()

    stop_ev = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop_ev.set())
    signal.signal(signal.SIGINT, lambda *_: stop_ev.set())
    try:
        while not stop_ev.is_set():
            stop_ev.wait(0.5)
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
