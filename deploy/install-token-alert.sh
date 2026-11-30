#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
VENV_DIR="${VENV_DIR:-$PROJECT_DIR/.venv}"
ENV_FILE="${ENV_FILE:-$PROJECT_DIR/deploy/.env}"
SERVICE_USER="${SERVICE_USER:-$(id -un)}"

sudo tee /etc/systemd/system/sorare-token-alert.service >/dev/null <<EOF
[Unit]
Description=Sorare - aviso Telegram de token caducado o a punto de caducar
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$SERVICE_USER
WorkingDirectory=$PROJECT_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$VENV_DIR/bin/python $PROJECT_DIR/src/token_expiry_alert.py
Nice=10
EOF

sudo tee /etc/systemd/system/sorare-token-alert.timer >/dev/null <<EOF
[Unit]
Description=Comprobar el token de Sorare cada hora

[Timer]
OnBootSec=3min
OnUnitActiveSec=1h
AccuracySec=1min
Persistent=true
Unit=sorare-token-alert.service

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now sorare-token-alert.timer
