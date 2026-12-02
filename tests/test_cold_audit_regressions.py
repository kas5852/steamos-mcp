"""Cold-audit regression tests covering arbiter crash recovery, mid-hold SSH drop, VDF safety, orphan kill, and traversal guards."""

from __future__ import annotations

import base64
import json
import os
import socket
import sys
import tarfile
import tempfile
import time
from pathlib import Path

import httpx
import pytest

from steamos_mcp.config import HostTargetConfig
from steamos_mcp.host.artwork import SteamGridDbClient
from steamos_mcp.host.vision import VisionVault
from steamos_mcp.protocol import RpcClientError, write_frame
from tests.conftest import FakeCdpClient, FakeClock, agentd, make_test_jpeg_bytes
from tests.test_gamepad import FakeUinputPad


def test_arbiter_recovers_stuck_freeze_on_daemon_restart_stop_and_emergency_cleanup(
    mock_env: tuple,
    fake_clock: FakeClock,
) -> None:
    env, cmd_log, state_bag = mock_env
    freeze_file = env.cgroup_root / "steamos-mcp-bg.slice" / "cgroup.freeze"

    # 1. Simulate cgroup.freeze=1 left behind on disk by a crashed daemon when NO game is active
    freeze_file.write_text("1\n", encoding="utf-8")
    leases = agentd.LeaseManager(env)
    arb = agentd.WorkloadArbiter(env, leases, debounce_seconds=10.0)
    assert arb.frozen is True

    # recover_startup_state() (called by arb.start()) immediately thaws cgroup.freeze -> 0
    assert arb.recover_startup_state() is True
    assert arb.frozen is False
    assert freeze_file.read_text(encoding="utf-8").strip() == "0"

    # 2. If game starts while slice wasn't frozen on disk, then arb.stop() runs -> stop() thaws cleanly!
    state_bag["xprop_stdout"] = "GAMESCOPE_FOCUSED_APP(CARDINAL) = 2678639689\n"
    arb.tick()
    assert freeze_file.read_text(encoding="utf-8").strip() == "1"

    # Simulate slice re-created externally with 0 while game is STILL active -> next tick re-freezes to 1
    freeze_file.write_text("0\n", encoding="utf-8")
    arb.tick()
    assert freeze_file.read_text(encoding="utf-8").strip() == "1"

    arb.stop()
    assert arb.frozen is False
    assert freeze_file.read_text(encoding="utf-8").strip() == "0"

    # 3. Verify ExecStopPost emergency_cleanup() thaws hierarchical slice AND releases persisted InputPlumber inputs
    hier_freeze = (
        env.cgroup_root
        / "steamos.slice"
        / "steamos-mcp.slice"
        / "steamos-mcp-bg.slice"
        / "cgroup.freeze"
    )
    hier_freeze.parent.mkdir(parents=True, exist_ok=True)
    hier_freeze.write_text("1\n", encoding="utf-8")
    freeze_file.write_text("1\n", encoding="utf-8")

    active_inputs = env.runtime_dir / "steamos-mcp" / "active_inputs.json"
    active_inputs.parent.mkdir(parents=True, exist_ok=True)
    active_inputs.write_text(
        json.dumps({"buttons": ["a"], "triggers": ["rt"], "sticks": ["right"]}),
        encoding="utf-8",
    )
    cmd_log.clear()

    cleaned = agentd.emergency_cleanup(env)
    assert hier_freeze.read_text(encoding="utf-8").strip() == "0"
    assert freeze_file.read_text(encoding="utf-8").strip() == "0"
    assert not active_inputs.exists()
    assert cleaned["recovered_inputs"] == {"buttons": ["a"], "triggers": ["rt"], "sticks": ["right"]}
    assert any(c[-3:] == ["Gamepad:Button:South", "b", "false"] for c in cmd_log)
    assert any(c[-3:] == ["Gamepad:Trigger:RightTrigger", "d", "0.0000"] for c in cmd_log)
    assert any(c[-4:] == ["ad", "2", "0.0000", "0.0000"] for c in cmd_log)


