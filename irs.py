"""IRS rules the reports apply. Every number here is from irs.gov; sources are noted inline.

This prepares figures for the forms; it doesn't file anything, and it isn't tax advice.
"""

from collections import defaultdict
from datetime import date

from opentelemetry import trace

import db

tracer = trace.get_tracer(__name__)

# Business standard mileage rate, $ per mile, by date range.
# Source: https://www.irs.gov/tax-professionals/standard-mileage-rates
# 2026 changed mid-year, so miles are split by trip date.
RATES = {
    2025: [("2025-01-01", "2025-12-31", 0.70, "IR-2024-312")],
    2026: [("2026-01-01", "2026-06-30", 0.725, "IR-2025-128"),
           ("2026-07-01", "2026-12-31", 0.76, "IR-2026-29")],
}

# Pub 463 allows the standard mileage rate for cars, counting vans, pickups and panel trucks as cars.
# Heavy trucks aren't covered, so they get no standard amount (actual expenses instead).
STANDARD_RATE_KINDS = {"car", "van", "light truck"}

FLEET_LIMIT = 5                # 5+ vehicles used at the same time: no standard rate (Pub 463)
HVUT_WEIGHT_LBS = 55_000        # Form 2290 applies at 55,000 lbs taxable gross weight or more
HVUT_MILE_LIMIT = 5_000         # suspended if used 5,000 miles or less in the period ...
HVUT_MILE_LIMIT_AG = 7_500      # ... or 7,500 for agricultural vehicles (Form 2290 instructions)


def rate_periods(year: int) -> list[tuple[str, str, float, str]]:
    return RATES.get(year, [])


def _miles(t) -> float:
    return float(t["miles"] or 0)


def rate_on(day: str) -> float | None:
    """IRS business rate in effect on a YYYY-MM-DD date, or None if not set here."""
    for start, end, rate, _src in RATES.get(int(day[:4]), []):
        if start <= day <= end:
            return rate
    return None


def trip_value(t, vehicle_kind: str | None = None) -> float | None:
    """What a business trip is worth at the IRS standard rate (+ tolls and parking).
    None for non-business trips, heavy trucks, or years without a rate."""
    if t["kind"] != "business" or (vehicle_kind and vehicle_kind not in STANDARD_RATE_KINDS):
        return None
    rate = rate_on(t["trip_date"])
    if rate is None:
        return None
    miles = t["miles"] if t["status"] == "completed" else (t["route_miles"] or t["miles"] or 0)
    return round(miles * rate + (t["tolls_parking_cents"] or 0) / 100, 2)


def vehicle_summary(v, year: int, year_trips: list) -> dict:
    trips = [t for t in year_trips if t["vehicle_id"] == v["id"]]
    by_kind = defaultdict(float)
    tolls = 0
    for t in trips:
        by_kind[t["kind"]] += _miles(t)
        if t["kind"] == "business":
            tolls += t["tolls_parking_cents"]

    # Form lines take whole miles.
    business, commuting, personal_logged = (round(by_kind[k]) for k in ("business", "commuting", "personal"))
    yr = db.vehicle_year(v["id"], year)
    total = None
    if yr and yr["start_odometer"] is not None and yr["end_odometer"] is not None:
        total = yr["end_odometer"] - yr["start_odometer"]
    other = (total - business - commuting) if total is not None else personal_logged

    warnings = []
    if total is None:
        warnings.append(f"Add this vehicle's odometer on Jan 1 and Dec 31, {year} (Fleet page). "
                        "The IRS asks for total miles for the year, and personal miles are worked out from it.")
    elif total < business + commuting:
        warnings.append(f"Odometer readings give {total:,} total miles, but logged business and commuting "
                        f"trips add up to {business + commuting:,}. Check the readings or the trips.")
        other = 0

    periods = []
    deduction = None
    if v["kind"] not in STANDARD_RATE_KINDS:
        warnings.append("The standard mileage rate is for cars, vans, pickups and panel trucks (Pub. 463), so no "
                        "standard amount is shown. For a heavy truck you deduct actual expenses; this log still "
                        "backs up its business-use percentage. Confirm with your tax preparer.")
    elif rate_periods(year):
        deduction = 0.0
        for start, end, rate, src in rate_periods(year):
            m = round(sum(_miles(t) for t in trips if t["kind"] == "business" and start <= t["trip_date"] <= end), 1)
            periods.append({"start": start, "end": end, "rate": rate, "source": src, "miles": m,
                            "amount": round(m * rate, 2)})
            deduction += m * rate
        deduction = round(deduction + tolls / 100, 2)
    else:
        warnings.append(f"No IRS standard mileage rate for {year} is set in this app yet (irs.py).")

    total_for_pct = total if total is not None else business + commuting + other
    pct = round(100 * business / total_for_pct, 1) if total_for_pct else 0.0
    yes_no = lambda b: "Yes" if b else "No"

    return {
        "vehicle": v,
        "trips": len(trips),
        "business": business, "commuting": commuting, "other": other, "total": total,
        "total_known": total is not None,
        "business_pct": pct,
        "tolls_parking": tolls / 100,
        "periods": periods,
        "standard_deduction": deduction,
        "warnings": warnings,
        # Schedule C (Form 1040) 2026, Part IV: use when claiming the standard mileage rate
        # and not otherwise required to file Form 4562.
        "schedule_c": [
            ("43", "Date placed in service for business", v["placed_in_service"] or "— add on Vehicles page"),
            ("44a", "Business miles", f"{business:,}"),
            ("44b", "Commuting miles", f"{commuting:,}"),
            ("44c", "Other miles", f"{other:,}"),
            ("45", "Available for personal use during off-duty hours?", yes_no(v["personal_use_off_duty"])),
            ("46", "Do you (or your spouse) have another vehicle available for personal use?",
             yes_no(v["other_vehicle_personal"])),
            ("47a", "Do you have evidence to support your deduction?", yes_no(trips)),
            ("47b", "If “Yes,” is the evidence written?", yes_no(trips)),
        ],
        # Form 4562 (2025 edition) Part V, Section B: use when claiming depreciation, or when
        # Form 4562 is required for another reason.
        "form_4562": [
            ("30", "Total business/investment miles (no commuting)", f"{business:,}"),
            ("31", "Total commuting miles", f"{commuting:,}"),
            ("32", "Total other personal (noncommuting) miles", f"{other:,}"),
            ("33", "Total miles driven during the year (30 + 31 + 32)", f"{business + commuting + other:,}"),
            ("34", "Available for personal use during off-duty hours?", yes_no(v["personal_use_off_duty"])),
            ("35", "Used primarily by a more than 5% owner or related person?", yes_no(v["used_by_owner"])),
            ("36", "Is another vehicle available for personal use?", yes_no(v["other_vehicle_personal"])),
        ],
    }


