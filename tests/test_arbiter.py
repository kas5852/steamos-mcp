"""Tests for cgroup v2 WorkloadArbiter state machine, rogue compiler detection, and TTL leases."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import FakeClock, agentd


def _add_proc(proc_root: Path, pid: int, comm: str, cmdline: str, cgroup: str) -> None:
    p = proc_root / str(pid)
    p.mkdir(parents=True, exist_ok=True)
    (p / "comm").write_text(comm + "\n", encoding="utf-8")
    (p / "cmdline").write_bytes(cmdline.replace(" ", "\x00").encode("utf-8"))
    (p / "cgroup").write_text(cgroup + "\n", encoding="utf-8")


def test_arbiter_freeze_qam_stay_frozen_and_debounce_thaw(mock_env: tuple, fake_clock: FakeClock) -> None:
    env, _, state_bag = mock_env
    leases = agentd.LeaseManager(env)
    arb = agentd.WorkloadArbiter(env, leases, debounce_seconds=10.0)
    freeze_file = env.cgroup_root / "steamos-mcp-bg.slice" / "cgroup.freeze"

    # 1. Idle (Steam UI 769, no reaper) -> remains unfrozen (0)
    st = arb.tick()
    assert st["game_active"] is False
    assert st["frozen"] is False
    assert freeze_file.read_text().strip() == "0"

    # 2. Game launches (AppID 3412865662 focused + Steam reaper alive) -> immediate freeze (1)
    state_bag["xprop_stdout"] = "GAMESCOPE_FOCUSED_APP(CARDINAL) = 3412865662\n"
    _add_proc(
        env.proc_root,
        5001,
        "reaper",
        "/home/deck/.local/share/Steam/ubuntu12_32/reaper SteamLaunch AppId=3412865662 -- /play.sh",
        "0::/user.slice/user-1000.slice/session-1.scope",
    )
    st = arb.tick()
    assert st["game_active"] is True
    assert st["frozen"] is True
    assert freeze_file.read_text().strip() == "1"

    # 3. User opens QAM '...' -> GAMESCOPE_FOCUSED_APP becomes 769, BUT reaper is STILL alive -> MUST STAY FROZEN!
    state_bag["xprop_stdout"] = "GAMESCOPE_FOCUSED_APP(CARDINAL) = 769\n"
    fake_clock.advance(20.0)
    st = arb.tick()
    assert st["game_active"] is True
    assert st["frozen"] is True
    assert freeze_file.read_text().strip() == "1"

    # 4. Game exits (reaper gone) -> debounce starts, stays frozen at t+5s
    for f in (env.proc_root / "5001").iterdir():
        f.unlink()
    (env.proc_root / "5001").rmdir()

    st = arb.tick()  # starts debounce clock
    assert st["game_active"] is False
    assert st["frozen"] is True
    assert st["cooldown_remaining_s"] == 10.0
    assert freeze_file.read_text().strip() == "1"

    fake_clock.advance(5.0)
    st = arb.tick()
    assert st["frozen"] is True
    assert st["cooldown_remaining_s"] == 5.0
    assert freeze_file.read_text().strip() == "1"

    # 5. Debounce completes (>=10s elapsed) -> thaws cleanly (0)!
    fake_clock.advance(5.1)
    st = arb.tick()
    assert st["frozen"] is False
    assert st["cooldown_remaining_s"] == 0.0
    assert freeze_file.read_text().strip() == "0"


def test_arbiter_detects_rogue_unsliced_compilers_only(mock_env: tuple) -> None:
    env, _, _ = mock_env
    leases = agentd.LeaseManager(env)
    arb = agentd.WorkloadArbiter(env, leases)

    # Proper sliced build job -> NOT flagged as rogue
    _add_proc(
        env.proc_root,
        6001,
        "zig",
        "zig build -Doptimize=ReleaseFast",
        "0::/user.slice/user-1000.slice/user@1000.service/steamos-mcp-bg.slice/steamos-bg-1.scope",
    )
    # Rogue unsliced sshd compiler -> MUST be flagged!
    _add_proc(
        env.proc_root,
        6002,
        "zig",
        "zig build -j14",
        "0::/user.slice/user-1000.slice/session-42.scope",
    )
    _add_proc(
        env.proc_root,
        6003,
        "cc1plus",
        "cc1plus -O3 foo.cpp",
        "0::/user.slice/user-1000.slice/session-42.scope",
    )

    st = arb.tick()
    pids = {r["pid"] for r in st["rogue_compilers"]}
    assert pids == {6002, 6003}


def test_leases_ttl_pid_expiry_human_gate_and_legacy_lock_sync(mock_env: tuple, fake_clock: FakeClock) -> None:
    env, _, _ = mock_env
    leases = agentd.LeaseManager(env)

    # Human gameplay active blocks interactive_game lease unless attach_to_live_game=True
    with pytest.raises(agentd.RpcError) as exc_info:
        leases.acquire(kind="interactive_game", owner="agent-a", human_game_active=True)
    assert exc_info.value.code == "ERR_HUMAN_SESSION_ACTIVE"

    # bg_build coexists safely even while human game is active!
    bg = leases.acquire(kind="bg_build", owner="builder", ttl_seconds=120, human_game_active=True)
    assert bg["kind"] == "bg_build"

    # Acquire exclusive interactive_game lease -> mirrors to ~/.steamos-mcp-lock/owner
    ig = leases.acquire(kind="interactive_game", owner="bench-1", reason="15W benchmark run", ttl_seconds=60)
    assert ig["kind"] == "interactive_game"
    legacy_owner = env.home_dir / ".steamos-mcp-lock" / "owner"
    assert legacy_owner.is_file()
    assert "bench-1" in legacy_owner.read_text()

    # Second interactive_game lease conflicts
    with pytest.raises(agentd.RpcError) as exc2:
        leases.acquire(kind="interactive_game", owner="bench-2")
    assert exc2.value.code == "ERR_LEASE_CONFLICT"

    # TTL expiration auto-reaps ig (60s) AND cleans .steamos-mcp-lock/owner, while bg (120s) stays alive
    fake_clock.advance(61.0)
    st = leases.status()
    assert [lease["lease_id"] for lease in st["active_leases"]] == [bg["lease_id"]]
    assert not legacy_owner.exists()

    # Advancing past bg's 120s TTL reaps bg too
    fake_clock.advance(60.0)
    assert leases.status()["active_leases"] == []

    # Dead PID auto-reaps immediately on status check
    dead_lease = leases.acquire(kind="interactive_game", owner="dead-proc", pid=999999, ttl_seconds=900)
    assert dead_lease["pid"] == 999999
    st2 = leases.status()
    assert st2["active_leases"] == []
