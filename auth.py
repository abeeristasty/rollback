"""Login for the portal: email + password accounts, session cookie, CSRF, throttling.

Accounts come from two places, merged:
  - users.json in STATE_DIR (default data/, gitignored), written by `flask --app app add-user EMAIL`
  - the PORTAL_USERS env var, a JSON object {"email": "<password hash>"}, for Render,
    whose disk is wiped on every deploy.
Only password hashes are stored, never passwords.
"""

import functools
import json
import os
import secrets
import time
from pathlib import Path

from flask import abort, jsonify, make_response, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

# STATE_DIR (e.g. /data, a mounted volume) holds files the app writes; defaults to ./data.
STATE_DIR = Path(os.environ.get("STATE_DIR") or Path(__file__).parent / "data")
USERS_FILE = STATE_DIR / "users.json"

MAX_FAILURES = 5             # failed logins allowed per IP ...
MAX_FAILURES_PER_EMAIL = 10  # ... and per account, whatever IPs they come from ...
FAILURE_WINDOW_S = 10 * 60   # ... in this many seconds
_failures: dict[str, list[float]] = {}

# A real hash of a random string: checked when the email is unknown, so a wrong email
# takes as long as a wrong password and doesn't reveal which emails have accounts.
_DUMMY_HASH = generate_password_hash(secrets.token_hex(16))


# ---------- accounts ----------

def load_users() -> dict[str, str]:
    users: dict[str, str] = {}
    if USERS_FILE.exists():
        users.update(json.loads(USERS_FILE.read_text()))
    env = os.environ.get("PORTAL_USERS", "").strip()
    if env:
        users.update(json.loads(env))
    return {email.strip().lower(): h for email, h in users.items()}


def save_user(email: str, password: str) -> str:
    """Add or update an account in data/users.json. Returns the stored hash."""
    email = email.strip().lower()
    users = json.loads(USERS_FILE.read_text()) if USERS_FILE.exists() else {}
    users[email] = generate_password_hash(password)
    USERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    USERS_FILE.write_text(json.dumps(users, indent=2) + "\n")
    return users[email]


def verify(email: str, password: str) -> bool:
    stored = load_users().get(email.strip().lower())
    if stored is None:
        check_password_hash(_DUMMY_HASH, password)
        return False
    return check_password_hash(stored, password)


# ---------- throttling ----------

def _client_ip() -> str:
    # Behind Render's proxy, app.py's ProxyFix sets remote_addr from the proxy's own
    # X-Forwarded-For entry; a visitor-supplied header can't change it.
    return request.remote_addr or "?"


def _recent(key: str) -> int:
    now = time.time()
    _failures[key] = [t for t in _failures.get(key, []) if now - t < FAILURE_WINDOW_S]
    return len(_failures[key])


def too_many_failures(email: str) -> bool:
    # Per-account limit too, so the lockout holds even if a proxy hides visitors' real IPs.
    return (_recent("ip:" + _client_ip()) >= MAX_FAILURES
            or _recent("email:" + email.strip().lower()) >= MAX_FAILURES_PER_EMAIL)


def record_failure(email: str) -> None:
    for key in ("ip:" + _client_ip(), "email:" + email.strip().lower()):
        _failures.setdefault(key, []).append(time.time())


def clear_failures() -> None:
    _failures.pop("ip:" + _client_ip(), None)


# ---------- sessions ----------

def log_in(email: str) -> None:
    session.clear()  # new session id on login
    session.permanent = True
    session["user"] = email.strip().lower()
    session["csrf"] = secrets.token_urlsafe(32)


def log_out() -> None:
    session.clear()


def current_user() -> str | None:
    return session.get("user")


def safe_next(target: str | None) -> str:
    """Only follow ?next= to a path on this site, never to another domain."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("dashboard")


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if current_user():
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify({"flagged": True, "error": "Your session ended. Reload the page and log in."}), 401
        return redirect(url_for("login", next=request.full_path.rstrip("?")))
    return wrapped


# ---------- CSRF ----------

def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def check_csrf() -> None:
    """Every POST must carry the session's token, in the form or an X-CSRF-Token header."""
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
    expected = session.get("csrf", "")
    if not expected or not secrets.compare_digest(sent, expected):
        message = "Form expired. Reload the page and try again."
        if request.path.startswith("/api/"):
            abort(make_response(jsonify({"flagged": True, "error": message}), 400))
        abort(400, message)
