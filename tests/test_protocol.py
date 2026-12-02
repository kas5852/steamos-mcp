"""Tests for JSON-RPC framing, error handling, and stdlib-only compliance of steamos_agentd.py."""

from __future__ import annotations

import ast
import socket
import struct
import sys

import pytest

from steamos_mcp.protocol import MAX_FRAME_BYTES, encode_frame, read_frame, write_frame
from tests.conftest import AGENTD_PATH


def test_agentd_uses_strictly_stdlib_imports() -> None:
    """steamos_agentd.py MUST have zero third-party imports (runs on stock SteamOS Python 3.12)."""
    tree = ast.parse(AGENTD_PATH.read_text(encoding="utf-8"))
    stdlib = set(sys.stdlib_module_names)
    non_stdlib: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in stdlib:
                    non_stdlib.append(top)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                top = node.module.split(".")[0]
                if top not in stdlib:
                    non_stdlib.append(top)
    assert non_stdlib == [], f"Found non-stdlib imports in steamos_agentd.py: {non_stdlib}"


def test_frame_roundtrip_and_chunked_delivery() -> None:
    s1, s2 = socket.socketpair()
    try:
        payload = {"jsonrpc": "2.0", "id": "req-1", "method": "ping", "params": {"unicode": "日本語"}}
        raw = encode_frame(payload)
        # Send 3 bytes at a time to verify partial-read reassembly
        for i in range(0, len(raw), 3):
            s1.sendall(raw[i : i + 3])
        decoded = read_frame(s2)
        assert decoded == payload
    finally:
        s1.close()
        s2.close()


def test_frame_rejects_zero_and_oversized_length() -> None:
    s1, s2 = socket.socketpair()
    try:
        s1.sendall(struct.pack("!I", 0))
        with pytest.raises(ValueError, match="Invalid RPC frame length"):
            read_frame(s2)
    finally:
        s1.close()
        s2.close()

    s1, s2 = socket.socketpair()
    try:
        s1.sendall(struct.pack("!I", MAX_FRAME_BYTES + 1))
        with pytest.raises(ValueError, match="Invalid RPC frame length"):
            read_frame(s2)
    finally:
        s1.close()
        s2.close()


def test_frame_rejects_non_object_json_and_eof() -> None:
    s1, s2 = socket.socketpair()
    try:
        body = b"[1,2,3]"
        s1.sendall(struct.pack("!I", len(body)) + body)
        with pytest.raises(ValueError, match="not a JSON object"):
            read_frame(s2)
    finally:
        s1.close()
        s2.close()

    s1, s2 = socket.socketpair()
    try:
        s1.close()
        with pytest.raises(EOFError):
            read_frame(s2)
    finally:
        s2.close()


def test_write_frame_roundtrip_large_payload() -> None:
    import threading

    s1, s2 = socket.socketpair()
    try:
        payload = {"id": "big", "data": "x" * 200_000}
        t = threading.Thread(target=write_frame, args=(s1, payload), daemon=True)
        t.start()
        assert read_frame(s2) == payload
        t.join(timeout=5.0)
    finally:
        s1.close()
        s2.close()
