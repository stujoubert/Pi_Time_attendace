"""
routes/lft_export.py
────────────────────
Compliance reports page + downloads for the LFT electronic workday register.

    /reportes/              → page: date range + employee filter + download buttons
    /reportes/export        → ?go=<report>:<fmt>&start=&end=&user=&period_type=
                              serves the chosen report as JSON, CSV or PDF.

Reports: registro (registro de jornada), resumen (horas), nomina.
Formats: json, csv, pdf.
"""
import io
import csv
import json
from datetime import date

from flask import (Blueprint, render_template, request, g, Response,
                   redirect, url_for, flash)

from db import get_conn
from authz import login_required, role_required
from services.lft_reports import BUILDERS

bp = Blueprint("reportes", __name__, url_prefix="/reportes")

# Money columns get thousands separators in the human-readable outputs.
_MONEY_KEYS = {"percep", "imss", "isr", "deduc", "neto"}


# ── Page ──────────────────────────────────────────────────────────────────────
@bp.route("/")
@login_required
@role_required("admin", "manager")
def index():
    T = g.T
    today = date.today()
    start = request.args.get("start") or today.replace(day=1).isoformat()
    end   = request.args.get("end")   or today.isoformat()
    emp   = request.args.get("user") or ""

    conn = get_conn()
    users = conn.execute(
        "SELECT employee_id, COALESCE(name, employee_id) AS name "
        "FROM users WHERE is_active=1 ORDER BY name"
    ).fetchall()
    conn.close()

    return render_template("reportes.html", T=T,
        start=start, end=end, selected_user=emp, users=users)


# ── Export ──────────────────────────────────────────────────────────────────
@bp.route("/export")
@login_required
@role_required("admin", "manager")
def export():
    go = request.args.get("go", "")
    try:
        report, fmt = go.split(":", 1)
    except ValueError:
        report, fmt = "", ""
    if report not in BUILDERS or fmt not in ("json", "csv", "pdf"):
        flash("Reporte o formato inválido.", "danger")
        return redirect(url_for("reportes.index"))

    start = request.args.get("start")
    end   = request.args.get("end")
    emp   = request.args.get("user") or None
    try:
        d_start = date.fromisoformat(start)
        d_end   = date.fromisoformat(end)
    except (TypeError, ValueError):
        flash("Fechas inválidas.", "danger")
        return redirect(url_for("reportes.index"))
    if d_end < d_start:
        d_start, d_end = d_end, d_start

    lang = getattr(g, "lang", "es") or "es"
    builder = BUILDERS[report]
    kwargs = {}
    if report == "nomina":
        kwargs["period_type"] = request.args.get("period_type", "quincena")
    ds = builder(d_start, d_end, emp, lang, **kwargs)

    fname = f"{report}_{d_start.isoformat()}_{d_end.isoformat()}"
    if fmt == "json":
        return _json_response(ds, fname)
    if fmt == "csv":
        return _csv_response(ds, fname)
    return _pdf_response(ds, fname)


# ── Serializers ───────────────────────────────────────────────────────────────
def _json_response(ds, fname):
    payload = {
        "report": ds["key"],
        "title": ds["title"],
        "meta": ds["meta"],
        "columns": [{"key": k, "label": l} for k, l in ds["columns"]],
        "rows": ds["rows"],
    }
    body = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    return Response(body, mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}.json"'})


def _csv_response(ds, fname):
    out = io.StringIO()
    out.write("\ufeff")  # BOM so Excel opens UTF-8 (acentos) correctly
    w = csv.writer(out)
    # metadata block first, then a blank line, then the table
    for k, v in ds["meta"].items():
        w.writerow([k, v])
    w.writerow([])
    w.writerow([label for _, label in ds["columns"]])
    for row in ds["rows"]:
        w.writerow([row.get(key, "") for key, _ in ds["columns"]])
    return Response(out.getvalue(), mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}.csv"'})


def _fmt_cell(key, val):
    if val is None:
        return ""
    if key in _MONEY_KEYS and isinstance(val, (int, float)):
        return f"{val:,.2f}"
    return str(val)


def _pdf_response(ds, fname):
    from reportlab.lib.pagesizes import LETTER, landscape
    from reportlab.lib.units import cm
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                    Table, TableStyle)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(LETTER),
        leftMargin=1.2 * cm, rightMargin=1.2 * cm,
        topMargin=1.2 * cm, bottomMargin=1.2 * cm,
        title=ds["title"])
    styles = getSampleStyleSheet()
    h = ParagraphStyle("h", parent=styles["Title"], fontSize=15, spaceAfter=4)
    meta_s = ParagraphStyle("m", parent=styles["Normal"], fontSize=8,
                            textColor=colors.HexColor("#475569"), leading=11)
    cell_s = ParagraphStyle("c", parent=styles["Normal"], fontSize=7, leading=9)
    head_s = ParagraphStyle("ch", parent=cell_s, textColor=colors.white,
                            fontName="Helvetica-Bold")

    elems = [Paragraph(ds["title"], h)]
    meta_line = " &nbsp;•&nbsp; ".join(f"<b>{k}:</b> {v}" for k, v in ds["meta"].items())
    elems.append(Paragraph(meta_line, meta_s))
    elems.append(Spacer(1, 8))

    header = [Paragraph(label, head_s) for _, label in ds["columns"]]
    table_rows = [header]
    for row in ds["rows"]:
        table_rows.append([Paragraph(_fmt_cell(k, row.get(k)), cell_s)
                           for k, _ in ds["columns"]])
    if not ds["rows"]:
        table_rows.append([Paragraph("—", cell_s)
                           for _ in ds["columns"]])

    tbl = Table(table_rows, repeatRows=1)
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E293B")),
        ("GRID",       (0, 0), (-1, -1), 0.3, colors.HexColor("#CBD5E1")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
            [colors.white, colors.HexColor("#F8FAFC")]),
        ("VALIGN",     (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
    ]))
    elems.append(tbl)
    elems.append(Spacer(1, 10))
    foot = ParagraphStyle("f", parent=meta_s, fontSize=7,
                          textColor=colors.HexColor("#94A3B8"))
    elems.append(Paragraph(
        "LFT Art. 132 fr. XXXIV — registro electrónico de jornada", foot))

    doc.build(elems)
    buf.seek(0)
    return Response(buf.getvalue(), mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}.pdf"'})
