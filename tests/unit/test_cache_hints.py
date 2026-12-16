"""S6/S7: cache hints only on the 2026-07-28 path; 2025-11-25 results unchanged.

Spec: ``odd/tasks/subscriptions-cache.md`` S6. The claims are observed through the
public in-memory client on both negotiated paths:

* ``2026-07-28`` (``mode="auto"``): ``tools/list``, ``prompts/list``, ``resources/list``
  and ``resources/templates/list`` carry ``ttlMs=3600000`` / ``cacheScope=private``;
  ``resources/read`` carries ``ttlMs=0`` / ``cacheScope=private``.
* ``2025-11-25`` (``mode="legacy"``): none of those results carries either field.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import quote

import pytest
from mcp.client import Client

from ms_access_mcp.backends import BackendSelector
from ms_access_mcp.server import build_server

_LIST_TTL_MS = 3_600_000
_READ_TTL_MS = 0
_SCOPE = "private"
_TABLES_URI_TEMPLATE = "access://db/{path}/tables"


class _FakeAdapter:
    """Minimal backend stand-in for one successful resource read."""

    SUPPORTS_READONLY_CONNECT = True

    def connect(self, db_path: str, **kwargs: object) -> None:
        self.db_path = db_path

    def disconnect(self) -> None:
        return None

    def get_tables(self) -> list[object]:
        return []


@pytest.fixture
def _resource_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """Allow *tmp_path* and route its database open to a no-op fake adapter."""
    adapter = _FakeAdapter()
    monkeypatch.setattr(BackendSelector, "get_adapter", lambda **_kwargs: adapter)
    monkeypatch.setattr("ms_access_mcp.credentials.resolve_password", lambda _path: "")
    monkeypatch.delenv("ACCESS_MCP_CREDENTIALS_FILE", raising=False)
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
    db_path = tmp_path / "My Db.accdb"
    db_path.write_bytes(b"")
    return str(db_path)


def _wire(result: object) -> dict[str, object]:
    """Return the fields actually present on the parsed wire result."""
    return result.model_dump(by_alias=True, mode="json", exclude_unset=True)  # type: ignore[attr-defined]


def _observe(mode: str, db_path: str) -> dict[str, dict[str, object]]:
    """Read every hinted method through one in-memory client on *mode*."""
    uri = _TABLES_URI_TEMPLATE.format(path=quote(db_path, safe=""))

    async def run() -> dict[str, dict[str, object]]:
        async with Client(build_server("core"), mode=mode) as client:
            results = {
                "tools/list": await client.list_tools(),
                "prompts/list": await client.list_prompts(),
                "resources/list": await client.list_resources(),
                "resources/templates/list": await client.list_resource_templates(),
                "resources/read": await client.read_resource(uri),
            }
            return {method: _wire(result) for method, result in results.items()}

    return asyncio.run(run())


def test_modern_path_publishes_the_approved_cache_hints(_resource_read: str):
    """S6: 2026-07-28 carries the exact ttlMs/cacheScope per method."""
    payloads = _observe("auto", _resource_read)

    for method in ("tools/list", "prompts/list", "resources/list", "resources/templates/list"):
        assert payloads[method]["ttlMs"] == _LIST_TTL_MS, method
        assert payloads[method]["cacheScope"] == _SCOPE, method
    assert payloads["resources/read"]["ttlMs"] == _READ_TTL_MS
    assert payloads["resources/read"]["cacheScope"] == _SCOPE


def test_legacy_path_publishes_no_cache_hint_fields(_resource_read: str):
    """S6: 2025-11-25 results do not carry ttlMs or cacheScope."""
    payloads = _observe("legacy", _resource_read)

    for method, payload in payloads.items():
        assert "ttlMs" not in payload, method
        assert "cacheScope" not in payload, method
