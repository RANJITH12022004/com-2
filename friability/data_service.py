#!/usr/bin/env python3
"""
data_service.py - Data storage and management service for Friability Tester
Handles CRUD for recipes, reports, members, and factory settings.
All data stored as JSON files under STORAGE_DIR.
"""

import fcntl
import hashlib
import hmac
import json
import logging
import os
import pathlib
import secrets
import threading
from datetime import datetime, timedelta
from typing import Optional, Dict, List, Any

import rbac_service

_log = logging.getLogger(__name__)
_logger = _log

_config = {}
_storage_dir = None
_reports_dir = None
_current_user = None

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
    if not filepath.exists():
        return default
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if data is not None else default
    except Exception:
        return default


_json_write_lock = threading.Lock()
_json_tmp_seq = 0

_NEVER_EMPTY_OVERWRITE = frozenset({"members.json", "factorySettings.json"})


def _is_empty_payload(data) -> bool:
    if data is None:
        return True
    if isinstance(data, (list, dict, str, bytes)) and len(data) == 0:
        return True
    return False


def _has_protected_records(data) -> bool:
    if isinstance(data, list):
        return len(data) > 0
    if isinstance(data, dict):
        return len(data) > 0
    return False


def _members_biometric_link_count(members) -> int:
    if not isinstance(members, list):
        return 0
    n = 0
    for m in members:
        if not isinstance(m, dict):
            continue
        t = m.get("fingerprintTemplateId")
        if t in (None, "", 0, "0"):
            continue
        try:
            if int(t) > 0:
                n += 1
        except (TypeError, ValueError):
            continue
    return n


def _mirror_members_safety_copy(raw: bytes) -> None:
    """Best-effort ext4 safety copy; never invent users."""
    try:
        if not raw or not raw.strip():
            return
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, list) or len(data) < 1:
            return
        dest = _app_root_storage_dir() / "safety" / "members.safety.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = raw if raw.endswith(b"\n") else raw + b"\n"
        tmp = dest.parent / ("w{}-safety.tmp".format(os.getpid()))
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, dest)
    except Exception:
        _logger.exception("members safety mirror failed")



def _save_json_file(filepath: pathlib.Path, data, allow_empty: bool = False):
    """Replace JSON in place. Never truncate the destination first (FAT power loss leaves a 0-byte file)."""
    _save_json_file_durable(filepath, data, allow_empty=allow_empty)


