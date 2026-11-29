#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-/root/project_git}"
DEMO_ROOT="${DEMO_ROOT:-/var/lib/testrun-demo}"
PRODUCTION_DATABASE_PATH="${PRODUCTION_DATABASE_PATH:-$APP_DIR/instance/test_runner.db}"
ENV_FILE="/etc/testrun-demo.env"
UNIT_DIR="$APP_DIR/deploy/systemd"

if [[ $EUID -ne 0 ]]; then
  echo "Run this script as root." >&2
  exit 1
fi
if [[ ! -x "$APP_DIR/venv/bin/gunicorn" || ! -x "$APP_DIR/venv/bin/python" ]]; then
  echo "Application virtual environment not found under $APP_DIR/venv." >&2
  exit 1
fi
if [[ ! -f "$PRODUCTION_DATABASE_PATH" ]]; then
  echo "Production database not found; refusing to guess its location." >&2
  exit 1
fi
if [[ -e "$ENV_FILE" ]]; then
  echo "$ENV_FILE already exists. Refusing to overwrite existing demo secrets/configuration." >&2
  exit 1
fi
for unit in testrun-demo.service testrun-demo-cleanup.service testrun-demo-cleanup.timer; do
  if [[ -e "/etc/systemd/system/$unit" ]]; then
    echo "/etc/systemd/system/$unit already exists. Inspect it before continuing." >&2
    exit 1
  fi
done
for unit in testrun-demo.service testrun-demo-cleanup.service testrun-demo-cleanup.timer; do
  if [[ ! -f "$UNIT_DIR/$unit" ]]; then
    echo "Missing deployment unit: $UNIT_DIR/$unit" >&2
    exit 1
  fi
done

DEMO_INSTANCE_PATH="$DEMO_ROOT/instance"
DEMO_DATABASE_URL="sqlite:////$DEMO_ROOT/test_runner.db"
DEMO_UPLOAD_DIR="$DEMO_INSTANCE_PATH/step-screenshots"

install -d -o root -g root -m 700 "$DEMO_ROOT" "$DEMO_INSTANCE_PATH" "$DEMO_UPLOAD_DIR"
SECRET_KEY="$(openssl rand -hex 48)"

umask 077
cat > "$ENV_FILE" <<EOF
DEMO_MODE=1
DEMO_DATABASE_URL=$DEMO_DATABASE_URL
DEMO_INSTANCE_PATH=$DEMO_INSTANCE_PATH
DEMO_UPLOAD_DIR=$DEMO_UPLOAD_DIR
PRODUCTION_DATABASE_PATH=$PRODUCTION_DATABASE_PATH
DEMO_TRUSTED_PROXY_COUNT=1
SECRET_KEY=$SECRET_KEY
EOF
chmod 600 "$ENV_FILE"

install -o root -g root -m 644 "$UNIT_DIR/testrun-demo.service" /etc/systemd/system/testrun-demo.service
install -o root -g root -m 644 "$UNIT_DIR/testrun-demo-cleanup.service" /etc/systemd/system/testrun-demo-cleanup.service
install -o root -g root -m 644 "$UNIT_DIR/testrun-demo-cleanup.timer" /etc/systemd/system/testrun-demo-cleanup.timer

systemctl daemon-reload
systemctl enable --now testrun-demo.service
systemctl enable --now testrun-demo-cleanup.timer

echo
echo "Demo service setup completed."
echo "Demo listens only on 127.0.0.1:8001 and is not publicly exposed."
echo "Demo data: $DEMO_ROOT"
echo "Secrets are stored in $ENV_FILE (permissions 600); do not print or share it."
echo "Next: verify with an SSH tunnel, then configure HTTPS reverse proxy and PUBLIC_DEMO_URL."
