"""Dev / demo account: a sample business with a fleet and a year of trips.

`flask --app app seed-dev` creates it (or the "Try the demo fleet" button does, when
DEMO_MODE is on). Everything in it is made up: the VINs are valid-format sample VINs,
and the places and road miles are real New Jersey locations.
"""

import hashlib
import random
import secrets
import struct
import zlib
from datetime import date, timedelta

import ai_report
import auth
import db
import irs

DEV_EMAIL = "dev@rollback.test"
ORG_NAME = "Demo Logistics (sample data)"

PLACES = {
    "depot": ("Livingston Mall, Livingston NJ", 40.7769, -74.35385),
    "port": ("Port Newark, Newark NJ", 40.69427, -74.13237),
    "ewr": ("Newark Liberty Airport cargo, Newark NJ", 40.68906, -74.17725),
    "paramus": ("Garden State Plaza, Paramus NJ", 40.91899, -74.07943),
    "morristown": ("Morristown Green, Morristown NJ", 40.79735, -74.48091),
    "jc": ("Newport Centre, Jersey City NJ", 40.72691, -74.03813),
    "montclair": ("Bloomfield Ave, Montclair NJ", 40.81319, -74.21667),
    "edison": ("Menlo Park Mall, Edison NJ", 40.54717, -74.33545),
    "home": ("Northfield Ave, West Orange NJ", 40.77572, -74.24377),
}
# One-way road miles from the depot (OSRM, looked up once).
LEG_MILES = {"port": 18.1, "ewr": 17.1, "paramus": 22.7, "morristown": 7.2, "jc": 22.1,
             "montclair": 12.0, "edison": 24.8}
PURPOSES = {
    "port": "Pick up container freight for {c}", "ewr": "Air cargo drop-off for {c}",
    "paramus": "Deliver order to {c} store", "morristown": "Customer delivery, {c}",
    "jc": "Deliver pallets to {c}", "montclair": "Restaurant supply run for {c}",
    "edison": "Warehouse transfer for {c}",
}
CUSTOMERS = ["Acme Hardware", "Bluebird Bakery", "Garden State Florals", "Harbor Freight Co-op",
             "Northside Pharmacy", "Summit Office Supply", "Riverview Deli"]

VEHICLES = [
    dict(name="Transit 1", vin="1FTBW2CM5HKA10427", make="Ford", model="Transit", model_year="2017",
         body_class="Cargo Van", gvwr="Class 2H: 9,001 - 10,000 lb", plate="NJ D41-AKX", kind="van",
         placed_in_service="2022-04-11", start=48210),
    dict(name="ProMaster", vin="3C6TRVDG8JE120586", make="Ram", model="ProMaster 2500", model_year="2018",
         body_class="Cargo Van", gvwr="Class 2H: 9,001 - 10,000 lb", plate="NJ D52-RMP", kind="van",
         placed_in_service="2023-01-09", start=61405),
    dict(name="Express", vin="1GCWGAFG1K1203315", make="Chevrolet", model="Express", model_year="2019",
         body_class="Cargo Van", gvwr="Class 2G: 8,001 - 9,000 lb", plate="NJ D63-CHX", kind="van",
         placed_in_service="2024-06-03", start=30988),
    dict(name="Owner's F-150", vin="1FTFW1E57MFA30912", make="Ford", model="F-150", model_year="2021",
         body_class="Pickup", gvwr="Class 2E: 6,001 - 7,000 lb", plate="NJ L77-OWN", kind="light truck",
         placed_in_service="2021-08-20", start=22140, personal_use_off_duty=1, used_by_owner=1),
    dict(name="Cascadia", vin="3AKJHHDR2KSKE4781", make="Freightliner", model="Cascadia", model_year="2019",
         body_class="Truck-Tractor", gvwr="Class 8: 33,001 lb and above", plate="NJ AT-9921", kind="heavy truck",
         gross_weight_lbs=80000, placed_in_service="2025-02-14", start=402300),
]


def dev_password_file():
    return db.STATE_DIR / "dev-login.txt"