def test_socket_disconnect_mid_hold_aborts_and_releases_buttons_under_500ms(
    mock_env: tuple,
    fake_cdp: FakeCdpClient,
) -> None:
    """If SSH drops mid-hold (15s), UnixRpcServer must detect EOF and release buttons immediately (<500ms)."""
    env, cmd_log, _ = mock_env
    # Use real time.sleep / time.monotonic so interruptible wait exercises real threading.Event wakeup
    env.sleep = time.sleep
    env.clock = time.monotonic

    daemon = agentd.SteamosAgentDaemon(env=env, cdp=fake_cdp)
    short_dir = Path(tempfile.mkdtemp(prefix="smcp-drop-", dir="/tmp"))
    sock_path = short_dir / "d.sock"
    server = agentd.UnixRpcServer(daemon, sock_path)
    server.start_background()

    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(str(sock_path))
        write_frame(
            client,
            {
                "jsonrpc": "2.0",
                "id": "hold-1",
                "method": "gamepad_hold",
                "params": {"buttons": ["a", "rt"], "duration_ms": 15000},
            },
        )
        # Wait until both inputs are pressed down
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if any(c[-3:] == ["Gamepad:Trigger:RightTrigger", "d", "1.0000"] for c in cmd_log):
                break
            time.sleep(0.01)
        assert any(c[-3:] == ["Gamepad:Button:South", "b", "true"] for c in cmd_log)

        # Abruptly drop client socket (simulates SSH ControlMaster disconnect mid-hold)
        t_drop = time.monotonic()
        client.close()

        # Verify release happens within <500ms (nowhere near 15,000ms!)
        released = False
        active_inputs_path = env.runtime_dir / "steamos-mcp" / "active_inputs.json"
        while (time.monotonic() - t_drop) < 0.8:
            has_btn_up = any(c[-3:] == ["Gamepad:Button:South", "b", "false"] for c in cmd_log)
            has_trig_up = any(c[-3:] == ["Gamepad:Trigger:RightTrigger", "d", "0.0000"] for c in cmd_log)
            if (
                has_btn_up
                and has_trig_up
                and not daemon.gamepad._held_buttons
                and not daemon.gamepad._held_triggers
                and not active_inputs_path.exists()
            ):
                released = True
                break
            time.sleep(0.01)
        elapsed_ms = (time.monotonic() - t_drop) * 1000.0
        assert released is True, f"Inputs were not released rapidly after disconnect (cmd_log={cmd_log})"
        assert elapsed_ms < 500.0, f"Disconnect release took {elapsed_ms:.1f}ms (expected <500ms)"
        assert not active_inputs_path.exists()
    finally:
        client.close()
        server.stop()
        short_dir.rmdir()


def test_uinput_button_aliases_and_bare_string_validation(mock_env: tuple, fake_cdp: FakeCdpClient) -> None:
    env, _, _ = mock_env
    fake_uinput = FakeUinputPad()
    pad = agentd.GamepadController(env, uinput_pad=fake_uinput)
    pad.set_mode("virtual_uinput")

    # Aliases like dpad_up, south, l1, menu must map to valid uinput codes
    for alias in ("dpad_up", "south", "l1", "menu", "back"):
        assert alias in agentd._UINPUT_BTN_CODES
        pad.press([alias])

    # InputPlumber-only capabilities (qam, l4) must raise cleanly in virtual_uinput mode
    with pytest.raises(agentd.RpcError) as exc_uinput:
        pad.press(["qam"])
    assert exc_uinput.value.code == "ERR_UNSUPPORTED_UINPUT_BUTTON"

    # Passing a bare string instead of list for buttons over RPC must be rejected, not split into ['s','t','a','r','t']
    daemon = agentd.SteamosAgentDaemon(env=env, cdp=fake_cdp)
    resp = daemon.handle_request({"jsonrpc": "2.0", "id": 1, "method": "gamepad_press", "params": {"buttons": "start"}})
    assert resp["error"]["code"] == "ERR_INVALID_ARGS"


def test_steam_upsert_preserves_launch_options_filters_shortcuts_and_backs_up_config_vdf(
    mock_env: tuple,
    fake_cdp: FakeCdpClient,
) -> None:
    env, _, _ = mock_env
    vdf_path = env.steam_dir / "userdata" / "12345" / "config" / "shortcuts.vdf"
    vdf_path.write_bytes(b"\x00shortcuts\x00\x08\x08")
    cfg_vdf_path = env.steam_dir / "config" / "config.vdf"
    cfg_vdf_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_vdf_path.write_bytes(b'"InstallConfigStore"\n{\n}\n')

    launcher = env.home_dir / "play.sh"
    launcher.write_bytes(b"#!/usr/bin/env bash\nexec ./game\n")
    launcher.chmod(0o755)

    mgr = agentd.SteamManager(env, fake_cdp)

    # 1. Omitting launch_options passes null so existing shortcut launch options are NOT wiped
    mgr.upsert_shortcut(name="Native Linux Demo", exe=str(launcher), compat_tool="native")
    js_call = fake_cdp.calls[-1]
    assert "const launchOpts = null;" in js_call
    assert "if (launchOpts !== null)" in js_call
    assert "if (isShortcut && app.display_name === name)" in js_call

    # 2. Windows PE with Proton backs up Steam/config/config.vdf before SpecifyCompatTool
    pe = env.home_dir / "game.exe"
    pe.write_bytes(b"MZ\x90\x00\x03\x00\x00\x00")
    res_pe = mgr.upsert_shortcut(
        name="Proton Demo",
        exe=str(pe),
        compat_tool="GE-Proton10-4",
        launch_options="PROTON_LOG=1 %command%",
    )
    assert res_pe["config_vdf_backup"] is not None
    assert Path(res_pe["config_vdf_backup"]["backup_path"]).read_bytes() == cfg_vdf_path.read_bytes()
    assert 'const launchOpts = "PROTON_LOG=1 %command%";' in fake_cdp.calls[-1]

    # 3. set_artwork with icon_path backs up shortcuts.vdf before SetShortcutIcon
    art_res = mgr.set_artwork(appid=3412865662, slots=[], icon_path="/tmp/icon.png")
    assert len(art_res["vdf_backups"]) == 1


