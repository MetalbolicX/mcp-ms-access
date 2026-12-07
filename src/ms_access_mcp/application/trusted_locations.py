"""Access Trusted Locations: list, check, add and remove (odd/tasks/trusted-locations.md).

``list`` and ``check`` are read-only and exposed to MCP; ``add`` and ``remove`` are
reached only from the CLI, because trusting a folder lets any code in files there run
without a prompt.
"""

from __future__ import annotations

import ntpath
import os
import re
import sys
import unicodedata
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from ..backends.office_registry import ExpandableStr, RegistryPort
from ..errors import Err, Ok, err, ok
from ..safety import is_path_allowed

__all__ = [
    "OFFICE_VERSIONS",
    "add_location",
    "check_path",
    "detect_office_version",
    "list_locations",
    "remove_location",
]

OFFICE_VERSIONS = ("16.0", "15.0", "14.0")

_SECURITY = "Access\\Security\\Trusted Locations"
_DESCRIPTION = "ms-access-mcp"
_ENV_PATTERN = re.compile(r"%([^%]+)%")
# The names ntpath.expandvars documents for a %name% token: letters, digits, ``_`` and ``-``
# (cpython Lib/ntpath.py:376, the comment above ``_varpattern``). Only such a token is a
# variable Office would fail to expand; anything else is ordinary path text such as "50% off".
_VAR_TOKEN = re.compile(r"%[A-Za-z0-9_-]+%")
# Character categories that must not hide a network path: format, control and space separators.
_IGNORABLE_CATEGORIES = frozenset({"Cc", "Cf", "Zs"})
# A registry flag string is an ASCII decimal integer, optionally signed (S3).
_FLAG_PATTERN = re.compile(r"[+-]?[0-9]+")
# Suffixes that name a database file, so the folder to check is its parent (S4).
_ACCESS_SUFFIXES = frozenset({".accdb", ".mdb", ".accde", ".mde", ".accdr", ".laccdb", ".ldb"})
# GetDriveTypeW answers: a drive mounted from a network share.
DRIVE_REMOTE = 4
# A trusted-location write is re-read and retried this many times before it is refused (S6).
_MAX_WRITE_ATTEMPTS = 3


def detect_office_version(registry: RegistryPort) -> Ok | Err:
    """Return the first Office version whose HKCU Access key exists.

    A key that cannot be read is an ``Err`` naming it and the error, never an exception (S7).
    """
    for version in OFFICE_VERSIONS:
        probed = f"Software\\Microsoft\\Office\\{version}\\Access"
        try:
            found = registry.subkeys("HKCU", probed) is not None
        except OSError as error:
            return err(f"Microsoft Access settings unreadable: HKCU\\{probed} failed with {error}")
        if found:
            return ok(data=version)
    return err(
        "Microsoft Access settings not found: no HKCU\\Software\\Microsoft\\Office\\<ver>\\Access "
        f"key for {', '.join(OFFICE_VERSIONS)}"
    )


def user_key(version: str) -> str:
    """HKCU key that holds the user's own Trusted Locations."""
    return f"Software\\Microsoft\\Office\\{version}\\{_SECURITY}"


def policy_key(version: str) -> str:
    """Policy key that can switch Trusted Locations off or on for every user."""
    return f"Software\\Policies\\Microsoft\\Office\\{version}\\{_SECURITY}"


def _sources(version: str) -> list[tuple[str, str, str]]:
    """(label, hive, key) for every place Access reads Trusted Locations from."""
    user = user_key(version)
    policy = policy_key(version)
    return [("HKCU", "HKCU", user), ("HKLM", "HKLM", user), ("HKCU-policy", "HKCU", policy), ("HKLM-policy", "HKLM", policy)]


def _flag(values: dict[str, str | int] | None, name: str) -> bool | None:
    """Registry flag: on for a non-zero integer or an ASCII-decimal integer string (S3)."""
    if not values or name not in values:
        return None
    value = values[name]
    if isinstance(value, str):
        text = value.strip()
        if not _FLAG_PATTERN.fullmatch(text):
            return False
        return bool(int(text))
    return bool(value)


def _is_on(values: dict[str, str | int] | None, name: str) -> bool:
    """Flag value read with :func:`_flag`, defaulting to off when the value is absent."""
    return _flag(values, name) is True


