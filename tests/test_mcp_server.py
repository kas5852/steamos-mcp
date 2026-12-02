"""End-to-end MCP protocol tests: tool registration, JSON schemas, in-process ClientSession, and CLI stdio handshake."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import ImageContent, TextContent
from PIL import Image

from steamos_mcp.host.server import create_server

EXPECTED_TOOLS = {
    "screen_capture",
    "screen_wait_change",
    "gamepad_mode",
    "gamepad_press",
    "gamepad_hold",
    "gamepad_stick",
    "gamepad_macro",
    "automation_stop",
    "steam_list_apps",
    "steam_upsert_shortcut",
    "steam_set_artwork",
    "steam_launch",
    "steam_stop",
    "perf_sample",
    "bench_run",
    "device_lease",
    "bg_run",
    "bg_status",
    "power_status",
    "shader_cache_audit",
    "save_inspect",
    "save_backup",
    "save_swap",
}


async def _run_inprocess_mcp_session(server, fn):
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
                result = await fn(session)
            tg.cancel_scope.cancel()
        return result


@pytest.mark.asyncio
async def test_mcp_tool_registration_schemas_and_end_to_end_calls(
    live_local_daemon: tuple,
    tmp_path: Path,
) -> None:
    _, _, pool, _, cmd_log, _ = live_local_daemon
    mcp_srv = create_server(pool=pool, cache_dir=tmp_path / "cache")

    async def exercise(session: ClientSession) -> None:
        tools_resp = await session.list_tools()
        names = {t.name for t in tools_resp.tools}
        assert EXPECTED_TOOLS.issubset(names), f"Missing tools: {EXPECTED_TOOLS - names}"
        for tool in tools_resp.tools:
            schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
            assert schema is not None and schema.get("type") == "object"
            assert tool.description

        # 1. device_lease acquire & status
        lease_res = await session.call_tool(
            "device_lease",
            {"action": "acquire", "kind": "interactive_game", "owner": "pytest", "reason": "e2e"},
        )
        lease_data = json.loads(lease_res.content[0].text)
        assert lease_data["ok"] is True
        lease_id = lease_data["lease_id"]

        # 2. screen_capture -> returns TextContent JSON + ImageContent!
        cap_res = await session.call_tool("screen_capture", {"format": "jpeg", "prefer_pipewire": False})
        assert len(cap_res.content) == 2
        assert isinstance(cap_res.content[0], TextContent)
        assert isinstance(cap_res.content[1], ImageContent)
        cap_meta = json.loads(cap_res.content[0].text)
        assert cap_meta["ok"] is True
        assert Path(cap_meta["local_path"]).is_file()

        # 3. gamepad_press + automation_stop
        press_res = await session.call_tool("gamepad_press", {"buttons": ["a"], "lease_id": lease_id})
        assert json.loads(press_res.content[0].text)["ok"] is True
        assert any("Gamepad:Button:South" in c for c in cmd_log)

        stop_res = await session.call_tool("automation_stop", {})
        assert json.loads(stop_res.content[0].text)["aborted"] is True

        # 4. steam_list_apps
        apps_res = await session.call_tool("steam_list_apps", {"filter": "all"})
        apps_data = json.loads(apps_res.content[0].text)
        assert apps_data["ok"] is True
        assert apps_data["count"] == 1

        # 5. steam_set_artwork -> validates local images, pushes CEF, returns 2x2 contact sheet ImageContent
        art_dir = tmp_path / "art"
        art_dir.mkdir()
        Image.new("RGB", (600, 900), (180, 40, 40)).save(art_dir / "cover.png")
        Image.new("RGB", (1920, 620), (40, 160, 80)).save(art_dir / "hero.png")
        Image.new("RGB", (920, 430), (40, 80, 180)).save(art_dir / "header.png")
        logo = Image.new("RGBA", (512, 256), (0, 0, 0, 0))
        for x in range(100, 400):
            for y in range(80, 180):
                logo.putpixel((x, y), (255, 255, 255, 255))
        logo.save(art_dir / "logo.png")

        art_res = await session.call_tool(
            "steam_set_artwork",
            {
                "appid": 3412865662,
                "local_overrides": {
                    "cover": str(art_dir / "cover.png"),
                    "hero": str(art_dir / "hero.png"),
                    "logo": str(art_dir / "logo.png"),
                    "header": str(art_dir / "header.png"),
                },
                "lease_id": lease_id,
            },
        )
        assert len(art_res.content) == 2
        assert isinstance(art_res.content[1], ImageContent)
        art_meta = json.loads(art_res.content[0].text)
        assert art_meta["ok"] is True
        assert art_meta["applied_slots"] == [0, 1, 2, 3]
        assert Path(art_meta["contact_sheet_path"]).is_file()

        # 6. perf_sample + bg_status + power_status
        perf_res = await session.call_tool("perf_sample", {"window_seconds": 0.1})
        assert json.loads(perf_res.content[0].text)["ok"] is True

        bg_res = await session.call_tool("bg_status", {})
        assert json.loads(bg_res.content[0].text)["ok"] is True

        pwr_res = await session.call_tool("power_status", {"action": "get"})
        assert json.loads(pwr_res.content[0].text)["ok"] is True

        # 7. Release lease cleanly
        rel_res = await session.call_tool("device_lease", {"action": "release", "lease_id": lease_id})
        assert json.loads(rel_res.content[0].text)["released"] is True

    await _run_inprocess_mcp_session(mcp_srv, exercise)


def test_cli_help_and_real_stdio_mcp_handshake() -> None:
    """Verify the installed `steamos-mcp` binary boots cleanly and completes a real MCP stdio initialize + tools/list handshake."""
    bin_path = Path(sys.executable).parent / "steamos-mcp"
    help_proc = subprocess.run([str(bin_path), "--help"], capture_output=True, text=True, timeout=10.0, check=False)
    assert help_proc.returncode == 0
    assert "steamos-mcp" in help_proc.stdout

    with subprocess.Popen(
        [str(bin_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdin is not None and proc.stdout is not None
            init_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-stdio", "version": "1.0"},
                },
            }
            proc.stdin.write(json.dumps(init_req) + "\n")
            proc.stdin.flush()
            init_line = proc.stdout.readline()
            init_resp = json.loads(init_line)
            assert init_resp["id"] == 1
            assert "result" in init_resp
            assert init_resp["result"]["serverInfo"]["name"] == "steamos-mcp"

            # Send initialized notification + tools/list request
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
            proc.stdin.flush()
            list_line = proc.stdout.readline()
            list_resp = json.loads(list_line)
            assert list_resp["id"] == 2
            listed = {t["name"] for t in list_resp["result"]["tools"]}
            assert EXPECTED_TOOLS.issubset(listed)
        finally:
            proc.terminate()
            proc.wait(timeout=5.0)
