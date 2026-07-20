"""PraxisLedger bootstrap package."""

from praxisledger._version import VERSION as __version__
from praxisledger.status import project_status

__all__ = ["__version__", "project_status"]
