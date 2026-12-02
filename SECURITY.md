# Security Policy

## Trust Boundary & Transport

- `steamos-agentd` never opens a TCP listener. It binds a local Unix domain socket (`/run/user/1000/steamos-mcp.sock`) with `0600` permissions owned by the desktop user.
- Remote access from the host MCP server traverses OpenSSH (`BatchMode=yes`, `ControlMaster=auto`) using Unix domain socket forwarding. Host and user arguments are validated to reject leading dashes, newlines and NUL characters (preventing SSH option injection).
- Steam CEF DevTools calls connect strictly to `127.0.0.1:8080` inside the handheld's loopback interface.

## Zero-Sudo & Read-Only Mode

- Neither installation nor runtime execution invokes `sudo`, `pkexec` or root services.
- Setting `Environment=STEAMOS_MCP_MODE=read_only` in `~/.config/systemd/user/steamos-agentd.service` blocks all mutating RPC methods (`gamepad_*` inputs, `steam_upsert_shortcut`, `steam_set_artwork`, `steam_launch`, `steam_stop`, `bg_run`, `save_backup`, `save_swap` and power writes) while keeping telemetry and screen capture available.

## Human Session & Data Safety

- Mutating game actions refuse to attach to or stop a foreground game launched outside an active `interactive_game` lease unless `attach_to_live_game=true` or `force_stop_user_game=true` is explicitly supplied.
- `steam_upsert_shortcut` and `steam_set_artwork` (when mutating icons or `CompatToolMapping`) create timestamped, SHA-256-verified backups of `shortcuts.vdf` and `config.vdf` under `~/.local/state/steamos-mcp/backups/` before calling Steam CEF APIs.
- `save_swap` rejects symlinks, hardlinks, special tar entries, path traversal (`..`), protected system/home directories and nested 16-hex Title-ID directory mistakes. It always writes a SHA-256 archive backup before modifying the target directory.

## Reporting Issues

Open a GitHub Security Advisory on this repository for vulnerability reports rather than filing a public issue with exploit details.