def _restrictive_flag(values: dict[str, str | int] | None, name: str) -> bool:
    """Restrictive flag such as ``AllLocationsDisabled``: absent is off, unreadable is ON (S2).

    A value this parser cannot read as an ASCII decimal integer is treated as ON,
    because Office may well honour that policy: reading it as off would silently
    widen macro trust. Integers and integer strings keep their meaning, so ``0`` and
    ``"0"`` stay off and ``1``/``"1"`` stay on.
    """
    if not values or name not in values:
        return False
    value = values[name]
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, str):
        text = value.strip()
        if _FLAG_PATTERN.fullmatch(text):
            return bool(int(text))
    return True


def _registry_path(value: str) -> str:
    """Office expands ``%VAR%`` only in a ``REG_EXPAND_SZ`` value; ``REG_SZ`` is literal (S2)."""
    return os.path.expandvars(value) if isinstance(value, ExpandableStr) else value


def _unreadable(hive: str, key: str, error: OSError) -> Err:
    """A trusted-location key that cannot be read is reported, never raised (S7)."""
    return err(f"Trusted Location unreadable: {hive}\\{key} failed with {error}")


def _write_failed(hive: str, key: str, error: OSError) -> Err:
    """A trusted-location key that cannot be written is reported, never raised (S1)."""
    return err(f"Trusted Location write failed: {hive}\\{key} failed with {error}")


def _delete_failed(hive: str, key: str, error: OSError) -> Err:
    """A trusted-location key that cannot be deleted is reported, never raised (S1)."""
    return err(f"Trusted Location delete failed: {hive}\\{key} failed with {error}")


def _read(registry: RegistryPort, version: str) -> dict[str, Any] | Err:
    locations: list[dict[str, Any]] = []
    allow_network = False
    disabled = False
    for label, hive, key in _sources(version):
        try:
            root_values = registry.values(hive, key)
            names = registry.subkeys(hive, key) or []
        except OSError as error:
            return _unreadable(hive, key, error)
        if label.endswith("-policy"):
            disabled = disabled or _restrictive_flag(root_values, "AllLocationsDisabled")
        network = _flag(root_values, "AllowNetworkLocations")
        if network is not None:
            allow_network = network if label.endswith("-policy") else (allow_network or network)
        for name in names:
            entry = f"{key}\\{name}"
            try:
                values = registry.values(hive, entry) or {}
            except OSError as error:
                return _unreadable(hive, entry, error)
            stored = values.get("Path")
            if not isinstance(stored, str):
                continue
            locations.append({
                "hive": label,
                "key": name,
                "path": _registry_path(stored),
                "allow_subfolders": _is_on(values, "AllowSubfolders"),
                "description": str(values.get("Description", "")),
                "date": str(values.get("Date", "")),
            })
    if disabled:
        locations = [loc for loc in locations if loc["hive"] != "HKCU"]
    return {
        "office_version": version,
        "allow_network_locations": allow_network,
        "user_locations_disabled": disabled,
        "locations": locations,
    }


def list_locations(registry: RegistryPort) -> Ok | Err:
    """List every Trusted Location Access honours, plus the network and policy flags."""
    version = detect_office_version(registry)
    if isinstance(version, Err):
        return version
    state = _read(registry, version.data)
    if isinstance(state, Err):
        return state
    return ok(data=state)


def _windows_long_path(value: str) -> str:
    """Expand 8.3 short names; unchanged off Windows or for paths that do not exist."""
    if sys.platform != "win32":
        return value
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetLongPathNameW(value, buffer, len(buffer))
    return buffer.value if 0 < length < len(buffer) else value


def normalize(
    value: str,
    long_path: Callable[[str], str] = _windows_long_path,
    *,
    expand: bool = True,
) -> str:
    """Comparison key for a folder: long names, no trailing separator, case-folded."""
    source = os.path.expandvars(value) if expand else value
    expanded = ntpath.normpath(long_path(source))
    return ntpath.normcase(expanded).rstrip("\\")


