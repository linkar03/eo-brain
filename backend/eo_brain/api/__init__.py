"""FastAPI application with tile serving."""

from __future__ import annotations

from importlib import import_module
from typing import Any

# Resolved on first access (PEP 562): importing one submodule (speech, status,
# the chat stream) must not pull in the app and its whole raster stack.
_EXPORTS = {
    "app": ("eo_brain.api.main", "app"),
    "tiles_router": ("eo_brain.api.tiles", "router"),
    "save_severity_cog": ("eo_brain.api.cog", "save_severity_cog"),
    "save_ndvi_cog": ("eo_brain.api.cog", "save_ndvi_cog"),
    "save_water_cog": ("eo_brain.api.cog", "save_water_cog"),
    "cleanup_job_cogs": ("eo_brain.api.cog", "cleanup_job_cogs"),
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    try:
        module, attribute = _EXPORTS[name]
    except KeyError:
        # AttributeError lets "from eo_brain.api import main" fall back to the submodule.
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    return getattr(import_module(module), attribute)
