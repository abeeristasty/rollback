import csv
import io
import os
import secrets
import sys
from datetime import date, timedelta

import click
from dotenv import load_dotenv
from flask import (Flask, Response, abort, flash, redirect, render_template, request,
                   url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

import auth
import db
import irs

load_dotenv()

app = Flask(__name__)


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


ON_RENDER = bool(os.environ.get("RENDER"))
PRODUCTION = ON_RENDER or _flag("PRODUCTION")
_hops = int(os.environ.get("PROXY_HOPS") or (1 if (ON_RENDER or _flag("BEHIND_PROXY")) else 0))
if _hops:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_hops, x_proto=_hops, x_host=_hops)

secret = os.environ.get("SECRET_KEY")
if not secret:
    if PRODUCTION:
        sys.exit("SECRET_KEY is not set. Put a long random string in .env (or your host's settings).")
    # Local use: make a key once and keep it in the (gitignored) data folder, so restarts
    # don't log everyone out.
    key_file = auth.STATE_DIR / ".secret_key"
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
    {"endpoint": "new_trip", "label": "Log a trip"},
    {"endpoint": "trip_list", "label": "Trips"},
    {"endpoint": "vehicle_list", "label": "Vehicles"},
    {"endpoint": "reports", "label": "IRS reports"},
]

db.init_db()
app.teardown_appcontext(db.close_db)


@app.context_processor
def portal_context():
    return {
        "portal_name": PORTAL_NAME,
        "business_name": db.get_setting("business_name", "Your business") if auth.current_user() else "",
        "tabs": TABS,
        "current_user": auth.current_user(),
        "csrf_token": auth.csrf_token,
    }


@app.template_filter("money")
def money(x):
    return "—" if x is None else f"${x:,.2f}"


@app.before_request
def csrf_protect():
    if request.method == "POST":
        auth.check_csrf()


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if auth.current_user():
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


def _year_arg() -> int:
    y = request.args.get("year", "")
    return int(y) if y.isdigit() and 2000 <= int(y) <= 2100 else date.today().year


def _int(value: str, field: str, errors: list, required: bool = True, minimum: int = 0) -> int | None:
    value = (value or "").replace(",", "").strip()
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


# ---------- login ----------

@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = auth.safe_next(request.args.get("next"))
    if auth.current_user():
        return redirect(next_url)
    ctx = {"next_url": next_url, "no_accounts": not auth.load_users()}
    if request.method == "GET":
        return render_template("login.html", **ctx)

    email = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    if auth.too_many_failures(email):
        return render_template("login.html", email=email,
                               error="Too many attempts. Wait 10 minutes and try again.", **ctx), 429
    if not auth.verify(email, password):
        auth.record_failure(email)
        return render_template("login.html", email=email, error="Wrong email or password.", **ctx), 401
    auth.clear_failures()
    auth.log_in(email)
    return redirect(next_url)


@app.post("/logout")
def logout():
    auth.log_out()
    return redirect(url_for("login"))


# ---------- dashboard ----------

@app.get("/")
@auth.login_required
def dashboard():
    year = date.today().year
    report = irs.year_report(year)
    totals = {k: sum(s[k] for s in report["summaries"]) for k in ("business", "commuting", "trips")}
    deduction = sum(s["standard_deduction"] or 0 for s in report["summaries"])
    return render_template("dashboard.html", year=year, report=report, totals=totals,
                           deduction=deduction, recent=db.trips(limit=8), vehicles=db.vehicles())


# ---------- trips ----------

def _trip_from_form(errors: list, trip_id: int | None = None) -> dict:
    f = request.form
    data = {
        "vehicle_id": _int(f.get("vehicle_id"), "Vehicle", errors),
        "trip_date": f.get("trip_date", "").strip(),
        "kind": f.get("kind", "business"),
        "start_odometer": _int(f.get("start_odometer"), "Start odometer", errors),
        "end_odometer": _int(f.get("end_odometer"), "End odometer", errors),
        "origin": f.get("origin", "").strip()[:200],
        "destination": f.get("destination", "").strip()[:200],
        "purpose": f.get("purpose", "").strip()[:500],
        "tolls_parking_cents": 0,
    }
    if data["vehicle_id"] is not None and not db.vehicle(data["vehicle_id"]):
        errors.append("Pick a vehicle.")
    try:
        d = date.fromisoformat(data["trip_date"])
        if d > date.today():
            errors.append("The trip date can't be in the future.")
    except ValueError:
        errors.append("Enter the trip date.")
    if data["kind"] not in db.KINDS:
        errors.append("Pick business, commuting or personal.")
    s, e = data["start_odometer"], data["end_odometer"]
    if s is not None and e is not None:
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


