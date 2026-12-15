#!/usr/bin/env python3
"""
Repair an attendance DB whose migration layer didn't apply (adds each column /
table individually so one failure can't roll back the rest). Safe to re-run.
Run on the Pi:
  sudo -u attendance /opt/attendance/venv/bin/python3 attendance_db_repair.py
"""
import os, sqlite3, sys

DB = os.environ.get("ATT_DB")
if not DB:
    try:
        for ln in open("/opt/attendance/.env"):
            ln = ln.strip()
            if ln.startswith("ATT_DB="):
                DB = ln.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
DB = DB or "/var/lib/attendance/attendance.db"
print("DB:", DB)
c = sqlite3.connect(DB)
c.isolation_level = None  # autocommit: each statement persists on its own
fails = []

def stmt(sql, label):
    try:
        c.execute(sql); print("ok   ", label)
    except Exception as e:
        print("FAIL ", label, "->", e); fails.append((label, str(e)))

def addcol(table, col, decl):
    try:
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
    except Exception as e:
        print("FAIL ", f"read {table}", "->", e); fails.append((table, str(e))); return
    if col in cols:
        print("skip ", f"{table}.{col}"); return
    stmt(f"ALTER TABLE {table} ADD COLUMN {col} {decl}", f"add {table}.{col}")

# accounts
for col, decl in [("employee_id","TEXT"),("email","TEXT"),
                  ("email_verified","INTEGER NOT NULL DEFAULT 0"),
                  ("verify_token","TEXT"),("created_at","TEXT"),
                  ("full_name","TEXT"),
                  ("must_change_password","INTEGER NOT NULL DEFAULT 0")]:
    addcol("accounts", col, decl)
# users
for col, decl in [("requires_production","INTEGER NOT NULL DEFAULT 0"),
                  ("phone","TEXT"),("hire_date","TEXT"),("position","TEXT"),
                  ("archived","INTEGER NOT NULL DEFAULT 0"),
                  ("default_site_id","INTEGER"),("schedule_doc_path","TEXT")]:
    addcol("users", col, decl)
# devices (incl. Hikvision push)
for col, decl in [("profile","TEXT"),("stage","TEXT"),("push_token","TEXT"),
                  ("push_only","INTEGER NOT NULL DEFAULT 0"),
                  ("last_push_at","TEXT"),("last_push_event_at","TEXT"),
                  ("push_codes","TEXT")]:
    addcol("devices", col, decl)
# gps_checkins extras
for col, decl in [("photo_path","TEXT"),("has_face","INTEGER"),
                  ("recorded_by","TEXT"),("match_score","REAL")]:
    addcol("gps_checkins", col, decl)

# tables the migration creates (idempotent)
stmt("""CREATE TABLE IF NOT EXISTS consents (id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id INTEGER, employee_id TEXT, version TEXT NOT NULL, signature TEXT,
  accepted_at TEXT DEFAULT (datetime('now')), ip TEXT, user_agent TEXT,
  UNIQUE(account_id, version))""", "table consents")
stmt("""CREATE TABLE IF NOT EXISTS push_subscriptions (id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id INTEGER, employee_id TEXT, endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL,
  auth TEXT NOT NULL, created_at TEXT DEFAULT (datetime('now')), last_ok TEXT)""", "table push_subscriptions")
stmt("""CREATE TABLE IF NOT EXISTS reminder_log (employee_id TEXT NOT NULL, local_date TEXT NOT NULL,
  kind TEXT NOT NULL, sent_at TEXT DEFAULT (datetime('now')),
  PRIMARY KEY (employee_id, local_date, kind))""", "table reminder_log")
stmt("""CREATE TABLE IF NOT EXISTS employee_docs (id INTEGER PRIMARY KEY AUTOINCREMENT,
  employee_id TEXT NOT NULL, doc_type TEXT, title TEXT, stored_name TEXT NOT NULL,
  content_type TEXT, uploaded_at TEXT DEFAULT (datetime('now')), uploaded_by TEXT)""", "table employee_docs")
stmt("""CREATE TABLE IF NOT EXISTS hik_push_log (id INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id INTEGER, received_at TEXT NOT NULL DEFAULT (datetime('now')), event_type TEXT,
  employee_id TEXT, name TEXT, direction TEXT, result TEXT, raw TEXT)""", "table hik_push_log")
stmt("CREATE UNIQUE INDEX IF NOT EXISTS ux_devices_push_token ON devices(push_token) WHERE push_token IS NOT NULL", "index ux_devices_push_token")

print("\naccounts:", sorted(r[1] for r in c.execute("PRAGMA table_info(accounts)")))
print("users   :", sorted(r[1] for r in c.execute("PRAGMA table_info(users)")))
print("devices :", sorted(r[1] for r in c.execute("PRAGMA table_info(devices)")))
c.close()
print("\n%d statement(s) failed." % len(fails) if fails else "\nAll repairs applied cleanly.")
