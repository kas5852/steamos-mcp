"""Length-prefixed JSON-RPC 2.0 framing and shared protocol primitives."""

from __future__ import annotations

import json
import socket
import struct
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

MAX_FRAME_BYTES = 32 * 1024 * 1024


class RpcClientError(Exception):
    """Raised when the remote steamos-agentd returns an error or transport fails."""

    def __init__(
        self,
        code: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "data": self.data}


def cst_now_iso(now_utc: datetime | None = None) -> str:
    """Return an ISO-8601 timestamp in US Central Time."""
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("America/Chicago")
    except Exception:
        tz = timezone(timedelta(hours=-6), name="CST")
    dt = now_utc if now_utc is not None else datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz).isoformat(timespec="seconds")


def encode_frame(payload: dict[str, Any]) -> bytes:
    """Encode a JSON object into a 4-byte big-endian length-prefixed frame."""
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) == 0 or len(raw) > MAX_FRAME_BYTES:
        raise ValueError(f"Frame payload out of bounds: {len(raw)} bytes")
    return struct.pack("!I", len(raw)) + raw


def recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read exactly n bytes from a stream socket or raise EOFError."""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Connection closed before full frame was received")
        buf.extend(chunk)
    return bytes(buf)


def read_frame(sock: socket.socket) -> dict[str, Any]:
    """Read and decode a single length-prefixed JSON-RPC frame from a socket."""
    header = recv_exact(sock, 4)
    (length,) = struct.unpack("!I", header)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ValueError(f"Invalid RPC frame length: {length}")
    raw = recv_exact(sock, length)
    obj = json.loads(raw.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("Decoded RPC frame is not a JSON object")
    return obj


def write_frame(sock: socket.socket, payload: dict[str, Any]) -> None:
    """Write a single length-prefixed JSON-RPC frame to a socket."""
    sock.sendall(encode_frame(payload))
