# MileLog

A business mileage log for vehicles that drive for a business: delivery vans, service trucks,
the owner's car. Sign up, register your fleet by VIN, then plan trips on a map, track drives
with your phone's GPS, and see the money back for every business mile. At tax time it produces
the log the IRS expects you to keep, and the per-vehicle totals for the lines you actually file.

## How it works

1. **Sign up** (business name, email, password). Each account is its own business with its own
   fleet; businesses never see each other's data.
2. **Register the fleet by VIN.** VINs are checked (17 characters, check digit) and decoded with
   NHTSA's free vPIC API for make, model, year, body and weight class.
3. **Plan & track** on an OpenStreetMap map: search the destination (or click the map, or use
   your current location), pick the vehicle and business purpose, and see the driving distance
   and the money back before you go. Then:
   - **Start driving now**: the phone's GPS records the route live (keep the page open with the
     screen on; phones pause GPS for background web pages). Odometer readings, if entered, win.
   - **Schedule** it for later, or **log as driven** using the map's route miles.
4. **Money back** shows per trip, per vehicle and for the year: business miles at the IRS
   standard rate plus tolls and parking. That's what you can deduct (or reimburse drivers
   tax-free); the actual tax saving depends on your bracket.

Every trip records how its miles were measured (odometer, GPS track, or map route estimate);
the IRS log shows it. Odometer readings are the strongest record.

## Dev account

`flask --app app seed-dev` creates **dev@milelog.test** with "Demo Logistics": five vehicles
with valid sample VINs (Ford Transit, Ram ProMaster, Chevy Express, F-150, Freightliner Cascadia),
a year of trips around northern New Jersey, and two scheduled trips. The password is written to
`data/dev-login.txt` (gitignored), or set it with `--password` / `DEV_PASSWORD`.
The login page's **Try the demo fleet** button opens it without a password: on by default
locally, and in production only with `DEMO_MODE=1`.

## Free map services

All free and keyless; the server calls them so it can follow their usage rules (about one
request a second, an identifying User-Agent, cached results, no search-as-you-type):
- Map tiles: OpenStreetMap (attribution shown on the map)
- Address search: Nominatim
- Driving distance and route line: OSRM public demo server
- VIN decoding: NHTSA vPIC

They're right for a demo or a small business. For heavier use, point `NOMINATIM_URL` and
`OSRM_URL` at your own instances or a paid provider.

## What you file, and what you keep

You don't send a mileage log to the IRS. You **keep** it (at least 3 years after filing) as
proof, and you **file** the totals:

| If you… | The totals go on |
|---|---|
| take the standard mileage rate and don't otherwise file Form 4562 | **Schedule C (Form 1040), Part IV**, lines 43–47b; the dollar amount goes on line 9 |
| depreciate the vehicle, or must file Form 4562 anyway | **Form 4562, Part V, Section B**, lines 30–36 |
| run a heavy truck (55,000 lbs+) | **Form 2290**: tracks the 5,000-mile suspension limit (7,500 agricultural) per July–June period |

The **IRS reports** tab fills both line tables per vehicle, exports the full log as CSV, and
prints a per-vehicle log (save as PDF) with odometer readings, routes, business purpose,
driver and when each trip was logged.

## IRS rules built in

From irs.gov (Pub. 463, 2026 Schedule C and instructions, 2025 Form 4562, Form 2290 instructions):

- **2026 business rate changed mid-year**: 72.5¢/mile Jan 1–Jun 30, 76¢ Jul 1–Dec 31. Miles are
  split by trip date. 2025: 70¢. Rates live in `irs.py`; add new years there.
- **Each trip records** date, start and end odometer, from, to, and business purpose (required for
  business trips). Commuting is tracked separately because it isn't deductible.
- **Total miles for the year** come from Jan 1 / Dec 31 odometer readings per vehicle;
  "other" personal miles = total − business − commuting.
- **Fleet rule**: 5+ vehicles used for business at the same time can't use the standard rate.
  Days with business trips in 5+ vehicles are flagged to check.
- **Heavy trucks** get no standard-rate amount (the standard rate covers cars, vans, pickups and
  panel trucks); their log backs up the business-use percentage for actual expenses.
- **Records you can trust**: trips are never hard-deleted, every edit keeps the earlier version,
  and each trip shows when it was logged. Odometer typos (end below start, overlapping trips,
  2,000+ miles in one trip, future dates) are rejected.

This prepares records and numbers; it doesn't file anything and isn't tax advice.

## Run locally

```bash
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
./venv/bin/python app.py              # http://localhost:5000: sign up, or try the demo fleet
./venv/bin/flask --app app seed-dev   # optional: create the dev account up front
```

The database (`data/mileage.sqlite3`) and accounts live in `data/`, which is gitignored.
Back it up: it's your tax record.

## Hosting

Run with gunicorn (`gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4`), with
`PRODUCTION=1`, a `SECRET_KEY`, and `STATE_DIR` pointing at a **persistent** disk.

GPS tracking needs HTTPS (browsers only share location with secure sites, or localhost).

`render.yaml` deploys a **demo** on Render's free plan, with the demo button on, whose disk is wiped on every restart:
fine for showing the app, not for real records. For real use on Render, switch to a paid
instance, add a persistent disk (e.g. mounted at `/var/data`), and set `STATE_DIR=/var/data`.
