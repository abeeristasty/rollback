import csv
import hashlib
import io
import json
import zipfile
import os
import secrets
import sys
import time
import math
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import click
from dotenv import load_dotenv
from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

import ai_report  # noqa: E402  (imports below read env set by load_dotenv)
import auth  # noqa: E402
import db  # noqa: E402
import demo  # noqa: E402
import irs  # noqa: E402
import mailer  # noqa: E402
import maps  # noqa: E402
import vin as vinlib  # noqa: E402

app = Flask(__name__)


def _flag(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else v.strip().lower() in ("1", "true", "yes")


ON_RAILWAY = bool(os.environ.get("RAILWAY_ENVIRONMENT_NAME"))
ON_RENDER = bool(os.environ.get("RENDER"))
PRODUCTION = ON_RAILWAY or ON_RENDER or _flag("PRODUCTION")
ALLOW_SIGNUP = _flag("ALLOW_SIGNUP", True)
DEMO_MODE = _flag("DEMO_MODE", not PRODUCTION)   # the "Try the demo fleet" button

# Behind Railway/Render's proxy: trust its X-Forwarded-Proto so URLs and cookies use https.
_hops = int(os.environ.get("PROXY_HOPS") or (1 if (ON_RAILWAY or ON_RENDER or _flag("BEHIND_PROXY")) else 0))
if _hops:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_hops, x_proto=_hops, x_host=_hops)

secret = os.environ.get("SECRET_KEY")
if not secret:
    if PRODUCTION:
        sys.exit("SECRET_KEY is not set. Add a long random string in your host's variables.")
    key_file = db.STATE_DIR / ".secret_key"   # local only: made once, kept in gitignored data/
    if not key_file.exists():
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(secrets.token_hex(32))
        key_file.chmod(0o600)
    secret = key_file.read_text().strip()

app.config.update(
    SECRET_KEY=secret,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=PRODUCTION,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),   # "Keep me logged in"
    MAX_CONTENT_LENGTH=10 * 1024 * 1024,             # photo uploads (the browser shrinks them first)
)

APP_NAME = "Rollback"
TABS = [
    {"endpoint": "dashboard", "label": "Home", "icon": "home"},
    {"endpoint": "plan", "label": "Log a trip", "icon": "map"},
    {"endpoint": "trip_list", "label": "Trips", "icon": "list"},
    {"endpoint": "vehicle_list", "label": "Fleet", "icon": "truck"},
    {"endpoint": "team", "label": "Drivers", "icon": "users"},
    {"endpoint": "reports", "label": "IRS reports", "icon": "file"},
    {"endpoint": "settings", "label": "Settings", "icon": "gear"},
]

DRIVER_TABS = [
    {"endpoint": "dashboard", "label": "Home", "icon": "home"},
    {"endpoint": "plan", "label": "Log a trip", "icon": "map"},
    {"endpoint": "trip_list", "label": "My trips", "icon": "list"},
    {"endpoint": "reimbursements", "label": "Reimbursement", "icon": "file"},
    {"endpoint": "settings", "label": "Settings", "icon": "gear"},
]

# Phones get a five-slot tab bar; the rest goes under "More".
OWNER_MOBILE = ["dashboard", "trip_list", "plan", "team"]
DRIVER_MOBILE = ["dashboard", "trip_list", "plan", "reimbursements"]

db.init_db()
app.teardown_appcontext(db.close_db)


def org_id() -> int:
    return auth.current_org()


def my_driver() -> str | None:
    """None for the owner (sees every trip); the driver's email for a driver (sees only their own)."""
    return None if auth.is_owner() else auth.current_user()


def my_trip(trip_id: int):
    t = db.trip(org_id(), trip_id) or abort(404)
    if my_driver() and t["driver"] != my_driver():
        abort(404)
    return t


@app.context_processor
def portal_context():
    o = db.org(org_id()) if auth.current_org() else None
    return {
        "app_name": APP_NAME,
        "business_name": o["name"] if o else "",
        "is_demo": bool(o and o["is_demo"]),
        "tabs": TABS if auth.is_owner() else DRIVER_TABS,
        "mobile_tabs": _mobile_tabs()[0],
        "more_tabs": _mobile_tabs()[1],
        "pending_count": len(db.pending_drivers(org_id())) if (o and auth.is_owner()) else 0,
        "is_owner": auth.is_owner(),
        "current_user": auth.current_user(),
        "csrf_token": auth.csrf_token,
        "sources": db.SOURCES,
        "demo_mode": DEMO_MODE,
        "allow_signup": ALLOW_SIGNUP,
    }


def _mobile_tabs() -> tuple[list, list]:
    tabs = TABS if auth.is_owner() else DRIVER_TABS
    keep = OWNER_MOBILE if auth.is_owner() else DRIVER_MOBILE
    by = {t["endpoint"]: t for t in tabs}
    return [by[e] for e in keep if e in by], [t for t in tabs if t["endpoint"] not in keep]


@app.template_filter("money")
def money(x):
    return "—" if x is None else f"${x:,.2f}"


@app.template_filter("mi")
def mi(x):
    if x is None:
        return "—"
    return f"{x:,.1f}" if abs(x - round(x)) > 0.05 else f"{round(x):,}"


@app.template_filter("short")
def short_place(s):
    return (s or "").split(",")[0]


@app.before_request
def csrf_protect():
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        auth.check_csrf()


@app.before_request
def load_signed_in_user():
    """Re-read the account on every request: a removed driver is logged out at once, and a role change applies."""
    if not session.get("uid") or request.endpoint == "static":
        return None
    u = db.user(session["uid"])
    if not u or u["disabled"]:
        auth.log_out()
        if request.path.startswith("/api/"):
            return jsonify({"error": "Your session ended. Reload the page and log in."}), 401
        flash("Your access to this business was removed. Ask the owner if that's a mistake.")
        return redirect(url_for("login"))
    session["role"] = u["role"] or "owner"
    if u["role"] == "driver" and not u["approved"] and request.endpoint not in WAITING_OK:
        if request.path.startswith("/api/"):
            return jsonify({"error": "The owner hasn't approved your account yet."}), 403
        return redirect(url_for("waiting"))
    return None


# The demo is shared by everyone who clicks it, so actions that would take its sample data away from
# the next visitor (or spend the server's AI credit) are read-only there.
DEMO_READONLY = {"approve_driver", "decline_driver", "revoke_invite", "remove_member", "restore_member",
                 "reset_member", "stop_recurring", "file_delete", "new_join_code", "generate_ai_report",
                 "save_letter_details", "delete_account", "delete_incident"}


@app.before_request
def keep_demo_intact():
    if request.method == "POST" and request.endpoint in DEMO_READONLY and auth.is_demo_session():
        msg = ("The demo shows a sample report. In your own account, Generate writes a fresh one with AI."
               if request.endpoint == "generate_ai_report" else
               "The shared demo keeps its sample data as it is. Create your own account to try that for real.")
        flash(msg)
        back = request.referrer or url_for("dashboard")
        return redirect(back)
    return None


# Pages a driver can open while the owner hasn't approved them yet.
WAITING_OK = {"waiting", "logout", "legal", "static", "manifest", "service_worker", "apple_touch_icon", "offline",
              "verify_pending", "verify_resend", "verify_email", "healthz", "login", "signup"}


# Pages an account whose email isn't verified yet can still open.
UNVERIFIED_OK = {"verify_pending", "verify_resend", "verify_email", "logout", "login", "signup", "healthz", "static",
                 "legal", "join", "forgot_password", "reset_password", "manifest", "service_worker",
                 "apple_touch_icon", "offline"}


