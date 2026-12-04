"""Free map services, called from the server so we can respect their usage rules:

- Nominatim (OpenStreetMap geocoding): at most 1 request per second, an identifying
  User-Agent, results cached, no search-as-you-type. https://operations.osmfoundation.org/policies/nominatim/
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
USER_AGENT = "MileLog/0.1 (business mileage log)" + (
    f" {os.environ['MAPS_CONTACT']}" if os.environ.get("MAPS_CONTACT") else "")
METERS_PER_MILE = 1609.344

_locks = {"nominatim": threading.Lock(), "osrm": threading.Lock()}
_last = {"nominatim": 0.0, "osrm": 0.0}
_cache: dict[str, object] = {}


class MapError(Exception):
    pass


def _get(service: str, url: str):
    if url in _cache:
        return _cache[url]
    with _locks[service]:  # one request at a time, at least 1.1 s apart
        wait = 1.1 - (time.time() - _last[service])
        if wait > 0:
            time.sleep(wait)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
            with urllib.request.urlopen(req, timeout=15) as resp:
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
