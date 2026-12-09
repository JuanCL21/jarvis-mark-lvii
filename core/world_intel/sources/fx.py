"""core/world_intel/sources/fx.py — Free keyless FX rates (Open ER-API primary, Frankfurter fallback)."""
from __future__ import annotations

from typing import Any

import httpx

from core.world_intel.models import to_utc_iso
from core.world_intel.sources.base import RequestFn, Source

OPEN_ER_API_URL = "https://open.er-api.com/v6/latest/USD"
FRANKFURTER_URL = "https://api.frankfurter.dev/v1/latest?base=USD"


def parse_open_er_api(payload: dict[str, Any]) -> dict[str, Any]:
    rates_raw = payload.get("rates") or {}
    rates = {str(k).upper(): float(v) for k, v in rates_raw.items() if isinstance(v, (int, float))}
    rates.setdefault("USD", 1.0)
    updated = to_utc_iso(payload.get("time_last_update_utc") or payload.get("time_last_update_unix"))
    return {
        "base": str(payload.get("base_code") or "USD").upper(),
        "rates": rates,
        "updated": updated,
        "source": "open.er-api.com",
        "attribution": "Rates By Exchange Rate API (https://www.exchangerate-api.com)",
    }


def parse_frankfurter(payload: dict[str, Any]) -> dict[str, Any]:
    rates_raw = payload.get("rates") or {}
    rates = {str(k).upper(): float(v) for k, v in rates_raw.items() if isinstance(v, (int, float))}
    rates.setdefault("USD", 1.0)
    updated = str(payload.get("date") or "")
    return {
        "base": str(payload.get("base") or "USD").upper(),
        "rates": rates,
        "updated": updated,
        "source": "frankfurter",
        "attribution": "Frankfurter / European Central Bank",
    }


class FXSource(Source):
    """USD exchange rates via Open ER-API (166 currencies) with Frankfurter ECB fallback."""

    name = "fx"
    ttl_seconds = 43200  # 12 h

    def __init__(
        self,
        primary_url: str = OPEN_ER_API_URL,
        fallback_url: str = FRANKFURTER_URL,
    ) -> None:
        self.primary_url = primary_url
        self.fallback_url = fallback_url

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        request_fn: RequestFn | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        try:
            resp = await self._get(client, self.primary_url, request_fn=request_fn)
            data = parse_open_er_api(resp.json())
            if data["rates"]:
                return data
            raise ValueError("Empty rates from Open ER-API")
        except Exception:
            resp_fb = await self._get(client, self.fallback_url, request_fn=request_fn)
            return parse_frankfurter(resp_fb.json())