def ensure_demo(password: str | None = None) -> dict:
    """Create the demo business if it doesn't exist. Returns the dev user row."""
    existing = db.user_by_email(DEV_EMAIL)
    if existing:
        if password:
            db.set_password(existing["id"], auth.hash_password(password))
        _ensure_extras(existing["org_id"])
        _ensure_incident(existing["org_id"])
        return existing
    password = password or secrets.token_urlsafe(12)
    org_id = db.create_org(ORG_NAME, is_demo=True)
    db.update_org(org_id, legal_name="Demo Logistics LLC (sample)", owner_name="Sample Owner",
                  address="Livingston, NJ (sample)")
    db.create_user(org_id, DEV_EMAIL, auth.hash_password(password))
    try:
        dev_password_file().parent.mkdir(parents=True, exist_ok=True)
        dev_password_file().write_text(f"{DEV_EMAIL}\n{password}\n")
        dev_password_file().chmod(0o600)
    except OSError:
        pass  # read-only disk on some hosts; the demo button doesn't need the password

    rng = random.Random(42)  # same sample data every time
    today = date.today()
    year_start = date(today.year, 1, 1)
    rows: list[dict] = []
    for spec in VEHICLES:
        spec = dict(spec)
        start = spec.pop("start")
        vid = db.save_vehicle(org_id, spec)
        odo = start
        d = year_start
        while d < today:
            d += timedelta(days=1)
            heavy = spec["kind"] == "heavy truck"
            # Vans and the pickup run weekdays; the rig runs some Saturdays, so there's never a
            # day with 5 vehicles out (which would trigger the IRS fleet rule).
            if heavy != (d.weekday() == 5) or (not heavy and d.weekday() == 6) or rng.random() < (0.5 if heavy else 0.25):
                continue
            if spec.get("used_by_owner") and rng.random() < 0.5:
                odo = _trip(rows, vid, d, "commuting", "home", "depot", 7.5, odo, "", rng)
            stop = rng.choice(list(LEG_MILES))
            for leg in (("depot", stop), (stop, "depot")):
                purpose = PURPOSES[stop].format(c=rng.choice(CUSTOMERS))
                if leg[0] != "depot":
                    purpose = "Return to depot after " + purpose[0].lower() + purpose[1:]
                odo = _trip(rows, vid, d, "business", leg[0], leg[1], LEG_MILES[stop], odo, purpose, rng,
                            tolls=rng.choice([0, 0, 0, 2.5, 4.75]) if stop in ("jc", "port", "ewr") else 0)
            if spec.get("personal_use_off_duty") and rng.random() < 0.3:
                odo = _trip(rows, vid, d, "personal", "depot", "montclair", 12.0, odo, "", rng)
        db.save_vehicle_year(vid, today.year, start, None)
        if spec["name"] == "Transit 1":
            transit = vid
    db.bulk_insert_trips(org_id, rows, DEV_EMAIL)

    # Two scheduled trips for the coming days.
    for days, stop in ((1, "paramus"), (2, "edison")):
        a, b = PLACES["depot"], PLACES[stop]
        db.add_trip(org_id, dict(vehicle_id=transit, trip_date=(today + timedelta(days=days)).isoformat(),
                                 kind="business", status="planned", miles=0, miles_source="route",
                                 route_miles=LEG_MILES[stop], origin=a[0], destination=b[0],
                                 origin_lat=a[1], origin_lng=a[2], dest_lat=b[1], dest_lng=b[2],
                                 purpose=PURPOSES[stop].format(c="Summit Office Supply")), DEV_EMAIL)
    db.update_org(org_id, onboarded=1)
    _ensure_extras(org_id)
    _ensure_incident(org_id)
    return db.user_by_email(DEV_EMAIL)


def _ensure_incident(org_id: int) -> None:
    """One sample accident with photos and a filled-in claim (added once; older demos get it on next login)."""
    if db.incidents(org_id):
        return
    van = next((v for v in db.vehicles(org_id, include_inactive=True) if v["name"] == "Transit 1"), None)
    if not van:
        return
    t = next((x for x in db.trips(org_id, vehicle_id=van["id"], limit=60) if x["kind"] == "business"), None)
    if not t:
        return
    iid = db.add_incident(org_id, {
        "trip_id": t["id"], "vehicle_id": van["id"], "driver": t["driver"], "occurred_on": t["trip_date"],
        "occurred_time": "14:20", "location": "Route 10 at Eisenhower Pkwy, Livingston NJ (sample)",
        "description": ("Stopped at the red light heading east on Route 10. A sedan behind us didn't stop in time "
                        "and hit the rear of the van at low speed. No one was hurt. We moved to the shoulder, "
                        "called the police and swapped insurance details. (Sample incident for the demo.)"),
        "injuries": "", "police_department": "Livingston Police Department", "police_report": "LPD-0000 (sample)",
        "other_name": "Sample Driver", "other_phone": "(555) 010-0000", "other_insurer": "Sample Mutual Insurance",
        "other_policy": "SM-000000 (sample)", "other_vehicle": "Gray sedan", "other_plate": "NJ SAMPLE",
        "witnesses": "Pedestrian at the corner; contact details on the police report.",
        "damage": "Rear bumper dented, right tail light cracked.", "estimate_cents": 124000,
        "insurer": "Sample Commercial Auto", "claim_number": "CLM-0000 (sample)", "status": "filed"}, DEV_EMAIL)
    for label, img in (("Rear bumper", _damage_png(1)), ("Scene", _damage_png(2))):
        db.add_attachment(org_id, "incident", "image/png", img, t["driver"], incident_id=iid, trip_id=t["id"],
                          label=label)