def fleet_days(year_trips: list) -> list[tuple[str, int]]:
    """Days with business trips in 5+ different vehicles. Pub 463 bars the standard rate if
    5+ vehicles are used for business at the same time; same day is a prompt to check, not proof."""
    per_day = defaultdict(set)
    for t in year_trips:
        if t["kind"] == "business":
            per_day[t["trip_date"]].add(t["vehicle_id"])
    return sorted((d, len(vs)) for d, vs in per_day.items() if len(vs) >= FLEET_LIMIT)


def hvut_periods(year: int) -> list[tuple[date, date]]:
    """Form 2290 tax periods (July 1 - June 30) that overlap this calendar year."""
    return [(date(year - 1, 7, 1), date(year, 6, 30)), (date(year, 7, 1), date(year + 1, 6, 30))]


def hvut_status(vehicles: list, year: int) -> list[dict]:
    """Miles per Form 2290 period for heavy vehicles, against the suspension limit.
    Counts every logged trip (business or not): the limit is on total use."""
    out = []
    heavy = [v for v in vehicles if (v["gross_weight_lbs"] or 0) >= HVUT_WEIGHT_LBS]
    for v in heavy:
        limit = HVUT_MILE_LIMIT_AG if v["agricultural"] else HVUT_MILE_LIMIT
        all_trips = db.trips(v["org_id"], vehicle_id=v["id"])
        for start, end in hvut_periods(year):
            miles = round(sum(_miles(t) for t in all_trips if start.isoformat() <= t["trip_date"] <= end.isoformat()))
            if miles > limit:
                status = "over"
            elif miles >= 0.8 * limit:
                status = "close"
            else:
                status = "under"
            out.append({"vehicle": v, "start": start, "end": end, "miles": miles, "limit": limit,
                        "status": status})
    return out


def year_report(org_id: int, year: int) -> dict:
    with tracer.start_as_current_span("irs.year_report") as span:
        span.set_attribute("report.year", year)
        report = _year_report(org_id, year)
        span.set_attribute("report.trip_count", report["trip_count"])
        span.set_attribute("report.vehicle_count", len(report["summaries"]))
        return report


def _year_report(org_id: int, year: int) -> dict:
    year_trips = db.trips(org_id, year=year)
    vs = db.vehicles(org_id, include_inactive=True)
    used = {t["vehicle_id"] for t in year_trips}
    summaries = [vehicle_summary(v, year, year_trips) for v in vs if v["active"] or v["id"] in used]
    return {
        "year": year,
        "summaries": summaries,
        "fleet_days": fleet_days(year_trips),
        "hvut": hvut_status(vs, year),
        "edited": db.edited_trip_ids(org_id, year),
        "trip_count": len(year_trips),
    }