@app.before_request
def require_verified_email():
    if not mailer.enabled() or request.endpoint in UNVERIFIED_OK or not session.get("uid"):
        return None
    if auth.is_demo_session() or session.get("verified"):
        return None
    u = db.user(session["uid"])
    if u and u["email_verified_at"]:
        session["verified"] = True
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "Verify your email first."}), 403
    return redirect(url_for("verify_pending"))


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(self)")
    if auth.current_user():
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.errorhandler(404)
def not_found(_e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Not found."}), 404
    return render_template("error.html", code=404, message="That page doesn't exist, or it belongs to another account."), 404


@app.errorhandler(500)
def server_error(_e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Something went wrong on our side."}), 500
    return render_template("error.html", code=500, message="Something went wrong on our side. Try again in a moment."), 500


def _year_arg() -> int:
    y = request.args.get("year", "")
    return int(y) if y.isdigit() and 2000 <= int(y) <= 2100 else date.today().year


def _int(value, field: str, errors: list, required: bool = True, minimum: int = 0) -> int | None:
    value = str(value or "").replace(",", "").strip()
    if not value:
        if required:
            errors.append(f"{field} is required.")
        return None
    if not value.isdigit():
        errors.append(f"{field} must be a whole number.")
        return None
    n = int(value)
    if n < minimum:
        errors.append(f"{field} must be at least {minimum}.")
    return n


def _float(value, field: str, errors: list) -> float | None:
    value = str(value or "").replace(",", "").strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        errors.append(f"{field} must be a number.")
        return None


def _latlng(prefix: str, errors: list, label: str) -> tuple[float, float] | None:
    try:
        p = (float(request.form.get(prefix + "_lat")), float(request.form.get(prefix + "_lng")))
        if not (-90 <= p[0] <= 90 and -180 <= p[1] <= 180):
            raise ValueError
        return p
    except (TypeError, ValueError):
        errors.append(f"Pick the {label} from the search results or on the map.")
        return None


def _with_value(trips):
    return [dict(t, value=irs.trip_value(t, t["vehicle_kind"])) for t in trips]


# ---------- sign-up, login, demo ----------

def _email_ok(email: str) -> bool:
    return "@" in email and "." in email.split("@")[-1] and len(email) <= 200 and " " not in email


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if not ALLOW_SIGNUP:
        abort(404)
    if request.method != "POST":
        # Always show the form, even from inside the demo; signing up logs that session out.
        return render_template("signup.html", form={}, errors=[], signed_in_as=auth.current_user())
    f = request.form
    role = "driver" if f.get("role") == "driver" else "owner"
    email, business = f.get("email", "").strip().lower(), f.get("business_name", "").strip()[:120]
    password = f.get("password", "")
    errors = []
    join_org = None
    if role == "owner" and not business:
        errors.append("Enter your business name.")
    if role == "driver":
        if not f.get("name", "").strip():
            errors.append("Enter your name, so the owner knows who's asking to join.")
        code = _clean_code(f.get("join_code", ""))
        if auth.over_limit("join-code", 15):
            errors.append("Too many tries. Wait 10 minutes and try again.")
        else:
            join_org = db.org_by_join_code(code) if code else None
            if not join_org or join_org["is_demo"]:
                errors.append("That join code doesn't match a business. Ask the owner for the code on their Drivers tab.")
    if not _email_ok(email):
        errors.append("Enter a valid email address.")
    if len(password) < auth.MIN_PASSWORD:
        errors.append(f"Use a password of at least {auth.MIN_PASSWORD} characters.")
    if password != f.get("password2", ""):
        errors.append("The two passwords don't match.")
    if not errors and db.user_by_email(email):
        errors.append("There's already an account with that email. Log in instead.")
    if errors:
        return render_template("signup.html", form=f, errors=errors, signed_in_as=auth.current_user()), 400
    if role == "driver":
        uid = db.create_user(join_org["id"], email, auth.hash_password(password), role="driver",
                             name=f.get("name", ""), approved=False)
        if not mailer.enabled():
            db.mark_verified(uid)
        auth.log_in(db.user(uid), remember=bool(f.get("remember")))
        if mailer.enabled():
            _send_verification(db.user(uid))
        return redirect(url_for("waiting"))
    oid = db.create_org(business)
    uid = db.create_user(oid, email, auth.hash_password(password))
    if not mailer.enabled():
        db.mark_verified(uid)
    auth.log_in(db.user_by_email(email), remember=bool(f.get("remember")))
    if mailer.enabled():
        _send_verification(db.user(uid))
        return redirect(url_for("verify_pending"))
    flash(f"Welcome to {APP_NAME}. Add a vehicle or log your first trip, in whatever order suits you.")
    return redirect(url_for("dashboard"))


# ---------- email verification (on when an email service is configured; see mailer.py) ----------

VERIFY_MAX_AGE = 3 * 24 * 3600  # links work for 3 days
RESEND_GAP = 60  # seconds between verification emails per account


def _verify_signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(app.secret_key, salt="rollback-verify-email")


def _send_verification(u) -> bool:
    """Email the link. Returns False (and flashes why) if it couldn't be sent."""
    token = _verify_signer().dumps({"uid": u["id"], "email": u["email"]})
    link = url_for("verify_email", token=token, _external=True)
    text = (f"Confirm your email for {APP_NAME}:\n\n{link}\n\n"
            "The link works for 3 days. If you didn't sign up, ignore this email.")
    html = render_template("email_verify.html", link=link)
    try:
        mailer.send(u["email"], f"Confirm your email for {APP_NAME}", text, html)
    except mailer.MailError as e:
        flash(f"We couldn't send the email: {e} Try again in a minute.")
        return False
    session["verify_sent_at"] = int(time.time())
    return True


@app.get("/verify")
def verify_pending():
    u = db.user(session["uid"]) if session.get("uid") else None
    if not u:
        return redirect(url_for("login"))
    if u["email_verified_at"] or not mailer.enabled():
        return redirect(url_for("dashboard"))
    wait = max(0, RESEND_GAP - (int(time.time()) - session.get("verify_sent_at", 0)))
    return render_template("verify.html", email=u["email"], wait=wait)


@app.post("/verify/resend")
def verify_resend():
    u = db.user(session["uid"]) if session.get("uid") else None
    if not u:
        return redirect(url_for("login"))
    if not u["email_verified_at"] and mailer.enabled():
        if int(time.time()) - session.get("verify_sent_at", 0) < RESEND_GAP:
            flash("We just sent one. Give it a minute (and check spam).")
        elif _send_verification(u):
            flash(f"Sent a new link to {u['email']}.")
    return redirect(url_for("verify_pending"))


@app.get("/verify/<token>")
def verify_email(token):
    try:
        data = _verify_signer().loads(token, max_age=VERIFY_MAX_AGE)
    except SignatureExpired:
        flash("That link has expired. We can send you a new one.")
        return redirect(url_for("verify_pending") if session.get("uid") else url_for("login"))
    except BadSignature:
        abort(404)
    u = db.user(int(data.get("uid", 0)))
    if not u or u["email"] != data.get("email"):
        abort(404)
    db.mark_verified(u["id"])
    if session.get("uid") == u["id"]:
        session["verified"] = True
        flash("Email confirmed. You're all set.")
        return redirect(url_for("dashboard"))
    flash("Email confirmed. Log in to continue.")
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = auth.safe_next(request.args.get("next"))
    if auth.current_user() and not auth.is_demo_session():
        return redirect(next_url)
    ctx = {"next_url": next_url, "in_demo": auth.is_demo_session()}
    if request.method != "POST":
        return render_template("login.html", **ctx)
    email = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    if auth.too_many_failures(email):
        return render_template("login.html", email=email,
                               error="Too many attempts. Wait 10 minutes and try again.", **ctx), 429
    user = auth.verify(email, password)
    if not user:
        auth.record_failure(email)
        return render_template("login.html", email=email, error="Wrong email or password.", **ctx), 401
    auth.clear_failures()
    auth.log_in(user, remember=bool(request.form.get("remember")))
    return redirect(next_url)


@app.post("/demo")
def demo_login():
    if not DEMO_MODE:
        abort(404)
    auth.log_in(demo.ensure_demo(), remember=False)
    return redirect(url_for("dashboard"))


@app.post("/logout")
def logout():
    auth.log_out()
    return redirect(url_for("login"))


# ---------- onboarding: register the fleet by VIN ----------

@app.get("/onboarding")
@auth.owner_required
def onboarding():
    return render_template("onboarding.html", vehicles=db.vehicles(org_id(), include_inactive=True))


@app.post("/onboarding/done")
@auth.owner_required
def onboarding_done():
    if not db.vehicles(org_id()):
        flash("Add at least one vehicle first.")
        return redirect(url_for("onboarding"))
    db.update_org(org_id(), onboarded=1)
    flash("Fleet saved.")
    return redirect(url_for("dashboard"))


@app.get("/api/vin/<raw>")
@auth.owner_required
def api_vin(raw):
    v = vinlib.clean(raw)
    probs = vinlib.problems(v)
    if probs:
        return jsonify({"vin": v, "error": probs[0]}), 400
    d = vinlib.decode(v)
    return jsonify({"vin": v, "check_digit_ok": vinlib.check_digit_ok(v), **d,
                    "already": bool(db.vehicle_by_vin(org_id(), v))})


@app.post("/fleet/vin")
@auth.owner_required
def add_by_vin():
    back = url_for("onboarding") if request.form.get("from") == "onboarding" else url_for("vehicle_list")
    v = vinlib.clean(request.form.get("vin", ""))
    probs = vinlib.problems(v)
    if probs:
        flash(f"{v or 'That VIN'}: {probs[0]}")
        return redirect(back)
    if db.vehicle_by_vin(org_id(), v):
        flash(f"{v} is already in your fleet.")
        return redirect(back)
    d = vinlib.decode(v)
    errors: list[str] = []
    name = request.form.get("name", "").strip()[:80]
    if not name:
        name = " ".join(x for x in (d.get("model_year"), d.get("make"), d.get("model")) if x) or f"Vehicle {v[-6:]}"
    placed = request.form.get("placed_in_service") or None
    try:
        placed = date.fromisoformat(placed).isoformat() if placed else None
    except ValueError:
        placed = None
    data = {
        "name": name, "vin": v, "make": d.get("make", ""), "model": d.get("model", ""),
        "model_year": d.get("model_year", ""), "body_class": d.get("body_class", ""), "gvwr": d.get("gvwr", ""),
        "plate": request.form.get("plate", "").strip()[:20], "kind": d.get("kind") or "van",
        "placed_in_service": placed,
    }
    vid = db.save_vehicle(org_id(), data)
    odo = _int(request.form.get("odometer"), "Odometer", errors, required=False)
    if odo is not None:
        db.save_vehicle_year(vid, date.today().year, odo, None)
    msg = f"Added {name}"
    if not d:
        msg += " (we couldn't look up the details right now; add make and model later)"
    elif not d.get("found"):
        msg += " (we couldn't find this VIN; check it)"
    elif not vinlib.check_digit_ok(v):
        msg += " (its check digit doesn't match: double-check the VIN)"
    flash(msg + ".")
    return redirect(back)


# ---------- home: a gallery of saved routes, vehicles and tools ----------

WEEKDAYS = ["Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays"]
ROUND_TRIP = " (round trip)"


def _route_icon(olat, olng, dlat, dlng, seed: int) -> dict:
    """Points for the little route drawing on a tile (64x64 box): start, end and a curve control."""
    dx = (dlng - olng) * math.cos(math.radians((olat + dlat) / 2))
    dy = dlat - olat
    n = math.hypot(dx, dy) or 1.0
    ux, uy = dx / n, -dy / n  # screen y points down
    ox, oy, ex, ey = 32 - 17 * ux, 32 - 17 * uy, 32 + 17 * ux, 32 + 17 * uy
    bend = 10 if seed % 2 else -10
    return {"ox": round(ox, 1), "oy": round(oy, 1), "ex": round(ex, 1), "ey": round(ey, 1),
            "cx": round(32 - uy * bend, 1), "cy": round(32 + ux * bend, 1)}


def saved_routes(oid: int, limit: int = 60, driver: str | None = None) -> list[dict]:
    """Every distinct route the business has driven, most used first. Saved automatically:
    each logged trip with map points adds to (or creates) a route."""
    today = date.today()
    groups: dict[tuple, dict] = {}
    for t in db.trips(oid, limit=3000, driver=driver):
        if t["dest_lat"] is None or t["origin_lat"] is None:
            continue
        rt = t["destination"].endswith(ROUND_TRIP)
        key = (round(t["origin_lat"], 3), round(t["origin_lng"], 3), round(t["dest_lat"], 3),
               round(t["dest_lng"], 3), rt)
        g = groups.get(key)
        if g is None:  # trips come newest first, so the first one seen sets the defaults
            dest = t["destination"][: -len(ROUND_TRIP)] if rt else t["destination"]
            one_way = t["route_miles"] or t["miles"] or 0
            g = groups[key] = {
                "trip_id": t["id"], "origin": t["origin"], "destination": dest, "round_trip": rt,
                "origin_lat": t["origin_lat"], "origin_lng": t["origin_lng"],
                "dest_lat": t["dest_lat"], "dest_lng": t["dest_lng"],
                "miles": round(one_way / 2, 1) if rt else one_way,
                "vehicle_id": t["vehicle_id"], "vehicle_name": t["vehicle_name"], "vehicle_kind": t["vehicle_kind"],
                "purpose": t["purpose"], "kind": t["kind"], "last": t["trip_date"], "count": 0, "days": [0] * 7,
            }
        g["count"] += 1
        g["days"][date.fromisoformat(t["trip_date"]).weekday()] += 1
    out = []
    for g in groups.values():
        trip_miles = g["miles"] * (2 if g["round_trip"] else 1)
        g["value"] = irs.trip_value({"kind": g["kind"], "trip_date": today.isoformat(), "status": "completed",
                                     "miles": trip_miles, "tolls_parking_cents": 0}, g["vehicle_kind"])
        top = max(range(7), key=lambda d: g["days"][d])
        g["usual"] = WEEKDAYS[top] if g["count"] >= 3 and g["days"][top] / g["count"] >= 0.4 else None
        g["today"] = bool(g["usual"]) and top == today.weekday()
        g["usual_day"] = top if g["usual"] else None
        g["icon"] = _route_icon(g["origin_lat"], g["origin_lng"], g["dest_lat"], g["dest_lng"], g["trip_id"])
        g["tone"] = sum(map(ord, g["destination"])) % 6
        g.pop("days")
        out.append(g)
    out.sort(key=lambda g: (g["today"], g["count"], g["last"]), reverse=True)
    out = out[:limit]
    # Same destination from different starting points: say where each one starts.
    names = Counter(short_place(g["destination"]) for g in out)
    for g in out:
        g["from_label"] = short_place(g["origin"]) if names[short_place(g["destination"])] > 1 else None
    return out


def _greeting() -> str:
    h = datetime.now().hour
    return "Good morning" if 5 <= h < 12 else "Good afternoon" if 12 <= h < 18 else "Good evening"


DAY_ABBR = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def ensure_recurring(oid: int, days_ahead: int = 7) -> None:
    """Turn each weekly rule into scheduled trips for the coming week. A date it already made a trip for,
    even one that was cancelled, is skipped, so cancelling one week sticks."""
    today = date.today()
    active = {v["id"] for v in db.vehicles(oid)}
    for r in db.recurring_rules(oid):
        if r["vehicle_id"] not in active:
            continue
        days = {int(x) for x in r["weekdays"].split(",") if x.strip().isdigit()}
        made = db.recurring_dates_made(r["id"])
        for i in range(days_ahead):
            d = (today + timedelta(days=i)).isoformat()
            if date.fromisoformat(d).weekday() in days and d >= r["starts_on"] and d not in made:
                try:
                    db.add_trip(oid, {"vehicle_id": r["vehicle_id"], "trip_date": d, "kind": r["kind"],
                                      "status": "planned", "miles": 0, "miles_source": "route",
                                      "route_miles": r["route_miles"], "origin": r["origin"],
                                      "destination": r["destination"], "origin_lat": r["origin_lat"],
                                      "origin_lng": r["origin_lng"], "dest_lat": r["dest_lat"],
                                      "dest_lng": r["dest_lng"], "purpose": r["purpose"], "recurring_id": r["id"]},
                                r["driver"])
                except Exception:  # another request made it at the same moment (unique per rule and day)
                    pass


def _odometer_reminders(vehicles) -> list[dict]:
    """Which Jan 1 / Dec 31 readings to ask for now. The IRS forms need each vehicle's total miles for the year."""
    today = date.today()
    wanted = []
    if today.month == 1:
        wanted += [(today.year - 1, "end", "Dec 31"), (today.year, "start", "Jan 1")]
    elif today.month == 12 and today.day >= 15:
        wanted.append((today.year, "end", "Dec 31"))
    else:
        wanted.append((today.year, "start", "Jan 1"))
    out = []
    for year, which, label in wanted:
        missing = []
        for v in vehicles:
            if v["placed_in_service"] and v["placed_in_service"][:4] > str(year):
                continue
            y = db.vehicle_year(v["id"], year)
            if not y or y[f"{which}_odometer"] is None:
                missing.append(v)
        if missing:
            out.append({"year": year, "which": which, "label": label, "vehicles": missing,
                        "urgent": which == "end" or today.month == 1})
    return out


@app.get("/")
@auth.login_required
def dashboard():
    vs = db.vehicles(org_id())
    year = date.today().year
    drv = my_driver()
    ensure_recurring(org_id())
    year_trips = db.trips(org_id(), year=year, driver=drv)
    if drv:  # a driver sees their own numbers
        report = {"summaries": [], "fleet_days": [], "hvut": []}
        totals = {"business": round(sum(t["miles"] for t in year_trips if t["kind"] == "business")),
                  "commuting": round(sum(t["miles"] for t in year_trips if t["kind"] == "commuting")),
                  "trips": len(year_trips)}
        money_back = sum(irs.trip_value(t, t["vehicle_kind"]) or 0 for t in year_trips)
    else:
        report = irs.year_report(org_id(), year)
        totals = {k: sum(s[k] for s in report["summaries"]) for k in ("business", "commuting", "trips")}
        money_back = sum(s["standard_deduction"] or 0 for s in report["summaries"])
    month = date.today().strftime("%Y-%m")
    month_trips = [t for t in year_trips if t["trip_date"].startswith(month)]
    month_value = sum(irs.trip_value(t, t["vehicle_kind"]) or 0 for t in month_trips)
    o = db.org(org_id())
    me = db.user(session["uid"])
    rules = [dict(r, days=", ".join(DAY_ABBR[int(x)] for x in r["weekdays"].split(",") if x.strip().isdigit()))
             for r in db.recurring_rules(org_id(), driver=drv)]
    return render_template("dashboard.html", year=year, report=report, totals=totals, money_back=money_back,
                           month_value=month_value, month_trips=len(month_trips),
                           routes=saved_routes(org_id(), driver=drv), upcoming=_with_value(db.upcoming(org_id(), drv)),
                           recent=_with_value(db.trips(org_id(), limit=5, driver=drv)),
                           vehicles=vs, rate=irs.rate_on(date.today().isoformat()),
                           today=date.today().isoformat(), greeting=_greeting(), rules=rules,
                           reminders=[] if drv else _odometer_reminders(vs),
                           first_name=((me["name"] if me else "") or ("" if drv else o["owner_name"]) or "").split(" ")[0])


@app.post("/recurring/new")
@auth.login_required
def new_recurring():
    t = my_trip(request.form.get("trip_id", type=int) or 0)
    if t["origin_lat"] is None or t["dest_lat"] is None:
        abort(400)
    days = sorted({int(d) for d in request.form.getlist("weekday") if d.isdigit() and 0 <= int(d) <= 6})
    if not days:
        flash("Pick at least one day of the week.")
        return redirect(url_for("dashboard"))
    vid = request.form.get("vehicle_id", type=int) or t["vehicle_id"]
    if not db.vehicle(org_id(), vid):
        vid = t["vehicle_id"]
    kind = request.form.get("kind") if request.form.get("kind") in db.KINDS else t["kind"]
    purpose = (request.form.get("purpose") or t["purpose"] or "").strip()[:500]
    if kind == "business" and len(purpose) < 3:
        flash("Add the business purpose first (the IRS asks for it).")
        return redirect(url_for("dashboard"))
    db.add_recurring(org_id(), {"vehicle_id": vid, "driver": t["driver"] if auth.is_owner() else auth.current_user(),
                                "weekdays": ",".join(map(str, days)), "kind": kind, "purpose": purpose,
                                "origin": t["origin"], "destination": t["destination"],
                                "origin_lat": t["origin_lat"], "origin_lng": t["origin_lng"],
                                "dest_lat": t["dest_lat"], "dest_lng": t["dest_lng"],
                                "route_miles": t["route_miles"] or t["miles"], "starts_on": date.today().isoformat()})
    flash(f"Repeats every {', '.join(DAY_ABBR[d] for d in days)}. Each one shows up under Scheduled a week ahead; "
          "tap Log it when it's done.")
    return redirect(url_for("dashboard"))


@app.post("/recurring/<int:rule_id>/stop")
@auth.login_required
def stop_recurring(rule_id):
    r = db.recurring_rule(org_id(), rule_id) or abort(404)
    if my_driver() and r["driver"] != my_driver():
        abort(404)
    n = db.stop_recurring(org_id(), rule_id, auth.current_user(), date.today().isoformat())
    flash("Stopped repeating." + (f" Cancelled {n} scheduled trip{'s' if n != 1 else ''}." if n else ""))
    return redirect(url_for("dashboard"))


# ---------- map: log in one click, or schedule ----------

@app.get("/api/geocode")
@auth.login_required
def api_geocode():
    try:
        return jsonify({"results": maps.geocode(request.args.get("q", ""))})
    except maps.MapError as e:
        return jsonify({"error": str(e)}), 502


@app.get("/api/suggest")
@auth.login_required
def api_suggest():
    near = None
    try:
        near = (float(request.args["lat"]), float(request.args["lng"]))
    except (KeyError, ValueError):
        pass
    try:
        return jsonify({"results": maps.suggest(request.args.get("q", ""), near)})
    except maps.MapError as e:
        return jsonify({"error": str(e)}), 502


@app.get("/api/reverse")
@auth.login_required
def api_reverse():
    try:
        lat, lng = float(request.args["lat"]), float(request.args["lng"])
        return jsonify({"label": maps.reverse(lat, lng)})
    except (KeyError, ValueError):
        return jsonify({"error": "Bad coordinates."}), 400
    except maps.MapError as e:
        return jsonify({"error": str(e)}), 502


@app.get("/api/route")
@auth.login_required
def api_route():
    try:
        a = tuple(map(float, request.args["from"].split(",")))
        b = tuple(map(float, request.args["to"].split(",")))
        r = maps.route(a, b)
    except (KeyError, ValueError):
        return jsonify({"error": "Bad coordinates."}), 400
    except maps.MapError as e:
        return jsonify({"error": str(e)}), 502
    day = request.args.get("date") or date.today().isoformat()
    rate = irs.rate_on(day) if len(day) == 10 and day[:4].isdigit() else None
    return jsonify({**r, "rate": rate, "value": round(r["miles"] * rate, 2) if rate else None})


def _last_place():
    rows = db.trips(org_id(), limit=1, driver=my_driver())
    if rows and rows[0]["dest_lat"] is not None:
        t = rows[0]
        return {"label": t["destination"], "lat": t["dest_lat"], "lng": t["dest_lng"]}
    return None


@app.route("/log", methods=["GET", "POST"])
@auth.login_required
def plan():
    vs = db.vehicles(org_id())
    if not vs and request.method != "POST":
        return render_template("plan.html", vehicles=[], today=date.today().isoformat(), start=None,
                               prefill=None, recent_places=[], default_vehicle=None, kinds=db.VEHICLE_KINDS)
    if not vs:
        flash("Add a vehicle first.")
        return redirect(url_for("plan"))
    if request.method != "POST":
        prefill = None
        src = db.trip(org_id(), request.args.get("trip", type=int) or 0)
        if src and my_driver() and src["driver"] != my_driver():
            src = None
        if src and src["dest_lat"] is not None and src["origin_lat"] is not None:
            rt = src["destination"].endswith(ROUND_TRIP)
            prefill = {"from": {"label": src["origin"], "lat": src["origin_lat"], "lng": src["origin_lng"]},
                       "to": {"label": src["destination"][: -len(ROUND_TRIP)] if rt else src["destination"],
                              "lat": src["dest_lat"], "lng": src["dest_lng"]},
                       "round_trip": rt, "purpose": src["purpose"], "kind": src["kind"],
                       "vehicle_id": src["vehicle_id"]}
        recent_places = []
        seen = set()
        recent = db.trips(org_id(), limit=60, driver=my_driver())
        # Default to the vehicle used most recently, else the first one that can use the standard rate.
        default_vehicle = recent[0]["vehicle_id"] if recent else next(
            (v["id"] for v in vs if v["kind"] in irs.STANDARD_RATE_KINDS), vs[0]["id"])
        for t in recent:
            if t["dest_lat"] is not None and t["destination"] not in seen:
                seen.add(t["destination"])
                recent_places.append({"label": t["destination"], "lat": t["dest_lat"], "lng": t["dest_lng"]})
            if len(recent_places) >= 6:
                break
        if prefill and db.vehicle(org_id(), prefill["vehicle_id"]):
            default_vehicle = prefill["vehicle_id"]
        return render_template("plan.html", vehicles=vs, today=date.today().isoformat(), prefill=prefill,
                               start=_last_place(), recent_places=recent_places, default_vehicle=default_vehicle,
                               kinds=db.VEHICLE_KINDS)
    f = request.form
    errors: list[str] = []
    action = "schedule" if f.get("action") == "schedule" else "log"
    vid = _int(f.get("vehicle_id"), "Vehicle", errors)
    if vid is not None and not db.vehicle(org_id(), vid):
        errors.append("Pick a vehicle.")
    kind = f.get("kind", "business")
    if kind not in db.KINDS:
        errors.append("Pick business, commuting or personal.")
    purpose = f.get("purpose", "").strip()[:500]
    if kind == "business" and len(purpose) < 3:
        errors.append("Add the business purpose (the IRS asks for it), e.g. “Deliver order to Acme”.")
    day = None
    try:
        day = date.fromisoformat(f.get("trip_date", ""))
    except ValueError:
        errors.append("Pick a date.")
    a = _latlng("origin", errors, "starting point")
    b = _latlng("dest", errors, "destination")
    route = None
    if a and b:
        try:
            route = maps.route(a, b)  # recomputed here, so miles can't be changed in the browser
        except maps.MapError as e:
            errors.append(str(e))
    if day and action == "log" and day > date.today():
        errors.append("That date is in the future. Use Schedule instead.")
    if day and action == "schedule" and day < date.today():
        errors.append("That date has passed. Use Log trip to record it.")
    if errors:
        for e in errors:
            flash(e)
        return redirect(url_for("plan"))
    tolls = _float(f.get("tolls_parking"), "Tolls & parking", [])
    data = dict(vehicle_id=vid, trip_date=day.isoformat(), kind=kind, purpose=purpose,
                origin=f.get("origin", "").strip()[:200] or f"{a[0]:.5f}, {a[1]:.5f}",
                destination=f.get("destination", "").strip()[:200] or f"{b[0]:.5f}, {b[1]:.5f}",
                origin_lat=a[0], origin_lng=a[1], dest_lat=b[0], dest_lng=b[1], route_miles=route["miles"],
                miles_source="route", tolls_parking_cents=round((tolls or 0) * 100) if (tolls or 0) > 0 else 0)
    if f.get("round_trip"):
        data["miles"] = data["route_miles"] = round(route["miles"] * 2, 1)
        data["destination"] = data["destination"] + " (round trip)"
    if action == "log":
        data.update(status="completed", miles=data.get("miles") or route["miles"])
        new_id = db.add_trip(org_id(), data, auth.current_user())
        up = _upload()
        if up:
            db.add_attachment(org_id(), "receipt", up[1], up[0], auth.current_user(), trip_id=new_id, label="Receipt")
        v = db.vehicle(org_id(), vid)
        value = irs.trip_value(dict(data, status="completed"), v["kind"])
        flash(f"Logged {mi(data['miles'])} {kind} miles" + (f": {money(value)} back." if value else "."))
        return redirect(url_for("dashboard"))
    data.update(status="planned", miles=0)
    db.add_trip(org_id(), data, auth.current_user())
    flash(f"Scheduled for {day.strftime('%a %b %d').replace(' 0', ' ')}. Tap Log it when it's done.")
    return redirect(url_for("dashboard"))


@app.post("/trips/<int:trip_id>/complete")
@auth.login_required
def complete_trip(trip_id):
    """One click: a scheduled trip becomes a logged trip, using its map miles."""
    t = my_trip(trip_id)
    if t["status"] == "completed":
        flash("That trip is already logged.")
        return redirect(url_for("dashboard"))
    day = min(date.fromisoformat(t["trip_date"]), date.today()).isoformat()
    db.update_trip(org_id(), trip_id, {"status": "completed", "trip_date": day, "miles": t["route_miles"] or 0,
                                       "miles_source": "route", "completed_at": db.now()},
                   auth.current_user(), record=False)
    value = irs.trip_value(dict(t, status="completed", trip_date=day, miles=t["route_miles"]), t["vehicle_kind"])
    flash(f"Logged {mi(t['route_miles'])} miles" + (f": {money(value)} back." if value else "."))
    return redirect(url_for("dashboard"))


@app.post("/trips/<int:trip_id>/repeat")
@auth.login_required
def repeat_trip(trip_id):
    """One click: log the same route again, today."""
    t = my_trip(trip_id)
    if t["origin_lat"] is None or t["dest_lat"] is None:
        flash("Only trips logged from the map can be repeated in one click.")
        return redirect(url_for("dashboard"))
    keep = ["vehicle_id", "kind", "origin", "destination", "origin_lat", "origin_lng", "dest_lat", "dest_lng",
            "purpose", "route_miles"]
    data = {k: t[k] for k in keep}
    data.update(trip_date=date.today().isoformat(), status="completed", miles=t["route_miles"] or t["miles"],
                miles_source="route", tolls_parking_cents=0)
    db.add_trip(org_id(), data, auth.current_user())
    value = irs.trip_value(dict(data), t["vehicle_kind"])
    flash(f"Logged {mi(data['miles'])} miles again today" + (f": {money(value)} back." if value else "."))
    return redirect(request.form.get("back") or url_for("dashboard"))


@app.post("/trips/<int:trip_id>/cancel")
@auth.login_required
def cancel_trip(trip_id):
    t = my_trip(trip_id)
    if t["status"] == "completed":
        abort(400)
    db.delete_trip(org_id(), trip_id, auth.current_user())
    flash("Scheduled trip cancelled.")
    return redirect(url_for("dashboard"))


# ---------- trips by odometer, edit, list ----------

def _trip_from_form(errors: list, trip_id: int | None = None) -> dict:
    f = request.form
    data = {
        "vehicle_id": _int(f.get("vehicle_id"), "Vehicle", errors),
        "trip_date": f.get("trip_date", "").strip(),
        "kind": f.get("kind", "business"),
        "start_odometer": _int(f.get("start_odometer"), "Start odometer", errors, required=False),
        "end_odometer": _int(f.get("end_odometer"), "End odometer", errors, required=False),
        "origin": f.get("origin", "").strip()[:200],
        "destination": f.get("destination", "").strip()[:200],
        "purpose": f.get("purpose", "").strip()[:500],
        "tolls_parking_cents": 0,
        "status": "completed",
    }
    if data["vehicle_id"] is not None and not db.vehicle(org_id(), data["vehicle_id"]):
        errors.append("Pick a vehicle.")
    try:
        if date.fromisoformat(data["trip_date"]) > date.today():
            errors.append("The trip date can't be in the future. Schedule future trips from Log a trip.")
    except ValueError:
        errors.append("Enter the trip date.")
    if data["kind"] not in db.KINDS:
        errors.append("Pick business, commuting or personal.")
    s, e = data["start_odometer"], data["end_odometer"]
    if s is not None and e is not None:
        data.update(miles=(e - s), miles_source="odometer")
        if e <= s:
            errors.append("End odometer must be higher than start odometer.")
        elif e - s > 2000:
            errors.append(f"That's {e - s:,} miles in one trip. Check the odometer readings.")
        elif data["vehicle_id"]:
            clash = db.overlapping_trips(data["vehicle_id"], s, e, exclude_id=trip_id)
            if clash:
                c = clash[0]
                errors.append(f"Those readings overlap another trip on this vehicle "
                              f"({c['trip_date']}, odometer {c['start_odometer']:,}–{c['end_odometer']:,}).")
    elif s is not None or e is not None:
        errors.append("Enter both odometer readings, or leave both blank and enter the miles.")
    else:
        miles = _float(f.get("miles"), "Miles", errors)
        if miles is None or miles <= 0:
            errors.append("Enter the start and end odometer, or the miles driven.")
        elif miles > 2000:
            errors.append("That's over 2,000 miles in one trip. Check the number.")
        else:
            data.update(miles=round(miles, 1), miles_source="route")
    if not data["origin"] or not data["destination"]:
        errors.append("Enter where the trip started and where it went.")
    if data["kind"] == "business" and len(data["purpose"]) < 3:
        errors.append("Business trips need a business purpose (the IRS asks for it), e.g. "
                      "“Delivery to Acme, invoice 1042”.")
    tolls = (f.get("tolls_parking") or "").replace("$", "").replace(",", "").strip()
    if tolls:
        try:
            data["tolls_parking_cents"] = round(float(tolls) * 100)
            if data["tolls_parking_cents"] < 0:
                raise ValueError
        except ValueError:
            errors.append("Tolls and parking must be a dollar amount, e.g. 6.50.")
    return data


def _odo_map(vs):
    return {v["id"]: db.last_odometer(v["id"]) for v in vs}


@app.route("/trips/new", methods=["GET", "POST"])
@auth.login_required
def new_trip():
    vs = db.vehicles(org_id())
    if not vs:
        flash("Register a vehicle first.")
        return redirect(url_for("onboarding"))
    if request.method == "POST":
        errors: list[str] = []
        data = _trip_from_form(errors)
        if errors:
            return render_template("trip_form.html", vehicles=vs, form=request.form, errors=errors,
                                   last_odo=_odo_map(vs)), 400
        db.add_trip(org_id(), data, auth.current_user())
        flash(f"Logged {mi(data['miles'])} {data['kind']} miles.")
        return redirect(url_for("dashboard"))
    return render_template("trip_form.html", vehicles=vs, errors=[], last_odo=_odo_map(vs),
                           form={"trip_date": date.today().isoformat(), "kind": "business",
                                 "vehicle_id": request.args.get("vehicle_id") or str(vs[0]["id"])})


@app.route("/trips/<int:trip_id>/edit", methods=["GET", "POST"])
@auth.login_required
def edit_trip(trip_id):
    t = my_trip(trip_id)
    vs = db.vehicles(org_id(), include_inactive=True)
    if t["status"] != "completed":
        flash("That trip is scheduled, not logged yet. Log it from the dashboard.")
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        errors: list[str] = []
        data = _trip_from_form(errors, trip_id=trip_id)
        if errors:
            return render_template("trip_form.html", vehicles=vs, form=request.form, errors=errors,
                                   trip=t, history=db.trip_history(trip_id), last_odo={},
                                   receipts=db.attachments_for(org_id(), trip_id=trip_id, kind="receipt"),
                                   trip_incidents=[x for x in db.incidents(org_id()) if x["trip_id"] == trip_id]), 400
        data.pop("status")
        if data.get("miles_source") != "odometer":
            data.update(start_odometer=None, end_odometer=None)
        db.update_trip(org_id(), trip_id, data, auth.current_user())
        flash("Trip updated. The earlier version is kept in its history.")
        return redirect(url_for("trip_list", year=data["trip_date"][:4]))
    form = dict(t)
    form["tolls_parking"] = f"{t['tolls_parking_cents'] / 100:.2f}" if t["tolls_parking_cents"] else ""
    return render_template("trip_form.html", vehicles=vs, form=form, errors=[], trip=t,
                           history=db.trip_history(trip_id), last_odo={},
                           receipts=db.attachments_for(org_id(), trip_id=trip_id, kind="receipt"),
                           trip_incidents=[x for x in db.incidents(org_id()) if x["trip_id"] == trip_id])


@app.post("/trips/<int:trip_id>/delete")
@auth.login_required
def delete_trip(trip_id):
    t = my_trip(trip_id)
    db.delete_trip(org_id(), trip_id, auth.current_user())
    flash("Trip removed from the log. A copy is kept in its history.")
    return redirect(url_for("trip_list", year=t["trip_date"][:4]))


@app.get("/trips")
@auth.login_required
def trip_list():
    year = _year_arg()
    vid = request.args.get("vehicle_id", "")
    vid = int(vid) if vid.isdigit() else None
    rows = _with_value(db.trips(org_id(), year=year, vehicle_id=vid, driver=my_driver()))
    return render_template("trips.html", trips=rows, year=year, vehicle_id=vid, clips=db.attachment_counts(org_id()),
                           incident_trips=db.incident_trip_ids(org_id()),
                           vehicles=db.vehicles(org_id(), include_inactive=True),
                           edited=db.edited_trip_ids(org_id(), year),
                           total_value=sum(t["value"] or 0 for t in rows),
                           total_miles=sum(t["miles"] for t in rows))


# ---------- fleet ----------

def _vehicle_from_form(errors: list) -> dict:
    f = request.form
    v = vinlib.clean(f.get("vin", ""))
    if v:
        errors.extend(vinlib.problems(v))
    data = {
        "name": f.get("name", "").strip()[:80], "vin": v,
        "make": f.get("make", "").strip()[:40], "model": f.get("model", "").strip()[:60],
        "model_year": f.get("model_year", "").strip()[:4], "body_class": f.get("body_class", "").strip()[:60],
        "gvwr": f.get("gvwr", "").strip()[:80], "plate": f.get("plate", "").strip()[:20],
        "kind": f.get("kind", "van"),
        "gross_weight_lbs": _int(f.get("gross_weight_lbs"), "Gross weight", errors, required=False),
        "agricultural": 1 if f.get("agricultural") else 0,
        "placed_in_service": f.get("placed_in_service", "").strip() or None,
        "personal_use_off_duty": 1 if f.get("personal_use_off_duty") else 0,
        "used_by_owner": 1 if f.get("used_by_owner") else 0,
        "other_vehicle_personal": 1 if f.get("other_vehicle_personal") else 0,
        "active": 1 if f.get("active") else 0,
    }
    if not data["name"]:
        errors.append("Give the vehicle a name, e.g. “Van 2”.")
    if data["kind"] not in db.VEHICLE_KINDS:
        errors.append("Pick a vehicle type.")
    if data["placed_in_service"]:
        try:
            date.fromisoformat(data["placed_in_service"])
        except ValueError:
            errors.append("Date placed in service must be a date.")
    return data


@app.post("/fleet/quick")
@auth.login_required
def quick_vehicle():
    """Add a vehicle with just a name and type, so you can log a trip right away. The VIN can come later."""
    if not auth.is_owner():
        flash("Ask the account owner to add a vehicle first.")
        return redirect(url_for("dashboard"))
    name = request.form.get("name", "").strip()[:80]
    kind = request.form.get("kind", "van")
    if not name or kind not in db.VEHICLE_KINDS:
        flash("Give the vehicle a name and pick its type.")
    else:
        db.save_vehicle(org_id(), {"name": name, "kind": kind})
        db.update_org(org_id(), onboarded=1)
        flash(f"Added {name}. Add its VIN on the Fleet page whenever you like.")
    return redirect(auth.safe_next(request.form.get("next")) if request.form.get("next") else url_for("plan"))


@app.get("/fleet")
@auth.owner_required
def vehicle_list():
    year = _year_arg()
    vs = db.vehicles(org_id(), include_inactive=True)
    report = irs.year_report(org_id(), year)
    miles = {s["vehicle"]["id"]: s for s in report["summaries"]}
    photos: dict = {}
    for a in db.attachments_for(org_id(), year=year):
        if a["kind"] == "odometer":
            photos.setdefault(a["vehicle_id"], []).append(a)
    return render_template("vehicles.html", vehicles=vs, year=year, summaries=miles, photos=photos,
                           years={v["id"]: db.vehicle_year(v["id"], year) for v in vs}, last_odo=_odo_map(vs))


@app.route("/fleet/new", methods=["GET", "POST"])
@auth.owner_required
def new_vehicle():
    if request.method == "POST":
        errors: list[str] = []
        data = _vehicle_from_form(errors)
        if data["vin"] and db.vehicle_by_vin(org_id(), data["vin"]):
            errors.append("That VIN is already in your fleet.")
        if errors:
            return render_template("vehicle_form.html", form=request.form, errors=errors), 400
        vid = db.save_vehicle(org_id(), data)
        flash(f"Added {data['name']}. Enter its odometer reading for Jan 1.")
        return redirect(url_for("vehicle_list") + f"#v{vid}")
    return render_template("vehicle_form.html", form={"kind": "van", "other_vehicle_personal": 1, "active": 1},
                           errors=[])


@app.route("/fleet/<int:vehicle_id>/edit", methods=["GET", "POST"])
@auth.owner_required
def edit_vehicle(vehicle_id):
    v = db.vehicle(org_id(), vehicle_id) or abort(404)
    if request.method == "POST":
        errors: list[str] = []
        data = _vehicle_from_form(errors)
        other = db.vehicle_by_vin(org_id(), data["vin"]) if data["vin"] else None
        if other and other["id"] != vehicle_id:
            errors.append("Another vehicle in your fleet has that VIN.")
        if errors:
            return render_template("vehicle_form.html", form=request.form, errors=errors, vehicle=v), 400
        db.save_vehicle(org_id(), data, vehicle_id)
        flash(f"Saved {data['name']}.")
        return redirect(url_for("vehicle_list"))
    return render_template("vehicle_form.html", form=dict(v), errors=[], vehicle=v)


@app.post("/fleet/<int:vehicle_id>/odometer")
@auth.owner_required
def save_odometer(vehicle_id):
    db.vehicle(org_id(), vehicle_id) or abort(404)
    year = _int(request.form.get("year"), "Year", [], minimum=2000) or date.today().year
    errors: list[str] = []
    start = _int(request.form.get("start_odometer"), "Jan 1 reading", errors, required=False)
    end = _int(request.form.get("end_odometer"), "Dec 31 reading", errors, required=False)
    if start is not None and end is not None and end < start:
        errors.append("The Dec 31 reading can't be lower than the Jan 1 reading.")
    for e in errors:
        flash(e)
    if not errors:
        db.save_vehicle_year(vehicle_id, year, start, end)
        up = _upload()
        if up:
            which = "Dec 31" if request.form.get("photo_for") == "end" else "Jan 1"
            db.add_attachment(org_id(), "odometer", up[1], up[0], auth.current_user(), vehicle_id=vehicle_id,
                              year=year, label=f"{which} {year} odometer")
        flash(f"Saved {year} odometer readings" + (" and the photo." if up else "."))
    return redirect(url_for("vehicle_list", year=year) + f"#v{vehicle_id}")


# ---------- reports ----------

def _ai_key() -> tuple[str | None, str | None]:
    """(provider, key) from the server's private environment variables: ANTHROPIC_API_KEY first,
    else GROQ_API_KEY. Businesses don't add keys of their own."""
    for provider in ai_report.PROVIDERS:
        key = ai_report.server_key(provider)
        if key:
            return provider, key
    return None, None


@app.get("/reports")
@auth.owner_required
def reports():
    year = _year_arg()
    _, key = _ai_key()
    report = irs.year_report(org_id(), year)
    ai = db.latest_ai_report(org_id(), year)
    up_to_date = bool(ai and report["trip_count"] and ai["content"].get("_facts") == _report_facts(year, report)[1])
    details = db.report_details(org_id(), year)
    if not details["signer_name"]:
        details["signer_name"] = db.org(org_id())["owner_name"]
    return render_template("reports.html", year=year, report=report, rates=irs.rate_periods(year), ai=ai,
                           ai_ready=bool(key), up_to_date=up_to_date, details=details)


def _letter_details(year: int) -> dict:
    """Saved letter details, ready to print: signer falls back to the owner, dates written out."""
    d = db.report_details(org_id(), year)
    d["signer_name"] = d["signer_name"] or db.org(org_id())["owner_name"]
    for f in ("notice_date", "sign_date"):
        try:
            d[f] = date.fromisoformat(d[f]).strftime("%B %d, %Y").replace(" 0", " ")
        except ValueError:
            pass
    return d


@app.post("/reports/<int:year>/details")
@auth.owner_required
def save_letter_details(year):
    if auth.is_demo_session():
        flash("The shared demo can't save letter details. Create your own account to save yours.")
        return redirect(url_for("reports", year=year) + "#details")
    f = request.form
    data = {k: f.get(k, "")[:300] for k in db.REPORT_DETAIL_FIELDS}
    data["irs_address"] = f.get("irs_address", "")[:400]
    for k in ("notice_date", "sign_date"):
        if data[k]:
            try:
                data[k] = date.fromisoformat(data[k]).isoformat()
            except ValueError:
                data[k] = ""
    db.save_report_details(org_id(), year, data)
    flash(f"Letter details saved for {year}. They're filled into the printed package.")
    return redirect(url_for("reports", year=year) + "#details")


def _report_facts(year: int, report: dict) -> tuple[dict, str]:
    facts = ai_report.build_facts(db.org(org_id()), report, db.trips(org_id(), year=year), irs.rate_periods(year))
    return facts, ai_report.facts_hash(facts)


@app.post("/reports/<int:year>/ai")
@auth.owner_required
def generate_ai_report(year):
    provider, key = _ai_key()
    if not key:
        flash("AI reports aren't available right now. Try again later.")
        return redirect(url_for("reports", year=year))
    report = irs.year_report(org_id(), year)
    if not report["trip_count"]:
        flash(f"There are no logged trips in {year} to report on.")
        return redirect(url_for("reports", year=year))
    facts, fingerprint = _report_facts(year, report)
    last = db.latest_ai_report(org_id(), year)
    if last and last["content"].get("_facts") == fingerprint and not request.form.get("fresh"):
        # Nothing in the year changed since the last report: open it instead of waiting on the AI again.
        return redirect(url_for("report_package", year=year))
    try:
        content, model = ai_report.generate(provider, key, facts)
    except ai_report.ReportError as e:
        flash(str(e))
        return redirect(url_for("reports", year=year))
    content["_unverified"] = ai_report.check_numbers(content, facts)
    content["_facts"] = fingerprint
    db.save_ai_report(org_id(), year, provider, model, content, auth.current_user())
    return redirect(url_for("report_package", year=year))


@app.get("/reports/<int:year>/package")
@auth.owner_required
def report_package(year):
    ai = db.latest_ai_report(org_id(), year)
    if not ai:
        flash("Generate the report first.")
        return redirect(url_for("reports", year=year))
    report = irs.year_report(org_id(), year)
    rows = _log_rows(year, None)
    by_vehicle: dict = {}
    for t in rows:
        by_vehicle.setdefault(t["vehicle_id"], []).append(t)
    filled, blanks_left = ai_report.fill_blanks(ai["content"], _letter_details(year))
    ai = dict(ai, content=dict(filled, _unverified=ai["content"].get("_unverified")))
    return render_template("package.html", year=year, ai=ai, report=report, rates=irs.rate_periods(year),
                           by_vehicle=by_vehicle, org=db.org(org_id()), printed=date.today().isoformat(),
                           blanks_left=blanks_left)


def _log_rows(year: int, vehicle_id: int | None):
    return sorted(_with_value(db.trips(org_id(), year=year, vehicle_id=vehicle_id)),
                  key=lambda t: (t["vehicle_name"], t["trip_date"], t["id"]))


@app.get("/reports/<int:year>/log.csv")
@auth.owner_required
def log_csv(year):
    vid = request.args.get("vehicle_id", "")
    rows = _log_rows(year, int(vid) if vid.isdigit() else None)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Vehicle", "VIN", "Plate", "Date", "Driver", "Type", "Miles", "Miles measured by",
                "Start odometer", "End odometer", "From", "To", "Business purpose", "Tolls & parking ($)",
                "Standard mileage value ($)", "Logged at (UTC)", "Last edited (UTC)"])
    for t in rows:
        w.writerow([t["vehicle_name"], t["vehicle_vin"], t["vehicle_plate"], t["trip_date"], t["driver"], t["kind"],
                    t["miles"], db.SOURCES.get(t["miles_source"], t["miles_source"]),
                    t["start_odometer"] or "", t["end_odometer"] or "", t["origin"], t["destination"], t["purpose"],
                    f"{t['tolls_parking_cents'] / 100:.2f}", "" if t["value"] is None else f"{t['value']:.2f}",
                    t["created_at"], t["updated_at"] if t["updated_at"] != t["created_at"] else ""])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="rollback-mileage-log-{year}.csv"'})


