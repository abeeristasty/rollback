import csv
import io
import json
import os
import secrets
import sys
from datetime import date, timedelta

import click
from dotenv import load_dotenv
from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template, request,
                   url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

import auth  # noqa: E402  (after load_dotenv so STATE_DIR from .env applies)
import db  # noqa: E402
import demo  # noqa: E402
import irs  # noqa: E402
import maps  # noqa: E402
import vin as vinlib  # noqa: E402

app = Flask(__name__)


def _flag(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else v.strip().lower() in ("1", "true", "yes")


ON_RENDER = bool(os.environ.get("RENDER"))
PRODUCTION = ON_RENDER or _flag("PRODUCTION")
ALLOW_SIGNUP = _flag("ALLOW_SIGNUP", True)
# The "Try the demo fleet" button: on by default locally, opt-in (DEMO_MODE=1) in production.
DEMO_MODE = _flag("DEMO_MODE", not PRODUCTION)

_hops = int(os.environ.get("PROXY_HOPS") or (1 if (ON_RENDER or _flag("BEHIND_PROXY")) else 0))
if _hops:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_hops, x_proto=_hops, x_host=_hops)

secret = os.environ.get("SECRET_KEY")
if not secret:
    if PRODUCTION:
        sys.exit("SECRET_KEY is not set. Put a long random string in .env (or your host's settings).")
    # Local use: make a key once and keep it in the gitignored data folder, so restarts
    # don't log everyone out.
    key_file = db.STATE_DIR / ".secret_key"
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
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)

PORTAL_NAME = "MileLog"
TABS = [
    {"endpoint": "dashboard", "label": "Dashboard"},
    {"endpoint": "plan", "label": "Plan & track"},
    {"endpoint": "trip_list", "label": "Trips"},
    {"endpoint": "vehicle_list", "label": "Fleet"},
    {"endpoint": "reports", "label": "IRS reports"},
]

db.init_db()
app.teardown_appcontext(db.close_db)


def org_id() -> int:
    return auth.current_org()


@app.context_processor
def portal_context():
    o = db.org(org_id()) if auth.current_org() else None
    return {
        "portal_name": PORTAL_NAME,
        "business_name": o["name"] if o else "",
        "is_demo": bool(o and o["is_demo"]),
        "tabs": TABS,
        "current_user": auth.current_user(),
        "csrf_token": auth.csrf_token,
        "sources": db.SOURCES,
    }


@app.template_filter("money")
def money(x):
    return "—" if x is None else f"${x:,.2f}"


@app.template_filter("mi")
def mi(x):
    if x is None:
        return "—"
    return f"{x:,.1f}" if abs(x - round(x)) > 0.05 else f"{round(x):,}"


@app.before_request
def csrf_protect():
    if request.method == "POST":
        auth.check_csrf()


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    # Location is only ever requested by this site's own pages.
    resp.headers.setdefault("Permissions-Policy", "geolocation=(self)")
    if auth.current_user():
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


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
    lat, lng = request.form.get(prefix + "_lat"), request.form.get(prefix + "_lng")
    try:
        p = (float(lat), float(lng))
        if not (-90 <= p[0] <= 90 and -180 <= p[1] <= 180):
            raise ValueError
        return p
    except (TypeError, ValueError):
        errors.append(f"Pick the {label} on the map or from the search results.")
        return None


def _with_value(trips, org):
    kinds = {v["id"]: v["kind"] for v in db.vehicles(org, include_inactive=True)}
    return [dict(t, value=irs.trip_value(t, kinds.get(t["vehicle_id"]))) for t in trips]


# ---------- sign-up, login, demo ----------