@app.route("/trips/new", methods=["GET", "POST"])
@auth.login_required
def new_trip():
    vs = db.vehicles()
    if not vs:
        flash("Add a vehicle first.")
        return redirect(url_for("new_vehicle"))
    if request.method == "POST":
        errors: list[str] = []
        data = _trip_from_form(errors)
        if errors:
            return render_template("trip_form.html", vehicles=vs, form=request.form, errors=errors,
                                   last_odo={v["id"]: db.last_odometer(v["id"]) for v in vs}), 400
        db.add_trip(data, auth.current_user())
        flash(f"Logged {data['end_odometer'] - data['start_odometer']:,} {data['kind']} miles.")
        return redirect(url_for("dashboard"))
    last_vehicle = request.args.get("vehicle_id") or str(vs[0]["id"])
    return render_template("trip_form.html", vehicles=vs, errors=[],
                           form={"trip_date": date.today().isoformat(), "kind": "business",
                                 "vehicle_id": last_vehicle},
                           last_odo={v["id"]: db.last_odometer(v["id"]) for v in vs})


@app.route("/trips/<int:trip_id>/edit", methods=["GET", "POST"])
@auth.login_required
def edit_trip(trip_id):
    t = db.trip(trip_id) or abort(404)
    vs = db.vehicles(include_inactive=True)
    if request.method == "POST":
        errors: list[str] = []
        data = _trip_from_form(errors, trip_id=trip_id)
        if errors:
            return render_template("trip_form.html", vehicles=vs, form=request.form, errors=errors,
                                   trip=t, history=db.trip_history(trip_id), last_odo={}), 400
        db.update_trip(trip_id, data, auth.current_user())
        flash("Trip updated. The earlier version is kept in its history.")
        return redirect(url_for("trip_list", year=data["trip_date"][:4]))
    form = dict(t)
    form["tolls_parking"] = f"{t['tolls_parking_cents'] / 100:.2f}" if t["tolls_parking_cents"] else ""
    return render_template("trip_form.html", vehicles=vs, form=form, errors=[], trip=t,
                           history=db.trip_history(trip_id), last_odo={})


@app.post("/trips/<int:trip_id>/delete")
@auth.login_required
def delete_trip(trip_id):
    t = db.trip(trip_id) or abort(404)
    db.delete_trip(trip_id, auth.current_user())
    flash("Trip removed from the log. A copy is kept in its history.")
    return redirect(url_for("trip_list", year=t["trip_date"][:4]))


@app.get("/trips")
@auth.login_required
def trip_list():
    year = _year_arg()
    vid = request.args.get("vehicle_id", "")
    vid = int(vid) if vid.isdigit() else None
    rows = db.trips(year=year, vehicle_id=vid)
    return render_template("trips.html", trips=rows, year=year, vehicle_id=vid,
                           vehicles=db.vehicles(include_inactive=True),
                           edited=db.edited_trip_ids(year))


# ---------- vehicles ----------

