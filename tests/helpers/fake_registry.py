"""In-memory stand-in for the Windows registry port used by trusted-location tests."""

from __future__ import annotations

from collections.abc import Mapping


class FakeRegistry:
    """Case-insensitive key tree keyed by ``(hive, key path)``, mirroring ``RegistryPort``."""

    def __init__(self) -> None:
        self._keys: dict[tuple[str, str], dict[str, str | int]] = {}
        self._names: dict[tuple[str, str], str] = {}
        self.writes: list[tuple[str, str, dict[str, str | int]]] = []
        self.deletes: list[tuple[str, str]] = []

    @staticmethod
    def _id(hive: str, key: str) -> tuple[str, str]:
        return hive, key.strip("\\").casefold()

    def add_key(self, hive: str, key: str, values: Mapping[str, str | int] | None = None) -> None:
        """Seed a key (and its ancestors) without recording a write."""
        parts = key.strip("\\").split("\\")
        for depth in range(1, len(parts) + 1):
            key_id = self._id(hive, "\\".join(parts[:depth]))
            self._keys.setdefault(key_id, {})
            self._names.setdefault(key_id, parts[depth - 1])
        self._keys[self._id(hive, key)].update(values or {})

    def subkeys(self, hive: str, key: str) -> list[str] | None:
        hive_id, key_id = self._id(hive, key)
        if (hive_id, key_id) not in self._keys:
            return None
        prefix = key_id + "\\"
        names = []
        for stored_hive, stored_key in self._keys:
            if stored_hive == hive_id and stored_key.startswith(prefix):
                rest = stored_key[len(prefix):]
                if "\\" not in rest:
                    names.append(self._names[(stored_hive, stored_key)])
        return sorted(names)

    def values(self, hive: str, key: str) -> dict[str, str | int] | None:
        stored = self._keys.get(self._id(hive, key))
        return None if stored is None else dict(stored)

    def write_values(self, hive: str, key: str, values: Mapping[str, str | int]) -> None:
        if hive != "HKCU":
            raise ValueError(f"refusing to write outside HKCU: {hive}")
        self.add_key(hive, key, values)
        self.writes.append((hive, key, dict(values)))

    def create_key(self, hive: str, key: str) -> bool:
        """Create *key* and report whether this call created it (S3, mirrors winreg)."""
        if hive != "HKCU":
            raise ValueError(f"refusing to create outside HKCU: {hive}")
        key_id = self._id(hive, key)
        if key_id in self._keys:
            return False
        self.add_key(hive, key)
        return True

    def delete_key(self, hive: str, key: str) -> None:
        """Delete a leaf key, mirroring ``winreg.DeleteKey`` (S9)."""
        if hive != "HKCU":
            raise ValueError(f"refusing to delete outside HKCU: {hive}")
        key_id = self._id(hive, key)
        if key_id not in self._keys:
            raise FileNotFoundError(f"no such registry key: {hive}\\{key}")
        if self.subkeys(hive, key):
            msg = f"registry key has subkeys: {hive}\\{key}"
            raise OSError(msg)
        del self._keys[key_id]
        del self._names[key_id]
        self.deletes.append((hive, key))
