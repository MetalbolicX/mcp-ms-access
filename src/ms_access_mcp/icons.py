"""Server and prompt icons loaded from the packaged asset files."""

from __future__ import annotations

import base64
from functools import lru_cache
from importlib.resources import files

from mcp.types import Icon

__all__ = ["load_icons"]

#: Approved assets in wire order: (packaged filename, MIME type, declared size).
_ICON_SPECS: tuple[tuple[str, str, str], ...] = (
    ("icon.svg", "image/svg+xml", "any"),
    ("icon-48.png", "image/png", "48x48"),
    ("icon-128.png", "image/png", "128x128"),
)


def _data_uri(data: bytes, mime_type: str) -> str:
    """Encode raw icon bytes as a base64 ``data:`` URI."""
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


@lru_cache(maxsize=1)
def _cached_icons() -> tuple[Icon, ...]:
    """Read the packaged assets and build the icon models once."""
    assets = files("ms_access_mcp").joinpath("assets")
    return tuple(
        Icon(
            src=_data_uri(assets.joinpath(filename).read_bytes(), mime_type),
            mime_type=mime_type,
            sizes=[size],
        )
        for filename, mime_type, size in _ICON_SPECS
    )


def load_icons() -> list[Icon]:
    """Return a fresh list of the server and prompt icons in approved order."""
    return list(_cached_icons())
