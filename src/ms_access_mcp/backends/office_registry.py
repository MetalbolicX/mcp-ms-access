"""Windows registry port for Office Trusted Locations.

Reads any hive, but writes and deletes only under HKCU: trusting a folder for every
user (HKLM) or overriding policy is never this server's decision.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

__all__ = ["ExpandableStr", "RegistryPort", "WinRegistry"]

_WRITABLE_HIVE = "HKCU"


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

    def delete_key(self, hive: str, key: str) -> None:
        """Delete the leaf *key* (HKCU only)."""
        ...


def _require_writable(hive: str) -> None:
    if hive != _WRITABLE_HIVE:
        msg = f"Registry writes are allowed only HKCU, not {hive}"
        raise ValueError(msg)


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

    def delete_key(self, hive: str, key: str) -> None:
        """Delete the leaf *key* (HKCU only)."""
        import winreg

        _require_writable(hive)
        winreg.DeleteKey(self._root(hive), key)
