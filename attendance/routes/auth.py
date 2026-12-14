from flask import Blueprint, render_template, request, redirect, url_for, session, flash, g
from werkzeug.security import check_password_hash, generate_password_hash
from datetime import datetime, timedelta
from db import get_conn, get_setting
import logging
import os
import re
import secrets
import sqlite3

bp = Blueprint("auth", __name__, url_prefix="/auth")
log = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Registration throttle (per IP) — separate window from login.
_reg_attempts: dict = {}
REG_MAX     = 5     # registrations allowed per IP per window
REG_WINDOW  = 60    # minutes

# ── Login throttling (in-memory; single-process app) ─────────────────────────
MAX_ATTEMPTS   = 5          # failures allowed per window
WINDOW_MINUTES = 15         # sliding window
_failures: dict = {}        # key -> [datetime, ...]


def _T(key, fallback):
    """Translate a flash string in the current request's language."""
    T = getattr(g, "T", None)
    if T is not None and hasattr(T, "get"):
        return T.get(key, fallback)
    return fallback


def _client_ip():
    """Real client IP: behind cloudflared everything arrives from localhost,
    so trust CF-Connecting-IP / X-Forwarded-For before remote_addr."""
    return (request.headers.get("CF-Connecting-IP")
            or (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                or None)
            or request.remote_addr or "?")


def _prune(key, now):
    cutoff = now - timedelta(minutes=WINDOW_MINUTES)
    _failures[key] = [t for t in _failures.get(key, []) if t > cutoff]
    if not _failures[key]:
        _failures.pop(key, None)


def _is_locked(key, now):
    _prune(key, now)
    return len(_failures.get(key, [])) >= MAX_ATTEMPTS


def _record_failure(key, now):
    _failures.setdefault(key, []).append(now)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        ip  = _client_ip()
        now = datetime.now()

        # Throttle by IP and by IP+username so one attacker can't burn
        # a shared office IP for everyone with a single username.
        for key in (f"ip:{ip}", f"acct:{ip}:{username.lower()}"):
            if _is_locked(key, now):
                log.warning(f"[AUTH] LOCKED OUT ip={ip} user={username!r}")
                flash(_T("auth_throttled", "Too many failed attempts. Try again in {min} minutes.").replace("{min}", str(WINDOW_MINUTES)),
                      "danger")
                return render_template("login.html"), 429

        conn = get_conn()
        acct = conn.execute(
            "SELECT * FROM accounts WHERE username=? AND active=1", (username,)
        ).fetchone()
        conn.close()
        if not acct or not check_password_hash(acct["password_hash"], password):
            _record_failure(f"ip:{ip}", now)
            _record_failure(f"acct:{ip}:{username.lower()}", now)
            log.warning(f"[AUTH] FAILED login ip={ip} user={username!r}")
            flash(_T("auth_bad_creds", "Invalid username or password"), "danger")
            return render_template("login.html")

        # Success: clear this user's failure history for the IP
        _failures.pop(f"acct:{ip}:{username.lower()}", None)
        log.info(f"[AUTH] login ok ip={ip} user={username!r} role={acct['role']}")

        lang = session.get("lang", "es")   # keep the language chosen before login (default Spanish)
        session.clear()
        session["account_id"] = acct["id"]
        session["role"]       = acct["role"]
        session["username"]   = acct["username"]
        session["lang"]       = lang
        # Link to an employee record (for the holiday module / self-service)
        try:
            session["employee_id"] = acct["employee_id"]
        except (KeyError, IndexError):
            session["employee_id"] = None

        # Default-credential gate: any account flagged to change its password
        # (handed the shared default by an admin), or still using the literal
        # bootstrap default, must change it before doing anything else.
        try:
            flagged = bool(acct["must_change_password"])
        except (KeyError, IndexError):
            flagged = False
        if flagged or password == "admin":
            session["must_change_password"] = True
            flash(_T("auth_default_pw", "You are using a temporary password — set a new one to continue."),
                  "warning")
            return redirect(url_for("holidays.change_password"))

        # Employees land on their holiday page; staff on the dashboard
        if acct["role"] == "employee":
            return redirect(request.args.get("next") or url_for("holidays.my_holidays"))
        if acct["role"] == "foreman":
            return redirect(request.args.get("next") or url_for("gps.team_page"))
        return redirect(request.args.get("next") or url_for("dashboard.dashboard"))
    return render_template("login.html", registration_enabled=_registration_enabled())


# ── Biometric / privacy consent ──────────────────────────────────────────
# Text + version live in services/consent_content.py (editable by admins).
from services import consent_content as _consent_c


def has_consent(account_id, version=None):
    if not account_id:
        return False
    if version is None:
        version = _consent_c.consent_version()
    try:
        conn = get_conn()
        row = conn.execute(
            "SELECT 1 FROM consents WHERE account_id=? AND version=?",
            (account_id, version)).fetchone()
        conn.close()
        return bool(row)
    except Exception:
        # Never let a consent-check failure lock users out.
        return True


