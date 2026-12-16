#!/usr/bin/env bash
# One-time installer for an always-on Linux box (Oracle Cloud free VM, Raspberry Pi, old laptop).
# Run from inside the uber-radar folder:   bash install.sh
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"

command -v python3 >/dev/null || { sudo apt-get update -y && sudo apt-get install -y python3; }
python3 -c "import zoneinfo; zoneinfo.ZoneInfo('Europe/London')" 2>/dev/null \
  || { sudo apt-get install -y tzdata; }

read -rp  "Rail Data Marketplace consumer key: " RDM
read -rp  "ntfy topic name (the one you subscribed to in the app): " TOPIC
read -rp  "healthchecks.io ping URL (optional, press Enter to skip): " HC

sudo tee /etc/uber-radar.env >/dev/null <<EOF
RDM_API_KEY=$RDM
NTFY_TOPIC=$TOPIC
HEALTHCHECK_URL=$HC
MIN_FARE=30
MIN_GAP=40
EOF
sudo chmod 600 /etc/uber-radar.env

sudo tee /etc/systemd/system/uber-radar.service >/dev/null <<EOF
[Unit]
Description=Uber Rail Radar
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$DIR
EnvironmentFile=/etc/uber-radar.env
ExecStart=/usr/bin/python3 -u $DIR/monitor.py --loop
Restart=always
RestartSec=20

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now uber-radar
sleep 8
sudo systemctl --no-pager status uber-radar | head -n 12
echo
echo "Done. Live log:   journalctl -u uber-radar -f"
echo "Change settings:  sudo nano /etc/uber-radar.env  then  sudo systemctl restart uber-radar"
