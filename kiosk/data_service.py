#!/usr/bin/env python3
"""
data_service.py - Data storage and management service for Tablet Hardness Tester
Handles CRUD for recipes, reports, members, and factory settings.
All data stored as JSON files under STORAGE_DIR.
"""

import hashlib
import hmac
import errno
import json
import logging
import os
import pathlib
import secrets
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Optional, Dict, List, Any

import rbac_service

_config = {}
_storage_dir = None
_reports_dir = None
_current_user = None
_json_write_locks_guard = threading.Lock()
_json_write_locks: Dict[str, threading.Lock] = {}
_session_write_lock = threading.Lock()
_storage_repair_lock = threading.Lock()
_storage_repair_last_ts = 0.0
_log = logging.getLogger(__name__)

FACTORY_USERNAME = "RLERLT"
FACTORY_PASSWORD = "Rahul"
MAX_FAILED_LOGIN_ATTEMPTS = 3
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
    try:
        _storage_dir.mkdir(parents=True, exist_ok=True)
        _reports_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        _log.error("storage dirs unavailable at init (may be read-only): %s", e)
    try:
        _sync_factory_settings_storage()
    except OSError as e:
        # Errno 30 (EROFS) after USB dirty remount must not prevent API start —
        # otherwise Chromium shows "site can't be reached".
        _log.error("factory settings sync failed (storage may be read-only): %s", e)
        if _is_erofs(e):
            _try_repair_storage_once()
            try:
                _sync_factory_settings_storage()
            except OSError as e2:
                _log.error("factory settings sync still failing after repair: %s", e2)
    try:
        _sync_members_storage()
    except OSError as e:
        _log.error("members sync failed (storage may be read-only): %s", e)
        if _is_erofs(e):
            _try_repair_storage_once()
            try:
                _sync_members_storage()
            except OSError as e2:
                _log.error("members sync still failing after repair: %s", e2)


def _is_erofs(err: BaseException) -> bool:
    if isinstance(err, OSError):
        if err.errno in (errno.EROFS, errno.EIO, errno.ENODEV):
            return True
        msg = str(err).lower()
        if "read-only" in msg or "errno 30" in msg:
            return True
    return False


