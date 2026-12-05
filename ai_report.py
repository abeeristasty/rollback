"""AI-written mileage report, with Claude (Anthropic) or Groq.

The code computes every number; the model only writes the wording around them, from a fact
sheet of yearly totals (no individual trips, addresses or driver emails are sent). The
printable package puts code-generated tables next to the text, and check_numbers() flags
any figure in the text that isn't in the fact sheet.
"""

import json
import logging
import os
import re

from opentelemetry import trace

log = logging.getLogger(__name__)

tracer = trace.get_tracer(__name__)

ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-opus-5-5")
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
PROVIDERS = {"anthropic": "Anthropic (Claude)", "groq": "Groq"}

CONTENT_SCHEMA = {
    "type": "object",
    "properties": {
        "cover_letter": {"type": "string"},
        "summary": {"type": "string"},
        "methodology": {"type": "string"},
        "vehicle_notes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"vehicle": {"type": "string"}, "note": {"type": "string"}},
                "required": ["vehicle", "note"],
                "additionalProperties": False,
            },
        },
        "records_statement": {"type": "string"},
    },
    "required": ["cover_letter", "summary", "methodology", "vehicle_notes", "records_statement"],
    "additionalProperties": False,
}

SYSTEM = """You prepare the written parts of a business vehicle mileage substantiation package for a US
small business, for one tax year. The package is printed and kept with the tax records, given to a
tax preparer, or mailed to the IRS when the IRS asks for proof of a car and truck expense deduction.

You get a FACT SHEET in JSON. Rules:
- Use only numbers that appear in the fact sheet, written exactly as given (same rounding, $ and
  commas). Never compute new totals, percentages or dollar amounts, and never estimate.
- Don't invent facts: no names, addresses, dates, IRS notice numbers or taxpayer ID numbers that
  aren't in the fact sheet. Where the text needs one of these, write exactly one of these
  bracketed blanks, spelled exactly like this (the app fills them in later): [Taxpayer ID],
  [IRS notice number], [IRS notice date], [Address from your IRS notice], [Name], [Title], [Date].
  Use no other bracketed blanks.
- Plain, factual, professional English. No legal advice, no promises about the outcome, no hype.
- Say which form the figures belong on, as the fact sheet states it (Schedule C Part IV and
  line 9, or Form 4562 Part V).
- If the fact sheet lists warnings (missing odometer readings, the five-vehicle fleet rule,
  heavy trucks that can't use the standard rate), mention them honestly in the relevant section.

Write these fields:
Keep every field short and to the point; the tables and the log carry the detail.

- cover_letter (at most 220 words): a letter to the Internal Revenue Service from the business, enclosing the
  mileage records for the tax year. Address it "Internal Revenue Service" followed by the bracketed
  blank "[Address from your IRS notice]". Include "Re:" with the tax year and the form. End with a
  signature block of "[Name]", "[Title]" and "[Date]", each on its own line.
  Separate paragraphs with blank lines.
- summary (one paragraph, at most 90 words): vehicles, business miles, the standard mileage amount, and the IRS rate(s).
- methodology (one paragraph, at most 90 words): how the records were kept: logged trip by trip (the share logged within a day,
  from the fact sheet), how miles were measured (odometer readings vs map route distance), business
  purpose recorded for each business trip, edits preserved with history.
- vehicle_notes: one note per vehicle in the fact sheet, at most 35 words each, using its figures.
- records_statement (at most 50 words): a statement that the attached log is the taxpayer's contemporaneous
  record, ending with "[Name]" and "[Date]" for the signer."""


# ---------- API key: only from the server's private environment variables ----------

def server_key(provider: str) -> str | None:
    return os.environ.get("ANTHROPIC_API_KEY" if provider == "anthropic" else "GROQ_API_KEY") or None


# ---------- fact sheet ----------

def _fmt_money(x: float) -> str:
    return f"${x:,.2f}"


