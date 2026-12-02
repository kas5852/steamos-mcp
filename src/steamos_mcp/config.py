"""Multi-host target configuration for steamos-mcp."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_HOST = "steamos"


def default_host() -> str:
    """Return the active default target alias from STEAMOS_MCP_HOST or 'steamos'."""
    env_host = os.environ.get("STEAMOS_MCP_HOST", "").strip()
    return env_host or DEFAULT_HOST


@dataclass(frozen=True)
class HostTargetConfig:
    name: str
    ssh_host: str
    ssh_user: str | None = None
    ssh_port: int | None = None
    remote_socket: str = "/run/user/1000/steamos-mcp.sock"
    local_socket_override: str | None = None  # Direct local Unix socket (tests / local dev)
    control_persist_seconds: int = 300
    connect_timeout_seconds: float = 10.0
    default_request_timeout_seconds: float = 30.0
    ssh_extra_args: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not self.ssh_host or self.ssh_host.startswith("-") or any(c in self.ssh_host for c in ("\x00", "\n", "\r")):
            raise ValueError(f"Unsafe or invalid ssh_host: {self.ssh_host!r}")
        if self.ssh_user is not None and (
            not self.ssh_user or self.ssh_user.startswith("-") or any(c in self.ssh_user for c in ("\x00", "\n", "\r"))
        ):
            raise ValueError(f"Unsafe or invalid ssh_user: {self.ssh_user!r}")

    def ssh_destination(self) -> str:
        return f"{self.ssh_user}@{self.ssh_host}" if self.ssh_user else self.ssh_host


DEFAULT_TARGETS: dict[str, HostTargetConfig] = {
    "steamos": HostTargetConfig(
        name="steamos",
        ssh_host="steamos",
        remote_socket="/run/user/1000/steamos-mcp.sock",
    ),
    "steamdeck": HostTargetConfig(
        name="steamdeck",
        ssh_host="steamdeck",
        remote_socket="/run/user/1000/steamos-mcp.sock",
    ),
}


def _resolve_config_path(config_path: Path | None = None) -> Path | None:
    if config_path is not None:
        return config_path.expanduser()
    env_cfg = os.environ.get("STEAMOS_MCP_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg).expanduser()
    cfg_dir = Path.home() / ".config" / "steamos-mcp"
    toml_path = cfg_dir / "hosts.toml"
    if toml_path.is_file():
        return toml_path
    json_path = cfg_dir / "targets.json"
    if json_path.is_file():
        return json_path
    return None


def _parse_raw_config(path: Path) -> tuple[dict[str, Any], str | None]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".toml":
        data = tomllib.loads(text)
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        return {}, None
    cfg_default = data.get("default_host")
    default_str = str(cfg_default).strip() if isinstance(cfg_default, str) and cfg_default.strip() else None
    hosts_section = data.get("hosts")
    if isinstance(hosts_section, dict):
        return hosts_section, default_str
    return {k: v for k, v in data.items() if k != "default_host" and isinstance(v, dict)}, default_str


def load_config(
    config_path: Path | None = None,
    default_target: str | None = None,
) -> tuple[dict[str, HostTargetConfig], str]:
    """Load targets from hosts.toml / targets.json and resolve the active default target."""
    targets = dict(DEFAULT_TARGETS)
    cfg_default: str | None = None
    path = _resolve_config_path(config_path)
    if path is not None and path.is_file():
        raw_hosts, cfg_default = _parse_raw_config(path)
        for name, cfg in raw_hosts.items():
            if not isinstance(cfg, dict):
                continue
            targets[name] = HostTargetConfig(
                name=name,
                ssh_host=str(cfg.get("ssh_host", name)),
                ssh_user=cfg.get("ssh_user"),
                ssh_port=int(cfg["ssh_port"]) if cfg.get("ssh_port") is not None else None,
                remote_socket=str(cfg.get("remote_socket", "/run/user/1000/steamos-mcp.sock")),
                local_socket_override=cfg.get("local_socket_override"),
                control_persist_seconds=int(cfg.get("control_persist_seconds", 300)),
                connect_timeout_seconds=float(cfg.get("connect_timeout_seconds", 10.0)),
                default_request_timeout_seconds=float(cfg.get("default_request_timeout_seconds", 30.0)),
                ssh_extra_args=tuple(cfg.get("ssh_extra_args", ())),
            )

    env_host = os.environ.get("STEAMOS_MCP_HOST", "").strip()
    resolved_default = (
        (default_target.strip() if default_target and default_target.strip() else None)
        or (env_host if env_host else None)
        or cfg_default
        or DEFAULT_HOST
    )
    if resolved_default not in targets:
        targets[resolved_default] = HostTargetConfig(
            name=resolved_default,
            ssh_host=resolved_default,
        )
    return targets, resolved_default


def load_targets(
    config_path: Path | None = None,
    default_target: str | None = None,
) -> dict[str, HostTargetConfig]:
    """Load default targets merged with optional hosts.toml / targets.json overrides."""
    targets, _ = load_config(config_path=config_path, default_target=default_target)
    return targets


def default_cache_dir() -> Path:
    base = Path(os.environ.get("STEAMOS_MCP_CACHE_DIR", "/tmp/steamos-mcp"))
    base.mkdir(parents=True, exist_ok=True)
    return base
