"""actions/world_intel.py — JARVIS voice tool for World Intelligence & 3D Globe."""
from __future__ import annotations

import asyncio
import re
import threading
import webbrowser
from datetime import datetime, timezone
from typing import Any

from core import confirm, outcome
from core.world_intel.alerts import (
    format_rule_spanish,
    get_world_alert_watcher,
    normalize_alert_rule,
)
from core.world_intel.countries import get_country
from core.world_intel.geo import get_country_meta, resolve_country_query
from core.world_intel.service import (
    WorldIntelService,
    extract_event_magnitude,
    get_world_intel_service,
)
from dashboard.server import get_active_dashboard
from memory import config_manager

MAX_VOICE_ITEMS = 5
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

# Dedicated persistent background loop used when the dashboard server is not running,
# so httpx.AsyncClient & asyncio.Semaphore stay bound to a single live event loop.
_BG_LOOP: asyncio.AbstractEventLoop | None = None
_BG_LOOP_LOCK = threading.Lock()


def _get_bg_loop() -> asyncio.AbstractEventLoop:
    global _BG_LOOP
    with _BG_LOOP_LOCK:
        if _BG_LOOP is not None and _BG_LOOP.is_running():
            return _BG_LOOP
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _runner() -> None:
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        t = threading.Thread(target=_runner, name="world-intel-loop", daemon=True)
        t.start()
        ready.wait(timeout=2.0)
        _BG_LOOP = loop
        return loop


def _run_coro(coro: Any, *, dashboard: Any = None, timeout: float = 20.0) -> Any:
    """Execute an async coroutine safely from a sync tool handler."""
    dash_loop = getattr(dashboard, "_loop", None) if dashboard is not None else None
    if dash_loop is not None and dash_loop.is_running():
        fut = asyncio.run_coroutine_threadsafe(coro, dash_loop)
        return fut.result(timeout=timeout)
    loop = _get_bg_loop()
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout)


def _get_service(dashboard: Any = None) -> WorldIntelService:
    """Return the shared in-process WorldIntelService singleton."""
    if dashboard is not None:
        svc = getattr(dashboard, "_world_intel", None)
        if svc is not None:
            return svc
    return get_world_intel_service()


def _strip_urls(text: str) -> str:
    return re.sub(r"\s+", " ", _URL_RE.sub("", str(text or ""))).strip()


