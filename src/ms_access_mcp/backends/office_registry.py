"""Windows registry port for Office Trusted Locations.

Reads any hive, but writes and deletes only under HKCU: trusting a folder for every
user (HKLM) or overriding policy is never this server's decision.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from typing import Any, Protocol

__all__ = ["ExpandableStr", "RegistryPort", "WinRegistry"]

_WRITABLE_HIVE = "HKCU"
# advapi32.RegCreateKeyExW lpdwDisposition answers (winnt.h).
_REG_CREATED_NEW_KEY = 1
_REG_OPENED_EXISTING_KEY = 2
# REG_OPTION_NON_VOLATILE: the key survives a reboot, as Office's own entries do.
_REG_OPTION_NON_VOLATILE = 0


class ExpandableStr(str):
    """A ``REG_EXPAND_SZ`` string: Office expands ``%VAR%`` only in values of this kind."""

    __slots__ = ()


class RegistryPort(Protocol):
    """Minimal registry surface; ``None`` means the key does not exist."""

    def subkeys(self, hive: str, key: str) -> list[str] | None:
        """Return the direct subkey names of *key*, or None when it is missing."""
        ...

    def values(self, hive: str, key: str) -> dict[str, str | int] | None:
        """Return the string and DWORD values of *key*, or None when it is missing."""
        ...

    def write_values(self, hive: str, key: str, values: Mapping[str, str | int]) -> None:
        """Create *key* if needed and set *values* (HKCU only)."""
        ...

    def create_key(self, hive: str, key: str) -> bool:
        """Create *key* and report whether this call created it, not whether it exists (HKCU only)."""
        ...

    def delete_key(self, hive: str, key: str) -> None:
        """Delete the leaf *key* (HKCU only)."""
        ...


def _require_writable(hive: str) -> None:
    if hive != _WRITABLE_HIVE:
        msg = f"Registry writes are allowed only HKCU, not {hive}"
        raise ValueError(msg)


@functools.cache
def _advapi32() -> Any:
    """``advapi32`` with the prototypes this module uses, resolved once (R4-001).

    The library and its ``RegCreateKeyExW``/``RegCloseKey`` prototypes are built on
    first use and reused afterwards, so a claim does not re-declare them on every call.
    """
    import ctypes

    library = ctypes.WinDLL("advapi32", use_last_error=True)
    library.RegCreateKeyExW.restype = ctypes.c_long
    library.RegCreateKeyExW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_ulong,
        ctypes.c_wchar_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_ulong),
    ]
    library.RegCloseKey.restype = ctypes.c_long
    library.RegCloseKey.argtypes = [ctypes.c_void_p]
    return library


class WinRegistry:
    """``winreg`` implementation of :class:`RegistryPort` (str -> REG_SZ, int -> REG_DWORD)."""

    def _root(self, hive: str):
        import winreg

        roots = {"HKCU": winreg.HKEY_CURRENT_USER, "HKLM": winreg.HKEY_LOCAL_MACHINE}
        if hive not in roots:
            msg = f"Unsupported registry hive: {hive}"
            raise ValueError(msg)
        return roots[hive]

    def subkeys(self, hive: str, key: str) -> list[str] | None:
        """Return the direct subkey names of *key*, or None when it is missing."""
        import winreg

        try:
            with winreg.OpenKey(self._root(hive), key) as handle:
                count = winreg.QueryInfoKey(handle)[0]
                return [winreg.EnumKey(handle, index) for index in range(count)]
        except FileNotFoundError:
            return None

    def values(self, hive: str, key: str) -> dict[str, str | int] | None:
        """Return the string and DWORD values of *key*, or None when it is missing."""
        import winreg

        try:
            with winreg.OpenKey(self._root(hive), key) as handle:
                count = winreg.QueryInfoKey(handle)[1]
                result: dict[str, str | int] = {}
                for index in range(count):
                    name, data, kind = winreg.EnumValue(handle, index)
                    if isinstance(data, str):
                        result[name] = ExpandableStr(data) if kind == winreg.REG_EXPAND_SZ else data
                    elif isinstance(data, int):
                        result[name] = data
                return result
        except FileNotFoundError:
            return None

    def write_values(self, hive: str, key: str, values: Mapping[str, str | int]) -> None:
        """Create *key* if needed and set *values* (HKCU only)."""
        import winreg

        _require_writable(hive)
        with winreg.CreateKeyEx(self._root(hive), key, 0, winreg.KEY_WRITE) as handle:
            for name, data in values.items():
                kind = winreg.REG_DWORD if isinstance(data, int) else winreg.REG_SZ
                winreg.SetValueEx(handle, name, 0, kind, data)

    def create_key(self, hive: str, key: str) -> bool:
        """Create *key* and report whether this call created it, not whether it exists (S3).

        ``winreg.CreateKeyEx`` cannot tell the two apart, so the claim goes through
        ``RegCreateKeyExW`` and its ``lpdwDisposition``: ``REG_CREATED_NEW_KEY`` means
        this call owns the key, ``REG_OPENED_EXISTING_KEY`` means another writer got
        there first and its values must be left alone. HKCU only, like every write.
        """
        import ctypes
        import winreg

        _require_writable(hive)
        advapi32 = _advapi32()
        handle = ctypes.c_void_p()
        disposition = ctypes.c_ulong(_REG_OPENED_EXISTING_KEY)
        code = advapi32.RegCreateKeyExW(
            self._root(hive),
            key,
            0,
            None,
            _REG_OPTION_NON_VOLATILE,
            winreg.KEY_WRITE,
            None,
            ctypes.byref(handle),
            ctypes.byref(disposition),
        )
        if code != 0:
            raise ctypes.WinError(code)
        try:
            return disposition.value == _REG_CREATED_NEW_KEY
        finally:
            advapi32.RegCloseKey(handle)

    def delete_key(self, hive: str, key: str) -> None:
        """Delete the leaf *key* (HKCU only)."""
        import winreg

        _require_writable(hive)
        winreg.DeleteKey(self._root(hive), key)