@app.get("/reports/<int:year>/log")
@auth.owner_required
def log_print(year):
    vid = request.args.get("vehicle_id", "")
    vid = int(vid) if vid.isdigit() else None
    rows = _log_rows(year, vid)
    report = irs.year_report(org_id(), year)
    summaries = [s for s in report["summaries"] if vid is None or s["vehicle"]["id"] == vid]
    by_vehicle: dict = {}
    for t in rows:
        by_vehicle.setdefault(t["vehicle_id"], []).append(t)
    return render_template("log_print.html", year=year, summaries=summaries, by_vehicle=by_vehicle,
                           edited=report["edited"], printed=date.today().isoformat())


# ---------- settings ----------

@app.route("/settings", methods=["GET", "POST"])
@auth.login_required
def settings():
    o = db.org(org_id())
    if request.method == "POST" and o["is_demo"]:
        # Everyone who clicks "demo" shares this account: never store anyone's edits here.
        flash("Settings can't be changed in the shared demo. Create your own account to save your details.")
        return redirect(url_for("settings"))
    if request.method == "POST":
        section = request.form.get("section")
        if section == "business" and not auth.is_owner():
            flash("Only the account owner can change the business details.")
        elif section == "business":
            name = request.form.get("name", "").strip()[:120]
            if not name:
                flash("Business name can't be empty.")
            else:
                db.update_org(org_id(), name=name,
                              legal_name=request.form.get("legal_name", "").strip()[:160],
                              owner_name=request.form.get("owner_name", "").strip()[:120],
                              address=request.form.get("address", "").strip()[:400])
                flash("Business details saved.")
        elif section == "password":
            user = auth.verify(auth.current_user(), request.form.get("current", ""))
            new = request.form.get("new", "")
            if not user:
                flash("Your current password is wrong.")
            elif len(new) < auth.MIN_PASSWORD:
                flash(f"Use a new password of at least {auth.MIN_PASSWORD} characters.")
            elif new != request.form.get("new2", ""):
                flash("The new passwords don't match.")
            else:
                db.set_password(user["id"], auth.hash_password(new))
                flash("Password changed.")
        return redirect(url_for("settings"))
    return render_template("settings.html", org=o)



