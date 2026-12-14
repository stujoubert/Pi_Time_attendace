from flask import Blueprint, render_template, request, redirect, url_for, flash, g, send_from_directory
from db import get_conn
from authz import login_required, role_required

# ─── SCHEDULE TEMPLATES ───────────────────────────────────────────────────────

bp_schedules = Blueprint("schedules", __name__, url_prefix="/schedules")

@bp_schedules.route("/")
@login_required
@role_required("admin")
def templates_page():
    conn = get_conn()
    templates = conn.execute(
        "SELECT id, name, description FROM schedule_templates ORDER BY name"
    ).fetchall()
    conn.close()
    return render_template("schedule_templates.html", templates=templates, T=g.T)

@bp_schedules.route("/create", methods=["POST"])
@login_required
@role_required("admin")
def create_template():
    name = request.form.get("name", "").strip()
    desc = request.form.get("description", "").strip()
    if not name:
        flash("Template name required", "danger")
        return redirect(url_for("schedules.templates_page"))
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO schedule_templates (name, description) VALUES (?,?)", (name, desc))
    tid = cur.lastrowid
    conn.commit()
    conn.close()
    return redirect(url_for("schedules.edit_template", template_id=tid))

@bp_schedules.route("/<int:template_id>", methods=["GET", "POST"])
@login_required
@role_required("admin")
def edit_template(template_id):
    conn = get_conn()
    if request.method == "POST":
        conn.execute(
            "UPDATE schedule_templates SET name=?, description=? WHERE id=?",
            (request.form.get("name","").strip(),
             request.form.get("description","").strip(), template_id))
        conn.commit()
        flash("Template saved", "success")
    template = conn.execute(
        "SELECT * FROM schedule_templates WHERE id=?", (template_id,)).fetchone()
    rules_raw = conn.execute(
        "SELECT * FROM schedule_rules WHERE template_id=? ORDER BY priority,id",
        (template_id,)).fetchall()
    rules = []
    for r in rules_raw:
        shifts = conn.execute(
            "SELECT * FROM schedule_shifts WHERE rule_id=? ORDER BY start_time",
            (r["id"],)).fetchall()
        rules.append({**dict(r), "shifts": [dict(s) for s in shifts]})
    conn.close()
    if not template:
        flash("Template not found", "danger")
        return redirect(url_for("schedules.templates_page"))
    return render_template("schedule_edit.html", template=dict(template), rules=rules, T=g.T)

@bp_schedules.route("/<int:template_id>/delete", methods=["POST"])
@login_required
@role_required("admin")
def delete_template(template_id):
    conn = get_conn()
    conn.execute("DELETE FROM schedule_rules WHERE template_id=?", (template_id,))
    conn.execute("DELETE FROM schedule_templates WHERE id=?", (template_id,))
    conn.commit()
    conn.close()
    flash("Template deleted", "warning")
    return redirect(url_for("schedules.templates_page"))

@bp_schedules.route("/<int:template_id>/rules/add", methods=["POST"])
@login_required
@role_required("admin")
def add_rule(template_id):
    days     = request.form.getlist("weekdays[]")
    priority = int(request.form.get("priority", 0))
    if not days:
        flash("Select at least one day", "danger")
        return redirect(url_for("schedules.edit_template", template_id=template_id))
    conn = get_conn()
    conn.execute(
        "INSERT INTO schedule_rules (template_id, weekdays, priority) VALUES (?,?,?)",
        (template_id, ",".join(days), priority))
    conn.commit()
    conn.close()
    return redirect(url_for("schedules.edit_template", template_id=template_id))

@bp_schedules.route("/rules/<int:rule_id>/delete", methods=["POST"])
@login_required
@role_required("admin")
def delete_rule(rule_id):
    conn = get_conn()
    row = conn.execute("SELECT template_id FROM schedule_rules WHERE id=?", (rule_id,)).fetchone()
    if row:
        conn.execute("DELETE FROM schedule_shifts WHERE rule_id=?", (rule_id,))
        conn.execute("DELETE FROM schedule_rules WHERE id=?", (rule_id,))
        conn.commit()
        template_id = row["template_id"]
        conn.close()
        return redirect(url_for("schedules.edit_template", template_id=template_id))
    conn.close()
    return redirect(url_for("schedules.templates_page"))

