"""core/world_intel/cache.py — In-memory TTL cache with disk snapshot fallback."""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config import paths as _paths

_BASE_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULT_CACHE_DIR: Path | None = None
_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9_.-]+")


@dataclass(slots=True)
class CacheEntry:
    key: str
    data: Any
    updated_at: float
    source: str = ""
    stale: bool = False
    age_seconds: float = 0.0


class WorldCache:
    """Two-tier cache: RAM dict + JSON snapshots on disk under memory/world_cache/."""

    def __init__(self, cache_dir: Path | str | None = None) -> None:
        if cache_dir is not None:
            self.cache_dir = Path(cache_dir)
        elif DEFAULT_CACHE_DIR is not None:
            self.cache_dir = Path(DEFAULT_CACHE_DIR)
        else:
            self.cache_dir = _paths.world_cache_dir()
        self._mem: dict[str, CacheEntry] = {}

    def _path_for(self, key: str) -> Path:
        safe = _SAFE_KEY_RE.sub("_", key).strip("._") or "entry"
        return self.cache_dir / f"{safe}.json"

    def _load_disk(self, key: str) -> CacheEntry | None:
        path = self._path_for(key)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            entry = CacheEntry(
                key=key,
                data=payload["data"],
                updated_at=float(payload["updated_at"]),
                source=str(payload.get("source", "")),
            )
            self._mem[key] = entry
            return entry
        except Exception:
            return None

    def get(
        self,
        key: str,
        ttl_seconds: float,
        *,
        allow_stale: bool = False,
        now: float | None = None,
    ) -> CacheEntry | None:
        """Retrieve cached data from RAM or disk snapshot."""
        entry = self._mem.get(key)
        if entry is None:
            entry = self._load_disk(key)
        if entry is None:
            return None

        ts = time.time() if now is None else now
        age = max(0.0, ts - entry.updated_at)
        is_stale = age > ttl_seconds
        if is_stale and not allow_stale:
            return None

        return CacheEntry(
            key=entry.key,
            data=entry.data,
            updated_at=entry.updated_at,
            source=entry.source,
            stale=is_stale,
            age_seconds=round(age, 1),
        )

    def set(
        self,
        key: str,
        data: Any,
        *,
        source: str = "",
        updated_at: float | None = None,
    ) -> CacheEntry:
        """Store in RAM and persist an atomic JSON snapshot to disk."""
        ts = time.time() if updated_at is None else updated_at
        entry = CacheEntry(
            key=key,
            data=data,
            updated_at=ts,
            source=source,
            stale=False,
            age_seconds=0.0,
        )
        self._mem[key] = entry
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            target = self._path_for(key)
            tmp = target.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {"updated_at": ts, "source": source, "data": data},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, target)
        except Exception:
            # Disk snapshot is best-effort; RAM cache remains authoritative
            pass
        return entry

    def flush(self) -> None:
        """Persist all current RAM cache entries to disk snapshots (best-effort)."""
        for key, entry in list(self._mem.items()):
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                target = self._path_for(key)
                tmp = target.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(
                        {
                            "updated_at": entry.updated_at,
                            "source": entry.source,
                            "data": entry.data,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                os.replace(tmp, target)
            except Exception:
                pass

    def clear_memory(self) -> None:
        """Clear RAM cache (disk snapshots remain intact)."""
        self._mem.clear()
