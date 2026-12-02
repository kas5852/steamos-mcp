"""Tests for SSH ControlMaster Unix-socket transport, reconnect, timeouts, and hosts.toml / env config."""

from __future__ import annotations

import json
import socket
import tempfile
import threading
from pathlib import Path

import pytest

from steamos_mcp.config import HostTargetConfig, load_config, load_targets
from steamos_mcp.host.transport import SshUnixTunnelTransport, TransportPool
from steamos_mcp.protocol import RpcClientError, read_frame, write_frame


def test_ssh_controlmaster_command_construction(tmp_path: Path) -> None:
    cfg = HostTargetConfig(
        name="handheld",
        ssh_host="handheld.tailnet",
        ssh_user="deck",
        ssh_port=2222,
        remote_socket="/run/user/1000/steamos-mcp.sock",
        control_persist_seconds=600,
    )
    tr = SshUnixTunnelTransport(cfg, tunnel_dir=tmp_path)
    cmd = tr.build_ssh_command()
    assert cmd[0] == "ssh"
    assert "ControlMaster=auto" in cmd
    assert "ControlPersist=600" in cmd
    assert "ExitOnForwardFailure=yes" in cmd
    assert "StreamLocalBindUnlink=yes" in cmd
    assert "-p" in cmd and "2222" in cmd
    assert f"{tmp_path / 'agent.sock'}:/run/user/1000/steamos-mcp.sock" in cmd
    assert cmd[-1] == "deck@handheld.tailnet"


def test_transport_pool_multi_host_json_and_hosts_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STEAMOS_MCP_HOST", raising=False)
    monkeypatch.delenv("STEAMOS_MCP_CONFIG", raising=False)

    # 1. JSON config
    cfg_file = tmp_path / "targets.json"
    cfg_file.write_text(
        json.dumps(
            {
                "deck-oled": {"ssh_host": "100.64.0.10", "ssh_user": "deck"},
                "lab-deck": {"ssh_host": "100.64.0.11", "remote_socket": "/run/user/1000/custom.sock"},
            }
        ),
        encoding="utf-8",
    )
    targets = load_targets(cfg_file)
    assert "deck-oled" in targets and targets["deck-oled"].ssh_destination() == "deck@100.64.0.10"
    assert "lab-deck" in targets and targets["lab-deck"].remote_socket == "/run/user/1000/custom.sock"
    assert "steamos" in targets and "steamdeck" in targets

    # 2. TOML hosts.toml with default_host + STEAMOS_MCP_HOST override
    toml_file = tmp_path / "hosts.toml"
    toml_file.write_text(
        'default_host = "ally-bazzite"\n\n'
        "[hosts.ally-bazzite]\n"
        'ssh_host = "192.168.1.44"\n'
        'ssh_user = "bazzite"\n',
        encoding="utf-8",
    )
    toml_targets, resolved_default = load_config(toml_file)
    assert resolved_default == "ally-bazzite"
    assert toml_targets["ally-bazzite"].ssh_destination() == "bazzite@192.168.1.44"

    # STEAMOS_MCP_HOST dynamically synthesizes an unconfigured SSH host alias on the fly
    monkeypatch.setenv("STEAMOS_MCP_HOST", "my-deck.local")
    env_targets, env_default = load_config(toml_file)
    assert env_default == "my-deck.local"
    assert env_targets["my-deck.local"].ssh_destination() == "my-deck.local"

    pool = TransportPool(targets)
    with pytest.raises(RpcClientError) as exc_info:
        pool.get("nonexistent-host")
    assert exc_info.value.code == "ERR_UNKNOWN_TARGET"


def test_transport_auto_reconnects_after_server_drop() -> None:
    """If the remote daemon drops the connection on attempt 1, transport transparently reconnects."""
    short_dir = Path(tempfile.mkdtemp(prefix="tr-", dir="/tmp"))
    sock_path = short_dir / "s.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(4)
    attempts = {"count": 0}

    def serve() -> None:
        c1, _ = srv.accept()
        attempts["count"] += 1
        _ = read_frame(c1)
        c1.close()

        c2, _ = srv.accept()
        attempts["count"] += 1
        req = read_frame(c2)
        write_frame(c2, {"jsonrpc": "2.0", "id": req["id"], "result": {"reconnected": True}})
        c2.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()

    tr = SshUnixTunnelTransport(
        HostTargetConfig(name="test", ssh_host="test", local_socket_override=str(sock_path)),
        max_reconnect_attempts=2,
    )
    try:
        res = tr.call("ping")
        assert res["reconnected"] is True
        assert attempts["count"] == 2
    finally:
        tr.close()
        srv.close()
        sock_path.unlink(missing_ok=True)
        short_dir.rmdir()


def test_transport_request_timeout() -> None:
    short_dir = Path(tempfile.mkdtemp(prefix="to-", dir="/tmp"))
    sock_path = short_dir / "s.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(2)
    stop = threading.Event()

    def slow_serve() -> None:
        conn, _ = srv.accept()
        _ = read_frame(conn)
        stop.wait(2.0)
        conn.close()

    t = threading.Thread(target=slow_serve, daemon=True)
    t.start()

    tr = SshUnixTunnelTransport(
        HostTargetConfig(name="slow", ssh_host="slow", local_socket_override=str(sock_path)),
    )
    try:
        with pytest.raises(RpcClientError) as exc_info:
            tr.call("slow_op", timeout=0.15)
        assert exc_info.value.code == "ERR_RPC_TIMEOUT"
    finally:
        stop.set()
        tr.close()
        srv.close()
        sock_path.unlink(missing_ok=True)
        short_dir.rmdir()


def test_live_daemon_rpc_and_remote_error(live_local_daemon: tuple) -> None:
    _, _, pool, _, _, _ = live_local_daemon
    pong = pool.call("steamos", "ping")
    assert pong["pong"] is True

    with pytest.raises(RpcClientError) as exc_info:
        pool.call("steamos", "does_not_exist")
    assert exc_info.value.code == "ERR_METHOD_NOT_FOUND"