@bp_schedules.route("/rules/<int:rule_id>/shifts/add", methods=["POST"])
@login_required
@role_required("admin")
def add_shift(rule_id):
    conn = get_conn()
    row = conn.execute("SELECT template_id FROM schedule_rules WHERE id=?", (rule_id,)).fetchone()
    if not row:
        conn.close()
        flash("Rule not found", "danger")
        return redirect(url_for("schedules.templates_page"))
    conn.execute(
        "INSERT INTO schedule_shifts (rule_id, start_time, end_time, grace_minutes, break_minutes) VALUES (?,?,?,?,?)",
        (rule_id, request.form["start_time"], request.form["end_time"],
         int(request.form.get("grace_minutes", 0)), int(request.form.get("break_minutes", 0))))
    conn.commit()
    template_id = row["template_id"]
    conn.close()
    return redirect(url_for("schedules.edit_template", template_id=template_id))

@bp_schedules.route("/shifts/<int:shift_id>/delete", methods=["POST"])
@login_required
@role_required("admin")
def delete_shift(shift_id):
    conn = get_conn()
    row = conn.execute("""
        SELECT r.template_id FROM schedule_shifts s
        JOIN schedule_rules r ON r.id=s.rule_id WHERE s.id=?
    """, (shift_id,)).fetchone()
    if row:
        template_id = row["template_id"]
        conn.execute("DELETE FROM schedule_shifts WHERE id=?", (shift_id,))
        conn.commit()
        conn.close()
        return redirect(url_for("schedules.edit_template", template_id=template_id))
    conn.close()
    return redirect(url_for("schedules.templates_page"))

@bp_schedules.route("/assign", methods=["GET", "POST"])
@login_required
@role_required("admin")
def assign_templates():
    conn = get_conn()
    if request.method == "POST":
        template_id  = request.form.get("template_id") or None
        employee_ids = request.form.getlist("employee_ids")
        if not employee_ids:
            flash("Select at least one user", "danger")
            return redirect(url_for("schedules.assign_templates"))
        if template_id:
            for emp in employee_ids:
                conn.execute(
                    "INSERT OR REPLACE INTO user_schedule_assignments (employee_id, template_id) VALUES (?,?)",
                    (emp, int(template_id)))
        else:
            for emp in employee_ids:
                conn.execute(
                    "DELETE FROM user_schedule_assignments WHERE employee_id=?", (emp,))
        conn.commit()
        flash(f"Schedule updated for {len(employee_ids)} users", "success")
        conn.close()
        return redirect(url_for("schedules.assign_templates"))

    templates = conn.execute(
        "SELECT id, name FROM schedule_templates ORDER BY name").fetchall()
    users = conn.execute("""
        SELECT u.employee_id, u.name,
               st.name as current_template
        FROM users u
        LEFT JOIN user_schedule_assignments usa ON usa.employee_id=u.employee_id
        LEFT JOIN schedule_templates st ON st.id=usa.template_id
        WHERE u.is_active=1
        ORDER BY CAST(u.employee_id AS INTEGER)
    """).fetchall()
    conn.close()
    return render_template("schedules_assign.html", templates=templates, users=users, T=g.T)

# ─── COMPANY SETTINGS ────────────────────────────────────────────────────────

bp_company = Blueprint("company", __name__, url_prefix="/company")