# ---------- everything else, so every page of the demo has something on it ----------

DRIVERS = [  # (name, email, vehicle they drive)
    ("Maria Lopez", "maria@rollback.test", "Transit 1"),
    ("Jordan Kim", "jordan@rollback.test", "ProMaster"),
    ("Sam Rivera", "sam@rollback.test", "Express"),
    ("Chris Ward", "chris@rollback.test", "Cascadia"),
]
PENDING = ("Taylor Brooks", "taylor@rollback.test")
INVITED = "alex@rollback.test"


def _ensure_extras(org_id: int) -> None:
    """Add drivers, a join request, an invite, weekly repeats, photos, letter details and a sample
    IRS report. Runs once per demo business (older demos get it on the next demo login)."""
    if any(u["role"] == "driver" for u in db.org_users(org_id)):
        return
    vehicles = {v["name"]: v for v in db.vehicles(org_id, include_inactive=True)}
    unusable = auth.hash_password(secrets.token_urlsafe(24))  # nobody logs in as these
    for name, email, vehicle in DRIVERS:
        if db.user_by_email(email):
            continue
        uid = db.create_user(org_id, email, unusable, role="driver", name=name)
        db.mark_verified(uid)
        db.touch_login(uid)
        if vehicle in vehicles:  # their vehicle's trips are theirs
            db.run("UPDATE trips SET driver = ? WHERE org_id = ? AND vehicle_id = ?",
                   (email, org_id, vehicles[vehicle]["id"]))
    if not db.user_by_email(PENDING[1]):
        uid = db.create_user(org_id, PENDING[1], unusable, role="driver", name=PENDING[0], approved=False)
        db.mark_verified(uid)
    db.create_invite(org_id, INVITED, hashlib.sha256(secrets.token_bytes(32)).hexdigest(), DEV_EMAIL)

    today = date.today()
    starts = today.isoformat()
    for vehicle, driver, stop, days in (("Transit 1", "maria@rollback.test", "edison", "0,2,4"),
                                        ("ProMaster", "jordan@rollback.test", "port", "1,3")):
        if vehicle not in vehicles:
            continue
        a, b = PLACES["depot"], PLACES[stop]
        db.add_recurring(org_id, {"vehicle_id": vehicles[vehicle]["id"], "driver": driver, "weekdays": days,
                                  "kind": "business", "purpose": PURPOSES[stop].format(c="Summit Office Supply"),
                                  "origin": a[0], "destination": b[0], "origin_lat": a[1], "origin_lng": a[2],
                                  "dest_lat": b[1], "dest_lng": b[2], "route_miles": LEG_MILES[stop],
                                  "starts_on": starts})

    # Receipt photos on the most recent trips with tolls, and Jan 1 odometer photos.
    with_tolls = [t for t in db.trips(org_id, limit=400) if t["tolls_parking_cents"]][:6]
    for t in with_tolls:
        db.add_attachment(org_id, "receipt", "image/png", _receipt_png(t["tolls_parking_cents"]), t["driver"],
                          trip_id=t["id"], label="Toll receipt")
    for name in ("Transit 1", "ProMaster"):
        if name in vehicles:
            db.add_attachment(org_id, "odometer", "image/png", _odometer_png(), DEV_EMAIL,
                              vehicle_id=vehicles[name]["id"], year=today.year, label=f"Jan 1 {today.year} odometer")

    db.save_report_details(org_id, today.year, {
        "taxpayer_id": "XX-XXX1234 (sample)", "notice_number": "CP2000 (sample)",
        "notice_date": (today - timedelta(days=30)).isoformat(),
        "irs_address": "Internal Revenue Service\n(sample address from the notice)",
        "signer_name": "Sample Owner", "signer_title": "Owner", "sign_date": today.isoformat()})
    _sample_report(org_id, today.year)