# ---------- team: the owner invites drivers ----------

INVITE_MAX_AGE_DAYS = 14


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


JOIN_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L


def _clean_code(raw: str) -> str:
    return "".join(c for c in (raw or "").upper() if c.isalnum())[:8]


def _join_code(org) -> str:
    """The business's join code, made the first time it's needed."""
    if org["join_code"]:
        return org["join_code"]
    for _ in range(10):
        code = "".join(secrets.choice(JOIN_ALPHABET) for _ in range(8))
        if not db.org_by_join_code(code):
            db.update_org(org["id"], join_code=code)
            return code
    raise RuntimeError("couldn't make a unique join code")


@app.get("/team")
def team_old_url():
    return redirect(url_for("team"))


@app.post("/drivers/code")
@auth.owner_required
def new_join_code():
    if auth.is_demo_session():
        flash("The shared demo can't change its join code.")
        return redirect(url_for("team"))
    db.update_org(org_id(), join_code=None)
    _join_code(db.org(org_id()))
    flash("New join code made. The old one stops working; drivers who already joined aren't affected.")
    return redirect(url_for("team"))


@app.post("/drivers/<int:user_id>/approve")
@auth.owner_required
def approve_driver(user_id):
    u = _team_member(user_id)
    db.approve_user(u["id"])
    flash(f"{u['name'] or u['email']} can log trips now.")
    return redirect(url_for("team"))


