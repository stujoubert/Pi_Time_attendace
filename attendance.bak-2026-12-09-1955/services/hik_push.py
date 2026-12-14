"""
services/hik_push.py
Receive attendance events PUSHED by Hikvision terminals ("HTTP Listening" /
"Alarm host" / HttpHosts on the device), instead of polling them over ISAPI.

Why: the server can live offsite (VPS, another Pi behind Cloudflare Tunnel).
The terminal opens the connection outward, so no port-forwarding or VPN to
the client site is needed for punches to arrive.

Each device gets a secret push token; the terminal is configured to POST to
    /hik/push/<token>
The token identifies the device (LAN IPs collide between client sites) and
acts as the shared secret, since the terminals can't do HTTP auth reliably.

Events go into the same `events` table, through the same direction and
timestamp rules as services/collector.py, so the existing unique index
(device_id, employee_id, timestamp, direction) dedupes push vs. poll and the
replay of missed events (ANR) the terminal sends after reconnecting.
"""
import json
import logging
import os
import re
import secrets
import xml.etree.ElementTree as ET
from datetime import datetime

from db import get_conn
from services.collector import _normalize_ts, _parse_direction

log = logging.getLogger(__name__)


# Same filter the poller uses (major=5, minor=75 = face/credential auth pass).
# Comma-separated list so card (1) or fingerprint (38) sites can opt in.
def _accepted_minors():
    raw = os.getenv("HIK_PUSH_MINORS", "75")
    out = set()
    for p in raw.split(","):
        p = p.strip()
        if p.isdigit():
            out.add(int(p))
    return out or {75}


PUSH_LOG_KEEP = int(os.getenv("HIK_PUSH_LOG_KEEP", "3000"))


