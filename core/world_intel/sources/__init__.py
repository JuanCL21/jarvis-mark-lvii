"""core/world_intel/sources — Pluggable external intelligence sources."""
from core.world_intel.sources.base import Source
from core.world_intel.sources.emsc import EMSCSource
from core.world_intel.sources.fx import FXSource
from core.world_intel.sources.gdacs import GDACSSource
from core.world_intel.sources.gnews import GoogleNewsSource
from core.world_intel.sources.usgs import USGSSource
from core.world_intel.sources.worldbank import WorldBankSource

__all__ = [
    "Source",
    "USGSSource",
    "EMSCSource",
    "GDACSSource",
    "GoogleNewsSource",
    "WorldBankSource",
    "FXSource",
]
