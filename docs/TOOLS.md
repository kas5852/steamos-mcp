# MCP Tools Reference

Every tool accepts an optional `target` parameter (defaults to `--host`, `STEAMOS_MCP_HOST`, `hosts.toml` `default_host` or `"steamos"`) and returns `{ "ok": bool, "target": str, "timestamp_cst": str, ... }`.

## Vision & UI

| Tool | Key Parameters | Return Shape |
|---|---|---|
| `screen_capture` | `format="jpeg"\|"png"`, `max_width=1280`, `crop`, `diff_against_id`, `ocr=False`, `prefer_pipewire=True` | JSON metadata (`capture_id`, `backend`, `local_path`, `mean_luma`, `diff`, `ocr_text`) + `ImageContent` |
| `screen_wait_change` | `condition="scene_settled"\|"scene_changed"\|"not_black"`, `threshold_pct=3.5`, `settle_seconds=1.5`, `timeout_seconds=30.0` | `{ "matched", "elapsed_seconds", "final_capture" }` + `ImageContent` |

## Controller & Input

| Tool | Key Parameters | Return Shape |
|---|---|---|
| `gamepad_mode` | `mode="player1_composite"\|"virtual_uinput"`, `uinput_profile="xbox360"\|"dualsense"`, `lease_id` | `{ "mode", "device_path", "uinput_connected", "held_buttons", "held_triggers", "active_sticks" }` |
| `gamepad_press` | `buttons: list[str]`, `chord=False`, `hold_ms=110`, `gap_ms=250`, `repeat=1`, `capture_after_ms`, `lease_id` | `{ "mode", "executed_events", "aborted", "elapsed_ms", "capture"? }` |
| `gamepad_hold` | `buttons: list[str]`, `duration_ms=1000`, `lease_id` | `{ "mode", "buttons", "aborted", "elapsed_ms" }` |
| `gamepad_stick` | `stick="left"\|"right"\|"both"`, `x`, `y`, `duration_ms=1500`, `trajectory="constant"\|"pan_sweep"\|"circle"`, `lease_id` | `{ "mode", "stick", "trajectory", "updates", "aborted", "elapsed_ms" }` |
| `gamepad_macro` | `steps: list[dict]`, `lease_id` (`press`, `hold`, `stick`, `wait_ms`, `wait_screen_settled`, `capture`) | `{ "steps_completed", "steps_total", "aborted", "shots" }` |
| `automation_stop` | `target` | `{ "aborted": true, "released_buttons", "released_triggers", "recentered_sticks" }` |

## Steam Library, Shortcuts & Artwork

| Tool | Key Parameters | Return Shape |
|---|---|---|
| `steam_list_apps` | `filter="all"\|"shortcuts"\|"installed"\|"running"`, `query` | `{ "count", "active_userid", "apps": [{ "appid", "gameid", "name", "is_shortcut", "installed", "running" }] }` |
| `steam_upsert_shortcut` | `name`, `exe`, `start_dir=""`, `icon=""`, `launch_options`, `compat_tool="native"`, `resolution_override=""`, `lease_id` | `{ "created", "appid", "gameid", "compat_verified", "vdf_backups", "config_vdf_backup" }` |
| `steam_set_artwork` | `appid`, `sgdb_query`, `sgdb_game_id`, `local_overrides`, `icon_path`, `logo_position`, `strict_dimensions=True`, `lease_id` | `{ "appid", "applied_slots", "slots_metadata", "contact_sheet_path" }` + 2x2 preview `ImageContent` |
| `steam_launch` | `appid`, `lease_id` | `{ "appid", "gameid", "name" }` |
| `steam_stop` | `appid`, `force=False`, `force_stop_user_game=False`, `lease_id` | `{ "appid", "gameid", "terminated", "fallback_signaled_pids"? }` |

## Telemetry & Benchmarking

| Tool | Key Parameters | Return Shape |
|---|---|---|
| `perf_sample` | `window_seconds=2.0`, `include_mangohud_csv=False`, `game_pid` | `{ "compositor", "power", "power_rapl", "gpu", "gpu_xe", "gpu_amd"?, "cpu", "cpu_thieves", "mangohud", "diagnosis_flags" }` |
| `bench_run` | `label`, `measure_seconds=15.0`, `macro_steps`, `shader_cache_dir`, `capture_screenshots=True`, `lease_id` | `{ "telemetry", "macro", "shader_cache_growth_kb", "cold_shader_compile_warning", "summary_path", "local_screenshots"? }` |

## Workload & Power Arbitration

| Tool | Key Parameters | Return Shape |
|---|---|---|
| `device_lease` | `action="acquire"\|"renew"\|"release"\|"status"`, `kind="observe"\|"bg_build"\|"interactive_game"\|"maintenance"`, `owner`, `ttl_seconds=900` | Lease object (`lease_id`, `remaining_seconds`) or `{ "active_leases", "reaped_count" }` |
| `bg_run` | `command: list[str]`, `cwd`, `nice=19`, `memory_max="12G"`, `wait_seconds=2.0`, `lease_id` | `{ "job_id", "unit", "pid", "state", "log_path", "log_tail", "arbiter" }` |
| `bg_status` | `job_id` | `{ "arbiter", "jobs" }` |
| `power_status` | `action="get"\|"set_game_profile"\|"set_transient"`, `appid="default"`, `tdp_watts`, `epp`, `cpu_boost`, `smart_boost`, `lease_id` | `{ "backend", "gpu_driver", "pl1_msr_w", "ppt_w"?, "ppt_cap_w"?, "cpu", "arbiter", "applied" }` |

## Shader Hygiene & Save Vault

| Tool | Key Parameters | Return Shape |
|---|---|---|
| `shader_cache_audit` | `launcher_path`, `cache_dir`, `expected_vk_icd`, `recommended_max_size="10G"`, `check_cpu_pinning=False` | `{ "ok", "cache_stats", "checks", "suggested_env_snippet" }` |
| `save_inspect` | `save_dir` | `{ "save_dir", "file_count", "files", "nested_title_id_bugs", "sync_conflicts" }` |
| `save_backup` | `save_dir`, `game_slug`, `label="backup"`, `allow_live_read=False`, `lease_id` | `{ "archive_path", "archive_sha256", "manifest_path", "file_count", "files" }` |
| `save_swap` | `save_dir`, `source_path`, `game_slug`, `preserve_files`, `ephemeral_bench_save=False`, `lease_id` | `{ "backup", "preserved_files_restored", "inspection_after" }` |
