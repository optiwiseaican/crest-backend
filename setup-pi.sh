#!/usr/bin/env bash
# Installs (or updates) CREST on a Raspberry Pi: backend service, Flutter app, start at boot.
#
# Copy crest-backend, crest-frontend and this file into one folder on the Pi, then run,
# as your normal user (not with sudo):
#
#   bash setup-pi.sh
#
# It is safe to run again, e.g. after copying newer code. An existing database is kept,
# and copied to data-backups/ before the new backend starts.
set -euo pipefail

FLUTTER_VERSION=3.38.4
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND="$ROOT/crest-backend"
FRONTEND="$ROOT/crest-frontend"
# Kept apart from any other Flutter on this Pi, so that one is not changed.
FLUTTER_DIR="$ROOT/flutter-$FLUTTER_VERSION"
APP="$FRONTEND/build/linux/arm64/release/bundle/crest_ui"
LAUNCHER="$ROOT/start-crest.sh"
HEALTH_URL="http://127.0.0.1:8000/api/auth/setup-status"
SERVICE=crest-backend

step() { printf '\n==> %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }
trap 'printf "\nSetup stopped at line %s. Fix the error above and run it again.\n" "$LINENO" >&2' ERR

step "Checking this Raspberry Pi"
[ "$(id -u)" -ne 0 ] || fail "Run this as your normal user, without sudo."
[ "$(uname -s)" = Linux ] || fail "Run this on the Raspberry Pi, not on your computer."
[ "$(uname -m)" = aarch64 ] || fail "64-bit Raspberry Pi OS is needed (this is $(uname -m))."
[ -f "$BACKEND/run.py" ] || fail "crest-backend is missing from $ROOT."
[ -f "$FRONTEND/pubspec.yaml" ] || fail "crest-frontend is missing from $ROOT."
free_mb="$(df -Pm "$HOME" | awk 'NR==2 {print $4}')"
if [ ! -x "$APP" ] && [ "$free_mb" -lt 6000 ]; then
  fail "Only ${free_mb} MB free. About 6000 MB is needed for the first build."
fi
# Not "sudo -v": it asks for a password even where sudo needs none.
sudo true

step "Installing system packages"
sudo apt-get update
sudo apt-get install -y git curl unzip xz-utils zip build-essential python3-dev \
  python3-venv python3-lgpio python3-spidev i2c-tools clang cmake ninja-build \
  pkg-config libgtk-3-dev liblzma-dev

step "Turning on the sensor connections (I2C and SPI)"
sudo raspi-config nonint do_i2c 0
sudo raspi-config nonint do_spi 0
for group in i2c spi gpio dialout; do
  if getent group "$group" >/dev/null; then sudo usermod -aG "$group" "$USER"; fi
done

step "Installing the backend"
cd "$BACKEND"
# System packages are visible so the apt versions of lgpio and spidev are used.
[ -x .venv/bin/python ] || python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install -r requirements-pi.txt

if systemctl is-active --quiet "$SERVICE"; then sudo systemctl stop "$SERVICE"; fi
if [ -f data/app_database.db ]; then
  backup="$ROOT/data-backups/$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$ROOT/data-backups"
  chmod 700 "$ROOT/data-backups"
  cp -a data "$backup"
  echo "Existing data copied to $backup"
fi

# An older install ran start_services.sh from this service.
if systemctl is-enabled --quiet crest-app 2>/dev/null; then
  sudo systemctl disable --now crest-app
  echo "Old crest-app service turned off."
fi

if (exec 3<>/dev/tcp/127.0.0.1/8000) 2>/dev/null; then
  fail "Another program is using port 8000 (an older CREST backend?). Close it, then run this again."
fi

sudo tee "/etc/systemd/system/$SERVICE.service" >/dev/null <<EOF
[Unit]
Description=CREST backend
After=network.target

[Service]
User=$USER
WorkingDirectory=$BACKEND
ExecStart=$BACKEND/.venv/bin/python run.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE"
sudo systemctl restart "$SERVICE"

echo "Waiting for the backend to answer..."
ready=no
for _ in $(seq 1 60); do
  if curl -fs --max-time 2 "$HEALTH_URL" >/dev/null; then ready=yes; break; fi
  sleep 1
done
if [ "$ready" != yes ] || ! systemctl is-active --quiet "$SERVICE"; then
  sudo journalctl -u "$SERVICE" -n 40 --no-pager || true
  fail "The backend did not start. Its log is shown above."
fi
echo "Backend is running."

step "Installing Flutter $FLUTTER_VERSION"
if [ ! -x "$FLUTTER_DIR/bin/flutter" ]; then
  [ ! -e "$FLUTTER_DIR" ] || fail "$FLUTTER_DIR exists but is incomplete. Rename or remove it, then run this again."
  git clone --depth 1 -b "$FLUTTER_VERSION" https://github.com/flutter/flutter.git "$FLUTTER_DIR"
fi

step "Building the app (the first build can be slow)"
cd "$FRONTEND"
"$FLUTTER_DIR/bin/flutter" pub get
"$FLUTTER_DIR/bin/flutter" build linux --release
[ -x "$APP" ] || fail "The build finished but $APP is missing."

step "Setting the app to open at boot"
cat > "$LAUNCHER" <<EOF
#!/bin/sh
# Written by setup-pi.sh. Waits up to 60 s for the backend, then opens the app.
i=0
while [ \$i -lt 60 ] && ! curl -fs --max-time 2 "$HEALTH_URL" >/dev/null; do
  i=\$((i + 1))
  sleep 1
done
# Flutter cannot create an OpenGL context on the Pi's Wayland desktop (black window).
export GDK_BACKEND=x11
exec "$APP"
EOF
chmod +x "$LAUNCHER"
mkdir -p "$HOME/.config/autostart" "$HOME/.local/share/applications"
cat > "$HOME/.config/autostart/crest.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=CREST
Exec="$LAUNCHER"
Icon=$FRONTEND/assets/crest_logo.png
Categories=Science;
EOF
# An older install started itself with this file. Both would fight over port 8000.
old_autostart="$HOME/.config/autostart/start_services.desktop"
if [ -f "$old_autostart" ]; then
  mkdir -p "$HOME/.config/autostart-disabled"
  mv "$old_autostart" "$HOME/.config/autostart-disabled/"
  echo "Old CREST autostart moved to ~/.config/autostart-disabled/"
fi
cp "$HOME/.config/autostart/crest.desktop" "$HOME/.local/share/applications/crest.desktop"

step "Done"
echo "Restart the Pi to finish; CREST opens by itself:  sudo reboot"
