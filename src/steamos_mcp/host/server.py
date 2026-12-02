"""FastMCP host server exposing all steamos-mcp tools over stdio."""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
from typing import Any, Literal

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # pragma: no cover - fallback for mcp<2
    from mcp.server.fastmcp import FastMCP  # type: ignore[no-redef]
from mcp.types import ImageContent, TextContent

from steamos_mcp.config import default_cache_dir, load_config
from steamos_mcp.host.artwork import ArtworkValidationError, prepare_artwork_bundle
from steamos_mcp.host.transport import TransportPool
from steamos_mcp.host.vision import VisionVault
from steamos_mcp.protocol import RpcClientError, cst_now_iso


def _json_text(payload: dict[str, Any]) -> TextContent:
    return TextContent(type="text", text=json.dumps(payload, indent=2, ensure_ascii=False))


def _envelope_ok(target: str, data: dict[str, Any]) -> dict[str, Any]:
    ts = data.pop("_timestamp_cst", None) or cst_now_iso()
    return {"ok": True, "target": target, "timestamp_cst": ts, **data}


def _envelope_err(target: str, code: str, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "target": target,
        "timestamp_cst": cst_now_iso(),
        "error": {"code": code, "message": message, "data": data or {}},
    }


def create_server(
    *,
    pool: TransportPool | None = None,
    cache_dir: Path | None = None,
    config_path: Path | None = None,
    default_target: str | None = None,
) -> FastMCP:
    """Create and configure the steamos-mcp FastMCP instance."""
    resolved_cache = cache_dir or default_cache_dir()
    if pool is not None:
        resolved_pool = pool
        if default_target:
            resolved_pool.default_target = default_target
    else:
        targets, resolved_default = load_config(config_path=config_path, default_target=default_target)
        resolved_pool = TransportPool(targets, default_target=resolved_default)
    vault = VisionVault(resolved_cache)

    mcp = FastMCP(
        "steamos-mcp",
        instructions=(
            "SteamOS and Linux handheld testing, PipeWire vision, InputPlumber Player 1 controller driving, "
            "Steam CEF shortcuts & 4-slot artwork, zero-sudo AMD RDNA / Intel Xe telemetry, cgroup v2 build freezing, "
            "and shader/save hygiene."
        ),
    )

    def _resolve_target(target: str | None) -> str:
        return target or resolved_pool.default_target

    def _call(
        target: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return resolved_pool.call(target, method, params or {}, timeout=timeout)

    # ------------------------------------------------------------------
    # Vision & UI
    # ------------------------------------------------------------------

    @mcp.tool()
    def screen_capture(
        target: str | None = None,
        format: Literal["jpeg", "png"] = "jpeg",
        max_width: int = 1280,
        crop: dict[str, int] | None = None,
        diff_against_id: str | None = None,
        ocr: bool = False,
        prefer_pipewire: bool = True,
        return_image: bool = True,
    ) -> list[TextContent | ImageContent]:
        """Capture composited Gamescope output via PipeWire (auto-suspends after 15s) or gamescopectl fallback."""
        t = _resolve_target(target)
        try:
            raw = _call(
                t,
                "screen_capture",
                {"format": format, "max_width": max_width, "prefer_pipewire": prefer_pipewire},
                timeout=20.0,
            )
            image_b64 = raw.pop("image_b64")
            meta, img_bytes, mime = vault.store_capture(
                target=t,
                capture_id=raw["capture_id"],
                image_b64=image_b64,
                fmt=format,
                crop=crop,
                diff_against_id=diff_against_id,
                run_ocr=ocr,
            )
            payload = _envelope_ok(t, {**raw, **meta})
            blocks: list[TextContent | ImageContent] = [_json_text(payload)]
            if return_image:
                blocks.append(
                    ImageContent(
                        type="image",
                        data=base64.b64encode(img_bytes).decode("ascii"),
                        mimeType=mime,
                    )
                )
            return blocks
        except RpcClientError as exc:
            return [_json_text(_envelope_err(t, exc.code, exc.message, exc.data))]

    @mcp.tool()
    def screen_wait_change(
        target: str | None = None,
        condition: Literal["scene_changed", "scene_settled", "not_black"] = "scene_settled",
        threshold_pct: float = 3.5,
        settle_seconds: float = 1.5,
        timeout_seconds: float = 30.0,
        return_image: bool = True,
    ) -> list[TextContent | ImageContent]:
        """Wait on-device until the screen changes, settles after loading, or is no longer black."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "screen_wait_change",
                {
                    "condition": condition,
                    "threshold_pct": threshold_pct,
                    "settle_seconds": settle_seconds,
                    "timeout_seconds": timeout_seconds,
                },
                timeout=timeout_seconds + 15.0,
            )
            final_cap = res.get("final_capture")
            blocks: list[TextContent | ImageContent] = []
            img_block = None
            if isinstance(final_cap, dict) and "image_b64" in final_cap:
                b64 = final_cap.pop("image_b64")
                meta, img_bytes, mime = vault.store_capture(
                    target=t,
                    capture_id=final_cap["capture_id"],
                    image_b64=b64,
                    fmt=final_cap.get("format", "jpeg"),
                )
                final_cap.update(meta)
                if return_image:
                    img_block = ImageContent(
                        type="image",
                        data=base64.b64encode(img_bytes).decode("ascii"),
                        mimeType=mime,
                    )
            blocks.append(_json_text(_envelope_ok(t, res)))
            if img_block is not None:
                blocks.append(img_block)
            return blocks
        except RpcClientError as exc:
            return [_json_text(_envelope_err(t, exc.code, exc.message, exc.data))]

    # ------------------------------------------------------------------
    # Controller & Input
    # ------------------------------------------------------------------

    @mcp.tool()
    def gamepad_mode(
        target: str | None = None,
        mode: Literal["player1_composite", "virtual_uinput"] | None = None,
        uinput_profile: Literal["xbox360", "dualsense"] = "xbox360",
        lease_id: str | None = None,
        attach_to_live_game: bool = False,
    ) -> dict[str, Any]:
        """Inspect or switch controller backend (InputPlumber Player 1 default or persistent /dev/uinput)."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "gamepad_mode",
                {
                    "mode": mode,
                    "uinput_profile": uinput_profile,
                    "lease_id": lease_id,
                    "attach_to_live_game": attach_to_live_game,
                },
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def gamepad_press(
        buttons: list[str],
        target: str | None = None,
        chord: bool = False,
        hold_ms: int = 110,
        gap_ms: int = 250,
        repeat: int = 1,
        capture_after_ms: int | None = None,
        lease_id: str | None = None,
        attach_to_live_game: bool = False,
    ) -> dict[str, Any]:
        """Press a gamepad button, simultaneous chord, or sequence via InputPlumber Player 1 (zero sudo)."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "gamepad_press",
                {
                    "buttons": buttons,
                    "chord": chord,
                    "hold_ms": hold_ms,
                    "gap_ms": gap_ms,
                    "repeat": repeat,
                    "capture_after_ms": capture_after_ms,
                    "lease_id": lease_id,
                    "attach_to_live_game": attach_to_live_game,
                },
                timeout=max(20.0, ((hold_ms + gap_ms) * max(1, repeat) * len(buttons)) / 1000.0 + 15.0),
            )
            if isinstance(res.get("capture"), dict) and "image_b64" in res["capture"]:
                cap = res["capture"]
                b64 = cap.pop("image_b64")
                meta, _, _ = vault.store_capture(
                    target=t,
                    capture_id=cap["capture_id"],
                    image_b64=b64,
                    fmt=cap.get("format", "jpeg"),
                )
                cap.update(meta)
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def gamepad_hold(
        buttons: list[str],
        duration_ms: int = 1000,
        target: str | None = None,
        lease_id: str | None = None,
        attach_to_live_game: bool = False,
    ) -> dict[str, Any]:
        """Hold one or more gamepad buttons/triggers for duration_ms with guaranteed release on error/abort."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "gamepad_hold",
                {
                    "buttons": buttons,
                    "duration_ms": duration_ms,
                    "lease_id": lease_id,
                    "attach_to_live_game": attach_to_live_game,
                },
                timeout=max(15.0, duration_ms / 1000.0 + 10.0),
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def gamepad_stick(
        stick: Literal["left", "right", "both"] = "right",
        x: float = 0.75,
        y: float = 0.0,
        duration_ms: int = 1500,
        trajectory: Literal["constant", "pan_sweep", "circle"] = "constant",
        target: str | None = None,
        lease_id: str | None = None,
        attach_to_live_game: bool = False,
    ) -> dict[str, Any]:
        """Drive left/right analog stick (constant, smooth sine pan_sweep, or circle) with guaranteed recenter."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "gamepad_stick",
                {
                    "stick": stick,
                    "x": x,
                    "y": y,
                    "duration_ms": duration_ms,
                    "trajectory": trajectory,
                    "lease_id": lease_id,
                    "attach_to_live_game": attach_to_live_game,
                },
                timeout=max(15.0, duration_ms / 1000.0 + 10.0),
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def gamepad_macro(
        steps: list[dict[str, Any]],
        target: str | None = None,
        lease_id: str | None = None,
        attach_to_live_game: bool = False,
    ) -> dict[str, Any]:
        """Execute sequential steps (press, hold, stick, wait_ms, wait_screen_settled, capture) inside steamos-agentd."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "gamepad_macro",
                {
                    "steps": steps,
                    "lease_id": lease_id,
                    "attach_to_live_game": attach_to_live_game,
                },
                timeout=120.0,
            )
            for shot in res.get("shots", []):
                if isinstance(shot, dict) and "image_b64" in shot:
                    b64 = shot.pop("image_b64")
                    meta, _, _ = vault.store_capture(
                        target=t,
                        capture_id=shot["capture_id"],
                        image_b64=b64,
                        fmt=shot.get("format", "jpeg"),
                    )
                    shot.update(meta)
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def automation_stop(target: str | None = None) -> dict[str, Any]:
        """Hard abort/killswitch: immediately stops any running macro and releases all held buttons/sticks."""
        t = _resolve_target(target)
        try:
            res = _call(t, "automation_stop", {}, timeout=10.0)
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    # ------------------------------------------------------------------
    # Steam Library, Shortcuts & 4-Slot Artwork
    # ------------------------------------------------------------------

    @mcp.tool()
    def steam_list_apps(
        target: str | None = None,
        filter: Literal["all", "shortcuts", "installed", "running"] = "all",
        query: str | None = None,
    ) -> dict[str, Any]:
        """List Steam apps and Non-Steam shortcuts live via SharedJSContext CEF."""
        t = _resolve_target(target)
        try:
            res = _call(t, "steam_list_apps", {"filter": filter, "query": query})
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def steam_upsert_shortcut(
        name: str,
        exe: str,
        target: str | None = None,
        start_dir: str = "",
        icon: str = "",
        launch_options: str | None = None,
        compat_tool: str = "native",
        resolution_override: str = "",
        disable_gamescope_framelimit: bool = False,
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently add/update a Non-Steam shortcut with shortcuts.vdf backup and binary/Proton pre-flight checks."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "steam_upsert_shortcut",
                {
                    "name": name,
                    "exe": exe,
                    "start_dir": start_dir,
                    "icon": icon,
                    "launch_options": launch_options,
                    "compat_tool": compat_tool,
                    "resolution_override": resolution_override,
                    "disable_gamescope_framelimit": disable_gamescope_framelimit,
                    "lease_id": lease_id,
                },
                timeout=40.0,
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def steam_set_artwork(
        appid: int,
        target: str | None = None,
        sgdb_query: str | None = None,
        sgdb_game_id: int | None = None,
        local_overrides: dict[str, str | None] | None = None,
        icon_path: str | None = None,
        logo_position: dict[str, Any] | None = None,
        strict_dimensions: bool = True,
        return_contact_sheet: bool = True,
        lease_id: str | None = None,
    ) -> list[TextContent | ImageContent]:
        """Fetch/validate 4-slot Steam artwork (cover, hero, transparent logo, header), push via CEF, and return a 2x2 preview."""
        t = _resolve_target(target)
        try:
            resolved_pool.get(t)
            validated, sheet_path, sheet_bytes = prepare_artwork_bundle(
                appid=appid,
                output_dir=resolved_cache / t / "artwork",
                sgdb_query=sgdb_query,
                sgdb_game_id=sgdb_game_id,
                local_overrides=local_overrides,
                strict_dimensions=strict_dimensions,
            )
            remote_res = _call(
                t,
                "steam_set_artwork",
                {
                    "appid": appid,
                    "slots": [v.to_rpc_slot() for v in validated],
                    "logo_position": logo_position,
                    "icon_path": icon_path,
                    "lease_id": lease_id,
                },
                timeout=60.0,
            )
            payload = _envelope_ok(
                t,
                {
                    **remote_res,
                    "slots_metadata": [v.to_meta() for v in validated],
                    "contact_sheet_path": str(sheet_path),
                },
            )
            blocks: list[TextContent | ImageContent] = [_json_text(payload)]
            if return_contact_sheet:
                blocks.append(
                    ImageContent(
                        type="image",
                        data=base64.b64encode(sheet_bytes).decode("ascii"),
                        mimeType="image/png",
                    )
                )
            return blocks
        except ArtworkValidationError as exc:
            return [_json_text(_envelope_err(t, "ERR_ARTWORK_INVALID", str(exc)))]
        except RpcClientError as exc:
            return [_json_text(_envelope_err(t, exc.code, exc.message, exc.data))]

    @mcp.tool()
    def steam_launch(
        appid: int,
        target: str | None = None,
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        """Launch a Steam app or Non-Steam shortcut via SharedJSContext RunGame(m_gameid)."""
        t = _resolve_target(target)
        try:
            res = _call(t, "steam_launch", {"appid": appid, "lease_id": lease_id})
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def steam_stop(
        appid: int,
        target: str | None = None,
        force: bool = False,
        force_stop_user_game: bool = False,
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        """Gracefully terminate a running Steam game (protects human-launched games unless force_stop_user_game=True)."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "steam_stop",
                {
                    "appid": appid,
                    "force": force,
                    "force_stop_user_game": force_stop_user_game,
                    "lease_id": lease_id,
                },
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    # ------------------------------------------------------------------
    # Telemetry & Benchmarking
    # ------------------------------------------------------------------

    @mcp.tool()
    def perf_sample(
        target: str | None = None,
        window_seconds: float = 2.0,
        include_mangohud_csv: bool = False,
        game_pid: int | None = None,
    ) -> dict[str, Any]:
        """Zero-sudo hardware & compositor snapshot: xprop focus/FPS limit, AMD RDNA or Intel Xe GPU%, RAPL/hwmon watts, CPU clocks, thieves, optional MangoHud CSV."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "perf_sample",
                {
                    "window_seconds": window_seconds,
                    "include_mangohud_csv": include_mangohud_csv,
                    "game_pid": game_pid,
                },
                timeout=max(15.0, window_seconds + 15.0),
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def bench_run(
        label: str,
        target: str | None = None,
        measure_seconds: float = 15.0,
        macro_steps: list[dict[str, Any]] | None = None,
        shader_cache_dir: str | None = None,
        capture_screenshots: bool = True,
        lease_id: str | None = None,
        attach_to_live_game: bool = False,
    ) -> dict[str, Any]:
        """Run an N-second structured benchmark with optional gamepad macro, before/after screenshots, cache-growth check, and MangoHud+telemetry summary."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "bench_run",
                {
                    "label": label,
                    "measure_seconds": measure_seconds,
                    "macro_steps": macro_steps,
                    "shader_cache_dir": shader_cache_dir,
                    "capture_screenshots": capture_screenshots,
                    "lease_id": lease_id,
                    "attach_to_live_game": attach_to_live_game,
                },
                timeout=max(30.0, measure_seconds + 30.0),
            )
            local_shots = []
            for shot in res.pop("screenshots_full", []):
                if isinstance(shot, dict) and "image_b64" in shot:
                    b64 = shot.pop("image_b64")
                    meta, _, _ = vault.store_capture(
                        target=t,
                        capture_id=shot["capture_id"],
                        image_b64=b64,
                        fmt=shot.get("format", "jpeg"),
                    )
                    local_shots.append({**shot, **meta})
            if local_shots:
                res["local_screenshots"] = local_shots
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    # ------------------------------------------------------------------
    # Workload & TDP Arbitration
    # ------------------------------------------------------------------

    @mcp.tool()
    def device_lease(
        action: Literal["acquire", "renew", "release", "status"] = "status",
        target: str | None = None,
        kind: Literal["observe", "bg_build", "interactive_game", "maintenance"] = "interactive_game",
        owner: str = "steamos-mcp",
        reason: str = "",
        ttl_seconds: float = 900.0,
        lease_id: str | None = None,
        pid: int | None = None,
        attach_to_live_game: bool = False,
    ) -> dict[str, Any]:
        """Manage typed TTL coordination leases with PID expiry and human-session protection."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "device_lease",
                {
                    "action": action,
                    "kind": kind,
                    "owner": owner,
                    "reason": reason,
                    "ttl_seconds": ttl_seconds,
                    "lease_id": lease_id,
                    "pid": pid,
                    "attach_to_live_game": attach_to_live_game,
                },
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def bg_run(
        command: list[str],
        target: str | None = None,
        cwd: str | None = None,
        nice: int = 19,
        memory_max: str = "12G",
        wait_seconds: float = 2.0,
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        """Run heavy background builds/prep inside steamos-mcp-bg.slice (auto-frozen to 0.00W during live gameplay)."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "bg_run",
                {
                    "command": command,
                    "cwd": cwd,
                    "nice": nice,
                    "memory_max": memory_max,
                    "wait_seconds": wait_seconds,
                    "lease_id": lease_id,
                },
                timeout=max(15.0, wait_seconds + 10.0),
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def bg_status(
        target: str | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        """Inspect steamos-mcp-bg.slice background jobs, cgroup.freeze state, arbiter state, and rogue compilers."""
        t = _resolve_target(target)
        try:
            res = _call(t, "bg_status", {"job_id": job_id})
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def power_status(
        target: str | None = None,
        action: Literal["get", "set_game_profile", "set_transient"] = "get",
        appid: str = "default",
        tdp_watts: int | None = None,
        epp: str | None = None,
        cpu_boost: bool | None = None,
        smart_boost: bool | None = None,
        lease_id: str | None = None,
        attach_to_live_game: bool = False,
    ) -> dict[str, Any]:
        """Read or configure SteamOSManager1 AMD TDP or Intel RAPL / SimpleDeckyTDP power profiles."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "power_status",
                {
                    "action": action,
                    "appid": appid,
                    "tdp_watts": tdp_watts,
                    "epp": epp,
                    "cpu_boost": cpu_boost,
                    "smart_boost": smart_boost,
                    "lease_id": lease_id,
                    "attach_to_live_game": attach_to_live_game,
                },
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    # ------------------------------------------------------------------
    # Launcher Shader Hygiene & Saves
    # ------------------------------------------------------------------

    @mcp.tool()
    def shader_cache_audit(
        target: str | None = None,
        launcher_path: str | None = None,
        cache_dir: str | None = None,
        expected_vk_icd: str | None = None,
        recommended_max_size: str = "10G",
        check_cpu_pinning: bool = False,
    ) -> dict[str, Any]:
        """Audit a launcher script and Mesa shader cache for per-game isolation, cache limits, ICD overrides, and layer hygiene."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "shader_cache_audit",
                {
                    "launcher_path": launcher_path,
                    "cache_dir": cache_dir,
                    "expected_vk_icd": expected_vk_icd,
                    "recommended_max_size": recommended_max_size,
                    "check_cpu_pinning": check_cpu_pinning,
                },
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def save_inspect(
        save_dir: str,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Inspect a save directory: SHA-256 hashes, timestamps, nested Title-ID bugs, and Syncthing conflicts."""
        t = _resolve_target(target)
        try:
            res = _call(t, "save_inspect", {"save_dir": save_dir})
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def save_backup(
        save_dir: str,
        game_slug: str,
        target: str | None = None,
        label: str = "backup",
        allow_live_read: bool = False,
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a timestamped SHA-256-manifested backup archive of a save directory."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "save_backup",
                {
                    "save_dir": save_dir,
                    "game_slug": game_slug,
                    "label": label,
                    "allow_live_read": allow_live_read,
                    "lease_id": lease_id,
                },
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    @mcp.tool()
    def save_swap(
        save_dir: str,
        source_path: str,
        game_slug: str,
        target: str | None = None,
        preserve_files: list[str] | None = None,
        ephemeral_bench_save: bool = False,
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        """Safely swap a test save: mandatory SHA-256 backup first, preserves local settings files, blocks nested Title-ID and symlink bugs."""
        t = _resolve_target(target)
        try:
            res = _call(
                t,
                "save_swap",
                {
                    "save_dir": save_dir,
                    "source_path": source_path,
                    "game_slug": game_slug,
                    "preserve_files": preserve_files,
                    "ephemeral_bench_save": ephemeral_bench_save,
                    "lease_id": lease_id,
                },
            )
            return _envelope_ok(t, res)
        except RpcClientError as exc:
            return _envelope_err(t, exc.code, exc.message, exc.data)

    return mcp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="steamos-mcp",
        description="SteamOS and Linux handheld testing, control, telemetry, and workload arbitration MCP server (stdio).",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Default target alias or SSH host (overrides STEAMOS_MCP_HOST; default: 'steamos')",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional TOML/JSON target config file (default: ~/.config/steamos-mcp/hosts.toml)",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Local cache directory for screenshots & artwork sheets (default: /tmp/steamos-mcp)",
    )
    args = parser.parse_args(argv)
    server = create_server(
        config_path=args.config,
        cache_dir=args.cache_dir,
        default_target=args.host,
    )
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
