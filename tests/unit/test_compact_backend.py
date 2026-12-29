"""Unit tests for the safe DAO compact/repair helper boundary."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

from ms_access_mcp.backends import compact


class _FakeEngine:
    def OpenDatabase(self, *_args, **_kwargs):
        raise RuntimeError("Not a valid password: ;pwd=compact-secret-123")

    def CompactDatabase(self, *_args, **_kwargs):
        raise RuntimeError("Compact failed with ;pwd=compact-secret-123 in the message")


def _install_fake_win32com(monkeypatch: pytest.MonkeyPatch) -> None:
    client = types.ModuleType("win32com.client")
    client.Dispatch = lambda _progid: _FakeEngine()  # type: ignore[attr-defined]
    win32com = types.ModuleType("win32com")
    win32com.client = client  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "win32com", win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", client)


def test_compact_error_never_leaks_password_and_leaves_original_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    password = "compact-secret-123"
    db = tmp_path / "db.accdb"
    db.write_bytes(b"ORIGINAL DATABASE BYTES")
    _install_fake_win32com(monkeypatch)

    with pytest.raises(RuntimeError) as caught:
        compact.compact_repair_database(str(db), "compact", password=password)

    message = str(caught.value)
    assert password not in message
    assert "pwd=" not in message.lower()
    assert db.read_bytes() == b"ORIGINAL DATABASE BYTES"
    assert list(tmp_path.glob(f"{db.stem}.compact-*")) == []
    assert list(tmp_path.glob("*.laccdb")) == []
    assert list(tmp_path.glob("*.ldb")) == []


class _RecordingEngine:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def CompactDatabase(self, *args: Any) -> None:
        self.calls.append(args)


def test_encrypted_compact_does_not_force_a_fixed_version_option(tmp_path: Path) -> None:
    header = b"\x00\x01\x00\x00Standard ACE DB\x00\x03\x01\x00\x00" + b"\x00" * 40
    source = tmp_path / "source.accdb"
    source.write_bytes(header + b"payload")
    destination = tmp_path / "destination.accdb"
    engine = _RecordingEngine()

    compact._compact_database_files(
        engine, source, destination, password="pw", encrypted=True
    )

    args = engine.calls[0]
    assert args[0] == str(source)
    assert args[1] == str(destination)
    assert args[2] == ";pwd=pw"
    assert args[3] == 0
    assert args[4] == ";pwd=pw"


def test_compacted_format_change_is_refused_and_original_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    header = b"\x00\x01\x00\x00Standard ACE DB\x00\x03\x01\x00\x00"
    original = header + b"ORIGINAL PAYLOAD"
    db = tmp_path / "db.accdb"
    db.write_bytes(original)
    _install_fake_win32com(monkeypatch)

    def fake_compact(
        _engine: Any, source: Path, destination: Path, **_kwargs: Any
    ) -> None:
        data = bytearray(Path(source).read_bytes())
        data[20] = 0x02
        data[21] = 0x00
        Path(destination).write_bytes(bytes(data))

    def fake_verify(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(compact, "_compact_database_files", fake_compact)
    monkeypatch.setattr(compact, "_verify_compacted_database", fake_verify)

    with pytest.raises(RuntimeError) as caught:
        compact.compact_repair_database(str(db), "compact")

    message = str(caught.value).lower()
    assert "format" in message or "version" in message
    assert db.read_bytes() == original
    assert list(tmp_path.glob(f"{db.stem}.compact-*")) == []
    assert list(tmp_path.glob("*.laccdb")) == []
    assert list(tmp_path.glob("*.ldb")) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
def test_original_stays_locked_while_its_content_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "db.accdb"
    db.write_bytes(b"ORIGINAL DATABASE BYTES")
    expected = compact._file_sha256(db)
    real_sha256 = compact.hashlib.sha256
    attempts: list[str] = []

    def sha256_while_someone_opens_the_file() -> Any:
        try:
            with db.open("r+b"):
                attempts.append("opened")
        except PermissionError:
            attempts.append("refused")
        return real_sha256()

    monkeypatch.setattr(compact.hashlib, "sha256", sha256_while_someone_opens_the_file)
    compact._check_original_ready(db, expected)
    assert attempts == ["refused"]

    with db.open("r+b") as after_check:
        after_check.write(b"changed")
    with pytest.raises(RuntimeError, match="changed after it was copied"):
        compact._check_original_ready(db, expected)

    with db.open("rb"), pytest.raises(RuntimeError, match="open by another process"):
        compact._check_original_ready(db, expected)
