"""Tests for RAPL wraparound, Intel Xe/i915 + AMD RDNA telemetry, xprop parsing, MangoHud CSV, and bench_run."""

from __future__ import annotations

from pathlib import Path

from tests.conftest import FakeCdpClient, FakeClock, agentd


def test_rapl_delta_and_wraparound_math() -> None:
    assert agentd.compute_rapl_watts(100_000_000, 150_000_000, 262_143_999_999, 2.0) == 25.0
    assert agentd.compute_rapl_watts(990_000_000, 10_000_000, 1_000_000_000, 1.0) == 20.0


def test_xe_and_amdgpu_fdinfo_delta_busy_pct() -> None:
    prev = {"101": (1000, 10000), "102": (500, 10000)}
    cur = {"101": (1700, 11000), "102": (600, 11000)}
    assert agentd.compute_xe_fdinfo_busy_pct(prev, cur) == 80.0
    assert agentd.compute_xe_fdinfo_busy_pct({"1": (0, 100)}, {"1": (200, 200)}) == 100.0

    # AMD drm-engine-gfx nanoseconds over a 2.0s window: 1.5e9 ns / 2.0e9 ns = 75.0%
    assert agentd.compute_amdgpu_fdinfo_busy_pct({"7": 1_000_000_000}, {"7": 2_500_000_000}, 2.0) == 75.0
    assert agentd.parse_amdgpu_pp_dpm_sclk("0: 200Mhz\n1: 1040Mhz *\n2: 1600Mhz\n") == {
        "act_mhz": 1040,
        "min_mhz": 200,
        "max_mhz": 1600,
    }


def test_xprop_root_parser() -> None:
    sample = """
    GAMESCOPE_FOCUSED_APP(CARDINAL) = 3412865662
    GAMESCOPE_FOCUSED_WINDOW(CARDINAL) = 0x400003
    GAMESCOPE_FPS_LIMIT(CARDINAL) = 60
    GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK(CARDINAL) = 144
    """
    parsed = agentd.parse_xprop_root(sample)
    assert parsed["focused_appid"] == 3412865662
    assert parsed["focused_window"] == 0x400003
    assert parsed["gamescope_fps_limit"] == 60
    assert parsed["panel_refresh_hz"] == 144
    assert parsed["steam_ui_focused"] is False

    ui = agentd.parse_xprop_root("GAMESCOPE_FOCUSED_APP(CARDINAL) = 769\n")
    assert ui["steam_ui_focused"] is True


def test_mangohud_csv_percentiles_avg_1pct_0_1pct_lows() -> None:
    rows = ["os,cpu,gpu,ram,kernel,driver,cpuscheduler", "fps,frametime,cpu_load,gpu_load"]
    for _ in range(989):
        rows.append("60.0,16.67,35.0,80.0")
    for _ in range(10):
        rows.append("30.0,33.33,40.0,85.0")
    rows.append("10.0,100.00,50.0,90.0")

    metrics = agentd.parse_mangohud_csv("\n".join(rows))
    assert metrics["sample_count"] == 1000
    assert 58.0 <= metrics["fps_avg"] <= 60.0
    assert 24.5 <= metrics["fps_1pct_low"] <= 25.5
    assert metrics["fps_0_1pct_low"] == 10.0
    assert metrics["frametime_p50_ms"] == 16.67
    assert metrics["frametime_p99_ms"] >= 33.0
    assert metrics["cpu_load_avg_pct"] is not None
    assert metrics["gpu_load_avg_pct"] is not None


