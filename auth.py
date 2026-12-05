"""Accounts, sessions, CSRF and login throttling. Accounts live in the database
(users table, password hashes only); each belongs to one business (org).
"""

import functools
import os
import secrets
import time

from flask import abort, flash, jsonify, make_response, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import db

MIN_PASSWORD = 10
MAX_FAILURES = 5             # failed logins allowed per IP ...
MAX_FAILURES_PER_EMAIL = 10  # ... and per account, whatever IPs they come from ...
FAILURE_WINDOW_S = 10 * 60   # ... in this many seconds
_failures: dict[str, list[float]] = {}

# Checked when the email is unknown, so a wrong email takes as long as a wrong password.
_DUMMY_HASH = generate_password_hash(secrets.token_hex(16))


def hash_password(password: str) -> str:
    return generate_password_hash(password)


def verify(email: str, password: str):
    """Returns the user row if the email and password match, else None."""
    user = db.user_by_email(email)
    if user is None:
        check_password_hash(_DUMMY_HASH, password)
        return None
    ok = check_password_hash(user["password_hash"], password)
    return user if ok and not user["disabled"] else None


# ---------- throttling ----------

# Railway's proxy puts the visitor's address in X-Real-IP (and visitors can't set it).
TRUST_X_REAL_IP = bool(os.environ.get("RAILWAY_ENVIRONMENT_NAME") or os.environ.get("TRUST_X_REAL_IP"))


def _client_ip() -> str:
    if TRUST_X_REAL_IP and request.headers.get("X-Real-IP"):
        return request.headers["X-Real-IP"]
    return request.remote_addr or "?"


def _recent(key: str) -> int:
    now = time.time()
    _failures[key] = [t for t in _failures.get(key, []) if now - t < FAILURE_WINDOW_S]
    return len(_failures[key])


def too_many_failures(email: str) -> bool:
    return (_recent("ip:" + _client_ip()) >= MAX_FAILURES
            or _recent("email:" + email.strip().lower()) >= MAX_FAILURES_PER_EMAIL)


def record_failure(email: str) -> None:
    for key in ("ip:" + _client_ip(), "email:" + email.strip().lower()):
        _failures.setdefault(key, []).append(time.time())


def over_limit(action: str, limit: int) -> bool:
    """Counts one use of an action (e.g. "forgot") from this IP; True once it passes the limit in the window."""
    key = f"{action}:{_client_ip()}"
    over = _recent(key) >= limit
    _failures.setdefault(key, []).append(time.time())
    return over


def clear_failures() -> None:
    _failures.pop("ip:" + _client_ip(), None)


# ---------- sessions ----------

def log_in(user, remember: bool = True) -> None:
    """remember=True keeps the login for 30 days; False ends it when the browser closes."""
    session.clear()  # new session on login
    session.permanent = remember
    session["user"] = user["email"]
    session["uid"] = user["id"]
    session["org"] = user["org_id"]
    session["csrf"] = secrets.token_urlsafe(32)
    session["demo"] = bool(db.org(user["org_id"])["is_demo"])
    session["role"] = user["role"] or "owner"
    db.touch_login(user["id"])


def role() -> str:
    return session.get("role") or "owner"


def is_owner() -> bool:
    return role() != "driver"


def owner_required(view):
    """Pages only the business owner uses (fleet setup, reports, team, account)."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not (current_user() and current_org()):
            return login_required(view)(*args, **kwargs)
        if not is_owner():
            if request.path.startswith("/api/"):
                return jsonify({"error": "Only the account owner can do that."}), 403
            flash("Only the account owner can open that page.")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


def is_demo_session() -> bool:
    return bool(session.get("demo"))


def log_out() -> None:
    session.clear()


def current_user() -> str | None:
    return session.get("user")


def current_org() -> int | None:
    return session.get("org")


def safe_next(target: str | None) -> str:
    """Only follow ?next= to a path on this site, never to another domain."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("dashboard")


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if current_user() and current_org():
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify({"error": "Your session ended. Reload the page and log in."}), 401
        return redirect(url_for("login", next=request.full_path.rstrip("?")))
    return wrapped


# ---------- CSRF ----------

def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def check_csrf() -> None:
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
    expected = session.get("csrf", "")
    if not expected or not secrets.compare_digest(sent, expected):
        message = "Form expired. Reload the page and try again."
        if request.path.startswith("/api/"):
            abort(make_response(jsonify({"error": message}), 400))
        abort(400, message)
