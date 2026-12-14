"""
Manual hours capture (admin-only).

For employees who can't badge — no terminal on site, or no internet. An admin
downloads an .xlsx pre-filled with the active roster, fills in Date / In / Out
per worked day, and uploads it. Rows become IN/OUT punches on a quiet synthetic
device, so they flow into payroll exactly like terminal punches and dedupe on
re-upload via the (device_id, employee_id, timestamp, direction) unique index.
"""
import io
import datetime as _dt
from datetime import datetime, date

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, send_file, g)

from authz import login_required, role_required
from db import get_conn
from services.collector import store_events

bp = Blueprint("manual_hours", __name__, url_prefix="/manual")

MANUAL_DEVICE_NAME = "Captura manual"
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _manual_device_id(conn):
    """Find (or create) the inactive synthetic device manual punches hang off."""
    row = conn.execute("SELECT id FROM devices WHERE name=?",
                       (MANUAL_DEVICE_NAME,)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO devices (name, ip, active) VALUES (?,?,0)",
        (MANUAL_DEVICE_NAME, "manual"))
    conn.commit()
    return cur.lastrowid


def _parse_date(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, date):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def _parse_time(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.strftime("%H:%M")
    if isinstance(v, _dt.time):
        return v.strftime("%H:%M")
    s = str(v).strip()
    if not s:
        return None
    # Excel may hand us a fraction-of-a-day float for a time cell.
    try:
        f = float(s)
        if 0 <= f < 2:
            mins = round(f * 24 * 60)
            return f"{(mins // 60) % 24:02d}:{mins % 60:02d}"
    except ValueError:
        pass
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p", "%I:%M:%S %p"):
        try:
            return datetime.strptime(s.upper(), fmt).strftime("%H:%M")
        except ValueError:
            pass
    return None


@bp.route("/")
@login_required
@role_required("admin")
def manual_page():
    return render_template("manual_hours.html")


@bp.route("/template")
@login_required
@role_required("admin")
def manual_template():
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    conn = get_conn()
    emps = conn.execute(
        "SELECT employee_id, name FROM users WHERE COALESCE(is_active,1)=1 "
        "ORDER BY CAST(employee_id AS INTEGER), employee_id").fetchall()
    conn.close()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Horas"
    headers = ["Employee ID", "Name", "Date (YYYY-MM-DD)", "In (HH:MM)", "Out (HH:MM)"]
    fill = PatternFill("solid", fgColor="1F2937")
    thin = Side(style="thin", color="D1D5DB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for c, h in enumerate(headers, 1):
        cell = ws.cell(1, c, h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = fill
        cell.alignment = Alignment(horizontal="center")
        cell.border = border
    widths = [14, 28, 20, 14, 14]
    for c, w in enumerate(widths, 1):
        ws.column_dimensions[chr(64 + c)].width = w

    # One starter row per active employee (ID + name pre-filled). Add rows for
    # more days by copying a line and changing the date.
    r = 2
    for e in emps:
        ws.cell(r, 1, e["employee_id"])
        ws.cell(r, 2, e["name"] or "")
        for c in range(3, 6):
            ws.cell(r, c).border = border
        ws.cell(r, 1).border = border
        ws.cell(r, 2).border = border
        r += 1
    # Leave some blank bordered rows for ad-hoc additions.
    for _ in range(20):
        for c in range(1, 6):
            ws.cell(r, c).border = border
        r += 1
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f"captura_horas_{date.today()}.xlsx",
                     mimetype=_XLSX_MIME)


@bp.route("/import", methods=["POST"])
@login_required
@role_required("admin")
def manual_import():
    T = g.T
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
        flash(T.get("manual_err_file", "Please upload an .xlsx file."), "danger")
        return redirect(url_for("manual_hours.manual_page"))

    import openpyxl
    try:
        wb = openpyxl.load_workbook(f, data_only=True)
    except Exception:
        flash(T.get("manual_err_read", "Couldn't read that file — is it a valid .xlsx?"), "danger")
        return redirect(url_for("manual_hours.manual_page"))

    ws = wb.active
    # Group by (employee, date): the file is authoritative for every day it
    # lists, so each listed day is wiped (all punches, any device) and rebuilt
    # from the file. Days/employees not in the file are left untouched.
    by_day, skipped = {}, 0
    for row in ws.iter_rows(min_row=2, values_only=True):
        cells = (list(row) + [None] * 5)[:5]
        emp, name, d, tin, tout = cells
        if all(x is None or str(x).strip() == "" for x in cells):
            continue  # genuinely blank line
        emp = str(emp).strip() if emp is not None else ""
        d_s = _parse_date(d)
        ti, to = _parse_time(tin), _parse_time(tout)
        if not emp or not d_s or (not ti and not to):
            skipped += 1
            continue
        nm = str(name or "").strip()
        slot = by_day.setdefault((emp, d_s), {"name": nm, "events": []})
        if nm and not slot["name"]:
            slot["name"] = nm
        if ti:
            slot["events"].append({"employeeNoString": emp, "name": slot["name"],
                                   "time": f"{d_s}T{ti}:00", "attendanceStatus": "checkIn"})
        if to:
            slot["events"].append({"employeeNoString": emp, "name": slot["name"],
                                   "time": f"{d_s}T{to}:00", "attendanceStatus": "checkOut"})

    if not by_day:
        flash(T.get("manual_none", "No valid rows found to import."), "warning")
        return redirect(url_for("manual_hours.manual_page"))

    conn = get_conn()
    dev = _manual_device_id(conn)
    # Wipe every listed (employee, day) across ALL devices — the file wins.
    replaced = 0
    for emp, d_s in by_day:
        cur = conn.execute(
            "DELETE FROM events WHERE employee_id=? AND substr(timestamp,1,10)=?",
            (emp, d_s))
        replaced += cur.rowcount
    conn.commit()
    conn.close()

    # Rebuild from the file (store_events also auto-creates unknown employees).
    all_events = [e for slot in by_day.values() for e in slot["events"]]
    stored = store_events(dev, all_events)

    msg = T.get("manual_done2",
                "Updated {days} day(s): replaced {replaced} old punch(es), wrote {stored}.").format(
        days=len(by_day), replaced=replaced, stored=stored)
    if skipped:
        msg += " " + T.get("manual_skipped", "{n} rows skipped (missing date or times).").format(n=skipped)
    flash(msg, "success")
    return redirect(url_for("manual_hours.manual_page"))