@bp_company.route("/", methods=["GET", "POST"])
@login_required
@role_required("admin")
def company_settings():
    from services.settings import get_company_settings, save_company_settings
    from db import get_setting, set_setting
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        rfc  = request.form.get("rfc", "").strip()
        if not name:
            flash("Company name required", "danger")
            return redirect(url_for("company.company_settings"))
        section = request.form.get("form_section", "")
        logo_err = save_company_settings(
            name, rfc,
            logo_file=request.files.get("logo"),
            app_icon_file=request.files.get("app_icon"),
            favicon_file=request.files.get("favicon"))
        if logo_err == "logo_permission":
            flash("Settings saved, but the image couldn't be written — the uploads "
                  "folder isn't writable by the app. Ask your admin to run: "
                  "sudo chmod g+w /opt/attendance/static/uploads", "warning")
        elif logo_err == "logo_format":
            flash("Settings saved, but an image couldn't be processed. "
                  "Please upload a PNG or JPG (not HEIC/SVG).", "warning")
        # Only update a setting when its field is actually present in THIS form,
        # so saving one section (company vs. email) never blanks the other's
        # values. (The two forms post to the same endpoint.)
        for key in ["smtp_sender","smtp_host","smtp_port","smtp_pass","report_recipient",
                    "work_start_time","work_end_time","week_type","tz_offset","site_url",
                    "lunch_minutes","lunch_threshold_hours"]:
            if key not in request.form:
                continue
            val = request.form.get(key, "")
            if key == "smtp_pass" and not val:
                continue  # keep the existing password when left blank
            if key == "site_url":
                val = val.strip()
            set_setting(key, val)
        # Checkboxes live only on the email form; a missing checkbox means "off"
        # there, but "not submitted" on the company form — so honor them only
        # when the email section was the one posted.
        if section == "email":
            set_setting("daily_report_enabled", "1" if request.form.get("daily_report_enabled") else "0")
            set_setting("registration_enabled", "1" if request.form.get("registration_enabled") else "0")
        if section == "company":
            set_setting("lunch_enabled", "1" if request.form.get("lunch_enabled") else "0")
            set_setting("holidays_enabled", "1" if request.form.get("holidays_enabled") else "0")
        flash("Settings saved", "success")
        return redirect(url_for("company.company_settings"))
    from services.settings import get_company_settings
    from db import get_setting
    data = get_company_settings()
    smtp = {k: get_setting(k, "") for k in
            ["smtp_sender","smtp_host","smtp_port","report_recipient",
             "work_start_time","work_end_time","week_type","tz_offset"]}
    smtp["daily_report_enabled"] = get_setting("daily_report_enabled", "1")
    smtp["registration_enabled"] = get_setting("registration_enabled", "1")
    smtp["site_url"] = get_setting("site_url", "")
    smtp["lunch_enabled"] = get_setting("lunch_enabled", "0")
    smtp["holidays_enabled"] = get_setting("holidays_enabled", "1")
    smtp["lunch_minutes"] = get_setting("lunch_minutes", "60")
    smtp["lunch_threshold_hours"] = get_setting("lunch_threshold_hours", "6")
    return render_template("company.html", data=data, smtp=smtp, T=g.T)


@bp_company.route("/consent", methods=["GET", "POST"])
@login_required
@role_required("admin")
def consent_edit():
    """Edit the biometric/privacy consent text (e.g. the company name). Saving a
    change re-prompts all staff to sign the updated notice."""
    from db import get_setting, set_setting
    from services import consent_content as cc
    if request.method == "POST":
        if request.form.get("reset"):
            set_setting("consent_text", "")
            flash(g.T.get("consent_edit_reset",
                          "Restored the default consent text."), "success")
            return redirect(url_for("company.consent_edit"))
        text = (request.form.get("consent_text") or "").strip()
        if not text:
            flash(g.T.get("consent_edit_empty",
                          "The consent text cannot be empty."), "danger")
            return redirect(url_for("company.consent_edit"))
        changed = (text != cc.get_consent_text())
        set_setting("consent_text", text)
        if changed:
            flash(g.T.get("consent_edit_saved",
                          "Consent saved. Staff will be asked to sign the updated notice."),
                  "success")
        else:
            flash(g.T.get("settings_saved", "Settings saved"), "success")
        return redirect(url_for("company.consent_edit"))
    return render_template("consent_edit.html", T=g.T,
                           consent_text=cc.get_consent_text(),
                           consent_version=cc.consent_version(),
                           is_customized=cc.is_customized())


