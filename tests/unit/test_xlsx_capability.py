"""Tests for the xlsx capability probe."""

from __future__ import annotations

import winreg

import pytest

_CLICK_TO_RUN_KEY = (
    r"SOFTWARE\Microsoft\Office\ClickToRun\REGISTRY\MACHINE\Software\Microsoft\Office"
    r"\16.0\Access Connectivity Engine\Engines\Excel"
)


class _FakeHandle:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


def _reset_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    import ms_access_mcp.application.xlsx_capability as xlsx_capability

    monkeypatch.setattr(xlsx_capability.IisamProviderProbe, "_cached", None)


def test_probe_returns_false_when_all_registry_keys_are_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """All three engine locations are checked; none present returns False."""
    _reset_probe(monkeypatch)
    import ms_access_mcp.application.xlsx_capability as xlsx_capability

    call_log: list[tuple[int, str]] = []

    def fake_open_key(hkey: int, path: str, *args) -> object:
        call_log.append((hkey, path))
        raise FileNotFoundError("simulated key absent")

    monkeypatch.setattr(winreg, "OpenKey", fake_open_key)

    result = xlsx_capability.IisamProviderProbe.is_excel_provider_registered()
    assert result is False
    assert len(call_log) == 3
    assert any(path == _CLICK_TO_RUN_KEY for _hkey, path in call_log)
    assert all(hkey == winreg.HKEY_LOCAL_MACHINE for hkey, _path in call_log)


def test_probe_recognizes_click_to_run_engine_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Click-to-Run Office engine registration activates the probe."""
    _reset_probe(monkeypatch)
    import ms_access_mcp.application.xlsx_capability as xlsx_capability

    seen: list[tuple[int, str]] = []

    def fake_open_key(hkey: int, path: str, *args) -> object:
        seen.append((hkey, path))
        if path == _CLICK_TO_RUN_KEY and hkey == winreg.HKEY_LOCAL_MACHINE:
            return _FakeHandle()
        raise FileNotFoundError(f"key not found: {path}")

    monkeypatch.setattr(winreg, "OpenKey", fake_open_key)

    result = xlsx_capability.IisamProviderProbe.is_excel_provider_registered()
    assert result is True
    assert (winreg.HKEY_LOCAL_MACHINE, _CLICK_TO_RUN_KEY) in seen


def test_probe_returns_true_when_standard_registry_key_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    """A standard Access Connectivity Engine key still activates the probe."""
    _reset_probe(monkeypatch)
    import ms_access_mcp.application.xlsx_capability as xlsx_capability

    def fake_open_key(hkey: int, path: str, *args) -> object:
        if "Access Connectivity Engine\\Engines\\Excel" in path and "ClickToRun" not in path:
            return _FakeHandle()
        raise FileNotFoundError(f"key not found: {path}")

    monkeypatch.setattr(winreg, "OpenKey", fake_open_key)

    result = xlsx_capability.IisamProviderProbe.is_excel_provider_registered()
    assert result is True


def test_probe_memoization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probe result is cached after first call."""
    _reset_probe(monkeypatch)
    import ms_access_mcp.application.xlsx_capability as xlsx_capability

    call_count = 0

    def fake_open_key(hkey: int, path: str, *args) -> object:
        nonlocal call_count
        if "Excel" in path:
            call_count += 1
        raise FileNotFoundError("simulated")

    monkeypatch.setattr(winreg, "OpenKey", fake_open_key)

    xlsx_capability.IisamProviderProbe.is_excel_provider_registered()
    xlsx_capability.IisamProviderProbe.is_excel_provider_registered()
    xlsx_capability.IisamProviderProbe.is_excel_provider_registered()

    assert call_count == 3  # 3 paths checked on first call, then cached


def test_probe_returns_false_on_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probe returns False on any exception (permissions, absent key, etc.)."""
    _reset_probe(monkeypatch)
    import ms_access_mcp.application.xlsx_capability as xlsx_capability

    monkeypatch.setattr(winreg, "OpenKey", lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError("simulated")))

    result = xlsx_capability.IisamProviderProbe.is_excel_provider_registered()
    assert result is False