@app.route("/signup", methods=["GET", "POST"])
def signup():
    if not ALLOW_SIGNUP:
        abort(404)
    if auth.current_user():
        return redirect(url_for("dashboard"))
    if request.method == "GET":
        return render_template("signup.html", form={}, errors=[])
    f = request.form
    email, business = f.get("email", "").strip().lower(), f.get("business_name", "").strip()[:120]
    password = f.get("password", "")
    errors = []
    if not business:
        errors.append("Enter your business name.")
    if "@" not in email or "." not in email.split("@")[-1] or len(email) > 200:
        errors.append("Enter a valid email address.")
    if len(password) < auth.MIN_PASSWORD:
        errors.append(f"Use a password of at least {auth.MIN_PASSWORD} characters.")
    if password != f.get("password2", ""):
        errors.append("The two passwords don't match.")
    if not errors and db.user_by_email(email):
        errors.append("There's already an account with that email. Log in instead.")
    if errors:
        return render_template("signup.html", form=f, errors=errors), 400
    oid = db.create_org(business)
    db.create_user(oid, email, auth.hash_password(password))
    auth.log_in(db.user_by_email(email))
    return redirect(url_for("onboarding"))


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = auth.safe_next(request.args.get("next"))
    if auth.current_user():
        return redirect(next_url)
    ctx = {"next_url": next_url, "allow_signup": ALLOW_SIGNUP, "demo_mode": DEMO_MODE}
    if request.method == "GET":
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
    auth.log_in(user)
    return redirect(next_url)


@app.post("/demo")
def demo_login():
    if not DEMO_MODE:
        abort(404)
    auth.log_in(demo.ensure_demo())
    flash("You're in the demo fleet: sample data, safe to click around.")
    return redirect(url_for("dashboard"))


@app.post("/logout")
def logout():
    auth.log_out()
    return redirect(url_for("login"))


# ---------- onboarding: register the fleet by VIN ----------

@app.get("/onboarding")
@auth.login_required
def onboarding():
    return render_template("onboarding.html", vehicles=db.vehicles(org_id(), include_inactive=True))


@app.post("/onboarding/done")
@auth.login_required
def onboarding_done():
    if not db.vehicles(org_id()):
        flash("Add at least one vehicle first.")
        return redirect(url_for("onboarding"))
    db.update_org(org_id(), onboarded=1)
    flash("Fleet saved. Plan your first trip on the map, or log one by odometer.")
    return redirect(url_for("dashboard"))


@app.get("/api/vin/<raw>")
@auth.login_required
def api_vin(raw):
    v = vinlib.clean(raw)
    probs = vinlib.problems(v)
    if probs:
        return jsonify({"vin": v, "error": probs[0]}), 400
    d = vinlib.decode(v)
    return jsonify({"vin": v, "check_digit_ok": vinlib.check_digit_ok(v), **d,
                    "already": bool(db.vehicle_by_vin(org_id(), v))})


@app.post("/fleet/vin")
@auth.login_required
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
    data = {
        "name": name, "vin": v, "make": d.get("make", ""), "model": d.get("model", ""),
        "model_year": d.get("model_year", ""), "body_class": d.get("body_class", ""), "gvwr": d.get("gvwr", ""),
        "plate": request.form.get("plate", "").strip()[:20], "kind": d.get("kind") or "van",
        "placed_in_service": request.form.get("placed_in_service") or None,
        "gross_weight_lbs": _int(request.form.get("gross_weight_lbs"), "Taxable gross weight", errors, required=False),
    }
    if data["placed_in_service"]:
        try:
            date.fromisoformat(data["placed_in_service"])
        except ValueError:
            data["placed_in_service"] = None
    vid = db.save_vehicle(org_id(), data)
    odo = _int(request.form.get("odometer"), "Odometer", errors, required=False)
    if odo is not None:
        db.save_vehicle_year(vid, date.today().year, odo, None)
    msg = f"Added {name}"
    if not d:
        msg += " (couldn't reach the VIN decoder; you can fill in make and model later)"
    elif not d.get("found"):
        msg += " (NHTSA didn't recognise this VIN; check it)"
    elif not vinlib.check_digit_ok(v):
        msg += " (its check digit doesn't match: double-check the VIN)"
    flash(msg + ".")
    return redirect(back)


# ---------- dashboard ----------

@app.get("/")
@auth.login_required
def dashboard():
    o = db.org(org_id())
    vs = db.vehicles(org_id())
    if not o["onboarded"] and not vs:
        return redirect(url_for("onboarding"))
    year = date.today().year
    report = irs.year_report(org_id(), year)
    totals = {k: sum(s[k] for s in report["summaries"]) for k in ("business", "commuting", "trips")}
    money_back = sum(s["standard_deduction"] or 0 for s in report["summaries"])
    upcoming = _with_value(db.upcoming(org_id()), org_id())
    return render_template("dashboard.html", year=year, report=report, totals=totals, money_back=money_back,
                           recent=_with_value(db.trips(org_id(), limit=8), org_id()), upcoming=upcoming,
                           vehicles=vs, rate=irs.rate_on(date.today().isoformat()))


