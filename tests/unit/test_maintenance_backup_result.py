"""maintenance_backup returns its result envelope instead of failing to encode it.

Regression (more-progress S8): the real backup put ``pathlib.Path`` values in its result, so
``to_mcp_result`` raised ``TypeError: Object of type WindowsPath is not JSON serializable``
after the backup file was already written. Called through the public in-memory client.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from mcp.client import Client

from ms_access_mcp.mcp_tools import maintenance as maintenance_tools
from ms_access_mcp.server import build_server


def _backup(source: Path) -> dict:
    async def call() -> dict:
        async with Client(build_server("maintenance"), mode="legacy") as client:
            result = await client.call_tool(
                "maintenance_backup", {"path": str(source), "params": {"retention": 5}, "confirm": True}
            )
            assert result.is_error is False, result.content[0].text
            assert result.structured_content == json.loads(result.content[0].text)
            return result.structured_content

    return asyncio.run(call())


def test_backup_reports_where_it_wrote_the_backup_and_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
    source = tmp_path / "data" / "app.accdb"
    source.parent.mkdir()
    source.write_bytes(b"x" * 4096)

    envelope = _backup(source)

    assert envelope["success"] is True
    data = envelope["data"]
    assert isinstance(data["backup_path"], str)
    assert isinstance(data["manifest_path"], str)
    assert Path(data["backup_path"]).read_bytes() == source.read_bytes()
    assert Path(data["manifest_path"]).is_file()
    assert data["manifest_path"] == f"{data['backup_path']}.manifest.json"


def test_discard_dev_copy_reports_the_manifest_it_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Same defect in the sibling tool: the discarded manifest path is returned as a string."""
    import tempfile

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    dev_dir = tmp_path / "ms_access_dev"
    dev_dir.mkdir()
    dev_copy = dev_dir / "copy.accdb"
    dev_copy.write_bytes(b"dev")
    manifest = dev_dir / "abc.json"
    manifest.write_text(json.dumps({"dev_path": str(dev_copy)}))

    async def call():
        async with Client(build_server("maintenance"), mode="legacy") as client:
            return await client.call_tool("maintenance_discard_dev_copy", {"path": str(dev_copy), "confirm": True})

    result = asyncio.run(call())

    assert result.is_error is False, result.content[0].text
    data = result.structured_content["data"]
    assert data["manifest_path"] == str(manifest)
    assert data["dev_path"] == str(dev_copy)
    assert not manifest.exists() and not dev_copy.exists()
