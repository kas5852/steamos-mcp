# Setup Guide

Supported handheld targets include SteamOS 3.5+ (Steam Deck LCD & OLED), Bazzite (ROG Ally, Legion Go) and Linux handhelds running Gamescope + InputPlumber (such as OneXPlayer 3 / Intel Panther Lake).

## 1. Handheld Prerequisites

### Enable SSH Key Auth

Ensure passwordless SSH works from your workstation (`BatchMode=yes` is used by the SSH tunnel).

```bash
ssh-copy-id deck@steamdeck.local
```

Add an alias in `~/.ssh/config` (default target alias is `steamos`).

```sshconfig
Host steamos
    HostName steamdeck.local
    User deck
```

### Enable Steam CEF Debugging (`127.0.0.1:8080`)

`steam_list_apps`, `steam_upsert_shortcut`, `steam_set_artwork`, `steam_launch` and `steam_stop` talk to Steam's `SharedJSContext` over localhost port `8080`. Create `.cef-enable-remote-debugging` on the handheld and restart Steam once.

```bash
ssh steamos 'touch ~/.steam/steam/.cef-enable-remote-debugging'
```

Decky Loader already enables this file automatically when installed.

### Install `steamos-agentd`

```bash
scp -r agent steamos:/tmp/steamos-mcp-agent
ssh steamos "bash /tmp/steamos-mcp-agent/install.sh && rm -rf /tmp/steamos-mcp-agent"
```

Set `STEAMOS_MCP_BG_CPUS` during install to pin `steamos-mcp-bg.slice` to specific efficiency or LP-E cores on hybrid CPUs.

```bash
ssh steamos "STEAMOS_MCP_BG_CPUS=10-13 bash /tmp/steamos-mcp-agent/install.sh"
```

## 2. Host Installation

Requires Python 3.11+ on macOS or Linux. Optional local OCR in `screen_capture(ocr=True)` uses `tesseract` if present on `PATH`.

```bash
git clone https://github.com/kas5852/steamos-mcp.git
cd steamos-mcp
python3 -m venv .venv
.venv/bin/pip install -e .
```

## 3. Multi-Host Configuration

For a single handheld, set `STEAMOS_MCP_HOST` (defaults to `"steamos"`). No config file is required if the name resolves via SSH.

For multiple handhelds, create `~/.config/steamos-mcp/hosts.toml`.

```toml
default_host = "steamdeck"

[hosts.steamdeck]
ssh_host = "steamdeck.local"
ssh_user = "deck"

[hosts.bazzite-ally]
ssh_host = "192.168.1.44"
ssh_user = "bazzite"

[hosts.panther-lake]
ssh_host = "handheld-xe.local"
ssh_user = "deck"
```

JSON overrides in `~/.config/steamos-mcp/targets.json` (or `--config <path>` / `STEAMOS_MCP_CONFIG`) are also supported.

## 4. MCP Client Registration

### Claude Code

```bash
claude mcp add steamos-mcp \
  -e STEAMOS_MCP_HOST=steamos \
  -- /path/to/steamos-mcp/.venv/bin/steamos-mcp
```

### Antigravity / Generic MCP JSON

```json
{
  "mcpServers": {
    "steamos-mcp": {
      "command": "/path/to/steamos-mcp/.venv/bin/steamos-mcp",
      "args": ["--host", "steamos"],
      "env": {
        "STEAMGRIDDB_API_KEY": "${STEAMGRIDDB_API_KEY}"
      }
    }
  }
}
```

`STEAMGRIDDB_API_KEY` is optional and only used when `steam_set_artwork` fetches artwork by `sgdb_query` or `sgdb_game_id` instead of local files or URLs.
