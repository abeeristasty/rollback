"""Free map services, called from the server so we can respect their usage rules:

- Nominatim (OpenStreetMap geocoding): at most 1 request per second, an identifying
  User-Agent, results cached, no search-as-you-type. https://operations.osmfoundation.org/policies/nominatim/
- Photon (komoot's OpenStreetMap search, built for search-as-you-type): the address box
  suggests places while you type. Fair use, results cached, requests spaced out.
  https://photon.komoot.io/
- OSRM public demo server (driving routes): light use only, about 1 request per second.
  https://github.com/Project-OSRM/osrm-backend/wiki/Demo-server
Map tiles are loaded by the browser from tile.openstreetmap.org, with attribution shown.

For real traffic, point NOMINATIM_URL / OSRM_URL at your own or a paid instance.
"""

import json
import math
import os
import threading
import time
import urllib.parse
import urllib.request

NOMINATIM_URL = os.environ.get("NOMINATIM_URL", "https://nominatim.openstreetmap.org")
OSRM_URL = os.environ.get("OSRM_URL", "https://router.project-osrm.org")
PHOTON_URL = os.environ.get("PHOTON_URL", "https://photon.komoot.io")
USER_AGENT = "MileLog/0.1 (business mileage log)" + (
    f" {os.environ['MAPS_CONTACT']}" if os.environ.get("MAPS_CONTACT") else "")
METERS_PER_MILE = 1609.344

_locks = {"nominatim": threading.Lock(), "osrm": threading.Lock(), "photon": threading.Lock()}
_last = {"nominatim": 0.0, "osrm": 0.0, "photon": 0.0}
_gap = {"nominatim": 1.1, "osrm": 1.1, "photon": 0.25}  # seconds between requests to each service
_cache: dict[str, object] = {}


class MapError(Exception):
    pass


def _get(service: str, url: str):
    if url in _cache:
        return _cache[url]
    with _locks[service]:  # one request at a time, spaced out per service
        wait = _gap[service] - (time.time() - _last[service])
        if wait > 0:
            time.sleep(wait)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
            with urllib.request.urlopen(req, timeout=6 if service == "photon" else 15) as resp:
                data = json.loads(resp.read().decode())
        except Exception as e:
            raise MapError(f"The map service didn't answer ({e.__class__.__name__}). Try again in a moment.") from e
        finally:
            _last[service] = time.time()
    if len(_cache) > 2000:
        _cache.clear()
    _cache[url] = data
    return data


def geocode(query: str) -> list[dict]:
    query = query.strip()[:200]
    if len(query) < 3:
        return []
    params = {"q": query, "format": "jsonv2", "limit": 5, "countrycodes": "us", "addressdetails": 0}
    data = _get("nominatim", f"{NOMINATIM_URL}/search?{urllib.parse.urlencode(params)}")
    return [{"label": d["display_name"], "lat": float(d["lat"]), "lng": float(d["lon"])} for d in data]


US_STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "District of Columbia": "DC", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
    "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA",
    "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS", "Missouri": "MO", "Montana": "MT",
    "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM",
    "New York": "NY", "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK",
    "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD",
    "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
    "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY", "Puerto Rico": "PR",
}


def _photon_label(p: dict) -> tuple[str, str]:
    """(title, detail) for a Photon feature: '1 Main St' / 'Livingston, NJ 07039'."""
    street = " ".join(x for x in (p.get("housenumber"), p.get("street")) if x)
    name = p.get("name") or ""
    title = name or street or p.get("city") or ""
    town = p.get("city") or p.get("town") or p.get("village") or p.get("district") or p.get("county") or ""
    state = US_STATES.get(p.get("state", ""), p.get("state", ""))
    tail = " ".join(x for x in (state, p.get("postcode")) if x)
    parts = []
    if name and street:
        parts.append(street)
    if town and town != title:
        parts.append(town)
    if tail:
        parts.append(tail)
    return title, ", ".join(parts)


def suggest(query: str, near: tuple[float, float] | None = None) -> list[dict]:
    """Places matching a partly typed address, for the live search box (US only)."""
    query = " ".join(query.split())[:120]
    if len(query) < 3:
        return []
    params = [("q", query), ("limit", 8), ("lang", "en"), ("countrycode", "US")]
    if near:
        params += [("lat", f"{near[0]:.2f}"), ("lon", f"{near[1]:.2f}"), ("location_bias_scale", "0.3")]
    data = _get("photon", f"{PHOTON_URL}/api/?{urllib.parse.urlencode(params)}")
    out, seen = [], set()
    for f in data.get("features", []):
        p = f.get("properties", {})
        if p.get("countrycode", "US").upper() != "US":
            continue
        lng, lat = f["geometry"]["coordinates"][:2]
        title, detail = _photon_label(p)
        if not title:
            continue
        label = f"{title}, {detail}" if detail else title
        if label in seen:
            continue
        seen.add(label)
        out.append({"title": title, "detail": detail, "label": label, "lat": float(lat), "lng": float(lng)})
    return out[:6]


def reverse(lat: float, lng: float) -> str:
    params = {"lat": f"{lat:.5f}", "lon": f"{lng:.5f}", "format": "jsonv2", "zoom": 18}
    data = _get("nominatim", f"{NOMINATIM_URL}/reverse?{urllib.parse.urlencode(params)}")
    return data.get("display_name") or f"{lat:.5f}, {lng:.5f}"


def route(a: tuple[float, float], b: tuple[float, float]) -> dict:
    """Driving route between two (lat, lng) points: miles, minutes, and [lat, lng] line."""
    coords = f"{a[1]:.5f},{a[0]:.5f};{b[1]:.5f},{b[0]:.5f}"
    data = _get("osrm", f"{OSRM_URL}/route/v1/driving/{coords}?overview=full&geometries=geojson")
    if data.get("code") != "Ok" or not data.get("routes"):
        raise MapError("No driving route found between those places.")
    r = data["routes"][0]
    return {
        "miles": round(r["distance"] / METERS_PER_MILE, 1),
        "minutes": round(r["duration"] / 60),
        "line": [[lat, lng] for lng, lat in r["geometry"]["coordinates"]],
    }


def haversine_miles(p: tuple[float, float], q: tuple[float, float]) -> float:
    lat1, lng1, lat2, lng2 = map(math.radians, (p[0], p[1], q[0], q[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 2 * 3958.8 * math.asin(math.sqrt(h))


def track_miles(points: list) -> float:
    """Distance along a GPS track. Skips jumps that would mean over 100 mph between fixes."""
    total, prev = 0.0, None
    for pt in points:
        try:
            lat, lng, t = float(pt[0]), float(pt[1]), float(pt[2]) if len(pt) > 2 else None
        except (TypeError, ValueError, IndexError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            continue
        if prev:
            d = haversine_miles(prev[:2], (lat, lng))
            dt_h = ((t - prev[2]) / 3_600_000) if (t and prev[2]) else None
            if dt_h and dt_h > 0 and d / dt_h > 100:
                continue  # GPS glitch
            total += d
        prev = (lat, lng, t)
    return round(total, 1)