def _sample_report(org_id: int, year: int) -> None:
    """A written IRS package for the demo, built from the real fact sheet (no AI call)."""
    report = irs.year_report(org_id, year)
    if not report["trip_count"]:
        return
    facts = ai_report.build_facts(db.org(org_id), report, db.trips(org_id, year=year), irs.rate_periods(year))
    f = facts
    content = {
        "cover_letter": (
            "Internal Revenue Service\n[Address from your IRS notice]\n\n"
            f"Re: Tax year {f['tax_year']}, car and truck expenses (Schedule C, line 9). Taxpayer ID [Taxpayer ID]. "
            "Notice [IRS notice number] dated [IRS notice date].\n\n"
            f"Enclosed are the vehicle mileage records of {f['business_name']} for {f['tax_year']}, in response to "
            "your notice. The records show each business trip with its date, destination, business purpose and "
            f"miles. In total they show {f['total_business_miles']} business miles and a standard mileage amount "
            f"of {f['total_standard_mileage_amount']}.\n\n"
            "Please contact us if you need anything further.\n\n[Name]\n[Title]\n[Date]"),
        "summary": (
            f"{f['business_name']} logged {f['trips_logged']} trips in {f['tax_year']} across "
            f"{len(f['vehicles'])} vehicles, for {f['total_business_miles']} business miles. At the IRS standard "
            f"mileage rates for the year, plus tolls and parking, that comes to {f['total_standard_mileage_amount']}."),
        "methodology": (
            "Trips were recorded in Rollback as they were driven. "
            f"{f['trips_logged_on_the_day_driven']} were logged on the day driven. Miles come from odometer "
            "readings or the driving route between the start and end points, and every business trip records its "
            "purpose. Edits are kept with their earlier versions."),
        "vehicle_notes": [
            {"vehicle": v["vehicle"],
             "note": (f"{v['business_miles']} business miles, {v['business_use_percent']} business use; "
                      f"standard mileage amount {v['standard_mileage_amount']}.")}
            for v in f["vehicles"]],
        "records_statement": ("The attached log is our record of business use of these vehicles, kept at the time "
                              "of each trip.\n\n[Name]\n[Date]"),
        "_sample": True,
    }
    content["_unverified"] = ai_report.check_numbers(content, facts)
    content["_facts"] = ai_report.facts_hash(facts)
    db.save_ai_report(org_id, year, "sample", "sample report (no AI used)", content, DEV_EMAIL)


# ---------- small generated images (no image library needed) ----------

def _png(width: int, height: int, pixel) -> bytes:
    """Grayscale PNG from pixel(x, y) -> 0..255."""
    raw = b"".join(b"\x00" + bytes(pixel(x, y) for x in range(width)) for y in range(height))
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _receipt_png(cents: int) -> bytes:
    """A paper receipt: a header band, text-like lines, a dashed rule and a bold total."""
    rng = random.Random(cents)
    lines = [(40 + i * 22, rng.randint(90, 220)) for i in range(6)]
    def px(x, y):
        if 14 <= y <= 30 and 50 <= x <= 190:
            return 40
        for top, length in lines:
            if top <= y <= top + 7 and 20 <= x <= 20 + length:
                return 120
        if y == 186 and (x // 6) % 2 == 0:
            return 150
        if 200 <= y <= 214 and 140 <= x <= 220:
            return 20
        return 250 if (x + y) % 97 else 238
    return _png(240, 230, px)


def _damage_png(seed: int) -> bytes:
    """A simple photo stand-in: a vehicle panel with a dent and a crack line."""
    rng = random.Random(seed)
    cx, cy = rng.randint(90, 150), rng.randint(70, 100)
    def px(x, y):
        if y > 150:
            return 70                       # road
        d2 = (x - cx) ** 2 + ((y - cy) * 1.6) ** 2
        if d2 < 900:
            return 95 + int(d2 / 12)        # dent shading
        if abs((x - cx) - (y - cy) * 2) < 2 and abs(x - cx) < 60:
            return 40                       # crack
        return 185 + (x // 40) % 2 * 8      # panel
    return _png(240, 180, px)


def _odometer_png() -> bytes:
    """A dashboard odometer: a dark panel with six bright digit cells."""
    def px(x, y):
        if 40 <= y <= 80:
            cell = (x - 20) // 34
            if 0 <= cell < 6 and 4 <= (x - 20) % 34 <= 28:
                return 235 if (y - 40) % 20 > 3 else 200
        return 28 + (y // 12) % 2 * 6
    return _png(244, 120, px)


def _trip(rows, vid, d, kind, a, b, miles, odo, purpose, rng, tolls=0.0) -> int:
    pa, pb = PLACES[a], PLACES[b]
    end = odo + max(1, round(miles))
    row = dict(vehicle_id=vid, trip_date=d.isoformat(), kind=kind, status="completed",
               origin=pa[0], destination=pb[0], origin_lat=pa[1], origin_lng=pa[2],
               dest_lat=pb[1], dest_lng=pb[2], purpose=purpose, tolls_parking_cents=round(tolls * 100),
               completed_at=d.isoformat() + "T18:00:00+00:00", route_miles=miles)
    if rng.random() < 0.35:   # logged in one click from the map
        row.update(miles=miles, miles_source="route")
    else:                     # logged with odometer readings
        row.update(miles=end - odo, miles_source="odometer", start_odometer=odo, end_odometer=end)
    rows.append(row)
    return end