# ---------- map: plan, schedule, log ----------

@app.get("/api/geocode")
@auth.login_required
def api_geocode():
    try:
        return jsonify({"results": maps.geocode(request.args.get("q", ""))})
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
    rate = irs.rate_on(day) if len(day) == 10 else None
    return jsonify({**r, "rate": rate, "value": round(r["miles"] * rate, 2) if rate else None})


@app.route("/plan", methods=["GET", "POST"])
@auth.login_required
def plan():
    vs = db.vehicles(org_id())
    if not vs:
        flash("Register a vehicle first.")
        return redirect(url_for("onboarding"))
    if request.method == "GET":
        return render_template("plan.html", vehicles=vs, today=date.today().isoformat(),
                               depot=_last_origin())
    f = request.form
    errors: list[str] = []
    action = f.get("action", "schedule")
    vid = _int(f.get("vehicle_id"), "Vehicle", errors)
    if vid is not None and not db.vehicle(org_id(), vid):
        errors.append("Pick a vehicle.")
    kind = f.get("kind", "business")
    if kind not in db.KINDS:
        errors.append("Pick business, commuting or personal.")
    purpose = f.get("purpose", "").strip()[:500]
    if kind == "business" and len(purpose) < 3:
        errors.append("Business trips need a business purpose (the IRS asks for it).")
    try:
        day = date.fromisoformat(f.get("trip_date", ""))
    except ValueError:
        day, _ = None, errors.append("Pick a date.")
    a = _latlng("origin", errors, "starting point")
    b = _latlng("dest", errors, "destination")
    route = None
    if a and b:
        try:
            route = maps.route(a, b)  # recomputed here, so the saved miles can't be edited in the browser
        except maps.MapError as e:
            errors.append(str(e))
    if day and action == "log" and day > date.today():
        errors.append("You can only log trips that already happened. Use Schedule for future trips.")
    if day and action in ("schedule", "drive") and day < date.today():
        errors.append("That date is past. To record a trip you already drove, use Log as driven.")
    if errors:
        for e in errors:
            flash(e)
        return redirect(url_for("plan"))
    data = dict(vehicle_id=vid, trip_date=day.isoformat(), kind=kind, purpose=purpose,
                origin=f.get("origin", "").strip()[:200] or f"{a[0]:.5f}, {a[1]:.5f}",
                destination=f.get("destination", "").strip()[:200] or f"{b[0]:.5f}, {b[1]:.5f}",
                origin_lat=a[0], origin_lng=a[1], dest_lat=b[0], dest_lng=b[1], route_miles=route["miles"],
                miles_source="route")
    if action == "log":
        data.update(status="completed", miles=route["miles"])
        tid = db.add_trip(org_id(), data, auth.current_user())
        flash(f"Logged {route['miles']} {kind} miles (map route estimate). Edit it if the actual distance differed.")
        return redirect(url_for("trip_list"))
    data.update(status="planned", miles=0)
    tid = db.add_trip(org_id(), data, auth.current_user())
    if action == "drive":
        return redirect(url_for("drive", trip_id=tid))
    flash(f"Scheduled for {day.strftime('%a %b %-d')}: {route['miles']} miles.")
    return redirect(url_for("dashboard"))


def _last_origin():
    rows = db.trips(org_id(), limit=1)
    if rows and rows[0]["origin_lat"] is not None:
        t = rows[0]
        return {"label": t["destination"], "lat": t["dest_lat"], "lng": t["dest_lng"]}
    return None


@app.get("/trips/<int:trip_id>/drive")
@auth.login_required
def drive(trip_id):
    t = db.trip(org_id(), trip_id) or abort(404)
    if t["status"] == "completed":
        return redirect(url_for("edit_trip", trip_id=trip_id))
    return render_template("drive.html", trip=t, rate=irs.rate_on(date.today().isoformat()),
                           last_odo=db.last_odometer(t["vehicle_id"]))


@app.post("/api/trips/<int:trip_id>/start")
@auth.login_required
def api_start(trip_id):
    t = db.trip(org_id(), trip_id) or abort(404)
    if t["status"] == "planned":
        db.update_trip(org_id(), trip_id, {"status": "driving", "trip_date": date.today().isoformat()},
                       auth.current_user(), record=False)
    return jsonify({"ok": True})


