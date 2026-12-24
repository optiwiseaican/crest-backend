#!/usr/bin/env bash
# Updates CREST on a Raspberry Pi to the newest version on GitHub. Run as your normal user:
#
#   bash <(curl -fsSL https://raw.githubusercontent.com/optiwiseaican/crest-backend/main/update-pi.sh)
#
# It finds the installed copy, downloads the new one next to it, moves the data and
# settings across, then runs setup-pi.sh. The old folders are kept as *.old-<time>.
set -euo pipefail

GITHUB="${CREST_GITHUB:-https://github.com/optiwiseaican}"
STAMP="$(date +%Y%m%d-%H%M%S)"
SWAPPED=no

fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }
finish() {
  code=$?
  [ -z "${NEW:-}" ] || rm -rf "$NEW"
  if [ "$code" -ne 0 ] && [ "$SWAPPED" = yes ]; then
    printf '\nThe update did not finish. Your data is safe in:\n  %s\n' "$BACKEND.old-$STAMP" >&2
    printf 'Fix the error above, then run:  bash %s/setup-pi.sh\n' "$ROOT" >&2
  fi
}
trap finish EXIT

[ "$(id -u)" -ne 0 ] || fail "Run this as your normal user, without sudo."
command -v git >/dev/null || fail "git is missing. Run: sudo apt-get install -y git"

# The running backend shows which copy is in use. Otherwise look at the boot
# service, then for a single copy in the home folder.
is_backend() { [ -n "$1" ] && [ -f "$1/run.py" ] && [ -d "$1/app" ]; }
BACKEND=""
PIDS="$(ss -ltnpH 'sport = :8000' 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u || true)"
for pid in $PIDS; do
  dir="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
  if is_backend "$dir"; then BACKEND="$dir"; break; fi
done
if [ -z "$BACKEND" ]; then
  dir="$(systemctl show -p WorkingDirectory --value crest-backend 2>/dev/null || true)"
  if is_backend "$dir"; then BACKEND="$dir"; fi
fi
if [ -z "$BACKEND" ]; then
  found="$(find "$HOME" -maxdepth 5 -type f -path '*/crest-backend/run.py' 2>/dev/null || true)"
  [ -n "$found" ] || fail "No installed CREST was found in $HOME."
  [ "$(printf '%s\n' "$found" | wc -l)" -eq 1 ] || fail "More than one CREST copy was found, and none is running:
$found"
  BACKEND="$(dirname "$found")"
fi
[ "$(basename "$BACKEND")" = crest-backend ] || fail "CREST runs from $BACKEND, which is not named crest-backend."
ROOT="$(dirname "$BACKEND")"
FRONTEND="$ROOT/crest-frontend"
echo "Installed copy: $BACKEND"
[ -f "$BACKEND/data/app_database.db" ] || fail "No database in $BACKEND/data. Nothing was changed."

free_mb="$(df -Pm "$ROOT" | awk 'NR==2 {print $4}')"
[ "$free_mb" -ge 6000 ] || fail "Only ${free_mb} MB free. About 6000 MB is needed. Nothing was changed."

echo "Downloading the new version..."
NEW="$(mktemp -d "$ROOT/.crest-new.XXXXXX")"
git clone -q --depth 1 -b main "$GITHUB/crest-backend.git" "$NEW/crest-backend"
git clone -q --depth 1 -b main "$GITHUB/crest-frontend.git" "$NEW/crest-frontend"
[ -f "$NEW/crest-backend/setup-pi.sh" ] || fail "The download has no setup-pi.sh. Nothing was changed."

echo "Stopping CREST..."
# Not "sudo -v": it asks for a password even where sudo needs none.
sudo true
for service in crest-backend crest-app; do
  if systemctl is-active --quiet "$service"; then sudo systemctl stop "$service"; fi
done
for pid in $PIDS; do
  if [ "$(readlink "/proc/$pid/cwd" 2>/dev/null || true)" = "$BACKEND" ]; then kill "$pid" 2>/dev/null || true; fi
done
sleep "${CREST_STOP_WAIT:-3}"

# Copied, not moved, so the old folder stays complete.
rm -rf "$NEW/crest-backend/data"
cp -a "$BACKEND/data" "$NEW/crest-backend/data"
if [ -f "$BACKEND/.env" ]; then cp -a "$BACKEND/.env" "$NEW/crest-backend/.env"; fi
cmp -s "$BACKEND/data/app_database.db" "$NEW/crest-backend/data/app_database.db" \
  || fail "The database copy does not match. Nothing was changed; restart the Pi to open CREST again."

SWAPPED=yes
mv "$BACKEND" "$BACKEND.old-$STAMP"
mv "$NEW/crest-backend" "$BACKEND"
if [ -e "$FRONTEND" ]; then mv "$FRONTEND" "$FRONTEND.old-$STAMP"; fi
mv "$NEW/crest-frontend" "$FRONTEND"
cp "$BACKEND/setup-pi.sh" "$ROOT/setup-pi.sh"
echo "Old version kept in $BACKEND.old-$STAMP"

bash "$ROOT/setup-pi.sh"
