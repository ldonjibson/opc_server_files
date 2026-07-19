#!/usr/bin/env bash
#
# setup.sh — one-time setup for the webhook receiver + scheduled processor.
#
# What it does:
#   1. Creates a Python virtualenv in this directory and installs deps.
#   2. Generates a random WEBHOOK_SECRET (if one doesn't already exist) and
#      writes it to .env (chmod 600).
#   3. Installs two systemd services so both processes run as daemons,
#      start on boot, and restart automatically if they crash:
#        - webhook-server.service   (gunicorn serving webhook_server:app)
#        - payload-processor.service (processor.py --interval ...)
#   4. Enables and starts both services.
#
# Usage:
#   chmod +x setup.sh
#   ./setup.sh                       # port 8000, process every 30 min
#   WEBHOOK_PORT=9000 ./setup.sh     # custom port
#   PROCESSOR_INTERVAL=3600 ./setup.sh   # process every hour instead
#
# Requires: python3, sudo privileges (for systemd unit installation).
# Re-running is safe: it won't overwrite an existing .env, and will just
# reinstall/restart the services with current settings.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$SCRIPT_DIR"
VENV_DIR="$APP_DIR/venv"
DB_PATH="$APP_DIR/webhook_data.db"
ENV_FILE="$APP_DIR/.env"

WEBHOOK_PORT="${WEBHOOK_PORT:-8000}"
PROCESSOR_INTERVAL="${PROCESSOR_INTERVAL:-1800}"   # seconds; 1800 = 30 min
GUNICORN_WORKERS="${GUNICORN_WORKERS:-2}"
SERVICE_USER="${SUDO_USER:-$(whoami)}"

WEBHOOK_SERVICE_FILE=/etc/systemd/system/webhook-server.service
PROCESSOR_SERVICE_FILE=/etc/systemd/system/payload-processor.service

echo "== Webhook + Processor setup =="
echo "App dir:          $APP_DIR"
echo "Port:              $WEBHOOK_PORT"
echo "Process interval:  ${PROCESSOR_INTERVAL}s"
echo "Service user:      $SERVICE_USER"
echo

command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 is required." >&2; exit 1; }
command -v sudo >/dev/null 2>&1 || { echo "ERROR: sudo is required to install systemd services." >&2; exit 1; }

# --- 1. Virtualenv + dependencies -------------------------------------------
if [ ! -d "$VENV_DIR" ]; then
  echo "-> Creating virtualenv at $VENV_DIR"
  python3 -m venv "$VENV_DIR"
fi

echo "-> Installing dependencies"
"$VENV_DIR/bin/pip" install --upgrade pip -q
"$VENV_DIR/bin/pip" install -q -r "$APP_DIR/requirements.txt"

# --- 2. Secret + env file ----------------------------------------------------
if [ ! -f "$ENV_FILE" ]; then
  echo "-> Generating WEBHOOK_SECRET"
  SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  cat > "$ENV_FILE" <<EOF
WEBHOOK_SECRET=$SECRET
WEBHOOK_DB_PATH=$DB_PATH
EOF
  chmod 600 "$ENV_FILE"
  echo "   Wrote $ENV_FILE (keep this secret; it authorizes incoming webhook calls)"
else
  echo "-> $ENV_FILE already exists, leaving it untouched"
fi

# --- 3. systemd service: webhook receiver -----------------------------------
echo "-> Installing $WEBHOOK_SERVICE_FILE"
sudo tee "$WEBHOOK_SERVICE_FILE" > /dev/null <<EOF
[Unit]
Description=Webhook receiver (saves incoming payloads to SQLite)
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$VENV_DIR/bin/gunicorn -w $GUNICORN_WORKERS -b 0.0.0.0:$WEBHOOK_PORT webhook_server:app
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

# --- 4. systemd service: scheduled processor --------------------------------
echo "-> Installing $PROCESSOR_SERVICE_FILE"
sudo tee "$PROCESSOR_SERVICE_FILE" > /dev/null <<EOF
[Unit]
Description=Scheduled processor for stored webhook payloads
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$VENV_DIR/bin/python $APP_DIR/processor.py --db $DB_PATH --interval $PROCESSOR_INTERVAL
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

# --- 5. Enable + start --------------------------------------------------------
echo "-> Reloading systemd and starting services"
sudo systemctl daemon-reload
sudo systemctl enable --now webhook-server.service
sudo systemctl enable --now payload-processor.service

echo
echo "== Done =="
echo "Webhook endpoint:   http://<this-host>:$WEBHOOK_PORT/webhook   (POST, needs X-Webhook-Secret or HMAC header)"
echo "Health check:       http://<this-host>:$WEBHOOK_PORT/health"
echo "Local-only fetch:   http://127.0.0.1:$WEBHOOK_PORT/payloads    (only reachable from this machine)"
echo
echo "Check status:  sudo systemctl status webhook-server payload-processor"
echo "Tail logs:     journalctl -u webhook-server -f"
echo "               journalctl -u payload-processor -f"
echo "Stop:          sudo systemctl stop webhook-server payload-processor"
echo "Secret file:   $ENV_FILE (used as the X-Webhook-Secret value for senders)"
