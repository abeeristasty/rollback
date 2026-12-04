# Rollback

**Every business mile, rolled back into money.** A mileage log for small business fleets:
register vehicles by VIN, log trips in one tap from a map, see the money back for every
business mile, and print an AI-written, IRS-ready mileage package at tax time.

## What it does

1. **Sign up** (business name, email, password; "keep me logged in" for 30 days). Each account
   is its own business; businesses never see each other's data. Accounts and trips are stored in
   Postgres, so logins and logs persist.
2. **Register the fleet by VIN.** VINs are checked (17 characters, check digit) and decoded with
   NHTSA's free vPIC API for make, model, year, body and weight class.
3. **Log a trip in one tap.** Search the destination (or tap the map, pick a recent place, or use
   your location), choose the vehicle and business purpose, and see the driving miles and money
   back. Then **Log trip**, or **Schedule** it and tap **Log it** when it's done. **Again** re-logs
   a route in one tap. Odometer logging is there too, the strongest record.
4. **Money back** per trip, per vehicle and for the year: business miles at the IRS standard rate
   (2026: 72.5¢ Jan–Jun, 76¢ Jul–Dec) plus tolls and parking. That's what you can deduct or
   reimburse tax-free; the actual tax saving depends on your bracket.
5. **IRS reports.** Per vehicle, the exact lines: Schedule C Part IV (43–47b) and line 9, or
   Form 4562 Part V (30–36). Flags the 5-vehicle fleet rule and the Form 2290 mileage limit.
   CSV and printable log.
6. **AI-written report** (Anthropic Claude or Groq, with your own key in Settings, stored
   encrypted): a print-ready package with a cover letter to the IRS, a summary of how the records
   were kept, per-vehicle notes, the form-line worksheet and the full log. Rollback computes every
   number; the AI only writes the wording, receives only yearly totals (no trips, addresses or
   emails), and any figure in its text that doesn't match is flagged before you print.

**What you actually send the IRS:** with your return you file the totals on Schedule C / Form 4562;
you keep the log. You mail the package if the IRS asks you to prove the deduction (to the address on
their notice). Rollback prepares records and numbers; it doesn't file anything and isn't tax advice.

## Deploy on Railway

1. **New Project → Deploy from GitHub repo** → pick this repo. Railway builds the `Dockerfile`.
2. In the project, **+ New → Database → PostgreSQL**.
3. In the app service's **Variables**, add:
   - `DATABASE_URL` = `${{Postgres.DATABASE_URL}}`
   - `SECRET_KEY` = a long random string (`python3 -c "import secrets; print(secrets.token_hex(32))"`).
     Keep it fixed: it signs logins and encrypts stored AI keys.
   - Optional: `DEMO_MODE=1` (demo button for judges), `ANTHROPIC_API_KEY` / `GROQ_API_KEY`
     (server-wide AI key, also used by the demo).
4. **Settings → Networking → Generate Domain** (port 8080). Open the `*.up.railway.app` URL.

Railway's Free plan ($0, $5 of usage a month) covers the app and Postgres for light use; services
sleep when idle and wake on the next request. Any Postgres works the same way through
`DATABASE_URL`, including free tiers like Neon or Supabase.

## Run locally

```bash
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
./venv/bin/python app.py      # http://localhost:5000 (SQLite in data/, gitignored)
```

`flask --app app seed-dev` creates **dev@rollback.test** ("Demo Logistics"): five vehicles with
valid sample VINs, a year of New Jersey trips, two scheduled trips; the password goes to
`data/dev-login.txt`. Locally, the login page's **Explore the demo fleet** button opens it.
The shared demo can't store API keys or change settings.

## Free services used

Map tiles from OpenStreetMap (shown in grayscale), address search by Nominatim, driving distance by
the OSRM demo server, VIN decoding by NHTSA vPIC. All free and keyless; the server calls them and
follows their usage rules (about one request a second, caching, no search-as-you-type). For heavy
use, point `NOMINATIM_URL` / `OSRM_URL` at your own instances.
