"""
services/lft_reports.py
───────────────────────
Compliance report datasets for the LFT electronic workday register
(Art. 132 fr. XXXIV, DOF 01-may-2026 — registro electrónico de jornada).

Each builder returns ONE uniform structure so the route can serialize it
to JSON, CSV or PDF without caring which report it is:

    {
      "key":     "registro" | "resumen" | "nomina",
      "title":   "<human title>",
      "meta":    {label: value, ...},          # empresa, periodo, generado…
      "columns": [(key, label), ...],          # order + headers
      "rows":    [ {col_key: value, ...}, ... ]
    }

All three pull straight from the events / payroll tables via the existing
services, so the numbers match what the Diario / Semanal / Nómina screens show.
"""
from datetime import date, datetime, timedelta

from db import get_conn
from services.settings import get_company_settings
from services.attendance import get_weekly_attendance
from services.payroll_mx import calcular_nomina_periodo


# ── Observaciones (flag → readable text) ──────────────────────────────────────
_FLAGS = {
    "no_in":          {"es": "Sin entrada",             "en": "No clock-in"},
    "no_out":         {"es": "Sin salida",              "en": "No clock-out"},
    "single_punch":   {"es": "Una sola marca",          "en": "Single punch"},
    "no_production":  {"es": "Sin marca de producción", "en": "No production punch"},
    "short_day":      {"es": "Jornada corta",           "en": "Short day"},
}


def _obs(flags, lang):
    if not flags:
        return ""
    return "; ".join(_FLAGS.get(f, {}).get(lang, f) for f in flags)


def _L(es, en, lang):
    return es if lang == "es" else en


def _emp_names():
    """employee_id -> display name, for reports whose source lacks names."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT employee_id, COALESCE(name, employee_id) AS name FROM users"
    ).fetchall()
    conn.close()
    return {r["employee_id"]: r["name"] for r in rows}


def _base_meta(start: date, end: date, emp, lang):
    company = get_company_settings() or {}
    meta = {
        _L("Empresa", "Company", lang):   company.get("name", "") or "—",
        _L("Periodo", "Period", lang):    f"{start.isoformat()} → {end.isoformat()}",
        _L("Generado", "Generated", lang): datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    if emp:
        meta[_L("Empleado", "Employee", lang)] = str(emp)
    return meta


# ── 1) Registro de jornada (per employee, per day: entrada / salida / horas) ──
def build_registro(start: date, end: date, emp=None, lang="es"):
    data = get_weekly_attendance(start, end, emp)
    rows = []
    for emp_id, rec in data.items():
        name = rec.get("name", emp_id)
        for day in sorted(rec.get("days", {}).keys()):
            d = rec["days"][day]
            rows.append({
                "fecha":   day,
                "emp_id":  emp_id,
                "nombre":  name,
                "entrada": d.get("in") or "",
                "salida":  d.get("out") or "",
                "horas":   d.get("hours", 0),
                "obs":     _obs(d.get("flags"), lang),
            })
    rows.sort(key=lambda r: (r["nombre"] or "", r["fecha"]))
    return {
        "key": "registro",
        "title": _L("Registro de jornada", "Workday register", lang),
        "meta": _base_meta(start, end, emp, lang),
        "columns": [
            ("fecha",   _L("Fecha", "Date", lang)),
            ("emp_id",  _L("No. Empleado", "Employee ID", lang)),
            ("nombre",  _L("Nombre", "Name", lang)),
            ("entrada", _L("Entrada", "Start", lang)),
            ("salida",  _L("Salida", "End", lang)),
            ("horas",   _L("Horas", "Hours", lang)),
            ("obs",     _L("Observaciones", "Notes", lang)),
        ],
        "rows": rows,
    }


# ── 2) Resumen de horas (per employee totals over the range) ──────────────────
def build_resumen(start: date, end: date, emp=None, lang="es"):
    data = get_weekly_attendance(start, end, emp)
    rows = []
    for emp_id, rec in data.items():
        dias  = rec.get("total_days", 0)
        horas = rec.get("total_hours", 0.0)
        prom  = round(horas / dias, 2) if dias else 0.0
        rows.append({
            "emp_id":  emp_id,
            "nombre":  rec.get("name", emp_id),
            "dias":    dias,
            "horas":   horas,
            "promedio": prom,
        })
    rows.sort(key=lambda r: (r["nombre"] or ""))
    return {
        "key": "resumen",
        "title": _L("Resumen de horas", "Hours summary", lang),
        "meta": _base_meta(start, end, emp, lang),
        "columns": [
            ("emp_id",   _L("No. Empleado", "Employee ID", lang)),
            ("nombre",   _L("Nombre", "Name", lang)),
            ("dias",     _L("Días trabajados", "Days worked", lang)),
            ("horas",    _L("Horas totales", "Total hours", lang)),
            ("promedio", _L("Promedio h/día", "Avg h/day", lang)),
        ],
        "rows": rows,
    }


# ── 3) Nómina (payroll calculation over the range) ────────────────────────────
def build_nomina(start: date, end: date, emp=None, lang="es", period_type="quincena"):
    results = calcular_nomina_periodo(start, end, period_type) or []
    names = _emp_names()
    rows = []
    for r in results:
        emp_id = r.get("employee_id")
        if emp and str(emp_id) != str(emp):
            continue
        rows.append({
            "emp_id":  emp_id,
            "nombre":  names.get(emp_id, emp_id),
            "dias":    r.get("dias_trabajados", 0),
            "percep":  r.get("total_percepciones", 0.0),
            "imss":    r.get("imss_total", 0.0),
            "isr":     r.get("isr_retenido", 0.0),
            "deduc":   r.get("total_deducciones", 0.0),
            "neto":    r.get("neto_pagar", 0.0),
        })
    rows.sort(key=lambda r: (r["nombre"] or ""))
    meta = _base_meta(start, end, emp, lang)
    meta[_L("Tipo de periodo", "Period type", lang)] = period_type
    return {
        "key": "nomina",
        "title": _L("Nómina", "Payroll", lang),
        "meta": meta,
        "columns": [
            ("emp_id", _L("No. Empleado", "Employee ID", lang)),
            ("nombre", _L("Nombre", "Name", lang)),
            ("dias",   _L("Días", "Days", lang)),
            ("percep", _L("Percepciones", "Earnings", lang)),
            ("imss",   _L("IMSS", "IMSS", lang)),
            ("isr",    _L("ISR", "ISR", lang)),
            ("deduc",  _L("Deducciones", "Deductions", lang)),
            ("neto",   _L("Neto a pagar", "Net pay", lang)),
        ],
        "rows": rows,
    }


BUILDERS = {
    "registro": build_registro,
    "resumen":  build_resumen,
    "nomina":   build_nomina,
}