@app.post("/drivers/<int:user_id>/decline")
@auth.owner_required
def decline_driver(user_id):
    u = _team_member(user_id)
    if u["approved"]:
        abort(400)
    db.delete_user(u["id"])
    flash(f"Declined {u['email']}. Their account was removed.")
    return redirect(url_for("team"))


@app.get("/waiting")
@auth.login_required
def waiting():
    u = db.user(session["uid"])
    if not (u["role"] == "driver" and not u["approved"]):
        return redirect(url_for("dashboard"))
    return render_template("waiting.html", business=db.org(u["org_id"])["name"], email=u["email"])


@app.route("/drivers", methods=["GET", "POST"])
@auth.owner_required
def team():
    new_link = None
    if request.method == "POST":
        if auth.is_demo_session():
            flash("The shared demo can't invite people. Create your own account to build a team.")
            return redirect(url_for("team"))
        email = request.form.get("email", "").strip().lower()
        if not _email_ok(email):
            flash("Enter the driver's email address.")
        elif db.user_by_email(email):
            flash("That email already has a Rollback account, so it can't join another business.")
        else:
            token = secrets.token_urlsafe(24)
            db.create_invite(org_id(), email, _hash_token(token), auth.current_user())
            new_link = url_for("join", token=token, _external=True)
            sent = False
            if mailer.enabled():
                try:
                    mailer.send(email, f"Join {db.org(org_id())['name']} on {APP_NAME}",
                                f"You've been invited to log trips for {db.org(org_id())['name']} on {APP_NAME}.\n\n"
                                f"Set your password here:\n{new_link}\n\nThe link works for {INVITE_MAX_AGE_DAYS} days.",
                                render_template("email_invite.html", link=new_link, business=db.org(org_id())["name"]))
                    sent = True
                except mailer.MailError:
                    pass
            flash(f"Invite ready for {email}." + (" We emailed it too." if sent else " Send them the link below."))
    members = db.org_users(org_id())
    year = date.today().year
    counts = {}
    for t in db.trips(org_id(), year=year):
        counts[t["driver"]] = counts.get(t["driver"], 0) + 1
    o = db.org(org_id())
    return render_template("team.html", members=[m for m in members if m["approved"]], invites=db.pending_invites(org_id()),
                           new_link=new_link, counts=counts, year=year, reset_link=session.pop("reset_link", None),
                           requests=db.pending_drivers(org_id()), join_code=_join_code(o))


