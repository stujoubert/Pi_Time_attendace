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
    from openpyxl.worksheet.datavalidation import DataValidation

    conn = get_conn()
    emps = conn.execute(
        "SELECT employee_id, name FROM users WHERE COALESCE(is_active,1)=1 "
        "ORDER BY CAST(employee_id AS INTEGER), employee_id").fetchall()
    dev_names = [r["name"] for r in conn.execute(
        "SELECT name FROM devices WHERE COALESCE(active,1)=1 AND name IS NOT NULL "
        "AND name <> ? ORDER BY name", (MANUAL_DEVICE_NAME,)).fetchall() if r["name"]]
    conn.close()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Horas"
    headers = ["Employee ID", "Name", "Device", "Date (YYYY-MM-DD)", "In (HH:MM)", "Out (HH:MM)"]
    fill = PatternFill("solid", fgColor="1F2937")
    thin = Side(style="thin", color="D1D5DB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for c, h in enumerate(headers, 1):
        cell = ws.cell(1, c, h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = fill
        cell.alignment = Alignment(horizontal="center")
        cell.border = border
    widths = [14, 26, 22, 20, 14, 14]
    for c, w in enumerate(widths, 1):
        ws.column_dimensions[chr(64 + c)].width = w

    NROWS = len(emps) + 20
    # One starter row per active employee (ID + name pre-filled). Add rows for
    # more days by copying a line and changing the date.
    r = 2
    for e in emps:
        ws.cell(r, 1, e["employee_id"])
        ws.cell(r, 2, e["name"] or "")
        r += 1
    for rr in range(2, 2 + NROWS):
        for c in range(1, 7):
            ws.cell(rr, c).border = border
    ws.freeze_panes = "A2"

    # Device dropdown (column C): pick which terminal each row is filed under,
    # so manual entries read like normal punches. Kept on a hidden sheet so it
    # handles any number of devices and names with special characters.
    if dev_names:
        dvsheet = wb.create_sheet("Devices")
        dvsheet.sheet_state = "hidden"
        for i, nm in enumerate(dev_names, 1):
            dvsheet.cell(i, 1, nm)
        dv = DataValidation(
            type="list",
            formula1=f"Devices!$A$1:$A${len(dev_names)}",
            allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(f"C2:C{1 + NROWS}")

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
    # Map active device names -> id (case-insensitive) so each row can be filed
    # under a real terminal and read like a normal punch.
    conn = get_conn()
    dev_by_name = {(r["name"] or "").strip().lower(): r["id"]
                   for r in conn.execute("SELECT id, name FROM devices").fetchall()
                   if (r["name"] or "").strip()}
    conn.close()

    # The file is authoritative for every (employee, day) it lists: each such
    # day is wiped (all punches, any device) and rebuilt. Rows are filed under
    # the chosen device; blank/unknown device falls back to the hidden capture
    # device. Days/employees not in the file are left untouched.
    days = set()                 # (emp, date) to wipe
    per_device = {}              # device_id (or None) -> [event dicts]
    skipped = 0
    for row in ws.iter_rows(min_row=2, values_only=True):
        cells = (list(row) + [None] * 6)[:6]
        emp, name, dev_name, d, tin, tout = cells
        if all(x is None or str(x).strip() == "" for x in cells):
            continue  # genuinely blank line
        emp = str(emp).strip() if emp is not None else ""
        d_s = _parse_date(d)
        ti, to = _parse_time(tin), _parse_time(tout)
        if not emp or not d_s or (not ti and not to):
            skipped += 1
            continue
        nm = str(name or "").strip()
        dev_id = dev_by_name.get((str(dev_name).strip().lower()) if dev_name else "")
        days.add((emp, d_s))
        tgt = per_device.setdefault(dev_id, [])
        if ti:
            tgt.append({"employeeNoString": emp, "name": nm,
                        "time": f"{d_s}T{ti}:00", "attendanceStatus": "checkIn"})
        if to:
            tgt.append({"employeeNoString": emp, "name": nm,
                        "time": f"{d_s}T{to}:00", "attendanceStatus": "checkOut"})

    if not days:
        flash(T.get("manual_none", "No valid rows found to import."), "warning")
        return redirect(url_for("manual_hours.manual_page"))

    conn = get_conn()
    # Wipe every listed (employee, day) across ALL devices — the file wins.
    replaced = 0
    for emp, d_s in days:
        cur = conn.execute(
            "DELETE FROM events WHERE employee_id=? AND substr(timestamp,1,10)=?",
            (emp, d_s))
        replaced += cur.rowcount
    conn.commit()
    # Only materialise the fallback capture device if some row needs it.
    fallback = _manual_device_id(conn) if None in per_device else None
    conn.close()

    # Rebuild from the file (store_events also auto-creates unknown employees).
    stored = 0
    for dev_id, events in per_device.items():
        stored += store_events(dev_id if dev_id is not None else fallback, events)

    msg = T.get("manual_done2",
                "Updated {days} day(s): replaced {replaced} old punch(es), wrote {stored}.").format(
        days=len(days), replaced=replaced, stored=stored)
    if skipped:
        msg += " " + T.get("manual_skipped", "{n} rows skipped (missing date or times).").format(n=skipped)
    flash(msg, "success")
    return redirect(url_for("manual_hours.manual_page"))