def _folder_of(path: str) -> str:
    """Parent folder when *path* names a file, otherwise the path itself (S4)."""
    # An unreachable share raises instead of answering; treat it as a folder path.
    try:
        is_file = Path(path).is_file()
    except OSError:
        is_file = False
    if not is_file:
        is_file = ntpath.splitext(path)[1].casefold() in _ACCESS_SUFFIXES
    return str(Path(path).parent) if is_file else path


def _drive_type(path: str) -> int:
    """Windows drive type of *path*'s drive; ``0`` (unknown) when it cannot be read."""
    if sys.platform != "win32":
        return 0
    drive = ntpath.splitdrive(ntpath.normpath(_strip_invisible(path)))[0]
    if not drive or _is_unc(drive):
        return 0
    try:
        import ctypes

        return int(ctypes.windll.kernel32.GetDriveTypeW(drive + "\\"))
    except Exception:  # noqa: BLE001 - any failure makes the drive count as local (S1)
        return 0


def _is_ignorable(character: str) -> bool:
    """Whether a leading/trailing character cannot make a path non-network (S1)."""
    return character.isspace() or unicodedata.category(character) in _IGNORABLE_CATEGORIES


def _strip_invisible(value: str) -> str:
    """Drop leading and trailing whitespace and invisible format/control characters (S1)."""
    start = 0
    end = len(value)
    while start < end and _is_ignorable(value[start]):
        start += 1
    while end > start and _is_ignorable(value[end - 1]):
        end -= 1
    return value[start:end]


def _is_network(path: str, drive_type: Callable[[str], int] = _drive_type) -> bool:
    """A UNC path, or a drive Windows reports as remote, is a network location (S1).

    Whitespace and invisible characters around the path are ignored, so a padded stored
    ``Path`` cannot slip past the gate.
    """
    normalized = ntpath.normpath(_strip_invisible(path))
    if _is_unc(normalized):
        return True
    try:
        return drive_type(normalized) == DRIVE_REMOTE
    except Exception:  # noqa: BLE001 - an unreadable drive type counts as local (S1)
        return False


def _matches(target: str, location: dict[str, Any], long_path: Callable[[str], str]) -> bool:
    base = normalize(location["path"], long_path, expand=False)
    return target == base or (location["allow_subfolders"] and target.startswith(base + "\\"))


def check_path(
    registry: RegistryPort,
    path: str,
    *,
    long_path: Callable[[str], str] = _windows_long_path,
    drive_type: Callable[[str], int] = _drive_type,
) -> Ok | Err:
    """Report whether *path* (or a file's folder) is inside a Trusted Location."""
    version = detect_office_version(registry)
    if isinstance(version, Err):
        return version
    state = _read(registry, version.data)
    if isinstance(state, Err):
        return state
    folder = _folder_of(path)
    target = normalize(folder, long_path)
    match = None
    for location in state["locations"]:
        if not state["allow_network_locations"] and _is_network(location["path"], drive_type):
            continue
        if _matches(target, location, long_path):
            match = location
            break
    return ok(data={
        "path": folder,
        "is_trusted": match is not None,
        "match": match,
        "user_locations_disabled": state["user_locations_disabled"],
    })


# =============================================================================
# add / remove (CLI only: trusting a folder lets any code there run unprompted)
# =============================================================================


def _now() -> datetime:
    return datetime.now()


def _access_date(moment: datetime) -> str:
    """Access-style local date stamp, e.g. ``1/2/2026 3:04 PM``."""
    hour = moment.hour % 12 or 12
    meridiem = "AM" if moment.hour < 12 else "PM"
    return f"{moment.month}/{moment.day}/{moment.year} {hour}:{moment.minute:02d} {meridiem}"


