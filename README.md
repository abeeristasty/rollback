# Rollback

**Every business mile, rolled back into money.** A mileage log for small business fleets:
register vehicles by VIN, log trips in one tap from a map, see the money back for every
business mile, and print an AI-written, IRS-ready mileage package at tax time.

## What it does

1. **Sign up** (business name, email, password; "keep me logged in" for 30 days). Each account
   is its own business; businesses never see each other's data. Accounts and trips are stored in
   Postgres, so logins and logs persist. With an email service configured, new accounts confirm
   their email first (see below).
2. **Home is a gallery**, not a fixed path: every route you've driven is saved as an icon (most
   used first, "Today" on the ones you usually drive this weekday), next to your vehicles,
   scheduled trips and report tools. Tap a route to log it again in one go; search the gallery
   with `/`. Start anywhere: add a vehicle, log a trip or open reports in any order.
3. **Vehicles by VIN, or just a name.** VINs are checked (17 characters, check digit) and decoded
   with NHTSA's free vPIC API. Or name a vehicle while logging your first trip and add the VIN later.
4. **Log a trip in one tap.** The address box suggests places as you type (or tap the map, pick a
   recent place, or use your location). See the driving miles and money back, then **Log trip**,
   or **Schedule** it and tap **Log it** when it's done. Odometer logging is there too, the
   strongest record.
5. **Money back** per trip, per vehicle and for the year: business miles at the IRS standard rate
   (2026: 72.5¢ Jan–Jun, 76¢ Jul–Dec) plus tolls and parking. That's what you can deduct or
   reimburse tax-free; the actual tax saving depends on your bracket.
6. **IRS reports.** Per vehicle, the exact lines: Schedule C Part IV (43–47b) and line 9, or
   Form 4562 Part V (30–36). Flags the 5-vehicle fleet rule and the Form 2290 mileage limit.
   CSV and printable log.
7. **AI-written report** (Anthropic Claude or Groq, using the key set in the server's private
   environment variables; users never see or enter a key): a print-ready package with a cover letter to the IRS, a summary of how the records
   were kept, per-vehicle notes, the form-line worksheet and the full log. Rollback computes every
   number; the AI only writes the wording, receives only yearly totals (no trips, addresses or
   emails), and any figure in its text that doesn't match is flagged before you print. An
   unchanged year reopens the last report instantly instead of calling the AI again.
8. **Letter details** on the Reports page (taxpayer ID, IRS notice number and date, the address from
   the notice, signer): saved per tax year and written into the package's blanks when it's shown.
   They're never sent to the AI.

9. **Drivers.** The owner invites drivers from **Team** (a link to send, also emailed when email is
   set up). Drivers log their own trips, see only those, and get their own monthly statement;
   the owner sees everything, can make a password-reset link for a driver, and remove access.
10. **Photos.** Receipt photos (or PDFs) on trips and odometer photos on vehicles, shrunk in the
    browser before upload and stored in the database. Only real images and PDFs are accepted.
11. **Reminders and repeats.** Home asks for missing Jan 1 / Dec 31 odometer readings at the right
    time of year. A saved route can repeat weekly: its trips appear under Scheduled a week ahead.
12. **Reimbursement statements** per driver per month at the IRS rate, ready to print and sign.
13. **Your data.** Owners download everything as a ZIP (CSVs plus every photo); drivers download
    their trips. Owners can delete the whole business; drivers can delete their login.
14. **Phone app.** Installable from the browser (home-screen icon, "Log a trip" shortcut). Home
    opens without signal, and trips logged from a saved route offline are sent when back online.
15. **Forgot password** by email when an email service is set up.

A **disclaimer** (`/legal`) is linked on every page, at sign-up and on Reports: Rollback keeps
records and isn't tax, legal or accounting advice. It's a starting point; have it reviewed before
relying on it.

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
     (the AI key for reports; `ANTHROPIC_API_KEY` is used when both are set).
   - Optional, email verification: `RESEND_API_KEY` (or `BREVO_API_KEY`) and `EMAIL_FROM`, e.g.
     `Rollback <verify@yourdomain.com>`. Railway's Free/Hobby plans block SMTP, so Rollback uses the
     service's HTTPS API. The sender must be one the service lets you use (a verified domain or
     address). Leave these unset and sign-ups don't need verifying. Accounts that existed before
     you turn it on stay verified.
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
The shared demo can't change settings.

## Free services used

Map tiles from OpenStreetMap (shown in grayscale), live address suggestions by Photon (komoot's
OpenStreetMap search, built for search-as-you-type), place names and full searches by Nominatim,
driving distance by the OSRM demo server, VIN decoding by NHTSA vPIC. All free and keyless; the
server calls them and follows their usage rules (Nominatim about one request a second and never
as-you-type, caching everywhere). For heavy use, point `PHOTON_URL` / `NOMINATIM_URL` / `OSRM_URL`
at your own instances.

## iPhone app (`ios/`)

A native shell around the live site (`WKWebView`), so it always runs the latest web version. It adds
what a bare web view lacks: printing for reports and statements, a share sheet for CSV/ZIP exports,
camera and location prompts, pull to refresh, swipe back, a native offline screen, and the site's
offline Home (the app is limited to Rollback's own domain, which iOS requires for service workers).

```bash
brew install xcodegen
cd ios && xcodegen generate
xcodebuild -project Rollback.xcodeproj -scheme Rollback -configuration Release \
  -destination 'generic/platform=iOS' -archivePath build/Rollback.xcarchive \
  DEVELOPMENT_TEAM=<your team id> -allowProvisioningUpdates archive
xcodebuild -exportArchive -archivePath build/Rollback.xcarchive \
  -exportOptionsPlist ExportOptions.plist -exportPath build/ipa -allowProvisioningUpdates
```

With a free Apple account the .ipa installs only on your registered devices and expires after 7
days; the paid Developer Program ($99/year) gives a year, more devices, TestFlight and the App
Store. A web-view app may need more native features to pass App Store review.

