#!/usr/bin/env bash
# Install appd as a systemd user service (starts on boot, restarts on failure).
# Usage: appd/install.sh ROOT            (the folder holding the projects, as the bot's)
#        appd/install.sh --print ROOT    only show the unit file
# APPD_MAX_CPUS / APPD_MAX_MEMORY, if set now, go into the unit (default 2 CPUs, 2g per app).
set -euo pipefail

PRINT=false
if [[ "${1:-}" == "--print" ]]; then PRINT=true; shift; fi
[[ $# -eq 1 && -d "$1" ]] || { echo "usage: $0 [--print] ROOT" >&2; exit 1; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(realpath "$1")"
UNIT="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/appd.service"
esc() { local s="${1//%/%%}"; printf '%s' "${s//\"/\\\"}"; }

content="[Unit]
Description=appd: deploys the projects' apps next to their agents
After=docker.service

[Service]
ExecStart=/usr/bin/python3 \"$(esc "$HERE")/appd.py\" \"$(esc "$ROOT")\"
Environment=\"PATH=$(esc "$PATH")\"
Environment=APPD_MAX_CPUS=${APPD_MAX_CPUS:-2}
Environment=APPD_MAX_MEMORY=${APPD_MAX_MEMORY:-2g}
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"
if $PRINT; then printf '%s' "$content"; exit 0; fi
mkdir -p "$(dirname "$UNIT")"
printf '%s' "$content" > "$UNIT"
systemctl --user daemon-reload
systemctl --user enable --now appd.service
systemctl --user restart appd.service
echo "appd installed: $UNIT (logs: journalctl --user -u appd)"