@app.post("/team/invites/<int:invite_id>/revoke")
@auth.owner_required
def revoke_invite(invite_id):
    db.revoke_invite(org_id(), invite_id)
    flash("Invite cancelled. Its link no longer works.")
    return redirect(url_for("team"))


def _team_member(user_id: int):
    u = db.user(user_id)
    if not u or u["org_id"] != org_id() or u["role"] != "driver":
        abort(404)
    return u


@app.post("/team/<int:user_id>/remove")
@auth.owner_required
def remove_member(user_id):
    u = _team_member(user_id)
    db.set_user_disabled(u["id"], True)
    flash(f"{u['email']} can't log in anymore. Their trips stay in your log.")
    return redirect(url_for("team"))


@app.post("/team/<int:user_id>/restore")
@auth.owner_required
def restore_member(user_id):
    u = _team_member(user_id)
    db.set_user_disabled(u["id"], False)
    flash(f"{u['email']} can log in again.")
    return redirect(url_for("team"))


@app.post("/team/<int:user_id>/reset")
@auth.owner_required
def reset_member(user_id):
    u = _team_member(user_id)
    session["reset_link"] = {"email": u["email"], "link": _reset_link(u)}
    return redirect(url_for("team"))


@app.route("/join/<token>", methods=["GET", "POST"])
def join(token):
    inv = db.invite_by_hash(_hash_token(token))
    expired = inv and datetime.fromisoformat(inv["created_at"]) < datetime.now(timezone.utc) - timedelta(days=INVITE_MAX_AGE_DAYS)
    if not inv or expired:
        return render_template("join.html", invalid=True), 404
    business = db.org(inv["org_id"])["name"]
    errors = []
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:120]
        password = request.form.get("password", "")
        if len(password) < auth.MIN_PASSWORD:
            errors.append(f"Use a password of at least {auth.MIN_PASSWORD} characters.")
        if password != request.form.get("password2", ""):
            errors.append("The two passwords don't match.")
        if db.user_by_email(inv["email"]):
            errors.append("That email already has an account. Log in instead.")
        if not errors:
            uid = db.create_user(inv["org_id"], inv["email"], auth.hash_password(password), role=inv["role"], name=name)
            db.mark_verified(uid)  # the owner vouched for this address
            db.accept_invite(inv["id"])
            auth.log_in(db.user(uid), remember=True)
            flash(f"Welcome to {business}. Log trips here and they go straight into the business's records.")
            return redirect(url_for("dashboard"))
    return render_template("join.html", invite=inv, business=business, errors=errors,
                           signed_in_as=auth.current_user())


