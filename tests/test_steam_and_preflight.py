"""Tests for Steam pre-flight shortcut validator, userdata auto-discovery, VDF backups, and stdlib WebSocket CDP client."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import threading
from pathlib import Path

from tests.conftest import FakeCdpClient, agentd


def test_preflight_validates_native_scripts_crlf_chmod_proton_and_pe(tmp_path: Path) -> None:
    # 1. Clean native Linux .sh launcher with LF + chmod +x -> PASS, compat=""
    good_sh = tmp_path / "play-game.sh"
    good_sh.write_bytes(b"#!/usr/bin/env bash\nexec ./game-bin\n")
    good_sh.chmod(0o755)
    res = agentd.validate_shortcut_preflight(str(good_sh), str(tmp_path), "native")
    assert res["ok"] is True
    assert res["binary_kind"] == "linux_script"
    assert res["resolved_compat_tool"] == ""

    # 2. Proton accidentally enabled on native .sh -> BLOCKED!
    res_proton = agentd.validate_shortcut_preflight(str(good_sh), str(tmp_path), "GE-Proton10-4")
    assert res_proton["ok"] is False
    assert any("SpecifyCompatTool" in e for e in res_proton["errors"])

    # 3. CRLF line endings in .sh -> BLOCKED!
    crlf_sh = tmp_path / "crlf.sh"
    crlf_sh.write_bytes(b"#!/usr/bin/env bash\r\necho hi\r\n")
    crlf_sh.chmod(0o755)
    res_crlf = agentd.validate_shortcut_preflight(str(crlf_sh), str(tmp_path), "native")
    assert res_crlf["ok"] is False
    assert any("CRLF" in e for e in res_crlf["errors"])

    # 4. Missing +x permission -> BLOCKED!
    noexec_sh = tmp_path / "noexec.sh"
    noexec_sh.write_bytes(b"#!/usr/bin/env bash\necho hi\n")
    noexec_sh.chmod(0o644)
    res_noexec = agentd.validate_shortcut_preflight(str(noexec_sh), str(tmp_path), "native")
    assert res_noexec["ok"] is False
    assert any("+x" in e for e in res_noexec["errors"])

    # 5. Native Linux ELF with Proton -> BLOCKED; with native -> PASS
    elf = tmp_path / "game.elf"
    elf.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32)
    elf.chmod(0o755)
    assert agentd.validate_shortcut_preflight(str(elf), str(tmp_path), "proton_experimental")["ok"] is False
    assert agentd.validate_shortcut_preflight(str(elf), str(tmp_path), "native")["ok"] is True

    # 6. Windows PE .exe with native -> BLOCKED; with Proton -> PASS
    pe = tmp_path / "game.exe"
    pe.write_bytes(b"MZ\x90\x00\x03\x00\x00\x00")
    assert agentd.validate_shortcut_preflight(str(pe), str(tmp_path), "native")["ok"] is False
    res_pe_ok = agentd.validate_shortcut_preflight(str(pe), str(tmp_path), "GE-Proton10-4")
    assert res_pe_ok["ok"] is True
    assert res_pe_ok["resolved_compat_tool"] == "GE-Proton10-4"


def test_dynamic_steam_userdata_discovery(tmp_path: Path, fake_cdp: FakeCdpClient) -> None:
    steam_dir = tmp_path / "Steam"
    # Create decoy non-account dirs ("0", "anonymous", "ac") and two numeric Steam3 accounts
    for name in ("0", "anonymous", "ac", "11111111", "22222222"):
        (steam_dir / "userdata" / name / "config").mkdir(parents=True, exist_ok=True)

    lc_1 = steam_dir / "userdata" / "11111111" / "config" / "localconfig.vdf"
    lc_2 = steam_dir / "userdata" / "22222222" / "config" / "localconfig.vdf"
    lc_1.write_text('"UserLocalConfigStore" {}', encoding="utf-8")
    lc_2.write_text('"UserLocalConfigStore" {}', encoding="utf-8")
    os.utime(lc_1, (1000, 1000))
    os.utime(lc_2, (2000, 2000))

    # Without loginusers.vdf, mtime order selects 22222222 first and ignores 0/anonymous/ac
    dirs = agentd.discover_steam_userdata_dirs(steam_dir)
    assert [d.name for d in dirs] == ["22222222", "11111111"]
    assert agentd.discover_active_steam_userid(steam_dir) == "22222222"

    # With loginusers.vdf marking 11111111 (76561197960265728 + 11111111 = 76561197971376839) MostRecent=1,
    # 11111111 takes precedence over mtime
    (steam_dir / "config").mkdir(parents=True, exist_ok=True)
    steamid64_1 = agentd.STEAMID64_BASE + 11111111
    steamid64_2 = agentd.STEAMID64_BASE + 22222222
    (steam_dir / "config" / "loginusers.vdf").write_text(
        '"users"\n{\n'
        f'  "{steamid64_1}"\n  {{\n    "AccountName" "deck_user_a"\n    "MostRecent" "1"\n  }}\n'
        f'  "{steamid64_2}"\n  {{\n    "AccountName" "deck_user_b"\n    "MostRecent" "0"\n  }}\n'
        "}\n",
        encoding="utf-8",
    )
    assert [d.name for d in agentd.discover_steam_userdata_dirs(steam_dir)] == ["11111111", "22222222"]
    assert agentd.discover_active_steam_userid(steam_dir) == "11111111"

    env = agentd.SystemEnv(home_dir=tmp_path, steam_dir=steam_dir)
    mgr = agentd.SteamManager(env, fake_cdp)
    listed = mgr.list_apps()
    assert listed["active_userid"] == "11111111"


def test_steam_upsert_shortcut_backs_up_vdf_and_enforces_native_compat(mock_env: tuple, fake_cdp: FakeCdpClient) -> None:
    env, _, _ = mock_env
    vdf_path = env.steam_dir / "userdata" / "12345" / "config" / "shortcuts.vdf"
    sample_vdf = b"\x00shortcuts\x00\x000\x00\x01AppName\x00Demo\x00\x08\x08\x08"
    vdf_path.write_bytes(sample_vdf)

    launcher = env.home_dir / "play-native.sh"
    launcher.write_bytes(b"#!/usr/bin/env bash\nexec ./native-bin\n")
    launcher.chmod(0o755)

    mgr = agentd.SteamManager(env, fake_cdp)
    res = mgr.upsert_shortcut(
        name="Native Action Demo",
        exe=str(launcher),
        start_dir=str(env.home_dir),
        compat_tool="native",
        resolution_override="1920x1200",
    )
    assert res["compat_verified"] == "native"
    assert len(res["vdf_backups"]) == 1
    bkp = res["vdf_backups"][0]
    assert bkp["uid"] == "12345"
    assert bkp["vdf_structure_valid"] is True
    assert Path(bkp["backup_path"]).read_bytes() == sample_vdf
    assert 'const compatTool = "";' in fake_cdp.calls[-1]
    assert "if (compatTool) {" in fake_cdp.calls[-1]
    assert "SetShortcutExe(appid, quotedExe)" in fake_cdp.calls[-1]


def test_minimal_websocket_frame_codec_and_loopback_handshake() -> None:
    for size in (12, 300):
        payload = b"A" * size
        encoded = agentd._ws_encode_client_frame(0x1, payload, mask_key=b"\x12\x34\x56\x78")
        stream = bytearray(encoded)

        def reader(n: int, buf: bytearray = stream) -> bytes:
            out = bytes(buf[:n])
            del buf[:n]
            return out

        fin, opcode, decoded = agentd._ws_decode_frame(reader)
        assert fin is True
        assert opcode == 0x1
        assert decoded == payload

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    def ws_server() -> None:
        conn, _ = srv.accept()
        req = conn.recv(4096).decode("iso-8859-1")
        key = ""
        for line in req.split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1((key + agentd.MinimalWebSocket.WS_GUID).encode("ascii")).digest()).decode("ascii")
        conn.sendall(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
        )

        def r(n: int) -> bytes:
            b = bytearray()
            while len(b) < n:
                b.extend(conn.recv(n - len(b)))
            return bytes(b)

        _, _, data = agentd._ws_decode_frame(r)
        msg = json.loads(data.decode("utf-8"))
        reply = json.dumps({"id": msg["id"], "result": {"result": {"value": {"ok": 42}}}}).encode("utf-8")
        conn.sendall(bytes([0x81, len(reply)]) + reply)
        conn.close()

    t = threading.Thread(target=ws_server, daemon=True)
    t.start()

    ws = agentd.MinimalWebSocket(f"ws://127.0.0.1:{port}/devtools/page/1", timeout=5.0)
    try:
        ws.connect()
        ws.send_text(json.dumps({"id": 7, "method": "Runtime.evaluate"}))
        resp = json.loads(ws.recv_text())
        assert resp["id"] == 7
        assert resp["result"]["result"]["value"] == {"ok": 42}
    finally:
        ws.close()
        srv.close()
