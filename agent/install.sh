#!/usr/bin/env bash
set -euo pipefail

# Idempotent user-space installer for steamos-agentd on SteamOS / Bazzite.
# Installs strictly under ~/.local/share/steamos-mcp and ~/.config/systemd/user
# so it survives immutable A/B OS updates with zero sudo, pacman, or pip changes.

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${HOME}/.local/share/steamos-mcp"
STATE_DIR="${HOME}/.local/state/steamos-mcp"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
SOCK_PATH="${RUNTIME_DIR}/steamos-mcp.sock"

echo "[steamos-agentd] Installing into ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}" "${STATE_DIR}/backups/shortcuts" "${STATE_DIR}/save-vault" "${STATE_DIR}/benchmarks" "${SYSTEMD_USER_DIR}"

install -m 0755 "${SCRIPT_DIR}/steamos_agentd.py" "${INSTALL_DIR}/steamos_agentd.py"
install -m 0644 "${SCRIPT_DIR}/systemd/steamos-mcp-bg.slice" "${SYSTEMD_USER_DIR}/steamos-mcp-bg.slice"
install -m 0644 "${SCRIPT_DIR}/systemd/steamos-agentd.service" "${SYSTEMD_USER_DIR}/steamos-agentd.service"

if [[ -n "${STEAMOS_MCP_BG_CPUS:-}" ]]; then
    mkdir -p "${SYSTEMD_USER_DIR}/steamos-mcp-bg.slice.d"
    cat > "${SYSTEMD_USER_DIR}/steamos-mcp-bg.slice.d/10-cpus.conf" <<EOF
[Slice]
AllowedCPUs=${STEAMOS_MCP_BG_CPUS}
EOF
fi

echo "[steamos-agentd] Verifying Python 3.11+ stdlib compatibility..."
/usr/bin/python3 -c "import sys; assert sys.version_info >= (3, 11), sys.version"
/usr/bin/python3 -m py_compile "${INSTALL_DIR}/steamos_agentd.py"

echo "[steamos-agentd] Reloading systemd --user and starting services..."
systemctl --user daemon-reload
systemctl --user start steamos-mcp-bg.slice
systemctl --user enable steamos-agentd.service
systemctl --user restart steamos-agentd.service

echo "[steamos-agentd] Waiting for Unix RPC socket ${SOCK_PATH}..."
for _ in $(seq 1 30); do
    if [[ -S "${SOCK_PATH}" ]] && systemctl --user is-active --quiet steamos-agentd.service; then
        break
    fi
    sleep 0.2
done

if [[ ! -S "${SOCK_PATH}" ]]; then
    echo "[steamos-agentd] ERROR: socket ${SOCK_PATH} did not appear" >&2
    systemctl --user status steamos-agentd.service --no-pager || true
    exit 1
fi

echo "[steamos-agentd] Installed and active:"
systemctl --user is-active steamos-mcp-bg.slice steamos-agentd.service
ls -la "${SOCK_PATH}"
