"""Shared fixtures for steamos-mcp unit and integration tests."""

from __future__ import annotations

import importlib.util
import io
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from steamos_mcp.config import HostTargetConfig
from steamos_mcp.host.transport import TransportPool


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--e2e",
        action="store_true",
        default=False,
        help="Run live end-to-end tests against a real SteamOS handheld.",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--e2e"):
        return
    skip_e2e = pytest.mark.skip(reason="Need --e2e option to run live handheld E2E tests")
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(skip_e2e)

AGENTD_PATH = Path(__file__).resolve().parents[1] / "agent" / "steamos_agentd.py"


def load_agentd_module() -> Any:
    spec = importlib.util.spec_from_file_location("steamos_agentd", AGENTD_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["steamos_agentd"] = mod
    spec.loader.exec_module(mod)
    return mod


agentd = load_agentd_module()


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


class FakeCdpClient:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.responses: list[Any] = []
        self.default_apps: list[dict[str, Any]] = [
            {
                "appid": 3412865662,
                "gameid": "14658145123456789504",
                "name": "Demo Native Game",
                "is_shortcut": True,
                "installed": True,
                "running": False,
                "playtime_minutes": 120,
            }
        ]

    def close(self) -> None:
        pass

    def evaluate(self, expression: str, await_promise: bool = True, timeout: float = 30.0) -> Any:
        self.calls.append(expression)
        if self.responses:
            return self.responses.pop(0)
        if "appStore?.allApps" in expression and "is_shortcut" in expression:
            return self.default_apps
        if "AddShortcut" in expression:
            return {
                "created": True,
                "appid": 3918273645,
                "gameid": "16828800000000000000",
                "name": "Test Shortcut",
                "exe": "/tmp/play.sh",
                "start_dir": "/tmp",
                "compat_verified": "native",
                "resolution": "1920x1200",
            }
        if "SetCustomArtworkForApp" in expression:
            return {"appid": 3412865662, "applied_slots": [0, 1, 2, 3], "logo_position_applied": True}
        if "RunGame" in expression:
            return {"appid": 3412865662, "gameid": "14658145123456789504", "name": "Demo Native Game"}
        if "TerminateApp" in expression:
            return {"appid": 3412865662, "gameid": "14658145123456789504", "terminated": True}
        if "updateTdpProfiles" in expression:
            return {"redux_dispatched": True}
        return {}


def make_test_png_bytes(width: int = 160, height: int = 100, color: tuple[int, ...] = (60, 120, 200), mode: str = "RGB") -> bytes:
    img = Image.new(mode, (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_test_jpeg_bytes(width: int = 160, height: int = 100, color: tuple[int, int, int] = (60, 120, 200)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def fake_cdp() -> FakeCdpClient:
    return FakeCdpClient()


@pytest.fixture
def mock_env(tmp_path: Path, fake_clock: FakeClock) -> tuple[Any, list[list[str]], dict[str, Any]]:
    home = tmp_path / "home"
    runtime = tmp_path / "run"
    state = tmp_path / "state"
    proc = tmp_path / "proc"
    sysfs = tmp_path / "sys"
    cgroup = tmp_path / "cgroup"
    steam = home / ".local" / "share" / "Steam"

    for d in (home, runtime, state, proc, sysfs, cgroup / "steamos-mcp-bg.slice", steam / "userdata" / "12345" / "config"):
        d.mkdir(parents=True, exist_ok=True)
    (cgroup / "steamos-mcp-bg.slice" / "cgroup.freeze").write_text("0\n", encoding="utf-8")

    cmd_log: list[list[str]] = []
    state_bag: dict[str, Any] = {
        "xprop_stdout": "GAMESCOPE_FOCUSED_APP(CARDINAL) = 769\nGAMESCOPE_FPS_LIMIT(CARDINAL) = 60\nGAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK(CARDINAL) = 144\n",
        "png_bytes": make_test_png_bytes(320, 200, (90, 130, 180)),
        "fail_cmd": None,
    }

    def fake_run_cmd(argv: list[str], timeout: float = 15.0, env: dict[str, str] | None = None, cwd: str | None = None, binary: bool = False) -> Any:
        cmd_log.append(list(argv))
        if state_bag["fail_cmd"] and state_bag["fail_cmd"](argv):
            return agentd.CmdResult(returncode=1, stderr="simulated command failure")
        if argv[0] == "xprop":
            return agentd.CmdResult(returncode=0, stdout=state_bag["xprop_stdout"])
        if argv[0] == "busctl":
            return agentd.CmdResult(returncode=0, stdout="")
        if argv[0] == "gamescopectl" and len(argv) >= 3 and argv[1] == "screenshot":
            Path(argv[2]).write_bytes(state_bag["png_bytes"])
            return agentd.CmdResult(returncode=0)
        if argv[0] == "nice" and "ffmpeg" in argv:
            out_path = Path(argv[-1])
            out_path.write_bytes(make_test_jpeg_bytes(320, 200, (90, 130, 180)))
            return agentd.CmdResult(returncode=0)
        if argv[0] == "ffmpeg" and "pipe:1" in argv:
            return agentd.CmdResult(returncode=0, stdout_bytes=bytes([120] * 160))
        if argv[0] == "mangohudctl":
            return agentd.CmdResult(returncode=0)
        if argv[0] == "bash":
            return agentd.CmdResult(returncode=0, stdout="42424\n")
        return agentd.CmdResult(returncode=0, stdout="")

    env = agentd.SystemEnv(
        home_dir=home,
        runtime_dir=runtime,
        state_dir=state,
        proc_root=proc,
        sysfs_root=sysfs,
        cgroup_root=cgroup,
        steam_dir=steam,
        run_cmd=fake_run_cmd,
        clock=fake_clock,
        sleep=fake_clock.sleep,
        pid_alive=lambda pid: pid == 42424,
    )
    return env, cmd_log, state_bag


@pytest.fixture
def live_local_daemon(mock_env: tuple[Any, list[list[str]], dict[str, Any]], fake_cdp: FakeCdpClient) -> Any:
    env, cmd_log, state_bag = mock_env
    daemon = agentd.SteamosAgentDaemon(env=env, cdp=fake_cdp, arbiter_debounce_seconds=10.0)
    # Keep Unix socket path short (<104 bytes on macOS)
    short_dir = Path(tempfile.mkdtemp(prefix="smcp-", dir="/tmp"))
    sock_path = short_dir / "a.sock"
    server = agentd.UnixRpcServer(daemon, sock_path)
    server.start_background()
    pool = TransportPool(
        {
            "steamos": HostTargetConfig(
                name="steamos",
                ssh_host="steamos",
                local_socket_override=str(sock_path),
            )
        },
        default_target="steamos",
    )
    yield daemon, server, pool, sock_path, cmd_log, state_bag
    pool.close_all()
    server.stop()
    try:
        short_dir.rmdir()
    except OSError:
        pass