@app.post("/api/trips/<int:trip_id>/finish")
@auth.login_required
def api_finish(trip_id):
    t = db.trip(org_id(), trip_id) or abort(404)
    if t["status"] == "completed":
        return jsonify({"error": "This trip is already logged."}), 400
    body = request.get_json(silent=True) or {}
    track = body.get("track") or []
    if not isinstance(track, list):
        track = []
    track = track[:5000]
    errors: list[str] = []
    start_odo = _int(body.get("start_odometer"), "Start odometer", errors, required=False)
    end_odo = _int(body.get("end_odometer"), "End odometer", errors, required=False)
    fields = {"status": "completed", "trip_date": date.today().isoformat(), "completed_at": db.now(),
              "track": json.dumps([[round(float(p[0]), 6), round(float(p[1]), 6)] for p in track
                                   if isinstance(p, list) and len(p) >= 2])}
    if start_odo is not None and end_odo is not None:
        if end_odo <= start_odo:
            return jsonify({"error": "End odometer must be higher than start odometer."}), 400
        fields.update(miles=end_odo - start_odo, miles_source="odometer",
                      start_odometer=start_odo, end_odometer=end_odo)
    else:
        gps = maps.track_miles(track)
        if gps >= 0.1:
            fields.update(miles=gps, miles_source="gps")
        elif body.get("use_route") and t["route_miles"]:
            fields.update(miles=t["route_miles"], miles_source="route")
        else:
            return jsonify({"error": "No GPS movement was recorded. Enter odometer readings, "
                                     "or use the map's route estimate."}), 400
    if errors:
        return jsonify({"error": errors[0]}), 400
    db.update_trip(org_id(), trip_id, fields, auth.current_user(), record=False)
    done = db.trip(org_id(), trip_id)
    v = db.vehicle(org_id(), done["vehicle_id"])
    return jsonify({"ok": True, "miles": done["miles"], "source": db.SOURCES[done["miles_source"]],
                    "value": irs.trip_value(done, v["kind"]), "redirect": url_for("dashboard")})


@app.post("/trips/<int:trip_id>/cancel")
@auth.login_required
def cancel_trip(trip_id):
    t = db.trip(org_id(), trip_id) or abort(404)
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
            errors.append("The trip date can't be in the future. Schedule future trips on the map.")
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
            data.update(miles=round(miles, 1), miles_source=f.get("miles_source") if f.get("miles_source") in db.SOURCES else "route")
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
    t = db.trip(org_id(), trip_id) or abort(404)
    if t["status"] != "completed":
        return redirect(url_for("drive", trip_id=trip_id))
    vs = db.vehicles(org_id(), include_inactive=True)
    if request.method == "POST":
        errors: list[str] = []
        data = _trip_from_form(errors, trip_id=trip_id)
        if errors:
            return render_template("trip_form.html", vehicles=vs, form=request.form, errors=errors,
                                   trip=t, history=db.trip_history(trip_id), last_odo={}), 400
        data.pop("status")
        if data.get("miles_source") != "odometer":
            data.update(start_odometer=None, end_odometer=None)
        db.update_trip(org_id(), trip_id, data, auth.current_user())
        flash("Trip updated. The earlier version is kept in its history.")
        return redirect(url_for("trip_list", year=data["trip_date"][:4]))
    form = dict(t)
    form["tolls_parking"] = f"{t['tolls_parking_cents'] / 100:.2f}" if t["tolls_parking_cents"] else ""
    return render_template("trip_form.html", vehicles=vs, form=form, errors=[], trip=t,
                           history=db.trip_history(trip_id), last_odo={})


@app.post("/trips/<int:trip_id>/delete")
@auth.login_required
def delete_trip(trip_id):
    t = db.trip(org_id(), trip_id) or abort(404)
    db.delete_trip(org_id(), trip_id, auth.current_user())
    flash("Trip removed from the log. A copy is kept in its history.")
    return redirect(url_for("trip_list", year=t["trip_date"][:4]))


