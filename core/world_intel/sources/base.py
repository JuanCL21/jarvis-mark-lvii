"""core/world_intel/sources/base.py — Extensible base class for World Intel sources."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Awaitable, Callable

import httpx

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JARVIS-WorldIntel/1.0",
    "Accept": "application/json, application/xml, text/xml;q=0.9, */*;q=0.8",
}

RequestFn = Callable[[str], Awaitable[httpx.Response]]


class Source(ABC):
    """Base contract for every external intelligence source.

    Adding a future source (e.g. ACLED) only requires creating a new module in
    `core/world_intel/sources/` subclassing `Source` and implementing `fetch()`.
    """

    name: str = "base"
    ttl_seconds: int = 300

    async def _get(
        self,
        client: httpx.AsyncClient,
        url: str,
        request_fn: RequestFn | None = None,
    ) -> httpx.Response:
        if request_fn is not None:
            return await request_fn(url)
        resp = await client.get(url, headers=DEFAULT_HEADERS)
        resp.raise_for_status()
        return resp

    @abstractmethod
    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        request_fn: RequestFn | None = None,
        **kwargs: Any,
    ) -> Any:
        """Fetch and normalize data from the upstream source."""
