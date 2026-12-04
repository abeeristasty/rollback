"""VIN checks and decoding with NHTSA's free vPIC API (no key needed).

https://vpic.nhtsa.dot.gov/api/  e.g. /vehicles/DecodeVinValues/<VIN>?format=json
"""

import json
import re
import urllib.request

VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")   # 17 characters, never I, O or Q
_VALUES = {**{str(d): d for d in range(10)},
           **dict(zip("ABCDEFGH", range(1, 9))), **dict(zip("JKLMN", range(1, 6))), "P": 7, "R": 9,
           **dict(zip("STUVWXYZ", range(2, 10)))}
_WEIGHTS = [8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2]
_cache: dict[str, dict] = {}


def clean(vin: str) -> str:
    return re.sub(r"[\s-]", "", (vin or "").upper())


def check_digit(vin: str) -> str:
    total = sum(_VALUES[c] * w for c, w in zip(vin, _WEIGHTS))
    r = total % 11
    return "X" if r == 10 else str(r)


def problems(vin: str) -> list[str]:
    """Format problems that make a VIN unusable. The check digit is reported separately,
    because vehicles built outside North America may not use one."""
    if len(vin) != 17:
        return [f"A VIN has 17 characters; this one has {len(vin)}."]
    if not VIN_RE.match(vin):
        return ["A VIN uses only letters and digits, and never I, O or Q."]
    return []


def check_digit_ok(vin: str) -> bool:
    return vin[8] == check_digit(vin)


def _gvwr_lbs(text: str) -> int | None:
    """'Class 2H: 9,001 - 10,000 lb (...)' -> 10000 (upper bound of the class)."""
    nums = [int(n.replace(",", "")) for n in re.findall(r"(\d[\d,]*)\s*lb", text or "")]
    if not nums:
        m = re.findall(r"(\d{1,3}(?:,\d{3})+)", text or "")
        nums = [int(n.replace(",", "")) for n in m]
    return max(nums) if nums else None


def decode(vin: str) -> dict:
    """Ask NHTSA what this VIN is. Returns {} if the service can't be reached."""
    if vin in _cache:
        return _cache[vin]
    url = f"https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}?format=json"
    req = urllib.request.Request(url, headers={"User-Agent": "MileLog/0.1 (business mileage log)"})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            r = json.loads(resp.read().decode())["Results"][0]
    except Exception:
        return {}
    body = (r.get("BodyClass") or "").lower()
    vtype = (r.get("VehicleType") or "").lower()
    gvwr_lbs = _gvwr_lbs(r.get("GVWR") or "")
    if "van" in body:
        kind = "van"
    elif "truck" in vtype or "pickup" in body or "truck" in body:
        kind = "heavy truck" if (gvwr_lbs or 0) > 26_000 else "light truck"
    else:
        kind = "car"
    out = {
        "make": (r.get("Make") or "").title(),
        "model": r.get("Model") or "",
        "model_year": r.get("ModelYear") or "",
        "body_class": r.get("BodyClass") or "",
        "gvwr": r.get("GVWR") or "",
        "gvwr_lbs": gvwr_lbs,
        "kind": kind,
        "found": bool(r.get("Make")),
    }
    _cache[vin] = out
    return out