def test_perf_sample_and_bench_run_with_mocked_intel_xe_sysfs(
    mock_env: tuple,
    fake_cdp: FakeCdpClient,
    fake_clock: FakeClock,
) -> None:
    env, _, state_bag = mock_env
    state_bag["xprop_stdout"] = (
        "GAMESCOPE_FOCUSED_APP(CARDINAL) = 3412865662\n"
        "GAMESCOPE_FPS_LIMIT(CARDINAL) = 60\n"
        "GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK(CARDINAL) = 144\n"
    )

    rapl = env.sysfs_root / "class" / "powercap"
    for dom, uj in (("intel-rapl:0", "100000000"), ("intel-rapl:0:0", "30000000"), ("intel-rapl:0:1", "60000000")):
        (rapl / dom).mkdir(parents=True, exist_ok=True)
        (rapl / dom / "energy_uj").write_text(uj, encoding="utf-8")
        (rapl / dom / "max_energy_range_uj").write_text("100000000000", encoding="utf-8")
    (rapl / "intel-rapl:0" / "constraint_0_power_limit_uw").write_text("25000000", encoding="utf-8")
    (rapl / "intel-rapl-mmio:0").mkdir(parents=True, exist_ok=True)
    (rapl / "intel-rapl-mmio:0" / "constraint_0_power_limit_uw").write_text("25000000", encoding="utf-8")

    gt0 = env.sysfs_root / "class" / "drm" / "card0" / "device" / "tile0" / "gt0"
    (gt0 / "freq0" / "throttle").mkdir(parents=True, exist_ok=True)
    (gt0 / "gtidle").mkdir(parents=True, exist_ok=True)
    (gt0 / "freq0" / "act_freq").write_text("2150", encoding="utf-8")
    (gt0 / "freq0" / "min_freq").write_text("650", encoding="utf-8")
    (gt0 / "freq0" / "max_freq").write_text("2300", encoding="utf-8")
    (gt0 / "freq0" / "throttle" / "status").write_text("1", encoding="utf-8")
    (gt0 / "freq0" / "throttle" / "reason_pl1").write_text("1", encoding="utf-8")
    (gt0 / "gtidle" / "idle_residency_ms").write_text("500", encoding="utf-8")

    cpu0 = env.sysfs_root / "devices" / "system" / "cpu" / "cpu0" / "cpufreq"
    cpu0.mkdir(parents=True, exist_ok=True)
    (cpu0 / "scaling_cur_freq").write_text("3600000", encoding="utf-8")
    (cpu0 / "scaling_max_freq").write_text("4700000", encoding="utf-8")
    (cpu0 / "energy_performance_preference").write_text("performance", encoding="utf-8")
    (cpu0 / "scaling_governor").write_text("powersave", encoding="utf-8")

    fdinfo = env.proc_root / "7777" / "fdinfo"
    fdinfo.mkdir(parents=True, exist_ok=True)
    (fdinfo / "12").write_text(
        "drm-driver:\txe\ndrm-client-id:\t42\ndrm-cycles-rcs:\t1000\ndrm-total-cycles-rcs:\t2000\n",
        encoding="utf-8",
    )

    cache_dir = env.home_dir / "shader-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "cache.bin").write_bytes(b"\x00" * 1024)

    def advancing_sleep(dt: float) -> None:
        fake_clock.advance(dt)
        (rapl / "intel-rapl:0" / "energy_uj").write_text("146000000", encoding="utf-8")
        (fdinfo / "12").write_text(
            "drm-driver:\txe\ndrm-client-id:\t42\ndrm-cycles-rcs:\t1800\ndrm-total-cycles-rcs:\t3000\n",
            encoding="utf-8",
        )
        (cache_dir / "new_shaders.bin").write_bytes(b"\x01" * (128 * 1024))

    env.sleep = advancing_sleep

    leases = agentd.LeaseManager(env)
    arb = agentd.WorkloadArbiter(env, leases)
    tel = agentd.TelemetryManager(env, fake_cdp, arb)
    screen = agentd.ScreenCaptureManager(env)

    sample = tel.perf_sample(window_seconds=2.0, game_pid=7777)
    assert sample["compositor"]["focused_appid"] == 3412865662
    assert sample["power"]["source"] == "intel_rapl"
    assert sample["power"]["pkg_w"] == 23.0
    assert sample["power_rapl"]["pkg_w"] == 23.0
    assert sample["power_rapl"]["pl1_synced"] is True
    assert sample["gpu"]["vendor"] == "intel"
    assert sample["gpu"]["driver"] == "xe"
    assert sample["gpu"]["act_mhz"] == 2150
    assert sample["gpu"]["busy_pct"] == 80.0
    assert sample["gpu_xe"]["gt0_act_mhz"] == 2150
    assert sample["gpu_xe"]["rcs_busy_pct"] == 80.0
    assert "GPU_PL1_THROTTLED" in sample["diagnosis_flags"]

    (cache_dir / "new_shaders.bin").unlink()
    bench = tel.bench_run(
        label="handheld-bench-test",
        measure_seconds=2.0,
        screen=screen,
        shader_cache_dir=str(cache_dir),
    )
    assert bench["shader_cache_growth_kb"] == 128
    assert bench["cold_shader_compile_warning"] is True
    assert Path(bench["summary_path"]).is_file()
    assert len(bench["screenshots"]) == 2


