# MileLog

A business mileage log for vehicles that drive for a business: delivery vans, service trucks,
the owner's car. Drivers log each trip from their phone; at tax time it produces the log the
IRS expects you to keep, and the per-vehicle totals for the lines you actually file.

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
./venv/bin/flask --app app add-user you@example.com     # create a login
./venv/bin/python app.py                                 # http://localhost:5000
```

The database (`data/mileage.sqlite3`) and accounts live in `data/`, which is gitignored.
Back it up: it's your tax record.

## Hosting

Run with gunicorn (`gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4`), with
`PRODUCTION=1`, a `SECRET_KEY`, and `STATE_DIR` pointing at a **persistent** disk.

`render.yaml` deploys a **demo** on Render's free plan, whose disk is wiped on every restart:
fine for showing the app, not for real records. For real use on Render, switch to a paid
instance, add a persistent disk (e.g. mounted at `/var/data`), and set `STATE_DIR=/var/data`.