def _role_landing():
    role = session.get("role")
    if role == "employee":
        return url_for("holidays.my_holidays")
    if role == "foreman":
        return url_for("gps.team_page")
    return url_for("dashboard.dashboard")


@bp.route("/consent", methods=["GET"])
def consent():
    if not session.get("account_id"):
        return redirect(url_for("auth.login"))
    if has_consent(session.get("account_id")):
        session["consent_ok"] = True
        return redirect(_role_landing())
    return render_template("consent.html",
                           consent_version=_consent_c.consent_version(),
                           signature_default=session.get("username", ""),
                           c_title=_consent_c.TITLE,
                           c_blocks=_consent_c.get_consent_blocks())


@bp.route("/consent", methods=["POST"])
def consent_submit():
    account_id = session.get("account_id")
    if not account_id:
        return redirect(url_for("auth.login"))
    agreed = request.form.get("agree")
    signature = (request.form.get("signature") or "").strip()
    if not agreed or not signature:
        flash(g.T.get("consent_required",
                      "You must check the box and sign to continue.") if hasattr(g, "T") else
              "You must check the box and sign to continue.", "warning")
        return redirect(url_for("auth.consent"))
    emp_id = session.get("employee_id")
    ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    # Decode the hand-drawn signature (data:image/png;base64,...) if present.
    sig_img = None
    raw = request.form.get("signature_image", "")
    if raw.startswith("data:image"):
        import base64
        try:
            sig_img = base64.b64decode(raw.split(",", 1)[1])
            if len(sig_img) > 2_000_000:      # sanity cap
                sig_img = None
        except Exception:
            sig_img = None
    version = _consent_c.consent_version()
    conn = get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO consents (account_id, employee_id, version, signature, ip, user_agent) "
        "VALUES (?,?,?,?,?,?)",
        (account_id, emp_id, version, signature, ip,
         request.headers.get("User-Agent", "")[:300]))
    conn.commit()
    conn.close()
    session["consent_ok"] = True
    _file_consent_receipt(emp_id, signature, ip, sig_img, version)
    return redirect(_role_landing())


def _file_consent_receipt(emp_id, signature, ip, sig_img=None, version=None):
    """Best-effort: generate a signed PDF receipt and drop it into the
    employee's expediente. Never raises — the consent is already recorded."""
    if not emp_id:
        return
    try:
        from services.consent_pdf import build_consent_pdf
        from routes.users import EMP_DOC_DIR
        if version is None:
            version = _consent_c.consent_version()
        try:
            from zoneinfo import ZoneInfo
            ts = datetime.now(ZoneInfo("America/Mexico_City")).strftime("%Y-%m-%d %H:%M")
        except Exception:
            ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
        conn = get_conn()
        row = conn.execute("SELECT name FROM users WHERE employee_id=?", (emp_id,)).fetchone()
        emp_name = row["name"] if row else ""
        pdf = build_consent_pdf(signature, session.get("username"), emp_name,
                                emp_id, version, ts, ip, signature_img=sig_img,
                                title=_consent_c.TITLE,
                                blocks=_consent_c.get_consent_blocks())
        if pdf:
            os.makedirs(EMP_DOC_DIR, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_-]", "", str(emp_id)) or "x"
            stored = "%s-consent-%s.pdf" % (safe, secrets.token_hex(6))
            with open(os.path.join(EMP_DOC_DIR, stored), "wb") as fh:
                fh.write(pdf)
            conn.execute(
                "INSERT INTO employee_docs (employee_id, doc_type, title, stored_name, content_type, uploaded_by) "
                "VALUES (?,?,?,?,?,?)",
                (emp_id, "consentimiento", "Consentimiento firmado (%s)" % version,
                 stored, "application/pdf", session.get("username")))
            conn.commit()
        conn.close()
    except Exception:
        log.warning("consent receipt generation failed", exc_info=True)


def _registration_enabled() -> bool:
    return get_setting("registration_enabled", "1") in ("1", "true", "True", "on")


def _site_base() -> str:
    """Public base URL for links in emails. Prefer an explicit setting, else
    derive from the request Host (forwarded through cloudflared) over https."""
    base = (get_setting("site_url", "") or "").strip().rstrip("/")
    if base:
        return base
    host = request.headers.get("X-Forwarded-Host") or request.host
    return f"https://{host}"


def _reg_locked(ip, now):
    cutoff = now - timedelta(minutes=REG_WINDOW)
    _reg_attempts[ip] = [t for t in _reg_attempts.get(ip, []) if t > cutoff]
    return len(_reg_attempts.get(ip, [])) >= REG_MAX


