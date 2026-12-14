"""
Offsite database backup.

Makes a consistent gzipped SQLite snapshot and uploads it to an rclone remote
the admin selects in the app, then prunes remote copies older than the retention
window. rclone is configured once on the Pi (any provider: Google Drive, Dropbox,
S3/Backblaze, a QNAP, …); the app only selects which configured remote to use.

Shared by the app ("Run now") and the nightly systemd timer
(`python -m services.backup_job`).
"""
import os
import re
import gzip
import shutil
import sqlite3
import tempfile
import subprocess
from datetime import datetime

from db import get_conn, get_setting, set_setting

RCLONE_CONFIG = os.getenv("RCLONE_CONFIG", "/var/lib/attendance/rclone.conf")
RCLONE_BIN = os.getenv("RCLONE_BIN", "rclone")

_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# Credential-based providers that can be configured entirely from the web form
# (no OAuth). Each maps form field -> rclone config key. Fields ending in a
# password are obscured by rclone via --obscure.
PROVIDERS = {
    "b2":     {"type": "b2",     "fields": [("account", "Account ID"), ("key", "Application Key")]},
    "s3":     {"type": "s3",     "fields": [("access_key_id", "Access Key ID"), ("secret_access_key", "Secret Access Key"), ("endpoint", "Endpoint URL"), ("region", "Region")], "fixed": {"provider": "Other"}},
    "webdav": {"type": "webdav", "fields": [("url", "WebDAV URL"), ("user", "Username"), ("pass", "Password")], "fixed": {"vendor": "other"}},
    "sftp":   {"type": "sftp",   "fields": [("host", "Host"), ("user", "Username"), ("pass", "Password")]},
}


def rclone_available():
    try:
        subprocess.run([RCLONE_BIN, "version"], capture_output=True, timeout=10)
        return True
    except (FileNotFoundError, subprocess.SubprocessError):
        return False


def create_remote(name, provider, params):
    """Write an rclone remote from form values. Returns (ok, message)."""
    if not _NAME_RE.match(name or ""):
        return False, "Name must be letters, numbers, _ or - (max 32)."
    spec = PROVIDERS.get(provider)
    if not spec:
        return False, "Unknown provider."
    args = [RCLONE_BIN, "--config", RCLONE_CONFIG, "config", "create", name, spec["type"]]
    for k, v in spec.get("fixed", {}).items():
        args += [k, v]
    for key, _label in spec["fields"]:
        v = (params.get(key) or "").strip()
        if v:
            args += [key, v]
    args.append("--obscure")
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        return False, "rclone is not installed on the server."
    except subprocess.SubprocessError as e:
        return False, f"rclone error: {e}"
    if r.returncode != 0:
        return False, (r.stderr or "rclone config failed").strip()[:300]
    try:
        os.chmod(RCLONE_CONFIG, 0o600)
    except OSError:
        pass
    return True, f"Destination '{name}:' saved."


def delete_remote(name):
    if not _NAME_RE.match(name or ""):
        return False, "Invalid name."
    try:
        r = subprocess.run([RCLONE_BIN, "--config", RCLONE_CONFIG, "config", "delete", name],
                           capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, subprocess.SubprocessError) as e:
        return False, str(e)
    return (r.returncode == 0), (r.stderr or "").strip()[:300]


def test_remote(dest):
    """Validate a 'remote:path' by listing it. Returns (ok, message)."""
    dest = (dest or "").strip()
    if ":" not in dest:
        return False, "Destination must look like remote:folder."
    try:
        r = subprocess.run([RCLONE_BIN, "--config", RCLONE_CONFIG, "lsd", dest],
                           capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        return False, "rclone is not installed on the server."
    except subprocess.SubprocessError as e:
        return False, f"rclone error: {e}"
    if r.returncode != 0:
        return False, (r.stderr or "connection failed").strip()[:300]
    return True, "Connection OK."


def list_remotes():
    """Names of rclone remotes configured on this machine (e.g. ['gdrive:'])."""
    try:
        out = subprocess.run([RCLONE_BIN, "--config", RCLONE_CONFIG, "listremotes"],
                             capture_output=True, text=True, timeout=15)
        if out.returncode != 0:
            return []
        return [r.strip() for r in out.stdout.splitlines() if r.strip()]
    except (FileNotFoundError, subprocess.SubprocessError):
        return []


def _snapshot_gz(dirpath):
    """Consistent online snapshot of the live DB, gzipped. Returns the .gz path."""
    snap = os.path.join(dirpath, "snapshot.db")
    live = get_conn()
    dst = sqlite3.connect(snap)
    try:
        with dst:
            live.backup(dst)
    finally:
        dst.close()
        live.close()
    name = f"attendance-{datetime.now():%Y%m%d-%H%M%S}.db.gz"
    gz = os.path.join(dirpath, name)
    with open(snap, "rb") as f_in, gzip.open(gz, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.remove(snap)
    return gz, name


def run_backup():
    """Run one backup cycle. Returns {ok, msg}. Records status in settings."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    dest = (get_setting("backup_remote") or "").strip()
    if not dest:
        return _record(False, now, "No destination configured")
    try:
        retention = int(get_setting("backup_retention_days") or 30)
    except (TypeError, ValueError):
        retention = 30

    tmp = tempfile.mkdtemp()
    try:
        gz, name = _snapshot_gz(tmp)
        try:
            cp = subprocess.run(
                [RCLONE_BIN, "--config", RCLONE_CONFIG, "copy", gz, dest],
                capture_output=True, text=True, timeout=900)
        except FileNotFoundError:
            return _record(False, now, "rclone is not installed on the server")
        except subprocess.SubprocessError as e:
            return _record(False, now, f"upload error: {e}")
        if cp.returncode != 0:
            return _record(False, now, f"upload failed: {(cp.stderr or '').strip()[:300]}")

        # Prune old copies (best-effort — don't fail the backup over this).
        if retention > 0:
            try:
                subprocess.run(
                    [RCLONE_BIN, "--config", RCLONE_CONFIG, "delete", dest,
                     "--min-age", f"{retention}d", "--include", "attendance-*.db.gz"],
                    capture_output=True, text=True, timeout=300)
            except subprocess.SubprocessError:
                pass
        return _record(True, now, f"Uploaded {name} to {dest}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _record(ok, when, msg):
    try:
        set_setting("backup_last_run", when)
        set_setting("backup_last_status", ("ok: " if ok else "error: ") + msg)
    except Exception:
        pass
    return {"ok": ok, "msg": msg, "when": when}


if __name__ == "__main__":
    import sys
    if (get_setting("backup_enabled") or "0") != "1":
        print("backup disabled; skipping")
        sys.exit(0)
    r = run_backup()
    print(("OK: " if r["ok"] else "ERROR: ") + r["msg"])
    sys.exit(0 if r["ok"] else 1)
