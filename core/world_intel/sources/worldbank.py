"""core/world_intel/sources/worldbank.py — World Bank API v2 (GDP & Inflation)."""
from __future__ import annotations

from typing import Any

import httpx

from core.world_intel.countries import get_country
from core.world_intel.sources.base import RequestFn, Source

WB_BASE = "https://api.worldbank.org/v2/country"
IND_GDP = "NY.GDP.MKTP.CD"
IND_INFLATION = "FP.CPI.TOTL.ZG"


def parse_worldbank_indicator(payload: Any) -> tuple[float | None, int | None]:
    """Extract the most recent non-null (value, year) pair from a World Bank v2 JSON response."""
    if not isinstance(payload, list) or len(payload) < 2 or not isinstance(payload[1], list):
        return None, None
    for row in payload[1]:
        if not isinstance(row, dict):
            continue
        val = row.get("value")
        if val is not None:
            year_raw = row.get("date")
            try:
                year = int(str(year_raw)) if year_raw is not None else None
            except ValueError:
                year = None
            return float(val), year
    return None, None


class WorldBankSource(Source):
    """Macro-economic indicators (GDP + CPI inflation) from World Bank API v2."""

    name = "worldbank"
    ttl_seconds = 86400  # 24 h

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        request_fn: RequestFn | None = None,
        country_iso2: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        meta = get_country(country_iso2)
        code = (meta or {}).get("iso3") or country_iso2.strip().upper()
        if not code:
            raise ValueError("WorldBankSource.fetch requires country_iso2")

        gdp_url = f"{WB_BASE}/{code}/indicator/{IND_GDP}?format=json&per_page=10"
        cpi_url = f"{WB_BASE}/{code}/indicator/{IND_INFLATION}?format=json&per_page=10"

        gdp_val: float | None = None
        gdp_year: int | None = None
        cpi_val: float | None = None
        cpi_year: int | None = None
        errors: list[Exception] = []

        try:
            r_gdp = await self._get(client, gdp_url, request_fn=request_fn)
            gdp_val, gdp_year = parse_worldbank_indicator(r_gdp.json())
        except Exception as exc:
            errors.append(exc)

        try:
            r_cpi = await self._get(client, cpi_url, request_fn=request_fn)
            cpi_val, cpi_year = parse_worldbank_indicator(r_cpi.json())
        except Exception as exc:
            errors.append(exc)

        if gdp_val is None and cpi_val is None and errors:
            raise errors[0]

        years = [y for y in (gdp_year, cpi_year) if y is not None]
        latest_year = max(years) if years else None
        return {
            "gdp": gdp_val,
            "inflation": round(cpi_val, 2) if cpi_val is not None else None,
            "year": latest_year,
        }
