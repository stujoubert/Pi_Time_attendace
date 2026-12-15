import os
import sqlite3
from dotenv import load_dotenv
load_dotenv()

def get_db_path():
    db_path = os.environ.get("ATT_DB")
    if not db_path:
        raise RuntimeError(
            "ATT_DB environment variable is not set. "
            "Refusing to start without explicit database path."
        )
    return db_path

def _ensure_columns():
    """Lightweight migration: add columns that newer code expects but older
    installs may lack. Safe to run on every startup."""
    try:
        path = get_db_path()
    except Exception:
        return
    try:
        conn = sqlite3.connect(path, timeout=30)
        # Autocommit: each migration statement persists on its own, so one that
        # fails on a given platform can't roll back every other column/table
        # (which is what silently broke fresh installs on Debian 13 / py3.13).
        conn.isolation_level = None
        cur = conn.cursor()
        cols = {r[1] for r in cur.execute("PRAGMA table_info(devices)").fetchall()}
        if "profile" not in cols:
            cur.execute("ALTER TABLE devices ADD COLUMN profile TEXT")

        # Accounts: add employee_id link, and widen the role CHECK to allow
        # 'employee'. SQLite can't alter a CHECK in place, so if the constraint
        # is the old one we rebuild the table.
        acct_cols = {r[1] for r in cur.execute("PRAGMA table_info(accounts)").fetchall()}
        if "employee_id" not in acct_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN employee_id TEXT")
        # Detect old CHECK by reading the table's SQL
        tbl_sql = cur.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='accounts'"
        ).fetchone()
        if tbl_sql and ("'employee'" not in tbl_sql[0] or "'foreman'" not in tbl_sql[0]):
            # Rebuild accounts with the wider CHECK, preserving data
            cur.executescript("""
                PRAGMA foreign_keys=OFF;
                CREATE TABLE accounts_new (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    username      TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role          TEXT NOT NULL CHECK(role IN ('admin','manager','viewer','employee','foreman')),
                    employee_id   TEXT,
                    active        INTEGER NOT NULL DEFAULT 1
                );
                INSERT INTO accounts_new (id, username, password_hash, role, employee_id, active)
                    SELECT id, username, password_hash, role,
                           (SELECT employee_id FROM accounts a2 WHERE a2.id = accounts.id),
                           active
                    FROM accounts;
                DROP TABLE accounts;
                ALTER TABLE accounts_new RENAME TO accounts;
                PRAGMA foreign_keys=ON;
            """)

        # Self-registration support: email + verification columns on accounts.
        # Re-read columns (the rebuild above may have just recreated the table).
        acct_cols = {r[1] for r in cur.execute("PRAGMA table_info(accounts)").fetchall()}
        if "email" not in acct_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN email TEXT")
        if "email_verified" not in acct_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 0")
        if "verify_token" not in acct_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN verify_token TEXT")
        if "created_at" not in acct_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN created_at TEXT")
        if "full_name" not in acct_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN full_name TEXT")
        # Force a password change on first login (set when an admin hands out
        # the shared default password via "Send login details").
        if "must_change_password" not in acct_cols:
            cur.execute("ALTER TABLE accounts ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")

        # Holiday module tables (no-op if they already exist)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS holiday_requests (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id  TEXT NOT NULL,
                start_date   TEXT NOT NULL,
                end_date     TEXT NOT NULL,
                days_count   INTEGER NOT NULL,
                note         TEXT,
                status       TEXT NOT NULL DEFAULT 'pending'
                             CHECK(status IN ('pending','approved','rejected','cancelled')),
                requested_at TEXT DEFAULT (datetime('now')),
                decided_at   TEXT,
                decided_by   TEXT,
                decision_note TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_holreq_emp ON holiday_requests(employee_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_holreq_status ON holiday_requests(status)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gps_sites (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                name     TEXT NOT NULL,
                lat      REAL NOT NULL,
                lng      REAL NOT NULL,
                radius_m INTEGER NOT NULL DEFAULT 150,
                active   INTEGER NOT NULL DEFAULT 1
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gps_checkins (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id  TEXT NOT NULL,
                timestamp    TEXT NOT NULL,
                direction    TEXT NOT NULL,
                lat          REAL, lng REAL,
                accuracy_m   REAL,
                site_id      INTEGER,
                distance_m   REAL,
                within_fence INTEGER NOT NULL DEFAULT 0,
                accepted     INTEGER NOT NULL DEFAULT 0,
                event_id     INTEGER
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gpschk_emp ON gps_checkins(employee_id)")
        gps_cols = {r[1] for r in cur.execute("PRAGMA table_info(gps_checkins)").fetchall()}
        if "photo_path" not in gps_cols:
            cur.execute("ALTER TABLE gps_checkins ADD COLUMN photo_path TEXT")
        if "has_face" not in gps_cols:
            cur.execute("ALTER TABLE gps_checkins ADD COLUMN has_face INTEGER")
        if "recorded_by" not in gps_cols:
            cur.execute("ALTER TABLE gps_checkins ADD COLUMN recorded_by TEXT")
        if "match_score" not in gps_cols:
            cur.execute("ALTER TABLE gps_checkins ADD COLUMN match_score REAL")
        dev_cols = {r[1] for r in cur.execute("PRAGMA table_info(devices)").fetchall()}
        if "stage" not in dev_cols:
            cur.execute("ALTER TABLE devices ADD COLUMN stage TEXT")
        usr_cols = {r[1] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
        if "requires_production" not in usr_cols:
            cur.execute("ALTER TABLE users ADD COLUMN requires_production INTEGER NOT NULL DEFAULT 0")
        # Extended employee profile fields.
        if "phone" not in usr_cols:
            cur.execute("ALTER TABLE users ADD COLUMN phone TEXT")
        if "hire_date" not in usr_cols:
            cur.execute("ALTER TABLE users ADD COLUMN hire_date TEXT")
        if "position" not in usr_cols:
            cur.execute("ALTER TABLE users ADD COLUMN position TEXT")
        # Archived = removed from the active roster but kept on file (with their
        # attendance records) for legal retention.
        if "archived" not in usr_cols:
            cur.execute("ALTER TABLE users ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        # Assigned / "home" job site (obra). A default only — employees who
        # rotate still check in at whatever site they are physically at.
        if "default_site_id" not in usr_cols:
            cur.execute("ALTER TABLE users ADD COLUMN default_site_id INTEGER")
        # Legacy single authorized-schedule PDF column (superseded by the
        # employee_docs table below; kept so old data can be migrated).
        if "schedule_doc_path" not in usr_cols:
            cur.execute("ALTER TABLE users ADD COLUMN schedule_doc_path TEXT")

        # Employee file (expediente): any number of documents per employee.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS employee_docs (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id  TEXT NOT NULL,
                doc_type     TEXT,
                title        TEXT,
                stored_name  TEXT NOT NULL,
                content_type TEXT,
                uploaded_at  TEXT DEFAULT (datetime('now')),
                uploaded_by  TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_empdocs_emp ON employee_docs(employee_id)")

        # Biometric/privacy consent (one acceptance per account per version).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS consents (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id  INTEGER,
                employee_id TEXT,
                version     TEXT NOT NULL,
                signature   TEXT,
                accepted_at TEXT DEFAULT (datetime('now')),
                ip          TEXT,
                user_agent  TEXT,
                UNIQUE(account_id, version)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_consents_acct ON consents(account_id)")

        # Web Push subscriptions (one per browser/device the user opts in on).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id  INTEGER,
                employee_id TEXT,
                endpoint    TEXT NOT NULL UNIQUE,
                p256dh      TEXT NOT NULL,
                auth        TEXT NOT NULL,
                created_at  TEXT DEFAULT (datetime('now')),
                last_ok     TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_push_emp ON push_subscriptions(employee_id)")
        # One-shot guard so a given reminder is sent at most once per day.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS reminder_log (
                employee_id TEXT NOT NULL,
                local_date  TEXT NOT NULL,
                kind        TEXT NOT NULL,
                sent_at     TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (employee_id, local_date, kind)
            )
        """)
        # One-time migration of the legacy single schedule PDF into the list.
        try:
            for emp_id, sdp in cur.execute(
                "SELECT employee_id, schedule_doc_path FROM users "
                "WHERE schedule_doc_path IS NOT NULL AND schedule_doc_path <> ''").fetchall():
                already = cur.execute(
                    "SELECT 1 FROM employee_docs WHERE employee_id=? AND stored_name=?",
                    (emp_id, sdp)).fetchone()
                if not already:
                    cur.execute(
                        "INSERT INTO employee_docs (employee_id, doc_type, stored_name, content_type) "
                        "VALUES (?,?,?,?)", (emp_id, "horario", sdp, "application/pdf"))
                cur.execute("UPDATE users SET schedule_doc_path=NULL WHERE employee_id=?", (emp_id,))
        except Exception:
            pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS holiday_allowance (
                employee_id TEXT NOT NULL,
                year        INTEGER NOT NULL,
                days        INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (employee_id, year)
            )
        """)

        # Phone check-in / geofencing tables
        cur.execute("""
            CREATE TABLE IF NOT EXISTS geofence_sites (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                name      TEXT NOT NULL,
                latitude  REAL NOT NULL,
                longitude REAL NOT NULL,
                radius_m  INTEGER NOT NULL DEFAULT 150,
                active    INTEGER NOT NULL DEFAULT 1
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS phone_checkins (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id  TEXT NOT NULL,
                timestamp    TEXT NOT NULL,
                direction    TEXT NOT NULL,
                latitude     REAL,
                longitude    REAL,
                accuracy_m   REAL,
                site_id      INTEGER,
                distance_m   REAL,
                within_fence INTEGER NOT NULL DEFAULT 0
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_phone_ci_emp ON phone_checkins(employee_id, timestamp)")
        # Pseudo-device so phone events show a source name in reports.
        # active=0 keeps it out of the collector, health checks and user sync.
        row = cur.execute("SELECT id FROM devices WHERE ip='phone'").fetchone()
        if not row:
            cur.execute("INSERT INTO devices (name, ip, active) VALUES ('Teléfono', 'phone', 0)")

        # Hikvision HTTP push (offsite server): token, push-only flag, push log
        try:
            from services.hik_push import ensure_schema as _hik_push_schema
            _hik_push_schema(cur)
        except Exception as _e:
            print(f"[WARN] hik_push schema: {_e}")

        conn.commit()
        conn.close()
    except Exception as _e:
        # Never let a migration failure block startup — but log it (don't
        # swallow silently) so a broken column add is visible in the journal.
        # With autocommit above, everything applied before the failure persists.
        print(f"[WARN] _ensure_columns stopped early: {_e}")


def get_conn():
    conn = sqlite3.connect(get_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA mmap_size = 67108864")
    return conn

def get_setting(key, default=None):
    try:
        conn = get_conn()
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        conn.close()
        return row["value"] if row else default
    except Exception:
        return default

def set_setting(key, value):
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
        (key, value)
    )
    conn.commit()
    conn.close()

def list_devices(active_only=True):
    try:
        conn = get_conn()
        sql = "SELECT * FROM devices"
        if active_only:
            sql += " WHERE active = 1"
        sql += " ORDER BY name"
        rows = conn.execute(sql).fetchall()
        conn.close()
        return rows
    except Exception:
        return []
