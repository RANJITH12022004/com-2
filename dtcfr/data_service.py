#!/usr/bin/env python3
"""
data_service.py - Data storage and management service for Friability Tester
Handles CRUD for recipes, reports, members, and factory settings.
All data stored as JSON files under STORAGE_DIR.
"""

import hashlib
import hmac
import json
import os
import pathlib
import secrets
import tempfile
import threading
import time
from datetime import datetime, timedelta
from typing import Optional, Dict, List, Any

import rbac_service

_config = {}
_storage_dir = None
_reports_dir = None
_current_user = None
# Serialize atomic writes per absolute path. Flask serves threaded requests; a shared
# "file.json.tmp" name races and raises FileNotFoundError on os.replace after factory
# reset / login when many endpoints refresh the session concurrently.
_json_write_locks_guard = threading.Lock()
_json_write_locks: Dict[str, threading.Lock] = {}
# Hold across read-modify-write of recipes.json so two concurrent saves cannot
# each load the same list and drop the other recipe on replace.
_recipes_mutate_lock = threading.Lock()

FACTORY_USERNAME = "RLERLT"
FACTORY_PASSWORD = "Rahul"
FACTORY_USER = {
    "id": 0,
    "name": "Factory",
    "username": FACTORY_USERNAME,
    "role": "Factory",
}

def _creation_password_pepper() -> str:
    return os.environ.get("KIOSK_PASSWORD_PEPPER", "tapdensity-kiosk-default-pepper-v1")


def hash_creation_password(salt: str, password: str) -> str:
    """SHA-256 hex digest of pepper + salt + password (UTF-8). Used to detect reuse of admin-set initial password."""
    raw = f"{_creation_password_pepper()}:{salt}:{password}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _set_creation_password_commitment(member: Dict[str, Any], password: str) -> None:
    salt = secrets.token_hex(16)
    member["creationPasswordSalt"] = salt
    member["creationPasswordHash"] = hash_creation_password(salt, password)


def _clear_creation_password_commitment(member: Dict[str, Any]) -> None:
    member.pop("creationPasswordSalt", None)
    member.pop("creationPasswordHash", None)
    member["mustChangePassword"] = False


def new_password_matches_creation_commitment(member: Dict[str, Any], new_password: str) -> bool:
    """True if new_password matches the stored admin-creation commitment (caller should reject)."""
    salt = str(member.get("creationPasswordSalt") or "")
    expected = str(member.get("creationPasswordHash") or "")
    if not salt or not expected:
        return False
    return hmac.compare_digest(hash_creation_password(salt, new_password), expected)


