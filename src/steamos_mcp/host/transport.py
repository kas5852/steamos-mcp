"""Persistent SSH ControlMaster Unix-socket RPC transport for steamos-mcp."""

from __future__ import annotations

import socket
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from steamos_mcp.config import HostTargetConfig, default_host, load_config
from steamos_mcp.protocol import RpcClientError, read_frame, write_frame


class SshUnixTunnelTransport:
    """Manages a persistent SSH ControlMaster Unix-socket tunnel + JSON-RPC connection."""

    def __init__(
        self,
        config: HostTargetConfig,
        *,
        tunnel_dir: Path | None = None,
        max_reconnect_attempts: int = 2,
    ) -> None:
        self.config = config
        self.max_reconnect_attempts = max(1, max_reconnect_attempts)
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._owns_tunnel_dir = tunnel_dir is None
        self._tunnel_dir = tunnel_dir or Path(tempfile.mkdtemp(prefix=f"smcp-{config.name}-", dir="/tmp"))
        self._tunnel_dir.mkdir(parents=True, exist_ok=True)
        self._control_path = self._tunnel_dir / "cm.sock"
        self._local_forward_sock = self._tunnel_dir / "agent.sock"
        self._tunnel_proc: subprocess.Popen[bytes] | None = None
        self._next_id = 1

    @property
    def active_socket_path(self) -> Path:
        if self.config.local_socket_override:
            return Path(self.config.local_socket_override)
        return self._local_forward_sock

    def build_ssh_command(self) -> list[str]:
        """Build the SSH ControlMaster + Unix socket forward command."""
        cmd = [
            "ssh",
            "-N",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "StreamLocalBindUnlink=yes",
            "-o",
            f"ConnectTimeout={int(max(1, self.config.connect_timeout_seconds))}",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={self._control_path}",
            "-o",
            f"ControlPersist={self.config.control_persist_seconds}",
            "-L",
            f"{self._local_forward_sock}:{self.config.remote_socket}",
        ]
        if self.config.ssh_port is not None:
            cmd.extend(["-p", str(self.config.ssh_port)])
        cmd.extend(self.config.ssh_extra_args)
        cmd.extend(["--", self.config.ssh_destination()])
        return cmd

    def _check_master_alive_locked(self) -> bool:
        if not self._control_path.exists() or not self._local_forward_sock.exists():
            return False
        if self._tunnel_proc is not None and self._tunnel_proc.poll() is None:
            return True
        try:
            proc = subprocess.run(
                [
                    "ssh",
                    "-O",
                    "check",
                    "-S",
                    str(self._control_path),
                    "--",
                    self.config.ssh_destination(),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _ensure_tunnel_locked(self) -> None:
        if self.config.local_socket_override:
            return
        if self._check_master_alive_locked():
            return
        self._stop_tunnel_locked()
        for sock_file in (self._local_forward_sock, self._control_path):
            if sock_file.exists():
                try:
                    sock_file.unlink()
                except OSError:
                    pass

        cmd = self.build_ssh_command()
        self._tunnel_proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + self.config.connect_timeout_seconds
        while time.monotonic() < deadline:
            rc = self._tunnel_proc.poll()
            if rc is not None:
                if rc == 0 and self._local_forward_sock.exists():
                    if self._tunnel_proc.stderr:
                        try:
                            self._tunnel_proc.stderr.close()
                        except OSError:
                            pass
                    self._tunnel_proc = None
                    return
                err = (
                    self._tunnel_proc.stderr.read().decode("utf-8", errors="replace").strip()
                    if self._tunnel_proc.stderr
                    else ""
                )
                self._tunnel_proc = None
                raise RpcClientError(
                    "ERR_SSH_TUNNEL_FAILED",
                    f"SSH tunnel to {self.config.name} exited ({rc}): {err}",
                )
            if self._local_forward_sock.exists():
                if self._tunnel_proc.stderr:
                    try:
                        self._tunnel_proc.stderr.close()
                    except OSError:
                        pass
                return
            time.sleep(0.05)

        self._stop_tunnel_locked()
        raise RpcClientError(
            "ERR_SSH_TUNNEL_TIMEOUT",
            f"Timed out waiting for SSH Unix socket forward to {self.config.name} ({self.config.remote_socket})",
        )

    def _stop_tunnel_locked(self) -> None:
        if self._control_path.exists():
            try:
                subprocess.run(
                    [
                        "ssh",
                        "-O",
                        "exit",
                        "-S",
                        str(self._control_path),
                        "--",
                        self.config.ssh_destination(),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        if self._tunnel_proc is not None:
            try:
                self._tunnel_proc.terminate()
                self._tunnel_proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._tunnel_proc.kill()
                except Exception:
                    pass
            if self._tunnel_proc.stderr:
                try:
                    self._tunnel_proc.stderr.close()
                except OSError:
                    pass
            self._tunnel_proc = None

    def _close_sock_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _connect_locked(self, timeout: float) -> socket.socket:
        if self._sock is not None:
            self._sock.settimeout(timeout)
            return self._sock
        self._ensure_tunnel_locked()
        sock_path = self.active_socket_path
        if not sock_path.exists():
            raise RpcClientError(
                "ERR_SOCKET_MISSING",
                f"Agent Unix socket does not exist: {sock_path}",
            )
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(str(sock_path))
        except OSError as exc:
            s.close()
            raise RpcClientError(
                "ERR_SOCKET_CONNECT",
                f"Failed to connect to {sock_path}: {exc}",
            ) from exc
        self._sock = s
        return s

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        req_timeout = float(timeout if timeout is not None else self.config.default_request_timeout_seconds)
        with self._lock:
            last_exc: Exception | None = None
            for attempt in range(self.max_reconnect_attempts):
                req_id = f"rpc_{self._next_id}_{uuid.uuid4().hex[:6]}"
                self._next_id += 1
                try:
                    sock = self._connect_locked(req_timeout)
                    write_frame(
                        sock,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "method": method,
                            "params": params or {},
                        },
                    )
                    resp = read_frame(sock)
                except TimeoutError as exc:
                    self._close_sock_locked()
                    raise RpcClientError(
                        "ERR_RPC_TIMEOUT",
                        f"RPC '{method}' on target '{self.config.name}' timed out after {req_timeout}s",
                    ) from exc
                except RpcClientError as exc:
                    if exc.code not in ("ERR_SOCKET_CONNECT", "ERR_SOCKET_MISSING", "ERR_SSH_TUNNEL_FAILED"):
                        raise
                    last_exc = exc
                    self._close_sock_locked()
                    if not self.config.local_socket_override:
                        self._stop_tunnel_locked()
                    if attempt + 1 < self.max_reconnect_attempts:
                        continue
                    raise
                except (EOFError, OSError, ValueError) as exc:
                    last_exc = exc
                    self._close_sock_locked()
                    if not self.config.local_socket_override:
                        self._stop_tunnel_locked()
                    if attempt + 1 < self.max_reconnect_attempts:
                        continue
                    raise RpcClientError(
                        "ERR_TRANSPORT",
                        f"RPC '{method}' on target '{self.config.name}' failed after {self.max_reconnect_attempts} attempts: {exc}",
                    ) from exc

                if resp.get("id") != req_id:
                    self._close_sock_locked()
                    raise RpcClientError(
                        "ERR_RPC_MISMATCH",
                        f"RPC response id mismatch: expected {req_id}, got {resp.get('id')}",
                    )
                if "error" in resp and resp["error"] is not None:
                    err = resp["error"]
                    raise RpcClientError(
                        str(err.get("code", "ERR_REMOTE")),
                        str(err.get("message", "Unknown remote error")),
                        err.get("data") if isinstance(err.get("data"), dict) else {},
                    )
                result = resp.get("result")
                if not isinstance(result, dict):
                    return {"value": result, "timestamp_cst": resp.get("timestamp_cst")}
                return {**result, "_timestamp_cst": resp.get("timestamp_cst")}

            raise RpcClientError("ERR_TRANSPORT", f"Unexpected transport failure: {last_exc}")

    def close(self) -> None:
        with self._lock:
            self._close_sock_locked()
            self._stop_tunnel_locked()
            for p in (self._local_forward_sock, self._control_path):
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
            if self._owns_tunnel_dir:
                try:
                    self._tunnel_dir.rmdir()
                except OSError:
                    pass


class TransportPool:
    """Multi-target pool mapping host aliases (e.g. 'steamos', 'steamdeck') to persistent transports."""

    def __init__(
        self,
        targets: dict[str, HostTargetConfig] | None = None,
        *,
        default_target: str | None = None,
    ) -> None:
        if targets is None:
            loaded_targets, resolved_default = load_config(default_target=default_target)
            self._targets = loaded_targets
            self.default_target = resolved_default
        else:
            self._targets = dict(targets)
            cand = default_target or default_host()
            if cand in self._targets or not self._targets:
                self.default_target = cand
            else:
                self.default_target = next(iter(self._targets))
        self._lock = threading.Lock()
        self._transports: dict[str, SshUnixTunnelTransport] = {}

    def register_target(self, cfg: HostTargetConfig) -> None:
        with self._lock:
            old = self._transports.pop(cfg.name, None)
            if old is not None:
                old.close()
            self._targets[cfg.name] = cfg

    def list_targets(self) -> list[str]:
        with self._lock:
            return sorted(self._targets.keys())

    def get(self, target: str | None = None) -> SshUnixTunnelTransport:
        resolved = target or self.default_target
        with self._lock:
            if resolved not in self._targets:
                raise RpcClientError(
                    "ERR_UNKNOWN_TARGET",
                    f"Unknown target '{resolved}'. Configured targets: {sorted(self._targets.keys())}",
                )
            tr = self._transports.get(resolved)
            if tr is None:
                tr = SshUnixTunnelTransport(self._targets[resolved])
                self._transports[resolved] = tr
            return tr

    def call(
        self,
        target: str | None,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self.get(target).call(method, params, timeout=timeout)

    def close_all(self) -> None:
        with self._lock:
            for tr in self._transports.values():
                tr.close()
            self._transports.clear()
