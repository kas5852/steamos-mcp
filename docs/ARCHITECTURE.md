# Architecture

`steamos-mcp` splits responsibilities between a thin host MCP server and a zero-dependency user daemon on the handheld.

```
MCP Client (stdio)
  -> steamos-mcp (Python >= 3.11, FastMCP, Pillow, httpx)
  -> SSH ControlMaster Unix socket tunnel (-L /tmp/.../agent.sock:/run/user/1000/steamos-mcp.sock)
  -> steamos-agentd (Python stdlib only, ~/.local/share/steamos-mcp/steamos_agentd.py)
```

## Transport & Framing

- `SshUnixTunnelTransport` opens a persistent `ControlMaster=auto` SSH tunnel forwarding a local temporary Unix socket to `/run/user/1000/steamos-mcp.sock`.
- Frames use `4-byte` big-endian length prefixes (`!I`, `32 MiB` ceiling) carrying UTF-8 JSON-RPC 2.0 payloads.
- Dropped SSH sockets reconnect automatically on the next tool call.

## SteamOS Immutable A/B Survival

- SteamOS and Bazzite replace the root filesystem on OS updates.
- `agent/install.sh` writes exclusively under `~/.local/share/steamos-mcp/`, `~/.local/state/steamos-mcp/` and `~/.config/systemd/user/`.
- `steamos_agentd.py` imports Python standard-library modules only (enforced in CI via AST inspection). Zero `sudo`, `pacman` or `pip` packages are needed on the handheld.

## PipeWire Gamescope Capture

- `ScreenCaptureManager` queries `pw-dump` for the `gamescope` PipeWire node and grabs a single frame through `gst-launch-1.0 pipewiresrc`.
- An idle timer tears down any lingering capture stream after 15 seconds so the `gamescope` PipeWire node returns to `suspended` when idle.
- When PipeWire or GStreamer is unavailable, capture falls back to `gamescopectl screenshot` and verifies the PNG `IEND` trailer before reading.

## InputPlumber Player 1 vs `/dev/uinput`

- Default `player1_composite` mode sends `SendEvent` and `SendButtonChord` calls over system D-Bus to `org.shadowblip.InputPlumber` (`CompositeDevice0`). Games see inputs on Player 1 with zero `sudo` and zero controller hotplug spam.
- Optional `virtual_uinput` mode keeps a single persistent `/dev/uinput` Xbox 360 (`045e:028e`) or DualSense (`054c:0ce6`) virtual pad open across calls.
- Active buttons, triggers and sticks are journaled to `/run/user/1000/steamos-mcp/active_inputs.json` before emission. Socket EOF, exceptions, `automation_stop` and `ExecStopPost --cleanup` release all inputs immediately.

## 250ms Cgroup v2 Build Freezer

- Background builds launched through `bg_run` run inside `steamos-mcp-bg.slice` (`CPUWeight=1`, `IOSchedulingClass=idle`).
- `WorkloadArbiter` polls `xprop -root GAMESCOPE_FOCUSED_APP`, Steam `reaper` (`SteamLaunch AppId=`) processes and `interactive_game` leases every 250ms.
- On game activity, the arbiter writes `1` to `cgroup.freeze`, halting background compiler threads in `<10 ms` at `0.00 W` CPU draw. It stays frozen across Steam Quick Access Menu (`769`) focus switches while `reaper` remains alive and thaws (`0`) after a 10s post-exit debounce.

## Cross-Vendor Zero-Sudo Telemetry

- `TelemetryManager` inspects `/sys/class/drm/card*` to select `amdgpu`, `xe` or `i915` automatically.
- AMD RDNA (`amdgpu` on Steam Deck LCD/OLED, ROG Ally, Legion Go and Bazzite) reads `pp_dpm_sclk`, `gpu_busy_percent`, `mem_info_vram_used`, `hwmon` `power1_average` / `power1_cap` / `temp1_input` and per-process `/proc/<pid>/fdinfo` `drm-engine-gfx` nanosecond deltas.
- Intel (`xe` on Panther Lake / Lunar Lake / OneXPlayer 3 plus `i915` fallback) reads `tile0/gt0/freq0`, `gtidle/idle_residency_ms`, throttle reasons, `intel-rapl` MSR + MMIO microjoule counters with wraparound handling and `fdinfo` `drm-cycles-rcs` deltas.
- Steam userdata directories (`~/.local/share/Steam/userdata/<id>`) are discovered dynamically from `loginusers.vdf` (`MostRecent`) and directory mtimes.