@app.get("/trips")
@auth.login_required
def trip_list():
    year = _year_arg()
    vid = request.args.get("vehicle_id", "")
    vid = int(vid) if vid.isdigit() else None
    rows = _with_value(db.trips(org_id(), year=year, vehicle_id=vid), org_id())
    return render_template("trips.html", trips=rows, year=year, vehicle_id=vid,
                           vehicles=db.vehicles(org_id(), include_inactive=True),
                           edited=db.edited_trip_ids(org_id(), year),
                           total_value=sum(t["value"] or 0 for t in rows))


# ---------- fleet ----------

def _vehicle_from_form(errors: list) -> dict:
    f = request.form
    v = vinlib.clean(f.get("vin", ""))
    if v:
        for p in vinlib.problems(v):
            errors.append(p)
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
        errors.append("Give the vehicle a name, e.g. “Van 2” or “White Transit”.")
    if data["kind"] not in db.VEHICLE_KINDS:
        errors.append("Pick a vehicle type.")
    if data["placed_in_service"]:
        try:
            date.fromisoformat(data["placed_in_service"])
        except ValueError:
            errors.append("Date placed in service must be a date.")
    return data


@app.get("/fleet")
@auth.login_required
def vehicle_list():
    year = _year_arg()
    vs = db.vehicles(org_id(), include_inactive=True)
    return render_template("vehicles.html", vehicles=vs, year=year,
                           years={v["id"]: db.vehicle_year(v["id"], year) for v in vs}, last_odo=_odo_map(vs))


@app.route("/fleet/new", methods=["GET", "POST"])
@auth.login_required
def new_vehicle():
    if request.method == "POST":
        errors: list[str] = []
        data = _vehicle_from_form(errors)
        if data["vin"] and db.vehicle_by_vin(org_id(), data["vin"]):
            errors.append("That VIN is already in your fleet.")
        if errors:
            return render_template("vehicle_form.html", form=request.form, errors=errors), 400
        vid = db.save_vehicle(org_id(), data)
        flash(f"Added {data['name']}. Now enter its odometer reading for Jan 1.")
        return redirect(url_for("vehicle_list") + f"#v{vid}")
    return render_template("vehicle_form.html", form={"kind": "van", "other_vehicle_personal": 1, "active": 1},
                           errors=[])


@app.route("/fleet/<int:vehicle_id>/edit", methods=["GET", "POST"])
@auth.login_required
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
@auth.login_required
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
        flash(f"Saved {year} odometer readings.")
    return redirect(url_for("vehicle_list", year=year) + f"#v{vehicle_id}")


# ---------- reports ----------

@app.get("/reports")
@auth.login_required
def reports():
    year = _year_arg()
    return render_template("reports.html", year=year, report=irs.year_report(org_id(), year),
                           rates=irs.rate_periods(year))


@app.post("/settings")
@auth.login_required
def save_settings():
    name = request.form.get("business_name", "").strip()[:120]
    if name:
        db.update_org(org_id(), name=name)
        flash("Business name saved.")
    return redirect(url_for("reports", year=request.form.get("year", "")))


def _log_rows(year: int, vehicle_id: int | None):
    return sorted(_with_value(db.trips(org_id(), year=year, vehicle_id=vehicle_id), org_id()),
                  key=lambda t: (t["vehicle_name"], t["trip_date"], t["id"]))


@app.get("/reports/<int:year>/log.csv")
@auth.login_required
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
                    headers={"Content-Disposition": f'attachment; filename="mileage-log-{year}.csv"'})


@app.get("/reports/<int:year>/log")
@auth.login_required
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
            db.create_user(oid, email, auth.hash_password(password))
            click.echo(f"Created {email.strip().lower()} for {business}.")


@app.cli.command("seed-dev")
@click.option("--password", envvar="DEV_PASSWORD", default=None,
              help="Password for the dev account (default: generated, saved to data/dev-login.txt).")
def seed_dev(password):
    """Create the dev account with a sample fleet and a year of trips."""
    with app.app_context():
        user = demo.ensure_demo(password)
        trips = len(db.trips(user["org_id"]))
    click.echo(f"Dev account {demo.DEV_EMAIL}: {len(demo.VEHICLES)} vehicles, {trips} logged trips.")
    click.echo(f"Login details: {demo.dev_password_file()} (gitignored).")


if __name__ == "__main__":
    if PRODUCTION:
        sys.exit("PRODUCTION is set: start the site with gunicorn, not python app.py.")
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)), debug=True)