@bp.route("/register", methods=["GET", "POST"])
def register():
    if not _registration_enabled():
        flash(_T("reg_disabled", "Self-registration is currently disabled."), "danger")
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        ip  = _client_ip()
        now = datetime.now()
        if _reg_locked(ip, now):
            flash(_T("reg_throttled", "Too many registration attempts. Please try again later."), "danger")
            return render_template("register.html"), 429

        first_name = (request.form.get("first_name") or "").strip()
        last_name  = (request.form.get("last_name") or "").strip()
        email    = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        confirm  = request.form.get("confirm") or ""
        full_name = (first_name + " " + last_name).strip()

        def _again():
            return render_template("register.html", email=email,
                                   first_name=first_name, last_name=last_name)

        # Validation
        if not first_name or not last_name:
            flash(_T("reg_name_required", "Please enter your first and last name."), "danger")
            return _again()
        if not EMAIL_RE.match(email):
            flash(_T("reg_bad_email", "Please enter a valid email address."), "danger")
            return _again()
        if len(password) < 8:
            flash(_T("reg_short_pw", "Password must be at least 8 characters."), "danger")
            return _again()
        if password != confirm:
            flash(_T("reg_pw_mismatch", "Passwords do not match."), "danger")
            return _again()

        _reg_attempts.setdefault(ip, []).append(now)
        token = secrets.token_urlsafe(32)

        conn = get_conn()
        try:
            conn.execute(
                "INSERT INTO accounts (username, password_hash, role, active, "
                "email, email_verified, verify_token, created_at, full_name) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (email, generate_password_hash(password), "viewer", 0,
                 email, 0, token, now.strftime("%Y-%m-%d %H:%M:%S"), full_name))
            conn.commit()
        except sqlite3.IntegrityError:
            conn.close()
            # Do not reveal whether the email already exists — generic message.
            flash(_T("reg_maybe_exists", "If that email is new, your request has been received. "
                     "Check your inbox to verify it."), "success")
            return redirect(url_for("auth.login"))
        conn.close()

        log.info(f"[AUTH] registration ip={ip} email={email!r} (pending approval)")

        # Send verification / welcome email (best-effort), in the language the
        # registrant is using on the site.
        try:
            from services.mailer import send_email, build_branded_email
            T = getattr(g, "T", {}) or {}

            def _t(key, fallback):
                return (T.get(key, fallback) if hasattr(T, "get") else fallback)

            verify_url = f"{_site_base()}{url_for('auth.verify', token=token)}"
            html, text, inline = build_branded_email(
                heading=_t("email_welcome_heading", "Welcome! Please verify your email"),
                paragraphs=[
                    _t("email_welcome_p1", "An account was created for <b>{email}</b>.").replace("{email}", email),
                    _t("email_welcome_p2", "Confirm your email address by clicking the button below."),
                ],
                cta_label=_t("email_verify_cta", "Verify my email"),
                cta_url=verify_url,
                footer=_t("email_welcome_footer",
                          "After verifying, an administrator must approve your account "
                          "before you can sign in."),
            )
            send_email(email, _t("email_verify_subject", "Verify your account"),
                       html, text, inline_images=inline)

            # Notify the admin that an approval is waiting (best-effort).
            admin_to = get_setting("report_recipient", "") or get_setting("smtp_sender", "")
            if admin_to:
                a_html, a_text, a_inline = build_branded_email(
                    heading=_t("email_admin_heading", "New account awaiting approval"),
                    paragraphs=[
                        _t("email_admin_p1", "<b>{email}</b> has registered and is waiting for your approval.").replace("{email}", (f"{full_name} ({email})" if full_name else email)),
                        _t("email_admin_p2", "Open <b>Accounts</b> to approve, set a role, or reject the request."),
                    ],
                    cta_label=_t("email_admin_cta", "Review in Accounts"),
                    cta_url=f"{_site_base()}{url_for('accounts.accounts_list')}",
                    footer=_t("email_admin_footer", "You're receiving this because you're an administrator."),
                )
                send_email(admin_to, _t("email_admin_subject", "New account awaiting approval"),
                           a_html, a_text, inline_images=a_inline)
        except Exception as e:
            log.error(f"[AUTH] registration email error: {e}")

        flash(_T("reg_created", "Account created. Check your email to verify it — then an "
                 "administrator will approve your access."), "success")
        return redirect(url_for("auth.login"))

    return render_template("register.html")


@bp.route("/verify/<token>")
def verify(token):
    if not token or len(token) < 10:
        flash(_T("verify_invalid", "Invalid verification link."), "danger")
        return redirect(url_for("auth.login"))
    conn = get_conn()
    acct = conn.execute(
        "SELECT id, email_verified FROM accounts WHERE verify_token=?", (token,)
    ).fetchone()
    if not acct:
        conn.close()
        flash(_T("verify_used", "This verification link is invalid or has already been used."), "danger")
        return redirect(url_for("auth.login"))
    conn.execute(
        "UPDATE accounts SET email_verified=1, verify_token=NULL WHERE id=?",
        (acct["id"],))
    conn.commit()
    conn.close()
    flash(_T("verify_ok", "Email verified. An administrator will review and approve your "
             "account shortly."), "success")
    return redirect(url_for("auth.login"))


@bp.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))