# ── Schema (called from db._ensure_columns) ──────────────────────────────────
def ensure_schema(cur):
    cols = {r[1] for r in cur.execute("PRAGMA table_info(devices)").fetchall()}
    if "push_token" not in cols:
        cur.execute("ALTER TABLE devices ADD COLUMN push_token TEXT")
    if "push_only" not in cols:
        cur.execute("ALTER TABLE devices ADD COLUMN push_only INTEGER NOT NULL DEFAULT 0")
    if "last_push_at" not in cols:
        cur.execute("ALTER TABLE devices ADD COLUMN last_push_at TEXT")
    if "last_push_event_at" not in cols:
        cur.execute("ALTER TABLE devices ADD COLUMN last_push_event_at TEXT")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_devices_push_token "
                "ON devices(push_token) WHERE push_token IS NOT NULL")
    # Short rolling log of what terminals actually send — invaluable when a
    # firmware formats the payload differently. Pruned to HIK_PUSH_LOG_KEEP.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS hik_push_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id   INTEGER,
            received_at TEXT,
            event_type  TEXT,
            result      TEXT,
            raw         TEXT
        )
    """)


# ── Tokens ───────────────────────────────────────────────────────────────────
def generate_token(device_id: int) -> str:
    token = secrets.token_urlsafe(24)
    conn = get_conn()
    conn.execute("UPDATE devices SET push_token=? WHERE id=?", (token, device_id))
    conn.commit()
    conn.close()
    return token


def device_for_token(token: str):
    if not token or len(token) < 16 or not re.fullmatch(r"[A-Za-z0-9_\-]+", token):
        return None
    conn = get_conn()
    row = conn.execute(
        "SELECT id, name, active FROM devices WHERE push_token=?", (token,)
    ).fetchone()
    conn.close()
    return row


# ── Payload parsing ──────────────────────────────────────────────────────────
def _try_json(data):
    if data is None:
        return None
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    data = data.strip()
    if not data.startswith("{"):
        return None
    try:
        obj = json.loads(data)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _strip_ns(tag):
    return tag.split("}", 1)[-1]


def _xml_to_dict(el):
    children = list(el)
    if not children:
        return (el.text or "").strip()
    out = {}
    for c in children:
        out[_strip_ns(c.tag)] = _xml_to_dict(c)
    return out


def _try_xml(data):
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    data = (data or "").strip()
    if not data.startswith("<"):
        return None
    try:
        root = ET.fromstring(data)
    except Exception:
        return None
    d = _xml_to_dict(root)
    return d if isinstance(d, dict) else None


def _looks_like_event(obj):
    return isinstance(obj, dict) and (
        "eventType" in obj or "AccessControllerEvent" in obj or "EventNotificationAlert" in obj)


def extract_payloads(req):
    """
    Return a list of event dicts from a Flask request. Handles the variants
    Hikvision firmware uses:
      - multipart/form-data with a JSON (or XML) part, plus optional picture
      - plain application/json body
      - XML EventNotificationAlert body
      - multipart that Werkzeug can't parse (malformed boundary) → regex rescue
    """
    raw = req.get_data(cache=True) or b""
    found = []

    ctype = (req.content_type or "").lower()
    if "multipart" in ctype:
        try:
            for _k, v in req.form.items(multi=True):
                obj = _try_json(v) or _try_xml(v)
                if _looks_like_event(obj):
                    found.append(obj)
            for _k, f in req.files.items(multi=True):
                mt = (f.mimetype or "").lower()
                fn = (f.filename or "").lower()
                if "json" in mt or "xml" in mt or fn.endswith((".json", ".xml")):
                    blob = f.read()
                    obj = _try_json(blob) or _try_xml(blob)
                    if _looks_like_event(obj):
                        found.append(obj)
        except Exception as e:
            log.debug(f"[PUSH] multipart parse failed: {e}")

    if not found:
        obj = _try_json(raw) or _try_xml(raw)
        if _looks_like_event(obj):
            found.append(obj)

    if not found and raw:
        # Rescue: find the first {...} JSON object in a body we couldn't parse.
        text = raw.decode("utf-8", errors="replace")
        start = text.find("{")
        end = text.rfind("}")
        if 0 <= start < end:
            obj = _try_json(text[start:end + 1])
            if _looks_like_event(obj):
                found.append(obj)

    # XML wraps everything in EventNotificationAlert
    return [p.get("EventNotificationAlert", p) if isinstance(p.get("EventNotificationAlert"), dict) else p
            for p in found]


# ── Storage ──────────────────────────────────────────────────────────────────
def _to_int(v):
    try:
        return int(v)
    except Exception:
        return None


def handle_payload(device_id: int, payload: dict) -> str:
    """
    Store one pushed event. Returns one of:
      stored | duplicate | heartbeat | ignored:<reason>
    """
    event_type = str(payload.get("eventType") or "")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = get_conn()
    try:
        conn.execute("UPDATE devices SET last_push_at=? WHERE id=?", (now, device_id))

        if event_type != "AccessControllerEvent":
            conn.commit()
            return "heartbeat" if "heart" in event_type.lower() else f"ignored:type={event_type or 'none'}"

        ace = payload.get("AccessControllerEvent") or {}
        if not isinstance(ace, dict):
            conn.commit()
            return "ignored:no-body"

        major = _to_int(ace.get("majorEventType"))
        minor = _to_int(ace.get("subEventType"))
        if major != 5 or minor not in _accepted_minors():
            conn.commit()
            return f"ignored:major={major},minor={minor}"

        emp_id = str(ace.get("employeeNoString") or ace.get("employeeNo")
                     or ace.get("cardNo") or "").strip()
        if not emp_id:
            conn.commit()
            return "ignored:no-employee"

        name = str(ace.get("name") or ace.get("userName") or "").strip()
        ts = _normalize_ts(str(payload.get("dateTime") or ace.get("time") or ""))
        if not ts:
            conn.commit()
            return "ignored:no-time"

        # Same direction rules as the poller → identical rows → index dedupes.
        direction = _parse_direction({**ace, "minor": minor})
        pic = ace.get("pictureURL") or None

        conn.execute(
            """INSERT OR IGNORE INTO events
               (device_id, employee_id, name, timestamp, direction, picture_url)
               VALUES (?,?,?,?,?,?)""",
            (device_id, emp_id, name, ts, direction, pic))
        stored = conn.execute("SELECT changes()").fetchone()[0] > 0

        conn.execute(
            "INSERT OR IGNORE INTO users (employee_id, name, is_active) VALUES (?,?,1)",
            (emp_id, name or emp_id))
        if stored:
            conn.execute("UPDATE devices SET last_push_event_at=? WHERE id=?", (now, device_id))
        conn.commit()
        if stored:
            log.info(f"[PUSH] device {device_id}: {emp_id} {name} {ts} {direction}")
        return "stored" if stored else "duplicate"
    finally:
        conn.close()


def log_push(device_id, event_type, result, raw):
    try:
        conn = get_conn()
        conn.execute(
            "INSERT INTO hik_push_log (device_id, received_at, event_type, result, raw) "
            "VALUES (?,?,?,?,?)",
            (device_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             event_type, result, (raw or "")[:4000]))
        conn.execute(
            "DELETE FROM hik_push_log WHERE id <= "
            "(SELECT MAX(id) - ? FROM hik_push_log)", (PUSH_LOG_KEEP,))
        conn.commit()
        conn.close()
    except Exception as e:
        log.debug(f"[PUSH] log write failed: {e}")


# ── Identity guardrail ───────────────────────────────────────────────────────
# One company-wide employee number must mean one person on every terminal.
# If two sites enroll different people under the same number, their punches
# merge into one `users` row. This flags any employee_id that shows up under
# more than one (accent/case/space-insensitive) name across terminals.
import unicodedata


def _norm_name(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.lower().split())


def find_id_conflicts(limit=200):
    """Return [{employee_id, variants:[{name, devices:[...]}]}] for every
    employee_id seen with >1 distinct name across events + device_users."""
    from collections import defaultdict
    conn = get_conn()
    try:
        dev = {r["id"]: r["name"] for r in
               conn.execute("SELECT id, name FROM devices").fetchall()}
        rows = conn.execute("""
            SELECT employee_id, name, device_id FROM events
             WHERE employee_id IS NOT NULL AND TRIM(COALESCE(name,'')) <> ''
            UNION ALL
            SELECT employee_id, name, device_id FROM device_users
             WHERE employee_id IS NOT NULL AND TRIM(COALESCE(name,'')) <> ''
        """).fetchall()
    finally:
        conn.close()

    by_id = defaultdict(dict)   # emp_id -> {norm_name: [raw_name, {devices}]}
    for r in rows:
        emp = str(r["employee_id"])
        raw = (r["name"] or "").strip()
        slot = by_id[emp].setdefault(_norm_name(raw), [raw, set()])
        slot[1].add(dev.get(r["device_id"]) or f"#{r['device_id']}")

    conflicts = [
        {"employee_id": emp,
         "variants": [{"name": v[0], "devices": sorted(d for d in v[1] if d)}
                      for v in variants.values()]}
        for emp, variants in by_id.items() if len(variants) > 1
    ]
    conflicts.sort(key=lambda c: (len(c["employee_id"]), c["employee_id"]))
    return conflicts[:limit]