def _format_rel_time(iso_str: str | None, now: datetime | None = None) -> str:
    if not iso_str:
        return "reciente"
    try:
        dt = datetime.fromisoformat(str(iso_str).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now or datetime.now(timezone.utc)
        diff = max(0.0, (ref - dt).total_seconds())
    except ValueError:
        return "reciente"
    mins = int(diff // 60)
    if mins < 1:
        return "hace <1 min"
    if mins < 60:
        return f"hace {mins} min"
    hours = int(diff // 3600)
    if hours < 48:
        return f"hace {hours} h"
    days = int(diff // 86400)
    return f"hace {days} d"


def _format_stale_age(age_seconds: float | None) -> str:
    if age_seconds is None:
        return "datos en caché desactualizados"
    mins = max(1, int(age_seconds // 60))
    if mins < 60:
        return f"datos en caché de hace {mins} min"
    hours = mins // 60
    return f"datos en caché de hace {hours} h"


def _format_gdp(gdp: float | None) -> str:
    if gdp is None:
        return "N/D"
    if gdp >= 1e12:
        return f"{gdp / 1e12:.2f} B USD"
    if gdp >= 1e9:
        return f"{gdp / 1e9:.1f} mil M USD"
    if gdp >= 1e6:
        return f"{gdp / 1e6:.1f} M USD"
    return f"{gdp:.0f} USD"


def _show_hud(player: Any, title: str, lines: list[str]) -> None:
    if player is None or not lines:
        return
    fn = getattr(player, "show_content", None)
    if callable(fn):
        try:
            fn(title, "\n".join(lines))
        except Exception:
            pass


def _resolve_country_or_ask(country_raw: str | None) -> tuple[str | None, str | None, str | None]:
    """Return (iso2, name_es, None) on success, or (None, None, outcome.ask_str) on error."""
    if not country_raw or not str(country_raw).strip():
        return (
            None,
            None,
            outcome.ask("world_intel", "¿De qué país deseas la información?"),
        )
    iso2, suggestions = resolve_country_query(country_raw)
    if iso2:
        meta = get_country_meta(iso2) or get_country(iso2) or {}
        return iso2, str(meta.get("name_es") or iso2), None

    if suggestions:
        opts = ", ".join(f"{s['name_es']} ({s['iso2']})" for s in suggestions[:3])
        return (
            None,
            None,
            outcome.ask(
                "world_intel",
                f"No pude identificar '{country_raw}' con certeza. ¿Te refieres a: {opts}?",
                suggestions=opts,
            ),
        )
    return (
        None,
        None,
        outcome.ask(
            "world_intel",
            f"No encontré el país '{country_raw}'. Indica el nombre del país o su código ISO2.",
        ),
    )


def _handle_country_brief(
    svc: WorldIntelService,
    dashboard: Any,
    country_raw: str | None,
    player: Any,
) -> str:
    iso2, name_es, err = _resolve_country_or_ask(country_raw)
    if err:
        return err
    assert iso2 is not None and name_es is not None

    brief = _run_coro(svc.get_country_brief(iso2), dashboard=dashboard)
    data = brief.to_dict()

    voice_lines: list[str] = [f"{name_es} ({iso2}) · Hora local: {data['local_time']}"]

    econ = data.get("economy") or {}
    fx = data.get("fx") or {}
    econ_parts: list[str] = []
    if econ.get("gdp") is not None:
        yr = f" ({econ['year']})" if econ.get("year") else ""
        econ_parts.append(f"PIB {_format_gdp(econ['gdp'])}{yr}")
    if econ.get("inflation") is not None:
        econ_parts.append(f"Inflación {econ['inflation']:.1f}%")
    if fx.get("currency") and fx.get("rate_vs_usd") is not None:
        econ_parts.append(f"1 USD = {fx['rate_vs_usd']:.2f} {fx['currency']}")
    if econ_parts:
        voice_lines.append("Economía: " + " · ".join(econ_parts))

    news = (data.get("news") or [])[:MAX_VOICE_ITEMS]
    hud_lines = list(voice_lines)
    if news:
        voice_lines.append("Titulares:")
        hud_lines.append("\nTitulares:")
        for art in news:
            title = _strip_urls(art.get("title") or "")
            src = _strip_urls(art.get("severity_text") or art.get("source") or "Noticias")
            rel = _format_rel_time(art.get("time"))
            voice_lines.append(f"- {title} ({src}, {rel})")
            url = str(art.get("url") or "").strip()
            hud_lines.append(f"- {title} ({src}, {rel})" + (f"\n  {url}" if url else ""))

    nearby = (data.get("events") or [])[:MAX_VOICE_ITEMS]
    if nearby:
        voice_lines.append("Eventos cercanos:")
        hud_lines.append("\nEventos cercanos:")
        for ev in nearby:
            sev = _strip_urls(ev.get("severity_text") or ev.get("kind") or "")
            title = _strip_urls(ev.get("title") or "")
            rel = _format_rel_time(ev.get("time"))
            voice_lines.append(f"- {sev} · {title} ({rel})")
            url = str(ev.get("url") or "").strip()
            hud_lines.append(f"- {sev} · {title} ({rel})" + (f"\n  {url}" if url else ""))

    if data.get("stale"):
        ages = [
            m.get("age_seconds")
            for m in (data.get("sources") or {}).values()
            if isinstance(m, dict) and m.get("stale") and m.get("age_seconds") is not None
        ]
        note = _format_stale_age(max(ages) if ages else None)
        voice_lines.append(f"Nota: {note}.")
        hud_lines.append(f"\nNota: {note}.")

    _show_hud(player, f"Mundo · {name_es} ({iso2})", hud_lines)
    return outcome.untrusted("world_intel", "\n".join(voice_lines))


def _handle_economy(
    svc: WorldIntelService,
    dashboard: Any,
    country_raw: str | None,
    player: Any,
) -> str:
    iso2, name_es, err = _resolve_country_or_ask(country_raw)
    if err:
        return err
    assert iso2 is not None and name_es is not None

    async def _fetch_econ_fx():
        return await asyncio.gather(
            svc.get_economy(iso2),
            svc.get_fx_table(),
            return_exceptions=True,
        )

    res = _run_coro(_fetch_econ_fx(), dashboard=dashboard)
    econ, econ_meta = (
        ({"gdp": None, "inflation": None, "year": None}, {"stale": True, "age_seconds": None})
        if isinstance(res[0], BaseException)
        else res[0]
    )
    fx_table, fx_meta = (
        ({"rates": {}, "updated": None}, {"stale": True, "age_seconds": None})
        if isinstance(res[1], BaseException)
        else res[1]
    )

    meta = get_country(iso2) or {}
    currency = meta.get("currency")
    rate = (fx_table.get("rates") or {}).get(currency) if currency else None

    yr = f" ({econ['year']})" if econ.get("year") else ""
    infl = f"{econ['inflation']:.2f}%" if econ.get("inflation") is not None else "N/D"
    fx_txt = (
        f"1 USD = {rate:.2f} {currency}"
        if (currency and rate is not None)
        else (f"{currency} (N/D)" if currency else "N/D")
    )

    lines = [
        f"Economía de {name_es} ({iso2}):",
        f"- PIB{yr}: {_format_gdp(econ.get('gdp'))}",
        f"- Inflación{yr}: {infl}",
        f"- Tipo de cambio: {fx_txt}",
    ]
    if econ_meta.get("stale") or fx_meta.get("stale"):
        ages = [
            m.get("age_seconds")
            for m in (econ_meta, fx_meta)
            if m.get("stale") and m.get("age_seconds") is not None
        ]
        lines.append(f"Nota: {_format_stale_age(max(ages) if ages else None)}.")

    _show_hud(player, f"Economía · {name_es} ({iso2})", lines)
    return outcome.untrusted("world_intel", "\n".join(lines))


def _handle_quakes(
    svc: WorldIntelService,
    dashboard: Any,
    min_mag: float,
    hours: int,
    country_raw: str | None,
    player: Any,
) -> str:
    filter_iso2: str | None = None
    filter_name: str | None = None
    if country_raw:
        iso2, name_es, err = _resolve_country_or_ask(country_raw)
        if err:
            return err
        filter_iso2, filter_name = iso2, name_es

    quakes, meta = _run_coro(svc.get_quakes(), dashboard=dashboard)
    now = datetime.now(timezone.utc)
    cutoff_secs = max(1, int(hours)) * 3600.0

    filtered: list[tuple[float, dict[str, Any]]] = []
    for ev in quakes:
        mag = extract_event_magnitude(ev)
        if mag is None or mag < min_mag:
            continue
        if filter_iso2 and ev.get("country_iso2") != filter_iso2:
            from core.world_intel.geo import is_near_country

            if not is_near_country(filter_iso2, ev.get("lat"), ev.get("lon"), 300.0):
                continue
        try:
            dt = datetime.fromisoformat(str(ev.get("time") or "").replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if (now - dt).total_seconds() > cutoff_secs:
                continue
        except ValueError:
            pass
        filtered.append((mag, ev))

    filtered.sort(key=lambda item: (item[0], item[1].get("time", "")), reverse=True)
    top = filtered[:MAX_VOICE_ITEMS]

    scope = f" en {filter_name}" if filter_name else ""
    if not top:
        msg = f"Sin sismos M{min_mag:.1f}+{scope} en las últimas {hours} h."
        if meta.get("stale"):
            msg += f" ({_format_stale_age(meta.get('age_seconds'))})."
        return outcome.untrusted("world_intel", msg)

    voice_lines = [f"Sismos M{min_mag:.1f}+{scope} (últimas {hours} h, mostrando {len(top)} de {len(filtered)}):"]
    hud_lines = list(voice_lines)
    for mag, ev in top:
        where = _strip_urls(ev.get("title") or ev.get("summary") or "ubicación desconocida")
        iso = ev.get("country_iso2")
        loc_tag = f" [{iso}]" if iso else ""
        rel = _format_rel_time(ev.get("time"), now=now)
        voice_lines.append(f"- M{mag:.1f} · {where}{loc_tag} · {rel}")
        url = str(ev.get("url") or "").strip()
        hud_lines.append(f"- M{mag:.1f} · {where}{loc_tag} · {rel}" + (f"\n  {url}" if url else ""))

    if meta.get("stale"):
        note = f"Nota: {_format_stale_age(meta.get('age_seconds'))}."
        voice_lines.append(note)
        hud_lines.append(note)

    _show_hud(player, f"Sismos M{min_mag:.1f}+{scope}", hud_lines)
    return outcome.untrusted("world_intel", "\n".join(voice_lines))


def _handle_disasters(
    svc: WorldIntelService,
    dashboard: Any,
    country_raw: str | None,
    player: Any,
) -> str:
    filter_iso2: str | None = None
    filter_name: str | None = None
    if country_raw:
        iso2, name_es, err = _resolve_country_or_ask(country_raw)
        if err:
            return err
        filter_iso2, filter_name = iso2, name_es

    disasters, meta = _run_coro(svc.get_disasters(), dashboard=dashboard)
    if filter_iso2:
        from core.world_intel.geo import is_near_country

        disasters = [
            ev
            for ev in disasters
            if ev.get("country_iso2") == filter_iso2
            or is_near_country(filter_iso2, ev.get("lat"), ev.get("lon"), 300.0)
        ]

    disasters.sort(key=lambda e: (float(e.get("severity") or 0.0), e.get("time", "")), reverse=True)
    top = disasters[:MAX_VOICE_ITEMS]

    scope = f" en {filter_name}" if filter_name else ""
    if not top:
        msg = f"Sin alertas de desastres GDACS activas{scope}."
        if meta.get("stale"):
            msg += f" ({_format_stale_age(meta.get('age_seconds'))})."
        return outcome.untrusted("world_intel", msg)

    voice_lines = [f"Alertas de desastres GDACS{scope} ({len(top)} de {len(disasters)}):"]
    hud_lines = list(voice_lines)
    for ev in top:
        sev = _strip_urls(ev.get("severity_text") or "Alerta")
        title = _strip_urls(ev.get("title") or "Desastre")
        iso = ev.get("country_iso2")
        loc_tag = f" [{iso}]" if iso else ""
        rel = _format_rel_time(ev.get("time"))
        voice_lines.append(f"- {sev} · {title}{loc_tag} · {rel}")
        url = str(ev.get("url") or "").strip()
        hud_lines.append(f"- {sev} · {title}{loc_tag} · {rel}" + (f"\n  {url}" if url else ""))

    if meta.get("stale"):
        note = f"Nota: {_format_stale_age(meta.get('age_seconds'))}."
        voice_lines.append(note)
        hud_lines.append(note)

    _show_hud(player, f"Desastres GDACS{scope}", hud_lines)
    return outcome.untrusted("world_intel", "\n".join(voice_lines))


def _handle_topic(
    svc: WorldIntelService,
    dashboard: Any,
    query: str | None,
    player: Any,
) -> str:
    q = str(query or "").strip()
    if not q:
        return outcome.ask("world_intel", "¿Sobre qué tema quieres buscar noticias?")

    res = _run_coro(svc.get_topic_news(q), dashboard=dashboard)
    articles = (res.get("articles") or [])[:MAX_VOICE_ITEMS]
    if not articles:
        msg = f"Sin noticias recientes sobre '{q}'."
        if res.get("stale"):
            msg += f" ({_format_stale_age(res.get('age_seconds'))})."
        return outcome.untrusted("world_intel", msg)

    voice_lines = [f"Noticias sobre '{q}' ({len(articles)} titulares):"]
    hud_lines = list(voice_lines)
    for art in articles:
        title = _strip_urls(art.get("title") or "")
        src = _strip_urls(art.get("severity_text") or art.get("source") or "Noticias")
        rel = _format_rel_time(art.get("time"))
        voice_lines.append(f"- {title} ({src}, {rel})")
        url = str(art.get("url") or "").strip()
        hud_lines.append(f"- {title} ({src}, {rel})" + (f"\n  {url}" if url else ""))

    if res.get("stale"):
        note = f"Nota: {_format_stale_age(res.get('age_seconds'))}."
        voice_lines.append(note)
        hud_lines.append(note)

    _show_hud(player, f"Noticias · {q}", hud_lines)
    return outcome.untrusted("world_intel", "\n".join(voice_lines))


def _handle_show(
    dashboard: Any,
    country_raw: str | None,
    player: Any,
) -> str:
    iso2: str | None = None
    name_es: str | None = None
    if country_raw and str(country_raw).strip():
        iso2, name_es, err = _resolve_country_or_ask(country_raw)
        if err:
            return err

    if dashboard is None:
        return outcome.failed(
            "world_intel",
            "El servidor del dashboard no está activo; no se puede abrir /globe.",
        )
    if getattr(dashboard, "_bind_error", ""):
        return outcome.failed(
            "world_intel",
            f"El dashboard no pudo escuchar en el puerto local: {dashboard._bind_error}",
        )

    focused = False
    try:
        focused = bool(
            _run_coro(dashboard.focus_globe(iso2=iso2, timeout=3.0), dashboard=dashboard, timeout=6.0)
        )
    except Exception:
        focused = False

    if focused:
        label = f"{name_es} ({iso2})" if name_es and iso2 else "el globo"
        return outcome.done(
            "world_intel",
            detail=f"Globo enfocado en {label}.",
            mode="ws_focus",
            iso2=iso2 or "",
        )

    url = dashboard.make_globe_auto_login_url(expiry_secs=60, focus_iso2=iso2)
    try:
        opened = webbrowser.open(url)
        if not opened:
            return outcome.failed("world_intel", "No se pudo abrir el navegador para /globe.")
    except Exception as exc:
        return outcome.failed("world_intel", f"Error abriendo el navegador: {exc}")

    label = f"{name_es} ({iso2})" if name_es and iso2 else "el globo mundial"
    return outcome.done(
        "world_intel",
        detail=f"Abriendo el globo 3D enfocado en {label}.",
        mode="browser_open",
        iso2=iso2 or "",
    )


def _parse_countries_param(parameters: dict[str, Any]) -> tuple[list[str] | None, str | None]:
    """Parse optional `countries` (list or CSV) or `country` into validated ISO2 list."""
    raw = parameters.get("countries")
    if raw is None or raw == "" or raw == []:
        raw = parameters.get("country")
    if raw is None or raw == "" or raw == []:
        return None, None

    if isinstance(raw, str):
        items = [p.strip() for p in re.split(r"[,;/]+", raw) if p.strip()]
    elif isinstance(raw, list):
        items = [str(p).strip() for p in raw if str(p).strip()]
    else:
        items = [str(raw).strip()]

    codes: list[str] = []
    for item in items:
        iso2, _name, err = _resolve_country_or_ask(item)
        if err:
            return None, err
        if iso2 and iso2 not in codes:
            codes.append(iso2)
    return codes or None, None


def _handle_alert_add(parameters: dict[str, Any], player: Any) -> str:
    kind = str(parameters.get("kind") or "quake").strip().lower()
    if kind not in ("quake", "disaster"):
        return outcome.ask(
            "world_intel",
            "¿La alerta debe ser para sismos ('quake') o desastres ('disaster')?",
        )

    countries, err = _parse_countries_param(parameters)
    if err:
        return err

    raw_rule: dict[str, Any] = {
        "kind": kind,
        "countries": countries,
        "deliver": str(parameters.get("deliver") or "both").strip().lower(),
        "override_quiet_hours": bool(parameters.get("override_quiet_hours", False)),
    }
    if kind == "quake":
        raw_rule["min_mag"] = (
            parameters.get("min_mag") if parameters.get("min_mag") is not None else 5.0
        )
    else:
        raw_rule["min_level"] = str(parameters.get("min_level") or "orange").strip().lower()

    if parameters.get("near_home_km") is not None:
        h_lat = parameters.get("home_lat")
        h_lon = parameters.get("home_lon")
        if h_lat is None or h_lon is None:
            home_obj = parameters.get("home")
            if isinstance(home_obj, dict):
                h_lat = home_obj.get("lat")
                h_lon = home_obj.get("lon")
        if h_lat is not None and h_lon is not None:
            raw_rule["near_home_km"] = parameters.get("near_home_km")
            raw_rule["home"] = {"lat": h_lat, "lon": h_lon}

    rule = normalize_alert_rule(raw_rule)
    readable_es = format_rule_spanish(rule)

    def _commit_add() -> str:
        saved = config_manager.add_world_alert(rule)
        watcher = get_world_alert_watcher()
        if player is not None and getattr(player, "request_say", None):
            watcher.set_say_fn(player.request_say)
        watcher.refresh()
        return outcome.done(
            "world_intel",
            alert_id=saved["id"],
            rule=readable_es,
        )

    return confirm.request(
        "world_intel.alert_add",
        "Nueva alerta mundial",
        readable_es,
        _commit_add,
    )


def _handle_alert_list(player: Any) -> str:
    rules = config_manager.get_world_alerts()
    if not rules:
        return outcome.done("world_intel", count=0, detail="No hay alertas mundiales configuradas.")
    lines = [f"Alertas mundiales activas ({len(rules)}):"]
    for r in rules:
        lines.append(f"- [{r.get('id', '?')}] {format_rule_spanish(r)}")
    _show_hud(player, "Alertas mundiales", lines)
    return outcome.done("world_intel", count=len(rules), rules=" | ".join(lines[1:]))


def _handle_alert_remove(parameters: dict[str, Any]) -> str:
    rule_id = str(parameters.get("alert_id") or parameters.get("id") or "").strip()
    if not rule_id:
        rules = config_manager.get_world_alerts()
        if not rules:
            return outcome.done("world_intel", detail="No hay alertas configuradas para eliminar.")
        ids = ", ".join(str(r.get("id", "?")) for r in rules[:5])
        return outcome.ask(
            "world_intel",
            f"Indica el ID de la alerta que deseas eliminar. Activas: {ids}",
            ids=ids,
        )
    removed = config_manager.remove_world_alert(rule_id)
    if not removed:
        return outcome.failed("world_intel", f"No existe ninguna alerta con ID '{rule_id}'.")
    get_world_alert_watcher().refresh()
    return outcome.done("world_intel", removed_id=rule_id)


def world_intel_action(
    parameters: dict[str, Any],
    player: Any = None,
    session_memory: Any = None,
) -> str:
    """Handler for the world_intel voice tool."""
    params = parameters or {}
    action = str(params.get("action") or "").strip().lower()
    country = params.get("country")
    query = params.get("query")

    try:
        min_mag = float(params.get("min_mag") if params.get("min_mag") is not None else 4.5)
    except (TypeError, ValueError):
        min_mag = 4.5
    try:
        hours = int(params.get("hours") if params.get("hours") is not None else 24)
    except (TypeError, ValueError):
        hours = 24

    dashboard = get_active_dashboard()
    svc = _get_service(dashboard)

    try:
        if action == "country_brief":
            return _handle_country_brief(svc, dashboard, country, player)
        if action == "economy":
            return _handle_economy(svc, dashboard, country, player)
        if action == "quakes":
            return _handle_quakes(svc, dashboard, min_mag, hours, country, player)
        if action == "disasters":
            return _handle_disasters(svc, dashboard, country, player)
        if action == "topic":
            return _handle_topic(svc, dashboard, query, player)
        if action == "show":
            return _handle_show(dashboard, country, player)
        if action == "alert_add":
            return _handle_alert_add(params, player)
        if action == "alert_list":
            return _handle_alert_list(player)
        if action == "alert_remove":
            return _handle_alert_remove(params)
        return outcome.failed(
            "world_intel",
            f"Acción desconocida '{action}'. Usa: country_brief, quakes, disasters, topic, economy, show, alert_add, alert_list o alert_remove.",
        )
    except Exception as exc:
        return outcome.failed("world_intel", f"Error consultando inteligencia mundial: {exc}")


TOOL = {
    "name": "world_intel",
    "description": (
        "Query world intelligence (country_brief, quakes, disasters, topic, economy), "
        "focus/open the 3D globe (show), or manage automatic quake/disaster alerts "
        "(alert_add, alert_list, alert_remove)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "country_brief | quakes | disasters | topic | economy | show | alert_add | alert_list | alert_remove",
            },
            "country": {
                "type": "STRING",
                "description": "Country name (any language) or ISO2 code",
            },
            "query": {
                "type": "STRING",
                "description": "News topic query (action=topic)",
            },
            "min_mag": {
                "type": "NUMBER",
                "description": "Minimum quake magnitude (default 4.5; alert_add default 5.0)",
            },
            "hours": {
                "type": "INTEGER",
                "description": "Lookback hours for quakes (default 24)",
            },
            "kind": {
                "type": "STRING",
                "description": "quake | disaster (action=alert_add)",
            },
            "min_level": {
                "type": "STRING",
                "description": "orange | red for disaster alerts (action=alert_add)",
            },
            "countries": {
                "type": "STRING",
                "description": "Comma-separated countries or ISO2 codes for alert_add",
            },
            "near_home_km": {
                "type": "NUMBER",
                "description": "Alert radius in km around home (action=alert_add)",
            },
            "home_lat": {
                "type": "NUMBER",
                "description": "Home latitude for near_home_km",
            },
            "home_lon": {
                "type": "NUMBER",
                "description": "Home longitude for near_home_km",
            },
            "deliver": {
                "type": "STRING",
                "description": "voice | notify | both (action=alert_add, default both)",
            },
            "override_quiet_hours": {
                "type": "BOOLEAN",
                "description": "Alert even during quiet hours (action=alert_add, default false)",
            },
            "alert_id": {
                "type": "STRING",
                "description": "Alert rule ID (action=alert_remove)",
            },
        },
        "required": ["action"],
    },
    "handler": world_intel_action,
}
