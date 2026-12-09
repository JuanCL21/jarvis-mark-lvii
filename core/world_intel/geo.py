"""core/world_intel/geo.py — Pure-Python TopoJSON country geometry and proximity engine.

Loads dashboard/static/globe/data/countries-110m.json and names_es.json ONCE,
builds per-polygon bounding boxes and latitude buckets, and provides:
- assign_country(lat, lon) -> iso2 | None (ray-casting point-in-polygon with bbox prefilter)
- distance_to_border_km(iso2, lat, lon) -> float (3-degree bbox prefilter + min vertex haversine)
- is_near_country(iso2, lat, lon, max_km=300.0) -> bool
- enrich_event_country(event_dict) -> str | None
- resolve_country_query(query) -> (iso2 | None, suggestions[<=3])
"""
from __future__ import annotations

import json
import math
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from core.world_intel.countries import haversine_km, load_country_table
from core.world_intel.models import normalize_iso2

_REPO_ROOT = Path(__file__).resolve().parents[2]
TOPOJSON_PATH = _REPO_ROOT / "dashboard" / "static" / "globe" / "data" / "countries-110m.json"
NAMES_ES_PATH = _REPO_ROOT / "dashboard" / "static" / "globe" / "data" / "names_es.json"

NEARBY_BORDER_KM = 300.0
BBOX_PREFILTER_DEG = 3.0
_NUM_LAT_BUCKETS = 18  # 10-degree bands from -90 to +90