def test_amdgpu_rdna_telemetry_power_and_reaper_fdinfo(
    mock_env: tuple,
    fake_cdp: FakeCdpClient,
    fake_clock: FakeClock,
) -> None:
    """Verify Steam Deck / ROG Ally / Bazzite AMD RDNA zero-sudo telemetry and SteamOSManager1 TDP."""
    env, cmd_log, _ = mock_env

    # Populate AMD RDNA card1 (common on handhelds where card0 is simpledrm or display)
    card1 = env.sysfs_root / "class" / "drm" / "card1"
    dev = card1 / "device"
    hm = dev / "hwmon" / "hwmon3"
    hm.mkdir(parents=True, exist_ok=True)
    (dev / "uevent").write_text("DRIVER=amdgpu\nPCI_ID=1002:163F\n", encoding="utf-8")
    (dev / "pp_dpm_sclk").write_text("0: 200Mhz\n1: 1100Mhz *\n2: 1600Mhz\n", encoding="utf-8")
    (dev / "gpu_busy_percent").write_text("84\n", encoding="utf-8")
    (dev / "mem_info_vram_used").write_text(str(2048 * 1024 * 1024), encoding="utf-8")
    (dev / "mem_info_vram_total").write_text(str(4096 * 1024 * 1024), encoding="utf-8")
    (hm / "power1_average").write_text("14250000\n", encoding="utf-8")  # 14.25 W
    (hm / "power1_cap").write_text("15000000\n", encoding="utf-8")      # 15.00 W
    (hm / "temp1_input").write_text("68500\n", encoding="utf-8")        # 68.5 C

    # AMD Zen k10temp CPU sensor + 8 logical CPUs (Steam Deck)
    k10 = env.sysfs_root / "class" / "hwmon" / "hwmon0"
    k10.mkdir(parents=True, exist_ok=True)
    (k10 / "name").write_text("k10temp\n", encoding="utf-8")
    (k10 / "temp1_input").write_text("71200\n", encoding="utf-8")
    for core in range(8):
        cpuf = env.sysfs_root / "devices" / "system" / "cpu" / f"cpu{core}" / "cpufreq"
        cpuf.mkdir(parents=True, exist_ok=True)
        (cpuf / "scaling_cur_freq").write_text("2800000\n", encoding="utf-8")
        (cpuf / "scaling_max_freq").write_text("3500000\n", encoding="utf-8")

    # Simulate Steam reaper PID 8000 -> child game PID 8010 with amdgpu fdinfo (no MangoHud running!)
    (env.proc_root / "8000").mkdir(parents=True, exist_ok=True)
    (env.proc_root / "8000" / "comm").write_text("reaper\n", encoding="utf-8")
    (env.proc_root / "8000" / "stat").write_text("8000 (reaper) S 1 8000 8000 0 -1 0 0 0 0 0 10 5\n", encoding="utf-8")
    (env.proc_root / "8000" / "cmdline").write_bytes(b"/steam/reaper\x00SteamLaunch\x00AppId=1091500\x00")

    game_proc = env.proc_root / "8010"
    (game_proc / "fdinfo").mkdir(parents=True, exist_ok=True)
    (game_proc / "comm").write_text("game.exe\n", encoding="utf-8")
    (game_proc / "stat").write_text("8010 (game.exe) R 8000 8000 8000 0 -1 0 0 0 0 0 50 10\n", encoding="utf-8")
    (game_proc / "cmdline").write_bytes(b"Z:\\game.exe\x00")
    (game_proc / "fdinfo" / "9").write_text(
        "drm-driver:\tamdgpu\ndrm-client-id:\t55\ndrm-engine-gfx:\t1000000000 ns\n",
        encoding="utf-8",
    )

    def amd_sleep(dt: float) -> None:
        fake_clock.advance(dt)
        # +1.6s of GFX engine work over 2.0s window => 80.0% fdinfo busy
        (game_proc / "fdinfo" / "9").write_text(
            "drm-driver:\tamdgpu\ndrm-client-id:\t55\ndrm-engine-gfx:\t2600000000 ns\n",
            encoding="utf-8",
        )

    env.sleep = amd_sleep

    # Mock SteamOSManager1 TdpLimit1 introspection & set-property
    orig_run = env.run_cmd

    def amd_run_cmd(argv: list[str], **kwargs):
        cmd_log.append(list(argv))
        if argv[:3] == ["busctl", "--user", "introspect"] and "com.steampowered.SteamOSManager1" in argv:
            return agentd.CmdResult(returncode=0, stdout="com.steampowered.SteamOSManager1.TdpLimit1 interface")
        if argv[:3] == ["busctl", "--user", "set-property"]:
            return agentd.CmdResult(returncode=0, stdout="")
        return orig_run(argv, **kwargs)

    env.run_cmd = amd_run_cmd

    leases = agentd.LeaseManager(env)
    arb = agentd.WorkloadArbiter(env, leases)
    tel = agentd.TelemetryManager(env, fake_cdp, arb)

    sample = tel.perf_sample(window_seconds=2.0)
    assert sample["tracked_game_pid"] == 8010
    assert sample["gpu"]["vendor"] == "amd"
    assert sample["gpu"]["driver"] == "amdgpu"
    assert sample["gpu"]["card"] == "card1"
    assert sample["gpu"]["act_mhz"] == 1100
    assert sample["gpu"]["min_mhz"] == 200
    assert sample["gpu"]["max_mhz"] == 1600
    assert sample["gpu"]["busy_pct"] == 84.0
    assert sample["gpu"]["fdinfo_busy_pct"] == 80.0
    assert sample["gpu"]["power_w"] == 14.25
    assert sample["gpu"]["power_cap_w"] == 15.0
    assert sample["gpu"]["temp_c"] == 68.5
    assert sample["gpu"]["vram_used_mb"] == 2048.0
    assert sample["power"]["source"] == "amdgpu_hwmon"
    assert sample["power"]["pkg_w"] == 14.25
    assert sample["power"]["cap_w"] == 15.0
    assert sample["cpu"]["core_count"] == 8
    assert sample["cpu"]["avg_mhz"] == 2800.0
    assert sample["cpu"]["temp_pkg_c"] == 71.2

    pwr = tel.power_status(action="set_transient", tdp_watts=12)
    assert pwr["backend"] == "steamos_manager_amd"
    assert pwr["gpu_driver"] == "amdgpu"
    assert pwr["ppt_w"] == 14.25
    assert pwr["applied"]["steamos_manager_tdp"]["ok"] is True
    assert pwr["applied"]["steamos_manager_tdp"]["tdp_watts"] == 12


