"""``export_data`` and ``generate_sql`` create new files inside the allowed folders.

The facade used the folder check in its must-exist mode, so an output file that did not exist
yet was refused with ``Output path not allowed``. Tests missed it by creating the file first.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ms_access_mcp.application import database as database_module
from ms_access_mcp.application.database import DatabaseUseCases, Err, Ok


@pytest.fixture
def reached(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the output paths that pass the facade's folder check."""
    paths: list[str] = []

    def record(*args: Any, **kwargs: Any) -> Ok:
        values = [*args, *kwargs.values()]
        paths.extend(value for value in values if isinstance(value, str) and "output-file" in value)
        return Ok(data=None)

    monkeypatch.setattr(database_module, "_export_data", record)
    monkeypatch.setattr(database_module, "_gen_sql", record)
    return paths


@pytest.fixture
def folders(tmp_path: Path) -> tuple[Path, Path]:
    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    return allowed, outside


def _use_cases(allowed: Path, monkeypatch: pytest.MonkeyPatch) -> DatabaseUseCases:
    use_cases = DatabaseUseCases(allowed_dirs=[allowed])
    monkeypatch.setattr(use_cases, "_get_adapter", lambda *_args, **_kwargs: object())
    return use_cases


def _call(use_cases: DatabaseUseCases, operation: str, output: Path) -> Any:
    if operation == "sql":
        return use_cases.generate_sql(str(output))
    return use_cases.export_data("Customers", str(output), operation)  # type: ignore[arg-type]


OPERATIONS = ["csv", "json", "xlsx", "sql"]


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("exists", [False, True])
def test_output_inside_an_allowed_folder_is_accepted(folders, reached, monkeypatch, operation, exists):
    allowed, _outside = folders
    output = allowed / f"output-file.{operation}"
    if exists:
        output.touch()

    result = _call(_use_cases(allowed, monkeypatch), operation, output)

    assert isinstance(result, Ok), result
    assert reached == [str(output)]


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("escape", ["direct", "dot-dot", "missing-parent"])
def test_output_that_is_not_in_an_existing_allowed_folder_is_refused(folders, reached, monkeypatch, operation, escape):
    allowed, outside = folders
    output = {
        "direct": outside / f"output-file.{operation}",
        "dot-dot": allowed / ".." / "outside" / f"output-file.{operation}",
        "missing-parent": allowed / "missing" / f"output-file.{operation}",
    }[escape]

    result = _call(_use_cases(allowed, monkeypatch), operation, output)

    assert isinstance(result, Err)
    assert result.message == f"Output path not allowed: {output}"
    assert reached == []
    assert not output.exists()
