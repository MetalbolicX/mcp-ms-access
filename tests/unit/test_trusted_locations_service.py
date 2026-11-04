"""Tests for application/trusted_locations.py — Access Trusted Locations service (odd/tasks/trusted-locations.md)."""

from __future__ import annotations

import sys

import pytest

from ms_access_mcp.application.trusted_locations import detect_office_version
from ms_access_mcp.errors import Err, Ok
from tests.helpers.fake_registry import FakeRegistry

OFFICE = "Software\\Microsoft\\Office"


class TestOfficeVersion:
    """S2: first existing HKCU Office\\<ver>\\Access among 16.0, 15.0, 14.0."""

    def test_detects_16(self):
        reg = FakeRegistry()
        reg.add_key("HKCU", f"{OFFICE}\\16.0\\Access")
        reg.add_key("HKCU", f"{OFFICE}\\15.0\\Access")
        assert detect_office_version(reg) == Ok(data="16.0")

    def test_falls_back_to_older_version(self):
        reg = FakeRegistry()
        reg.add_key("HKCU", f"{OFFICE}\\15.0\\Access")
        assert detect_office_version(reg) == Ok(data="15.0")

    def test_office_key_without_access_is_not_a_match(self):
        reg = FakeRegistry()
        reg.add_key("HKCU", f"{OFFICE}\\16.0\\Excel")
        result = detect_office_version(reg)
        assert isinstance(result, Err)

    def test_none_found_names_probed_key(self):
        result = detect_office_version(FakeRegistry())
        assert isinstance(result, Err)
        assert "HKCU\\Software\\Microsoft\\Office\\<ver>\\Access" in result.message
        assert "16.0, 15.0, 14.0" in result.message


@pytest.mark.skipif(sys.platform != "win32", reason="winreg is Windows-only")
class TestWinRegistry:
    """S1: the winreg port reads every hive but writes only HKCU."""

    def test_reads_existing_key(self):
        from ms_access_mcp.backends.office_registry import WinRegistry

        assert isinstance(WinRegistry().subkeys("HKCU", "Software\\Microsoft"), list)

    def test_missing_key_is_none(self):
        from ms_access_mcp.backends.office_registry import WinRegistry

        reg = WinRegistry()
        assert reg.subkeys("HKCU", "Software\\ms-access-mcp-no-such-key") is None
        assert reg.values("HKCU", "Software\\ms-access-mcp-no-such-key") is None

    @pytest.mark.parametrize("hive", ["HKLM", "HKCR"])
    def test_write_outside_hkcu_refused(self, hive):
        from ms_access_mcp.backends.office_registry import WinRegistry

        with pytest.raises(ValueError, match="only HKCU"):
            WinRegistry().write_values(hive, "Software\\ms-access-mcp-test", {"Path": "x"})

    @pytest.mark.parametrize("hive", ["HKLM", "HKCR"])
    def test_delete_outside_hkcu_refused(self, hive):
        from ms_access_mcp.backends.office_registry import WinRegistry

        with pytest.raises(ValueError, match="only HKCU"):
            WinRegistry().delete_key(hive, "Software\\ms-access-mcp-test")