def test_intel_i915_fallback_telemetry(mock_env: tuple, fake_cdp: FakeCdpClient) -> None:
    env, _, _ = mock_env
    card0 = env.sysfs_root / "class" / "drm" / "card0"
    gt0 = card0 / "gt" / "gt0"
    gt0.mkdir(parents=True, exist_ok=True)
    (card0 / "device").mkdir(parents=True, exist_ok=True)
    (card0 / "device" / "uevent").write_text("DRIVER=i915\n", encoding="utf-8")
    (gt0 / "rps_act_freq_mhz").write_text("1350\n", encoding="utf-8")
    (gt0 / "rps_min_freq_mhz").write_text("300\n", encoding="utf-8")
    (gt0 / "rps_max_freq_mhz").write_text("1500\n", encoding="utf-8")
    (gt0 / "rc6_residency_ms").write_text("200\n", encoding="utf-8")

    tel = agentd.TelemetryManager(env, fake_cdp, agentd.WorkloadArbiter(env, agentd.LeaseManager(env)))
    sample = tel.perf_sample(window_seconds=0.5)
    assert sample["gpu"]["vendor"] == "intel"
    assert sample["gpu"]["driver"] == "i915"
    assert sample["gpu"]["act_mhz"] == 1350
    assert sample["gpu"]["max_mhz"] == 1500