def build_facts(org, report: dict, year_trips: list, rates: list) -> dict:
    vehicles = []
    for s in report["summaries"]:
        v = s["vehicle"]
        vehicles.append({
            "vehicle": v["name"],
            "make_model": " ".join(x for x in (v["model_year"], v["make"], v["model"]) if x),
            "vin": v["vin"] or "not recorded",
            "type": v["kind"],
            "placed_in_service": v["placed_in_service"] or "not recorded",
            "trips_logged": s["trips"],
            "business_miles": f"{s['business']:,}",
            "commuting_miles": f"{s['commuting']:,}",
            "other_miles": f"{s['other']:,}",
            "total_miles": f"{s['total']:,}" if s["total_known"] else "not recorded (no Jan 1 / Dec 31 odometer readings)",
            "business_use_percent": f"{s['business_pct']}%",
            "tolls_and_parking": _fmt_money(s["tolls_parking"]),
            "standard_mileage_amount": _fmt_money(s["standard_deduction"]) if s["standard_deduction"] is not None
            else "not applicable (actual expenses)",
            "warnings": s["warnings"],
        })
    n = len(year_trips)
    by_source = {}
    same_day = 0
    for t in year_trips:
        by_source[t["miles_source"]] = by_source.get(t["miles_source"], 0) + 1
        if t["created_at"][:10] <= t["trip_date"] or t["created_at"][:10] == t["trip_date"]:
            same_day += 1
    total_std = sum(s["standard_deduction"] or 0 for s in report["summaries"])
    total_business = sum(s["business"] for s in report["summaries"])
    return {
        "tax_year": report["year"],
        "business_name": org["legal_name"] or org["name"],
        "owner_name": org["owner_name"] or "not given",
        "business_address": org["address"] or "not given",
        "trips_logged": f"{n:,}",
        "trips_logged_on_the_day_driven": f"{round(100 * same_day / n) if n else 0}%",
        "miles_measured_by": {("odometer readings" if k == "odometer" else "map route distance"): f"{v:,} trips"
                              for k, v in by_source.items()},
        "trips_edited_after_logging": f"{len(report['edited']):,}",
        "total_business_miles": f"{total_business:,}",
        "total_standard_mileage_amount": _fmt_money(total_std),
        "irs_business_rates": [f"{r * 100:g} cents per mile from {a} to {b} ({src})" for a, b, r, src in rates],
        "where_it_goes": "Schedule C (Form 1040) line 9 (car and truck expenses) and Part IV, lines 43-47b; "
                         "or Form 4562 Part V, Section B, lines 30-36 if the vehicle is depreciated.",
        "fleet_rule_days": [f"{d} ({k} vehicles)" for d, k in report["fleet_days"][:10]],
        "vehicles": vehicles,
    }


# ---------- generation ----------

class ReportError(Exception):
    pass


def _parse(text: str) -> dict:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if m:
        text = m.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ReportError("The AI didn't return the report in the expected format. Try again.")
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError as e:
        raise ReportError("The AI's reply couldn't be read. Try again.") from e
    missing = [k for k in CONTENT_SCHEMA["required"] if k not in data]
    if missing:
        raise ReportError(f"The AI's reply was missing: {', '.join(missing)}. Try again.")
    data["vehicle_notes"] = [n for n in data.get("vehicle_notes", []) if isinstance(n, dict)]
    return data


# The bracketed blanks the AI may write, and the saved letter detail that fills each one.
PLACEHOLDERS = {
    "[Taxpayer ID]": "taxpayer_id",
    "[IRS notice number]": "notice_number",
    "[IRS notice date]": "notice_date",
    "[Address from your IRS notice]": "irs_address",
    "[Name]": "signer_name",
    "[Title]": "signer_title",
    "[Date]": "sign_date",
}
# Spellings older reports used.
_LEGACY = {"[IRS notice number and date]": ("notice_number", "notice_date")}


def fill_blanks(content: dict, details: dict) -> tuple[dict, list[str]]:
    """Copy of the report text with saved letter details written into its bracketed blanks,
    plus the blanks still empty. Done at display time, so editing details never needs a new report."""
    left: set[str] = set()

    def fill(text: str) -> str:
        for ph, field in PLACEHOLDERS.items():
            if ph in text:
                if details.get(field):
                    text = text.replace(ph, details[field])
                else:
                    left.add(ph)
        for ph, fields in _LEGACY.items():
            if ph in text:
                vals = [details[f] for f in fields if details.get(f)]
                if len(vals) == len(fields):
                    text = text.replace(ph, ", ".join(vals))
                else:
                    left.add(ph)
        left.update(m for m in re.findall(r"\[[^\[\]\n]{2,60}\]", text))
        return text

    out = dict(content)
    for k in ("cover_letter", "summary", "methodology", "records_statement"):
        if isinstance(out.get(k), str):
            out[k] = fill(out[k])
    out["vehicle_notes"] = [dict(n, note=fill(n.get("note", ""))) for n in content.get("vehicle_notes", [])]
    return out, sorted(left)


def facts_hash(facts: dict) -> str:
    """Fingerprint of a fact sheet, so an unchanged year reuses the last report instead of waiting on the AI."""
    import hashlib
    return hashlib.sha256((SYSTEM + json.dumps(facts, sort_keys=True)).encode()).hexdigest()[:24]


def _user_message(facts: dict) -> str:
    return "FACT SHEET (JSON):\n" + json.dumps(facts, indent=1) + "\n\nWrite the report fields."