# ---------- forgotten passwords ----------

RESET_MAX_AGE = 24 * 3600


def _reset_signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(app.secret_key, salt="rollback-reset-password")


def _reset_link(u) -> str:
    # Tied to the current password hash: once the password changes, the link stops working.
    token = _reset_signer().dumps({"uid": u["id"], "v": u["password_hash"][-16:]})
    return url_for("reset_password", token=token, _external=True)


@app.route("/forgot", methods=["GET", "POST"])
def forgot_password():
    sent = False
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if auth.over_limit("forgot", 5):
            flash("Too many requests. Wait 10 minutes and try again.")
        else:
            u = db.user_by_email(email) if _email_ok(email) else None
            if u and not u["disabled"] and mailer.enabled():
                link = _reset_link(u)
                try:
                    mailer.send(u["email"], f"Reset your {APP_NAME} password",
                                f"Set a new password here:\n{link}\n\nThe link works for 24 hours, once. "
                                "If you didn't ask for this, ignore this email.",
                                render_template("email_reset.html", link=link))
                except mailer.MailError:
                    pass
            sent = True  # same answer whether or not the address has an account
    return render_template("forgot.html", sent=sent, email_on=mailer.enabled())


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset_password(token):
    try:
        data = _reset_signer().loads(token, max_age=RESET_MAX_AGE)
    except SignatureExpired:
        return render_template("reset.html", invalid="That link has expired. Ask for a new one."), 400
    except BadSignature:
        abort(404)
    u = db.user(int(data.get("uid", 0)))
    if not u or u["password_hash"][-16:] != data.get("v") or u["disabled"]:
        return render_template("reset.html", invalid="That link was already used. Ask for a new one."), 400
    errors = []
    if request.method == "POST":
        new = request.form.get("new", "")
        if len(new) < auth.MIN_PASSWORD:
            errors.append(f"Use a password of at least {auth.MIN_PASSWORD} characters.")
        elif new != request.form.get("new2", ""):
            errors.append("The two passwords don't match.")
        else:
            db.set_password(u["id"], auth.hash_password(new))
            db.mark_verified(u["id"])  # they proved they hold the link
            auth.log_in(db.user(u["id"]), remember=True)
            flash("Password changed. You're logged in.")
            return redirect(url_for("dashboard"))
    return render_template("reset.html", email=u["email"], errors=errors)


# ---------- photos: receipts on trips, odometer readings on vehicles ----------

MAX_UPLOAD = 8 * 1024 * 1024