def _norm(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn").lower().strip()


@dataclass(frozen=True, slots=True)
class _PolyGeom:
    iso2: str
    min_lat: float
    max_lat: float
    min_lon: float
    max_lon: float
    unwrapped: bool  # True if ring longitudes were shifted to [0, 360] across antimeridian
    outer: tuple[tuple[float, float], ...]  # (lon, lat) in original or unwrapped space
    holes: tuple[tuple[tuple[float, float], ...], ...]
    # Original [-180, 180] (lat, lon) vertices for haversine distance calculation
    border_vertices: tuple[tuple[float, float], ...]


@dataclass(frozen=True, slots=True)
class _GeoIndex:
    by_iso2: dict[str, tuple[_PolyGeom, ...]]
    lat_buckets: tuple[tuple[_PolyGeom, ...], ...]
    # Metadata per iso2: {"iso2", "name_es", "name_en", "tz"}
    meta_by_iso2: dict[str, dict[str, str]]
    # Search index: list of (iso2, name_es, name_en, norm_terms)
    search_entries: tuple[tuple[str, str, str, tuple[str, ...]], ...]
    exact_lookup: dict[str, str]


def _decode_arcs(topo: dict[str, Any]) -> list[list[tuple[float, float]]]:
    transform = topo.get("transform") or {}
    scale = transform.get("scale") or [1.0, 1.0]
    translate = transform.get("translate") or [0.0, 0.0]
    sx, sy = float(scale[0]), float(scale[1])
    tx, ty = float(translate[0]), float(translate[1])

    decoded: list[list[tuple[float, float]]] = []
    for arc in topo.get("arcs") or []:
        x = 0.0
        y = 0.0
        pts: list[tuple[float, float]] = []
        for dx, dy in arc:
            x += dx
            y += dy
            pts.append((x * sx + tx, y * sy + ty))
        decoded.append(pts)
    return decoded


def _stitch_ring(arc_indices: list[int], arcs: list[list[tuple[float, float]]]) -> list[tuple[float, float]]:
    ring: list[tuple[float, float]] = []
    for idx in arc_indices:
        if idx < 0:
            pts = list(reversed(arcs[~idx]))
        else:
            pts = arcs[idx]
        if not pts:
            continue
        if ring and ring[-1] == pts[0]:
            ring.extend(pts[1:])
        else:
            ring.extend(pts)
    if ring and ring[0] != ring[-1]:
        ring.append(ring[0])
    return ring


def _ring_wraps_dateline(ring: list[tuple[float, float]]) -> bool:
    for i in range(1, len(ring)):
        if abs(ring[i][0] - ring[i - 1][0]) > 180.0:
            return True
    return False


def _unwrap_ring(ring: list[tuple[float, float]]) -> tuple[tuple[float, float], ...]:
    return tuple(((lon + 360.0 if lon < 0.0 else lon), lat) for lon, lat in ring)


def _build_poly(iso2: str, rings_arc_indices: list[list[int]], arcs: list[list[tuple[float, float]]]) -> _PolyGeom | None:
    if not rings_arc_indices:
        return None
    outer_raw = _stitch_ring(rings_arc_indices[0], arcs)
    if len(outer_raw) < 4:
        return None
    holes_raw = [_stitch_ring(h, arcs) for h in rings_arc_indices[1:]]
    holes_raw = [h for h in holes_raw if len(h) >= 4]

    lats = [p[1] for p in outer_raw]
    min_lat = min(lats)
    max_lat = max(lats)

    # Antarctica spans all 360 degrees around the South Pole; keep it in [-180, 180].
    wraps = _ring_wraps_dateline(outer_raw) and min_lat > -65.0
    if wraps:
        outer = _unwrap_ring(outer_raw)
        holes = tuple(_unwrap_ring(h) for h in holes_raw)
    else:
        outer = tuple(outer_raw)
        holes = tuple(tuple(h) for h in holes_raw)

    lons = [p[0] for p in outer]
    min_lon = min(lons)
    max_lon = max(lons)

    # Deduplicated (lat, lon) vertices in [-180, 180] for fast haversine distance
    border_vertices = tuple((lat, lon) for lon, lat in outer_raw[:-1])

    return _PolyGeom(
        iso2=iso2,
        min_lat=min_lat,
        max_lat=max_lat,
        min_lon=min_lon,
        max_lon=max_lon,
        unwrapped=wraps,
        outer=outer,
        holes=holes,
        border_vertices=border_vertices,
    )


def _lat_bucket(lat: float) -> int:
    b = int((lat + 90.0) // 10.0)
    if b < 0:
        return 0
    if b >= _NUM_LAT_BUCKETS:
        return _NUM_LAT_BUCKETS - 1
    return b


def _point_in_ring(lon: float, lat: float, ring: tuple[tuple[float, float], ...]) -> bool:
    """Ray-casting point-in-polygon test skipping antimeridian jumps."""
    inside = False
    n = len(ring)
    if n < 3:
        return False
    x1, y1 = ring[0]
    for i in range(1, n):
        x2, y2 = ring[i]
        if abs(x2 - x1) <= 180.0:
            if (y1 > lat) != (y2 > lat):
                x_intersect = (x2 - x1) * (lat - y1) / (y2 - y1) + x1
                if lon < x_intersect:
                    inside = not inside
        x1, y1 = x2, y2
    return inside


def _point_in_poly(poly: _PolyGeom, lat: float, lon: float) -> bool:
    if lat < poly.min_lat or lat > poly.max_lat:
        return False
    test_lon = lon + 360.0 if (poly.unwrapped and lon < 0.0) else lon
    if test_lon < poly.min_lon or test_lon > poly.max_lon:
        return False
    if not _point_in_ring(test_lon, lat, poly.outer):
        return False
    for hole in poly.holes:
        if _point_in_ring(test_lon, lat, hole):
            return False
    return True


def _extra_aliases() -> dict[str, str]:
    return {
        "usa": "US",
        "eeuu": "US",
        "ee.uu.": "US",
        "ee. uu.": "US",
        "estados unidos": "US",
        "estados unidos de america": "US",
        "united states": "US",
        "united states of america": "US",
        "uk": "GB",
        "gran bretana": "GB",
        "reino unido": "GB",
        "inglaterra": "GB",
        "england": "GB",
        "united kingdom": "GB",
        "holanda": "NL",
        "paises bajos": "NL",
        "netherlands": "NL",
        "corea del sur": "KR",
        "south korea": "KR",
        "corea del norte": "KP",
        "north korea": "KP",
        "emiratos": "AE",
        "uae": "AE",
        "chequia": "CZ",
        "czechia": "CZ",
        "czech republic": "CZ",
        "republica checa": "CZ",
        "birmania": "MM",
        "myanmar": "MM",
        "rdc": "CD",
        "drc": "CD",
        "costa de marfil": "CI",
        "ivory coast": "CI",
        "turquia": "TR",
        "turkiye": "TR",
        "turkey": "TR",
        "suazilandia": "SZ",
        "swaziland": "SZ",
        "macedonia": "MK",
        "rusia": "RU",
        "russia": "RU",
        "ucrania": "UA",
        "ukraine": "UA",
        "espana": "ES",
        "spain": "ES",
        "japon": "JP",
        "japan": "JP",
        "alemania": "DE",
        "germany": "DE",
        "francia": "FR",
        "france": "FR",
        "italia": "IT",
        "italy": "IT",
        "brasil": "BR",
        "brazil": "BR",
        "mexico": "MX",
        "peru": "PE",
        "panama": "PA",
    }


@lru_cache(maxsize=1)
def load_geo_index() -> _GeoIndex:
    """Decode Natural Earth 110m TopoJSON once and build spatial + name lookup indexes."""
    topo = json.loads(TOPOJSON_PATH.read_text(encoding="utf-8"))
    names_es_raw: dict[str, dict[str, str]] = json.loads(NAMES_ES_PATH.read_text(encoding="utf-8"))
    gnews_table = load_country_table()

    arcs = _decode_arcs(topo)
    geometries = ((topo.get("objects") or {}).get("countries") or {}).get("geometries") or []

    by_iso2_mut: dict[str, list[_PolyGeom]] = {}
    buckets_mut: list[list[_PolyGeom]] = [[] for _ in range(_NUM_LAT_BUCKETS)]
    meta_by_iso2: dict[str, dict[str, str]] = {}

    for geom in geometries:
        raw_id = geom.get("id")
        props = geom.get("properties") or {}
        en_name = str(props.get("name") or "").strip()

        key = str(raw_id).zfill(3) if raw_id is not None else en_name
        entry = names_es_raw.get(key) or names_es_raw.get(en_name)
        if not entry:
            continue
        iso2 = normalize_iso2(entry.get("iso2"))
        if not iso2:
            continue

        # Prefer primary country entry over disputed sub-territories sharing iso2 (CY/SO)
        if iso2 not in meta_by_iso2 or raw_id is not None:
            g_meta = gnews_table.get(iso2) or {}
            meta_by_iso2[iso2] = {
                "iso2": iso2,
                "name_es": str(entry.get("name_es") or g_meta.get("name_es") or iso2),
                "name_en": str(g_meta.get("name_en") or en_name or iso2),
                "tz": str(entry.get("tz") or g_meta.get("tz") or ""),
            }

        gtype = geom.get("type")
        arc_groups = geom.get("arcs") or []
        polys_rings: list[list[list[int]]] = []
        if gtype == "Polygon":
            polys_rings = [arc_groups]
        elif gtype == "MultiPolygon":
            polys_rings = arc_groups

        for poly_rings in polys_rings:
            poly = _build_poly(iso2, poly_rings, arcs)
            if poly is None:
                continue
            by_iso2_mut.setdefault(iso2, []).append(poly)
            b_lo = _lat_bucket(poly.min_lat)
            b_hi = _lat_bucket(poly.max_lat)
            for b in range(b_lo, b_hi + 1):
                buckets_mut[b].append(poly)

    # Also fold any countries present in gnews_editions.json but missing from 110m (e.g. SG, HK)
    for iso2, g_meta in gnews_table.items():
        if iso2 not in meta_by_iso2:
            meta_by_iso2[iso2] = {
                "iso2": iso2,
                "name_es": str(g_meta.get("name_es") or iso2),
                "name_en": str(g_meta.get("name_en") or iso2),
                "tz": str(g_meta.get("tz") or ""),
            }

    exact_lookup: dict[str, str] = {}
    search_entries: list[tuple[str, str, str, tuple[str, ...]]] = []

    for iso2, m in sorted(meta_by_iso2.items()):
        n_es = _norm(m["name_es"])
        n_en = _norm(m["name_en"])
        terms: list[str] = [iso2.lower()]
        if n_es:
            exact_lookup[n_es] = iso2
            terms.append(n_es)
        if n_en and n_en not in terms:
            exact_lookup[n_en] = iso2
            terms.append(n_en)
        # Also include TopoJSON abbreviated English name if different (e.g. "United States of America")
        g_meta = gnews_table.get(iso2)
        if g_meta:
            for k in ("name_es", "name_en"):
                v = _norm(str(g_meta.get(k) or ""))
                if v:
                    exact_lookup.setdefault(v, iso2)
                    if v not in terms:
                        terms.append(v)
            if g_meta.get("iso3"):
                exact_lookup[str(g_meta["iso3"]).lower()] = iso2
        search_entries.append((iso2, m["name_es"], m["name_en"], tuple(terms)))

    for alias, iso2 in _extra_aliases().items():
        exact_lookup[_norm(alias)] = iso2

    return _GeoIndex(
        by_iso2={k: tuple(v) for k, v in by_iso2_mut.items()},
        lat_buckets=tuple(tuple(b) for b in buckets_mut),
        meta_by_iso2=meta_by_iso2,
        search_entries=tuple(search_entries),
        exact_lookup=exact_lookup,
    )


def assign_country(lat: float | None, lon: float | None) -> str | None:
    """Return ISO2 country code containing (lat, lon) via bbox-prefiltered ray casting."""
    if lat is None or lon is None:
        return None
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90.0 <= lat_f <= 90.0) or not (-180.0 <= lon_f <= 180.0):
        return None

    idx = load_geo_index()
    for poly in idx.lat_buckets[_lat_bucket(lat_f)]:
        if _point_in_poly(poly, lat_f, lon_f):
            return poly.iso2
    return None


def _within_expanded_bbox(poly: _PolyGeom, lat: float, lon: float, pad_deg: float) -> bool:
    if lat < poly.min_lat - pad_deg or lat > poly.max_lat + pad_deg:
        return False
    # At high latitudes, expand longitude margin by 1/cos(lat) so 3 deg (~333 km) is never narrower in km
    cos_lat = max(math.cos(math.radians(lat)), 0.15)
    lon_pad = min(180.0, pad_deg / cos_lat)
    if poly.unwrapped:
        test_lon = lon + 360.0 if lon < 0.0 else lon
        if poly.min_lon - lon_pad <= test_lon <= poly.max_lon + lon_pad:
            return True
        # Check wrapped wraparound if close to 0/360
        if poly.min_lon - lon_pad <= lon <= poly.max_lon + lon_pad:
            return True
        return False
    if poly.min_lon - lon_pad <= lon <= poly.max_lon + lon_pad:
        return True
    # Check antimeridian neighbor proximity (e.g. lon=179 vs poly at -179)
    if poly.min_lon - lon_pad < -180.0 and (lon - 360.0) >= poly.min_lon - lon_pad:
        return True
    if poly.max_lon + lon_pad > 180.0 and (lon + 360.0) <= poly.max_lon + lon_pad:
        return True
    return False


def distance_to_border_km(iso2: str | None, lat: float | None, lon: float | None) -> float:
    """Minimum haversine km from (lat, lon) to country border vertices (0.0 if inside).

    Uses a 3-degree expanded bbox prefilter; returns math.inf if outside all country bboxes.
    """
    code = normalize_iso2(iso2)
    if not code or lat is None or lon is None:
        return math.inf
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return math.inf

    polys = load_geo_index().by_iso2.get(code)
    if not polys:
        return math.inf

    candidate_polys = [p for p in polys if _within_expanded_bbox(p, lat_f, lon_f, BBOX_PREFILTER_DEG)]
    if not candidate_polys:
        return math.inf

    for p in candidate_polys:
        if _point_in_poly(p, lat_f, lon_f):
            return 0.0

    best = math.inf
    for p in candidate_polys:
        for v_lat, v_lon in p.border_vertices:
            d = haversine_km(lat_f, lon_f, v_lat, v_lon)
            if d < best:
                best = d
    return best


def is_near_country(
    iso2: str | None,
    lat: float | None,
    lon: float | None,
    max_km: float = NEARBY_BORDER_KM,
) -> bool:
    """True if (lat, lon) is inside the country or within max_km of its border."""
    return distance_to_border_km(iso2, lat, lon) <= max_km


def enrich_event_country(ev: dict[str, Any]) -> str | None:
    """Assign or validate event['country_iso2'] using real polygon geometry."""
    lat = ev.get("lat")
    lon = ev.get("lon")
    existing = normalize_iso2(ev.get("country_iso2"))

    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return existing

    geo_iso2 = assign_country(float(lat), float(lon))
    if geo_iso2 is not None:
        ev["country_iso2"] = geo_iso2
        return geo_iso2

    # Offshore / ocean point: keep source-supplied ISO2 only if plausible (<= 300 km from border)
    if existing:
        if is_near_country(existing, float(lat), float(lon), NEARBY_BORDER_KM):
            ev["country_iso2"] = existing
            return existing
        # Dubious source ISO2 (far from that country's border) -> clear it
        if existing in load_geo_index().by_iso2:
            ev["country_iso2"] = None
            return None
        return existing

    ev["country_iso2"] = None
    return None


def get_country_meta(iso2: str | None) -> dict[str, str] | None:
    code = normalize_iso2(iso2)
    if not code:
        return None
    return load_geo_index().meta_by_iso2.get(code)


def resolve_country_query(query: str | None) -> tuple[str | None, list[dict[str, str]]]:
    """Resolve a country name (ES/EN, with or without accents) or ISO2/ISO3.

    Returns:
      (iso2, []) if unambiguously resolved;
      (None, suggestions[:3]) if ambiguous or not found.
    """
    raw = str(query or "").strip()
    if not raw:
        return None, []

    idx = load_geo_index()
    up = raw.upper()
    if len(up) == 2 and up in idx.meta_by_iso2:
        return up, []

    normed = _norm(raw)
    if not normed:
        return None, []

    # Check if query is genuinely ambiguous across multiple countries before exact alias
    # (e.g., "congo" -> CD vs CG, "guinea" -> GN/GW/GQ/PG, "korea"/"corea" -> KR/KP, "sudan" -> SD/SS)
    _AMBIGUOUS_STEMS = {
        "congo": ("CD", "CG"),
        "guinea": ("GN", "GW", "GQ"),
        "sudan": ("SD", "SS"),
        "corea": ("KR", "KP"),
        "korea": ("KR", "KP"),
    }
    if normed in _AMBIGUOUS_STEMS:
        codes = [c for c in _AMBIGUOUS_STEMS[normed] if c in idx.meta_by_iso2]
        if len(codes) > 1:
            return None, [
                {"iso2": c, "name_es": idx.meta_by_iso2[c]["name_es"]} for c in codes[:3]
            ]

    if normed in idx.exact_lookup:
        return idx.exact_lookup[normed], []

    # Prefix or substring matches
    prefix_matches: list[tuple[str, str]] = []
    substr_matches: list[tuple[str, str]] = []
    for iso2, name_es, _name_en, terms in idx.search_entries:
        if any(t.startswith(normed) for t in terms):
            prefix_matches.append((iso2, name_es))
        elif len(normed) >= 3 and any(normed in t for t in terms):
            substr_matches.append((iso2, name_es))

    if len(prefix_matches) == 1 and not substr_matches:
        return prefix_matches[0][0], []

    combined = prefix_matches + [m for m in substr_matches if m not in prefix_matches]
    if len(combined) == 1:
        return combined[0][0], []
    if combined:
        return None, [{"iso2": c, "name_es": n} for c, n in combined[:3]]

    # Fuzzy fallback via difflib on normalized Spanish/English names
    import difflib

    all_keys = list(idx.exact_lookup.keys())
    close = difflib.get_close_matches(normed, all_keys, n=5, cutoff=0.6)
    seen: set[str] = set()
    suggestions: list[dict[str, str]] = []
    for k in close:
        c = idx.exact_lookup[k]
        if c not in seen and c in idx.meta_by_iso2:
            seen.add(c)
            suggestions.append({"iso2": c, "name_es": idx.meta_by_iso2[c]["name_es"]})
            if len(suggestions) >= 3:
                break
    return None, suggestions