def sanitize_member_for_client(member: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return a shallow copy safe for JSON responses (no password or creation commitment fields)."""
    if not member:
        return None
    safe = dict(member)
    safe.pop("password", None)
    safe.pop("creationPasswordSalt", None)
    safe.pop("creationPasswordHash", None)
    return safe


def complete_mandatory_password_reset(username: str, new_password: str) -> Dict[str, Any]:
    """Apply new password and clear mandatory-change flags after server-side checks elsewhere."""
    m = get_member_by_username(username)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    if not bool(m.get("mustChangePassword")):
        raise ValueError("Password change is not required for this account")
    m["password"] = str(new_password or "")
    m["passwordLastChangedAt"] = datetime.utcnow().isoformat() + "Z"
    _clear_creation_password_commitment(m)
    _save_member_record(m)
    return m


def clear_mandatory_password_reset_flags(member_id: int) -> None:
    """Clear first-login mandatory flags after a successful password change (e.g. expiry reset)."""
    m = get_member(member_id)
    if not m:
        return
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        return
    _clear_creation_password_commitment(m)
    _save_member_record(m)


PERMISSIONS_VERSION = rbac_service.PERMISSIONS_VERSION
FEATURE_CATALOG_KEYS = rbac_service.FEATURE_CATALOG_KEYS


def init(config):
    """Initialize data service with config."""
    global _config, _storage_dir, _reports_dir
    _config = dict(config)
    _storage_dir = pathlib.Path(_config.get("STORAGE_DIR", "./storage"))
    _reports_dir = pathlib.Path(_config.get("REPORTS_DIR", "./reports"))
    _storage_dir.mkdir(parents=True, exist_ok=True)
    _reports_dir.mkdir(parents=True, exist_ok=True)
    # Power-cut autocorrect: hollow USB JSON/lists <- durable, then biometric links.
    try:
        autocorrect_storage_from_durable()
    except Exception:
        _restore_critical_json_from_durable()
        restore_report_files()
    _sync_factory_settings_storage()


def _app_root_storage_dir() -> pathlib.Path:
    app_root = pathlib.Path(
        _config.get("APP_ROOT") or os.environ.get("APP_ROOT", "/opt/kiosk")
    )
    return app_root / "storage"


def _factory_settings_mirror_path() -> pathlib.Path:
    return _app_root_storage_dir() / "factorySettings.json"


def _file_mtime(path: pathlib.Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _merge_factory_settings_dicts(primary: Dict[str, Any], secondary: Dict[str, Any]) -> Dict[str, Any]:
    """Merge settings; non-empty values in the newer primary dict win per key."""
    out = dict(secondary or {})
    for key, value in (primary or {}).items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        out[key] = value
    return out


def _normalize_factory_settings_dict(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Apply the same validation/normalization used when saving factory settings."""
    def _to_bool(v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return bool(v)
        if isinstance(v, str):
            t = v.strip().lower()
            if t in ("false", "0", "off", "no", "disabled"):
                return False
            if t in ("true", "1", "on", "yes", "enabled"):
                return True
        return True

    if not isinstance(settings, dict):
        settings = {}
    merged = dict(settings)
    merged.pop("loadCellRange", None)
    merged["biometricEnabled"] = _to_bool(merged.get("biometricEnabled", True))
    for key, default, min_val, max_val in [
        ("maxRecipes", 150, 1, 999),
        ("maxUsers", 10, 1, 999),
        ("maxAdmins", 2, 1, 99),
        ("maxSupervisors", 3, 1, 99),
        ("maxQa", 3, 1, 99),
        ("passwordResetPeriodDays", 30, 1, 3650),
        ("autoLogoutMinutes", 0, 0, 10080),
    ]:
        val = merged.get(key)
        if val is not None:
            try:
                val = max(min_val, min(max_val, int(val)))
            except (ValueError, TypeError):
                val = default
            merged[key] = val
        else:
            merged[key] = default
    return merged


def _sync_factory_settings_storage() -> None:
    """
    Keep factorySettings.json consistent on internal USB and APP_ROOT/storage.
    After power loss the service must not read stale defaults from the wrong path.
    """
    canonical = _get_storage_path("factorySettings.json")
    mirror = _factory_settings_mirror_path()
    try:
        mirror.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    canon_data = _load_json_file(canonical, default={}) if canonical.exists() else {}
    mirror_data = _load_json_file(mirror, default={}) if mirror.exists() else {}
    if not isinstance(canon_data, dict):
        canon_data = {}
    if not isinstance(mirror_data, dict):
        mirror_data = {}

    if canonical.exists() and mirror.exists():
        if _file_mtime(canonical) >= _file_mtime(mirror):
            merged = _merge_factory_settings_dicts(canon_data, mirror_data)
        else:
            merged = _merge_factory_settings_dicts(mirror_data, canon_data)
    elif canonical.exists():
        merged = dict(canon_data)
    elif mirror.exists():
        merged = dict(mirror_data)
    else:
        return

    merged = _normalize_factory_settings_dict(merged)
    _save_json_file(canonical, merged)
    if mirror.resolve() != canonical.resolve():
        _save_json_file(mirror, merged)


def _get_storage_path(filename: str) -> pathlib.Path:
    safe_name = "".join(c for c in filename if c.isalnum() or c in "-_.")
    return _storage_dir / safe_name


def _load_json_file(filepath: pathlib.Path, default=None):
    if default is None:
        default = []
    path = pathlib.Path(filepath)
    if path.name in _DURABLE_JSON_NAMES and path.parent != _DURABLE_DIR:
        _restore_json_from_durable(path.name)
        if _is_usb_pending(path.name):
            mirrored = _json_usable(_DURABLE_DIR / path.name)
            if mirrored is not None:
                return mirrored
    data = _json_usable(path)
    if data is not None:
        # USB may keep a literal {} for checkpoints after power loss; prefer durable.
        if (
            path.name in ("test_run.json", "validation_run.json")
            and path.parent != _DURABLE_DIR
            and _is_empty_checkpoint(data)
        ):
            mirrored = _json_usable(_DURABLE_DIR / path.name)
            if mirrored is not None and not _is_empty_checkpoint(mirrored):
                return mirrored
        return data
    if path.name in _DURABLE_JSON_NAMES and path.parent != _DURABLE_DIR:
        mirrored = _json_usable(_DURABLE_DIR / path.name)
        if mirrored is not None:
            return mirrored
    return default


# members.json lives on the internal VFAT stick. A rename there is not crash-safe:
# after power loss the directory entry often comes back with size 0, so the
# fingerprint template id is gone while the sensor still has the finger.
# Keep a second copy on the ext4 root filesystem and restore it if the stick copy is empty.
_DURABLE_DIR = pathlib.Path("/var/lib/kiosk/durable")


def _fsync_dir(dirpath: pathlib.Path) -> None:
    """Best-effort directory fsync so rename/create survives sudden power loss."""
    try:
        fd = os.open(str(dirpath), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _json_write_lock_for(filepath: pathlib.Path) -> threading.Lock:
    key = os.path.normpath(str(filepath))
    with _json_write_locks_guard:
        lock = _json_write_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _json_write_locks[key] = lock
        return lock


def _ensure_storage_dirs() -> None:
    """Recreate STORAGE_DIR / REPORTS_DIR after factory reset or USB remount."""
    if _storage_dir is not None:
        _storage_dir.mkdir(parents=True, exist_ok=True)
    if _reports_dir is not None:
        _reports_dir.mkdir(parents=True, exist_ok=True)
    if _storage_dir is not None:
        db_dir = _storage_dir.parent / "db"
        try:
            db_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def _json_usable(path: pathlib.Path):
    """Parsed JSON, or None when the file is missing, empty, or corrupt.

    A 0-byte members.json is what VFAT leaves after a power cut. That must not
    be treated as a real empty user list.
    """
    try:
        if not path.exists() or path.stat().st_size <= 0:
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _is_empty_checkpoint(data) -> bool:
    """True for missing/{} checkpoints that must not block durable restore.

    After a hard power cut the USB stick often keeps a literal ``{}`` while the
    ext4 durable copy still holds the mid-test RUNNING snapshot. Treating ``{}``
    as usable skipped restore and dropped the aborted report entirely.
    """
    if not isinstance(data, dict) or not data:
        return True
    if data.get("type") or data.get("baskets") or data.get("reports"):
        return False
    if data.get("_checkpointPhase") or data.get("_pendingReportId") is not None:
        return False
    if data.get("status") or data.get("testData") or data.get("productName"):
        return False
    if data.get("phase") or data.get("stroke") or data.get("temp"):
        return False
    return True


def _atomic_write_json(filepath: pathlib.Path, data) -> None:
    """Write JSON via temp file + replace + directory fsync."""
    filepath = pathlib.Path(filepath)
    parent = filepath.parent
    lock = _json_write_lock_for(filepath)
    last_err: Optional[BaseException] = None
    with lock:
        for attempt in range(3):
            try:
                parent.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                last_err = e
                time.sleep(0.02 * (attempt + 1))
                continue
            fd = None
            tmp_path = None
            replaced = False
            try:
                fd, tmp_name = tempfile.mkstemp(
                    prefix=".{0}.".format(filepath.name),
                    suffix=".tmp",
                    dir=str(parent),
                )
                tmp_path = pathlib.Path(tmp_name)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    fd = None
                    json.dump(data, f, indent=2, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(str(tmp_path), str(filepath))
                replaced = True
                _fsync_dir(parent)
                return
            except OSError as e:
                last_err = e
                # errno 2 = ENOENT (USB remount / raced leftover). Retry.
                if getattr(e, "errno", None) != 2 or attempt >= 2:
                    raise
                time.sleep(0.02 * (attempt + 1))
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if tmp_path is not None and not replaced:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
        if last_err is not None:
            raise last_err
        raise OSError("Failed to write {}".format(filepath))


# These files are how reports, in-progress tests, and user links survive a power cut.
# On VFAT a crashed rename comes back as 0 bytes, so each one also lives on the SD card.
_DURABLE_JSON_NAMES = (
    "members.json",
    "reports.json",
    "recipes.json",
    "disabled_recipes.json",
    "factorySettings.json",
    "test_run.json",
    "validation_run.json",
    "userGroups.json",
)
_PENDING_PATH = _DURABLE_DIR / "usb_pending.json"


def _save_durable_json(filename: str, data) -> None:
    """Copy one storage JSON file onto the SD card (ext4)."""
    _atomic_write_json(_DURABLE_DIR / filename, data)


def _clear_durable_json(filename: str) -> None:
    path = _DURABLE_DIR / filename
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _json_canon(data) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _dir_writable(directory: pathlib.Path) -> bool:
    """True when a file can be created in this directory (stick is read-write)."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".kiosk_rw_probe"
        fd = os.open(str(probe), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
        try:
            os.write(fd, b"1")
            os.fsync(fd)
        finally:
            os.close(fd)
        os.unlink(str(probe))
        return True
    except OSError:
        return False


def _pending_names() -> set:
    data = _json_usable(_PENDING_PATH)
    if isinstance(data, list):
        return {str(item) for item in data}
    return set()


def _write_pending(names: set) -> None:
    _atomic_write_json(_PENDING_PATH, sorted(names))


def _is_usb_pending(filename: str) -> bool:
    return filename in _pending_names()


def _mark_usb_pending(filename: str) -> None:
    names = _pending_names()
    names.add(filename)
    try:
        _write_pending(names)
    except OSError:
        pass


def _clear_usb_pending(filename: str) -> None:
    names = _pending_names()
    if filename not in names:
        return
    names.discard(filename)
    try:
        _write_pending(names)
    except OSError:
        pass


def _usb_matches(path: pathlib.Path, data) -> bool:
    got = _json_usable(path)
    if got is None:
        return False
    return _json_canon(got) == _json_canon(data)



def _is_empty_list_payload(data) -> bool:
    """True when USB has a literal empty list that must not block durable restore."""
    return isinstance(data, list) and len(data) == 0


def _payload_has_substance(filename: str, data) -> bool:
    """True when a durable/USB JSON payload actually holds recoverable records."""
    if data is None:
        return False
    if filename == "userGroups.json":
        if isinstance(data, dict):
            groups = data.get("groups")
            if isinstance(groups, list):
                return len(groups) > 0
            return len(data) > 0
        return False
    if filename in ("factorySettings.json",):
        return isinstance(data, dict) and len(data) > 0
    if filename in ("test_run.json", "validation_run.json"):
        return isinstance(data, dict) and not _is_empty_checkpoint(data)
    if isinstance(data, list):
        return len(data) > 0
    if isinstance(data, dict):
        return len(data) > 0
    return False


def _record_id_key(record):
    if not isinstance(record, dict):
        return None
    for key in ("id", "reportId", "uuid"):
        if record.get(key) is None:
            continue
        try:
            return (key, int(record.get(key)))
        except (TypeError, ValueError):
            return (key, str(record.get(key)))
    return None


def _record_richness(record) -> int:
    """Prefer the copy with more filled fields after a torn VFAT write."""
    if not isinstance(record, dict):
        return 0
    n = 0
    for value in record.values():
        if value is None:
            continue
        if value == "" or value == [] or value == {}:
            continue
        n += 1
    return n


def _merge_records_by_id(usb_list, mirror_list):
    """Union USB + durable lists by id. Missing USB rows come back from durable.

    When both have the same id, keep the richer record (torn power-cut writes
    often leave a shorter JSON object on VFAT).
    """
    if not isinstance(usb_list, list):
        usb_list = []
    if not isinstance(mirror_list, list):
        mirror_list = []
    merged = {}
    order = []

    def _ingest(rows):
        for row in rows:
            key = _record_id_key(row)
            if key is None:
                order.append(("anon", row))
                continue
            if key not in merged:
                merged[key] = row
                order.append(("id", key))
                continue
            if _record_richness(row) > _record_richness(merged[key]):
                merged[key] = row

    _ingest(usb_list)
    _ingest(mirror_list)
    out = []
    seen = set()
    for kind, payload in order:
        if kind == "id":
            if payload in seen:
                continue
            seen.add(payload)
            out.append(merged[payload])
        else:
            out.append(payload)
    for key, row in merged.items():
        if key not in seen:
            out.append(row)
            seen.add(key)
    return out


def _usb_needs_durable_restore(filename: str, usb_data, mirror_data) -> bool:
    """Decide whether the stick copy is hollow/corrupt relative to durable.

    Algorithm (power-cut safe):
      1. Unreadable / 0-byte / corrupt USB  -> restore when durable has substance
      2. Literal [] / {} / empty groups on USB while durable has records -> restore
      3. Checkpoint {} on USB while durable has a real run -> restore
      4. Otherwise keep USB (it may be newer)
    """
    if not _payload_has_substance(filename, mirror_data):
        return False
    if usb_data is None:
        return True
    if filename in ("test_run.json", "validation_run.json"):
        return _is_empty_checkpoint(usb_data)
    if filename == "userGroups.json":
        if isinstance(usb_data, dict):
            groups = usb_data.get("groups")
            if isinstance(groups, list) and len(groups) == 0:
                return True
            if len(usb_data) == 0:
                return True
        return False
    if isinstance(usb_data, list) and len(usb_data) == 0:
        return True
    if isinstance(usb_data, dict) and len(usb_data) == 0:
        return True
    return False


def _usb_list_missing_durable_ids(usb_data, mirror_data) -> bool:
    """True when durable has ids that USB lost (partial VFAT wipe / torn rewrite)."""
    if not isinstance(usb_data, list) or not isinstance(mirror_data, list):
        return False
    if len(mirror_data) == 0:
        return False
    if len(usb_data) >= len(mirror_data):
        return False
    usb_ids = { _record_id_key(r) for r in usb_data }
    usb_ids.discard(None)
    for row in mirror_data:
        key = _record_id_key(row)
        if key is not None and key not in usb_ids:
            return True
    return False


def _restore_json_from_durable(filename: str) -> None:
    """Put the SD-card copy onto the stick when the stick copy is empty or unverified.

    The SD-card copy stays. It is the copy that survives a hard power cut.

    For members/reports lists, also merge durable-only ids back onto USB when the
    stick still has a non-empty but incomplete list after power loss.
    """
    if _storage_dir is None:
        return
    usb = pathlib.Path(_storage_dir) / filename
    mirror = _DURABLE_DIR / filename
    usb_data = _json_usable(usb)
    mirror_data = _json_usable(mirror)
    # Checkpoint files: a literal {} on VFAT is not a real checkpoint.
    if filename in ("test_run.json", "validation_run.json"):
        if _is_empty_checkpoint(usb_data):
            usb_data = None
        if _is_empty_checkpoint(mirror_data):
            mirror_data = None

    pending = _is_usb_pending(filename)
    needs = pending or _usb_needs_durable_restore(filename, usb_data, mirror_data)

    # Partial list loss: merge durable ids back, then write USB + keep durable.
    if (
        not needs
        and filename in ("members.json", "reports.json", "recipes.json", "disabled_recipes.json")
        and _usb_list_missing_durable_ids(usb_data, mirror_data)
    ):
        merged = _merge_records_by_id(usb_data, mirror_data)
        if _dir_writable(usb.parent):
            try:
                _atomic_write_json(usb, merged)
                _save_durable_json(filename, merged)
                if _usb_matches(usb, merged):
                    _clear_usb_pending(filename)
                    return
            except OSError:
                pass
        _mark_usb_pending(filename)
        return

    if mirror_data is not None and needs:
        if _dir_writable(usb.parent):
            try:
                _atomic_write_json(usb, mirror_data)
                if _usb_matches(usb, mirror_data):
                    _clear_usb_pending(filename)
                    return
            except OSError:
                pass
        _mark_usb_pending(filename)
        return
    if usb_data is not None and mirror_data is None:
        try:
            _save_durable_json(filename, usb_data)
        except Exception:
            pass


def _restore_critical_json_from_durable() -> None:
    for name in _DURABLE_JSON_NAMES:
        _restore_json_from_durable(name)


def autocorrect_storage_from_durable() -> dict:
    """Boot/runtime autocorrect after bad power: USB hollow JSON <- durable.

    Steps:
      1. Restore/merge every durable-tracked JSON name
      2. Restore report PDF/txt blobs from durable/reports
      3. Reconcile member biometric template ids against the sensor
    Returns a small status dict for logs/tests. Never invents users or reports.
    """
    before = {}
    after = {}
    if _storage_dir is not None:
        for name in _DURABLE_JSON_NAMES:
            usb = _json_usable(pathlib.Path(_storage_dir) / name)
            before[name] = (
                len(usb) if isinstance(usb, list)
                else (len((usb or {}).get("groups") or []) if isinstance(usb, dict) and name == "userGroups.json"
                      else ("dict" if isinstance(usb, dict) else type(usb).__name__))
            )
    _restore_critical_json_from_durable()
    try:
        restore_report_files()
    except Exception:
        pass
    try:
        reconcile_member_biometrics_with_sensor()
    except Exception:
        pass
    if _storage_dir is not None:
        for name in _DURABLE_JSON_NAMES:
            usb = _json_usable(pathlib.Path(_storage_dir) / name)
            after[name] = (
                len(usb) if isinstance(usb, list)
                else (len((usb or {}).get("groups") or []) if isinstance(usb, dict) and name == "userGroups.json"
                      else ("dict" if isinstance(usb, dict) else type(usb).__name__))
            )
    return {"before": before, "after": after}


def _copy_file_durable(src: pathlib.Path, dest: pathlib.Path) -> bool:
    """Copy a file and fsync it. Returns True only when the sizes match."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    try:
        with open(src, "rb") as infile, open(tmp, "wb") as outfile:
            while True:
                chunk = infile.read(1024 * 1024)
                if not chunk:
                    break
                outfile.write(chunk)
            outfile.flush()
            os.fsync(outfile.fileno())
        os.replace(str(tmp), str(dest))
        _fsync_dir(dest.parent)
        return dest.exists() and dest.stat().st_size == src.stat().st_size
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        return False


def preserve_report_file(path: pathlib.Path) -> None:
    """Keep a report PDF or text file on the SD card as well as on the stick."""
    src = pathlib.Path(path)
    try:
        if not src.is_file() or src.stat().st_size <= 0:
            return
    except OSError:
        return
    _copy_file_durable(src, _DURABLE_DIR / "reports" / src.name)


def restore_report_files() -> None:
    """Copy SD-card report files onto the stick when the stick file is missing or 0 bytes."""
    src_dir = _DURABLE_DIR / "reports"
    if _reports_dir is None or not src_dir.is_dir():
        return
    dest_dir = pathlib.Path(_reports_dir)
    if not _dir_writable(dest_dir):
        return
    for item in src_dir.iterdir():
        if not item.is_file() or item.name.endswith(".tmp"):
            continue
        try:
            if item.stat().st_size <= 0:
                continue
        except OSError:
            continue
        dest = dest_dir / item.name
        try:
            dest_size = dest.stat().st_size if dest.exists() else 0
        except OSError:
            dest_size = 0
        if dest_size == item.stat().st_size and dest_size > 0:
            continue
        _copy_file_durable(item, dest)


def _save_durable_members(data) -> None:
    """Copy members.json onto the SD card (ext4), where power loss cannot zero the file."""
    if not isinstance(data, list):
        return
    _save_durable_json("members.json", data)


def _restore_members_from_durable() -> None:
    """If the stick copy is empty or corrupt, put the SD-card copy back."""
    _restore_json_from_durable("members.json")


def reconcile_member_biometrics_with_sensor() -> dict:
    """Keep fingerprintTemplateId links honest after power-cut restore.

    - If the sensor still has the member's template id, keep the link (re-enable).
    - If members.json claims a template that is gone from the sensor, clear the
      claim so login does not say "linked" to a missing slot (forces re-enroll).
    - Never invents template ids or users. Never wipes the sensor when members
      are empty (that path is handled elsewhere).
    """
    members = _load_members_list()
    if not isinstance(members, list) or not members:
        return {"checked": 0, "cleared": 0, "kept": 0}
    sensor_ids = None
    try:
        import biometric_service  # local module

        if hasattr(biometric_service, "list_template_ids"):
            sensor_ids = set(int(x) for x in (biometric_service.list_template_ids() or []) if int(x) > 0)
    except Exception:
        sensor_ids = None
    if sensor_ids is None:
        return {"checked": 0, "cleared": 0, "kept": 0, "sensor": "unavailable"}

    cleared = 0
    kept = 0
    changed = False
    for member in members:
        if not isinstance(member, dict):
            continue
        raw = member.get("fingerprintTemplateId")
        if raw in (None, "", 0, "0"):
            continue
        try:
            tid = int(raw)
        except (TypeError, ValueError):
            member["fingerprintTemplateId"] = None
            member["biometricEnrollmentStatus"] = "not_enrolled"
            member["biometricEnabled"] = False
            cleared += 1
            changed = True
            continue
        if tid in sensor_ids:
            # Ensure enrolled flags stay consistent with a live sensor slot.
            if str(member.get("biometricEnrollmentStatus") or "").lower() != "enrolled":
                member["biometricEnrollmentStatus"] = "enrolled"
                member["biometricEnabled"] = True
                changed = True
            kept += 1
            continue
        # Stale claim: template missing on sensor after power loss / remap.
        member["fingerprintTemplateId"] = None
        member["biometricEnrollmentStatus"] = "not_enrolled"
        member["biometricEnabled"] = False
        cleared += 1
        changed = True
    if changed:
        try:
            _save_json_file(_get_storage_path("members.json"), members)
        except Exception:
            pass
    return {"checked": kept + cleared, "cleared": cleared, "kept": kept, "sensorIds": sorted(sensor_ids)}


def _load_members_list() -> List:
    """Load members, repairing a power-cut 0-byte/[]/partial file from durable."""
    _restore_members_from_durable()
    path = _get_storage_path("members.json")
    data = _json_usable(path)
    if not isinstance(data, list):
        data = []
    mirror = _json_usable(_DURABLE_DIR / "members.json")
    if isinstance(mirror, list) and len(mirror) > 0:
        if len(data) == 0 or _usb_list_missing_durable_ids(data, mirror):
            data = _merge_records_by_id(data, mirror) if data else list(mirror)
            try:
                if _dir_writable(path.parent):
                    _atomic_write_json(path, data)
                    _save_durable_json("members.json", data)
            except OSError:
                pass
    return data if isinstance(data, list) else []


def _save_json_file(filepath: pathlib.Path, data, allow_empty: bool = False):
    """Atomic JSON write with fsync (required on USB for mid-test power-cut recovery).

    Durability is the same as the power-cut checkpoint work (commit ff2dd5e):
    write+fsync a temp file in the *same* directory, ``os.replace`` onto the
    target (atomic on ext4), then fsync the directory.

    Unique temp names + a per-path lock prevent Flask worker threads from
    sharing ``file.json.tmp`` (ENOENT on replace) and from clobbering
    in-flight ``test_run.json`` / ``recipes.json`` / ``reports.json`` writes.

    members.json is also written to /var/lib/kiosk/durable first, because a
    VFAT rename does not survive a hard power cut and comes back as a 0-byte file.
    """
    filepath = pathlib.Path(filepath)
    # Refuse power-cut-style empty wipes of CFR stores.
    # Factory reset must pass allow_empty=True (hardness/friability parity).
    if (not allow_empty) and filepath.name in ("members.json", "reports.json", "userGroups.json", "recipes.json", "disabled_recipes.json"):
        existing = _json_usable(filepath)
        hollow_new = (
            (isinstance(data, list) and len(data) == 0)
            or (filepath.name == "userGroups.json" and isinstance(data, dict) and not _payload_has_substance(filepath.name, data))
        )
        if hollow_new and _payload_has_substance(filepath.name, existing):
            raise ValueError("Refusing to erase {} (durable autocorrect guard)".format(filepath.name))
    if filepath.name in _DURABLE_JSON_NAMES and filepath.parent != _DURABLE_DIR:

        # SD card first. A hard cut cannot zero an ext4 file the way it zeroes VFAT.
        _save_durable_json(filepath.name, data)
        if not _dir_writable(filepath.parent):
            _mark_usb_pending(filepath.name)
            return
        try:
            _atomic_write_json(filepath, data)
        except OSError:
            _mark_usb_pending(filepath.name)
            return
        if not _usb_matches(filepath, data):
            _mark_usb_pending(filepath.name)
            return
        _clear_usb_pending(filepath.name)
        return
    _atomic_write_json(filepath, data)


# =================== RECIPE OPERATIONS ==========================


def list_recipes(filter_type=None):
    """List all recipes, optionally filtered by type."""
    recipes_path = _get_storage_path("recipes.json")
    recipes = _load_json_file(recipes_path, default=[])
    if not isinstance(recipes, list):
        recipes = []
    if filter_type:
        recipes = [r for r in recipes if r.get("type") == filter_type]
    return recipes


def get_recipe(recipe_id: int):
    """Get recipe by ID."""
    want = _norm_recipe_id(recipe_id)
    if want is None:
        return None
    recipes = list_recipes()
    for recipe in recipes:
        if _norm_recipe_id(recipe.get("id")) == want:
            return recipe
    return None


def _norm_recipe_id(recipe_id) -> Optional[int]:
    if recipe_id is None:
        return None
    try:
        n = int(recipe_id)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _all_known_recipe_ids() -> set:
    """Active + disabled recipe ids (prevents reuse collisions that block enable)."""
    ids = set()
    for r in list_recipes() or []:
        rid = _norm_recipe_id((r or {}).get("id"))
        if rid is not None:
            ids.add(rid)
    for r in list_disabled_recipes() or []:
        rid = _norm_recipe_id((r or {}).get("id"))
        if rid is not None:
            ids.add(rid)
    return ids


def _allocate_recipe_id(preferred: Optional[int] = None) -> int:
    """Pick a free recipe id. Prefer `preferred` when unused; else max(known)+1."""
    used = _all_known_recipe_ids()
    pref = _norm_recipe_id(preferred)
    if pref is not None and pref not in used:
        return pref
    max_id = max(used) if used else 0
    return int(max_id) + 1


def save_recipe(recipe_data: Dict[str, Any]) -> int:
    """Save recipe (create or update). Enforces maxRecipes from factory settings."""
    with _recipes_mutate_lock:
        recipes_path = _get_storage_path("recipes.json")
        recipes = list_recipes()
        recipe_id = _norm_recipe_id(recipe_data.get("id"))
        if recipe_id is not None:
            recipe_data["id"] = recipe_id
        is_update = recipe_id is not None and any(
            _norm_recipe_id(r.get("id")) == recipe_id for r in recipes
        )

        if not is_update:
            fs = get_factory_settings()
            max_recipes = int(fs.get("maxRecipes") or 150)
            if len(recipes) >= max_recipes:
                raise ValueError("Your limit for recipes reached. Contact support for upgrade.")

        if recipe_id is not None and is_update:
            for i, r in enumerate(recipes):
                if _norm_recipe_id(r.get("id")) == recipe_id:
                    recipes[i] = recipe_data
                    _save_json_file(recipes_path, recipes)
                    return recipe_id
            raise ValueError("Recipe not found")

        # Create: never reuse an id that is still reserved by a disabled archive
        if recipe_id and not is_update:
            if recipe_id in _all_known_recipe_ids() and not any(
                _norm_recipe_id(r.get("id")) == recipe_id for r in recipes
            ):
                # preferred id is only in disabled archive — allocate a new one
                recipe_id = _allocate_recipe_id(None)
                recipe_data["id"] = recipe_id
            recipe_data["id"] = recipe_id
            recipes.append(recipe_data)
        else:
            recipe_id = _allocate_recipe_id(None)
            recipe_data["id"] = recipe_id
            recipes.append(recipe_data)

        _save_json_file(recipes_path, recipes)
        return recipe_id


def delete_recipe(recipe_id: int) -> bool:
    """Delete recipe by ID."""
    with _recipes_mutate_lock:
        recipes_path = _get_storage_path("recipes.json")
        recipes = list_recipes()
        original_len = len(recipes)
        want = _norm_recipe_id(recipe_id)
        recipes = [r for r in recipes if _norm_recipe_id(r.get("id")) != want]
        if len(recipes) < original_len:
            _save_json_file(recipes_path, recipes)
            return True
        return False


def list_disabled_recipes() -> list:
    """List archived disabled recipes (newest first)."""
    path = _get_storage_path("disabled_recipes.json")
    rows = _load_json_file(path, default=[])
    if not isinstance(rows, list):
        rows = []

    def sort_key(r):
        ts = r.get("disabledAt") or r.get("recipeDisabledAt") or r.get("createdAt") or ""
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt.timestamp()
        except Exception:
            return float("-inf")

    rows.sort(key=sort_key, reverse=True)
    return rows


def archive_disabled_recipe(
    recipe_data: Dict[str, Any],
    *,
    disabled_by: str = "",
    disabled_by_username: str = "",
    disable_approved_by: str = "",
    disable_approved_by_username: str = "",
    disable_approval_remarks: str = "",
) -> bool:
    """Remove recipe from active list and store in disabled archive."""
    recipe_id = _norm_recipe_id((recipe_data or {}).get("id"))
    if recipe_id is None:
        return False
    if not delete_recipe(recipe_id):
        return False
    entry = dict(recipe_data)
    entry["id"] = recipe_id
    entry["disabledAt"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    entry["disabledBy"] = disabled_by or "--"
    entry["disabledByUsername"] = disabled_by_username or "--"
    entry["disableApprovedBy"] = disable_approved_by or "--"
    entry["disableApprovedByUsername"] = disable_approved_by_username or "--"
    entry["disableApprovalRemarks"] = (disable_approval_remarks or "").strip()
    path = _get_storage_path("disabled_recipes.json")
    disabled = list_disabled_recipes()
    disabled = [d for d in disabled if _norm_recipe_id(d.get("id")) != recipe_id]
    disabled.append(entry)
    _save_json_file(path, disabled)
    return True


def get_disabled_recipe(recipe_id: int) -> Optional[Dict[str, Any]]:
    """Return one archived disabled recipe by id."""
    want = _norm_recipe_id(recipe_id)
    if want is None:
        return None
    for row in list_disabled_recipes():
        if _norm_recipe_id((row or {}).get("id")) == want:
            return dict(row)
    return None


def enable_disabled_recipe(
    recipe_id: int,
    *,
    enabled_by: str = "",
    enabled_by_username: str = "",
    enable_approved_by: str = "",
    enable_approved_by_username: str = "",
    enable_approval_remarks: str = "",
) -> Optional[Dict[str, Any]]:
    """Restore an archived disabled recipe into the active recipes list."""
    want = _norm_recipe_id(recipe_id)
    if want is None:
        return None
    archived = get_disabled_recipe(want)
    if not archived:
        return None

    # Free the archived id first so save_recipe won't treat it as still reserved.
    path = _get_storage_path("disabled_recipes.json")
    remaining = [d for d in list_disabled_recipes() if _norm_recipe_id((d or {}).get("id")) != want]
    _save_json_file(path, remaining)

    restored = dict(archived)
    # Legacy bug: new recipes reused ids still held by disabled archives.
    # If an active recipe already owns this id, assign a fresh one.
    if get_recipe(want):
        new_id = _allocate_recipe_id(None)
        restored["id"] = new_id
        restored["previousId"] = want
    else:
        restored["id"] = want
    restored["status"] = "active"
    for key in (
        "disabledAt",
        "disabledBy",
        "disabledByUsername",
        "disableApprovedBy",
        "disableApprovedByUsername",
        "disableApprovalRemarks",
    ):
        restored.pop(key, None)
    restored["enabledAt"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    restored["enabledBy"] = enabled_by or "--"
    restored["enabledByUsername"] = enabled_by_username or "--"
    restored["enableApprovedBy"] = enable_approved_by or "--"
    restored["enableApprovedByUsername"] = enable_approved_by_username or "--"
    restored["enableApprovalRemarks"] = (enable_approval_remarks or "").strip()

    save_recipe(restored)
    return restored


# =================== REPORT OPERATIONS ==========================


def _load_reports_raw():
    """Load every stored report (including pending approval drafts).

    After a bad power cut VFAT may leave reports.json as [] or a truncated
    list. Autocorrect merges durable ids back before returning.
    """
    _restore_json_from_durable("reports.json")
    reports_path = _get_storage_path("reports.json")
    reports = _load_json_file(reports_path, default=[])
    if not isinstance(reports, list):
        reports = []
    mirror = _json_usable(_DURABLE_DIR / "reports.json")
    if isinstance(mirror, list) and len(mirror) > 0:
        if len(reports) == 0 or _usb_list_missing_durable_ids(reports, mirror):
            reports = _merge_records_by_id(reports, mirror) if reports else list(mirror)
            try:
                if _dir_writable(reports_path.parent):
                    _atomic_write_json(reports_path, reports)
                    _save_durable_json("reports.json", reports)
            except OSError:
                pass
    return reports if isinstance(reports, list) else []


def report_visible_in_list(report: Dict[str, Any]) -> bool:
    """Approved and finalized-aborted reports appear in the reports list.

    Pending drafts (including human-aborted awaiting Pass/Fail approval) stay
    hidden until approved. Power interruption finals are System-approved and listed.
    """
    if not isinstance(report, dict):
        return False
    st = report.get("reportApprovalStatus")
    if st is None:
        return True
    norm = str(st).strip().lower()
    if norm in ("approved", "aborted"):
        return True
    return False


def _report_content_is_aborted(report: Dict[str, Any]) -> bool:
    """True when the report body is an abort (independent of approval status)."""
    if not isinstance(report, dict):
        return False
    if report.get("aborted") is True:
        return True
    st = str(report.get("status") or "").strip().lower()
    if st in ("aborted", "test aborted"):
        return True
    td = report.get("testData") if isinstance(report.get("testData"), dict) else {}
    if str((td or {}).get("status") or "").strip().lower() == "aborted":
        return True
    cause = str(report.get("abortCause") or (td or {}).get("abortCause") or "").strip().lower()
    if cause in ("operator", "user", "power_interruption", "power_loss", "power"):
        return True
    return False


def list_reports(filter_type="all", include_pending=False):
    """List reports, optionally filtered by type. Pending hidden unless unapproved/include_pending."""
    reports = _load_reports_raw()
    if filter_type == "unapproved":
        include_pending = True
    if not include_pending:
        reports = [r for r in reports if report_visible_in_list(r)]
    if filter_type == "unapproved":
        def _pending_approval_report(r):
            if not isinstance(r, dict):
                return False
            st = str(r.get("reportApprovalStatus") or "").strip().lower()
            rt = str(r.get("type") or "").strip().lower()
            return st == "pending" and rt in ("test", "validation", "calibration")

        reports = [r for r in reports if _pending_approval_report(r)]
    elif filter_type and filter_type != "all":
        want = str(filter_type).strip().lower()
        reports = [r for r in reports if str(r.get("type") or "").strip().lower() == want]

    def sort_key(r):
        ts = r.get("createdAt") or r.get("completedAt") or ""
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt.timestamp()
        except Exception:
            return float("-inf")

    reports.sort(key=sort_key, reverse=True)
    return reports


def get_report(report_id: int):
    """Get report by ID."""
    for report in _load_reports_raw():
        if report.get("id") == report_id:
            return report
    return None


def save_report(report_data: Dict[str, Any]) -> int:
    """Save report (create or update)."""
    reports_path = _get_storage_path("reports.json")
    reports = _load_reports_raw()
    report_id = report_data.get("id")
    if not report_id:
        max_id = max([r.get("id", 0) for r in reports], default=0)
        report_id = max_id + 1
        report_data["id"] = report_id
    if not report_data.get("createdAt"):
        report_data["createdAt"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    found = False
    for i, r in enumerate(reports):
        if r.get("id") == report_id:
            reports[i] = report_data
            found = True
            break
    if not found:
        reports.append(report_data)
    _save_json_file(reports_path, reports)
    return report_id


def delete_report(report_id: int) -> bool:
    """Delete report by ID."""
    reports_path = _get_storage_path("reports.json")
    reports = _load_reports_raw()
    original_len = len(reports)
    reports = [r for r in reports if r.get("id") != report_id]
    if len(reports) < original_len:
        _save_json_file(reports_path, reports)
        return True
    return False


# =================== MEMBER OPERATIONS ==========================


def list_members():
    """List all members. Excludes hidden factory user. Normalizes status/failedAttempts."""
    members = _load_members_list()

    normalized: List[Dict[str, Any]] = []
    for m in members:
        if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
            continue
        status = str(m.get("status") or "active").strip().lower()
        if status not in ("active", "locked", "disabled"):
            status = "active"
        m["status"] = status
        try:
            fa = int(m.get("failedAttempts") or 0)
        except (TypeError, ValueError):
            fa = 0
        if fa < 0:
            fa = 0
        m["failedAttempts"] = fa
        _normalize_member_biometric_fields(m)
        _normalize_member_feature_overrides(m)
        _normalize_member_password_fields(m)
        normalized.append(m)
    return normalized


def get_member(member_id: int):
    """Get member by ID."""
    members = list_members()
    for member in members:
        if member.get("id") == member_id:
            return member
    return None


def count_active_qa_members() -> int:
    """Count members with role QA and status active (not locked/disabled)."""
    members = list_members()
    n = 0
    for m in members:
        if str(m.get("role", "")).strip().lower() != "qa":
            continue
        if str(m.get("status", "active")).strip().lower() == "active":
            n += 1
    return n


def count_active_supervisor_members() -> int:
    """Count members with role Supervisor (Reviewer) and status active."""
    members = list_members()
    n = 0
    for m in members:
        if str(m.get("role", "")).strip().lower() != "supervisor":
            continue
        if str(m.get("status", "active")).strip().lower() == "active":
            n += 1
    return n


def _check_member_limits(members: List[Dict], member_data: Dict[str, Any], existing_member: Optional[Dict] = None):
    """Check factory limits for users, admins, supervisors/reviewers, and QA. Raise ValueError if exceeded."""
    fs = get_factory_settings()
    max_users = int(fs.get("maxUsers") or 10)
    max_admins = int(fs.get("maxAdmins") or 2)
    max_supervisors = int(fs.get("maxSupervisors") or 3)
    max_qa = int(fs.get("maxQa") or 3)

    def count_role(ms: List, r: str) -> int:
        return sum(1 for m in ms if str(m.get("role", "")).strip().lower() == r)

    new_role = str(member_data.get("role", "User")).strip().lower()
    users = count_role(members, "user")
    admins = count_role(members, "admin")
    supervisors = count_role(members, "supervisor")
    qa = count_role(members, "qa")

    if existing_member:
        old_role = str(existing_member.get("role", "")).strip().lower()
        if old_role == "user":
            users -= 1
        elif old_role == "admin":
            admins -= 1
        elif old_role == "supervisor":
            supervisors -= 1
        elif old_role == "qa":
            qa -= 1

    if new_role == "user":
        users += 1
    elif new_role == "admin":
        admins += 1
    elif new_role == "supervisor":
        supervisors += 1
    elif new_role == "qa":
        qa += 1

    if users > max_users:
        raise ValueError("Your limit for users reached. Contact support for upgrade.")
    if admins > max_admins:
        raise ValueError("Your limit for admins reached. Contact support for upgrade.")
    if supervisors > max_supervisors:
        raise ValueError("Your limit for reviewers reached. Contact support for upgrade.")
    if qa > max_qa:
        raise ValueError("Your limit for QA profiles reached. Contact support for upgrade.")


def _member_username_key(member: Dict[str, Any]) -> str:
    return str(member.get("username", "")).strip().lower()


def _to_bool(v, default=True):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        t = v.strip().lower()
        if t in ("false", "0", "off", "no", "disabled"):
            return False
        if t in ("true", "1", "on", "yes", "enabled"):
            return True
    return bool(default)


def _normalize_member_biometric_fields(member: Dict[str, Any]) -> None:
    member["biometricEnabled"] = _to_bool(member.get("biometricEnabled", True), default=True)
    t = member.get("fingerprintTemplateId")
    if t is None or t == "":
        member["fingerprintTemplateId"] = None
    else:
        try:
            member["fingerprintTemplateId"] = int(t)
        except (TypeError, ValueError):
            member["fingerprintTemplateId"] = None
    if "biometricEnrolledAt" not in member:
        member["biometricEnrolledAt"] = None
    if "biometricEnrollmentStatus" not in member:
        member["biometricEnrollmentStatus"] = "not_enrolled"


def _normalize_member_feature_overrides(member: Dict[str, Any]) -> None:
    rbac_service.migrate_member_permissions_v1_to_v2(member)
    member["permissionsVersion"] = int(member.get("permissionsVersion") or PERMISSIONS_VERSION)
    raw = member.get("featureOverrides")
    if not isinstance(raw, dict):
        raw = {}
    allow_in = raw.get("allow")
    deny_in = raw.get("deny")
    allow = []
    deny = []
    if isinstance(allow_in, list):
        for item in allow_in:
            key = str(item or "").strip()
            if key and key in FEATURE_CATALOG_KEYS and key not in allow:
                allow.append(key)
    if isinstance(deny_in, list):
        for item in deny_in:
            key = str(item or "").strip()
            if key and key in FEATURE_CATALOG_KEYS and key not in deny:
                deny.append(key)
    # deny wins in allow/deny conflict
    allow = [k for k in allow if k not in deny]
    member["featureOverrides"] = {
        "allow": sorted(allow),
        "deny": sorted(deny),
    }


def _normalize_member_password_fields(member: Dict[str, Any]) -> None:
    """Normalize member password metadata used for expiry policy and mandatory first-change migration."""
    created_at = str(member.get("createdAt") or "").strip()
    if not created_at:
        created_at = datetime.utcnow().isoformat() + "Z"
        member["createdAt"] = created_at
    plc = str(member.get("passwordLastChangedAt") or "").strip()
    if not plc:
        member["passwordLastChangedAt"] = created_at

    # Legacy: members without mustChangePassword must reset on next login.
    if "mustChangePassword" not in member:
        member["mustChangePassword"] = True
    pwd0 = str(member.get("password") or "")
    if bool(member.get("mustChangePassword")) and pwd0:
        if not member.get("creationPasswordSalt") or not member.get("creationPasswordHash"):
            _set_creation_password_commitment(member, pwd0)


def _parse_isoish_datetime(value: Any) -> Optional[datetime]:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        # Normalize to naive datetime for safe comparisons with local-naive policy dates.
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _parse_installation_date(value: Any) -> Optional[datetime]:
    """Parse installation date from yyyy-mm-dd or dd-mm-yyyy."""
    s = str(value or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            continue
    return None


def get_password_policy_for_members() -> Dict[str, Any]:
    """Return password-reset period from factory settings (enabled when periodDays >= 1)."""
    fs = get_factory_settings()
    try:
        period_days = int(fs.get("passwordResetPeriodDays"))
    except (TypeError, ValueError):
        period_days = 0
    if period_days < 1:
        period_days = 0
    # Installation date is optional metadata only; cycles are per profile (createdAt).
    install_dt = _parse_installation_date(fs.get("installationDate"))
    return {
        "enabled": period_days > 0,
        "installationDate": install_dt,
        "periodDays": period_days,
    }


def _compute_password_cycle_state(
    anchor: datetime,
    period_days: int,
    plc_dt: datetime,
    now_dt: datetime,
) -> Dict[str, Any]:
    """
    Rolling password-expiry cycles anchored to the member profile creation date.

    First enforcement boundary: createdAt + periodDays + 1 day
    (e.g. created 01-03 with 30 days => enforce from 01-04).
    Later boundaries: every periodDays after that first boundary.
    Expired when passwordLastChangedAt is before the current cycle start.
    """
    if period_days < 1:
        return {"expired": False, "reason": "invalid-policy"}
    if now_dt.tzinfo is not None:
        now_dt = now_dt.replace(tzinfo=None)
    if plc_dt.tzinfo is not None:
        plc_dt = plc_dt.replace(tzinfo=None)
    if anchor.tzinfo is not None:
        anchor = anchor.replace(tzinfo=None)
    # Compare on calendar dates so time-of-day on password change does not skip a cycle.
    anchor_day = datetime(anchor.year, anchor.month, anchor.day)
    now_day = datetime(now_dt.year, now_dt.month, now_dt.day)
    plc_day = datetime(plc_dt.year, plc_dt.month, plc_dt.day)

    if now_day < anchor_day:
        first = anchor_day + timedelta(days=period_days + 1)
        return {
            "expired": False,
            "reason": "before-anchor",
            "expiresOn": first.strftime("%Y-%m-%d"),
            "cycleStart": first.strftime("%Y-%m-%dT%H:%M:%S"),
            "nextCycleStart": first.strftime("%Y-%m-%dT%H:%M:%S"),
            "passwordLastChangedAt": plc_day.strftime("%Y-%m-%dT%H:%M:%S"),
            "periodDays": period_days,
            "cycleIndex": 0,
            "anchor": anchor_day.strftime("%Y-%m-%d"),
        }

    first_boundary = anchor_day + timedelta(days=period_days + 1)
    if now_day < first_boundary:
        return {
            "expired": False,
            "reason": "before-first-cycle",
            "expiresOn": first_boundary.strftime("%Y-%m-%d"),
            "cycleStart": first_boundary.strftime("%Y-%m-%dT%H:%M:%S"),
            "nextCycleStart": first_boundary.strftime("%Y-%m-%dT%H:%M:%S"),
            "passwordLastChangedAt": plc_day.strftime("%Y-%m-%dT%H:%M:%S"),
            "periodDays": period_days,
            "cycleIndex": 0,
            "anchor": anchor_day.strftime("%Y-%m-%d"),
        }

    days_past = (now_day - first_boundary).days
    cycle_index = days_past // period_days  # 0 = first enforceable cycle
    cycle_start = first_boundary + timedelta(days=cycle_index * period_days)
    next_cycle = cycle_start + timedelta(days=period_days)
    expired = plc_day < cycle_start
    return {
        "expired": bool(expired),
        "reason": "expired" if expired else "ok",
        "expiresOn": (cycle_start if expired else next_cycle).strftime("%Y-%m-%d"),
        "cycleStart": cycle_start.strftime("%Y-%m-%dT%H:%M:%S"),
        "nextCycleStart": next_cycle.strftime("%Y-%m-%dT%H:%M:%S"),
        "passwordLastChangedAt": plc_day.strftime("%Y-%m-%dT%H:%M:%S"),
        "periodDays": period_days,
        "cycleIndex": int(cycle_index) + 1,
        "anchor": anchor_day.strftime("%Y-%m-%d"),
    }


def get_member_password_expiry_state(member: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Compute password expiry for a non-factory member.
    Cycles are anchored to that member's profile createdAt (not instrument installation date).
    """
    policy = get_password_policy_for_members()
    if not policy.get("enabled"):
        return {"expired": False, "reason": "policy-disabled"}
    period_days = int(policy.get("periodDays") or 0)
    if period_days < 1:
        return {"expired": False, "reason": "invalid-policy"}
    now_dt = now or datetime.now()
    anchor = _parse_isoish_datetime(member.get("createdAt"))
    if not anchor:
        # Fall back so legacy profiles without createdAt still enforce from last change
        anchor = _parse_isoish_datetime(member.get("passwordLastChangedAt")) or datetime.min
    plc_dt = _parse_isoish_datetime(member.get("passwordLastChangedAt")) or _parse_isoish_datetime(
        member.get("createdAt")
    )
    if not plc_dt:
        plc_dt = datetime.min
    state = _compute_password_cycle_state(anchor, period_days, plc_dt, now_dt)
    state["anchorSource"] = "createdAt"
    return state


def save_member(member_data: Dict[str, Any], acting_user_id: Optional[Any] = None) -> int:
    """Save member (create or update). Cannot create or modify factory user.

    acting_user_id: session member id when updating own profile (self password change clears mandatory reset).
    """
    username = str(member_data.get("username", "")).strip().upper()
    if username == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be created or modified.")
    members_path = _get_storage_path("members.json")
    members = _load_members_list()
    key_new = _member_username_key(member_data)
    if not key_new:
        raise ValueError("User ID is required.")
    member_id = member_data.get("id")
    existing = next((m for m in members if m.get("id") == member_id), None) if member_id else None
    if existing:
        for m in members:
            if m.get("id") != member_id and _member_username_key(m) == key_new:
                raise ValueError("Another member already uses this User ID.")
        _check_member_limits(members, member_data, existing_member=existing)
        # Preserve existing status/failedAttempts unless explicitly provided
        if "status" not in member_data:
            member_data["status"] = existing.get("status", "active")
        if "failedAttempts" not in member_data:
            member_data["failedAttempts"] = existing.get("failedAttempts", 0)
        if "biometricEnabled" not in member_data:
            member_data["biometricEnabled"] = existing.get("biometricEnabled", True)
        if "fingerprintTemplateId" not in member_data:
            member_data["fingerprintTemplateId"] = existing.get("fingerprintTemplateId")
        if "biometricEnrolledAt" not in member_data:
            member_data["biometricEnrolledAt"] = existing.get("biometricEnrolledAt")
        if "biometricEnrollmentStatus" not in member_data:
            member_data["biometricEnrollmentStatus"] = existing.get("biometricEnrollmentStatus", "not_enrolled")
        if "permissionsVersion" not in member_data:
            member_data["permissionsVersion"] = existing.get("permissionsVersion", PERMISSIONS_VERSION)
        if "featureOverrides" not in member_data:
            member_data["featureOverrides"] = existing.get("featureOverrides", {"allow": [], "deny": []})
        if "password" not in member_data:
            member_data["password"] = existing.get("password", "")
        old_pwd = str(existing.get("password", ""))
        new_pwd = str(member_data.get("password", ""))
        try:
            actor_int = int(acting_user_id) if acting_user_id is not None else None
        except (TypeError, ValueError):
            actor_int = None
        mid = int(member_id)
        if new_pwd != old_pwd and new_pwd:
            if actor_int is not None and actor_int == mid:
                member_data["mustChangePassword"] = False
                _clear_creation_password_commitment(member_data)
            else:
                member_data["mustChangePassword"] = True
                _set_creation_password_commitment(member_data, new_pwd)
        else:
            for k in ("mustChangePassword", "creationPasswordSalt", "creationPasswordHash"):
                if k not in member_data and k in existing:
                    member_data[k] = existing[k]
        if "passwordLastChangedAt" not in member_data:
            if new_pwd != old_pwd:
                member_data["passwordLastChangedAt"] = datetime.utcnow().isoformat() + "Z"
            else:
                member_data["passwordLastChangedAt"] = existing.get("passwordLastChangedAt") or existing.get("createdAt") or datetime.utcnow().isoformat() + "Z"
        if "createdAt" not in member_data:
            member_data["createdAt"] = existing.get("createdAt") or datetime.utcnow().isoformat() + "Z"
        _normalize_member_biometric_fields(member_data)
        _normalize_member_feature_overrides(member_data)
        _normalize_member_password_fields(member_data)
        for i, m in enumerate(members):
            if m.get("id") == member_id:
                members[i] = member_data
                break
        _save_json_file(members_path, members)
        return member_id

    for m in members:
        if _member_username_key(m) == key_new:
            raise ValueError("Another member already uses this User ID.")
    _check_member_limits(members, member_data)
    max_id = max([m.get("id", 0) for m in members], default=0)
    member_id = max_id + 1
    member_data["id"] = member_id
    # Defaults for new member
    status = str(member_data.get("status") or "active").strip().lower()
    if status not in ("active", "locked", "disabled"):
        status = "active"
    member_data["status"] = status
    try:
        fa = int(member_data.get("failedAttempts") or 0)
    except (TypeError, ValueError):
        fa = 0
    if fa < 0:
        fa = 0
    member_data["failedAttempts"] = fa
    if "createdAt" not in member_data:
        member_data["createdAt"] = datetime.utcnow().isoformat() + "Z"
    if "passwordLastChangedAt" not in member_data:
        member_data["passwordLastChangedAt"] = member_data.get("createdAt")
    member_data["mustChangePassword"] = True
    _set_creation_password_commitment(member_data, str(member_data.get("password") or ""))
    _normalize_member_biometric_fields(member_data)
    _normalize_member_feature_overrides(member_data)
    _normalize_member_password_fields(member_data)
    members.append(member_data)
    _save_json_file(members_path, members)
    return member_id


def delete_member(member_id: int) -> bool:
    """Delete member by ID. Cannot delete factory user."""
    members_path = _get_storage_path("members.json")
    members = _load_members_list()
    member_to_delete = next((m for m in members if m.get("id") == member_id), None)
    if member_to_delete and str(member_to_delete.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be deleted.")
    original_len = len(members)
    members = [m for m in members if m.get("id") != member_id]
    if len(members) < original_len:
        _save_json_file(members_path, members)
        return True
    return False


def clear_member_biometric(member_id: int) -> Dict[str, Any]:
    """Clear biometric template linkage and enrollment metadata for a member."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    m["fingerprintTemplateId"] = None
    m["biometricEnrollmentStatus"] = "not_enrolled"
    m["biometricEnrolledAt"] = None
    _save_member_record(m)
    return m


def authenticate_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    """Authenticate user by username and password. Hardcoded factory user always valid."""
    username_clean = (username or "").strip()
    pwd_raw = password if isinstance(password, str) else str(password or "")
    if username_clean.upper() == FACTORY_USERNAME.upper() and pwd_raw == FACTORY_PASSWORD:
        return dict(FACTORY_USER)
    members = list_members()
    username_lower = username_clean.lower()
    for member in members:
        member_username = str(member.get("username", "")).strip().lower()
        member_password = str(member.get("password", ""))
        if member_username == username_lower and member_password == pwd_raw:
            user = dict(member)
            user.pop("password", None)
            user.pop("creationPasswordSalt", None)
            user.pop("creationPasswordHash", None)
            return user
    return None


def get_member_by_username(username: str) -> Optional[Dict[str, Any]]:
    """Lookup member by username (case-insensitive, excluding factory user)."""
    username_clean = (username or "").strip()
    if not username_clean:
        return None
    if username_clean.upper() == FACTORY_USERNAME.upper():
        return None
    username_lower = username_clean.lower()
    members = _load_members_list()
    for m in members:
        u = str(m.get("username", "")).strip().lower()
        if u == username_lower:
            _normalize_member_biometric_fields(m)
            _normalize_member_feature_overrides(m)
            _normalize_member_password_fields(m)
            return m
    return None


def has_non_empty_feature_overrides(member_data: Dict[str, Any]) -> bool:
    """True when payload attempts to persist allow/deny feature overrides."""
    if not isinstance(member_data, dict):
        return False
    raw = member_data.get("featureOverrides")
    if not isinstance(raw, dict):
        return False
    allow = raw.get("allow")
    deny = raw.get("deny")
    return bool((isinstance(allow, list) and len(allow) > 0) or (isinstance(deny, list) and len(deny) > 0))


def get_member_by_fingerprint_template(template_id: int) -> Optional[Dict[str, Any]]:
    """Lookup member by fingerprint template id."""
    try:
        tid = int(template_id)
    except (TypeError, ValueError):
        return None
    members = list_members()
    for m in members:
        t = m.get("fingerprintTemplateId")
        if t is None:
            continue
        try:
            if int(t) == tid:
                return m
        except (TypeError, ValueError):
            continue
    return None


def get_next_fingerprint_template_id(max_templates: int = 1000) -> int:
    """Find next available template id in [1, max_templates]."""
    used = set()
    for m in list_members():
        t = m.get("fingerprintTemplateId")
        if t is None:
            continue
        try:
            tid = int(t)
            if 1 <= tid <= max_templates:
                used.add(tid)
        except (TypeError, ValueError):
            continue
    for candidate in range(1, max_templates + 1):
        if candidate not in used:
            return candidate
    raise ValueError("No biometric template slots available.")


def _save_member_record(updated: Dict[str, Any]) -> None:
    """Internal helper to persist a single member record by id."""
    members_path = _get_storage_path("members.json")
    members = _load_members_list()
    _normalize_member_password_fields(updated)
    mid = updated.get("id")
    replaced = False
    for i, m in enumerate(members):
        if m.get("id") == mid:
            members[i] = updated
            replaced = True
            break
    if not replaced:
        members.append(updated)
    _save_json_file(members_path, members)


def set_member_password(member_id: int, new_password: str, changed_at: Optional[str] = None) -> Dict[str, Any]:
    """Set password for member and stamp passwordLastChangedAt."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("Factory user password cannot be changed from this flow.")
    m["password"] = str(new_password or "")
    m["passwordLastChangedAt"] = str(changed_at or (datetime.utcnow().isoformat() + "Z"))
    _save_member_record(m)
    return m


def record_failed_login(username: str) -> Optional[Dict[str, Any]]:
    """Increment failedAttempts and return updated member (if exists and not factory)."""
    m = get_member_by_username(username)
    if not m:
        return None
    status = str(m.get("status") or "active").strip().lower()
    if status not in ("active", "locked", "disabled"):
        status = "active"
    # Only count attempts against active accounts (locked/disabled are already blocked).
    if status != "active":
        return m
    try:
        fa = int(m.get("failedAttempts") or 0)
    except (TypeError, ValueError):
        fa = 0
    # Guard against stale counters left after older unlocks that did not reset.
    if fa < 0:
        fa = 0
    if fa >= 3:
        fa = 0
    fa += 1
    if fa >= 3:
        status = "locked"
    m["failedAttempts"] = fa
    m["status"] = status
    _save_member_record(m)
    return m


def record_successful_login(username: str) -> Optional[Dict[str, Any]]:
    """Reset failedAttempts on successful login for non-factory users."""
    m = get_member_by_username(username)
    if not m:
        return None
    m["failedAttempts"] = 0
    if str(m.get("status") or "").strip().lower() == "locked":
        # Do not silently unlock locked accounts; admin must unlock.
        pass
    _save_member_record(m)
    return m


def unlock_member(member_id: int) -> Dict[str, Any]:
    """Reactivate a locked account; admin must then set a temporary password."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    m["status"] = "active"
    m["failedAttempts"] = 0
    # Temp password + mustChangePassword are applied by reset-password after unlock.
    _save_member_record(m)
    return m


def apply_admin_temporary_password(member_id: int, new_password: str) -> Dict[str, Any]:
    """Set an admin temporary password and require the user to change it on next login."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    pwd = str(new_password or "")
    if not pwd:
        raise ValueError("New password is required.")
    m["password"] = pwd
    m["passwordLastChangedAt"] = datetime.utcnow().isoformat() + "Z"
    m["status"] = "active"
    m["failedAttempts"] = 0
    m["mustChangePassword"] = True
    _set_creation_password_commitment(m, pwd)
    _save_member_record(m)
    return m


def disable_member(member_id: int) -> Dict[str, Any]:
    """Set member status to disabled. Preserves remaining member data."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    m["status"] = "disabled"
    _save_member_record(m)
    return m


def enable_member(member_id: int) -> Dict[str, Any]:
    """Reactivate a disabled account; admin must then set a temporary password."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    m["status"] = "active"
    m["failedAttempts"] = 0
    # Temp password + mustChangePassword are applied by reset-password after enable.
    _save_member_record(m)
    return m


def factory_reset() -> Dict[str, Any]:
    """Delete all operational data. Preserves factorySettings.json only.

    Empty CFR list writes use allow_empty=True so NEVER_EMPTY / durable
    autocorrect guards do not block an intentional factory wipe (hardness parity).
    """
    _ensure_storage_dirs()
    recipes_path = _get_storage_path("recipes.json")
    reports_path = _get_storage_path("reports.json")
    members_path = _get_storage_path("members.json")
    test_run_path = _get_storage_path("test_run.json")
    recipes = _load_json_file(recipes_path, default=[])
    reports = _load_json_file(reports_path, default=[])
    members = _load_members_list()
    n_recipes = len(recipes) if isinstance(recipes, list) else 0
    n_reports = len(reports) if isinstance(reports, list) else 0
    n_members = len(members) if isinstance(members, list) else 0
    _save_json_file(recipes_path, [], allow_empty=True)
    _save_json_file(reports_path, [], allow_empty=True)
    _save_json_file(members_path, [], allow_empty=True)
    disabled_path = _get_storage_path("disabled_recipes.json")
    try:
        _save_json_file(disabled_path, [], allow_empty=True)
    except Exception:
        pass
    n_report_files = 0
    if _reports_dir and _reports_dir.exists():
        for f in list(_reports_dir.iterdir()):
            if f.is_file():
                try:
                    f.unlink()
                    n_report_files += 1
                except Exception:
                    pass
    n_storage_files = 0
    for extra_name in (
        "test_run.json",
        "validation_run.json",
        "datetime.json",
        "audit_entries.json",
        "audit_log.json",
        "audit_export.json",
        "dt_instrument_settings.json",
        "current_user.json",
        "session_power_audit_pending.json",
        "currentUser.json",  # legacy camelCase session file
    ):
        extra_path = _get_storage_path(extra_name)
        if extra_path.exists():
            try:
                extra_path.unlink()
                n_storage_files += 1
            except Exception:
                pass
    # Sweep leftover atomic-write temps from before the wipe.
    if _storage_dir and _storage_dir.exists():
        for orphan in _storage_dir.glob("*.tmp"):
            try:
                orphan.unlink()
                n_storage_files += 1
            except Exception:
                pass
        for orphan in _storage_dir.glob(".*.tmp"):
            try:
                orphan.unlink()
                n_storage_files += 1
            except Exception:
                pass
    # Explicit durable clears so power-cut restore cannot resurrect wiped data.
    # Keep factorySettings.json.
    for durable_name in (
        "reports.json",
        "recipes.json",
        "members.json",
        "userGroups.json",
        "disabled_recipes.json",
        "test_run.json",
        "validation_run.json",
    ):
        _clear_durable_json(durable_name)
    report_mirror = _DURABLE_DIR / "reports"
    if report_mirror.is_dir():
        for item in report_mirror.iterdir():
            try:
                if item.is_file():
                    item.unlink()
            except OSError:
                pass
    # Re-write empty lists after durable unlink so the USB mirror ends empty.
    _save_json_file(recipes_path, [], allow_empty=True)
    _save_json_file(reports_path, [], allow_empty=True)
    _save_json_file(members_path, [], allow_empty=True)
    try:
        _save_json_file(disabled_path, [], allow_empty=True)
    except Exception:
        pass
    clear_current_user()
    delete_session_power_audit_pending()
    clean_flag = _get_storage_path(_APP_CLEAN_STOP_FLAG)
    if clean_flag.exists():
        try:
            clean_flag.unlink()
        except Exception:
            pass
    if test_run_path.exists():
        try:
            test_run_path.unlink()
            n_storage_files += 1
        except Exception:
            pass
    _ensure_storage_dirs()
    
    ug_path = _get_storage_path("userGroups.json")
    try:
        _save_json_file(ug_path, {"groups": []}, allow_empty=True)
    except Exception:
        pass
    try:
        ug_bak = ug_path.with_suffix(ug_path.suffix + ".bak")
        if ug_bak.exists():
            ug_bak.unlink()
    except Exception:
        pass

    def _reports_still_populated(path: pathlib.Path) -> bool:
        data = _json_usable(path)
        return isinstance(data, list) and len(data) > 0

    durable_reports = _DURABLE_DIR / "reports.json"
    if _reports_still_populated(reports_path) or _reports_still_populated(durable_reports):
        _save_json_file(reports_path, [], allow_empty=True)
        _clear_durable_json("reports.json")
        _save_json_file(reports_path, [], allow_empty=True)
    if _reports_still_populated(reports_path) or _reports_still_populated(durable_reports):
        raise RuntimeError(
            "factory_reset failed: reports.json still populated after wipe "
            "(usb=%s durable=%s)"
            % (
                _reports_still_populated(reports_path),
                _reports_still_populated(durable_reports),
            )
        )

    return {
        "deleted": {
            "recipes": n_recipes,
            "reports": n_reports,
            "members": n_members,
            "reportFiles": n_report_files,
            "storageFiles": n_storage_files,
        }
    }



def _load_user_groups_raw() -> list:
    path = _get_storage_path("userGroups.json")
    data = _load_json_file(path, default={"groups": []})
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        groups = data.get("groups")
        return groups if isinstance(groups, list) else []
    return []


def _save_user_groups_raw(groups: list) -> None:
    path = _get_storage_path("userGroups.json")
    _save_json_file(path, {"groups": groups if isinstance(groups, list) else []})


def list_user_groups(status: str = "active") -> list:
    groups = _load_user_groups_raw()
    want = str(status or "active").strip().lower()
    out = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        st = str(g.get("status") or "active").strip().lower()
        if want == "all" or st == want:
            out.append(g)
    return out


def save_user_group(group_data: Dict[str, Any]) -> int:
    groups = _load_user_groups_raw()
    name = str((group_data or {}).get("name") or "").strip()
    if not name:
        raise ValueError("Group name is required.")
    allow = (group_data or {}).get("allow") or []
    if not isinstance(allow, list) or not allow:
        raise ValueError("Select at least one permission for the group.")
    allow_clean = [str(k).strip() for k in allow if str(k).strip()]
    group_id = (group_data or {}).get("id")
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    if group_id is not None:
        for i, g in enumerate(groups):
            if int(g.get("id") or 0) == int(group_id):
                updated = dict(g)
                updated["name"] = name
                updated["allow"] = allow_clean
                updated["status"] = str(g.get("status") or "active")
                updated["updatedAt"] = now
                groups[i] = updated
                _save_user_groups_raw(groups)
                return int(group_id)
        raise ValueError("Group not found")
    if group_id is None:
        active_count = 0
        for g in groups:
            if str(g.get("status") or "active").strip().lower() == "active":
                active_count += 1
        if active_count >= 10:
            raise ValueError("Maximum of 10 profile power groups allowed.")
    next_id = 1
    for g in groups:
        try:
            next_id = max(next_id, int(g.get("id") or 0) + 1)
        except (TypeError, ValueError):
            pass
    groups.append({
        "id": next_id,
        "name": name,
        "allow": allow_clean,
        "status": "active",
        "createdAt": now,
        "updatedAt": now,
    })
    _save_user_groups_raw(groups)
    return next_id


def disable_user_group(group_id: int) -> Dict[str, Any]:
    groups = _load_user_groups_raw()
    for i, g in enumerate(groups):
        if int(g.get("id") or 0) == int(group_id):
            updated = dict(g)
            updated["status"] = "disabled"
            updated["updatedAt"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
            groups[i] = updated
            _save_user_groups_raw(groups)
            return updated
    raise ValueError("Group not found")


def enable_user_group(group_id: int) -> Dict[str, Any]:
    """Re-enable a disabled user group. Caps active groups at 10."""
    groups = _load_user_groups_raw()
    target = None
    target_idx = None
    active_count = 0
    for i, g in enumerate(groups):
        st = str(g.get("status") or "active").strip().lower()
        if st == "active":
            active_count += 1
        if int(g.get("id") or 0) == int(group_id):
            target = g
            target_idx = i
    if target is None:
        raise ValueError("Group not found")
    if str(target.get("status") or "active").strip().lower() == "active":
        return dict(target)
    if active_count >= 10:
        raise ValueError("Maximum of 10 profile power groups allowed.")
    updated = dict(target)
    updated["status"] = "active"
    updated["updatedAt"] = datetime.utcnow().isoformat() + "Z"
    groups[target_idx] = updated
    _save_user_groups_raw(groups)
    return updated



# =================== REPORT OPERATIONS ==========================


# =================== FACTORY SETTINGS ==========================


def get_factory_settings() -> Dict[str, Any]:
    """Get factory settings."""
    settings_path = _get_storage_path("factorySettings.json")
    settings = _load_json_file(settings_path, default={})
    if not isinstance(settings, dict):
        settings = {}
    return _normalize_factory_settings_dict(settings)


def save_factory_settings(settings: Dict[str, Any]):
    """Save factory settings with validation. Merges with existing file; drops deprecated loadCellRange."""
    if not isinstance(settings, dict):
        settings = {}
    merged = dict(get_factory_settings())
    merged.update(settings)
    merged = _normalize_factory_settings_dict(merged)
    settings_path = _get_storage_path("factorySettings.json")
    _save_json_file(settings_path, merged)
    mirror = _factory_settings_mirror_path()
    if mirror.resolve() != settings_path.resolve():
        _save_json_file(mirror, merged)


# =================== SESSION ==========================


def save_current_user(user: Dict[str, Any]):
    """Save current logged-in user session (skip disk write when unchanged)."""
    global _current_user
    incoming = dict(user) if isinstance(user, dict) else {}
    if _current_user and incoming == _current_user:
        # Still persist if the on-disk session was cleared (e.g. factory reset).
        session_path = _get_storage_path("current_user.json")
        if session_path.exists():
            return
    _current_user = incoming
    session_path = _get_storage_path("current_user.json")
    _save_json_file(session_path, _current_user)


def get_current_user() -> Optional[Dict[str, Any]]:
    """Get current logged-in user."""
    global _current_user
    if _current_user:
        return _current_user
    session_path = _get_storage_path("current_user.json")
    _current_user = _load_json_file(session_path, default=None)
    return _current_user


def refresh_current_user_from_member() -> Optional[Dict[str, Any]]:
    """Reload role/permissions on the session from members.json (e.g. after admin grants access)."""
    cur = get_current_user()
    if not cur:
        return None
    username = str(cur.get("username") or "").strip()
    if not username:
        return cur
    if username.upper() == FACTORY_USERNAME.upper():
        return cur
    member = get_member_by_username(username)
    if not member:
        return cur
    updated = dict(cur)
    updated["id"] = member.get("id", cur.get("id"))
    updated["name"] = member.get("name", cur.get("name"))
    updated["role"] = member.get("role", cur.get("role"))
    updated["featureOverrides"] = member.get("featureOverrides")
    updated["permissionsVersion"] = member.get("permissionsVersion")
    # Avoid rewriting current_user.json on every gated API call (report preview, etc.).
    if updated == cur:
        return cur
    save_current_user(updated)
    return updated


def clear_current_user():
    """Clear current user session."""
    global _current_user
    _current_user = None
    session_path = _get_storage_path("current_user.json")
    if session_path.exists():
        try:
            session_path.unlink()
        except Exception:
            pass
    # Best-effort: remove orphaned unique tmp files from interrupted writes.
    parent = session_path.parent
    try:
        if parent.is_dir():
            for orphan in parent.glob(".current_user.json.*.tmp"):
                try:
                    orphan.unlink()
                except OSError:
                    pass
            legacy_tmp = parent / "current_user.json.tmp"
            if legacy_tmp.exists():
                try:
                    legacy_tmp.unlink()
                except OSError:
                    pass
    except OSError:
        pass


_SESSION_POWER_AUDIT_PENDING = "session_power_audit_pending.json"
_APP_CLEAN_STOP_FLAG = "app_clean_stop.flag"


def write_session_power_audit_pending(user: Dict[str, Any]):
    """Mark an open logged-in session for unclean-shutdown detection on next process start."""
    # A prior logout/factory-reset must not leave a clean-stop flag that would
    # suppress mid-test power-cut recovery after this new login.
    clear_app_clean_stop_flag()
    path = _get_storage_path(_SESSION_POWER_AUDIT_PENDING)
    payload = {
        "username": (user.get("username") or user.get("name") or "").strip(),
        "role": (user.get("role") or "").strip(),
        "ts_ms": int(datetime.now().timestamp() * 1000),
    }
    _save_json_file(path, payload)


def read_session_power_audit_pending() -> Optional[Dict[str, Any]]:
    path = _get_storage_path(_SESSION_POWER_AUDIT_PENDING)
    if not path.exists():
        return None
    data = _load_json_file(path, default=None)
    return data if isinstance(data, dict) else None


def delete_session_power_audit_pending():
    path = _get_storage_path(_SESSION_POWER_AUDIT_PENDING)
    if path.exists():
        try:
            path.unlink()
        except Exception:
            pass


def consume_app_clean_stop_flag() -> bool:
    """If the previous process exit was marked clean (SIGTERM/SIGINT), return True and remove the flag."""
    path = _get_storage_path(_APP_CLEAN_STOP_FLAG)
    if not path.exists():
        return False
    try:
        path.unlink()
        return True
    except Exception:
        return False


def clear_app_clean_stop_flag() -> None:
    """Drop a stale clean-stop marker without treating this boot as a clean restart."""
    path = _get_storage_path(_APP_CLEAN_STOP_FLAG)
    if path.exists():
        try:
            path.unlink()
        except Exception:
            pass


def touch_app_clean_stop_flag():
    """Mark a clean application shutdown (best-effort; used to avoid false power-interruption audits)."""
    path = _get_storage_path(_APP_CLEAN_STOP_FLAG)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("1")
            f.flush()
            os.fsync(f.fileno())
        _fsync_dir(path.parent)
    except Exception:
        pass


# =================== TEST RUN DATA ==========================


def save_test_run_data(test_data: Dict[str, Any]):
    """Save quick test run data."""
    test_path = _get_storage_path("test_run.json")
    _save_json_file(test_path, test_data)


def get_test_run_data() -> Dict[str, Any]:
    """Get last test run data."""
    _restore_json_from_durable("test_run.json")
    test_path = _get_storage_path("test_run.json")
    data = _load_json_file(test_path, default={})
    return data if isinstance(data, dict) else {}


def clear_test_run_data() -> None:
    """Remove in-progress test run checkpoint (after normal complete/abort save)."""
    test_path = _get_storage_path("test_run.json")
    if test_path.exists():
        try:
            test_path.unlink()
        except Exception:
            pass
    _clear_durable_json("test_run.json")


# =================== DT VALIDATION RUN CHECKPOINT ==========================

_VALIDATION_RUN_FILE = "validation_run.json"


def save_validation_run_data(payload: Dict[str, Any]) -> None:
    """Persist in-progress Stroke→Temp validation checkpoint for power-loss recovery."""
    path = _get_storage_path(_VALIDATION_RUN_FILE)
    _save_json_file(path, payload if isinstance(payload, dict) else {})


def get_validation_run_data() -> Dict[str, Any]:
    """Load validation checkpoint, if any."""
    _restore_json_from_durable(_VALIDATION_RUN_FILE)
    path = _get_storage_path(_VALIDATION_RUN_FILE)
    data = _load_json_file(path, default={})
    return data if isinstance(data, dict) else {}


def clear_validation_run_data() -> None:
    """Remove validation checkpoint after save/abort/recovery."""
    path = _get_storage_path(_VALIDATION_RUN_FILE)
    if path.exists():
        try:
            path.unlink()
        except Exception:
            pass
    _clear_durable_json(_VALIDATION_RUN_FILE)


# =================== DT INSTRUMENT SETTINGS (beakers / baskets) ==========================

DT_INSTRUMENT_SETTINGS_FILE = "dt_instrument_settings.json"
_DEFAULT_DT_INSTRUMENT_SETTINGS = {
    "basketConfig": 6,
    "configuredBeakers": {"1": True, "2": True},
    "bathSetTemp": 37.0,
    # Legacy mirror kept for older clients during transition
    "setTemp": {"1": 37.0, "2": 37.0},
}


def _normalize_dt_instrument_settings(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    out = dict(_DEFAULT_DT_INSTRUMENT_SETTINGS)
    try:
        cfg = int(raw.get("basketConfig", out["basketConfig"]))
    except (TypeError, ValueError):
        cfg = 6
    if cfg not in (1, 3, 6):
        cfg = 6
    out["basketConfig"] = cfg

    configured_in = raw.get("configuredBeakers") or raw.get("configured") or {}
    if not isinstance(configured_in, dict):
        configured_in = {}
    b1 = configured_in.get("1", configured_in.get(1, True))
    b2 = configured_in.get("2", configured_in.get(2, True))
    out["configuredBeakers"] = {"1": bool(b1), "2": bool(b2)}
    if not out["configuredBeakers"]["1"] and not out["configuredBeakers"]["2"]:
        out["configuredBeakers"] = {"1": True, "2": True}

    # Prefer bathSetTemp; migrate from setTemp["1"] when missing
    bath = None
    if raw.get("bathSetTemp") is not None:
        try:
            bath = float(raw.get("bathSetTemp"))
        except (TypeError, ValueError):
            bath = None
    if bath is None:
        temps_in = raw.get("setTemp") or {}
        if isinstance(temps_in, dict):
            try:
                bath = float(temps_in.get("1", temps_in.get(1, 37.0)))
            except (TypeError, ValueError):
                bath = 37.0
        else:
            bath = 37.0
    if not (20.0 <= float(bath) <= 55.0):
        bath = 37.0
    out["bathSetTemp"] = float(bath)
    out["setTemp"] = {"1": float(bath), "2": float(bath)}
    return out


def get_dt_instrument_settings() -> Dict[str, Any]:
    """Persistent beaker enablement + shared bath setpoint (survives reboot)."""
    path = _get_storage_path(DT_INSTRUMENT_SETTINGS_FILE)
    data = _load_json_file(path, default={})
    return _normalize_dt_instrument_settings(data if isinstance(data, dict) else {})


def save_dt_instrument_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Save DT instrument settings; merges with existing file."""
    path = _get_storage_path(DT_INSTRUMENT_SETTINGS_FILE)
    current = get_dt_instrument_settings()
    incoming = settings if isinstance(settings, dict) else {}
    merged = dict(current)
    if "basketConfig" in incoming:
        merged["basketConfig"] = incoming.get("basketConfig")
    if "configuredBeakers" in incoming or "configured" in incoming:
        merged["configuredBeakers"] = incoming.get("configuredBeakers") or incoming.get("configured")
    if "bathSetTemp" in incoming:
        merged["bathSetTemp"] = incoming.get("bathSetTemp")
    elif "setTemp" in incoming:
        # Accept legacy setTemp and fold into bathSetTemp
        st = incoming.get("setTemp")
        if isinstance(st, dict):
            try:
                merged["bathSetTemp"] = float(st.get("1", st.get(1, current.get("bathSetTemp", 37.0))))
            except (TypeError, ValueError):
                pass
        else:
            try:
                merged["bathSetTemp"] = float(st)
            except (TypeError, ValueError):
                pass
    normalized = _normalize_dt_instrument_settings(merged)
    _save_json_file(path, normalized)
    return normalized


def clear_dt_instrument_settings() -> None:
    """Reset instrument settings to defaults (factory reset)."""
    path = _get_storage_path(DT_INSTRUMENT_SETTINGS_FILE)
    _save_json_file(path, dict(_DEFAULT_DT_INSTRUMENT_SETTINGS))


# =================== REPORT EXPORT SCHEDULE (USB export → purge 24h after export) =======

REPORT_EXPORT_SCHEDULE_FILE = "report_export_schedule.json"
REPORT_EXPORT_RETENTION_MS = 24 * 60 * 60 * 1000
REPORT_EXPORT_PURGE_AFTER_MS = REPORT_EXPORT_RETENTION_MS


def _report_export_schedule_path() -> pathlib.Path:
    return _get_storage_path(REPORT_EXPORT_SCHEDULE_FILE)


def _load_report_export_schedule() -> Dict[str, Any]:
    """Load schedule from STORAGE_DIR (internal USB). Legacy list-shaped files are ignored."""
    path = _report_export_schedule_path()
    if not path.is_file():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        # Legacy array shape under older installs — discard, start fresh dict schedule
        return {}
    except Exception:
        return {}


def _save_report_export_schedule(data: Dict[str, Any]) -> None:
    path = _report_export_schedule_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def clear_report_export_schedule() -> None:
    path = _report_export_schedule_path()
    if path.exists():
        try:
            path.unlink()
        except Exception:
            pass


def purge_report_files(report_id: int, reports_dir: Optional[pathlib.Path] = None) -> None:
    """Remove PDF and text artifacts for a report id."""
    try:
        rid = int(report_id)
    except (TypeError, ValueError):
        return
    if reports_dir is None:
        return
    d = pathlib.Path(reports_dir)
    for name in (
        "report_{}.pdf".format(rid),
        "report_{}_a4.txt".format(rid),
        "report_{}_thermal.txt".format(rid),
    ):
        p = d / name
        try:
            if p.exists():
                p.unlink()
        except Exception:
            pass


def purge_reports_by_ids(report_ids: List[int], reports_dir: Optional[pathlib.Path] = None) -> int:
    """Delete reports from storage JSON and remove associated files."""
    ids: List[int] = []
    for x in report_ids or []:
        try:
            n = int(x)
            if n > 0:
                ids.append(n)
        except (TypeError, ValueError):
            continue
    removed = 0
    for rid in ids:
        if delete_report(rid):
            removed += 1
        if reports_dir is not None:
            purge_report_files(rid, reports_dir)
    return removed


def stage_report_export_pending(
    *,
    export_id: str,
    report_ids: List[int],
    exported_by: Dict[str, Any],
    approved_by: Dict[str, Any],
) -> None:
    """Store a successful USB report export awaiting operator verification (no purge yet)."""
    import time
    now_ms = int(time.time() * 1000)
    ids: List[int] = []
    for x in report_ids or []:
        try:
            n = int(x)
            if n > 0:
                ids.append(n)
        except (TypeError, ValueError):
            continue
    state = _load_report_export_schedule()
    state["staged"] = {
        "export_id": str(export_id or "").strip(),
        "report_ids": ids,
        "exported_by": dict(exported_by or {}),
        "approved_by": dict(approved_by or {}),
        "exported_at_ms": now_ms,
    }
    _save_report_export_schedule(state)




def reject_report_export_pending(export_id: str):
    '''Operator reported USB copy unsuccessful: drop staged pending (no purge).'''
    want = str(export_id or "").strip()
    if not want:
        return None
    state = _load_report_export_schedule()
    staged = state.get("staged") if isinstance(state.get("staged"), dict) else {}
    if str(staged.get("export_id") or "").strip() != want:
        return None
    out = dict(staged)
    state.pop("staged", None)
    _save_report_export_schedule(state)
    return out

def confirm_report_export_verified(
    export_id: str,
    reports_dir: Optional[pathlib.Path] = None,
) -> Optional[Dict[str, Any]]:
    """Operator confirmed USB export OK: schedule purge of exported report IDs 24h after export."""
    import time
    want = str(export_id or "").strip()
    if not want:
        return None
    state = _load_report_export_schedule()
    staged = state.get("staged") if isinstance(state.get("staged"), dict) else {}
    if str(staged.get("export_id") or "").strip() != want:
        return None
    now_ms = int(time.time() * 1000)
    try:
        exported_at_ms = int(staged.get("exported_at_ms") or now_ms)
    except (TypeError, ValueError):
        exported_at_ms = now_ms
    report_ids = list(staged.get("report_ids") or [])
    scheduled = {
        "export_id": want,
        "report_ids": report_ids,
        "exported_by": dict(staged.get("exported_by") or {}),
        "approved_by": dict(staged.get("approved_by") or {}),
        "exported_at_ms": exported_at_ms,
        "confirmed_at_ms": now_ms,
        "purge_at_ms": exported_at_ms + REPORT_EXPORT_RETENTION_MS,
        "purged": False,
    }
    state["scheduled"] = scheduled
    state.pop("staged", None)
    _save_report_export_schedule(state)
    # If more than 24h already elapsed since export, purge immediately.
    if reports_dir is not None and now_ms >= int(scheduled["purge_at_ms"]):
        purged = run_due_report_export_purge(reports_dir)
        if purged:
            out = dict(purged)
            out["purged"] = True
            return out
    return scheduled


def run_due_report_export_purge(reports_dir: Optional[pathlib.Path] = None) -> Optional[Dict[str, Any]]:
    """If a confirmed report export purge is due, delete only its report_ids."""
    import time
    state = _load_report_export_schedule()
    scheduled = state.get("scheduled") if isinstance(state.get("scheduled"), dict) else {}
    purge_at = scheduled.get("purge_at_ms")
    if purge_at is None:
        return None
    try:
        purge_at_ms = int(purge_at)
    except (TypeError, ValueError):
        return None
    now_ms = int(time.time() * 1000)
    if now_ms < purge_at_ms:
        return None
    report_ids = list(scheduled.get("report_ids") or [])
    removed = purge_reports_by_ids(report_ids, reports_dir)
    state.pop("scheduled", None)
    _save_report_export_schedule(state)
    out = dict(scheduled)
    out["purged_at_ms"] = now_ms
    out["reports_removed"] = int(removed or 0)
    return out


# ---- Backward-compatible wrappers (legacy batch API / tests) ----

def stage_report_export(report_ids: List[int], exporter_username: str, approver_username: str) -> Dict[str, Any]:
    export_id = secrets.token_urlsafe(16)
    exported_by = {"username": (exporter_username or "").strip() or "--", "employee_id": "--", "role": "--"}
    approved_by = {"username": (approver_username or "").strip() or "--", "employee_id": "--", "role": "--"}
    stage_report_export_pending(
        export_id=export_id,
        report_ids=report_ids or [],
        exported_by=exported_by,
        approved_by=approved_by,
    )
    return {"id": export_id, "export_id": export_id, "reportIds": report_ids or []}


def confirm_report_export_batch(batch_id: str) -> Optional[Dict[str, Any]]:
    return confirm_report_export_verified(batch_id)


def purge_due_report_exports(reports_dir: pathlib.Path, now_ms: Optional[int] = None) -> int:
    purged = run_due_report_export_purge(reports_dir)
    if not purged:
        return 0
    try:
        return int(purged.get("reports_removed") or 0)
    except (TypeError, ValueError):
        return 0
