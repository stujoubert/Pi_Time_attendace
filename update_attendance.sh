#!/usr/bin/env bash
#
# update_attendance.sh — update an existing Attendance Pi to the latest bundle.
#
# SAFE TO RE-RUN. It only updates code + Python dependencies and runs the app's
# own database migrations. It does NOT touch your data or server config:
#   preserved -> .env (SECRET_KEY, COOKIE_SECURE, timezone), the database,
#                faces, company logos/uploads, the venv, nginx and the firewall.
# A timestamped database backup is taken before anything changes.
#
# Usage (pick one):
#   sudo ./update_attendance.sh /path/to/attendance_github.zip   # use a local zip (recommended)
#   sudo ./update_attendance.sh                                   # pull the zip from the GitHub repo
#
set -euo pipefail

APP_DIR=/opt/attendance
DATA_DIR=/var/lib/attendance
BACKUP_DIR="$DATA_DIR/backups"
APP_USER=attendance
SERVICE=attendance
REPO="stujoubert/Pi_Time_attendace"
DB="$DATA_DIR/attendance.db"

say(){ printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn(){ printf '\033[1;33m[!]\033[0m %s\n' "$*"; }

[ "$(id -u)" -eq 0 ] || { echo "Please run with sudo."; exit 1; }
command -v rsync >/dev/null || { echo "rsync is required: sudo apt-get install -y rsync"; exit 1; }
command -v unzip >/dev/null || { echo "unzip is required: sudo apt-get install -y unzip"; exit 1; }
[ -d "$APP_DIR" ] || { echo "$APP_DIR not found — is this the right machine?"; exit 1; }

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT

# 1) Obtain the bundle --------------------------------------------------------
ZIP="${1:-}"
if [ -n "$ZIP" ]; then
    [ -f "$ZIP" ] || { echo "Zip not found: $ZIP"; exit 1; }
    cp "$ZIP" "$WORK/a.zip"
    say "Using local bundle: $ZIP"
else
    say "Downloading latest bundle from $REPO ..."
    curl -fsSL -H "Accept: application/vnd.github.v3.raw" \
        "https://api.github.com/repos/$REPO/contents/attendance_github.zip" -o "$WORK/a.zip"
fi
unzip -q "$WORK/a.zip" -d "$WORK/src"
SRC="$WORK/src/attendance"
[ -d "$SRC" ] || { echo "Unexpected bundle layout (no attendance/ folder inside the zip)."; exit 1; }
[ -f "$SRC/server.py" ] || { echo "Bundle looks incomplete (no server.py)."; exit 1; }

# 2) Stop the service for a clean migration ----------------------------------
say "Stopping $SERVICE ..."
systemctl stop "$SERVICE" || true

# 3) Back up the database -----------------------------------------------------
if [ -f "$DB" ]; then
    mkdir -p "$BACKUP_DIR"
    TS="$(date +%Y%m%d-%H%M%S)"
    cp "$DB" "$BACKUP_DIR/attendance-preupdate-$TS.db"
    say "Database backed up to $BACKUP_DIR/attendance-preupdate-$TS.db"
fi

# 4) Sync code (same excludes as the installer; no --delete => data preserved)
say "Updating application files ..."
rsync -a --checksum \
    --exclude='.env' --exclude='__pycache__/' --exclude='*.pyc' \
    --exclude='venv/' --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' \
    --exclude='.git/' --exclude='static/uploads/' \
    "$SRC/" "$APP_DIR/"

# 5) Make sure SECRET_KEY exists (newer code requires it in prod) -------------
if ! grep -q '^SECRET_KEY=' "$APP_DIR/.env" 2>/dev/null; then
    echo "SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))')" >> "$APP_DIR/.env"
    warn "No SECRET_KEY was set — added one (this logs everyone out once)."
fi

# 6) Python dependencies (installs reportlab for the signed consent PDF) ------
say "Updating Python dependencies ..."
"$APP_DIR/venv/bin/pip" install -q --upgrade pip || true
if ! "$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"; then
    warn "Dependency install failed (offline?). The app still runs; the consent PDF"
    warn "receipt stays disabled until 'sudo $APP_DIR/venv/bin/pip install reportlab' succeeds."
fi

# 7) Permissions (match the installer) ---------------------------------------
chown -R root:"$APP_USER" "$APP_DIR"
chmod -R 750 "$APP_DIR"
chmod 640 "$APP_DIR/.env" 2>/dev/null || true

# 8) Start — the app runs its own schema migrations on boot ------------------
say "Starting $SERVICE ..."
systemctl start "$SERVICE"
sleep 2
if systemctl is-active --quiet "$SERVICE"; then
    say "✅ $SERVICE is running. Update complete."
    echo "   New tables/columns (consents, employee docs, schedules, etc.) are migrated automatically."
else
    warn "❌ $SERVICE did not start. Check logs:  journalctl -u $SERVICE -n 60 --no-pager"
    exit 1
fi
