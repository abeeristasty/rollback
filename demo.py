"""Dev / demo account: a sample business with a fleet and a year of trips.

`flask --app app seed-dev` creates it (or the "Try the demo fleet" button does, when
DEMO_MODE is on). Everything in it is made up: the VINs are valid-format sample VINs,
and the places and road miles are real New Jersey locations.
"""

import random
import secrets
from datetime import date, timedelta

import auth
import db

DEV_EMAIL = "dev@milelog.test"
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
        return existing
    password = password or secrets.token_urlsafe(12)
    org_id = db.create_org(ORG_NAME, is_demo=True)
    db.create_user(org_id, DEV_EMAIL, auth.hash_password(password))
    dev_password_file().write_text(f"{DEV_EMAIL}\n{password}\n")
    dev_password_file().chmod(0o600)

    rng = random.Random(42)  # same sample data every time
    today = date.today()
    year_start = date(today.year, 1, 1)
    v_ids = []
    for spec in VEHICLES:
        start = spec.pop("start")
        vid = db.save_vehicle(org_id, spec)
        spec["start"] = start
        v_ids.append((vid, spec))

    for vid, spec in v_ids:
        odo = spec["start"]
        d = year_start
        while d < today:
            d += timedelta(days=1)
            if d.weekday() >= 5 or rng.random() < 0.25:
                continue
            if spec["kind"] == "heavy truck" and rng.random() < 0.85:
                continue  # the rig only runs now and then
            if spec.get("used_by_owner") and rng.random() < 0.5:
                odo = _trip(org_id, vid, d, "commuting", "home", "depot", 7.5, odo, "")
            stop = rng.choice(list(LEG_MILES))
            for leg in (("depot", stop), (stop, "depot")):
                purpose = PURPOSES[stop].format(c=rng.choice(CUSTOMERS))
                if leg[0] != "depot":
                    purpose = "Return to depot after " + purpose[0].lower() + purpose[1:]
                odo = _trip(org_id, vid, d, "business", leg[0], leg[1], LEG_MILES[stop], odo, purpose,
                            tolls=rng.choice([0, 0, 0, 2.5, 4.75]) if stop in ("jc", "port", "ewr") else 0)
            if spec.get("personal_use_off_duty") and rng.random() < 0.3:
                odo = _trip(org_id, vid, d, "personal", "depot", "montclair", 12.0, odo, "")
        db.save_vehicle_year(vid, today.year, spec["start"], None)

    # Two scheduled trips for the coming days.
    for days, stop in ((1, "paramus"), (2, "edison")):
        a, b = PLACES["depot"], PLACES[stop]
        db.add_trip(org_id, dict(vehicle_id=v_ids[0][0], trip_date=(today + timedelta(days=days)).isoformat(),
                                 kind="business", status="planned", miles=0, miles_source="route",
                                 route_miles=LEG_MILES[stop], origin=a[0], destination=b[0],
                                 origin_lat=a[1], origin_lng=a[2], dest_lat=b[1], dest_lng=b[2],
                                 purpose=PURPOSES[stop].format(c="Summit Office Supply")), DEV_EMAIL)
    db.update_org(org_id, onboarded=1)
    return db.user_by_email(DEV_EMAIL)


def _trip(org_id, vid, d, kind, a, b, miles, odo, purpose, tolls=0.0) -> int:
    end = odo + max(1, round(miles))
    pa, pb = PLACES[a], PLACES[b]
    db.add_trip(org_id, dict(vehicle_id=vid, trip_date=d.isoformat(), kind=kind, status="completed",
                             miles=end - odo, miles_source="odometer", start_odometer=odo, end_odometer=end,
                             origin=pa[0], destination=pb[0], origin_lat=pa[1], origin_lng=pa[2],
                             dest_lat=pb[1], dest_lng=pb[2], purpose=purpose,
                             tolls_parking_cents=round(tolls * 100)), DEV_EMAIL)
    return end