def _vehicle_from_form(errors: list) -> dict:
    f = request.form
    data = {
        "name": f.get("name", "").strip()[:80],
        "plate": f.get("plate", "").strip()[:20],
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


@app.get("/vehicles")
@auth.login_required
def vehicle_list():
    year = _year_arg()
    vs = db.vehicles(include_inactive=True)
    years = {v["id"]: db.vehicle_year(v["id"], year) for v in vs}
    return render_template("vehicles.html", vehicles=vs, years=years, year=year,
                           last_odo={v["id"]: db.last_odometer(v["id"]) for v in vs})


@app.route("/vehicles/new", methods=["GET", "POST"])
@auth.login_required
def new_vehicle():
    if request.method == "POST":
        errors: list[str] = []
        data = _vehicle_from_form(errors)
        if errors:
            return render_template("vehicle_form.html", form=request.form, errors=errors), 400
        vid = db.save_vehicle(data)
        flash(f"Added {data['name']}. Now enter its odometer reading for Jan 1.")
        return redirect(url_for("vehicle_list") + f"#v{vid}")
    return render_template("vehicle_form.html", form={"kind": "van", "other_vehicle_personal": 1, "active": 1},
                           errors=[])


@app.route("/vehicles/<int:vehicle_id>/edit", methods=["GET", "POST"])
@auth.login_required
def edit_vehicle(vehicle_id):
    v = db.vehicle(vehicle_id) or abort(404)
    if request.method == "POST":
        errors: list[str] = []
        data = _vehicle_from_form(errors)
        if errors:
            return render_template("vehicle_form.html", form=request.form, errors=errors, vehicle=v), 400
        db.save_vehicle(data, vehicle_id)
        flash(f"Saved {data['name']}.")
        return redirect(url_for("vehicle_list"))
    return render_template("vehicle_form.html", form=dict(v), errors=[], vehicle=v)


@app.post("/vehicles/<int:vehicle_id>/odometer")
@auth.login_required
def save_odometer(vehicle_id):
    db.vehicle(vehicle_id) or abort(404)
    year = _int(request.form.get("year"), "Year", [], minimum=2000) or date.today().year
    errors: list[str] = []
    start = _int(request.form.get("start_odometer"), "Jan 1 reading", errors, required=False)
    end = _int(request.form.get("end_odometer"), "Dec 31 reading", errors, required=False)
    if start is not None and end is not None and end < start:
        errors.append("The Dec 31 reading can't be lower than the Jan 1 reading.")
    if errors:
        for e in errors:
            flash(e)
    else:
        db.save_vehicle_year(vehicle_id, year, start, end)
        flash(f"Saved {year} odometer readings.")
    return redirect(url_for("vehicle_list", year=year) + f"#v{vehicle_id}")


# ---------- reports ----------

@app.get("/reports")
@auth.login_required
def reports():
    year = _year_arg()
    return render_template("reports.html", year=year, report=irs.year_report(year),
                           rates=irs.rate_periods(year))


@app.post("/settings")
@auth.login_required
def save_settings():
    name = request.form.get("business_name", "").strip()[:120]
    if name:
        db.set_setting("business_name", name)
        flash("Business name saved.")
    return redirect(url_for("reports", year=request.form.get("year", "")))


def _log_rows(year: int, vehicle_id: int | None):
    rows = sorted(db.trips(year=year, vehicle_id=vehicle_id),
                  key=lambda t: (t["vehicle_name"], t["trip_date"], t["start_odometer"]))
    return rows


@app.get("/reports/<int:year>/log.csv")
@auth.login_required
def log_csv(year):
    vid = request.args.get("vehicle_id", "")
    rows = _log_rows(year, int(vid) if vid.isdigit() else None)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Vehicle", "Plate", "Date", "Driver", "Type", "Start odometer", "End odometer", "Miles",
                "From", "To", "Business purpose", "Tolls & parking ($)", "Logged at (UTC)", "Last edited (UTC)"])
    for t in rows:
        w.writerow([t["vehicle_name"], t["vehicle_plate"], t["trip_date"], t["driver"], t["kind"],
                    t["start_odometer"], t["end_odometer"], t["miles"], t["origin"], t["destination"],
                    t["purpose"], f"{t['tolls_parking_cents'] / 100:.2f}", t["created_at"],
                    t["updated_at"] if t["updated_at"] != t["created_at"] else ""])
    name = f"mileage-log-{year}.csv"
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/reports/<int:year>/log")
@auth.login_required
def log_print(year):
    vid = request.args.get("vehicle_id", "")
    vid = int(vid) if vid.isdigit() else None
    rows = _log_rows(year, vid)
    report = irs.year_report(year)
    summaries = [s for s in report["summaries"] if vid is None or s["vehicle"]["id"] == vid]
    by_vehicle: dict = {}
    for t in rows:
        by_vehicle.setdefault(t["vehicle_id"], []).append(t)
    return render_template("log_print.html", year=year, summaries=summaries, by_vehicle=by_vehicle,
                           edited=report["edited"], printed=date.today().isoformat())


@app.get("/healthz")
def healthz():
    return "ok"


# ---------- accounts (run on the server) ----------

@app.cli.command("add-user")
@click.argument("email")
@click.password_option()
def add_user(email, password):
    """Create or reset an account: flask --app app add-user owner@example.com"""
    if len(password) < 10:
        raise click.ClickException("Use a password of at least 10 characters.")
    auth.save_user(email, password)
    import json
    users = json.loads(auth.USERS_FILE.read_text())
    click.echo(f"Saved {email.strip().lower()} to {auth.USERS_FILE}.")
    click.echo("For hosts whose disk resets on deploy, set this environment variable:")
    click.echo("PORTAL_USERS=" + json.dumps(users, separators=(",", ":")))


if __name__ == "__main__":
    if PRODUCTION:
        sys.exit("PRODUCTION is set: start the site with gunicorn, not python app.py.")
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)), debug=True)
