"""Opt-in live end-to-end smoke tests against a real SteamOS / Bazzite handheld.

Skipped by default in `pytest -v`. Run explicitly with:
    STEAMOS_MCP_HOST=steamdeck .venv/bin/pytest --e2e tests/test_e2e_live.py -v -s
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import ImageContent, TextContent

from steamos_mcp.config import default_host
from steamos_mcp.host.server import create_server
from steamos_mcp.host.transport import TransportPool


def _parse_tool_json(res: Any) -> dict[str, Any]:
    assert res.content, "Empty tool response"
    assert isinstance(res.content[0], TextContent)
    return json.loads(res.content[0].text)


async def _with_live_mcp_session(fn, tmp_path: Path):
    pool = TransportPool()
    server = create_server(pool=pool, cache_dir=tmp_path / "cache")
    try:
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            client_read, client_write = client_streams
            server_read, server_write = server_streams

            async def run_srv() -> None:
                init_opts = server._lowlevel_server.create_initialization_options()
                await server._lowlevel_server.run(server_read, server_write, init_opts)

            async with anyio.create_task_group() as tg:
                tg.start_soon(run_srv)
                async with ClientSession(client_read, client_write) as session:
                    await session.initialize()
                    result = await fn(session, pool)
                tg.cancel_scope.cancel()
            return result
    finally:
        pool.close_all()


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_e2e_live_transport_capture_telemetry_and_freezer(tmp_path: Path) -> None:
    """Verify live SSH ControlMaster reconnect, PipeWire capture, zero-sudo telemetry, and cgroup v2 freezer."""
    host = default_host()

    async def run(session: ClientSession, pool: TransportPool) -> None:
        pong = pool.call(host, "ping")
        assert pong["pong"] is True

        # Verify transparent reconnect after ControlMaster exit
        tr = pool.get(host)
        subprocess.run(["ssh", "-O", "exit", "-S", str(tr._control_path), tr.config.ssh_destination()], check=False, capture_output=True)
        tr._close_sock_locked()
        assert pool.call(host, "ping")["pong"] is True

        # Screen capture
        cap = await session.call_tool("screen_capture", {"format": "jpeg", "max_width": 1280})
        assert len(cap.content) == 2 and isinstance(cap.content[1], ImageContent)
        assert _parse_tool_json(cap)["ok"] is True

        # Telemetry & Steam apps
        perf = _parse_tool_json(await session.call_tool("perf_sample", {"window_seconds": 1.0}))
        assert perf["ok"] is True
        assert perf["gpu"]["driver"] in ("amdgpu", "xe", "i915", "none")

        apps = _parse_tool_json(await session.call_tool("steam_list_apps", {"filter": "installed"}))
        assert apps["ok"] is True

        # Lease + cgroup freeze check
        lease = _parse_tool_json(
            await session.call_tool(
                "device_lease",
                {"action": "acquire", "kind": "interactive_game", "owner": "pytest-e2e", "ttl_seconds": 60},
            )
        )
        assert lease["ok"] is True
        lid = lease["lease_id"]
        try:
            await asyncio.sleep(0.5)
            bg = _parse_tool_json(await session.call_tool("bg_status", {}))
            assert bg["arbiter"]["frozen"] is True
        finally:
            await session.call_tool("device_lease", {"action": "release", "lease_id": lid})

    await _with_live_mcp_session(run, tmp_path)
