# -*- coding: utf-8 -*-
"""Web Push: VAPID keys, subscription storage, sending, and the shift-reminder
engine that nudges employees to check in/out based on their schedule.

Everything degrades gracefully: if pywebpush/py_vapid are not installed, the
opt-in still stores subscriptions but sending is skipped (logged), and the rest
of the app is unaffected."""

import os
import json
import base64
import logging
from datetime import datetime, timedelta

from db import get_conn, get_setting, set_setting

log = logging.getLogger("push")

CHECKIN_LEAD_MIN = 10          # remind this many minutes before shift start
FIRE_WINDOW_MIN = 3            # tolerate scheduler jitter within this window
VAPID_SUBJECT = "mailto:no-reply@torusasistencia.dpdns.org"


# ── VAPID ────────────────────────────────────────────────────────────────────
def _get_or_create_vapid():
    """Return (private_pem_str, public_appserver_key_b64url), creating and
    persisting a keypair on first use. Returns (None, None) if unavailable."""
    priv = get_setting("vapid_private_pem", None)
    pub = get_setting("vapid_public_key", None)
    if priv and pub:
        return priv, pub
    try:
        from py_vapid import Vapid01
        from cryptography.hazmat.primitives import serialization
    except Exception:
        return None, None
    try:
        v = Vapid01()
        v.generate_keys()
        pem = v.private_pem()
        priv = pem.decode() if isinstance(pem, (bytes, bytearray)) else pem
        raw = v.public_key.public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint)
        pub = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
        set_setting("vapid_private_pem", priv)
        set_setting("vapid_public_key", pub)
        return priv, pub
    except Exception:
        log.warning("VAPID key generation failed", exc_info=True)
        return None, None


def get_vapid_public_key():
    return _get_or_create_vapid()[1]


# ── Subscriptions ────────────────────────────────────────────────────────────
def save_subscription(account_id, employee_id, sub):
    """Store/refresh a browser push subscription (dict from pushManager)."""
    try:
        endpoint = sub["endpoint"]
        keys = sub.get("keys", {})
        p256dh, auth = keys["p256dh"], keys["auth"]
    except (KeyError, TypeError):
        return False
    conn = get_conn()
    conn.execute(
        """INSERT INTO push_subscriptions (account_id, employee_id, endpoint, p256dh, auth)
           VALUES (?,?,?,?,?)
           ON CONFLICT(endpoint) DO UPDATE SET
               account_id=excluded.account_id,
               employee_id=excluded.employee_id,
               p256dh=excluded.p256dh, auth=excluded.auth""",
        (account_id, employee_id, endpoint, p256dh, auth))
    conn.commit()
    conn.close()
    return True


def delete_subscription(endpoint):
    conn = get_conn()
    conn.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))
    conn.commit()
    conn.close()


def _subs_for_employee(conn, emp_id):
    return conn.execute(
        "SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE employee_id=?",
        (str(emp_id),)).fetchall()


