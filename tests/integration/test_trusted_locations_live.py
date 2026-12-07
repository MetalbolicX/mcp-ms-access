"""Opt-in live Trusted Locations round trip against the real HKCU (odd/tasks/trusted-locations.md, T5).

Writes one HKCU Trusted Location for a scratch folder, proves Access-visible state through
``list``/``check``, removes it and asserts the user's existing entries are byte-for-byte
unchanged. Skipped unless ``ACCESS_MCP_LIVE_REGISTRY=1`` because it touches the user's registry.
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="Windows registry only"),
    pytest.mark.skipif(
        os.environ.get("ACCESS_MCP_LIVE_REGISTRY") != "1",
        reason="set ACCESS_MCP_LIVE_REGISTRY=1 to write a real HKCU Trusted Location",
    ),
]


def _snapshot(registry, key):
    return {name: registry.values("HKCU", f"{key}\\{name}") for name in registry.subkeys("HKCU", key) or []}


def test_add_check_remove_round_trip_restores_hkcu(tmp_path):
    from ms_access_mcp.application.trusted_locations import (
        add_location,
        check_path,
        detect_office_version,
        list_locations,
        remove_location,
        user_key,
    )
    from ms_access_mcp.backends.office_registry import WinRegistry

    registry = WinRegistry()
    version = detect_office_version(registry)
    if not hasattr(version, "data"):
        pytest.skip("Microsoft Access settings not found in HKCU")
    key = user_key(version.data)
    before = _snapshot(registry, key)
    folder = tmp_path / "trusted-live"
    folder.mkdir()
    # pytest's tmp_path lives under %TEMP%, which add refuses by design; point TEMP elsewhere.
    env = {"TEMP": "C:\\ms-access-mcp-no-temp", "TMP": "C:\\ms-access-mcp-no-temp", "USERPROFILE": os.environ["USERPROFILE"]}
    added_key = None
    try:
        added = add_location(registry, str(folder), allowed_dirs=[tmp_path], env=env)
        assert added.data["created"] is True
        added_key = added.data["key"]

        assert check_path(registry, str(folder)).data["is_trusted"] is True
        listed = [loc for loc in list_locations(registry).data["locations"] if loc["key"] == added_key]
        assert listed and listed[0]["description"] == "ms-access-mcp"

        removed = remove_location(registry, str(folder))
        assert removed.data["deleted"] is True
        added_key = None
        assert check_path(registry, str(folder)).data["is_trusted"] is False
    finally:
        if added_key is not None:
            registry.delete_key("HKCU", f"{key}\\{added_key}")
    assert _snapshot(registry, key) == before


def test_create_key_reports_new_then_existing_on_a_scratch_key():
    """S3: the create-only claim is real ``REG_CREATED_NEW_KEY`` vs existing.

    Touches only ``HKCU\\Software\\ms-access-mcp-test\\<uuid>`` and deletes it again.
    """
    import uuid
    import winreg

    from ms_access_mcp.backends.office_registry import WinRegistry

    registry = WinRegistry()
    parent = "Software\\ms-access-mcp-test"
    key = f"{parent}\\{uuid.uuid4().hex}"
    try:
        assert registry.create_key("HKCU", key) is True
        assert registry.create_key("HKCU", key) is False
        registry.write_values("HKCU", key, {"Path": "C:\\Temp\\db"})
        assert registry.values("HKCU", key) == {"Path": "C:\\Temp\\db"}
    finally:
        try:
            registry.delete_key("HKCU", key)
        except FileNotFoundError:
            pass
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, parent)
        except OSError:
            pass  # already gone, or another test still holds a key below it
