"""``create_access_database`` and ``convert_legacy_database`` write new files in allowed folders.

Both checked the output path in its must-exist mode, so they refused every new file.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ms_access_mcp.application import db_admin
from ms_access_mcp.application.database import DatabaseUseCases
from ms_access_mcp.backends import jet3_bridge
from ms_access_mcp.errors import Err, ok
from ms_access_mcp.mcp_tools.ddl import create_access_database
from ms_access_mcp.mcp_tools.maintenance import convert_legacy_database
from ms_access_mcp.safety import is_path_allowed


@pytest.fixture
def written(monkeypatch) -> list[tuple]:
    """Record what reaches the database engine; nothing real is written."""
    calls: list[tuple] = []

    class Adapter:
        def create_database(self, path, *, format="accdb"):
            calls.append((path, format))

    monkeypatch.setattr(db_admin.BackendSelector, "get_adapter", lambda **_kwargs: Adapter())
    monkeypatch.setattr(
        jet3_bridge, "convert_jet3_to_jet4", lambda src, dst: calls.append((src, dst)) or ok(data={"dst": dst})
    )
    return calls


@pytest.fixture
def folders(tmp_path, monkeypatch) -> tuple[Path, Path]:
    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    (allowed / "old.mdb").write_bytes(b"source")
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(allowed))
    return allowed, outside


def _payload(result) -> dict:
    return result.structured_content


@pytest.mark.parametrize("file_format", ["accdb", "mdb"])
def test_create_accepts_a_new_file(folders, written, file_format):
    target = str(folders[0] / f"new.{file_format}")

    assert _payload(create_access_database(target, {"format": file_format}, confirm=True))["success"] is True
    assert written == [(target, file_format)]


def test_create_still_needs_confirmation(folders, written):
    assert _payload(create_access_database(str(folders[0] / "new.accdb")))["success"] is False
    assert written == []


def test_create_never_replaces_a_file(folders, written):
    existing = folders[0] / "old.mdb"

    payload = _payload(create_access_database(str(existing), confirm=True))

    assert payload["error"] == f"Database already exists: {existing}"
    assert (written, existing.read_bytes()) == ([], b"source")


@pytest.mark.parametrize("params", [None, {"dst": "converted.mdb"}])
def test_convert_accepts_a_new_output(folders, written, params):
    source = folders[0] / "old.mdb"
    expected = folders[0] / (params["dst"] if params else "old.jet4.mdb")

    payload = _payload(convert_legacy_database(str(source), params and {"dst": str(expected)}, confirm=True))

    assert payload["success"] is True
    assert written == [(str(source), str(expected))]


def test_convert_never_replaces_a_file(folders, written):
    source, existing = folders[0] / "old.mdb", folders[0] / "old.jet4.mdb"
    existing.write_bytes(b"keep me")

    payload = _payload(convert_legacy_database(str(source), confirm=True))

    assert payload["error"] == f"Destination already exists: {existing}"
    assert (written, existing.read_bytes()) == ([], b"keep me")


@pytest.mark.skipif(os.name != "nt", reason="alternate data streams are an NTFS feature")
@pytest.mark.parametrize("name", ["old.mdb:hidden", "new.mdb:hidden", "old.mdb:hidden:$DATA"])
def test_a_data_stream_inside_a_file_is_never_a_path(folders, written, name):
    source, target = folders[0] / "old.mdb", str(folders[0]) + os.sep + name

    created = _payload(create_access_database(target, confirm=True))
    converted = _payload(convert_legacy_database(str(source), {"dst": target}, confirm=True))
    exported = DatabaseUseCases(allowed_dirs=[folders[0]]).export_data("T", target, "csv")

    assert created["error"] == f"Output path not allowed: {target}"
    assert converted["error"] == f"Destination path not allowed: {target}"
    assert exported == Err(message=f"Output path not allowed: {target}")
    assert not is_path_allowed(target, [folders[0]])
    assert written == []
    assert [p.name for p in folders[0].iterdir()] == ["old.mdb"]


@pytest.mark.parametrize("place", ["outside", "traversal", "missing folder", "similar name"])
def test_both_refuse_a_new_file_elsewhere(folders, written, place):
    allowed, outside = folders
    allowed.with_name("allowed2").mkdir()
    target = {
        "outside": outside / "new.mdb",
        "traversal": allowed / ".." / "outside" / "new.mdb",
        "missing folder": allowed / "nope" / "new.mdb",
        "similar name": allowed.with_name("allowed2") / "new.mdb",
    }[place]

    created = _payload(create_access_database(str(target), confirm=True))
    converted = _payload(convert_legacy_database(str(allowed / "old.mdb"), {"dst": str(target)}, confirm=True))

    assert created["error"] == f"Output path not allowed: {target}"
    assert converted["error"] == f"Destination path not allowed: {target}"
    assert written == []