def _environment(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _env_get(env: Mapping[str, str], name: str) -> str:
    """Case-insensitive ``get`` so a plain dict behaves like the Windows environment."""
    if name in env:
        return str(env[name])
    wanted = name.upper()
    for key, value in env.items():
        if str(key).upper() == wanted:
            return str(value)
    return ""


def _expand_vars(value: str, env: Mapping[str, str] | None) -> str:
    """Expand ``%VAR%`` against *env* (then the process environment) for stable checks."""
    source = _environment(env)

    def replace(match: re.Match[str]) -> str:
        return _env_get(source, match.group(1)) or match.group(0)

    expanded = _ENV_PATTERN.sub(replace, value)
    return os.path.expandvars(expanded)


def _is_unc(path: str) -> bool:
    """True for a UNC path (either slash style), ignoring invisible padding (S1)."""
    return _strip_invisible(path).startswith(("\\\\", "//"))


def _is_drive_root(path: str) -> bool:
    _drive, tail = ntpath.splitdrive(path)
    return tail.strip("\\/") == ""


def _resolved_key(base: str, long_path: Callable[[str], str]) -> str:
    """Normalize *base* after following links, as the target was, so junctions still compare."""
    try:
        if Path(base).exists():
            base = str(Path(base).resolve())
    except OSError:
        pass
    return normalize(base, long_path)


def _within(target: str, base: str, long_path: Callable[[str], str]) -> bool:
    """True when the normalized *target* is *base* or a folder inside it."""
    if not base:
        return False
    base_key = _resolved_key(base, long_path)
    return target == base_key or target.startswith(base_key + "\\")


def _hkcu_entries(
    registry: RegistryPort, version: str
) -> list[tuple[str, dict[str, str | int]]] | Err:
    """``(key name, values)`` for every HKCU Trusted Location Access can read (S1).

    A key that cannot be read is an ``Err`` naming it and the error, exactly as
    ``list``/``check`` report it, so ``add``/``remove`` refuse before any write or
    delete instead of letting the ``OSError`` escape.
    """
    key = user_key(version)
    entries: list[tuple[str, dict[str, str | int]]] = []
    try:
        names = registry.subkeys("HKCU", key) or []
    except OSError as error:
        return _unreadable("HKCU", key, error)
    for name in names:
        entry = f"{key}\\{name}"
        try:
            values = registry.values("HKCU", entry) or {}
        except OSError as error:
            return _unreadable("HKCU", entry, error)
        if isinstance(values.get("Path"), str):
            entries.append((name, values))
    return entries


def _user_locations_disabled(registry: RegistryPort, version: str) -> bool | Err:
    """Whether policy disables user locations; an unreadable policy key is an ``Err`` (S1)."""
    key = policy_key(version)
    disabled = False
    for hive in ("HKCU", "HKLM"):
        try:
            values = registry.values(hive, key)
        except OSError as error:
            return _unreadable(hive, key, error)
        disabled = disabled or _restrictive_flag(values, "AllLocationsDisabled")
    return disabled


def _next_free_key(registry: RegistryPort, key: str) -> str:
    """Smallest ``LocationN`` not already used under *key*."""
    used: set[int] = set()
    for name in registry.subkeys("HKCU", key) or []:
        if name.casefold().startswith("location") and name[len("location"):].isdigit():
            used.add(int(name[len("location"):]))
    index = 0
    while index in used:
        index += 1
    return f"Location{index}"


class _WriteOutcome(NamedTuple):
    """Result of a verified Trusted Location write (S6); a failure is an ``Err`` instead."""

    written: str | None
    tried: list[str]
    already_trusted: list[str]


def _write_verified(
    registry: RegistryPort,
    key: str,
    values: dict[str, str | int],
) -> _WriteOutcome | Err:
    """Claim ``LocationN`` create-only, write into it, then re-read it (S3, S6).

    Only a key this call created receives the values: a name another writer already
    took answers "existing", so its values stay untouched and the next free key is
    tried. The written entry is re-read; if another writer changed it, another claim is
    attempted while the budget lasts. Reports the written key, every key it tried, and
    any lost key that still holds the requested ``Path``: that folder is already
    trusted through it, so the caller says so instead of claiming anything about it.

    Every registry call in this loop is guarded: an ``OSError`` from the free-key scan,
    the claim, the other writer's key, the write, or the verifying re-read becomes an
    ``Err`` naming that key and the error, never a traceback (S1). A write that fails on
    the key this call created deletes that still-empty key once, best-effort, so a failed
    ``add`` leaves nothing behind (S2); the error message is unchanged, and it says the
    empty key was left behind when even that delete fails.
    """
    tried: list[str] = []
    already_trusted: list[str] = []
    for _attempt in range(_MAX_WRITE_ATTEMPTS):
        try:
            name = _next_free_key(registry, key)
        except OSError as error:
            return _unreadable("HKCU", key, error)
        entry = f"{key}\\{name}"
        try:
            claimed = registry.create_key("HKCU", entry)
        except OSError as error:
            return _write_failed("HKCU", entry, error)
        if not claimed:
            # Another writer owns this name now; never write into someone else's key.
            tried.append(name)
            try:
                rival = registry.values("HKCU", entry) or {}
            except OSError as error:
                return _unreadable("HKCU", entry, error)
            if rival.get("Path") == values["Path"]:
                already_trusted.append(name)
            continue
        try:
            registry.write_values("HKCU", entry, values)
        except OSError as error:
            failure = _write_failed("HKCU", entry, error)
            # The claim created this key, so an empty key left behind is our leak (S2).
            try:
                registry.delete_key("HKCU", entry)
            except OSError:
                return err(f"{failure.message}; the empty key {name} was left behind")
            return failure
        try:
            stored = registry.values("HKCU", entry) or {}
        except OSError as error:
            return _unreadable("HKCU", entry, error)
        if stored.get("Path") == values["Path"] and stored.get("Description") == values["Description"]:
            return _WriteOutcome(name, tried, already_trusted)
        tried.append(name)
        if stored.get("Path") == values["Path"]:
            already_trusted.append(name)
    return _WriteOutcome(None, tried, already_trusted)


def add_location(
    registry: RegistryPort,
    path: str,
    *,
    allowed_dirs: list[Path],
    allow_subfolders: bool = False,
    env: Mapping[str, str] | None = None,
    long_path: Callable[[str], str] = _windows_long_path,
    now: Callable[[], datetime] = _now,
) -> Ok | Err:
    """Trust *path* for this user as ``HKCU\\...\\LocationN`` (S5).

    Every refusal returns before any registry write, so a rejected folder never widens
    macro trust. ``TEMP``/``TMP``/``USERPROFILE`` come from *env* so callers and tests
    are not at the mercy of the ambient environment.
    """
    source = _environment(env)
    raw = (path or "").strip()
    if not raw or not ntpath.isabs(raw):
        return err(f"Trusted Location refused: {path!r} is not an absolute folder path")
    if _is_unc(raw):
        return err(f"Trusted Location refused: {path!r} is a network (UNC) path, which cannot be trusted")
    if _is_drive_root(raw):
        return err(f"Trusted Location refused: {path!r} is a drive root, not a folder")

    expanded = _expand_vars(raw, source)
    leftover = _VAR_TOKEN.search(expanded)
    if leftover:
        # Office shows a REG_SZ entry holding %VAR% as unavailable, so never write one (S2).
        return err(
            f"Trusted Location refused: {path!r} still contains the environment variable "
            f"{leftover.group(0)}; Office would treat that entry as unavailable"
        )
    folder = Path(expanded)
    if not folder.exists():
        return err(f"Trusted Location refused: {path!r} does not exist")
    if not folder.is_dir():
        return err(f"Trusted Location refused: {path!r} is not a directory")
    # Junctions and symlinks are followed so every check below, and the trusted Path
    # itself, name the real folder rather than a link that could point anywhere.
    expanded = str(folder.resolve())
    if _is_unc(expanded) or _is_drive_root(expanded):
        return err(f"Trusted Location refused: {path!r} resolves to {expanded}, which cannot be trusted")

    allowed = [Path(str(entry)) for entry in allowed_dirs]
    if not allowed:
        return err(
            "Trusted Location refused: ACCESS_MCP_ALLOWED_DIRS is unset, so no folder may be trusted"
        )
    if not is_path_allowed(expanded, allowed):
        joined = "; ".join(str(entry) for entry in allowed)
        return err(
            f"Trusted Location refused: {path!r} is outside ACCESS_MCP_ALLOWED_DIRS ({joined})"
        )

    target = normalize(expanded, long_path)
    for variable in ("TEMP", "TMP"):
        base = _env_get(source, variable)
        if _within(target, _expand_vars(base, source), long_path):
            return err(
                f"Trusted Location refused: {path!r} is inside %{variable}% ({base}); "
                "temporary folders are never trusted"
            )
    profile = _expand_vars(_env_get(source, "USERPROFILE"), source)
    if profile and target == _resolved_key(profile, long_path):
        return err(f"Trusted Location refused: {path!r} is the user profile root")
    downloads = ntpath.join(profile, "Downloads") if profile else ""
    if _within(target, _expand_vars(downloads, source), long_path):
        return err(
            f"Trusted Location refused: {path!r} is inside the user's Downloads folder ({downloads})"
        )

    version = detect_office_version(registry)
    if isinstance(version, Err):
        return version
    disabled = _user_locations_disabled(registry, version.data)
    if isinstance(disabled, Err):
        return disabled
    if disabled:
        return err(
            "Trusted Location refused: policy disables user locations (AllLocationsDisabled), "
            "so no user entry can take effect"
        )

    key = user_key(version.data)
    entries = _hkcu_entries(registry, version.data)
    if isinstance(entries, Err):
        return entries
    for name, values in entries:
        if normalize(str(values["Path"]), long_path) != target:
            continue
        existing_subfolders = _is_on(values, "AllowSubfolders")
        if existing_subfolders == bool(allow_subfolders):
            return ok(data={
                "key": name,
                "path": str(values["Path"]),
                "values": values,
                "created": False,
                "already_exists": True,
            })
        return err(
            f"{path!r} is already a Trusted Location ({name}) with "
            f"AllowSubfolders={1 if existing_subfolders else 0}; remove it first to change it"
        )

    values: dict[str, str | int] = {
        "Path": ntpath.normpath(expanded).rstrip("\\") + "\\",
        "AllowSubfolders": 1 if allow_subfolders else 0,
        "Description": _DESCRIPTION,
        "Date": _access_date(now()),
    }
    outcome = _write_verified(registry, key, values)
    if isinstance(outcome, Err):
        return outcome
    written, tried, already_trusted = outcome
    if written is None:
        message = (
            f"Trusted Location refused: no verifiable entry for {path!r} after "
            f"{_MAX_WRITE_ATTEMPTS} attempts (tried {', '.join(tried)} under HKCU\\{key})"
        )
        if already_trusted:
            message += (
                f"; {', '.join(already_trusted)} still hold that Path, so the folder is "
                "already trusted through them"
            )
        return err(message)
    data: dict[str, Any] = {
        "key": written,
        "path": values["Path"],
        "values": values,
        "created": True,
    }
    if already_trusted:
        data["already_trusted"] = list(already_trusted)
    return ok(data=data)


def remove_location(
    registry: RegistryPort,
    path: str,
    *,
    force: bool = False,
    env: Mapping[str, str] | None = None,
    long_path: Callable[[str], str] = _windows_long_path,
) -> Ok | Err:
    """Remove this user's Trusted Location for *path* (S5).

    Only an HKCU entry for exactly that folder is ever deleted, and only when it carries
    this server's description unless *force* is set. HKLM and policy entries stay. The
    input is resolved like :func:`add_location` resolves it: ``%VAR%`` from *env* is
    expanded, an existing junction/symlink is followed, and the result is normalized, so
    a folder added through an alias can be removed through that same alias.
    """
    raw = (path or "").strip()
    if not raw:
        return err("Trusted Location removal needs a folder path")
    version = detect_office_version(registry)
    if isinstance(version, Err):
        return version

    target = _resolved_key(_expand_vars(raw, _environment(env)), long_path)
    key = user_key(version.data)
    entries = _hkcu_entries(registry, version.data)
    if isinstance(entries, Err):
        return entries
    for name, values in entries:
        if normalize(str(values["Path"]), long_path) != target:
            continue
        description = str(values.get("Description", ""))
        if description != _DESCRIPTION and not force:
            return err(
                f"Trusted Location {name} describes {path!r} as {description or '(no description)'}, "
                f"not {_DESCRIPTION!r}; use --force to remove it"
            )
        registry_entry = f"{key}\\{name}"
        try:
            registry.delete_key("HKCU", registry_entry)
        except OSError as error:
            return _delete_failed("HKCU", registry_entry, error)
        return ok(data={
            "key": name,
            "path": str(values["Path"]),
            "values": values,
            "deleted": True,
        })

    return ok(data={
        "key": None,
        "path": raw,
        "values": None,
        "deleted": False,
        "message": f"{path!r} is not a user trusted location; nothing was removed",
    })
