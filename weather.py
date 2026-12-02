"""Weather forecast for planning training: several weather models combined into one estimate.

Open-Meteo (free, no key) serves the forecasts of independent national weather models. Each day
is the median of the models that cover it (short-range models drop out after a few days), and
how much they disagree says how sure the forecast is. Only a location rounded to 1 decimal
(about 10 km) is sent. Used by the weather_forecast tool and the dashboard calendar.
"""

import json
import math
import statistics
import urllib.parse
import urllib.request

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
MODELS = {
    "ecmwf_ifs025": "ECMWF (Europe)",
    "gfs_seamless": "NOAA GFS (USA)",
    "icon_seamless": "DWD ICON (Germany)",
    "meteofrance_seamless": "Météo-France",
    "ukmo_seamless": "UK Met Office",
    "metno_seamless": "MET Norway",
    "gem_seamless": "GEM (Canada)",
}
VARIABLES = {
    "weather_code": "code", "temperature_2m_max": "tmax", "temperature_2m_min": "tmin",
    "precipitation_sum": "rain", "wind_speed_10m_max": "wind", "wind_gusts_10m_max": "gust",
    "wind_direction_10m_dominant": "dir",
}
RAIN_DAY_MM = 1.0  # a model "sees rain" on a day with at least this much
MAX_DAYS = 16


def _get(url: str, query: dict) -> dict:
    req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(query)}", headers={"User-Agent": "garmin-mcp"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def find_place(name: str) -> dict | None:
    """Place name -> {'lat', 'lon', 'name'} (Open-Meteo geocoding), or None."""
    hits = _get(GEOCODE_URL, {"name": name, "count": 1, "language": "en"}).get("results") or []
    if not hits:
        return None
    h = hits[0]
    label = ", ".join(x for x in (h.get("name"), h.get("admin1"), h.get("country")) if x)
    return {"lat": round(h["latitude"], 1), "lon": round(h["longitude"], 1), "name": label}


def _circular_mean(degrees: list[float]) -> float:
    s = sum(math.sin(math.radians(d)) for d in degrees)
    c = sum(math.cos(math.radians(d)) for d in degrees)
    return round(math.degrees(math.atan2(s, c)) % 360)


def _confidence(n: int, tmax: list[float], rain_chance: int, rains: list[float]) -> str:
    spread = max(tmax) - min(tmax)
    split_on_rain = 25 < rain_chance < 75
    if n < 3 or spread > 4 or (split_on_rain and max(rains) >= 5):
        return "low"
    if spread > 2 or split_on_rain:
        return "medium"
    return "high"


def forecast(lat: float, lon: float, days: int = MAX_DAYS) -> list[dict]:
    """One row per day: the models' median, the rain chance (share of models with rain) and
    a confidence from how much they disagree."""
    raw = _get(FORECAST_URL, {
        "latitude": round(lat, 1), "longitude": round(lon, 1), "timezone": "auto",
        "forecast_days": max(1, min(days, MAX_DAYS)), "daily": ",".join(VARIABLES), "models": ",".join(MODELS)})
    daily = raw["daily"]
    out = []
    for i, day in enumerate(daily["time"]):
        per = []
        for model in MODELS:
            row = {short: (daily.get(f"{var}_{model}") or [None] * (i + 1))[i] for var, short in VARIABLES.items()}
            if row["tmax"] is not None and row["tmin"] is not None:
                per.append(row)
        if not per:
            continue
        med = lambda key: round(statistics.median(r[key] for r in per if r[key] is not None), 1)  # noqa: E731
        rains = [r["rain"] or 0 for r in per]
        chance = round(100 * sum(x >= RAIN_DAY_MM for x in rains) / len(per))
        codes = sorted(r["code"] for r in per if r["code"] is not None)
        dirs = [r["dir"] for r in per if r["dir"] is not None]
        out.append({
            "date": day, "models": len(per),
            "tmax": med("tmax"), "tmin": med("tmin"),
            "rain": med("rain"), "rain_range": [round(min(rains), 1), round(max(rains), 1)], "rain_chance": chance,
            "wind": med("wind"), "gust": med("gust"), "dir": _circular_mean(dirs) if dirs else None,
            # WMO codes rise with severity (clear ... rain ... storm), so the median is a fair consensus.
            "code": statistics.median_low(codes) if codes else None,
            "confidence": _confidence(len(per), [r["tmax"] for r in per], chance, rains),
        })
    return out