def _sniff(data: bytes) -> str | None:
    """Content type from the file's first bytes; anything else is refused (no SVG, no HTML)."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"heif"):
        return "image/heic"
    if data[:5] == b"%PDF-":
        return "application/pdf"
    return None


def _upload(field: str = "photo") -> tuple[bytes, str] | None:
    """(bytes, content type) of an uploaded photo, None if there's none. Flashes and returns None if it's refused."""
    f = request.files.get(field)
    if not f or not f.filename:
        return None
    data = f.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        flash("That file is too big (8 MB at most).")
        return None
    ctype = _sniff(data)
    if not ctype:
        flash("Upload a photo (JPEG, PNG, WebP or HEIC) or a PDF.")
        return None
    return data, ctype


@app.errorhandler(413)
def too_large(_e):
    flash("That file is too big (8 MB at most).")
    return redirect(request.referrer or url_for("dashboard"))


@app.post("/trips/<int:trip_id>/attachments")
@auth.login_required
def add_receipt(trip_id):
    t = my_trip(trip_id)
    up = _upload()
    if up:
        db.add_attachment(org_id(), "receipt", up[1], up[0], auth.current_user(), trip_id=t["id"],
                          label=request.form.get("label", "").strip()[:80] or "Receipt")
        flash("Receipt saved with the trip.")
    elif not request.files.get("photo") or not request.files["photo"].filename:
        flash("Choose a photo of the receipt first.")
    return redirect(url_for("edit_trip", trip_id=t["id"]) + "#receipts")


def _my_attachment(att_id: int):
    a = db.attachment(org_id(), att_id) or abort(404)
    if my_driver():  # drivers reach only photos on their own trips and incidents
        if a["incident_id"]:
            i = db.incident(org_id(), a["incident_id"])
            if not i or i["driver"] != my_driver():
                abort(404)
        else:
            t = db.trip(org_id(), a["trip_id"]) if a["trip_id"] else None
            if not t or t["driver"] != my_driver():
                abort(404)
    return a


@app.get("/files/<int:att_id>")
@auth.login_required
def file_view(att_id):
    a = _my_attachment(att_id)
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/heic": "heic",
           "application/pdf": "pdf"}.get(a["content_type"], "bin")
    resp = Response(bytes(a["data"]), mimetype=a["content_type"])
    resp.headers["Content-Disposition"] = f'inline; filename="{a["kind"]}-{a["id"]}.{ext}"'
    resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.post("/files/<int:att_id>/delete")
@auth.login_required
def file_delete(att_id):
    a = _my_attachment(att_id)
    db.delete_attachment(org_id(), a["id"])
    flash("Photo removed.")
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("dashboard"))


# ---------- incidents: an accident on a trip, ready for the insurer ----------

def _my_incident(incident_id: int):
    i = db.incident(org_id(), incident_id) or abort(404)
    if my_driver() and i["driver"] != my_driver():
        abort(404)
    return i


def _incident_from_form(errors: list) -> dict:
    f = request.form
    text = lambda k, n=300: f.get(k, "").strip()[:n]
    data = {k: text(k) for k in ("occurred_time", "police_department", "police_report", "other_name", "other_phone",
                                 "other_insurer", "other_policy", "other_vehicle", "other_plate", "insurer",
                                 "claim_number")}
    data.update(location=text("location", 400), description=text("description", 4000),
                injuries=text("injuries", 2000), witnesses=text("witnesses", 2000), damage=text("damage", 2000))
    try:
        data["occurred_on"] = date.fromisoformat(f.get("occurred_on", "")).isoformat()
        if data["occurred_on"] > date.today().isoformat():
            errors.append("The date can't be in the future.")
    except ValueError:
        errors.append("Pick the date it happened.")
    if len(data["description"]) < 5:
        errors.append("Describe what happened, in a sentence or two.")
    est = _float(f.get("estimate"), "Estimated repair cost", errors)
    data["estimate_cents"] = round(est * 100) if est and est > 0 else 0
    data["status"] = f.get("status") if f.get("status") in db.INCIDENT_STATUSES else "open"
    vid = _int(f.get("vehicle_id"), "Vehicle", errors, required=False)
    data["vehicle_id"] = vid if vid and db.vehicle(org_id(), vid) else None
    return data


def _save_incident_photos(incident_id: int, t=None) -> int:
    n = 0
    for f in request.files.getlist("photos")[:10]:
        if not f or not f.filename:
            continue
        data = f.read(MAX_UPLOAD + 1)
        ctype = _sniff(data) if len(data) <= MAX_UPLOAD else None
        if not ctype:
            flash(f"Skipped {f.filename[:40]}: photos (JPEG, PNG, WebP, HEIC) or PDFs up to 8 MB only.")
            continue
        db.add_attachment(org_id(), "incident", ctype, data, auth.current_user(), incident_id=incident_id,
                          trip_id=t["id"] if t else None, label="Incident photo")
        n += 1
    return n


@app.route("/trips/<int:trip_id>/incident", methods=["GET", "POST"])
@auth.login_required
def new_incident(trip_id):
    t = my_trip(trip_id)
    vs = db.vehicles(org_id(), include_inactive=True)
    errors: list[str] = []
    if request.method == "POST":
        data = _incident_from_form(errors)
        if not errors:
            data.update(trip_id=t["id"], driver=t["driver"], vehicle_id=data["vehicle_id"] or t["vehicle_id"])
            iid = db.add_incident(org_id(), data, auth.current_user())
            n = _save_incident_photos(iid, t)
            flash("Incident saved" + (f" with {n} photo{'s' if n != 1 else ''}" if n else "") +
                  ". Print the report for your insurer when you're ready.")
            return redirect(url_for("incident_detail", incident_id=iid))
        form = request.form
    else:
        form = {"occurred_on": t["trip_date"], "vehicle_id": t["vehicle_id"], "status": "open",
                "location": f"Between {short_place(t['origin'])} and {short_place(t['destination'])}"}
    return render_template("incident_form.html", form=form, errors=errors, trip=t, vehicles=vs, incident=None,
                           statuses=db.INCIDENT_STATUSES), (400 if errors else 200)


@app.route("/incidents/<int:incident_id>", methods=["GET", "POST"])
@auth.login_required
def incident_detail(incident_id):
    i = _my_incident(incident_id)
    t = db.trip(org_id(), i["trip_id"]) if i["trip_id"] else None
    errors: list[str] = []
    if request.method == "POST":
        if request.form.get("section") == "photos":
            n = _save_incident_photos(i["id"], t)
            if n:
                flash(f"Added {n} photo{'s' if n != 1 else ''}.")
            return redirect(url_for("incident_detail", incident_id=i["id"]) + "#photos")
        data = _incident_from_form(errors)
        if not errors:
            db.update_incident(org_id(), i["id"], data)
            flash("Incident updated.")
            return redirect(url_for("incident_detail", incident_id=i["id"]))
        form = request.form
    else:
        form = dict(i, estimate=f"{i['estimate_cents'] / 100:.2f}" if i["estimate_cents"] else "")
    return render_template("incident_form.html", form=form, errors=errors, trip=t, incident=i,
                           vehicles=db.vehicles(org_id(), include_inactive=True), statuses=db.INCIDENT_STATUSES,
                           photos=db.attachments_for(org_id(), incident_id=i["id"])), (400 if errors else 200)


@app.post("/incidents/<int:incident_id>/delete")
@auth.owner_required
def delete_incident(incident_id):
    i = _my_incident(incident_id)
    db.delete_incident(org_id(), i["id"])
    flash("Incident and its photos deleted.")
    return redirect(url_for("incident_list"))


@app.get("/incidents")
@auth.login_required
def incident_list():
    return render_template("incidents.html", incidents=db.incidents(org_id(), my_driver()),
                           statuses=db.INCIDENT_STATUSES)


@app.get("/incidents/<int:incident_id>/report")
@auth.login_required
def incident_report(incident_id):
    i = _my_incident(incident_id)
    t = db.trip(org_id(), i["trip_id"]) if i["trip_id"] else None
    names = {u["email"]: u["name"] for u in db.org_users(org_id())}
    return render_template("incident_report.html", i=i, t=t, org=db.org(org_id()), statuses=db.INCIDENT_STATUSES,
                           driver_name=names.get(i["driver"], ""), printed=date.today().isoformat(),
                           photos=db.attachments_for(org_id(), incident_id=i["id"]),
                           history=db.trip_history(t["id"]) if t else [])


# ---------- reimbursement statements (per driver, per month) ----------

@app.get("/reimbursements")
@auth.login_required
def reimbursements():
    today = date.today()
    month = request.args.get("month") or today.strftime("%Y-%m")
    try:
        first = date.fromisoformat(month + "-01")
    except ValueError:
        abort(400)
    if auth.is_owner():
        drivers = sorted(set(db.trip_drivers(org_id())) | {u["email"] for u in db.org_users(org_id())})
        driver = request.args.get("driver") or (drivers[0] if drivers else auth.current_user())
    else:
        drivers = [auth.current_user()]
        driver = auth.current_user()
    rows, skipped = [], 0
    for t in reversed(db.trips(org_id(), driver=driver, month=month)):
        if t["kind"] != "business":
            continue
        value = irs.trip_value(t, t["vehicle_kind"])
        if value is None:
            skipped += 1
            continue
        rows.append(dict(t, value=value, rate=irs.rate_on(t["trip_date"])))
    names = {u["email"]: u["name"] for u in db.org_users(org_id())}
    months = [(first.replace(day=1) - timedelta(days=31 * i)).strftime("%Y-%m") for i in range(-1, 12)]
    return render_template("reimbursement.html", rows=rows, skipped=skipped, month=month, first=first,
                           driver=driver, driver_name=names.get(driver, ""), drivers=drivers,
                           months=sorted(set(months), reverse=True), org=db.org(org_id()),
                           total=round(sum(r["value"] for r in rows), 2),
                           miles=round(sum(r["miles"] for r in rows), 1),
                           printed=today.isoformat())


# ---------- your data: export everything, delete the account ----------

def _csv_bytes(header: list[str], rows) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode()


TRIP_EXPORT = ["id", "trip_date", "vehicle_name", "driver", "kind", "status", "miles", "miles_source", "route_miles",
               "start_odometer", "end_odometer", "origin", "destination", "purpose", "tolls_parking_cents",
               "created_at", "updated_at", "completed_at"]


@app.get("/settings/export")
@auth.login_required
def export_data():
    drv = my_driver()
    trips = db.trips(org_id(), status=None, driver=drv)
    stamp = date.today().isoformat()
    if drv:  # a driver downloads their own trips
        data = _csv_bytes(TRIP_EXPORT, ([t[c] for c in TRIP_EXPORT] for t in trips))
        return Response(data, mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="my-trips-{stamp}.csv"'})
    buf = io.BytesIO()
    o = db.org(org_id())
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("trips.csv", _csv_bytes(TRIP_EXPORT, ([t[c] for c in TRIP_EXPORT] for t in trips)))
        hist = []
        for t in trips:
            for h in db.trip_history(t["id"]):
                hist.append([t["id"], h["changed_at"], h["changed_by"], h["action"], h["before"]])
        z.writestr("trip_history.csv", _csv_bytes(["trip_id", "changed_at", "changed_by", "action", "before_json"], hist))
        vs = db.vehicles(org_id(), include_inactive=True)
        vcols = ["id", "name", "vin", "make", "model", "model_year", "kind", "plate", "gross_weight_lbs",
                 "placed_in_service", "active"]
        z.writestr("vehicles.csv", _csv_bytes(vcols, ([v[c] for c in vcols] for v in vs)))
        odo = []
        for v in vs:
            for y in db.q("SELECT * FROM vehicle_years WHERE vehicle_id = ? ORDER BY year", (v["id"],)):
                odo.append([v["name"], y["year"], y["start_odometer"], y["end_odometer"]])
        z.writestr("odometer_readings.csv", _csv_bytes(["vehicle", "year", "jan_1", "dec_31"], odo))
        icols = ["id", "trip_id", "driver", "occurred_on", "occurred_time", "location", "description", "injuries",
                 "police_department", "police_report", "other_name", "other_phone", "other_insurer", "other_policy",
                 "other_vehicle", "other_plate", "witnesses", "damage", "estimate_cents", "insurer", "claim_number",
                 "status", "created_at"]
        z.writestr("incidents.csv", _csv_bytes(icols, ([i[c] for c in icols] for i in db.incidents(org_id()))))
        z.writestr("team.csv", _csv_bytes(["email", "name", "role", "removed", "created_at", "last_login_at"],
                                          ([u["email"], u["name"], u["role"], u["disabled"], u["created_at"],
                                            u["last_login_at"]] for u in db.org_users(org_id()))))
        details = {y: db.report_details(org_id(), y) for y in range(date.today().year - 5, date.today().year + 1)}
        z.writestr("letter_details.json", json.dumps({y: d for y, d in details.items() if any(d.values())}, indent=1))
        z.writestr("business.json", json.dumps({k: o[k] for k in ("name", "legal_name", "owner_name", "address",
                                                                   "created_at")}, indent=1))
        index = []
        for a in db.all_attachments(org_id()):
            ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/heic": "heic",
                   "application/pdf": "pdf"}.get(a["content_type"], "bin")
            name = f"photos/{a['kind']}-{a['id']}.{ext}"
            z.writestr(name, bytes(a["data"]))
            index.append([name, a["kind"], a["trip_id"], a["vehicle_id"], a["year"], a["label"], a["created_at"]])
        z.writestr("photos.csv", _csv_bytes(["file", "kind", "trip_id", "vehicle_id", "year", "label", "created_at"],
                                            index))
    return Response(buf.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="rollback-export-{stamp}.zip"'})


@app.post("/settings/delete")
@auth.login_required
def delete_account():
    if auth.is_demo_session():
        flash("The shared demo can't be deleted.")
        return redirect(url_for("settings"))
    user = auth.verify(auth.current_user(), request.form.get("password", ""))
    if not user:
        flash("Your password is wrong, so nothing was deleted.")
        return redirect(url_for("settings") + "#delete")
    if not auth.is_owner():
        db.delete_user(user["id"])
        auth.log_out()
        flash("Your login was deleted. The trips you logged stay in the business's records.")
        return redirect(url_for("login"))
    o = db.org(org_id())
    if request.form.get("confirm", "").strip() != o["name"]:
        flash("Type the business name exactly to confirm. Nothing was deleted.")
        return redirect(url_for("settings") + "#delete")
    db.delete_org(o["id"])
    auth.log_out()
    flash(f"{o['name']} and everything in it were deleted.")
    return redirect(url_for("login"))


# ---------- installable app (home-screen icon, works offline) ----------

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


@app.get("/manifest.webmanifest")
def manifest():
    data = {
        "name": APP_NAME, "short_name": APP_NAME, "id": "/", "start_url": "/?source=app", "scope": "/",
        "display": "standalone", "background_color": "#0a0a0a", "theme_color": "#0a0a0a",
        "description": "Log business miles in one tap and get IRS-ready records.",
        "icons": [{"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                  {"src": "/static/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
                   "purpose": "maskable"}],
        "shortcuts": [{"name": "Log a trip", "url": "/log", "icons": [{"src": "/static/icon-192.png", "sizes": "192x192"}]},
                      {"name": "My trips", "url": "/trips", "icons": [{"src": "/static/icon-192.png", "sizes": "192x192"}]}],
    }
    return Response(json.dumps(data), mimetype="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    resp = send_from_directory(STATIC_DIR, "sw.js", mimetype="text/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
def apple_touch_icon():
    return send_from_directory(STATIC_DIR, "apple-touch-icon.png")


@app.get("/offline")
def offline():
    return render_template("offline.html")


@app.get("/legal")
def legal():
    return render_template("legal.html")


@app.get("/healthz")
def healthz():
    return "ok"


# ---------- command line (run on the server) ----------

@app.cli.command("add-user")
@click.argument("email")
@click.option("--business", default="My business", help="Business name for a new account.")
@click.password_option()
def add_user(email, business, password):
    """Create an account (or reset its password): flask --app app add-user you@example.com"""
    if len(password) < auth.MIN_PASSWORD:
        raise click.ClickException(f"Use a password of at least {auth.MIN_PASSWORD} characters.")
    with app.app_context():
        user = db.user_by_email(email)
        if user:
            db.set_password(user["id"], auth.hash_password(password))
            click.echo(f"Reset the password for {user['email']}.")
        else:
            oid = db.create_org(business)
            db.mark_verified(db.create_user(oid, email, auth.hash_password(password)))
            click.echo(f"Created {email.strip().lower()} for {business}.")


@app.cli.command("seed-dev")
@click.option("--password", envvar="DEV_PASSWORD", default=None,
              help="Password for the dev account (default: generated, saved to data/dev-login.txt).")
def seed_dev(password):
    """Create the dev account with a sample fleet and a year of trips."""
    with app.app_context():
        user = demo.ensure_demo(password)
        n = len(db.trips(user["org_id"]))
    click.echo(f"Dev account {demo.DEV_EMAIL}: {len(demo.VEHICLES)} vehicles, {n} logged trips.")
    if not password:
        click.echo(f"Login details: {demo.dev_password_file()} (gitignored).")


if __name__ == "__main__":
    if PRODUCTION:
        sys.exit("PRODUCTION is set: start the site with gunicorn, not python app.py.")
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)), debug=True)
