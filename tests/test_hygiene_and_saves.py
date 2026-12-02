"""Tests for shader_cache_audit and save_inspect / save_backup / save_swap."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path

import pytest

from tests.conftest import agentd


def test_shader_cache_audit_clean_vs_broken_launchers_and_custom_icd(tmp_path: Path) -> None:
    cache_dir = tmp_path / "mesa-demo"
    cache_dir.mkdir()
    (cache_dir / "mesa_shader_cache_sf").write_bytes(b"\x00" * 4096)

    clean_script = tmp_path / "play-demo.sh"
    clean_script.write_text(
        "#!/usr/bin/env bash\n"
        "unset VK_ADD_LAYER_PATH VK_LOADER_LAYERS_ENABLE\n"
        "export DISABLE_VK_LAYER_VALVE_steam_fossilize_1=1\n"
        f"export MESA_SHADER_CACHE_DIR={cache_dir}\n"
        "export MESA_SHADER_CACHE_MAX_SIZE=12G\n"
        "export MESA_DISK_CACHE_SINGLE_FILE=1\n"
        "export VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.x86_64.json\n"
        "exec taskset -c 0-7 ./demo-game\n",
        encoding="utf-8",
    )
    res_clean = agentd.audit_shader_cache(
        launcher_path=str(clean_script),
        home_dir=tmp_path,
        expected_vk_icd="radeon_icd",
        recommended_max_size="12G",
        check_cpu_pinning=True,
    )
    assert res_clean["ok"] is True
    assert all(c["status"] == "pass" for c in res_clean["checks"])
    assert res_clean["suggested_env_snippet"] is None

    # Broken launcher: CRLF, missing isolated cache dir, forced layer without cleanup, foreign vulkan_pipelines.bin
    (cache_dir / "vulkan_pipelines.bin").write_bytes(b"foreign-gpu")
    bad_script = tmp_path / "bad.sh"
    bad_script.write_bytes(
        b"#!/usr/bin/env bash\r\n"
        b"export VK_LOADER_LAYERS_ENABLE=VK_LAYER_CUSTOM_BROKEN\r\n"
        b"exec ./game\r\n"
    )
    res_bad = agentd.audit_shader_cache(
        launcher_path=str(bad_script),
        cache_dir=str(cache_dir),
        home_dir=tmp_path,
        expected_vk_icd="intel_icd",
        recommended_max_size="8G",
        check_cpu_pinning=True,
    )
    assert res_bad["ok"] is False
    statuses = {c["rule"]: c["status"] for c in res_bad["checks"]}
    assert statuses["lf_line_endings"] == "fail"
    assert statuses["isolated_mesa_cache_dir"] == "fail"
    assert statuses["vulkan_layer_hygiene"] == "fail"
    assert statuses["vk_driver_icd"] == "warn"
    assert statuses["hybrid_cpu_pinning"] == "warn"
    assert statuses["no_foreign_vulkan_pipelines"] == "warn"
    snippet = res_bad["suggested_env_snippet"] or ""
    assert "MESA_SHADER_CACHE_DIR" in snippet
    assert "MESA_SHADER_CACHE_MAX_SIZE=8G" in snippet


def test_save_backup_and_swap_preserves_option_and_config_sav(mock_env: tuple, tmp_path: Path) -> None:
    env, _, _ = mock_env
    saves = agentd.SaveManager(env)

    title_id = "01007EF00011E000"
    live_dir = tmp_path / "saves" / title_id
    live_dir.mkdir(parents=True)
    (live_dir / "slot0.sav").write_bytes(b"REAL-PLAYER-SAVE")
    (live_dir / "option.sav").write_bytes(b"LOCAL-DEVICE-DISPLAY-SETTINGS")
    (live_dir / "config.sav").write_bytes(b"LOCAL-DEVICE-CONTROLS")
    (live_dir / "slot0.sync-conflict-20261201.sav").write_bytes(b"conflict")

    insp = saves.inspect(str(live_dir))
    assert insp["file_count"] == 4
    assert insp["sync_conflicts"] == ["slot0.sync-conflict-20261201.sav"]

    with pytest.raises(agentd.RpcError) as exc_live:
        saves.backup(save_dir=str(live_dir), game_slug="demo_game", game_active=True)
    assert exc_live.value.code == "ERR_GAME_RUNNING"

    bench_src = tmp_path / "bench_save"
    bench_src.mkdir()
    (bench_src / "slot0.sav").write_bytes(b"100PCT-BENCHMARK-SAVE")
    (bench_src / "option.sav").write_bytes(b"FOREIGN-720P-SETTINGS-DO-NOT-USE")
    (bench_src / "extra.sav").write_bytes(b"EXTRA")

    res = saves.swap(
        save_dir=str(live_dir),
        source_path=str(bench_src),
        game_slug="demo_game",
        ephemeral_bench_save=True,
    )
    assert Path(res["backup"]["archive_path"]).is_file()
    manifest = json.loads(Path(res["backup"]["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["file_count"] == 4
    assert len(manifest["archive_sha256"]) == 64

    assert (live_dir / "slot0.sav").read_bytes() == b"100PCT-BENCHMARK-SAVE"
    assert (live_dir / "extra.sav").read_bytes() == b"EXTRA"
    assert (live_dir / "option.sav").read_bytes() == b"LOCAL-DEVICE-DISPLAY-SETTINGS"
    assert (live_dir / "config.sav").read_bytes() == b"LOCAL-DEVICE-CONTROLS"
    assert set(res["preserved_files_restored"]) == {"option.sav", "config.sav"}


def test_save_swap_blocks_nested_title_id_and_tar_traversal(mock_env: tuple, tmp_path: Path) -> None:
    env, _, _ = mock_env
    saves = agentd.SaveManager(env)

    title_id = "01007EF00011E000"
    live_dir = tmp_path / "saves" / title_id
    live_dir.mkdir(parents=True)
    (live_dir / "slot0.sav").write_bytes(b"SAFE")

    nested_src = tmp_path / "bad_nested"
    (nested_src / title_id).mkdir(parents=True)
    (nested_src / title_id / "slot0.sav").write_bytes(b"NESTED")
    with pytest.raises(agentd.RpcError) as exc_nest:
        saves.swap(save_dir=str(live_dir), source_path=str(nested_src), game_slug="demo_game")
    assert exc_nest.value.code == "ERR_NESTED_TITLE_ID"
    assert (live_dir / "slot0.sav").read_bytes() == b"SAFE"

    evil_tar = tmp_path / "evil.tar.gz"
    dummy = tmp_path / "dummy.txt"
    dummy.write_text("pwn", encoding="utf-8")
    with tarfile.open(evil_tar, "w:gz") as tar:
        tar.add(dummy, arcname="../../escape.txt")
    with pytest.raises(agentd.RpcError) as exc_tar:
        saves.swap(save_dir=str(live_dir), source_path=str(evil_tar), game_slug="demo_game")
    assert exc_tar.value.code == "ERR_UNSAFE_ARCHIVE"