# ── Sending ──────────────────────────────────────────────────────────────────
def send_push(sub, payload):
    """Send one push. `sub` is a row/dict with endpoint/p256dh/auth. Returns
    True on success. Expired subscriptions (404/410) are removed."""
    priv, _ = _get_or_create_vapid()
    if not priv:
        return False
    try:
        from pywebpush import webpush, WebPushException
    except Exception:
        return False
    try:
        webpush(
            subscription_info={"endpoint": sub["endpoint"],
                               "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
            data=json.dumps(payload),
            vapid_private_key=priv,
            vapid_claims={"sub": VAPID_SUBJECT},
            timeout=10)
        return True
    except WebPushException as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status in (404, 410):
            delete_subscription(sub["endpoint"])
        else:
            log.warning("push failed (%s)", status, exc_info=False)
        return False
    except Exception:
        log.warning("push send error", exc_info=True)
        return False


def send_to_employee(emp_id, payload):
    conn = get_conn()
    subs = _subs_for_employee(conn, emp_id)
    conn.close()
    sent = 0
    for s in subs:
        if send_push(s, payload):
            sent += 1
    return sent


# ── Shift-reminder engine ────────────────────────────────────────────────────
def _resolve_today_shifts(conn, weekday):
    """{emp_str: (start 'HH:MM', end 'HH:MM')} for this weekday — highest
    priority rule, earliest shift wins (same model the reports use)."""
    out = {}
    try:
        rows = conn.execute(
            """SELECT usa.employee_id, sr.weekdays, ss.start_time, ss.end_time
               FROM user_schedule_assignments usa
               JOIN schedule_rules sr  ON sr.template_id = usa.template_id
               JOIN schedule_shifts ss ON ss.rule_id = sr.id
               ORDER BY sr.priority DESC, ss.start_time ASC""").fetchall()
    except Exception:
        return out
    for r in rows:
        emp = str(r["employee_id"])
        if emp in out:
            continue
        try:
            days = [int(x) for x in str(r["weekdays"]).split(",") if x.strip() != ""]
        except ValueError:
            continue
        if weekday in days and r["start_time"] and r["end_time"]:
            out[emp] = (r["start_time"], r["end_time"])
    return out


def _hhmm_today(now, hhmm):
    try:
        h, m = int(hhmm[:2]), int(hhmm[3:5])
    except (ValueError, IndexError):
        return None
    return now.replace(hour=h, minute=m, second=0, microsecond=0)


def _due(now, target):
    if target is None:
        return False
    delta = (now - target).total_seconds()
    return 0 <= delta < FIRE_WINDOW_MIN * 60


def _mark_once(conn, emp, dstr, kind):
    cur = conn.execute(
        "INSERT OR IGNORE INTO reminder_log (employee_id, local_date, kind) VALUES (?,?,?)",
        (str(emp), dstr, kind))
    conn.commit()
    return cur.rowcount == 1


def run_shift_reminders(now=None):
    """Called once a minute by the scheduler. Sends check-in reminders
    CHECKIN_LEAD_MIN before shift start, and check-out reminders at shift end,
    to employees who have opted in and have not yet punched. Once per day each."""
    tz = None
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(os.getenv("SCHEDULER_TZ", "America/Mexico_City"))
    except Exception:
        tz = None
    now = now or datetime.now(tz)
    dstr = now.date().isoformat()
    wd = now.weekday()

    conn = get_conn()
    shifts = _resolve_today_shifts(conn, wd)
    if not shifts:
        conn.close()
        return 0
    subbed = {str(r["employee_id"]) for r in conn.execute(
        "SELECT DISTINCT employee_id FROM push_subscriptions").fetchall()}
    if not subbed:
        conn.close()
        return 0

    like = dstr + "%"
    in_emps = {str(r[0]) for r in conn.execute(
        "SELECT DISTINCT employee_id FROM events WHERE timestamp LIKE ?", (like,)).fetchall()}
    in_emps |= {str(r[0]) for r in conn.execute(
        "SELECT DISTINCT employee_id FROM gps_checkins WHERE timestamp LIKE ? AND accepted=1",
        (like,)).fetchall()}
    out_emps = {str(r[0]) for r in conn.execute(
        "SELECT DISTINCT employee_id FROM events WHERE timestamp LIKE ? AND direction='OUT'",
        (like,)).fetchall()}
    out_emps |= {str(r[0]) for r in conn.execute(
        "SELECT DISTINCT employee_id FROM gps_checkins WHERE timestamp LIKE ? AND direction='OUT' AND accepted=1",
        (like,)).fetchall()}

    checkin_payload = {
        "title": "Recordatorio de entrada",
        "body": "Tu turno está por comenzar. No olvides registrar tu ENTRADA.",
        "url": "/gps/checkin", "tag": "checkin"}
    checkout_payload = {
        "title": "Recordatorio de salida",
        "body": "Tu turno terminó. No olvides registrar tu SALIDA.",
        "url": "/gps/checkin", "tag": "checkout"}

    sent = 0
    for emp, (start, end) in shifts.items():
        if emp not in subbed:
            continue
        # Check-in: CHECKIN_LEAD_MIN before start, if not punched in yet.
        t_start = _hhmm_today(now, start)
        target_in = (t_start - timedelta(minutes=CHECKIN_LEAD_MIN)) if t_start else None
        if _due(now, target_in) and emp not in in_emps:
            if _mark_once(conn, emp, dstr, "checkin"):
                sent += send_to_employee(emp, checkin_payload)
        # Check-out: at shift end, if present but not checked out.
        t_end = _hhmm_today(now, end)
        if _due(now, t_end) and emp in in_emps and emp not in out_emps:
            if _mark_once(conn, emp, dstr, "checkout"):
                sent += send_to_employee(emp, checkout_payload)

    conn.close()
    return sent