def generate(provider: str, api_key: str, facts: dict) -> tuple[dict, str]:
    """Returns (content, model). Raises ReportError with a message for the page."""
    with tracer.start_as_current_span("ai_report.generate") as span:
        span.set_attribute("ai.provider", provider)
        span.set_attribute("report.year", facts.get("tax_year", 0) or 0)
        span.set_attribute("report.vehicle_count", len(facts.get("vehicles", [])))
        if provider == "anthropic":
            return _anthropic(api_key, facts), ANTHROPIC_MODEL
        if provider == "groq":
            return _groq(api_key, facts), GROQ_MODEL
        raise ReportError("AI reports aren't available right now. Try again later.")


def _anthropic(api_key: str, facts: dict) -> dict:
    import anthropic
    client = anthropic.Anthropic(api_key=api_key)
    try:
        with client.beta.messages.stream(
            model=ANTHROPIC_MODEL,
            max_tokens=32000,
            # Low effort: the job is wording around fixed figures, so deep thinking only adds wait.
            output_config={"effort": "low",
                           "format": {"type": "json_schema", "schema": CONTENT_SCHEMA}},
            # If a safety classifier declines, the API retries on a fallback model.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM,
            messages=[{"role": "user", "content": _user_message(facts)}],
        ) as stream:
            msg = stream.get_final_message()
    except anthropic.AuthenticationError:
        log.error("Anthropic rejected the server's API key (check ANTHROPIC_API_KEY)")
        raise ReportError("AI reports aren't available right now. Try again later.")
    except anthropic.PermissionDeniedError:
        log.error("The Anthropic key can't use %s", ANTHROPIC_MODEL)
        raise ReportError("AI reports aren't available right now. Try again later.")
    except anthropic.RateLimitError:
        log.warning("Anthropic rate limit hit")
        raise ReportError("The AI is busy right now. Wait a minute and try again.")
    except anthropic.APIStatusError as e:
        log.warning("Anthropic returned %s: %s", e.status_code, e)
        raise ReportError("Couldn't write the report just now. Try again shortly.")
    except anthropic.APIConnectionError as e:
        log.warning("Couldn't reach Anthropic: %s", e)
        raise ReportError("Couldn't write the report just now. Try again shortly.")
    if msg.stop_reason == "refusal":
        raise ReportError("The AI declined to write this report.")
    if msg.stop_reason == "max_tokens":
        raise ReportError("The AI's reply was cut off. Try again.")
    return _parse("".join(b.text for b in msg.content if b.type == "text"))


def _groq(api_key: str, facts: dict) -> dict:
    import groq
    client = groq.Groq(api_key=api_key)
    schema_hint = ("Reply with one JSON object only, with exactly these keys: cover_letter, summary, "
                   "methodology, vehicle_notes (an array of {\"vehicle\", \"note\"}), records_statement.")
    try:
        resp = client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[{"role": "system", "content": SYSTEM + "\n\n" + schema_hint},
                      {"role": "user", "content": _user_message(facts)}],
            response_format={"type": "json_object"},
            max_completion_tokens=8000,
        )
    except groq.AuthenticationError:
        log.error("Groq rejected the server's API key (check GROQ_API_KEY)")
        raise ReportError("AI reports aren't available right now. Try again later.")
    except groq.RateLimitError:
        log.warning("Groq rate limit hit")
        raise ReportError("The AI is busy right now. Wait a minute and try again.")
    except groq.APIStatusError as e:
        log.warning("Groq returned %s: %s", e.status_code, e)
        raise ReportError("Couldn't write the report just now. Try again shortly.")
    except groq.APIConnectionError as e:
        log.warning("Couldn't reach Groq: %s", e)
        raise ReportError("Couldn't write the report just now. Try again shortly.")
    choice = resp.choices[0]
    if choice.finish_reason == "length":
        raise ReportError("The AI's reply was cut off. Try again.")
    return _parse(choice.message.content or "")


# ---------- check the text against the facts ----------

_NUM = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?|\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b|\b\d+(?:\.\d+)?%|\b\d+(?:\.\d+)?\s+(?:miles?|cents)\b")


def _norm(tok: str) -> str:
    return re.sub(r"[\s$,%]|miles?|cents", "", tok.lower())


def check_numbers(content: dict, facts: dict) -> list[str]:
    """Figures in the AI's text that don't appear anywhere in the fact sheet."""
    allowed = {_norm(m) for m in _NUM.findall(json.dumps(facts))}
    allowed |= {_norm(str(x)) for x in re.findall(r"\d+(?:\.\d+)?", json.dumps(facts))}
    text = json.dumps(content)
    bad = []
    for m in _NUM.findall(text):
        if _norm(m) not in allowed and m not in bad:
            bad.append(m)
    return bad
