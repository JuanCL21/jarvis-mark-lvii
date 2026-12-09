"""core/world_intel/smoke.py — Live smoke check for every World Intelligence source.

Run with:
    python -m core.world_intel.smoke
"""
from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path

from core.world_intel.service import WorldIntelService
from core.world_intel.sources.emsc import EMSCSource


async def run_smoke() -> list[dict]:
    results: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="world_intel_smoke_") as tmp:
        svc = WorldIntelService(cache_dir=Path(tmp))
        try:
            # 1. USGS
            t0 = time.perf_counter()
            quakes, meta_q = await svc.get_quakes()
            results.append({
                "source": f"usgs ({meta_q.get('source')})",
                "status": "ok" if meta_q.get("ok") else ("stale" if meta_q.get("stale") and quakes else "fail"),
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "count": len(quakes),
            })

            # 2. EMSC (direct check as backup source)
            t0 = time.perf_counter()
            try:
                emsc_evs = await EMSCSource().fetch(
                    svc._get_client(), request_fn=svc._make_request_fn("emsc")
                )
                results.append({
                    "source": "emsc (backup)",
                    "status": "ok",
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                    "count": len(emsc_evs),
                })
            except Exception as exc:
                results.append({
                    "source": "emsc (backup)",
                    "status": f"fail ({type(exc).__name__})",
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                    "count": 0,
                })

            # 3. GDACS
            t0 = time.perf_counter()
            disasters, meta_d = await svc.get_disasters()
            results.append({
                "source": "gdacs",
                "status": "ok" if meta_d.get("ok") else ("stale" if meta_d.get("stale") and disasters else "fail"),
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "count": len(disasters),
            })

            # 4. Google News (country CO local edition)
            t0 = time.perf_counter()
            news_co, meta_nco = await svc.get_country_news("CO")
            results.append({
                "source": "gnews (CO edition)",
                "status": "ok" if meta_nco.get("ok") else ("stale" if meta_nco.get("stale") and news_co else "fail"),
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "count": len(news_co),
            })

            # 5. Google News (country without edition -> search fallback, e.g. UY)
            t0 = time.perf_counter()
            news_uy, meta_nuy = await svc.get_country_news("UY")
            results.append({
                "source": "gnews (UY fallback)",
                "status": "ok" if meta_nuy.get("ok") else ("stale" if meta_nuy.get("stale") and news_uy else "fail"),
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "count": len(news_uy),
            })

            # 6. Google News (topic)
            t0 = time.perf_counter()
            topic_res = await svc.get_topic_news("inteligencia artificial")
            t_arts = topic_res.get("articles") or []
            results.append({
                "source": "gnews (topic)",
                "status": "ok" if not topic_res.get("stale") else ("stale" if t_arts else "fail"),
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "count": len(t_arts),
            })

            # 7. World Bank (CO economy)
            t0 = time.perf_counter()
            econ, meta_e = await svc.get_economy("CO")
            e_count = sum(1 for k in ("gdp", "inflation") if econ.get(k) is not None)
            results.append({
                "source": "worldbank (CO)",
                "status": "ok" if meta_e.get("ok") else ("stale" if meta_e.get("stale") and e_count else "fail"),
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "count": e_count,
            })

            # 8. FX (Open ER-API / Frankfurter)
            t0 = time.perf_counter()
            fx, meta_fx = await svc.get_fx_table()
            rates = fx.get("rates") or {}
            results.append({
                "source": f"fx ({fx.get('source') or 'fx'})",
                "status": "ok" if meta_fx.get("ok") else ("stale" if meta_fx.get("stale") and rates else "fail"),
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "count": len(rates),
            })
        finally:
            await svc.aclose()
    return results


def main() -> None:
    rows = asyncio.run(run_smoke())
    print(f"{'FUENTE':<24} | {'ESTADO':<8} | {'LATENCIA (ms)':>13} | {'EVENTOS/ITEMS':>13}")
    print("-" * 68)
    for r in rows:
        print(f"{r['source']:<24} | {r['status']:<8} | {r['ms']:>13.1f} | {r['count']:>13d}")


if __name__ == "__main__":
    main()