def test_default_run_cmd_process_group_kill_leaves_zero_orphan_children(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    code = (
        "import os, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']) \n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    t0 = time.monotonic()
    res = agentd.default_run_cmd([sys.executable, "-c", code], timeout=0.35)
    elapsed = time.monotonic() - t0
    assert res.returncode == 124
    assert elapsed < 2.5, f"default_run_cmd hung waiting on grandchild pipe ({elapsed:.2f}s)"

    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Poll briefly for kernel process-table cleanup after SIGKILL
    dead = False
    for _ in range(20):
        try:
            os.kill(child_pid, 0)
            time.sleep(0.02)
        except ProcessLookupError:
            dead = True
            break
    assert dead is True, f"Grandchild PID {child_pid} survived process-group SIGKILL!"


def test_save_swap_symlink_and_protected_path_guards_plus_host_sanitization(
    mock_env: tuple,
    tmp_path: Path,
) -> None:
    env, _, _ = mock_env
    saves = agentd.SaveManager(env)

    live_dir = tmp_path / "saves" / "01007EF00011E000"
    live_dir.mkdir(parents=True)
    (live_dir / "slot0.sav").write_bytes(b"SAFE-SAVE")

    # 1. Tar archive containing a symlink -> BLOCKED!
    sym_tar = tmp_path / "symlink.tar.gz"
    with tarfile.open(sym_tar, "w:gz") as tar:
        info = tarfile.TarInfo(name="slot0.sav")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/hosts"
        tar.addfile(info)
    with pytest.raises(agentd.RpcError) as exc_sym:
        saves.swap(save_dir=str(live_dir), source_path=str(sym_tar), game_slug="demo_game")
    assert exc_sym.value.code == "ERR_UNSAFE_ARCHIVE"
    assert (live_dir / "slot0.sav").read_bytes() == b"SAFE-SAVE"

    # 2. Directory source containing a symlink -> BLOCKED!
    sym_dir = tmp_path / "sym_src"
    sym_dir.mkdir()
    (sym_dir / "leak.sav").symlink_to("/etc/hosts")
    with pytest.raises(agentd.RpcError) as exc_sym_dir:
        saves.swap(save_dir=str(live_dir), source_path=str(sym_dir), game_slug="demo_game")
    assert exc_sym_dir.value.code == "ERR_UNSAFE_ARCHIVE"

    # 3. Protected paths ($HOME, Steam root, save_dir == source_path) -> BLOCKED!
    clean_src = tmp_path / "clean_src"
    clean_src.mkdir()
    (clean_src / "slot0.sav").write_bytes(b"NEW")
    for bad_target in (env.home_dir, env.steam_dir, clean_src):
        with pytest.raises(agentd.RpcError) as exc_prot:
            saves.swap(save_dir=str(bad_target), source_path=str(clean_src), game_slug="demo_game")
        assert exc_prot.value.code == "ERR_UNSAFE_SAVE_DIR"

    # 4. preserve_files traversal -> BLOCKED!
    with pytest.raises(agentd.RpcError) as exc_pf:
        saves.swap(
            save_dir=str(live_dir),
            source_path=str(clean_src),
            game_slug="demo_game",
            preserve_files=["../../escape.sav"],
        )
    assert exc_pf.value.code == "ERR_UNSAFE_ARCHIVE"

    # 5. bg_run systemd property injection & bare string command -> BLOCKED!
    arb = agentd.WorkloadArbiter(env, agentd.LeaseManager(env))
    bg = agentd.BgJobManager(env, arb)
    with pytest.raises(agentd.RpcError):
        bg.run_job(command="echo hi")  # type: ignore[arg-type]
    with pytest.raises(agentd.RpcError):
        bg.run_job(command=["echo", "hi"], memory_max="16G\nExecStartPost=/bin/sh")

    # 6. Host VisionVault traversal, HostTargetConfig option injection, & SteamGridDB slash encoding
    vault = VisionVault(tmp_path / "vault")
    b64 = base64.b64encode(make_test_jpeg_bytes()).decode("ascii")
    with pytest.raises(RpcClientError) as exc_v1:
        vault.store_capture(target="../escape", capture_id="cap_1", image_b64=b64)
    assert exc_v1.value.code == "ERR_UNSAFE_PATH"
    with pytest.raises(RpcClientError) as exc_v2:
        vault.store_capture(target="steamos", capture_id="../../escape", image_b64=b64)
    assert exc_v2.value.code == "ERR_UNSAFE_PATH"

    with pytest.raises(ValueError, match="Unsafe or invalid ssh_host"):
        HostTargetConfig(name="evil", ssh_host="-oProxyCommand=sh")

    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.raw_path.decode("ascii"))
        return httpx.Response(200, json={"success": True, "data": [{"id": 999}]})

    sgdb = SteamGridDbClient(api_key="test-key", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert sgdb.search_game_id("Half-Life 2/Episode One") == 999
    assert seen_paths == ["/api/v2/search/autocomplete/Half-Life%202%2FEpisode%20One"]
