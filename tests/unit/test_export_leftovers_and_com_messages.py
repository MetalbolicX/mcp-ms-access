"""Clear ``com`` export errors, and removal of staging files left by a killed export."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from ms_access_mcp.application import db_export
from ms_access_mcp.application.db_analysis import generate_sql
from ms_access_mcp.application.db_export import export_data
from ms_access_mcp.backends.access import AccessAdapter
from ms_access_mcp.errors import Err, Ok

HEX = "0123456789ab4def8123456789abcdef"


class _ComAdapter(AccessAdapter):
    def __init__(self):
        pass

    def export_table_to_xlsx(self, table_or_query, target_path, sheet_name=None):
        Path(target_path).write_bytes(b"workbook")
        return 1


def _export(folder: Path, export_format: str = "xlsx"):
    return export_data(
        _ComAdapter(), None, [folder], "Orders", str(folder / f"out.{export_format}"), export_format
    )


def _leftover(folder: Path, name: str, age_seconds: float) -> Path:
    path = folder / name
    path.write_bytes(b"partial")
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


@pytest.mark.parametrize("export_format", ["csv", "json"])
def test_com_text_export_says_what_to_do(tmp_path, export_format):
    result = _export(tmp_path, export_format)

    assert isinstance(result, Err)
    assert result.message == (
        f"The 'com' backend cannot export {export_format}. Use format 'xlsx', or open "
        "the database with the auto, dao or odbc backend."
    )
    assert list(tmp_path.iterdir()) == []


def test_com_generate_sql_says_what_to_do(tmp_path):
    result = generate_sql(_ComAdapter(), None, [tmp_path], str(tmp_path / "schema.sql"))

    assert isinstance(result, Err)
    assert result.message == (
        "The 'com' backend cannot generate SQL. Open the database with the auto, dao "
        "or odbc backend."
    )
    assert list(tmp_path.iterdir()) == []


def test_xlsx_export_removes_old_staging_files_of_any_target(tmp_path):
    _leftover(tmp_path, f".out.xlsx.{HEX}.tmp.xlsx", 3700)
    _leftover(tmp_path, f".other report.xlsx.{HEX}.tmp.xlsx", 3700)

    assert isinstance(_export(tmp_path), Ok)
    assert [p.name for p in tmp_path.iterdir()] == ["out.xlsx"]


def test_the_sweep_recognizes_the_names_the_export_creates(tmp_path):
    _leftover(tmp_path, db_export._staging_xlsx_path(tmp_path / "x.xlsx").name, 3700)

    assert isinstance(_export(tmp_path), Ok)
    assert [p.name for p in tmp_path.iterdir()] == ["out.xlsx"]


def test_xlsx_export_keeps_recent_staging_and_every_other_file(tmp_path):
    kept = [
        _leftover(tmp_path, f".out.xlsx.{HEX}.tmp.xlsx", 3000),  # maybe another process
        _leftover(tmp_path, f"out.xlsx.{HEX}.tmp.xlsx", 99999),  # no leading dot
        _leftover(tmp_path, ".out.xlsx.backup.tmp.xlsx", 99999),  # not a generated id
        _leftover(tmp_path, f".out.xlsx.{HEX}.tmp.xlsx.bak", 99999),
        _leftover(tmp_path, "old.tmp.xlsx", 99999),
    ]
    folder = tmp_path / f".dir.{HEX}.tmp.xlsx"
    folder.mkdir()
    os.utime(folder, (1, 1))

    assert isinstance(_export(tmp_path), Ok)
    assert {p.name for p in tmp_path.iterdir()} == {p.name for p in kept} | {folder.name, "out.xlsx"}


def test_a_failed_export_keeps_a_target_named_like_a_staging_file(tmp_path, monkeypatch):
    target = _leftover(tmp_path, f".out.xlsx.{HEX}.tmp.xlsx", 3700)

    def fail(self, *args, **kwargs):
        raise RuntimeError("no such table")

    monkeypatch.setattr(_ComAdapter, "export_table_to_xlsx", fail)
    result = export_data(_ComAdapter(), None, [tmp_path], "Nope", str(target).upper(), "xlsx")

    assert isinstance(result, Err)
    assert target.read_bytes() == b"partial"


def test_a_leftover_that_cannot_be_removed_does_not_fail_the_export(tmp_path, monkeypatch):
    stuck = _leftover(tmp_path, f".out.xlsx.{HEX}.tmp.xlsx", 3700)
    attempts = []

    def refuse(self, missing_ok=False):
        attempts.append(self.name)
        raise PermissionError("in use")

    monkeypatch.setattr(Path, "unlink", refuse)

    assert isinstance(_export(tmp_path), Ok)
    assert attempts == [stuck.name]
    assert (tmp_path / "out.xlsx").read_bytes() == b"workbook"