@bp_company.route("/test-email", methods=["POST"])
@login_required
@role_required("admin")
def test_email():
    """Send a test email using the saved SMTP settings, so delivery can be
    verified without waiting for a report. Surfaces the real SMTP error."""
    from db import get_setting
    from services.mailer import send_email
    T = g.T
    to = get_setting("report_recipient", "") or get_setting("smtp_sender", "")
    if not to:
        flash(T.get("smtp_test_no_recipient",
                    "Set a recipient email and save before testing."), "danger")
        return redirect(url_for("company.company_settings"))
    from services.mailer import build_branded_email
    html, text, inline = build_branded_email(
        heading="SMTP test successful",
        paragraphs=[
            "This is a test message from your attendance system.",
            "If you can read this, email delivery is working correctly.",
        ],
        footer="Sent from Company Settings → Email.",
    )
    ok, err = send_email(to, "Test — Attendance System", html, text, inline_images=inline)
    if ok:
        flash(f"{T.get('smtp_test_ok', 'Test email sent to:')} {to}", "success")
    else:
        flash(f"{T.get('smtp_test_fail', 'Test failed:')} {err}", "danger")
    return redirect(url_for("company.company_settings"))

# ─── MISC ────────────────────────────────────────────────────────────────────

bp_misc = Blueprint("misc", __name__)

@bp_misc.route("/set-language")
def set_language():
    from flask import session
    from translations import LANG
    lang = request.args.get("lang", "en")
    if lang in LANG:
        session["lang"] = lang
    from flask import request as req
    return redirect(req.referrer or url_for("dashboard.dashboard"))

@bp_misc.route("/health")
def health():
    from flask import jsonify
    return jsonify({"status": "ok"})

@bp_misc.route("/api/scheduler/status")
@login_required
@role_required("admin")
def scheduler_status():
    from flask import jsonify
    from scheduler import get_scheduler
    s = get_scheduler()
    if not s:
        return jsonify({"running": False, "jobs": []})
    jobs = [{"id": j.id, "name": j.name,
             "next_run": str(j.next_run_time)} for j in s.get_jobs()]
    return jsonify({"running": s.running, "jobs": jobs})

@bp_misc.route("/api/fetch-now", methods=["POST"])
@login_required
@role_required("admin")
def api_fetch_now():
    from flask import jsonify
    from services.collector import fetch_all_active_devices
    results = fetch_all_active_devices()
    total = sum(v["count"] for v in results.values())
    return jsonify({"ok": True, "total_events": total, "devices": results})


@bp_misc.route('/sw.js')
def service_worker():
    """Serve service worker from root so it has full scope."""
    import os
    static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'static')
    return send_from_directory(static_dir, 'sw.js',
        mimetype='application/javascript')


@bp_misc.route('/manifest.json')
def manifest():
    """Build the PWA manifest dynamically so the install icon and app name
    follow the uploaded company logo / company name when present."""
    from flask import jsonify
    from services.settings import UPLOAD_DIR, get_company_settings
    comp = get_company_settings()
    name = (comp.get("name") or "Attendance System").strip() or "Attendance System"

    def icon(size):
        # Prefer a dedicated app icon, then the logo-derived one, then default.
        app = UPLOAD_DIR / f"app-icon-{size}.png"
        if app.exists():
            return f"/static/uploads/app-icon-{size}.png"
        up = UPLOAD_DIR / f"icon-{size}.png"
        return f"/static/uploads/icon-{size}.png" if up.exists() else f"/static/icon-{size}.png"

    i192, i512 = icon(192), icon(512)
    data = {
        "name": name,
        "short_name": (name[:12] or "Attendance"),
        "description": f"{name} — Attendance",
        "start_url": "/dashboard/", "scope": "/",
        "display": "standalone",
        "background_color": "#13151A", "theme_color": "#1E3A5F",
        "orientation": "portrait-primary",
        "icons": [
            {"src": i192, "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": i192, "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": i512, "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": i512, "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    resp = jsonify(data)
    resp.headers["Content-Type"] = "application/manifest+json"
    return resp


@bp_misc.route('/departments/<int:dept_id>/toggle-hidden', methods=['POST'])
@login_required
@role_required('admin')
def toggle_dept_hidden(dept_id):
    conn = get_conn()
    d = conn.execute("SELECT hidden FROM departments WHERE id=?", (dept_id,)).fetchone()
    if d:
        conn.execute("UPDATE departments SET hidden=? WHERE id=?", (1 - (d['hidden'] or 0), dept_id))
        conn.commit()
    conn.close()
    return redirect(url_for('departments.list_departments'))
