"""AI-written mileage report, with Claude (Anthropic) or Groq.

The code computes every number; the model only writes the wording around them, from a fact
sheet of yearly totals (no individual trips, addresses or driver emails are sent). The
printable package puts code-generated tables next to the text, and check_numbers() flags
any figure in the text that isn't in the fact sheet.
"""

import base64
import hashlib
import json
import os
import re

from cryptography.fernet import Fernet, InvalidToken
from opentelemetry import trace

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
  aren't in the fact sheet. Where the letter needs something missing, write a bracketed blank
  such as [Taxpayer ID] or [IRS notice number and date] for the taxpayer to fill in by hand.
- Plain, factual, professional English. No legal advice, no promises about the outcome, no hype.
- Say which form the figures belong on, as the fact sheet states it (Schedule C Part IV and
  line 9, or Form 4562 Part V).
- If the fact sheet lists warnings (missing odometer readings, the five-vehicle fleet rule,
  heavy trucks that can't use the standard rate), mention them honestly in the relevant section.

Write these fields:
- cover_letter: a one-page letter to the Internal Revenue Service from the business, enclosing the
  mileage records for the tax year. Address it "Internal Revenue Service" followed by the bracketed
  blank "[Address from your IRS notice]". Include "Re:" with the tax year and the form. End with a
  signature block using the owner name if given, else "[Name]", plus "[Title]" and "[Date]".
  Separate paragraphs with blank lines.
- summary: 1-2 paragraphs: vehicles, business miles, the standard mileage amount, and the IRS rate(s).
- methodology: how the records were kept: logged trip by trip (the share logged within a day,
  from the fact sheet), how miles were measured (odometer readings vs map route distance), business
  purpose recorded for each business trip, edits preserved with history.
- vehicle_notes: one short note per vehicle in the fact sheet, using its figures.
- records_statement: a short statement that the attached log is the taxpayer's contemporaneous
  record, with a line for the signature and date as bracketed blanks."""


# ---------- API key storage (encrypted at rest with the app's SECRET_KEY) ----------

def _fernet(secret_key: str) -> Fernet:
    digest = hashlib.sha256(("rollback-ai-key:" + secret_key).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_key(api_key: str, secret_key: str) -> str:
    return _fernet(secret_key).encrypt(api_key.strip().encode()).decode()


def decrypt_key(token: str, secret_key: str) -> str | None:
    if not token:
        return None
    try:
        return _fernet(secret_key).decrypt(token.encode()).decode()
    except InvalidToken:
        return None  # SECRET_KEY changed: the user has to enter the key again


def key_hint(api_key: str | None) -> str:
    return f"…{api_key[-4:]}" if api_key and len(api_key) > 8 else ""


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
        raise ReportError("Pick Anthropic or Groq in Settings.")


def _anthropic(api_key: str, facts: dict) -> dict:
    import anthropic
    client = anthropic.Anthropic(api_key=api_key)
    try:
        with client.beta.messages.stream(
            model=ANTHROPIC_MODEL,
            max_tokens=32000,
            output_config={"effort": "medium",
                           "format": {"type": "json_schema", "schema": CONTENT_SCHEMA}},
            # If a safety classifier declines, the API retries on a fallback model.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM,
            messages=[{"role": "user", "content": _user_message(facts)}],
        ) as stream:
            msg = stream.get_final_message()
    except anthropic.AuthenticationError:
        raise ReportError("Anthropic rejected the API key. Check it in Settings.")
    except anthropic.PermissionDeniedError:
        raise ReportError("This Anthropic key can't use that model. Check your Anthropic account.")
    except anthropic.RateLimitError:
        raise ReportError("Anthropic's rate limit was hit. Wait a minute and try again.")
    except anthropic.APIStatusError as e:
        raise ReportError(f"Anthropic returned an error ({e.status_code}). Try again shortly.")
    except anthropic.APIConnectionError:
        raise ReportError("Couldn't reach Anthropic. Check the server's internet connection.")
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
        raise ReportError("Groq rejected the API key. Check it in Settings.")
    except groq.RateLimitError:
        raise ReportError("Groq's rate limit was hit (the free tier is small). Wait a minute and try again.")
    except groq.APIStatusError as e:
        raise ReportError(f"Groq returned an error ({e.status_code}). Try again shortly.")
    except groq.APIConnectionError:
        raise ReportError("Couldn't reach Groq. Check the server's internet connection.")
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
