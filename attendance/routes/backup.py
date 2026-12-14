"""
Database backup (admin-only).

- GET  /backup/            settings page: on-demand download + offsite config
- GET  /backup/download    one-click gzipped snapshot download
- POST /backup/settings    save offsite config (enable, remote, retention)
- POST /backup/run         run an offsite backup now

Offsite upload uses rclone (configured once on the Pi). The app only selects
which configured remote to use — see services.backup_job.
"""
import os
import gzip
import shutil
import sqlite3
import tempfile
from datetime import datetime

from flask import (Blueprint, send_file, render_template, request, redirect,
                   url_for, flash, g)
from authz import login_required, role_required
from db import get_conn, get_setting, set_setting
from services.backup_job import (list_remotes, run_backup, create_remote,
                                 delete_remote, test_remote, rclone_available,
                                 PROVIDERS)

bp = Blueprint("backup", __name__, url_prefix="/backup")


@bp.route("/")
@login_required
@role_required("admin")
def backup_page():
    return render_template(
        "backup.html",
        remotes=list_remotes(),
        providers=PROVIDERS,
        rclone_ok=rclone_available(),
        enabled=(get_setting("backup_enabled") or "0") == "1",
        remote=get_setting("backup_remote") or "",
        retention=get_setting("backup_retention_days") or "30",
        last_run=get_setting("backup_last_run") or "",
        last_status=get_setting("backup_last_status") or "",
    )


@bp.route("/remote/create", methods=["POST"])
@login_required
@role_required("admin")
def remote_create():
    name = (request.form.get("name") or "").strip()
    provider = (request.form.get("provider") or "").strip()
    params = {k: v for k, v in request.form.items() if k not in ("name", "provider")}
    ok, msg = create_remote(name, provider, params)
    flash(msg, "success" if ok else "danger")
    return redirect(url_for("backup.backup_page"))


@bp.route("/remote/delete", methods=["POST"])
@login_required
@role_required("admin")
def remote_delete():
    ok, msg = delete_remote((request.form.get("name") or "").strip())
    flash(msg or ("Destination removed." if ok else "Could not remove destination."),
          "success" if ok else "danger")
    return redirect(url_for("backup.backup_page"))


@bp.route("/remote/test", methods=["POST"])
@login_required
@role_required("admin")
def remote_test():
    ok, msg = test_remote(request.form.get("remote") or get_setting("backup_remote"))
    flash(msg, "success" if ok else "danger")
    return redirect(url_for("backup.backup_page"))


@bp.route("/download")
@login_required
@role_required("admin")
def download():
    tmpdir = tempfile.mkdtemp()
    snap = os.path.join(tmpdir, "snapshot.db")
    live = get_conn()
    dst = sqlite3.connect(snap)
    try:
        with dst:
            live.backup(dst)
    finally:
        dst.close()
        live.close()
    gz = os.path.join(tmpdir, "snapshot.db.gz")
    with open(snap, "rb") as f_in, gzip.open(gz, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)
    name = f"attendance-{datetime.now():%Y%m%d-%H%M%S}.db.gz"
    return send_file(gz, as_attachment=True, download_name=name,
                     mimetype="application/gzip")


@bp.route("/settings", methods=["POST"])
@login_required
@role_required("admin")
def save_settings():
    T = g.T
    set_setting("backup_enabled", "1" if request.form.get("enabled") else "0")
    set_setting("backup_remote", (request.form.get("remote") or "").strip())
    try:
        days = max(0, int(request.form.get("retention") or 30))
    except ValueError:
        days = 30
    set_setting("backup_retention_days", str(days))
    flash(T.get("backup_saved", "Backup settings saved."), "success")
    return redirect(url_for("backup.backup_page"))


@bp.route("/run", methods=["POST"])
@login_required
@role_required("admin")
def run_now():
    T = g.T
    r = run_backup()
    flash(r["msg"], "success" if r["ok"] else "danger")
    return redirect(url_for("backup.backup_page"))