def _try_repair_storage_once(min_interval_sec: float = 45.0) -> bool:
    """Best-effort VFAT repair via kiosk_repair_internal_usb.sh (rate-limited)."""
    global _storage_repair_last_ts
    now = time.time()
    with _storage_repair_lock:
        if (now - _storage_repair_last_ts) < min_interval_sec:
            return False
        _storage_repair_last_ts = now
    script = pathlib.Path(
        os.environ.get("KIOSK_REPAIR_SCRIPT", "/opt/kiosk/scripts/kiosk_repair_internal_usb.sh")
    )
    if not script.is_file():
        return False
    env = os.environ.copy()
    try:
        proc = subprocess.run(
            ["sudo", "-n", "bash", str(script)],
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if proc.returncode != 0:
            proc = subprocess.run(
                ["bash", str(script)],
                env=env,
                capture_output=True,
                text=True,
                timeout=90,
            )
        if proc.stderr:
            _log.warning("storage repair: %s", proc.stderr.strip()[-500:])
        return proc.returncode == 0
    except Exception as e:
        _log.warning("storage repair failed to run: %s", e)
        return False


def storage_is_writable() -> bool:
    """True when STORAGE_DIR accepts creates (used by health / login diagnostics)."""
    try:
        base = _storage_dir or pathlib.Path(
            os.environ.get("STORAGE_DIR", "/media/usb_internal/storage")
        )
        base.mkdir(parents=True, exist_ok=True)
        probe = base / (".kiosk_rw_probe_%s" % os.getpid())
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
            f.flush()
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def ensure_storage_writable(repair: bool = True) -> bool:
    if storage_is_writable():
        return True
    if repair and _try_repair_storage_once():
        return storage_is_writable()
    return False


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


# Sentinel so callers can pass default=None (e.g. current user session) without it
# being rewritten to []. Historically default=None meant "use []" for list files.
_LOAD_JSON_USE_LIST_DEFAULT = object()


def _load_json_file(filepath: pathlib.Path, default=_LOAD_JSON_USE_LIST_DEFAULT):
    if default is _LOAD_JSON_USE_LIST_DEFAULT:
        default = []
    bak = filepath.with_suffix(filepath.suffix + ".bak")

    def _try_read(path: pathlib.Path):
        try:
            # VFAT power-cut often leaves a 0-byte inode — treat as truncated, not empty JSON.
            try:
                if path.stat().st_size <= 0:
                    return False, None
            except OSError:
                return False, None
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read()
            if not raw or not str(raw).strip():
                return False, None
            return True, json.loads(raw)
        except Exception:
            return False, None

    if filepath.exists():
        ok, data = _try_read(filepath)
        if ok:
            return data if data is not None else default
        # Main exists but unreadable/truncated — fall back to .bak (VFAT mid-write).
        if bak.exists():
            bak_ok, bak_data = _try_read(bak)
            if bak_ok and bak_data is not None:
                try:
                    _save_json_file(filepath, bak_data)
                except Exception:
                    pass
                return bak_data
        return default

    # Main missing (power loss between rename steps) — recover from .bak when present.
    if bak.exists():
        bak_ok, bak_data = _try_read(bak)
        if bak_ok and bak_data is not None:
            try:
                _save_json_file(filepath, bak_data)
            except Exception:
                pass
            return bak_data
        if bak_ok:
            return default
    return default


def _json_write_lock_for(filepath: pathlib.Path) -> threading.Lock:
    key = str(filepath.resolve()) if filepath else str(filepath)
    with _json_write_locks_guard:
        lock = _json_write_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _json_write_locks[key] = lock
        return lock


def _save_json_file(filepath: pathlib.Path, data, backup=True):
    """Atomic JSON write (unique temp + fsync + replace).

    VFAT + concurrent writers previously shared one ``*.json.tmp`` path, so one
    request could delete another's temp before ``os.replace`` → Errno 2 during
    report preview / session refresh.

    On EROFS (USB remount-ro after dirty power-off), attempts one storage repair
    then retries the write.
    """
    try:
        filepath.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        if _is_erofs(e) and _try_repair_storage_once():
            filepath.parent.mkdir(parents=True, exist_ok=True)
        else:
            raise
    lock = _json_write_lock_for(filepath)
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    with lock:
        # Unique temp name avoids clobbering a concurrent write to the same file.
        tmp_name = "{}.{}.{}.tmp".format(filepath.name, os.getpid(), uuid.uuid4().hex[:8])
        tmp_path = filepath.parent / tmp_name
        bak_path = filepath.with_suffix(filepath.suffix + ".bak")
        last_err = None
        repaired = False
        for attempt in range(4):
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    f.write(payload)
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except OSError:
                        pass
                if backup and filepath.exists():
                    try:
                        os.replace(filepath, bak_path)
                    except OSError:
                        try:
                            import shutil
                            shutil.copy2(filepath, bak_path)
                        except OSError:
                            pass
                os.replace(tmp_path, filepath)
                try:
                    dir_fd = os.open(str(filepath.parent), os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                except OSError:
                    pass
                return
            except OSError as e:
                last_err = e
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass
                if _is_erofs(e) and not repaired:
                    repaired = True
                    if _try_repair_storage_once():
                        time.sleep(0.05)
                        continue
                time.sleep(0.02 * (attempt + 1))
        if last_err:
            raise last_err


# =================== RECIPE OPERATIONS ==========================


def _normalize_recipe_status(recipe: Dict[str, Any]) -> str:
    status = str((recipe or {}).get("status") or "active").strip().lower()
    return status if status in ("active", "disabled") else "active"


def _normalize_recipe_record(recipe: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(recipe or {})
    item["status"] = _normalize_recipe_status(item)
    return item


def list_recipes(filter_type=None, status: str = "active"):
    """List recipes, optionally filtered by type and active/disabled status."""
    recipes_path = _get_storage_path("recipes.json")
    recipes = _load_json_file(recipes_path, default=[])
    if not isinstance(recipes, list):
        recipes = []
    recipes = _recover_list_from_sd_if_usb_empty("recipes.json", recipes)
    if not isinstance(recipes, list):
        recipes = []
    recipes = [_normalize_recipe_record(r) for r in recipes]
    if filter_type:
        recipes = [r for r in recipes if r.get("type") == filter_type]
    status_norm = str(status or "active").strip().lower()
    if status_norm == "disabled":
        recipes = [r for r in recipes if r.get("status") == "disabled"]
    elif status_norm != "all":
        recipes = [r for r in recipes if r.get("status") != "disabled"]
    return recipes


def get_recipe(recipe_id: int, include_disabled: bool = False):
    """Get recipe by ID."""
    want = _norm_recipe_id(recipe_id)
    if want is None:
        return None
    recipes = list_recipes(status="all" if include_disabled else "active")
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


def save_recipe(recipe_data: Dict[str, Any]) -> int:
    """Save recipe (create or update). Enforces maxRecipes from factory settings."""
    recipes_path = _get_storage_path("recipes.json")
    recipes = list_recipes(status="all")
    recipe_id = _norm_recipe_id(recipe_data.get("id"))
    if recipe_id is not None:
        recipe_data["id"] = recipe_id
    is_update = recipe_id is not None and any(
        _norm_recipe_id(r.get("id")) == recipe_id for r in recipes
    )

    if not is_update:
        fs = get_factory_settings()
        max_recipes = int(fs.get("maxRecipes") or 150)
        active_recipes = [r for r in recipes if _normalize_recipe_status(r) != "disabled"]
        if len(active_recipes) >= max_recipes:
            raise ValueError("Your limit for recipes reached. Contact support for upgrade.")

    recipe_data = _normalize_recipe_record(recipe_data)

    if recipe_id and is_update:
        for i, r in enumerate(recipes):
            if r.get("id") == recipe_id:
                if "status" not in recipe_data and r.get("status"):
                    recipe_data["status"] = _normalize_recipe_status(r)
                if recipe_data.get("status") != "disabled":
                    for key in ("disabledAt", "disabledBy", "disabledByUsername"):
                        recipe_data.pop(key, None)
                recipes[i] = recipe_data
                _save_json_file(recipes_path, recipes)
                _mirror_critical_list("recipes.json", recipes)
                return recipe_id

    if recipe_id and not is_update:
        recipe_data["id"] = recipe_id
        recipes.append(recipe_data)
    else:
        max_id = max([r.get("id", 0) for r in recipes], default=0)
        recipe_id = max_id + 1
        recipe_data["id"] = recipe_id
        recipes.append(recipe_data)

    _save_json_file(recipes_path, recipes)
    _mirror_critical_list("recipes.json", recipes)
    return recipe_id


def delete_recipe(recipe_id: int) -> bool:
    """Backward-compatible alias for disable_recipe()."""
    return disable_recipe(recipe_id) is not None


def disable_recipe(recipe_id: int, disabled_by: Optional[str] = None, disabled_by_username: Optional[str] = None):
    """Soft-disable recipe by ID and preserve it in storage."""
    recipes_path = _get_storage_path("recipes.json")
    recipes = list_recipes(status="all")
    for i, recipe in enumerate(recipes):
        if _norm_recipe_id(recipe.get("id")) == _norm_recipe_id(recipe_id):
            updated = _normalize_recipe_record(recipe)
            updated["status"] = "disabled"
            updated["disabledAt"] = datetime.utcnow().isoformat() + "Z"
            if disabled_by is not None:
                updated["disabledBy"] = str(disabled_by or "").strip() or "--"
            if disabled_by_username is not None:
                updated["disabledByUsername"] = str(disabled_by_username or "").strip() or "--"
            recipes[i] = updated
            _save_json_file(recipes_path, recipes)
            _mirror_critical_list("recipes.json", recipes)
            return updated
    return None


def enable_recipe(recipe_id: int):
    """Re-enable recipe by ID."""
    recipes_path = _get_storage_path("recipes.json")
    recipes = list_recipes(status="all")
    for i, recipe in enumerate(recipes):
        if _norm_recipe_id(recipe.get("id")) == _norm_recipe_id(recipe_id):
            updated = _normalize_recipe_record(recipe)
            updated["status"] = "active"
            for key in ("disabledAt", "disabledBy", "disabledByUsername"):
                updated.pop(key, None)
            recipes[i] = updated
            _save_json_file(recipes_path, recipes)
            _mirror_critical_list("recipes.json", recipes)
            return updated
    return None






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
    now = datetime.utcnow().isoformat() + "Z"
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
            updated["updatedAt"] = datetime.utcnow().isoformat() + "Z"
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



def list_disabled_recipes():
    """Compatibility: disabled recipes list."""
    return list_recipes(status="disabled")


def archive_disabled_recipe(recipe, disabled_by=None, disabled_by_username=None,
                            disable_approved_by=None, disable_approved_by_username=None,
                            disable_approval_remarks=None):
    """Compatibility wrapper used by Friability-style disable route."""
    rid = _norm_recipe_id((recipe or {}).get("id"))
    if rid is None:
        return False
    updated = disable_recipe(rid, disabled_by=disabled_by, disabled_by_username=disabled_by_username)
    if not updated:
        return False
    # Persist optional approval metadata on the disabled record
    recipes = list_recipes(status="all")
    for i, r in enumerate(recipes):
        if _norm_recipe_id(r.get("id")) == rid:
            if disable_approved_by is not None:
                r["disableApprovedBy"] = disable_approved_by
            if disable_approved_by_username is not None:
                r["disableApprovedByUsername"] = disable_approved_by_username
            if disable_approval_remarks is not None:
                r["disableApprovalRemarks"] = disable_approval_remarks
            recipes[i] = r
            _save_json_file(_get_storage_path("recipes.json"), recipes)
            _mirror_critical_list("recipes.json", recipes)
            break
    return True


def restore_disabled_recipe(recipe_id: int):
    """Re-enable a soft-disabled recipe."""
    return enable_recipe(recipe_id) is not None


# =================== REPORT OPERATIONS ==========================


def _reports_mirror_path() -> pathlib.Path:
    return _app_root_storage_dir() / "reports.json"


def _recipes_mirror_path() -> pathlib.Path:
    return _app_root_storage_dir() / "recipes.json"


def _json_list_score(data) -> int:
    if not isinstance(data, list):
        return -1
    return len(data)


def _mirror_critical_list(filename: str, data) -> None:
    """Keep a durable SD copy of critical list JSON; only when USB write is the source of truth."""
    if filename not in ("reports.json", "recipes.json", "members.json"):
        return
    try:
        mirror = _app_root_storage_dir() / filename
        mirror.parent.mkdir(parents=True, exist_ok=True)
        canonical = _get_storage_path(filename)
        try:
            if mirror.resolve() == canonical.resolve():
                return
        except OSError:
            if str(mirror) == str(canonical):
                return
        _save_json_file(mirror, data, backup=True)
    except OSError as e:
        _log.error("%s SD mirror write failed: %s", filename, e)


def _recover_list_from_sd_if_usb_empty(filename: str, usb_data):
    """If USB list is empty/missing but SD has richer valid JSON, restore USB when writable."""
    if isinstance(usb_data, list) and len(usb_data) > 0:
        return usb_data
    mirror = _app_root_storage_dir() / filename
    if not mirror.is_file():
        return usb_data if isinstance(usb_data, list) else []
    try:
        with open(mirror, "r", encoding="utf-8") as f:
            sd_data = json.load(f)
    except Exception:
        return usb_data if isinstance(usb_data, list) else []
    if not isinstance(sd_data, list) or not sd_data:
        return usb_data if isinstance(usb_data, list) else []
    # Prefer SD when USB is empty placeholder.
    if storage_is_writable():
        try:
            _save_json_file(_get_storage_path(filename), sd_data, backup=False)
            _log.warning("restored empty USB %s from SD mirror (%s rows)", filename, len(sd_data))
        except OSError as e:
            _log.error("could not restore USB %s from SD: %s", filename, e)
    return list(sd_data)


def _load_reports_raw():
    """Load every stored report (including pending approval drafts).

    If the internal USB copy was wiped empty by a dirty remount, recover from the
    SD-card mirror and promote back to USB only when the stick is writable.
    """
    reports_path = _get_storage_path("reports.json")
    reports = _load_json_file(reports_path, default=[])
    if not isinstance(reports, list):
        reports = []
    reports = _recover_list_from_sd_if_usb_empty("reports.json", reports)
    if not isinstance(reports, list):
        reports = []
    return reports


def _normalize_report_type(report: Dict[str, Any]) -> str:
    """Canonical report type for list/filter (handles legacy rows missing top-level type)."""
    if not isinstance(report, dict):
        return "test"
    t = str(report.get("type") or "").strip().lower()
    if t in ("test", "validation", "calibration"):
        return t
    td = report.get("testData")
    if isinstance(td, dict):
        td_type = str(td.get("type") or "").strip().lower()
        if td_type in ("test", "validation", "calibration"):
            return td_type
        if td.get("calibrationSubtype"):
            return "calibration"
        if td.get("validationSubtype"):
            return "validation"
    if report.get("calibrationSubtype"):
        return "calibration"
    if report.get("validationSubtype"):
        return "validation"
    return t or "test"


def report_visible_in_list(report: Dict[str, Any]) -> bool:
    """Approved/aborted reports appear in Test/Validation/Calibration lists.

    Pending drafts stay hidden until Approve later → Unapproved, or full approval.
    """
    if not isinstance(report, dict):
        return False
    st = report.get("reportApprovalStatus")
    if st is None:
        return True
    norm = str(st).strip().lower()
    return norm in ("approved", "aborted")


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
            rt = _normalize_report_type(r)
            return st == "pending" and rt in ("test", "validation", "calibration")

        reports = [r for r in reports if _pending_approval_report(r)]
    elif filter_type and filter_type != "all":
        want = str(filter_type).strip().lower()
        reports = [r for r in reports if _normalize_report_type(r) == want]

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
    _mirror_critical_list("reports.json", reports)
    return report_id


def delete_report(report_id: int) -> bool:
    """Delete report by ID."""
    reports_path = _get_storage_path("reports.json")
    reports = _load_reports_raw()
    original_len = len(reports)
    reports = [r for r in reports if r.get("id") != report_id]
    if len(reports) < original_len:
        _save_json_file(reports_path, reports)
        _mirror_critical_list("reports.json", reports)
        return True
    return False


# =================== MEMBER OPERATIONS ==========================


def _members_mirror_path() -> pathlib.Path:
    return _app_root_storage_dir() / "members.json"


def _members_list_is_valuable(members) -> bool:
    """True when a members payload looks like real user data (not wiped/corrupt)."""
    if not isinstance(members, list) or not members:
        return False
    for m in members:
        if not isinstance(m, dict):
            continue
        un = str(m.get("username") or "").strip()
        if un and un.upper() != FACTORY_USERNAME.upper():
            return True
    return False


def _read_members_candidate(path: pathlib.Path):
    if not path or not path.exists():
        return None
    data = _load_json_file(path, default=None)
    if isinstance(data, list):
        return data
    return None


def _best_members_candidate(*candidates):
    """Pick the richest non-empty members list among candidates (USB / bak / SD mirror)."""
    best = None
    best_n = -1
    for data in candidates:
        if not _members_list_is_valuable(data):
            continue
        n = sum(
            1
            for m in data
            if isinstance(m, dict)
            and str(m.get("username") or "").strip().upper() != FACTORY_USERNAME.upper()
        )
        if n > best_n:
            best = data
            best_n = n
    return best if best is not None else []


def _sync_members_storage() -> None:
    """
    Keep members.json consistent on internal USB and APP_ROOT/storage.

    After VFAT power-loss, the USB copy can become 0 bytes while a bak or SD
    mirror still holds users — recover the valuable copy and re-mirror both.
    """
    canonical = _get_storage_path("members.json")
    mirror = _members_mirror_path()
    bak = canonical.with_suffix(canonical.suffix + ".bak")
    try:
        mirror.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    canon_data = _read_members_candidate(canonical)
    try:
        canon_size = canonical.stat().st_size if canonical.exists() else 0
    except OSError:
        canon_size = 0
    # Valid empty [] after factory reset must not be overwritten from bak/mirror.
    if canon_size > 0 and isinstance(canon_data, list) and not _members_list_is_valuable(canon_data):
        return
    bak_data = _read_members_candidate(bak)
    mirror_data = _read_members_candidate(mirror)
    best = _best_members_candidate(canon_data, bak_data, mirror_data)
    if not _members_list_is_valuable(best):
        return

    # Always rewrite both sides when recovery found a better list than the live file.
    if not _members_list_is_valuable(canon_data) or best is not canon_data:
        _save_json_file(canonical, best)
    if mirror.resolve() != canonical.resolve():
        if not _members_list_is_valuable(mirror_data) or best is not mirror_data:
            try:
                _save_json_file(mirror, best)
            except OSError as e:
                _log.error("members mirror write failed: %s", e)


def _load_members_raw() -> List[Dict[str, Any]]:
    """Load members with bak/mirror recovery only when the USB file is missing/corrupt.

    A readable empty list ``[]`` is a valid factory-reset result and must NOT be
    replaced from bak/mirror — that resurrected old users (and their fingerprint IDs).
    """
    canonical = _get_storage_path("members.json")
    mirror = _members_mirror_path()
    bak = canonical.with_suffix(canonical.suffix + ".bak")
    canon_data = _read_members_candidate(canonical)
    try:
        canon_size = canonical.stat().st_size if canonical.exists() else 0
    except OSError:
        canon_size = 0
    if canon_size > 0 and isinstance(canon_data, list):
        return list(canon_data)
    best = _best_members_candidate(
        canon_data,
        _read_members_candidate(bak),
        _read_members_candidate(mirror),
    )
    if _members_list_is_valuable(best):
        try:
            _save_json_file(canonical, best)
            if mirror.resolve() != canonical.resolve():
                _save_json_file(mirror, best)
        except OSError as e:
            _log.error("members auto-recover write failed: %s", e)
        return list(best)
    return list(canon_data) if isinstance(canon_data, list) else []


def _save_members_raw(members: List[Dict[str, Any]], allow_empty: bool = False) -> None:
    """Persist members to USB + SD mirror; refuse accidental empty wipe after power-loss.

    Intentional empty saves (factory reset) must pass ``allow_empty=True`` and also
    clear ``.bak`` so durability recovery cannot resurrect deleted users.
    """
    if not isinstance(members, list):
        members = []
    members_path = _get_storage_path("members.json")
    mirror = _members_mirror_path()
    bak = members_path.with_suffix(members_path.suffix + ".bak")
    if (not allow_empty) and (not _members_list_is_valuable(members)):
        existing = _load_members_raw()
        if _members_list_is_valuable(existing):
            _log.error(
                "refusing to overwrite members.json with empty/invalid list "
                "(keeping %s existing users)",
                sum(
                    1
                    for m in existing
                    if isinstance(m, dict)
                    and str(m.get("username") or "").strip().upper() != FACTORY_USERNAME.upper()
                ),
            )
            return
    keep_backup = not (allow_empty and not _members_list_is_valuable(members))
    _save_json_file(members_path, members, backup=keep_backup)
    if mirror.resolve() != members_path.resolve():
        try:
            mirror.parent.mkdir(parents=True, exist_ok=True)
            _save_json_file(mirror, members, backup=keep_backup)
        except OSError as e:
            _log.error("members mirror write failed: %s", e)
    # Intentional wipe: delete bak copies so durability recovery cannot restore old profiles.
    if allow_empty and not _members_list_is_valuable(members):
        for path in (
            bak,
            mirror.with_suffix(mirror.suffix + ".bak"),
            pathlib.Path(str(bak) + ".bak"),
            pathlib.Path(str(mirror) + ".bak"),
        ):
            try:
                if path.exists():
                    path.unlink()
            except OSError as e:
                _log.error("members bak wipe failed for %s: %s", path, e)


def wipe_members_storage() -> int:
    """Factory-reset wipe of all members copies (USB, bak, SD mirror). Returns prior count."""
    prior = _load_members_raw()
    n = len(prior) if isinstance(prior, list) else 0
    _save_members_raw([], allow_empty=True)
    # Remove stale wiped_/empty_ orphan files so they cannot confuse operators.
    for base in (_get_storage_path("members.json").parent, _app_root_storage_dir()):
        try:
            if not base.exists():
                continue
            for p in base.glob("members.json*"):
                name = p.name
                if name == "members.json":
                    continue
                if ".wiped_" in name or ".empty_" in name or name.endswith(".tmp"):
                    try:
                        p.unlink()
                    except OSError:
                        pass
        except OSError as e:
            _log.error("members orphan cleanup failed under %s: %s", base, e)
    # Verify no valuable copy remains; force rewrite if durability paths raced.
    canonical = _get_storage_path("members.json")
    bak = canonical.with_suffix(canonical.suffix + ".bak")
    leftover = _best_members_candidate(
        _read_members_candidate(canonical),
        _read_members_candidate(bak),
        _read_members_candidate(_members_mirror_path()),
    )
    if _members_list_is_valuable(leftover):
        _log.error("members still present after wipe — forcing empty rewrite")
        _save_members_raw([], allow_empty=True)
    return n


def list_members():
    """List all members. Excludes hidden factory user. Normalizes status/failedAttempts."""
    members = _load_members_raw()
    if not isinstance(members, list):
        members = []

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
    """Check factory headcount limits. Role-specific caps only for legacy fixed roles."""
    LEGACY_FIXED_ROLES_FOR_CAPS = {"admin", "supervisor", "qa", "user", "reviewer", "operator"}
    fs = get_factory_settings()
    max_users = int(fs.get("maxUsers") or 10)
    max_admins = int(fs.get("maxAdmins") or 2)
    max_supervisors = int(fs.get("maxSupervisors") or 3)
    max_qa = int(fs.get("maxQa") or 3)

    def _is_active(m):
        return str(m.get("status") or "active").strip().lower() != "disabled"

    def count_role(ms: List, r: str) -> int:
        return sum(1 for m in ms if _is_active(m) and str(m.get("role", "")).strip().lower() == r)

    active_members = [m for m in members if _is_active(m)]
    total = len(active_members)
    if existing_member and _is_active(existing_member):
        # Replacing an existing active member does not increase headcount.
        pass
    else:
        total += 1
    if total > max_users:
        raise ValueError("Your limit for users reached. Contact support for upgrade.")

    new_role = str(member_data.get("role", "") or "").strip().lower()
    if new_role not in LEGACY_FIXED_ROLES_FOR_CAPS:
        # User Group names are not Admin/QA/Supervisor/User — skip legacy role caps.
        return

    admins = count_role(members, "admin")
    supervisors = count_role(members, "supervisor")
    qa = count_role(members, "qa")

    if existing_member:
        old_role = str(existing_member.get("role", "")).strip().lower()
        if old_role == "admin":
            admins -= 1
        elif old_role == "supervisor":
            supervisors -= 1
        elif old_role == "qa":
            qa -= 1

    if new_role == "admin":
        admins += 1
    elif new_role == "supervisor":
        supervisors += 1
    elif new_role == "qa":
        qa += 1

    if admins > max_admins:
        raise ValueError("Your limit for admins reached. Contact support for upgrade.")
    if supervisors > max_supervisors:
        raise ValueError("Your limit for reviewers reached. Contact support for upgrade.")
    if qa > max_qa:
        raise ValueError("Your limit for QA reached. Contact support for upgrade.")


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
    """Return parsed password policy from factory settings."""
    fs = get_factory_settings()
    install_dt = _parse_installation_date(fs.get("installationDate"))
    try:
        period_days = int(fs.get("passwordResetPeriodDays"))
    except (TypeError, ValueError):
        period_days = 0
    if period_days < 1:
        period_days = 0
    enabled = bool(install_dt and period_days > 0)
    return {
        "enabled": enabled,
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
    Rolling password-expiry cycles anchored to installation date.

    First enforcement boundary: installationDate + periodDays
    (e.g. install 01-03 with 1 day => enforce from 01-04).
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
        first = anchor_day + timedelta(days=period_days)
        return {
            "expired": False,
            "reason": "before-anchor",
            "expiresOn": first.strftime("%Y-%m-%d"),
            "cycleStart": first.strftime("%Y-%m-%dT%H:%M:%S"),
            "nextCycleStart": first.strftime("%Y-%m-%dT%H:%M:%S"),
            "passwordLastChangedAt": plc_day.strftime("%Y-%m-%dT%H:%M:%S"),
            "periodDays": period_days,
            "cycleIndex": 0,
        }

    first_boundary = anchor_day + timedelta(days=period_days)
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
    }


def get_member_password_expiry_state(member: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Compute password expiry status for a non-factory member.
    Global rolling cycles: installationDate + N * periodDays (first boundary at +periodDays).
    """
    policy = get_password_policy_for_members()
    if not policy.get("enabled"):
        return {"expired": False, "reason": "policy-disabled"}
    anchor = policy.get("installationDate")
    period_days = int(policy.get("periodDays") or 0)
    now_dt = now or datetime.now()
    if not anchor or period_days < 1:
        return {"expired": False, "reason": "invalid-policy"}
    plc_dt = _parse_isoish_datetime(member.get("passwordLastChangedAt")) or _parse_isoish_datetime(
        member.get("createdAt")
    )
    if not plc_dt:
        plc_dt = datetime.min
    return _compute_password_cycle_state(anchor, period_days, plc_dt, now_dt)


def save_member(member_data: Dict[str, Any], acting_user_id: Optional[Any] = None) -> int:
    """Save member (create or update). Cannot create or modify factory user.

    acting_user_id: session member id when updating own profile (self password change clears mandatory reset).
    """
    username = str(member_data.get("username", "")).strip().upper()
    if username == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be created or modified.")
    members_path = _get_storage_path("members.json")
    members = _load_members_raw()
    if not isinstance(members, list):
        members = []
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
        _save_members_raw(members)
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
    _save_members_raw(members)
    return member_id


def delete_member(member_id: int) -> bool:
    """Delete member by ID. Cannot delete factory user."""
    members_path = _get_storage_path("members.json")
    members = _load_members_raw()
    if not isinstance(members, list):
        members = []
    member_to_delete = next((m for m in members if m.get("id") == member_id), None)
    if member_to_delete and str(member_to_delete.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be deleted.")
    original_len = len(members)
    members = [m for m in members if m.get("id") != member_id]
    if len(members) < original_len:
        _save_members_raw(members)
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
    members_path = _get_storage_path("members.json")
    members = _load_members_raw()
    if not isinstance(members, list):
        members = []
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
    """Find next available template id in [1, max_templates].

    Skips IDs still occupied on the R307 so a new enroll cannot reuse an old
    fingerprint that factory reset failed to erase.
    """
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
    try:
        import biometric_service as _bio
        for tid in _bio.list_occupied_template_ids(max_templates=max_templates) or []:
            try:
                used.add(int(tid))
            except (TypeError, ValueError):
                continue
    except Exception:
        pass
    for candidate in range(1, max_templates + 1):
        if candidate not in used:
            return candidate
    raise ValueError("No biometric template slots available.")


def resolve_enroll_template_id(
    member: Dict[str, Any],
    template_id_raw: Any = None,
    max_templates: int = 1000,
) -> int:
    """Reuse this member's existing sensor slot when re-enrolling; else next free id."""
    if template_id_raw is not None:
        tid = int(template_id_raw)
        if 1 <= tid <= max_templates:
            return tid
        raise ValueError("templateId must be between 1 and {}.".format(max_templates))
    existing = member.get("fingerprintTemplateId")
    if existing is not None:
        try:
            tid = int(existing)
            if 1 <= tid <= max_templates:
                return tid
        except (TypeError, ValueError):
            pass
    return get_next_fingerprint_template_id(max_templates=max_templates)


def _save_member_record(updated: Dict[str, Any]) -> None:
    """Internal helper to persist a single member record by id."""
    members_path = _get_storage_path("members.json")
    members = _load_members_raw()
    if not isinstance(members, list):
        members = []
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
    _save_members_raw(members)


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
    try:
        fa = int(m.get("failedAttempts") or 0)
    except (TypeError, ValueError):
        fa = 0
    fa += 1
    if fa >= MAX_FAILED_LOGIN_ATTEMPTS and status == "active":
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


_FACTORY_RESET_EMPTY_JSON = {
    "recipes.json": [],
    "reports.json": [],
    "members.json": [],
    "users.json": [],
    "userGroups.json": [],
}
_FACTORY_RESET_DELETE_FILES = (
    "members.json.bak",
    "userGroups.json.bak",
    "recipes.json.bak",
    "reports.json.bak",
    "users.json.bak",
    "test_run.json",
    "test_run.json.bak",
    "datetime.json",
    "current_user.json",
    "currentUser.json",
    "session_power_audit_pending.json",
    "app_clean_stop.flag",
    "audit_entries.json",
    "audit_log.json",
    "audit_export.json",
    "report_export_schedule.json",
    "audit_export_schedule.json",
)
_FACTORY_IDENTITY_KEYS = (
    "companyName",
    "companyLocation",
    "serialNo",
    "modelNo",
    "instrumentId",
    "installationDate",
    "installedBy",
    "firmware",
    "loadCellRange",
)


def _unique_paths(paths: List[pathlib.Path]) -> List[pathlib.Path]:
    seen = set()
    out: List[pathlib.Path] = []
    for raw in paths:
        p = pathlib.Path(raw)
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _internal_usb_root() -> pathlib.Path:
    return pathlib.Path(os.environ.get("INTERNAL_USB_PATH", "/media/usb_internal"))


def _app_root_path() -> pathlib.Path:
    raw = (_config.get("APP_ROOT") if _config else None) or os.environ.get("APP_ROOT") or "/opt/kiosk"
    return pathlib.Path(raw)


def all_known_storage_dirs() -> List[pathlib.Path]:
    """Every storage tree that may hold hardness JSON (internal USB + SD mirror)."""
    dirs: List[pathlib.Path] = []
    if _storage_dir is not None:
        dirs.append(_storage_dir)
    dirs.append(_app_root_storage_dir())
    usb = _internal_usb_root()
    dirs.append(usb / "storage")
    configured = (_config.get("STORAGE_DIR") if _config else None) or os.environ.get("STORAGE_DIR")
    if configured:
        dirs.append(pathlib.Path(configured))
    return _unique_paths(dirs)


def all_known_reports_dirs() -> List[pathlib.Path]:
    """Every reports tree (internal USB + APP_ROOT) that may retain PDF/text artifacts."""
    dirs: List[pathlib.Path] = []
    if _reports_dir is not None:
        dirs.append(_reports_dir)
    app_root = _app_root_path()
    dirs.append(app_root / "reports")
    dirs.append(_internal_usb_root() / "reports")
    for raw in (
        os.environ.get("REPORTS_DIR"),
        (_config.get("REPORTS_DIR") if _config else None),
    ):
        if raw:
            dirs.append(pathlib.Path(raw))
    return _unique_paths(dirs)


def all_known_audit_db_dirs() -> List[pathlib.Path]:
    """Every audit SQLite directory (USB sibling db/ + APP_ROOT/db)."""
    dirs: List[pathlib.Path] = []
    app_root = _app_root_path()
    dirs.append(app_root / "db")
    dirs.append(_internal_usb_root() / "db")
    for raw in (
        os.environ.get("AUDIT_DB_DIR"),
        (_config.get("AUDIT_DB_DIR") if _config else None),
    ):
        if raw:
            dirs.append(pathlib.Path(raw))
    # Sibling of each storage tree (audit_service default layout).
    for storage_dir in all_known_storage_dirs():
        dirs.append(storage_dir.parent / "db")
    return _unique_paths(dirs)


def _nonempty_factory_text(value: Any) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    if not text:
        return False
    return text.upper() not in ("N/A", "NA", "--")


def _factory_identity_score(data: Dict[str, Any]) -> int:
    if not isinstance(data, dict):
        return -1
    return sum(10 for key in _FACTORY_IDENTITY_KEYS if _nonempty_factory_text(data.get(key)))


def _collect_factory_settings_to_preserve() -> Dict[str, Any]:
    """Keep entered factory identity (name, serial, model, etc.) across reset."""
    copies: List[Dict[str, Any]] = []
    for root in all_known_storage_dirs():
        path = root / "factorySettings.json"
        data = _load_json_file(path, default={})
        if isinstance(data, dict) and data:
            copies.append(dict(data))
    live = get_factory_settings()
    if isinstance(live, dict) and live:
        copies.append(dict(live))
    if not copies:
        return {}
    merged: Dict[str, Any] = {}
    for copy in sorted(copies, key=_factory_identity_score):
        merged.update(copy)
    for copy in sorted(copies, key=_factory_identity_score, reverse=True):
        for key in _FACTORY_IDENTITY_KEYS:
            if _nonempty_factory_text(copy.get(key)) and not _nonempty_factory_text(merged.get(key)):
                merged[key] = str(copy.get(key)).strip()
    return merged


def _wipe_storage_tree(storage_dir: pathlib.Path, preserved_settings: Dict[str, Any], stats: Dict[str, int]) -> None:
    """Empty operational JSON on one storage root; keep/rewrite factorySettings only."""
    if not storage_dir.is_dir():
        try:
            storage_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
    for name, empty in _FACTORY_RESET_EMPTY_JSON.items():
        path = storage_dir / name
        before = _load_json_file(path, default=[]) if path.is_file() else []
        if name == "recipes.json" and isinstance(before, list):
            stats["recipes"] += len(before)
        elif name == "reports.json" and isinstance(before, list):
            stats["reports"] += len(before)
        elif name == "members.json" and isinstance(before, list):
            stats["members"] += len(before)
        try:
            _save_json_file(path, empty, backup=False)
        except OSError as e:
            _log.error("factory reset: failed to empty %s: %s", path, e)
        bak = path.with_suffix(path.suffix + ".bak")
        try:
            if bak.is_file():
                bak.unlink()
        except OSError:
            pass
    try:
        for bak in storage_dir.glob("*.json.bak"):
            try:
                bak.unlink()
            except OSError:
                pass
        for orphan in storage_dir.glob("*.json*"):
            name = orphan.name
            if ".wiped_" in name or ".empty_" in name or name.endswith(".tmp"):
                try:
                    orphan.unlink()
                except OSError:
                    pass
    except OSError:
        pass
    for name in _FACTORY_RESET_DELETE_FILES:
        path = storage_dir / name
        if path.is_file():
            try:
                path.unlink()
                stats["storageFiles"] += 1
            except Exception:
                pass
    if preserved_settings:
        try:
            _save_json_file(storage_dir / "factorySettings.json", preserved_settings, backup=False)
        except OSError as e:
            _log.error("factory reset: failed to rewrite factorySettings in %s: %s", storage_dir, e)


def _wipe_reports_tree(reports_dir: pathlib.Path, stats: Dict[str, int]) -> None:
    if not reports_dir.is_dir():
        return
    for f in list(reports_dir.iterdir()):
        if f.is_file():
            try:
                f.unlink()
                stats["reportFiles"] += 1
            except Exception:
                pass


def _wipe_export_staging_dir() -> int:
    """Clear local export staging (not external customer pendrives)."""
    removed = 0
    candidates = [
        _app_root_path() / "export",
        pathlib.Path(os.environ.get("EXPORT_USB_PATH", "")) if os.environ.get("EXPORT_USB_PATH") else None,
    ]
    for export_dir in candidates:
        if export_dir is None or not export_dir.is_dir():
            continue
        # Never wipe a mounted external USB root — only app staging under APP_ROOT/export
        # or an explicit EXPORT_USB_PATH that is inside APP_ROOT / not /media.
        try:
            resolved = export_dir.resolve()
        except OSError:
            resolved = export_dir
        resolved_s = str(resolved)
        if resolved_s.startswith("/media/") and "/usb_internal" not in resolved_s:
            continue
        for f in list(export_dir.rglob("*")):
            if f.is_file():
                try:
                    f.unlink()
                    removed += 1
                except Exception:
                    pass
    return removed


def clear_report_export_schedule() -> None:
    """Remove pending report export purge schedule (factory reset)."""
    for storage_dir in all_known_storage_dirs():
        path = storage_dir / REPORT_EXPORT_SCHEDULE_FILE
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass


def factory_reset() -> Dict[str, Any]:
    """Delete all operational data on every known storage tree.

    Clears reports/recipes/users on internal USB **and** SD mirrors so recovery
    helpers cannot resurrect emptied USB lists. Preserves factorySettings.json only.
    """
    preserved_settings = _collect_factory_settings_to_preserve()
    stats = {
        "recipes": 0,
        "reports": 0,
        "members": 0,
        "reportFiles": 0,
        "storageFiles": 0,
        "storageRoots": 0,
        "reportRoots": 0,
        "exportFiles": 0,
    }
    clear_report_export_schedule()
    # Prefer the dedicated members wipe first (USB + SD + bak semantics).
    try:
        stats["members"] = wipe_members_storage()
    except Exception as e:
        _log.error("factory reset: wipe_members_storage failed: %s", e)

    for storage_dir in all_known_storage_dirs():
        _wipe_storage_tree(storage_dir, preserved_settings, stats)
        stats["storageRoots"] += 1

    # Extra safety: force empty lists on both USB and SD so SD→USB recovery
    # cannot bring reports/recipes/members back after reset.
    for filename in ("reports.json", "recipes.json", "members.json", "userGroups.json"):
        for storage_dir in all_known_storage_dirs():
            path = storage_dir / filename
            try:
                storage_dir.mkdir(parents=True, exist_ok=True)
                _save_json_file(path, [], backup=False)
                bak = path.with_suffix(path.suffix + ".bak")
                if bak.is_file():
                    bak.unlink()
            except OSError as e:
                _log.error("factory reset: force-empty %s failed: %s", path, e)

    for reports_dir in all_known_reports_dirs():
        _wipe_reports_tree(reports_dir, stats)
        stats["reportRoots"] += 1

    stats["exportFiles"] = _wipe_export_staging_dir()

    clear_current_user()
    delete_session_power_audit_pending()

    # Drop APP_ROOT checkpoint mirror used after USB power-loss.
    mirror_checkpoint = _app_root_path() / "storage" / "test_run.json"
    if mirror_checkpoint.is_file():
        try:
            mirror_checkpoint.unlink()
            stats["storageFiles"] += 1
        except Exception:
            pass

    if preserved_settings:
        try:
            save_factory_settings(preserved_settings)
        except Exception as e:
            _log.error("factory reset: save_factory_settings failed: %s", e)
        saved = get_factory_settings()
        for storage_dir in all_known_storage_dirs():
            try:
                storage_dir.mkdir(parents=True, exist_ok=True)
                _save_json_file(storage_dir / "factorySettings.json", saved, backup=False)
            except Exception:
                pass

    return {
        "deleted": stats,
        "preservedFactorySettings": bool(preserved_settings),
        "factorySettings": dict(get_factory_settings() if preserved_settings else {}),
        "auditDbDirs": [str(p) for p in all_known_audit_db_dirs()],
        "storageDirs": [str(p) for p in all_known_storage_dirs()],
        "reportsDirs": [str(p) for p in all_known_reports_dirs()],
    }


# =================== FACTORY SETTINGS ==========================


def get_factory_settings() -> Dict[str, Any]:
    """Get factory settings."""
    settings_path = _get_storage_path("factorySettings.json")
    settings = _load_json_file(settings_path, default={})
    if not isinstance(settings, dict):
        settings = {}
    return _normalize_factory_settings_dict(settings)


def save_factory_settings(settings: Dict[str, Any]):
    """Save factory settings with validation. Merges with existing file; keeps hardness loadCellRange."""
    lcr = settings.get("loadCellRange")
    if lcr is not None:
        try:
            lcr = int(lcr)
        except (TypeError, ValueError):
            lcr = 500
        if lcr not in (300, 500, 800):
            lcr = 500
        settings = dict(settings)
        settings["loadCellRange"] = lcr

    if not isinstance(settings, dict):
        settings = {}
    merged = dict(get_factory_settings())
    merged.update(settings)
    merged = _normalize_factory_settings_dict(merged)
    if "loadCellRange" in settings:
        merged["loadCellRange"] = settings["loadCellRange"]
    settings_path = _get_storage_path("factorySettings.json")
    _save_json_file(settings_path, merged)
    # Keep APP_ROOT mirror in sync so power-loss recovery never reloads a stale copy.
    try:
        mirror = _factory_settings_mirror_path()
        if mirror.resolve() != settings_path.resolve():
            _save_json_file(mirror, merged)
    except OSError:
        pass


# =================== SESSION ==========================


def save_current_user(user: Dict[str, Any]):
    """Save current logged-in user session (in-memory + disk). Disk failures do not drop the session."""
    global _current_user
    with _session_write_lock:
        _current_user = dict(user) if user else None
        if not _current_user:
            return
        session_path = _get_storage_path("current_user.json")
        try:
            _save_json_file(session_path, _current_user)
        except OSError as e:
            # Preview/RBAC refresh must not fail the whole request if VFAT is busy.
            print("[data_service] warning: could not persist current_user.json: {}".format(e))


def get_current_user() -> Optional[Dict[str, Any]]:
    """Get current logged-in user."""
    global _current_user
    if isinstance(_current_user, dict) and _current_user:
        return _current_user
    session_path = _get_storage_path("current_user.json")
    loaded = _load_json_file(session_path, default=None)
    # Only a real user object counts — never [], "", or other JSON leftovers.
    # (VFAT + older _load_json_file(default=None)->[] caused empty-list "sessions"
    # that the UI treated as logged-in because [] is truthy in JavaScript.)
    if isinstance(loaded, dict) and (loaded.get("username") or loaded.get("name")):
        _current_user = loaded
    else:
        _current_user = None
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
    save_current_user(updated)
    return updated


def clear_current_user():
    """Clear current user session."""
    global _current_user
    with _session_write_lock:
        _current_user = None
        session_path = _get_storage_path("current_user.json")
        for path in (session_path, session_path.with_suffix(session_path.suffix + ".bak")):
            if path.exists():
                try:
                    path.unlink()
                except Exception:
                    pass
        try:
            parent = session_path.parent
            for p in parent.glob(session_path.name + ".*.tmp"):
                try:
                    p.unlink()
                except OSError:
                    pass
        except OSError:
            pass


_SESSION_POWER_AUDIT_PENDING = "session_power_audit_pending.json"
_APP_CLEAN_STOP_FLAG = "app_clean_stop.flag"


def write_session_power_audit_pending(user: Dict[str, Any]):
    """Mark an open logged-in session for unclean-shutdown detection on next process start.

    Also clears any leftover clean-stop flag from a prior logout/restart so a new
    login starts an unclean-detectable session (otherwise a later power cut would
    be misclassified as a clean stop).
    """
    # New open session invalidates any prior clean-stop marker.
    try:
        consume_app_clean_stop_flag()
    except Exception:
        pass
    path = _get_storage_path(_SESSION_POWER_AUDIT_PENDING)
    payload = {
        "username": (user.get("username") or user.get("name") or "").strip(),
        "role": (user.get("role") or "").strip(),
        "ts_ms": int(datetime.now().timestamp() * 1000),
    }
    if isinstance(user, dict) and user.get("powerAuditLogged"):
        payload["powerAuditLogged"] = True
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


def touch_app_clean_stop_flag():
    """Mark a clean application shutdown (best-effort; used to avoid false power-interruption audits).

    Never write the flag while a recoverable mid-test checkpoint exists — a service
    restart or logout must not suppress power-cut report recovery on the next boot.
    """
    try:
        cp = get_test_run_data()
        if _test_run_checkpoint_is_valuable(cp):
            phase = str(cp.get("_checkpointPhase") or "").strip().lower()
            if phase in ("running", "awaiting-approval") or cp.get("status") in ("running", "pending"):
                _log.info("Skipping clean-stop flag; recoverable test checkpoint present")
                return
    except Exception:
        pass
    path = _get_storage_path(_APP_CLEAN_STOP_FLAG)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except Exception:
        pass


# =================== TEST RUN DATA ==========================


def _test_run_mirror_path() -> pathlib.Path:
    return _app_root_storage_dir() / "test_run.json"


def _test_run_checkpoint_is_valuable(data) -> bool:
    """True when checkpoint JSON looks like an in-progress / recoverable run."""
    if not isinstance(data, dict) or not data:
        return False
    rtype = str(data.get("type") or "").strip().lower()
    if rtype in ("test", "validation", "calibration"):
        return True
    if data.get("_checkpointPhase") or data.get("_pendingReportId") is not None:
        return True
    if data.get("measurements") or data.get("testData") or data.get("productName"):
        return True
    return bool(data.get("recipeId") or data.get("recipe") or data.get("testStartTime"))


def _read_test_run_candidate(path: pathlib.Path) -> Dict[str, Any]:
    if not path or not path.exists():
        return {}
    data = _load_json_file(path, default={})
    return data if isinstance(data, dict) else {}


def save_test_run_data(test_data: Dict[str, Any]):
    """Save in-progress test checkpoint to USB + APP_ROOT mirror (VFAT-durable)."""
    payload = dict(test_data or {}) if isinstance(test_data, dict) else {}
    test_path = _get_storage_path("test_run.json")
    _save_json_file(test_path, payload)
    mirror = _test_run_mirror_path()
    try:
        if mirror.resolve() != test_path.resolve():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            _save_json_file(mirror, payload)
    except OSError as e:
        _log.error("test_run mirror write failed: %s", e)


def get_test_run_data() -> Dict[str, Any]:
    """Load checkpoint; recover from .bak / APP_ROOT mirror if USB was wiped empty."""
    test_path = _get_storage_path("test_run.json")
    mirror = _test_run_mirror_path()
    bak = test_path.with_suffix(test_path.suffix + ".bak")
    canon = _read_test_run_candidate(test_path)
    if _test_run_checkpoint_is_valuable(canon):
        return canon
    candidates = (
        canon,
        _read_test_run_candidate(bak),
        _read_test_run_candidate(mirror),
        _read_test_run_candidate(mirror.with_suffix(mirror.suffix + ".bak")),
    )
    best = {}
    best_score = -1
    for data in candidates:
        if not _test_run_checkpoint_is_valuable(data):
            continue
        # Prefer the freshest checkpoint stamp / longest elapsed run.
        score = 0
        try:
            score = int(data.get("durationSeconds") or 0)
        except (TypeError, ValueError):
            score = 0
        stamp = str(data.get("_checkpointAt") or data.get("testEndTime") or "")
        score = score * 1000 + len(stamp)
        if score >= best_score:
            best = data
            best_score = score
    if _test_run_checkpoint_is_valuable(best):
        try:
            _save_json_file(test_path, best)
            if mirror.resolve() != test_path.resolve():
                _save_json_file(mirror, best)
        except OSError as e:
            _log.error("test_run auto-recover write failed: %s", e)
        return best
    return canon if isinstance(canon, dict) else {}


def clear_test_run_data() -> None:
    """Remove in-progress test run checkpoint (USB, bak, and APP_ROOT mirror)."""
    test_path = _get_storage_path("test_run.json")
    mirror = _test_run_mirror_path()
    for path in (
        test_path,
        test_path.with_suffix(test_path.suffix + ".bak"),
        mirror,
        mirror.with_suffix(mirror.suffix + ".bak"),
    ):
        try:
            if path.exists():
                path.unlink()
        except Exception:
            pass


# =================== REPORT EXPORT SCHEDULE (24h purge) ==========================

REPORT_EXPORT_SCHEDULE_FILE = "report_export_schedule.json"
REPORT_EXPORT_PURGE_AFTER_MS = 24 * 60 * 60 * 1000


def _report_export_schedule_path() -> pathlib.Path:
    return _get_storage_path(REPORT_EXPORT_SCHEDULE_FILE)


def read_report_export_schedule() -> List[Dict[str, Any]]:
    path = _report_export_schedule_path()
    if not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def write_report_export_schedule(batches: List[Dict[str, Any]]) -> None:
    path = _report_export_schedule_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(batches, f, indent=2, ensure_ascii=False)


def stage_report_export(report_ids: List[int], exporter_username: str, approver_username: str) -> Dict[str, Any]:
    import secrets
    import time
    ids = []
    for rid in report_ids or []:
        try:
            n = int(rid)
            if n > 0:
                ids.append(n)
        except (TypeError, ValueError):
            continue
    batch_id = secrets.token_hex(8)
    batch = {
        "id": batch_id,
        "reportIds": ids,
        "exporterUsername": (exporter_username or "").strip(),
        "approverUsername": (approver_username or "").strip(),
        "stagedAt": int(time.time() * 1000),
        "confirmedAt": None,
        "purged": False,
    }
    batches = read_report_export_schedule()
    batches.append(batch)
    write_report_export_schedule(batches)
    return batch


def confirm_report_export_batch(batch_id: str) -> Optional[Dict[str, Any]]:
    import time
    batches = read_report_export_schedule()
    found = None
    for b in batches:
        if str(b.get("id")) == str(batch_id):
            b["confirmedAt"] = int(time.time() * 1000)
            found = b
            break
    if found:
        write_report_export_schedule(batches)
    return found




def reject_report_export_pending(export_id: str):
    """Operator reported USB unsuccessful: drop unconfirmed staged batch (no purge)."""
    want = str(export_id or "").strip()
    if not want:
        return None
    batches = read_report_export_schedule()
    found = None
    kept = []
    for b in batches:
        if str(b.get("id") or "").strip() == want and not b.get("confirmedAt"):
            found = dict(b)
            continue
        kept.append(b)
    if found is not None:
        write_report_export_schedule(kept)
    return found


def confirm_report_export_verified(export_id: str) -> Optional[Dict[str, Any]]:
    """Operator confirmed USB PDFs OK: start 24h retention (confirm batch)."""
    confirmed = confirm_report_export_batch(export_id)
    if not confirmed:
        return None
    import time
    confirmed_ms = int(confirmed.get("confirmedAt") or int(time.time() * 1000))
    purge_ms = confirmed_ms + int(REPORT_EXPORT_PURGE_AFTER_MS)
    return {
        "export_id": str(confirmed.get("id") or export_id),
        "report_ids": list(confirmed.get("reportIds") or []),
        "exported_by": {"username": confirmed.get("exporterUsername") or ""},
        "approved_by": {"username": confirmed.get("approverUsername") or ""},
        "confirmed_at_ms": confirmed_ms,
        "purge_at_ms": purge_ms,
    }


def purge_report_files(report_id: int, reports_dir: pathlib.Path) -> None:
    """Remove PDF and text artifacts for a report id."""
    rid = int(report_id)
    patterns = [
        reports_dir / "report_{}.pdf".format(rid),
        reports_dir / "report_{}_a4.txt".format(rid),
        reports_dir / "report_{}_thermal.txt".format(rid),
    ]
    for p in patterns:
        try:
            if p.exists():
                p.unlink()
        except Exception:
            pass


def purge_due_report_exports(reports_dir: pathlib.Path, now_ms: Optional[int] = None) -> int:
    """Purge exported reports 24h after confirm. Returns count of reports removed."""
    import time
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    batches = read_report_export_schedule()
    if not batches:
        return 0
    total_removed = 0
    changed = False
    for b in batches:
        if b.get("purged"):
            continue
        confirmed = b.get("confirmedAt")
        if not confirmed:
            continue
        try:
            confirmed_ms = int(confirmed)
        except (TypeError, ValueError):
            continue
        if now_ms - confirmed_ms < REPORT_EXPORT_PURGE_AFTER_MS:
            continue
        for rid in b.get("reportIds") or []:
            try:
                rid_int = int(rid)
            except (TypeError, ValueError):
                continue
            if delete_report(rid_int):
                total_removed += 1
            purge_report_files(rid_int, reports_dir)
        b["purged"] = True
        b["purgedAt"] = now_ms
        changed = True
    if changed:
        write_report_export_schedule(batches)
    return total_removed
