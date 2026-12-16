"""Headless background weather lookup (Open-Meteo + wttr.in fallback).

Never opens a browser tab or window on screen; returns concise weather data
for JARVIS to speak directly to the user.
"""

from __future__ import annotations

from urllib.parse import quote_plus

import requests

_WMO_CODES_ES: dict[int, str] = {
    0: "despejado",
    1: "mayormente despejado",
    2: "parcialmente nublado",
    3: "nublado",
    45: "niebla",
    48: "niebla con escarcha",
    51: "llovizna ligera",
    53: "llovizna moderada",
    55: "llovizna intensa",
    61: "lluvia ligera",
    63: "lluvia moderada",
    65: "lluvia fuerte",
    71: "nieve ligera",
    73: "nieve moderada",
    75: "nieve intensa",
    80: "chubascos ligeros",
    81: "chubascos moderados",
    82: "chubascos fuertes",
    95: "tormenta eléctrica",
    96: "tormenta con granizo ligero",
    99: "tormenta con granizo fuerte",
}


def _fetch_open_meteo(city: str, when: str) -> str | None:
    geo = requests.get(
        "https://geocoding-api.open-meteo.com/v1/search",
        params={"name": city, "count": 1, "language": "es", "format": "json"},
        timeout=6,
    )
    geo.raise_for_status()
    results = (geo.json() or {}).get("results") or []
    if not results:
        return None
    loc = results[0]
    lat = loc["latitude"]
    lon = loc["longitude"]
    resolved_name = loc.get("name") or city
    country = loc.get("country") or ""
    label = f"{resolved_name}, {country}" if country else resolved_name

    fc = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": lat,
            "longitude": lon,
            "current": (
                "temperature_2m,apparent_temperature,relative_humidity_2m,"
                "precipitation_probability,weather_code,wind_speed_10m"
            ),
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
            "timezone": "auto",
            "forecast_days": 3,
        },
        timeout=6,
    )
    fc.raise_for_status()
    data = fc.json() or {}
    cur = data.get("current") or {}
    daily = data.get("daily") or {}

    when_low = (when or "today").strip().lower()
    if any(k in when_low for k in ("mañana", "tomorrow")) and len(daily.get("temperature_2m_max") or []) > 1:
        tmax = daily["temperature_2m_max"][1]
        tmin = daily["temperature_2m_min"][1]
        pprob = (daily.get("precipitation_probability_max") or [None, None])[1]
        wcode = (daily.get("weather_code") or [None, None])[1]
        desc = _WMO_CODES_ES.get(int(wcode), "variable") if wcode is not None else "variable"
        rain = f", probabilidad de lluvia {pprob}%" if pprob is not None else ""
        return f"Clima para mañana en {label}: {desc}, mínima {tmin}°C, máxima {tmax}°C{rain}."

    temp = cur.get("temperature_2m")
    if temp is None:
        return None
    feels = cur.get("apparent_temperature")
    hum = cur.get("relative_humidity_2m")
    wind = cur.get("wind_speed_10m")
    pprob = cur.get("precipitation_probability")
    wcode = cur.get("weather_code")
    desc = _WMO_CODES_ES.get(int(wcode), "variable") if wcode is not None else "variable"

    parts = [f"Clima en {label}: {temp}°C ({desc})"]
    if feels is not None:
        parts.append(f"sensación {feels}°C")
    if hum is not None:
        parts.append(f"humedad {hum}%")
    if pprob is not None:
        parts.append(f"lluvia {pprob}%")
    if wind is not None:
        parts.append(f"viento {wind} km/h")

    tmax_list = daily.get("temperature_2m_max") or []
    tmin_list = daily.get("temperature_2m_min") or []
    if tmax_list and tmin_list:
        parts.append(f"hoy mín {tmin_list[0]}°C / máx {tmax_list[0]}°C")
    return ", ".join(parts) + "."


def _fetch_wttr(city: str) -> str | None:
    resp = requests.get(
        f"https://wttr.in/{quote_plus(city)}?format=j1",
        headers={"User-Agent": "JARVIS-Weather/1.0"},
        timeout=6,
    )
    resp.raise_for_status()
    data = resp.json() or {}
    conds = data.get("current_condition") or []
    if not conds:
        return None
    c = conds[0]
    temp = c.get("temp_C", "?")
    feels = c.get("FeelsLikeC", "?")
    hum = c.get("humidity", "?")
    wind = c.get("windspeedKmph", "?")
    desc_list = c.get("weatherDesc") or []
    desc = desc_list[0].get("value", "") if desc_list else ""
    return (
        f"Clima en {city}: {temp}°C ({desc}), sensación {feels}°C, "
        f"humedad {hum}%, viento {wind} km/h."
    )


def weather_action(
    parameters: dict,
    player=None,
    session_memory=None,
) -> str:
    city = (parameters or {}).get("city")
    when = (parameters or {}).get("time", "today")

    if not city or not isinstance(city, str) or not city.strip():
        msg = "Sir, the city is missing for the weather report."
        _log(msg, player)
        return msg

    city = city.strip()
    when = (when or "today").strip()

    msg: str | None = None
    last_err: str | None = None
    try:
        msg = _fetch_open_meteo(city, when)
    except Exception as exc:
        last_err = str(exc)

    if not msg:
        try:
            msg = _fetch_wttr(city)
        except Exception as exc:
            last_err = str(exc)

    if not msg:
        msg = f"No pude consultar el clima para {city} en este momento ({last_err or 'sin datos'})."

    _log(msg, player)

    if session_memory:
        try:
            session_memory.set_last_search(query=f"weather in {city} {when}", response=msg)
        except Exception:
            pass

    return msg


def _log(message: str, player=None) -> None:
    print(f"[Weather] {message}")
    if player:
        try:
            player.write_log(f"JARVIS: {message}")
        except Exception:
            pass


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "weather_report",
    "description": "Fetches live weather report silently in the background (no browser window).",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "city": {
                "type": "STRING",
                "description": "City name",
            },
            "time": {
                "type": "STRING",
                "description": "Optional timeframe (today, tomorrow).",
            },
        },
        "required": ["city"],
    },
    "handler": weather_action,
}