def _save_json_file_durable(filepath: pathlib.Path, data, allow_empty: bool = False):
    """Atomic replace + fsync so sudden power loss keeps the last complete JSON file.

    Each write uses its own temp name. Sharing one test_run.json.tmp across the
    overlapping checkpoint requests from the kiosk UI deletes the temp file
    before replace and leaves a 0-byte checkpoint, which power-cut recovery skips.

    ``allow_empty=True`` is only for intentional factory-reset wipes. Normal
    saves still refuse empty members/factorySettings overwrites (NEVER_EMPTY).
    """
    filepath = pathlib.Path(filepath)
    filepath.parent.mkdir(parents=True, exist_ok=True)
    # Refuse wiping protected CFR stores (members) with empty payloads — unless factory reset.
    if (not allow_empty) and filepath.name in _NEVER_EMPTY_OVERWRITE and _is_empty_payload(data):
        existing = _load_json_file(filepath, default=None)
        if _has_protected_records(existing):
            raise ValueError("Refusing to erase {} on USB (CFR store)".format(filepath.name))
    if (not allow_empty) and filepath.name == "members.json" and isinstance(data, list):
        existing = _load_json_file(filepath, default=None)
        old_links = _members_biometric_link_count(existing)
        new_links = _members_biometric_link_count(data)
        if isinstance(existing, list) and len(existing) > 0 and len(data) == 0:
            raise ValueError("Refusing empty members.json overwrite (CFR store)")
        if old_links > 0 and new_links == 0 and len(data) > 0:
            raise ValueError(
                "Refusing members.json write that clears all biometric links (had {}, now 0)".format(old_links)
            )
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    if not payload:
        raise ValueError("Refusing to replace {} with empty JSON".format(filepath.name))
    if not payload.endswith("\n"):
        payload += "\n"
    global _json_tmp_seq
    with _json_write_lock:
        _json_tmp_seq += 1
        # Plain names. A temp name that looks like the destination can share a FAT
        # short-name entry, and unlinking that temp then deletes the saved file.
        tmp_path = filepath.parent / "w{}-{}.tmp".format(os.getpid(), _json_tmp_seq)
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, filepath)
            if not filepath.is_file() or filepath.stat().st_size <= 0:
                raise OSError("JSON replace left {} empty".format(filepath.name))
            if filepath.name == "members.json":
                try:
                    _mirror_members_safety_copy(payload.encode("utf-8"))
                except Exception:
                    _logger.exception("post-write members safety mirror failed")
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        try:
            dir_fd = os.open(str(filepath.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass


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


def save_recipe(recipe_data: Dict[str, Any]) -> int:
    """Save recipe (create or update). Enforces maxRecipes from factory settings."""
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

    if recipe_id and is_update:
        for i, r in enumerate(recipes):
            if _norm_recipe_id(r.get("id")) == recipe_id:
                recipes[i] = recipe_data
                _save_json_file(recipes_path, recipes)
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
    return recipe_id


def delete_recipe(recipe_id: int) -> bool:
    """Delete recipe by ID."""
    recipes_path = _get_storage_path("recipes.json")
    recipes = list_recipes()
    original_len = len(recipes)
    recipes = [r for r in recipes if r.get("id") != recipe_id]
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


def restore_disabled_recipe(recipe_id: int) -> Optional[Dict[str, Any]]:
    """Move a recipe from disabled_recipes.json back to active recipes.json.

    Preserves the archived record fields; clears disable metadata. Does not
    invent recipe content. Returns the restored recipe or None if missing.
    """
    rid = _norm_recipe_id(recipe_id)
    if rid is None:
        return None
    path = _get_storage_path("disabled_recipes.json")
    disabled = list_disabled_recipes()
    entry = None
    remaining = []
    for d in disabled:
        if _norm_recipe_id(d.get("id")) == rid:
            entry = dict(d)
        else:
            remaining.append(d)
    if entry is None:
        return None
    # Refuse restore if an active recipe already uses this id (no overwrite).
    for r in list_recipes():
        if _norm_recipe_id(r.get("id")) == rid:
            raise ValueError("Cannot enable recipe: an active recipe already uses this id.")
    for key in (
        "disabledAt",
        "disabledBy",
        "disabledByUsername",
        "disableApprovedBy",
        "disableApprovedByUsername",
        "disableApprovalRemarks",
        "enableApprovedBy",
        "enableApprovedByUsername",
        "enableApprovalRemarks",
    ):
        entry.pop(key, None)
    entry["id"] = rid
    entry["status"] = "active"
    recipes_path = _get_storage_path("recipes.json")
    recipes = list_recipes()
    recipes.append(entry)
    _save_json_file(recipes_path, recipes)
    _save_json_file(path, remaining)
    return entry


def enable_recipe(recipe_id: int) -> Optional[Dict[str, Any]]:
    """Compatibility alias used by enable API (hardness parity)."""
    return restore_disabled_recipe(recipe_id)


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


def _load_reports_raw():
    """Load every stored report (including pending approval drafts)."""
    reports_path = _get_storage_path("reports.json")
    reports = _load_json_file(reports_path, default=[])
    if not isinstance(reports, list):
        reports = []
    return reports


def report_visible_in_list(report: Dict[str, Any]) -> bool:
    """Approved reports and power-loss aborted reports appear in the reports list.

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
            rt = str(r.get("type") or "").strip().lower()
            return st == "pending" and rt in ("test", "validation")

        reports = [r for r in reports if _pending_approval_report(r)]
    elif filter_type and filter_type != "all":
        reports = [r for r in reports if r.get("type") == filter_type]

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
    members_path = _get_storage_path("members.json")
    members = _load_json_file(members_path, default=[])
    if not isinstance(members, list):
        members = []
    # If USB members wiped empty, prefer safety mirror (never invent users).
    if len(members) == 0:
        try:
            safety = _app_root_storage_dir() / "safety" / "members.safety.json"
            if safety.is_file() and safety.stat().st_size > 2:
                recovered = _load_json_file(safety, default=[])
                if isinstance(recovered, list) and len(recovered) > 0:
                    members = recovered
                    _logger.warning(
                        "members.json empty on storage; using safety mirror (%s users)",
                        len(members),
                    )
                    try:
                        _save_json_file_durable(members_path, members)
                    except Exception:
                        _logger.exception("failed restoring members.json from safety mirror")
        except Exception:
            _logger.exception("members safety recovery failed")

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


def _device_wall_now() -> datetime:
    """Kiosk wall clock. Falls back to the OS clock if the RTC cannot be read."""
    try:
        import rtc_service

        dt = rtc_service.read_rtc_wall_datetime()
        if dt is not None:
            if getattr(dt, "tzinfo", None) is not None:
                dt = dt.replace(tzinfo=None)
            return dt
    except Exception:
        pass
    now_dt = datetime.now()
    if now_dt.tzinfo is not None:
        now_dt = now_dt.replace(tzinfo=None)
    return now_dt


def _password_changed_local(member: Dict[str, Any]) -> datetime:
    """Local wall time of the last password change (UTC stamps converted to local)."""
    raw = member.get("passwordLastChangedAt") or member.get("createdAt")
    s = str(raw or "").strip()
    if not s:
        return datetime.min
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return datetime.min
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def get_member_password_expiry_state(member: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Compute password expiry for a non-factory member.

    Boundaries repeat from the installation date:
    installationDate + k * passwordResetPeriodDays.
    The active boundary is the latest one on or before today.
    The password is expired when that boundary exists and the last change
    is before it.
    """
    policy = get_password_policy_for_members()
    if not policy.get("enabled"):
        return {"expired": False, "reason": "policy-disabled"}
    anchor = policy.get("installationDate")
    period_days = int(policy.get("periodDays") or 0)
    now_dt = now or _device_wall_now()
    if now_dt.tzinfo is not None:
        now_dt = now_dt.replace(tzinfo=None)
    if not anchor or period_days < 1:
        return {"expired": False, "reason": "invalid-policy"}
    anchor_day = anchor.replace(hour=0, minute=0, second=0, microsecond=0)
    today = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if today < anchor_day:
        return {"expired": False, "reason": "before-anchor"}
    elapsed_days = (today - anchor_day).days
    cycles = elapsed_days // period_days
    if cycles < 1:
        return {
            "expired": False,
            "reason": "before-first-boundary",
            "periodDays": period_days,
        }
    boundary = anchor_day + timedelta(days=cycles * period_days)
    plc_dt = _password_changed_local(member)
    expired = plc_dt < boundary
    return {
        "expired": bool(expired),
        "expiresOn": boundary.strftime("%Y-%m-%d"),
        "cycleStart": boundary.strftime("%Y-%m-%dT%H:%M:%S"),
        "passwordLastChangedAt": plc_dt.strftime("%Y-%m-%dT%H:%M:%S") if plc_dt != datetime.min else "",
        "periodDays": period_days,
    }


def save_member(member_data: Dict[str, Any], acting_user_id: Optional[Any] = None) -> int:
    """Save member (create or update). Cannot create or modify factory user.

    acting_user_id: session member id when updating own profile (self password change clears mandatory reset).
    """
    username = str(member_data.get("username", "")).strip().upper()
    if username == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be created or modified.")
    members_path = _get_storage_path("members.json")
    members = _load_json_file(members_path, default=[])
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
    members = _load_json_file(members_path, default=[])
    if not isinstance(members, list):
        members = []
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
    members_path = _get_storage_path("members.json")
    members = _load_json_file(members_path, default=[])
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
    members = _load_json_file(members_path, default=[])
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
    _save_json_file(members_path, members)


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
    if fa >= 3 and status == "active":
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
    """Reactivate a locked account and require a password reset on next login."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    m["status"] = "active"
    # Clear lockout counter so the next wrong password does not instantly re-lock.
    m["failedAttempts"] = 0
    # Force password reset before the user can use the app again.
    m["mustChangePassword"] = True
    current_password = str(m.get("password") or "")
    if current_password:
        _set_creation_password_commitment(m, current_password)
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
    """Set member status to active. Preserves failedAttempts."""
    m = get_member(member_id)
    if not m:
        raise ValueError("Member not found")
    if str(m.get("username", "")).strip().upper() == FACTORY_USERNAME.upper():
        raise ValueError("The factory user cannot be modified.")
    m["status"] = "active"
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
    "disabled_recipes.json",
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
    raw = (_config.get("APP_ROOT") if _config else None) or os.environ.get("APP_ROOT") or "/opt/friability"
    return pathlib.Path(raw)


def all_known_storage_dirs() -> List[pathlib.Path]:
    """Every storage tree that may hold friability JSON (product USB + legacy USB + SD)."""
    dirs: List[pathlib.Path] = []
    if _storage_dir is not None:
        dirs.append(_storage_dir)
    dirs.append(_app_root_storage_dir())
    usb = _internal_usb_root()
    dirs.append(usb / "friability" / "storage")
    dirs.append(usb / "storage")
    configured = (_config.get("STORAGE_DIR") if _config else None) or os.environ.get("STORAGE_DIR")
    if configured:
        dirs.append(pathlib.Path(configured))
    return _unique_paths(dirs)


def all_known_reports_dirs() -> List[pathlib.Path]:
    dirs: List[pathlib.Path] = []
    if _reports_dir is not None:
        dirs.append(_reports_dir)
    app_root = _app_root_path()
    dirs.append(app_root / "reports")
    usb = _internal_usb_root()
    dirs.append(usb / "friability" / "reports")
    dirs.append(usb / "reports")
    for raw in (
        os.environ.get("REPORTS_DIR"),
        (_config.get("REPORTS_DIR") if _config else None),
    ):
        if raw:
            dirs.append(pathlib.Path(raw))
    return _unique_paths(dirs)


def all_known_audit_db_dirs() -> List[pathlib.Path]:
    dirs: List[pathlib.Path] = []
    app_root = _app_root_path()
    dirs.append(app_root / "db")
    usb = _internal_usb_root()
    dirs.append(usb / "friability" / "db")
    dirs.append(usb / "db")
    for raw in (
        os.environ.get("AUDIT_DB_DIR"),
        (_config.get("AUDIT_DB_DIR") if _config else None),
    ):
        if raw:
            dirs.append(pathlib.Path(raw))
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
            _save_json_file(path, empty, allow_empty=True)
        except Exception as e:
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
        # Drop safety mirror so empty members cannot be resurrected after reset.
        safety = storage_dir / "safety" / "members.safety.json"
        if safety.is_file():
            try:
                safety.unlink()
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
            _save_json_file(storage_dir / "factorySettings.json", preserved_settings, allow_empty=False)
        except Exception as e:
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


def wipe_members_storage() -> int:
    """Factory-reset wipe of all members copies (USB, bak, SD, safety). Returns prior count."""
    prior_path = _get_storage_path("members.json")
    prior = _load_json_file(prior_path, default=[])
    n = len(prior) if isinstance(prior, list) else 0
    for storage_dir in all_known_storage_dirs():
        path = storage_dir / "members.json"
        try:
            storage_dir.mkdir(parents=True, exist_ok=True)
            _save_json_file(path, [], allow_empty=True)
        except Exception as e:
            _log.error("factory reset: members wipe failed for %s: %s", path, e)
        for victim in (
            path.with_suffix(path.suffix + ".bak"),
            storage_dir / "safety" / "members.safety.json",
        ):
            try:
                if victim.is_file():
                    victim.unlink()
            except OSError:
                pass
        try:
            for p in storage_dir.glob("members.json*"):
                name = p.name
                if name == "members.json":
                    continue
                if ".wiped_" in name or ".empty_" in name or name.endswith(".tmp"):
                    try:
                        p.unlink()
                    except OSError:
                        pass
        except OSError:
            pass
    # Explicit APP_ROOT safety path (list_members recovery source).
    try:
        safety = _app_root_storage_dir() / "safety" / "members.safety.json"
        if safety.is_file():
            safety.unlink()
    except OSError:
        pass
    return n


def factory_reset() -> Dict[str, Any]:
    """Delete all operational data on every known storage tree (hardness parity).

    Clears reports/recipes/users on product USB, legacy USB, and APP_ROOT mirrors
    so recovery helpers cannot resurrect emptied lists. Preserves factorySettings
    identity fields only.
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
    try:
        clear_report_export_schedule()
    except Exception:
        pass
    try:
        stats["members"] = wipe_members_storage()
    except Exception as e:
        _log.error("factory reset: wipe_members_storage failed: %s", e)

    for storage_dir in all_known_storage_dirs():
        _wipe_storage_tree(storage_dir, preserved_settings, stats)
        stats["storageRoots"] += 1

    for filename in ("reports.json", "recipes.json", "members.json", "userGroups.json"):
        for storage_dir in all_known_storage_dirs():
            path = storage_dir / filename
            try:
                storage_dir.mkdir(parents=True, exist_ok=True)
                _save_json_file(path, [], allow_empty=True)
                bak = path.with_suffix(path.suffix + ".bak")
                if bak.is_file():
                    bak.unlink()
            except Exception as e:
                _log.error("factory reset: force-empty %s failed: %s", path, e)

    for reports_dir in all_known_reports_dirs():
        _wipe_reports_tree(reports_dir, stats)
        stats["reportRoots"] += 1

    stats["exportFiles"] = _wipe_export_staging_dir()

    clear_current_user()
    delete_session_power_audit_pending()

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
                _save_json_file(storage_dir / "factorySettings.json", saved)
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
    if "biometricEnabled" not in settings:
        settings["biometricEnabled"] = True
    if "passwordResetPeriodDays" not in settings:
        settings["passwordResetPeriodDays"] = 30
    if "autoLogoutMinutes" not in settings:
        settings["autoLogoutMinutes"] = 0
    return settings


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
    """Save current logged-in user session."""
    global _current_user
    _current_user = dict(user)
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


_SESSION_POWER_AUDIT_PENDING = "session_power_audit_pending.json"
_APP_CLEAN_STOP_FLAG = "app_clean_stop.flag"


def write_session_power_audit_pending(user: Dict[str, Any]):
    """Mark an open logged-in session for unclean-shutdown detection on next process start.

    A new session also clears a leftover clean-stop flag. That flag is written on
    logout while this process keeps running; leaving it set made the next power
    cut look like an orderly shutdown.
    """
    path = _get_storage_path(_SESSION_POWER_AUDIT_PENDING)
    payload = {
        "username": (user.get("username") or user.get("name") or "").strip(),
        "role": (user.get("role") or "").strip(),
        "ts_ms": int(datetime.now().timestamp() * 1000),
    }
    if user.get("powerAuditLogged"):
        payload["powerAuditLogged"] = True
    _save_json_file(path, payload)
    # Drop any stale APP_ROOT copy so a process started without STORAGE_DIR cannot
    # attribute power-interruption logout to a previous operator.
    try:
        mirror = _app_root_storage_dir() / _SESSION_POWER_AUDIT_PENDING
        if mirror.resolve() != path.resolve() and mirror.exists():
            mirror.unlink()
    except Exception:
        pass
    clear_app_clean_stop_flag()


def read_session_power_audit_pending() -> Optional[Dict[str, Any]]:
    path = _get_storage_path(_SESSION_POWER_AUDIT_PENDING)
    if not path.exists():
        return None
    try:
        if path.stat().st_size < 3:
            return None
    except OSError:
        return None
    data = _load_json_file(path, default=None)
    return data if isinstance(data, dict) else None


def delete_session_power_audit_pending():
    path = _get_storage_path(_SESSION_POWER_AUDIT_PENDING)
    for victim in (path, _app_root_storage_dir() / _SESSION_POWER_AUDIT_PENDING):
        try:
            if victim.exists():
                victim.unlink()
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
    """Mark a clean application shutdown (best-effort; used to avoid false power-interruption audits)."""
    path = _get_storage_path(_APP_CLEAN_STOP_FLAG)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except Exception:
        pass


def acquire_storage_lock():
    """Exclusive lock so two bridge processes cannot recover or rewrite the same JSON file."""
    if _storage_dir is None:
        return None
    _storage_dir.mkdir(parents=True, exist_ok=True)
    lock_path = _storage_dir / ".storage.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except Exception:
        os.close(fd)
        raise
    return fd


def release_storage_lock(fd):
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        os.close(fd)
    except Exception:
        pass


def clear_app_clean_stop_flag():
    """Drop a clean-stop flag left behind by logout while the process is still running."""
    path = _get_storage_path(_APP_CLEAN_STOP_FLAG)
    if path.exists():
        try:
            path.unlink()
        except Exception:
            pass


# =================== TEST RUN DATA ==========================


def _test_run_mirror_path() -> pathlib.Path:
    """SD-card mirror of the mid-test checkpoint (survives USB 0-byte wipe after power loss)."""
    return _app_root_storage_dir() / "test_run.json"


def _is_usable_checkpoint(data) -> bool:
    return isinstance(data, dict) and bool(data)


def _load_checkpoint_candidate(path: pathlib.Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        if path.stat().st_size < 3:
            return {}
    except OSError:
        return {}
    data = _load_json_file(path, default={})
    return data if _is_usable_checkpoint(data) else {}


def save_test_run_data(test_data: Dict[str, Any]):
    """Save in-progress test/validation checkpoint to USB storage and SD mirror."""
    if not isinstance(test_data, dict):
        return
    payload = dict(test_data)
    test_path = _get_storage_path("test_run.json")
    try:
        _save_json_file_durable(test_path, payload)
    except Exception:
        pass
    # Always mirror to APP_ROOT so a VFAT power-cut wipe of USB still recovers the run.
    try:
        mirror = _test_run_mirror_path()
        mirror.parent.mkdir(parents=True, exist_ok=True)
        if mirror.resolve() != test_path.resolve():
            _save_json_file_durable(mirror, payload)
    except Exception:
        pass


def get_test_run_data() -> Dict[str, Any]:
    """Get last mid-test checkpoint (freshest among USB, .bak, and SD mirror)."""
    primary = _get_storage_path("test_run.json")
    candidates = []
    for path in (primary, primary.with_name(primary.name + ".bak"), _test_run_mirror_path()):
        try:
            if path.resolve() in {c[0].resolve() for c in candidates}:
                continue
        except OSError:
            pass
        data = _load_checkpoint_candidate(path)
        if _is_usable_checkpoint(data):
            candidates.append((path, data))

    if not candidates:
        return {}

    def _cp_rank(item):
        _path, data = item
        td = data.get("testData") if isinstance(data.get("testData"), dict) else {}
        stamp = (
            data.get("_checkpointAt")
            or data.get("testEndTime")
            or td.get("testEndTime")
            or data.get("wallElapsedSec")
            or td.get("wallElapsedSec")
            or td.get("durationSeconds")
            or td.get("elapsedSeconds")
            or 0
        )
        try:
            if isinstance(stamp, (int, float)):
                return (1, float(stamp))
            s = str(stamp).strip()
            if s:
                return (2, s)
        except Exception:
            pass
        return (0, "")

    candidates.sort(key=_cp_rank)
    return dict(candidates[-1][1])


def clear_test_run_data() -> None:
    """Remove in-progress test run checkpoint (after normal complete/abort save)."""
    test_path = _get_storage_path("test_run.json")
    for path in (
        test_path,
        test_path.with_name(test_path.name + ".bak"),
        _test_run_mirror_path(),
    ):
        try:
            if path.exists():
                path.unlink()
        except Exception:
            pass


# =================== REPORT EXPORT SCHEDULE (24h purge, Tap Density style) =======

REPORT_EXPORT_SCHEDULE_FILE = "report_export_schedule.json"
REPORT_EXPORT_RETENTION_MS = 24 * 60 * 60 * 1000
REPORT_EXPORT_PURGE_AFTER_MS = REPORT_EXPORT_RETENTION_MS


def _report_export_schedule_path() -> pathlib.Path:
    return _get_storage_path(REPORT_EXPORT_SCHEDULE_FILE)


def _load_report_export_schedule() -> Dict[str, Any]:
    path = _report_export_schedule_path()
    if not path.is_file():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            latest = None
            for row in data:
                if not isinstance(row, dict):
                    continue
                if bool(row.get("purged")):
                    continue
                latest = row
            if not latest:
                return {}
            export_id = str(latest.get("id") or latest.get("export_id") or "").strip()
            report_ids = []
            for rid in latest.get("reportIds") or latest.get("report_ids") or []:
                try:
                    n = int(rid)
                    if n > 0:
                        report_ids.append(n)
                except (TypeError, ValueError):
                    continue
            staged_at = int(latest.get("stagedAt") or latest.get("exported_at_ms") or 0)
            confirmed_at = latest.get("confirmedAt")
            exported_by = {
                "username": str(latest.get("exporterUsername") or "--").strip() or "--",
                "employee_id": "--",
                "role": "--",
            }
            approved_by = {
                "username": str(latest.get("approverUsername") or "--").strip() or "--",
                "employee_id": "--",
                "role": "--",
            }
            if confirmed_at:
                confirmed_ms = int(confirmed_at)
                return {
                    "scheduled": {
                        "export_id": export_id,
                        "report_ids": report_ids,
                        "exported_by": exported_by,
                        "approved_by": approved_by,
                        "exported_at_ms": staged_at or confirmed_ms,
                        "confirmed_at_ms": confirmed_ms,
                        "purge_at_ms": confirmed_ms + REPORT_EXPORT_RETENTION_MS,
                    }
                }
            return {
                "staged": {
                    "export_id": export_id,
                    "report_ids": report_ids,
                    "exported_by": exported_by,
                    "approved_by": approved_by,
                    "exported_at_ms": staged_at,
                }
            }
        return {}
    except Exception:
        return {}


def _save_report_export_schedule(data: Dict[str, Any]) -> None:
    path = _report_export_schedule_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def clear_report_export_schedule() -> None:
    """Remove pending report export purge schedule on every known storage root."""
    for storage_dir in all_known_storage_dirs():
        path = storage_dir / REPORT_EXPORT_SCHEDULE_FILE
        if path.is_file():
            try:
                path.unlink()
            except Exception:
                pass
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

def confirm_report_export_verified(export_id: str) -> Optional[Dict[str, Any]]:
    """Operator confirmed USB export OK: schedule purge in 24h."""
    import time
    want = str(export_id or "").strip()
    if not want:
        return None
    state = _load_report_export_schedule()
    staged = state.get("staged") if isinstance(state.get("staged"), dict) else {}
    if str(staged.get("export_id") or "").strip() != want:
        return None
    now_ms = int(time.time() * 1000)
    scheduled = {
        "export_id": want,
        "report_ids": list(staged.get("report_ids") or []),
        "exported_by": dict(staged.get("exported_by") or {}),
        "approved_by": dict(staged.get("approved_by") or {}),
        "exported_at_ms": int(staged.get("exported_at_ms") or now_ms),
        "confirmed_at_ms": now_ms,
        "purge_at_ms": now_ms + REPORT_EXPORT_RETENTION_MS,
    }
    state["scheduled"] = scheduled
    state.pop("staged", None)
    _save_report_export_schedule(state)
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
    purge_reports_by_ids(report_ids, reports_dir)
    state.pop("scheduled", None)
    _save_report_export_schedule(state)
    out = dict(scheduled)
    out["purged_at_ms"] = now_ms
    out["reports_removed"] = len(report_ids)
    return out


def shift_report_export_purge_schedule(delta_ms: int) -> bool:
    """Shift pending report export purge times when the device wall clock jumps."""
    try:
        delta = int(delta_ms)
    except (TypeError, ValueError):
        return False
    if delta == 0:
        return False
    state = _load_report_export_schedule()
    scheduled = state.get("scheduled") if isinstance(state.get("scheduled"), dict) else None
    if not scheduled:
        return False
    changed = False
    for key in ("purge_at_ms", "confirmed_at_ms", "exported_at_ms"):
        raw = scheduled.get(key)
        if raw is None:
            continue
        try:
            scheduled[key] = int(raw) + delta
            changed = True
        except (TypeError, ValueError):
            continue
    if not changed:
        return False
    state["scheduled"] = scheduled
    _save_report_export_schedule(state)
    return True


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
