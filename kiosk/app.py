 #!/usr/bin/env python3
"""
app.py - Flask application for Tablet Hardness Tester
Serves static files and REST API for data, auth, audit, reports, and print.
"""

import json
import os
import pathlib
import re
import secrets
import atexit
import signal
import subprocess
import sys
import time
import threading
from datetime import datetime
from typing import Optional
from flask import Flask, jsonify, request, send_from_directory, Response, stream_with_context

try:
    from flask_cors import CORS
except ImportError:
    CORS = None

import data_service
import rbac_service
import audit_service
import calculation_service
import report_service
import print_service
import hardware_service
import scale_service
import biometric_service
import rtc_service
import network_service
import usb_export
import pdf_generator

# ======================= CONFIG ==========================

APP_ROOT = pathlib.Path(os.environ.get("APP_ROOT", os.path.dirname(os.path.abspath(__file__))))
INTERNAL_USB_PATH = pathlib.Path(os.environ.get("INTERNAL_USB_PATH", "/media/usb_internal"))


def _default_storage_dir() -> pathlib.Path:
    """Prefer internal USB (sda1 at /media/usb_internal) when mounted; else APP_ROOT/storage."""
    if os.environ.get("STORAGE_DIR"):
        return pathlib.Path(os.environ["STORAGE_DIR"])
    if INTERNAL_USB_PATH.is_dir():
        return INTERNAL_USB_PATH / "storage"
    return APP_ROOT / "storage"


def _default_reports_dir() -> pathlib.Path:
    """Prefer internal USB when mounted; else APP_ROOT/reports."""
    if os.environ.get("REPORTS_DIR"):
        return pathlib.Path(os.environ["REPORTS_DIR"])
    if INTERNAL_USB_PATH.is_dir():
        return INTERNAL_USB_PATH / "reports"
    return APP_ROOT / "reports"


def _default_audit_db_dir() -> pathlib.Path:
    """Audit SQLite DB: sibling of storage/ on internal USB, else APP_ROOT/db."""
    if os.environ.get("AUDIT_DB_DIR"):
        return pathlib.Path(os.environ["AUDIT_DB_DIR"])
    if INTERNAL_USB_PATH.is_dir():
        return INTERNAL_USB_PATH / "db"
    return APP_ROOT / "db"


STORAGE_DIR = _default_storage_dir()
REPORTS_DIR = _default_reports_dir()
AUDIT_DB_DIR = _default_audit_db_dir()
EXPORT_USB_PATH = os.environ.get("EXPORT_USB_PATH", str(APP_ROOT / "export"))
ESP_PORT = os.environ.get("ESP_PORT", "/dev/serial0")
ESP_BAUD = int(os.environ.get("ESP_BAUD", "9600"))
BIOMETRIC_PORT = os.environ.get("BIOMETRIC_PORT", "/dev/ttyAMA5")
BIOMETRIC_BAUD = int(os.environ.get("BIOMETRIC_BAUD", "57600"))
BIOMETRIC_ENROLL_TIMEOUT_SEC = float(os.environ.get("BIOMETRIC_ENROLL_TIMEOUT_SEC", "120"))
BIOMETRIC_LOGIN_TIMEOUT_SEC = float(os.environ.get("BIOMETRIC_LOGIN_TIMEOUT_SEC", "30"))
BIOMETRIC_MOCK = os.environ.get("BIOMETRIC_MOCK", "")
BIOMETRIC_MOCK_TEMPLATE_ID = os.environ.get("BIOMETRIC_MOCK_TEMPLATE_ID", "1")
FLASK_HOST = os.environ.get("FLASK_HOST", "127.0.0.1")
FLASK_PORT = int(os.environ.get("FLASK_PORT", "5000"))
EXPORT_SUBFOLDER = "Hardness-Reports-Exported"
DATETIME_STORAGE = STORAGE_DIR / "datetime.json"
APPROVAL_VERIFY_TTL_SECONDS = int(os.environ.get("APPROVAL_VERIFY_TTL_SECONDS", "180"))

# ==========================================================

app = Flask(__name__)
if CORS:
    CORS(app)

try:
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    AUDIT_DB_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass

config = {
    "APP_ROOT": APP_ROOT,
    "STORAGE_DIR": STORAGE_DIR,
    "REPORTS_DIR": REPORTS_DIR,
    "AUDIT_DB_DIR": AUDIT_DB_DIR,
    "A4_PORT": os.environ.get("A4_PORT", "/dev/ttyAMA4"),
    "A4_BAUD": int(os.environ.get("A4_BAUD", "9600")),
    "THERMAL_PORT": os.environ.get("THERMAL_PORT", "/dev/ttyAMA3"),
    "THERMAL_BAUD": int(os.environ.get("THERMAL_BAUD", "9600")),
    "ESP_PORT": ESP_PORT,
    "ESP_BAUD": ESP_BAUD,
    "UART_LOG_PATH": os.environ.get("UART_LOG_PATH", str(APP_ROOT / "uart_communications.log")),
    "BIOMETRIC_PORT": BIOMETRIC_PORT,
    "BIOMETRIC_BAUD": BIOMETRIC_BAUD,
    "BIOMETRIC_ENROLL_TIMEOUT_SEC": BIOMETRIC_ENROLL_TIMEOUT_SEC,
    "BIOMETRIC_LOGIN_TIMEOUT_SEC": BIOMETRIC_LOGIN_TIMEOUT_SEC,
    "BIOMETRIC_MOCK": BIOMETRIC_MOCK,
    "BIOMETRIC_MOCK_TEMPLATE_ID": BIOMETRIC_MOCK_TEMPLATE_ID,
    "SCALE_PORT": os.environ.get("SCALE_PORT", ""),
    "SCALE_BAUD": int(os.environ.get("SCALE_BAUD", "9600")),
    "SCALE_BYTESIZE": os.environ.get("SCALE_BYTESIZE", "8"),
    "SCALE_PARITY": os.environ.get("SCALE_PARITY", "N"),
    "SCALE_STOPBITS": os.environ.get("SCALE_STOPBITS", "1"),
    "SCALE_READ_MODE": os.environ.get("SCALE_READ_MODE", "frame"),
    "SCALE_FRAME_SIZE": int(os.environ.get("SCALE_FRAME_SIZE", "8")),
}

data_service.init(config)
audit_service.init(config)
calculation_service.init()
report_service.init(config)
print_service.init(config)
hardware_service.init(app, config)
try:
    scale_service.init(app, config)
except Exception:
    app.logger.exception("Scale service init failed")

_enroll_sessions = {}
_enroll_sessions_lock = threading.Lock()
_audit_timestamp_lock = threading.Lock()
_last_audit_timestamp_ms = 0

biometric_service.init(app, config)
rtc_service.init(app.logger)
rtc_service.schedule_rtc_startup_sync()

import logging as _logging

_cfg_log = _logging.getLogger(__name__)
_cfg_log.info(
    "[CONFIG] INTERNAL_USB_PATH=%s STORAGE_DIR=%s REPORTS_DIR=%s AUDIT_DB_DIR=%s",
    INTERNAL_USB_PATH,
    STORAGE_DIR,
    REPORTS_DIR,
    AUDIT_DB_DIR,
)


def _audit(user, role, action, details=""):
    """Helper to log audit event (user/role from current user if not passed)."""
    u = user
    r = role
    if u is None or r is None:
        cur = data_service.get_current_user()
        if cur:
            u = u if u is not None else cur.get("username") or cur.get("name") or "--"
            r = r if r is not None else cur.get("role") or "--"
    audit_time = _audit_time_fields()
    audit_service.log_structured_event(
        user=u,
        role=r,
        action=action,
        details=details,
        event_type="legacy",
        outcome="success" if action else "",
        timestamp_ms=audit_time.get("timestamp_ms"),
        date_time=audit_time.get("date_time"),
    )


def _audit_time_fields():
    global _last_audit_timestamp_ms
    payload = rtc_service.get_device_wall_datetime_payload()
    dt_raw = (payload.get("datetime") or "").strip()
    dt_obj = None
    if dt_raw:
        try:
            dt_obj = datetime.fromisoformat(dt_raw.replace("Z", "+00:00"))
        except Exception:
            dt_obj = None
    if dt_obj is None:
        dt_obj = datetime.now()
    ts = int(dt_obj.timestamp() * 1000)
    with _audit_timestamp_lock:
        if ts <= _last_audit_timestamp_ms:
            ts = _last_audit_timestamp_ms + 1
        _last_audit_timestamp_ms = ts
    return {
        "timestamp_ms": ts,
        "date_time": dt_obj.strftime("%d/%m/%Y %H:%M:%S"),
    }


def _audit_request_source():
    return "{} {}".format(request.method, request.path)


def _audit_actor():
    cur = data_service.get_current_user() or {}
    cur_user = (cur.get("username") or "").strip() or (cur.get("name") or "").strip()
    cur_role = (cur.get("role") or "").strip()
    cur_name = (cur.get("name") or "").strip() or cur_user
    return {
        "user": cur_user or (request.headers.get("X-User-Username") or "").strip() or "--",
        "role": cur_role or (request.headers.get("X-User-Role") or "").strip() or "--",
        "name": cur_name or (request.headers.get("X-User-Name") or "").strip() or "--",
    }


def _sanitize_audit_payload(value):
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if str(k).lower() in ("password",):
                out[k] = "***"
            else:
                out[k] = _sanitize_audit_payload(v)
        return out
    if isinstance(value, list):
        return [_sanitize_audit_payload(v) for v in value]
    return value


def _changed_fields(before_obj, after_obj):
    before_obj = before_obj or {}
    after_obj = after_obj or {}
    keys = sorted(set(before_obj.keys()) | set(after_obj.keys()))
    changed = []
    for key in keys:
        if before_obj.get(key) != after_obj.get(key):
            changed.append(key)
    return changed


def _audit_event(
    *,
    action,
    outcome,
    entity_type="",
    entity_id=None,
    entity_name="",
    details="",
    reason="",
    target_user="",
    before=None,
    after=None,
    signature=None,
    event_type="compliance",
    extra=None,
    actor_user=None,
    actor_role=None,
    actor_name=None,
):
    actor = _audit_actor()
    if actor_user is not None:
        actor["user"] = str(actor_user or "").strip() or "--"
    if actor_role is not None:
        actor["role"] = str(actor_role or "").strip() or "--"
    if actor_name is not None:
        actor["name"] = str(actor_name or "").strip() or actor.get("user") or "--"
    audit_time = _audit_time_fields()
    signature = signature or {}
    before_clean = _sanitize_audit_payload(before)
    after_clean = _sanitize_audit_payload(after)
    audit_service.log_structured_event(
        user=actor.get("user"),
        role=actor.get("role"),
        action=action,
        details=details,
        event_type=event_type,
        entity_type=entity_type,
        entity_id=entity_id,
        entity_name=entity_name,
        outcome=outcome,
        reason=reason,
        session_user=actor.get("user"),
        session_role=actor.get("role"),
        target_user=target_user,
        signature_mode=signature.get("mode") or "",
        signature_user=signature.get("username") or "",
        signature_role=signature.get("role") or "",
        changed_fields=_changed_fields(before_clean if isinstance(before_clean, dict) else {}, after_clean if isinstance(after_clean, dict) else {}),
        before=before_clean,
        after=after_clean,
        request_source=_audit_request_source(),
        extra=extra,
        timestamp_ms=audit_time.get("timestamp_ms"),
        date_time=audit_time.get("date_time"),
    )


def _disabled_login_audit_details(member, username):
    member = member or {}
    attempted_username = str(member.get("username") or username or "").strip() or "--"
    attempted_name = str(member.get("name") or "").strip() or "--"
    return "Disabled account {} ({}) tried to log in".format(attempted_username, attempted_name)


def _locked_login_audit_details(member, username):
    member = member or {}
    attempted_username = str(member.get("username") or username or "").strip() or "--"
    attempted_name = str(member.get("name") or "").strip() or "--"
    return "Locked account {} ({}) tried to log in".format(attempted_username, attempted_name)


def _wrong_password_audit_details(member, username, attempt, maximum):
    member = member or {}
    attempted_username = str(member.get("username") or username or "").strip() or "--"
    attempted_name = str(member.get("name") or "").strip() or "--"
    detail = "User {} ({}) entered the wrong password - attempt {}/{}".format(
        attempted_username,
        attempted_name,
        attempt,
        maximum,
    )
    if int(attempt) >= int(maximum):
        detail += "; account locked"
    return detail


def _attempted_login_actor(member=None, username="") -> dict:
    """Actor columns for pre-session login denials (no current_user yet)."""
    member = member if isinstance(member, dict) else {}
    un = str(member.get("username") or username or "").strip() or "--"
    role = str(member.get("role") or "").strip() or "--"
    name = str(member.get("name") or un).strip() or un
    return {"user": un, "role": role, "name": name}


POWER_INTERRUPTION_REMARKS = "power interruption"


def _parse_report_dt(raw):
    """Parse ISO-ish timestamps from reports/checkpoints into datetime (best-effort)."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _format_duration_hms(seconds) -> str:
    try:
        total = max(0, int(seconds))
    except (TypeError, ValueError):
        return "00:00:00"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return "{:02d}:{:02d}:{:02d}".format(h, m, s)


def _power_loss_end_iso(checkpoint: dict = None, report: dict = None) -> str:
    """Last known live test time: checkpoint stamp beats post-boot wall clock."""
    cp = checkpoint if isinstance(checkpoint, dict) else {}
    rp = report if isinstance(report, dict) else {}
    td = rp.get("testData") if isinstance(rp.get("testData"), dict) else {}
    cp_td = cp.get("testData") if isinstance(cp.get("testData"), dict) else {}
    for raw in (
        cp.get("_checkpointAt"),
        cp.get("testEndTime"),
        cp_td.get("testEndTime"),
        cp.get("_espCommandSentAt"),
        td.get("testEndTime"),
        rp.get("testEndTime"),
        rp.get("completedAt"),
    ):
        if raw:
            return str(raw).strip()
    return _utc_now_iso()


def _read_duration_seconds_candidate(*dicts) -> Optional[int]:
    for d in dicts:
        if not isinstance(d, dict):
            continue
        for key in ("durationSeconds", "elapsedSeconds", "durationSec"):
            raw = d.get(key)
            if raw is None:
                continue
            try:
                return max(0, int(raw))
            except (TypeError, ValueError):
                continue
    return None


def _apply_power_loss_duration(report: dict, checkpoint: dict = None) -> dict:
    """Stamp exact duration of the test that ran before power loss onto the report.

    Start = stable test start from Start-send (reconstructed from end−elapsed when
    a stale checkpoint incorrectly stored start≈end).
    End = last durable checkpoint time (not reboot/recovery wall clock).
    Duration = elapsed seconds captured in the last checkpoint.
    """
    report = dict(report or {})
    td = report.get("testData")
    td = dict(td) if isinstance(td, dict) else {}
    cp = checkpoint if isinstance(checkpoint, dict) else {}
    cp_td = cp.get("testData") if isinstance(cp.get("testData"), dict) else {}

    elapsed = _read_duration_seconds_candidate(cp, cp_td, td, report)

    start_raw = (
        cp.get("testStartTime")
        or cp_td.get("testStartTime")
        or td.get("testStartTime")
        or report.get("testStartTime")
    )
    end_raw = _power_loss_end_iso(cp, report)
    start_dt = _parse_report_dt(start_raw)
    end_dt = _parse_report_dt(end_raw)

    duration = None
    if start_dt is not None and end_dt is not None:
        if start_dt.tzinfo and not end_dt.tzinfo:
            end_dt = end_dt.replace(tzinfo=start_dt.tzinfo)
        elif end_dt.tzinfo and not start_dt.tzinfo:
            start_dt = start_dt.replace(tzinfo=end_dt.tzinfo)
        delta = int((end_dt - start_dt).total_seconds())
        # Classic bug: only the Start checkpoint was durable, so start≈end even after
        # a multi-minute run. Reconstruct start from end − elapsed (or end from start+elapsed).
        if abs(delta) <= 2 and elapsed is not None and elapsed > 2:
            try:
                from datetime import timedelta
                start_dt = end_dt - timedelta(seconds=elapsed)
                start_raw = start_dt.isoformat().replace("+00:00", "Z")
                duration = elapsed
            except Exception:
                duration = elapsed
        else:
            duration = elapsed if (elapsed is not None and elapsed >= 0) else max(0, delta)
            # If stored elapsed is clearly more accurate than a near-zero delta, prefer it.
            if elapsed is not None and elapsed > max(0, delta) + 2:
                duration = elapsed
                if abs(delta) <= 2:
                    try:
                        from datetime import timedelta
                        start_dt = end_dt - timedelta(seconds=elapsed)
                        start_raw = start_dt.isoformat().replace("+00:00", "Z")
                    except Exception:
                        pass
    elif elapsed is not None:
        duration = elapsed
        if end_dt is not None and start_dt is None and elapsed > 0:
            try:
                from datetime import timedelta
                start_dt = end_dt - timedelta(seconds=elapsed)
                start_raw = start_dt.isoformat().replace("+00:00", "Z")
            except Exception:
                pass
        elif start_dt is not None and end_dt is None and elapsed > 0:
            try:
                from datetime import timedelta
                end_dt = start_dt + timedelta(seconds=elapsed)
                end_raw = end_dt.isoformat().replace("+00:00", "Z")
            except Exception:
                pass

    if start_raw:
        start_iso = str(start_raw).strip()
        td["testStartTime"] = start_iso
        report["testStartTime"] = start_iso
    end_iso = str(end_raw).strip() if end_raw else _utc_now_iso()
    td["testEndTime"] = end_iso
    report["testEndTime"] = end_iso
    if duration is not None:
        td["durationSeconds"] = duration
        report["durationSeconds"] = duration
    report["testData"] = td
    return report


def _apply_power_loss_abort_to_report(report: dict, checkpoint: dict = None) -> dict:
    """Mark a report aborted after power loss with mandatory power-interruption remarks.

    No Pass/Fail is assigned — approval UI is not used for power-loss recovery.
    """
    report = _apply_power_loss_duration(dict(report or {}), checkpoint)
    td = report.get("testData")
    if not isinstance(td, dict):
        td = {}
    else:
        td = dict(td)
    td["status"] = "aborted"
    td["remarks"] = POWER_INTERRUPTION_REMARKS
    # Clear any draft pass/fail so power-loss path never asks for approval of FAIL.
    for k in ("approvalPassFail", "drumPassFail"):
        td.pop(k, None)
    results = td.get("stepResults")
    if isinstance(results, list):
        for idx, row in enumerate(results):
            if not isinstance(row, dict):
                continue
            row = dict(row)
            row["resultText"] = "Aborted"
            row.pop("approvalPassFail", None)
            if not row.get("drumLabel"):
                row["drumLabel"] = "Drum {}".format(idx + 1)
            results[idx] = row
        td["stepResults"] = results
    val_runs = td.get("validationRuns")
    if isinstance(val_runs, list):
        for idx, run in enumerate(val_runs):
            if not isinstance(run, dict):
                continue
            run = dict(run)
            run["status"] = "Aborted"
            val_runs[idx] = run
        td["validationRuns"] = val_runs
    report["testData"] = td
    report["remarks"] = POWER_INTERRUPTION_REMARKS
    report["status"] = "Aborted"
    report["approvalRemarks"] = POWER_INTERRUPTION_REMARKS
    # Persist as aborted (visible in report history) without Pass/Fail approval.
    report["reportApprovalStatus"] = "aborted"
    report["approvedBy"] = "System (power interruption)"
    report["approvedByUsername"] = "system"
    report["approvedAt"] = _utc_now_iso()
    for k in ("approvalPassFail", "drumPassFail"):
        report.pop(k, None)
    val_runs_top = report.get("validationRuns")
    if isinstance(val_runs_top, list):
        for idx, run in enumerate(val_runs_top):
            if not isinstance(run, dict):
                continue
            run = dict(run)
            run["status"] = "Aborted"
            val_runs_top[idx] = run
        report["validationRuns"] = val_runs_top
    if not report.get("completedAt"):
        report["completedAt"] = report.get("testEndTime") or _utc_now_iso()
    return report


def _persist_power_loss_aborted_report(report: dict, checkpoint: dict = None) -> dict:
    """Save power-loss aborted report and write print artifacts (no Pass/Fail)."""
    report = _apply_power_loss_abort_to_report(report, checkpoint)
    report_id = report.get("id")
    if report_id is None:
        report_id = data_service.save_report(report)
        report["id"] = report_id
    else:
        data_service.save_report(report)
    try:
        print_service.save_report_text_files(report, int(report_id), REPORTS_DIR)
    except Exception:
        app.logger.exception("Failed to save report text files after power-loss abort for id %s", report_id)
    try:
        _generate_report_pdf_file(int(report_id), write_audit=False)
    except Exception:
        app.logger.exception("Failed to generate PDF after power-loss abort for id %s", report_id)
    return report


def _audit_power_loss_aborted_report(report: dict) -> None:
    """Audit: power interruption report saved (with exact duration) + report aborted.

    Always attribute to the system actor (not the still-loaded session user) so
    factory-session rows are not silently dropped by audit suppression.
    """
    rid = report.get("id")
    if rid is None:
        return
    ctx = _format_report_audit_details(int(rid), report)
    td = report.get("testData") if isinstance(report.get("testData"), dict) else {}
    duration = td.get("durationSeconds")
    if duration is None:
        duration = report.get("durationSeconds")
    try:
        duration_i = int(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration_i = None
    dur_txt = _format_duration_hms(duration_i) if duration_i is not None else "--"
    start_txt = td.get("testStartTime") or report.get("testStartTime") or "--"
    end_txt = td.get("testEndTime") or report.get("testEndTime") or "--"
    pl_detail = (
        "Power interruption report saved | {} | duration: {} | "
        "start: {} | end: {} | unclean shutdown | status: aborted | remarks: {} | "
        "approved by System (power interruption)"
    ).format(ctx, dur_txt, start_txt, end_txt, POWER_INTERRUPTION_REMARKS)
    audit_time = _audit_time_fields()
    common = dict(
        user="--",
        role="--",
        details=pl_detail,
        event_type="compliance",
        entity_type="report",
        entity_id=rid,
        entity_name=(report.get("name") or report.get("productName") or ""),
        outcome="success",
        request_source="system/startup",
        timestamp_ms=audit_time.get("timestamp_ms"),
        date_time=audit_time.get("date_time"),
        extra={
            "reportApprovalStatus": "aborted",
            "approvedBy": "System (power interruption)",
            "durationSeconds": duration_i,
            "durationHms": dur_txt,
        },
    )
    audit_service.log_structured_event(action="Power interruption", **common)
    audit_service.log_structured_event(action="Report aborted (power loss)", **common)


def _checkpoint_is_mid_test(cp) -> bool:
    """True when an in-progress / awaiting-approval checkpoint should recover on boot."""
    if not isinstance(cp, dict) or not cp:
        return False
    rtype = str(cp.get("type") or "").strip().lower()
    if rtype not in ("test", "validation", "calibration"):
        return False
    phase = str(cp.get("_checkpointPhase") or "").strip().lower()
    if phase in ("running", "awaiting-approval"):
        return True
    # Sparse / legacy checkpoints without phase still count if they look like a run.
    if cp.get("_pendingReportId") is not None or cp.get("measurements") or cp.get("testData"):
        return True
    return bool(cp.get("productName") or cp.get("recipeId") or cp.get("recipe"))


def _checkpoint_operator_user(cp) -> dict:
    """Best-effort operator identity from a mid-test checkpoint for power-loss logout."""
    if not isinstance(cp, dict):
        return {}
    td = cp.get("testData") if isinstance(cp.get("testData"), dict) else {}
    username = (
        cp.get("operatedByUsername")
        or td.get("operatedByUsername")
        or cp.get("employeeId")
        or td.get("employeeId")
        or cp.get("username")
        or ""
    )
    name = cp.get("operatedBy") or td.get("operatedBy") or username
    role = cp.get("operatedByRole") or td.get("operatedByRole") or cp.get("role") or ""
    out = {
        "username": str(username or "").strip(),
        "name": str(name or "").strip(),
        "role": str(role or "").strip(),
    }
    return out if out.get("username") or out.get("name") else {}


def _audit_test_started_from_checkpoint(cp) -> None:
    """Ensure a Test started audit exists for a power-loss mid-test recovery."""
    if not isinstance(cp, dict) or not cp:
        return
    if cp.get("_testStartedAudited"):
        return
    rtype = str(cp.get("type") or "test").strip().lower()
    action = "Quick test started" if cp.get("isQuickTest") or (isinstance(cp.get("testData"), dict) and cp.get("testData").get("isQuickTest")) else "Test started"
    if rtype == "validation":
        action = "Validation started"
    elif rtype == "calibration":
        action = "Calibration started"
    product = cp.get("productName") or (cp.get("recipe") or {}).get("productName") or ""
    batch = cp.get("batchNumber") or (cp.get("recipe") or {}).get("batchNumber") or ""
    details_parts = [p for p in (product, batch) if p]
    details = ", ".join(details_parts) if details_parts else "Test run in progress"
    start = cp.get("testStartTime") or ((cp.get("testData") or {}) if isinstance(cp.get("testData"), dict) else {}).get("testStartTime")
    if start:
        details = "{} | start: {}".format(details, start)
    op = _checkpoint_operator_user(cp)
    audit_time = _audit_time_fields()
    # Use real operator when known; otherwise system actor (still visible).
    user = op.get("username") or op.get("name") or "--"
    role = op.get("role") or "--"
    if audit_service.is_hidden_factory_actor(user, role):
        user, role = "--", "--"
    audit_service.log_structured_event(
        user=user,
        role=role,
        action=action,
        details=details,
        event_type="lifecycle",
        entity_type="test" if rtype == "test" else rtype,
        entity_name=product or "test",
        outcome="success",
        request_source="system/startup",
        timestamp_ms=audit_time.get("timestamp_ms"),
        date_time=audit_time.get("date_time"),
        extra={"recoveredAfterPowerLoss": True, "testStartTime": start} if start else {"recoveredAfterPowerLoss": True},
    )


def _audit_power_interruption_logout(user_info: dict, request_source: str = "system/startup") -> None:
    """Audit: user logged out due to power interruption."""
    user_info = user_info if isinstance(user_info, dict) else {}
    un = (user_info.get("username") or user_info.get("name") or "").strip()
    role = (user_info.get("role") or "").strip()
    audit_time = _audit_time_fields()
    if audit_service.is_hidden_factory_actor(un, role):
        # Factory privileged sessions must never appear in audit trails.
        return
    if un:
        details = "User logged out due to {}: {}".format(POWER_INTERRUPTION_REMARKS, un)
        actor_user, actor_role = un, (role or "--")
        if audit_service.is_hidden_factory_actor(actor_user, actor_role):
            actor_user, actor_role = "--", "--"
    else:
        details = "User logged out due to {}".format(POWER_INTERRUPTION_REMARKS)
        actor_user, actor_role = "--", "--"
    audit_service.log_structured_event(
        user=actor_user,
        role=actor_role,
        action="Power interruption logout",
        outcome="success",
        entity_type="session",
        entity_name="logout",
        details=details,
        event_type="compliance",
        reason=POWER_INTERRUPTION_REMARKS,
        target_user=un or None,
        extra={"lastKnownRole": role} if role else None,
        request_source=request_source,
        timestamp_ms=audit_time.get("timestamp_ms"),
        date_time=audit_time.get("date_time"),
    )
    try:
        key = (un or "--").strip().lower()
        last_map = getattr(app, "_last_power_interrupt_logout_ms", None)
        if not isinstance(last_map, dict):
            last_map = {}
        last_map[key] = int(time.time() * 1000)
        app._last_power_interrupt_logout_ms = last_map
    except Exception:
        pass


def _mark_checkpoint_esp_command(command_label: str) -> None:
    """Once START checkpoint exists, any ESP measure/backoff command commits the run as started."""
    try:
        cp = data_service.get_test_run_data()
        if not isinstance(cp, dict) or not cp:
            return
        if not _checkpoint_is_mid_test(cp):
            return
        now_iso = _utc_now_iso()
        changed = False
        if not cp.get("testStartTime"):
            cp["testStartTime"] = now_iso
            td = cp.get("testData") if isinstance(cp.get("testData"), dict) else {}
            td = dict(td)
            td.setdefault("testStartTime", now_iso)
            cp["testData"] = td
            changed = True
        if not cp.get("_espCommandSentAt"):
            cp["_espCommandSentAt"] = now_iso
            cp["_espCommand"] = str(command_label or "")[:32]
            changed = True
        if str(cp.get("_checkpointPhase") or "").strip().lower() != "running":
            if str(cp.get("_checkpointPhase") or "").strip().lower() != "awaiting-approval":
                cp["_checkpointPhase"] = "running"
                changed = True
        cp["_checkpointAt"] = now_iso
        if changed or True:
            # Always refresh checkpoint time while ESP is actively commanded.
            data_service.save_test_run_data(cp)
    except Exception:
        app.logger.exception("Failed to mark ESP command on test checkpoint")


def _audit_test_started_on_checkpoint_save(body: dict) -> dict:
    """On first running checkpoint after START, persist Test started audit immediately."""
    body = dict(body or {})
    phase = str(body.get("_checkpointPhase") or "").strip().lower()
    if phase not in ("running", "awaiting-approval"):
        return body
    if body.get("_testStartedAudited"):
        return body
    prev = data_service.get_test_run_data()
    if isinstance(prev, dict) and prev.get("_testStartedAudited"):
        body["_testStartedAudited"] = True
        return body
    # Ensure start timestamp exists at the moment START is committed.
    if not body.get("testStartTime"):
        body["testStartTime"] = _utc_now_iso()
    td = body.get("testData") if isinstance(body.get("testData"), dict) else {}
    td = dict(td)
    td.setdefault("testStartTime", body.get("testStartTime"))
    body["testData"] = td
    rtype = str(body.get("type") or "test").strip().lower()
    action = "Quick test started" if body.get("isQuickTest") or td.get("isQuickTest") else "Test started"
    if rtype == "validation":
        action = "Validation started"
    product = body.get("productName") or (body.get("recipe") or {}).get("productName") or ""
    batch = body.get("batchNumber") or (body.get("recipe") or {}).get("batchNumber") or ""
    details_parts = [p for p in (product, batch) if p]
    details = ", ".join(details_parts) if details_parts else "Test run started"
    details = "{} | start: {}".format(details, body.get("testStartTime"))
    try:
        actor = _audit_actor()
    except Exception:
        cur = data_service.get_current_user() or {}
        actor = {
            "user": cur.get("username") or cur.get("name") or "--",
            "role": cur.get("role") or "--",
        }
    audit_time = _audit_time_fields()
    audit_service.log_structured_event(
        user=actor.get("user"),
        role=actor.get("role"),
        action=action,
        details=details,
        event_type="lifecycle",
        entity_type="test" if rtype == "test" else rtype,
        entity_name=product or "test",
        outcome="success",
        request_source="PUT /api/data/test-run/checkpoint",
        timestamp_ms=audit_time.get("timestamp_ms"),
        date_time=audit_time.get("date_time"),
        extra={"testStartTime": body.get("testStartTime")},
    )
    body["_testStartedAudited"] = True
    return body


def _abort_pending_reports_after_power_loss(session_username=None, checkpoint: dict = None):
    """Mark pending test/validation reports as aborted after unclean shutdown (power loss).

    No Pass/Fail is requested — remarks are set to power interruption.
    Aborts every pending test/validation report (machine-wide power loss).
    """
    aborted = 0
    for report in data_service.list_reports("all", include_pending=True) or []:
        rtype = (report.get("type") or "").strip().lower()
        if rtype not in ("test", "validation", "calibration"):
            continue
        if (report.get("reportApprovalStatus") or "").strip().lower() != "pending":
            continue
        report = _persist_power_loss_aborted_report(report, checkpoint)
        _audit_power_loss_aborted_report(report)
        aborted += 1
    return aborted


def _create_aborted_report_from_power_loss_checkpoint(session_username=None):
    """If a test/validation was in progress (checkpoint) but no pending report existed, save an aborted report."""
    cp = data_service.get_test_run_data()
    if not isinstance(cp, dict) or not cp:
        return 0
    # If checkpoint points at a still-pending report, abort it here (do not assume the
    # list-scan path already did — races can leave it pending).
    pending_id = cp.get("_pendingReportId") or cp.get("id")
    if pending_id is not None:
        try:
            existing = data_service.get_report(int(pending_id))
        except Exception:
            existing = None
        if existing and str(existing.get("reportApprovalStatus") or "").strip().lower() == "pending":
            report = _persist_power_loss_aborted_report(existing, cp)
            _audit_power_loss_aborted_report(report)
            data_service.clear_test_run_data()
            return 1
        if existing and str(existing.get("reportApprovalStatus") or "").strip().lower() == "aborted":
            data_service.clear_test_run_data()
            return 0
    rtype = (cp.get("type") or "").strip().lower()
    if rtype not in ("test", "validation", "calibration"):
        data_service.clear_test_run_data()
        return 0
    td = cp.get("testData") if isinstance(cp.get("testData"), dict) else {}
    report_data = dict(cp)
    # Keep timing fields for duration; strip internal markers only.
    for k in ("_checkpointAt", "_checkpointPhase", "_pendingReportId", "_testStartedAudited", "_espCommandSentAt", "_espCommand"):
        report_data.pop(k, None)
    recipe = report_data.get("recipe") or (td.get("recipe") if isinstance(td, dict) else None)
    enriched = report_service.generate_report(
        report_data,
        recipe=recipe,
        factory_settings=report_data.get("factorySettings"),
    )
    enriched = _stamp_report_operator(enriched)
    enriched = _persist_power_loss_aborted_report(enriched, cp)
    _audit_power_loss_aborted_report(enriched)
    data_service.clear_test_run_data()
    return 1


def _startup_session_power_audit():
    """If the last run ended without a clean stop while a session was active, log one power-interruption row."""
    try:
        had_clean_shutdown = data_service.consume_app_clean_stop_flag()
        pending = data_service.read_session_power_audit_pending()
        checkpoint = data_service.get_test_run_data()
        mid_test = _checkpoint_is_mid_test(checkpoint)
        # Stale clean-stop flag left after a prior logout / service restart must not
        # block recovery when a mid-test checkpoint (or awaiting-approval report) is still on disk.
        if had_clean_shutdown and mid_test:
            had_clean_shutdown = False
            app.logger.warning(
                "Ignoring stale clean-stop flag; mid-test checkpoint present — treating as unclean shutdown"
            )

        # Mid-test checkpoints ALWAYS recover — clean-stop must never skip report generation.
        should_recover_reports = mid_test or (
            (not had_clean_shutdown) and bool(pending)
        )
        # Also abort any pending reports on unclean start even without session pending
        # (e.g. pending file lost but reports.json still has pending approval rows).
        if not had_clean_shutdown and not should_recover_reports:
            try:
                for report in data_service.list_reports("all", include_pending=True) or []:
                    rtype = (report.get("type") or "").strip().lower()
                    if rtype not in ("test", "validation", "calibration"):
                        continue
                    if (report.get("reportApprovalStatus") or "").strip().lower() == "pending":
                        should_recover_reports = True
                        break
            except Exception:
                pass

        if should_recover_reports:
            # 1) Test started (if START had committed a checkpoint but audit never flushed)
            if mid_test:
                try:
                    _audit_test_started_from_checkpoint(checkpoint)
                except Exception:
                    app.logger.exception("Test started recovery audit failed")
            # 2) Power interruption report saved (with exact duration)
            try:
                _abort_pending_reports_after_power_loss(None, checkpoint if mid_test else None)
                created = _create_aborted_report_from_power_loss_checkpoint(None)
                if mid_test and not created:
                    # Checkpoint still present but create returned 0 (e.g. already aborted id) —
                    # ensure we still clear so we do not loop forever; create() clears on success.
                    pass
            except Exception:
                app.logger.exception("Abort pending reports after power loss failed")
            # 3) User logged out due to power interruption
            logout_user = None
            if pending and (pending.get("username") or pending.get("name")):
                logout_user = pending
            else:
                logout_user = _checkpoint_operator_user(checkpoint) or data_service.get_current_user()
            if logout_user and not (isinstance(pending, dict) and pending.get("powerAuditLogged")):
                try:
                    _audit_power_interruption_logout(logout_user)
                except Exception:
                    app.logger.exception("Power interruption logout audit failed")
                if pending:
                    pending = dict(pending)
                    pending["powerAuditLogged"] = True
                    data_service.write_session_power_audit_pending(pending)
        elif pending and had_clean_shutdown and pending.get("powerAuditLogged"):
            pending = dict(pending)
            pending.pop("powerAuditLogged", None)
            data_service.write_session_power_audit_pending(pending)
        # Clean stop (service restart / orderly shutdown): leave pending reports alone.
        # They stay awaiting approval so a verifier can still sign after reboot.
        # Only unclean power loss (branch above) converts pending -> aborted.
        cur = data_service.get_current_user()
        if cur:
            if not pending:
                data_service.write_session_power_audit_pending(cur)
        else:
            data_service.delete_session_power_audit_pending()
        audit_service.prune_power_interruption_overflow(keep=10)
        # Kiosk always requires a fresh login after power-on or service restart.
        data_service.clear_current_user()
    except Exception:
        app.logger.exception("Startup session power audit failed")



def _register_clean_shutdown_atexit():
    """Mark clean shutdown on normal process exit (pending reports recovered on next start)."""

    def _on_exit():
        try:
            data_service.touch_app_clean_stop_flag()
        except Exception:
            pass

    try:
        atexit.register(_on_exit)
    except Exception:
        pass

def _register_clean_shutdown_signals():
    """Mark clean shutdown on SIGTERM/SIGINT (keep handler minimal to avoid stop deadlocks)."""

    def _handler(signum, frame):
        try:
            data_service.touch_app_clean_stop_flag()
        except Exception:
            pass

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError, AttributeError):
            pass


def _require_user_admin_verification():
    return _consume_approval_verify_token("user_admin")


def _approval_verifier_member(verifier: dict) -> dict:
    """Resolve verifier to a member row with featureOverrides for permission checks."""
    if not verifier:
        return {}
    role = str(verifier.get("role") or "").strip().lower()
    if role == "factory":
        return verifier
    un = str(verifier.get("username") or "").strip()
    m = data_service.get_member_by_username(un) if un else None
    return m if m else verifier


def _approval_verifier_eligible_for_recipe(verifier: dict) -> bool:
    """Recipe approval: verifier must have recipe-approve permission (Factory bypass)."""
    vm = _approval_verifier_member(verifier)
    role = str(vm.get("role") or "").strip().lower()
    if role == "factory":
        return True
    return rbac_service.member_has_internal(vm, "recipe-approve")


def _approval_verifier_eligible_for_recipe_disable(verifier: dict) -> bool:
    """Recipe disable: recipe-approve OR recipe-manage (create-recipe) — Factory bypass."""
    vm = _approval_verifier_member(verifier)
    role = str(vm.get("role") or "").strip().lower()
    if role == "factory":
        return True
    return (
        rbac_service.member_has_internal(vm, "recipe-approve")
        or rbac_service.member_has_internal(vm, "recipe-manage")
    )


def _approval_verifier_eligible_for_recipe_enable(verifier: dict) -> bool:
    """Recipe enable: recipe-approve OR recipe-manage (create-recipe) — Factory bypass."""
    return _approval_verifier_eligible_for_recipe_disable(verifier)


def _report_approval_internal_key(report_type: str) -> str:
    """Internal RBAC key for approving a report by type."""
    rtype = str(report_type or "").strip().lower()
    if rtype == "validation":
        return "validation-report-approve"
    if rtype == "calibration":
        return "calibration-report-approve"
    return "test-report-approve"


def _report_view_or_approve_internal_keys():
    """Keys that may list/open reports for viewing or approval (not run access)."""
    return [
        "reports-view",
        "test-report-approve",
        "validation-report-approve",
        "calibration-report-approve",
    ]


def _session_can_view_or_approve_reports() -> bool:
    data_service.refresh_current_user_from_member()
    for key in _report_view_or_approve_internal_keys():
        if _session_has_internal(key):
            return True
    return False


def _session_has_reports_view() -> bool:
    data_service.refresh_current_user_from_member()
    return _session_has_internal("reports-view")


def _session_can_approve_report_type(report_type: str) -> bool:
    data_service.refresh_current_user_from_member()
    return _session_has_internal(_report_approval_internal_key(report_type))


def _resolve_report_type_for_approval_verify(payload) -> str:
    """Resolve report type from approval-verify payload (reportId preferred)."""
    payload = payload or {}
    report_id = payload.get("reportId")
    if report_id is None:
        report_id = payload.get("report_id")
    if report_id is not None:
        try:
            report = data_service.get_report(int(report_id))
            if report:
                return str(report.get("type") or "test").strip().lower() or "test"
        except (TypeError, ValueError):
            pass
    report_type = payload.get("reportType")
    if report_type is None:
        report_type = payload.get("report_type")
    return str(report_type or "test").strip().lower() or "test"


def _approval_verifier_eligible_for_report(verifier: dict, report_type: str = None) -> bool:
    """Report approval: verifier must have type-specific approve permission (Factory bypass)."""
    vm = _approval_verifier_member(verifier)
    role = str(vm.get("role") or "").strip().lower()
    if role == "factory":
        return True
    return rbac_service.member_has_internal(vm, _report_approval_internal_key(report_type))


def _approval_verifier_eligible_for_calibration_start(verifier: dict) -> bool:
    """Pre-calibration authorization: verifier must hold calibration report approval."""
    vm = _approval_verifier_member(verifier)
    role = str(vm.get("role") or "").strip().lower()
    if role == "factory":
        return True
    return rbac_service.member_has_internal(vm, "calibration-report-approve")


def _approval_verifier_eligible_for_export(verifier: dict) -> bool:
    """Export approval: verifier must have export-approve permission (Factory bypass)."""
    vm = _approval_verifier_member(verifier)
    role = str(vm.get("role") or "").strip().lower()
    if role == "factory":
        return True
    return rbac_service.member_has_internal(vm, "export-approve")


def _approval_verifier_eligible_for_user_admin(verifier: dict) -> bool:
    """User disable / admin actions: verifier must have profile-management permission."""
    vm = _approval_verifier_member(verifier)
    role = str(vm.get("role") or "").strip().lower()
    if role == "factory":
        return True
    return rbac_service.member_has_internal(vm, "user-manage")


def _utc_now_iso():
    """Naive local ISO timestamp for reports/labels (hardware RTC wall time)."""
    dt = rtc_service.read_rtc_wall_datetime()
    if dt is not None:
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _username_display(val):
    """Preserve original User ID casing (strip only)."""
    return str(val or "").strip()


def _norm_username(val):
    return _username_display(val).lower()


def _report_operated_by_username(report):
    td = report.get("testData") or {}
    if isinstance(td, dict):
        u = td.get("operatedByUsername") or td.get("employeeId")
        if u:
            return _norm_username(u)
    return _norm_username(report.get("operatedByUsername") or report.get("employeeId"))


def _stamp_report_operator(enriched):
    cur = data_service.get_current_user() or {}
    td = enriched.get("testData")
    if not isinstance(td, dict):
        td = {}
    un = _norm_username(
        enriched.get("operatedByUsername")
        or td.get("operatedByUsername")
        or td.get("employeeId")
        or cur.get("username")
        or cur.get("name")
    )
    name = (
        enriched.get("operatorName")
        or td.get("operatorName")
        or cur.get("name")
        or cur.get("username")
        or "—"
    )
    emp = (
        enriched.get("employeeId")
        or td.get("employeeId")
        or cur.get("username")
        or un
    )
    enriched["operatedByUsername"] = un
    enriched["operatorName"] = name
    enriched["employeeId"] = emp
    td = dict(td)
    td["operatedByUsername"] = un
    td["operatorName"] = name
    td["employeeId"] = emp
    enriched["testData"] = td
    return enriched


def _report_requires_approval(report):
    rtype = (report.get("type") or "").strip().lower()
    return rtype in ("test", "validation", "calibration")


def _is_leak_abort_report(data):
    """Leak / pressure-not-building abort: run aborted, but QA may still Pass/Fail later."""
    if not isinstance(data, dict):
        return False

    def _truthy(v):
        if v is True:
            return True
        return str(v or "").strip().lower() in ("1", "true", "yes")

    td = data.get("testData") if isinstance(data.get("testData"), dict) else {}
    if _truthy(data.get("leakAbort")) or _truthy(td.get("leakAbort")):
        return True
    remarks = str(data.get("remarks") or td.get("remarks") or "").strip().lower()
    if "pressure not building" in remarks or "check for leaks" in remarks:
        return True
    return False


def _validation_report_name_for_outcome(report, outcome_label):
    """Stable validation title. Never embeds 'Pending Approval' (approve later is a status field)."""
    raw = str((report or {}).get("name") or "").strip()
    base = "Validation"
    low = raw.lower()
    subtype = str((report or {}).get("validationSubtype") or "").strip().lower()
    if "usp 1" in low and "usp 2" in low:
        base = "Validation - USP 1 & USP 2"
    elif subtype == "load" or "load" in low:
        base = "Validation - Load"
    elif subtype == "distance" or "distance" in low:
        base = "Validation - Distance"
    elif raw.startswith("Validation - ") and " - " in raw[len("Validation - "):]:
        rest = raw[len("Validation - "):]
        for suffix in ("Pending Approval", "Pass", "Fail", "Aborted", "PASS", "FAIL", "completed"):
            marker = " - " + suffix
            if rest.endswith(marker):
                rest = rest[: -len(marker)]
                break
        if rest.strip():
            base = "Validation - " + rest.strip()
    elif raw.startswith("Validation"):
        base = "Validation"
    label = str(outcome_label or "").strip()
    if not label:
        return base
    return "{} - {}".format(base, label)


def _apply_validation_name_after_approval(report, pf):
    """When a validation report is approved, set Pass/Fail name without Pending Approval."""
    if not isinstance(report, dict):
        return report
    if (report.get("type") or "").strip().lower() != "validation":
        return report
    pf_u = str(pf or "").strip().upper()
    if pf_u not in ("PASS", "FAIL"):
        return report
    label = "Pass" if pf_u == "PASS" else "Fail"
    report["name"] = _validation_report_name_for_outcome(report, label)
    report["status"] = label
    td = report.get("testData")
    if isinstance(td, dict):
        td = dict(td)
        td["status"] = label
        report["testData"] = td
    return report


def _check_report_approved_for_print_export(report=None, report_id=None, report_data=None):
    """Return (json_response, status_code) if blocked, else None."""
    if report is None and report_id is not None:
        report = data_service.get_report(report_id)
    if report is None and report_data:
        report = report_data
    if not report or not _report_requires_approval(report):
        return None
    st = (report.get("reportApprovalStatus") or "").strip().lower()
    if st == "approved":
        return None
    if st == "pending" and _effective_request_role() != "factory":
        body = {
            "ok": False,
            "success": False,
            "error": "Report must be approved before print or export.",
        }
        return jsonify(body), 403
    return None


def _display_role_label(role_str):
    """User-facing role label (canonical casing; Supervisor → Reviewer)."""
    r = str(role_str or "").strip()
    if not r:
        return r
    key = r.lower()
    if key in ("supervisor", "reviewer"):
        return "Reviewer"
    if key == "admin":
        return "Admin"
    if key == "qa":
        return "QA"
    if key == "factory":
        return "Factory"
    if key == "user":
        return "User"
    if key == "operator":
        return "Operator"
    # Normalize ALL-CAPS custom profile-power names (ADMIN → Admin, REV → Rev)
    if r.isupper() and any(ch.isalpha() for ch in r) and len(r) > 1:
        return r.capitalize()
    return r


def _audit_self_approval_rejected(purpose, verified=None, entity_type="", entity_id=None, entity_name="", extra=None):
    """Log segregation-of-duties rejection when a user tries to approve their own work."""
    verified = verified or {}
    purpose = str(purpose or "approval").strip() or "approval"
    cur = {}
    try:
        cur = data_service.get_current_user() or {}
    except Exception:
        cur = {}
    uname = (
        verified.get("username")
        or verified.get("name")
        or cur.get("username")
        or "--"
    )
    role = verified.get("role") or cur.get("role") or "--"
    detail = "Approval rejected: self-approval not permitted ({})".format(purpose)
    if entity_name:
        detail = "{} | {}".format(detail, entity_name)
    elif entity_id is not None:
        detail = "{} | id {}".format(detail, entity_id)
    payload_extra = {"purpose": purpose, "reason": "self_approval_not_permitted"}
    if isinstance(extra, dict):
        payload_extra.update(extra)
    try:
        _audit_event(
            action="Approval rejected",
            outcome="denied",
            entity_type=entity_type or purpose,
            entity_id=entity_id,
            entity_name=entity_name or purpose,
            details=detail,
            target_user=uname,
            reason="Self-approval not permitted",
            signature={
                "mode": "verifier",
                "username": str(uname or "--"),
                "role": _display_role_label(role),
            },
            extra=payload_extra,
        )
    except Exception:
        try:
            app.logger.exception("Failed to write self-approval rejection audit")
        except Exception:
            pass



def _approval_verify_actor_fields(username, role=None, method="credentials"):
    """Attribute approval-verify audits to the person who attempted verification."""
    uname = str(username or "").strip() or "--"
    role_s = str(role or "").strip() or "--"
    return {
        "target_user": uname,
        "actor_user": uname,
        "actor_role": role_s,
        "signature": {
            "mode": str(method or "credentials").strip() or "credentials",
            "username": uname,
            "role": role_s,
        },
    }


def _report_id_from_approval_payload(payload):
    payload = payload or {}
    for key in ("reportId", "report_id", "id"):
        raw = payload.get(key)
        if raw is None or raw == "":
            continue
        try:
            rid = int(raw)
            if rid > 0:
                return rid
        except (TypeError, ValueError):
            continue
    return None


def _approval_verify_self_approval_blocked(purpose, verifier, payload):
    """If verifying report approval for the report operator, block before issuing a token."""
    if str(purpose or "").strip().lower() != "report":
        return None
    rid = _report_id_from_approval_payload(payload)
    if rid is None:
        return None
    report = data_service.get_report(rid)
    if not report:
        return None
    verified_username = _norm_username((verifier or {}).get("username") or (verifier or {}).get("name"))
    if not verified_username:
        return None
    op_keys = set()
    if "_report_operator_identity_keys" in globals():
        op_keys = _report_operator_identity_keys(report) or set()
    else:
        for k in ("operatedByUsername", "employeeId", "operatorUsername", "operator"):
            v = report.get(k)
            if v:
                op_keys.add(_norm_username(v))
        td = report.get("testData") or {}
        if isinstance(td, dict):
            for k in ("operatedByUsername", "employeeId"):
                v = td.get(k)
                if v:
                    op_keys.add(_norm_username(v))
    if verified_username not in op_keys:
        return None
    if "_audit_self_approval_rejected" in globals():
        _audit_self_approval_rejected(
            "report",
            verifier,
            entity_type="report",
            entity_id=rid,
            entity_name="report id {}".format(rid),
            extra={"stage": "approval-verify", "method": str((payload or {}).get("method") or "").strip().lower() or "credentials"},
        )
    return "Operator cannot approve their own report."

def _format_user_group_powers_for_audit(group):
    """Human-readable permission cards granted by a profile-power group."""
    group = group or {}
    allow = group.get("allow") if isinstance(group.get("allow"), list) else []
    labels = []
    try:
        if hasattr(rbac_service, "_permission_card_labels"):
            labels = rbac_service._permission_card_labels([str(x) for x in allow if x])
        elif hasattr(rbac_service, "PERMISSION_CARD_LABELS"):
            mapping = getattr(rbac_service, "PERMISSION_CARD_LABELS") or {}
            labels = [mapping.get(str(x), str(x)) for x in allow if x]
    except Exception:
        labels = [str(x) for x in allow if x]
    if not labels and allow:
        labels = [str(x) for x in allow if x]
    return ", ".join(labels) if labels else "none"


def _member_permission_card_set(member: dict) -> set:
    raw = (member or {}).get("featureOverrides") or {}
    allow = raw.get("allow") if isinstance(raw, dict) else []
    if not isinstance(allow, list):
        return set()
    valid_cards = set(rbac_service.PERMISSION_CARD_KEYS)
    return {str(k or "").strip() for k in allow if str(k or "").strip() in valid_cards}


def _permission_card_labels(keys) -> list:
    """Map permission-card keys to UI labels for audit details.

    Prefer rbac_service.PERMISSION_CARD_LABELS; never raise if the map is missing.
    """
    labels = getattr(rbac_service, "PERMISSION_CARD_LABELS", None) or {}
    ordered = []
    for key in rbac_service.PERMISSION_CARD_KEYS:
        if key in keys:
            ordered.append(labels.get(key, key))
    return ordered


def _member_permission_initial_detail(member: dict, username: str, role: str = "") -> str:
    parts = [
        "Added new user: {} ({})".format(
            username or "--",
            _display_role_label(role) if role else "—",
        )
    ]
    labels = _permission_card_labels(_member_permission_card_set(member))
    if labels:
        parts.append("Permissions granted: {}".format(", ".join(labels)))
    return " | ".join(parts)


def _member_permission_change_detail(before_member: dict, after_member: dict, username: str) -> str:
    before_cards = _member_permission_card_set(before_member)
    after_cards = _member_permission_card_set(after_member)
    enabled = after_cards - before_cards
    disabled = before_cards - after_cards
    if not enabled and not disabled:
        return ""
    parts = ["Profile updated for {}".format(username or "--")]
    enabled_labels = _permission_card_labels(enabled)
    disabled_labels = _permission_card_labels(disabled)
    if enabled_labels:
        parts.append("Permissions granted: {}".format(", ".join(enabled_labels)))
    if disabled_labels:
        parts.append("Permissions revoked: {}".format(", ".join(disabled_labels)))
    return " | ".join(parts)


def _member_profile_change_detail(before_member: dict, after_member: dict, username: str) -> str:
    labels = {
        "name": "Full name",
        "username": "User ID",
        "role": "Role",
        "status": "Status",
    }
    changed = []
    for key, label in labels.items():
        before_val = str((before_member or {}).get(key) or "").strip()
        after_val = str((after_member or {}).get(key) or "").strip()
        if key == "role":
            before_val = _display_role_label(before_val)
            after_val = _display_role_label(after_val)
        if before_val != after_val:
            changed.append("{}: {} -> {}".format(label, before_val or "--", after_val or "--"))
    if not changed:
        return ""
    return "Profile updated for {} | {}".format(username or "--", " | ".join(changed))


def _rbac_member_from_session():
    """Member record (with normalized permissions) for RBAC, or factory stub user."""
    cur = data_service.get_current_user()
    if not cur:
        return None
    role = str((cur or {}).get("role") or "").strip().lower()
    un = str((cur or {}).get("username") or "").strip().upper()
    if role == "factory" or un == data_service.FACTORY_USERNAME.upper():
        return cur
    m = data_service.get_member_by_username(cur.get("username") or "")
    return m if m else cur


def _session_has_internal(internal_key: str) -> bool:
    m = _rbac_member_from_session()
    if not m:
        return False
    return rbac_service.member_has_internal(m, internal_key)


def _try_restore_session_from_request_headers() -> bool:
    """Rehydrate bridge session when the UI still has a user after service restart."""
    if data_service.get_current_user():
        return True
    username = (request.headers.get("X-User-Username") or "").strip()
    if not username:
        return False
    un_upper = username.upper()
    if un_upper == data_service.FACTORY_USERNAME.upper():
        role = (request.headers.get("X-User-Role") or "factory").strip().lower()
        if role != "factory":
            return False
        data_service.save_current_user(
            {
                "username": data_service.FACTORY_USERNAME,
                "role": "factory",
                "name": (request.headers.get("X-User-Name") or "").strip() or "Factory",
            }
        )
        return True
    member = data_service.get_member_by_username(username)
    if not member:
        return False
    status = str(member.get("status") or "active").strip().lower()
    if status in ("locked", "disabled"):
        return False
    user = data_service.sanitize_member_for_client(member) or dict(member)
    data_service.save_current_user(user)
    return True


def _require_auth():
    """Return 401 if no logged-in session."""
    if not data_service.get_current_user():
        _try_restore_session_from_request_headers()
    if not data_service.get_current_user():
        return jsonify({"error": "Unauthorized"}), 401
    return None


def _session_member_id():
    """Logged-in member id from session, or None (e.g. factory stub)."""
    cur = data_service.get_current_user() or {}
    try:
        mid = cur.get("id")
        if mid is None:
            return None
        return int(mid)
    except (TypeError, ValueError):
        return None


def _is_self_member(member_id: int) -> bool:
    """True when the session user is updating/viewing their own member record."""
    try:
        target_id = int(member_id)
    except (TypeError, ValueError):
        return False
    sid = _session_member_id()
    if sid is not None and sid == target_id:
        return True
    cur = data_service.get_current_user() or {}
    member = data_service.get_member(target_id)
    if not member:
        return False
    un_cur = str(cur.get("username") or "").strip().lower()
    un_mem = str(member.get("username") or "").strip().lower()
    return bool(un_cur) and un_cur == un_mem


def _require_user_manage_or_self(member_id: int):
    """Allow user-manage admins or any user accessing their own profile."""
    err = _require_auth()
    if err:
        return err
    if _is_self_member(member_id):
        return None
    return _require_session_internal(
        "user-manage",
        "Forbidden. You do not have permission to manage users.",
    )


def _self_profile_payload_from_request(existing: dict, payload: dict) -> dict:
    """Self-service profile: name, optional password, and permission cards. User ID/role locked."""
    out = dict(existing)
    # Username / role / lock fields stay locked for self-edit.
    out["username"] = existing.get("username")
    out["role"] = existing.get("role")
    if "status" in existing:
        out["status"] = existing.get("status")
    if "failedAttempts" in existing:
        out["failedAttempts"] = existing.get("failedAttempts")
    name = payload.get("name")
    if name is not None and str(name).strip():
        out["name"] = str(name).strip()
    new_pwd = payload.get("password")
    if new_pwd is not None and str(new_pwd).strip():
        pwd_err = _password_strength_error(str(new_pwd))
        if pwd_err:
            raise ValueError(pwd_err)
        out["password"] = str(new_pwd)
    if "featureOverrides" in payload and isinstance(payload.get("featureOverrides"), dict):
        allow = payload.get("featureOverrides", {}).get("allow") or []
        if not isinstance(allow, list):
            allow = []
        out["featureOverrides"] = {"allow": [str(k) for k in allow if k], "deny": []}
    return out


def _resolve_session_member_record():
    """Member row for the logged-in user (not factory)."""
    data_service.refresh_current_user_from_member()
    cur = data_service.get_current_user() or {}
    un = str(cur.get("username") or "").strip()
    if un.upper() == data_service.FACTORY_USERNAME.upper():
        return None, cur
    mid = _session_member_id()
    member = data_service.get_member(mid) if mid is not None else None
    if not member and un:
        member = data_service.get_member_by_username(un)
    return member, cur


def _require_session_internal(internal_key: str, message: str = None):
    """Return Flask error response if session lacks internal permission, else None."""
    err = _require_auth()
    if err:
        return err
    data_service.refresh_current_user_from_member()
    if not _session_has_internal(internal_key):
        msg = message or "Forbidden. You do not have permission for this action."
        return jsonify({"error": msg}), 403
    return None


def _require_any_session_internal(internal_keys, message: str = None):
    """Return Flask error response if session lacks all listed permissions, else None."""
    err = _require_auth()
    if err:
        return err
    data_service.refresh_current_user_from_member()
    for key in internal_keys or []:
        if _session_has_internal(key):
            return None
    msg = message or "Forbidden. You do not have permission for this action."
    return jsonify({"error": msg}), 403


def _session_can_edit_datetime() -> bool:
    """True when the logged-in user may change system date/time (RBAC, not role name alone)."""
    data_service.refresh_current_user_from_member()
    m = _rbac_member_from_session()
    if not m:
        return False
    return rbac_service.member_has_internal(m, "edit-datetime")


def _require_edit_datetime():
    """Return a Flask error response if the session may not change date/time, else None."""
    if not data_service.get_current_user():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    if not _session_can_edit_datetime():
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Forbidden. You do not have permission to change date and time.",
                }
            ),
            403,
        )
    return None


def _verifier_payload_has_internal(verified, internal_key: str) -> bool:
    if not verified:
        return False
    vr = str((verified or {}).get("role") or "").strip().lower()
    if vr == "factory":
        return True
    un = (verified or {}).get("username") or ""
    vm = data_service.get_member_by_username(un) if un else None
    if not vm:
        return False
    return rbac_service.member_has_internal(vm, internal_key)


def _session_role_header():
    return (request.headers.get("X-User-Role") or "").strip().lower()


def _effective_request_role():
    """Role for this request: X-User-Role if present, else logged-in user from server session."""
    hr = _session_role_header()
    if hr:
        return hr
    cur = data_service.get_current_user()
    return str((cur or {}).get("role") or "").strip().lower()


def _is_biometric_enabled():
    settings = data_service.get_factory_settings() or {}
    val = settings.get("biometricEnabled", True)
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() not in ("false", "0", "off", "no", "disabled")


def _is_biometric_transient_error(message):
    """Errors expected during passive biometric polling (not true auth failures)."""
    msg = str(message or "").strip().lower()
    if not msg:
        return False
    transient_markers = (
        "timed out waiting for finger",
        "no finger detected",
        "image too messy",
    )
    return any(marker in msg for marker in transient_markers)


def _can_assign_feature_overrides():
    if _effective_request_role() == "factory":
        return True
    return _session_has_internal("user-add")


def _payload_has_protected_feature_overrides(member_data):
    if not isinstance(member_data, dict):
        return False
    raw = member_data.get("featureOverrides")
    if not isinstance(raw, dict):
        return False
    protected = {"dashboard", "factory-settings", "factory-reset"}
    for k in (raw.get("allow") or []):
        if str(k or "").strip() in protected:
            return True
    for k in (raw.get("deny") or []):
        if str(k or "").strip() in protected:
            return True
    return False



def _stamp_recipe_creator(processed):
    """Immutable creator stamp for SoD (do not overwrite once set)."""
    if _norm_username(processed.get("createdByUsername")):
        return
    cur = data_service.get_current_user() or {}
    display_name = (request.headers.get("X-User-Name") or "").strip() or (
        request.headers.get("X-User-Username") or ""
    ).strip() or (cur.get("name") or "").strip() or (cur.get("username") or "").strip() or ""
    username_raw = (
        (request.headers.get("X-User-Username") or "").strip()
        or (cur.get("username") or "").strip()
        or (cur.get("name") or "").strip()
        or display_name
    )
    username_key = _norm_username(username_raw)
    if not username_key:
        return
    processed["createdByUsername"] = username_key
    processed["createdBy"] = display_name or username_key


def _recipe_verifier_is_current_operator(verified):
    """True when verifier is the currently logged-in session user (legacy SoD fallback)."""
    cur = data_service.get_current_user() or {}
    operator_username = _norm_username(cur.get("username") or cur.get("name"))
    verifier_username = _norm_username((verified or {}).get("username"))
    return bool(operator_username and verifier_username and operator_username == verifier_username)


def _recipe_verifier_is_creator(processed, verified):
    """True when verifier matches the stamped recipe creator."""
    creator = _norm_username((processed or {}).get("createdByUsername"))
    verifier_username = _norm_username((verified or {}).get("username"))
    return bool(creator and verifier_username and creator == verifier_username)


def _recipe_self_approval_blocked(processed, verified):
    """Creator stamp SoD; legacy unstamped recipes fall back to session!=verifier."""
    if _recipe_verifier_is_creator(processed, verified):
        return True
    if not _norm_username((processed or {}).get("createdByUsername")):
        return _recipe_verifier_is_current_operator(verified)
    return False


def _apply_recipe_approval_for_session_creator(processed):
    """Factory saves: approve immediately (no QA/Admin verification). Others: pending."""
    if _effective_request_role() != "factory":
        processed["recipeApprovalStatus"] = "pending"
        for k in (
            "recipeApprovedAt",
            "recipeApprovedBy",
            "recipeApprovalRemarks",
            "recipeApprovedByUsername",
        ):
            processed.pop(k, None)
        _stamp_recipe_creator(processed)
        return
    cur = data_service.get_current_user() or {}
    display_name = (request.headers.get("X-User-Name") or "").strip() or (
        request.headers.get("X-User-Username") or ""
    ).strip() or (cur.get("name") or "").strip() or (cur.get("username") or "").strip() or "Factory"
    username_raw = (
        (request.headers.get("X-User-Username") or "").strip()
        or (cur.get("username") or "").strip()
        or (cur.get("name") or "").strip()
        or display_name
    )
    username_key = _norm_username(username_raw)
    by_line = "{} ({})".format(display_name, _display_role_label("factory"))
    processed["recipeApprovalStatus"] = "approved"
    processed["recipeApprovedAt"] = _utc_now_iso()
    processed["recipeApprovedBy"] = by_line
    processed["recipeApprovedByUsername"] = username_key
    processed["recipeApprovalRemarks"] = ""
    _stamp_recipe_creator(processed)


def _apply_recipe_approval_verify_token(processed, remarks=""):
    """
    When X-Approval-Verify-Token is present, approve a pending recipe in the same save
    (avoids save-then-approve creating duplicate recipes or double writes).
    Returns (error_message or None, applied_via_token bool).
    """
    if (request.headers.get("X-Approval-Verify-Token") or "").strip() == "":
        return None, False
    if processed.get("recipeApprovalStatus") != "pending":
        return None, False
    verified, verify_err = _consume_approval_verify_token("recipe")
    if verify_err:
        return verify_err, False
    if _recipe_self_approval_blocked(processed, verified):
        _audit_self_approval_rejected(
            "recipe",
            verified,
            entity_type="recipe",
            entity_name=(processed.get("productName") or processed.get("name") or ""),
        )
        return "The recipe creator cannot approve their own recipe.", False
    verified_name = (verified.get("name") or verified.get("username") or "—").strip()
    verified_role = (verified.get("role") or "").strip()
    verified_username = _username_display(verified.get("username")) or _norm_username(verified.get("username"))
    by_line = verified_name
    if verified_role:
        by_line = "{} ({})".format(verified_name, _display_role_label(verified_role))
    processed["recipeApprovalStatus"] = "approved"
    processed["recipeApprovedAt"] = _utc_now_iso()
    processed["recipeApprovedBy"] = by_line
    processed["recipeApprovedByUsername"] = verified_username
    processed["recipeApprovalRemarks"] = (remarks or "").strip()
    return None, True


_approval_verify_tokens = {}


def _cleanup_approval_verify_tokens():
    now = int(time.time())
    stale = [token for token, payload in _approval_verify_tokens.items() if int(payload.get("expiresAt", 0)) <= now]
    for token in stale:
        _approval_verify_tokens.pop(token, None)


def _issue_approval_verify_token(verifier_user, purpose, report_type=None):
    _cleanup_approval_verify_tokens()
    now = int(time.time())
    token = secrets.token_urlsafe(24)
    payload = {
        "username": verifier_user.get("username") or "",
        "name": verifier_user.get("name") or verifier_user.get("username") or "",
        "role": str(verifier_user.get("role") or "").strip().lower(),
        "purpose": str(purpose or "recipe").strip().lower(),
        "issuedAt": now,
        "expiresAt": now + APPROVAL_VERIFY_TTL_SECONDS,
    }
    if str(purpose or "").strip().lower() == "report":
        payload["reportType"] = str(report_type or "test").strip().lower() or "test"
    _approval_verify_tokens[token] = payload
    return token, payload


def _consume_approval_verify_token(expected_purpose):
    _cleanup_approval_verify_tokens()
    token = (request.headers.get("X-Approval-Verify-Token") or "").strip()
    if not token:
        return None, "Approval verification is required."
    payload = _approval_verify_tokens.pop(token, None)
    if not payload:
        return None, "Approval verification is invalid or expired."
    exp = str(expected_purpose or "").strip().lower()
    got = str(payload.get("purpose") or "").strip().lower()
    if got != exp:
        return None, "Approval verification was issued for a different action."
    if exp == "report":
        report_type = str(payload.get("reportType") or "test").strip().lower() or "test"
        perm_key = _report_approval_internal_key(report_type)
        if not _verifier_payload_has_internal(payload, perm_key):
            if perm_key == "validation-report-approve":
                return None, "Verifier does not have validation report approval permission."
            if perm_key == "calibration-report-approve":
                return None, "Verifier does not have calibration report approval permission."
            return None, "Verifier does not have test report approval permission."
    elif exp == "calibration":
        if not _verifier_payload_has_internal(payload, "calibration-report-approve"):
            return None, "Verifier does not have calibration report approval permission."
    elif exp == "recipe":
        if not _verifier_payload_has_internal(payload, "recipe-approve"):
            return None, "Verifier does not have recipe approval permission."
    elif exp == "recipe_disable":
        if not (
            _verifier_payload_has_internal(payload, "recipe-manage")
            or _verifier_payload_has_internal(payload, "recipe-approve")
        ):
            return None, "Verifier does not have recipe approval or recipe management permission."
    elif exp == "recipe_enable":
        if not (
            _verifier_payload_has_internal(payload, "recipe-manage")
            or _verifier_payload_has_internal(payload, "recipe-approve")
        ):
            return None, "Verifier does not have recipe approval or recipe management permission."
    elif exp == "user_admin":
        if not _verifier_payload_has_internal(payload, "user-manage"):
            return None, "Verifier does not have profile management permission."
    elif exp == "export":
        if not _verifier_payload_has_internal(payload, "export-approve"):
            return None, "Verifier does not have export approval permission."
    else:
        return None, "Invalid approval purpose."
    return payload, None


def _audit_report_pdf_generated(report_id, report=None) -> None:
    """Audit row when a report PDF file is written (approved or aborted only)."""
    if report is None:
        report = data_service.get_report(report_id)
    rid = report_id if report_id is not None else (report or {}).get("id")
    st = str((report or {}).get("reportApprovalStatus") or "").strip().lower()
    if st == "approved":
        pf = str((report or {}).get("approvalPassFail") or "").strip().upper()
        detail = "Report id {}".format(rid)
        if pf:
            detail = "{} | {} | approved PDF".format(detail, pf)
        else:
            detail = "{} | approved PDF".format(detail)
    elif st == "aborted":
        detail = "Report id {} | aborted PDF".format(rid)
    else:
        return
    _audit(None, None, "Report PDF generated", detail)


def _format_report_audit_details(report_id, enriched):
    """Build audit trail details: saved report name, recipe, batch."""
    if not enriched:
        return str(report_id)
    parts = []
    name = enriched.get("name")
    if name:
        parts.append("saved as: {}".format(name))
    else:
        parts.append("report id {}".format(report_id))
    recipe = enriched.get("recipe") or {}
    test_data = enriched.get("testData") or {}
    recipe_inner = test_data.get("recipe") or {}
    rname = (
        recipe.get("productName")
        or recipe.get("name")
        or test_data.get("productName")
        or recipe_inner.get("productName")
        or recipe_inner.get("name")
        or enriched.get("productName")
    )
    if rname:
        parts.append("recipe: {}".format(rname))
    if report_id is not None:
        parts.append("report id {}".format(report_id))
    batch = recipe.get("batchNumber")
    if batch is None or (isinstance(batch, str) and not batch.strip()):
        batch = test_data.get("batchNumber")
    if batch is None or (isinstance(batch, str) and not batch.strip()):
        batch = recipe_inner.get("batchNumber")
    if batch is not None and str(batch).strip() != "":
        parts.append("batch: {}".format(batch))
    return " | ".join(parts)


# =================== STATIC ==========================


@app.route("/api/health")
def health():
    storage_ok = False
    try:
        storage_ok = bool(data_service.storage_is_writable())
    except Exception:
        storage_ok = False
    status = "ok" if storage_ok else "degraded"
    code = 200 if storage_ok else 503
    return jsonify({
        "status": status,
        "storageWritable": storage_ok,
        "storageDir": os.environ.get("STORAGE_DIR", ""),
    }), code


@app.route("/")
def serve_index():
    return send_from_directory(APP_ROOT, "index.html")


@app.route("/<path:path>")
def serve_static(path):     
    return send_from_directory(APP_ROOT, path)


# =================== DATA: RECIPES ==========================


@app.route("/api/data/user-groups", methods=["GET"])
def get_user_groups():
    try:
        err = _require_auth()
        if err:
            return err
        status = (request.args.get("status") or "active").strip().lower()
        groups = data_service.list_user_groups(status=status)
        return jsonify({"groups": groups}), 200
    except Exception as e:
        app.logger.exception("Error listing user groups")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/user-groups", methods=["POST"])
def create_user_group():
    try:
        gate = _require_session_internal("user-manage", "Forbidden. You do not have permission to manage user groups.")
        if gate:
            return gate
        payload = request.get_json(force=True, silent=True) or {}
        group_id = data_service.save_user_group(payload)
        groups = data_service.list_user_groups(status="all")
        created = next((g for g in groups if int(g.get("id") or 0) == int(group_id)), None)
        cur = data_service.get_current_user() or {}
        _audit_event(
            action="User group created",
            outcome="success",
            entity_type="user_group",
            entity_id=group_id,
            entity_name=(created or {}).get("name") or "",
            details="User group created: {} | powers: {}".format(
                (created or {}).get("name") or group_id,
                _format_user_group_powers_for_audit(created),
            ),
            signature={
                "mode": "session",
                "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
                "role": (cur.get("role") or "").strip() or "--",
            },
        )
        return jsonify({"id": group_id, "group": created}), 201
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error creating user group")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/user-groups/<int:group_id>", methods=["PUT"])
def update_user_group(group_id):
    try:
        gate = _require_session_internal("user-manage", "Forbidden. You do not have permission to manage user groups.")
        if gate:
            return gate
        payload = request.get_json(force=True, silent=True) or {}
        payload["id"] = group_id
        data_service.save_user_group(payload)
        groups = data_service.list_user_groups(status="all")
        updated = next((g for g in groups if int(g.get("id") or 0) == int(group_id)), None)
        cur = data_service.get_current_user() or {}
        _audit_event(
            action="User group updated",
            outcome="success",
            entity_type="user_group",
            entity_id=group_id,
            entity_name=(updated or {}).get("name") or "",
            details="User group updated: {} | powers: {}".format(
                (updated or {}).get("name") or group_id,
                _format_user_group_powers_for_audit(updated),
            ),
            signature={
                "mode": "session",
                "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
                "role": (cur.get("role") or "").strip() or "--",
            },
        )
        return jsonify({"id": group_id, "group": updated}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error updating user group")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/user-groups/<int:group_id>", methods=["DELETE"])
def delete_user_group(group_id):
    try:
        gate = _require_session_internal("user-manage", "Forbidden. You do not have permission to manage user groups.")
        if gate:
            return gate
        disabled = data_service.disable_user_group(group_id)
        cur = data_service.get_current_user() or {}
        _audit_event(
            action="User group disabled",
            outcome="success",
            entity_type="user_group",
            entity_id=group_id,
            entity_name=(disabled or {}).get("name") or "",
            details="User group disabled: {}".format((disabled or {}).get("name") or group_id),
            signature={
                "mode": "session",
                "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
                "role": (cur.get("role") or "").strip() or "--",
            },
        )
        return jsonify({"success": True, "group": disabled}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error disabling user group")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/user-groups/<int:group_id>/enable", methods=["POST"])
def enable_user_group_route(group_id):
    try:
        gate = _require_session_internal("user-manage", "Forbidden. You do not have permission to manage user groups.")
        if gate:
            return gate
        enabled = data_service.enable_user_group(group_id)
        cur = data_service.get_current_user() or {}
        _audit_event(
            action="User group enabled",
            outcome="success",
            entity_type="user_group",
            entity_id=group_id,
            entity_name=(enabled or {}).get("name") or "",
            details="User group enabled: {}".format((enabled or {}).get("name") or group_id),
            signature={
                "mode": "session",
                "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
                "role": (cur.get("role") or "").strip() or "--",
            },
        )
        return jsonify({"success": True, "group": enabled}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error enabling user group")
        return jsonify({"error": str(e)}), 500




@app.route("/api/data/recipes", methods=["GET"])
def get_recipes():
    try:
        gate = _require_any_session_internal(
            ["recipe-list", "quick-test", "recipe-test", "recipe-edit"],
            "Forbidden. You do not have permission to view recipes.",
        )
        if gate:
            return gate
        status = str(request.args.get("status") or "active").strip().lower()
        if status not in ("active", "disabled", "all"):
            status = "active"
        recipes = data_service.list_recipes(status=status)
        return jsonify({"recipes": recipes}), 200
    except Exception as e:
        app.logger.exception("Error listing recipes")
        return jsonify({"error": str(e)}), 500


def _recipe_display_name(recipe) -> str:
    return str((recipe or {}).get("productName") or (recipe or {}).get("name") or "").strip()


def _recipe_name_conflict(processed, exclude_id=None):
    """Return a Flask error response when another active recipe already uses this name."""
    name = _recipe_display_name(processed).lower()
    if not name:
        return jsonify({"error": "Recipe name is required."}), 400
    skip = data_service._norm_recipe_id(exclude_id)
    for existing in data_service.list_recipes(status="active") or []:
        if str((existing or {}).get("status") or "active").strip().lower() == "disabled":
            continue
        if skip is not None and data_service._norm_recipe_id(existing.get("id")) == skip:
            continue
        if _recipe_display_name(existing).lower() == name:
            return jsonify({
                "error": "A recipe with this name is already saved.",
            }), 409
    return None


@app.route("/api/data/recipes", methods=["POST"])
def create_recipe():
    try:
        gate = _require_session_internal(
            "recipe-manage",
            "Forbidden. You do not have permission to create recipes.",
        )
        if gate:
            return gate
        recipe_data = request.get_json(force=True, silent=True) or {}
        validation_result = calculation_service.validate_recipe(recipe_data)
        if not validation_result.get("valid", False):
            return jsonify({"error": validation_result.get("error", "Invalid recipe data")}), 400
        processed = calculation_service.process_recipe_form_data(recipe_data)
        _apply_recipe_approval_for_session_creator(processed)
        remarks = (recipe_data.get("recipeApprovalRemarks") or recipe_data.get("remarks") or "").strip()
        tok_err, via_token = _apply_recipe_approval_verify_token(processed, remarks)
        if tok_err:
            return jsonify({"error": tok_err}), 401
        conflict = _recipe_name_conflict(processed)
        if conflict is not None:
            return conflict
        recipe_id = data_service.save_recipe(processed)
        rlabel = processed.get("name") or processed.get("productName") or ""
        rd = "Recipe created: {}".format(rlabel or ("id {}".format(recipe_id)))
        if recipe_id:
            rd = "{} (id {})".format(rd, recipe_id)
        _audit(None, None, "Recipe created", rd)
        if processed.get("recipeApprovalStatus") == "approved":
            if via_token:
                v_user = processed.get("recipeApprovedByUsername") or "--"
                v_role = "--"
                by_line = str(processed.get("recipeApprovedBy") or "")
                if "(" in by_line and by_line.endswith(")"):
                    v_role = by_line[by_line.rfind("(") + 1 : -1].strip() or "--"
                _audit(v_user, v_role, "Recipe approved", rd)
            elif _effective_request_role() == "factory":
                au = (request.headers.get("X-User-Username") or "").strip() or "--"
                _audit(au, "factory", "Recipe approved", rd)
        return jsonify({"id": recipe_id, "recipe": processed}), 201
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error creating recipe")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/recipes/disabled", methods=["GET"])
def get_disabled_recipes():
    try:
        gate = _require_any_session_internal(
            ["disable-recipes", "recipe-manage", "recipe-enable", "recipe-delete", "recipe-approve"],
            "Forbidden. You do not have permission to view disabled recipes.",
        )
        if gate:
            return gate
        return jsonify({"recipes": data_service.list_disabled_recipes()}), 200
    except Exception as e:
        app.logger.exception("Error listing disabled recipes")
        return jsonify({"error": str(e), "recipes": []}), 500


@app.route("/api/data/recipes/<int:recipe_id>", methods=["GET"])
def get_recipe(recipe_id):
    try:
        gate = _require_any_session_internal(
            ["recipe-list", "quick-test", "recipe-test", "recipe-edit"],
            "Forbidden. You do not have permission to view recipes.",
        )
        if gate:
            return gate
        recipe = data_service.get_recipe(recipe_id)
        if recipe:
            return jsonify({"recipe": recipe}), 200
        return jsonify({"error": "Recipe not found"}), 404
    except Exception as e:
        app.logger.exception("Error getting recipe")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/recipes/<int:recipe_id>", methods=["PUT"])
def update_recipe(recipe_id):
    try:
        gate = _require_session_internal(
            "recipe-manage",
            "Forbidden. You do not have permission to edit recipes.",
        )
        if gate:
            return gate
        recipe_data = request.get_json(force=True, silent=True) or {}
        recipe_data["id"] = recipe_id
        validation_result = calculation_service.validate_recipe(recipe_data)
        if not validation_result.get("valid", False):
            return jsonify({"error": validation_result.get("error", "Invalid recipe data")}), 400
        processed = calculation_service.process_recipe_form_data(recipe_data)
        _apply_recipe_approval_for_session_creator(processed)
        remarks = (recipe_data.get("recipeApprovalRemarks") or recipe_data.get("remarks") or "").strip()
        tok_err, via_token = _apply_recipe_approval_verify_token(processed, remarks)
        if tok_err:
            return jsonify({"error": tok_err}), 401
        conflict = _recipe_name_conflict(processed, exclude_id=recipe_id)
        if conflict is not None:
            return conflict
        data_service.save_recipe(processed)
        rlabel = processed.get("name") or processed.get("productName") or ""
        rd = "Recipe id {}".format(recipe_id)
        if rlabel:
            rd = "{}: {}".format(rd, rlabel)
        _audit(None, None, "Recipe edited", rd)
        if processed.get("recipeApprovalStatus") == "approved":
            if via_token:
                v_user = processed.get("recipeApprovedByUsername") or "--"
                v_role = "--"
                by_line = str(processed.get("recipeApprovedBy") or "")
                if "(" in by_line and by_line.endswith(")"):
                    v_role = by_line[by_line.rfind("(") + 1 : -1].strip() or "--"
                _audit(v_user, v_role, "Recipe approved", rd)
            elif _effective_request_role() == "factory":
                au = (request.headers.get("X-User-Username") or "").strip() or "--"
                _audit(au, "factory", "Recipe approved", rd)
        return jsonify({"id": recipe_id, "recipe": processed}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error updating recipe")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/recipes/<int:recipe_id>", methods=["DELETE"])
def delete_recipe(recipe_id):
    try:
        gate = _require_any_session_internal(
            ["recipe-manage", "recipe-delete", "disable-recipes", "recipe-enable", "recipe-approve"],
            "Forbidden. You do not have permission to disable recipes.",
        )
        if gate:
            return gate
        existing = data_service.get_recipe(recipe_id)
        if not existing:
            return jsonify({"error": "Recipe not found"}), 404
        body = request.get_json(force=True, silent=True) or {}
        remarks = (body.get("remarks") or body.get("disableApprovalRemarks") or "").strip()
        cur = data_service.get_current_user() or {}
        disabled_by = (cur.get("name") or cur.get("username") or "—").strip()
        disabled_by_username = _norm_username(cur.get("username") or cur.get("name"))
        role = _effective_request_role()
        verified_role = ""
        if role == "factory":
            display_name = (request.headers.get("X-User-Name") or "").strip() or disabled_by
            username_raw = (
                (request.headers.get("X-User-Username") or "").strip()
                or (cur.get("username") or "").strip()
                or display_name
            )
            verified_role = "factory"
            approver_line = "{} ({})".format(display_name, _display_role_label("factory"))
            approver_username = _norm_username(username_raw)
        else:
            verified, verify_err = _consume_approval_verify_token("recipe_disable")
            if verify_err:
                return jsonify({"error": verify_err}), 401
            verified_name = (verified.get("name") or verified.get("username") or "—").strip()
            verified_role = (verified.get("role") or "").strip()
            approver_line = verified_name
            if verified_role:
                approver_line = "{} ({})".format(verified_name, _display_role_label(verified_role))
            approver_username = _norm_username(verified.get("username"))
        success = data_service.archive_disabled_recipe(
            existing,
            disabled_by=disabled_by,
            disabled_by_username=disabled_by_username,
            disable_approved_by=approver_line,
            disable_approved_by_username=approver_username,
            disable_approval_remarks=remarks,
        )
        if success:
            rlabel = existing.get("productName") or existing.get("name") or ""
            details = "Recipe id {}".format(recipe_id)
            if rlabel:
                details = "{}: {}".format(details, rlabel)
            if remarks:
                details = "{} | remarks: {}".format(details, remarks)
            details = "{} | approved by {}".format(details, approver_line)
            _audit(None, None, "Recipe disabled", details)
            # TTA_AUDIT_ROLE: Roles column must show verifier role (Admin), not session User
            v_role_for_audit = "factory" if role == "factory" else (verified_role or "--")
            _audit(approver_username or None, v_role_for_audit, "Recipe disable approved", details)
            return jsonify({"success": True}), 200
        return jsonify({"error": "Recipe not found"}), 404
    except Exception as e:
        app.logger.exception("Error disabling recipe")
        return jsonify({"error": str(e)}), 500



@app.route("/api/data/recipes/<int:recipe_id>/enable", methods=["POST"])
def enable_recipe(recipe_id):
    """Re-enable a disabled recipe; non-factory requires recipe_enable approval
    (verifier must hold recipe-approve or recipe-manage / create-recipe)."""
    try:
        gate = _require_any_session_internal(
            ["recipe-delete", "disable-recipes", "recipe-enable", "recipe-manage", "recipe-approve"],
            "Forbidden. You do not have permission to enable recipes.",
        )
        if gate:
            return gate
        body = request.get_json(force=True, silent=True) or {}
        remarks = (body.get("remarks") or body.get("enableApprovalRemarks") or "").strip()
        cur = data_service.get_current_user() or {}
        role = _effective_request_role()
        verified_role = ""
        if role == "factory":
            display_name = (request.headers.get("X-User-Name") or "").strip() or (
                (cur.get("name") or cur.get("username") or "Factory").strip()
            )
            username_raw = (
                (request.headers.get("X-User-Username") or "").strip()
                or (cur.get("username") or "").strip()
                or display_name
            )
            verified_role = "factory"
            approver_line = "{} ({})".format(display_name, _display_role_label("factory"))
            approver_username = _norm_username(username_raw)
        else:
            verified, verify_err = _consume_approval_verify_token("recipe_enable")
            if verify_err:
                return jsonify({"error": verify_err}), 401
            verified_name = (verified.get("name") or verified.get("username") or "—").strip()
            verified_role = (verified.get("role") or "").strip()
            approver_line = verified_name
            if verified_role:
                approver_line = "{} ({})".format(verified_name, _display_role_label(verified_role))
            approver_username = _norm_username(verified.get("username"))
        updated = data_service.enable_recipe(recipe_id)
        if updated:
            # Persist enable-approval metadata when present on record
            try:
                recipes = data_service.list_recipes(status="all")
                rid = recipe_id
                for i, r in enumerate(recipes):
                    if int(r.get("id") or 0) == int(rid):
                        r = dict(r)
                        r["enableApprovedBy"] = approver_line
                        r["enableApprovedByUsername"] = approver_username or "--"
                        r["enableApprovalRemarks"] = remarks
                        recipes[i] = r
                        # save via enable already saved; rewrite metadata
                        path = data_service._get_storage_path("recipes.json")
                        data_service._save_json_file(path, recipes)
                        if hasattr(data_service, "_mirror_critical_list"):
                            data_service._mirror_critical_list("recipes.json", recipes)
                        updated = r
                        break
            except Exception:
                app.logger.exception("Failed to persist enable-approval metadata")
            rlabel = updated.get("productName") or updated.get("name") or ""
            details = "Recipe id {}".format(recipe_id)
            if rlabel:
                details = "{}: {}".format(details, rlabel)
            if remarks:
                details = "{} | remarks: {}".format(details, remarks)
            details = "{} | approved by {}".format(details, approver_line)
            _audit(None, None, "Enable Recipe", details)
            # TTA_AUDIT_ROLE
            _audit(approver_username or None, verified_role or "--", "Recipe enable approved", details)
            return jsonify({"success": True, "recipe": updated}), 200
        return jsonify({"error": "Recipe not found"}), 404
    except Exception as e:
        app.logger.exception("Error enabling recipe")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/recipes/<int:recipe_id>/approve", methods=["POST"])
def approve_recipe(recipe_id):
    try:
        verified, verify_err = _consume_approval_verify_token("recipe")
        if verify_err:
            return jsonify({"ok": False, "error": verify_err}), 401
        body = request.get_json(force=True, silent=True) or {}
        remarks = (body.get("remarks") or "").strip()
        approver_name = (body.get("approverName") or "").strip()
        role_header = (request.headers.get("X-User-Role") or "").strip()
        recipe = data_service.get_recipe(recipe_id)
        if not recipe:
            return jsonify({"ok": False, "error": "Recipe not found"}), 404
        verified_username = _norm_username(verified.get("username"))
        verified_username_display = _username_display(verified.get("username")) or verified_username
        if _recipe_self_approval_blocked(recipe, verified):
            _audit_self_approval_rejected(
                "recipe",
                verified,
                entity_type="recipe",
                entity_id=recipe_id,
                entity_name=(recipe.get("productName") or recipe.get("name") or ""),
            )
            return jsonify({"ok": False, "error": "The recipe creator cannot approve their own recipe."}), 403
        st = recipe.get("recipeApprovalStatus")
        if st == "approved":
            existing_approver = _norm_username(recipe.get("recipeApprovedByUsername"))
            if existing_approver and existing_approver == verified_username:
                return jsonify({"ok": False, "error": "Same person cannot approve twice"}), 409
            return jsonify({"ok": True, "recipe": recipe}), 200
        if st not in (None, "pending"):
            return jsonify({"ok": False, "error": "Invalid approval state"}), 400
        if st is None:
            return jsonify({"ok": False, "error": "Legacy recipe does not require approval"}), 400
        verified_name = (verified.get("name") or verified.get("username") or approver_name or "—").strip()
        verified_role = (verified.get("role") or role_header or "").strip()
        by_line = verified_name
        if verified_role:
            by_line = "{} ({})".format(verified_name, _display_role_label(verified_role))
        recipe["recipeApprovalStatus"] = "approved"
        recipe["recipeApprovedAt"] = _utc_now_iso()
        recipe["recipeApprovedBy"] = by_line
        recipe["recipeApprovedByUsername"] = verified_username_display
        recipe["recipeApprovalRemarks"] = remarks
        data_service.save_recipe(recipe)
        rname = (recipe.get("productName") or recipe.get("name") or "").strip()
        rdetail = "Recipe id {} | verified by {}".format(recipe_id, verified_name)
        if rname:
            rdetail = "{} | recipe: {}".format(rdetail, rname)
        batch = recipe.get("batchNumber")
        if batch is not None and str(batch).strip():
            rdetail = "{} | batch: {}".format(rdetail, str(batch).strip())
        v_audit_user = verified.get("username") or verified_username_display or verified_name
        v_audit_role = (verified.get("role") or "").strip() or "--"
        _audit(
            v_audit_user,
            v_audit_role,
            "Recipe approved",
            rdetail,
        )
        return jsonify({"ok": True, "recipe": recipe}), 200
    except Exception as e:
        app.logger.exception("Error approving recipe")
        return jsonify({"ok": False, "error": str(e)}), 500


# =================== DATA: TEST / VALIDATION RUN CHECKPOINT (power-loss recovery) ==========================


@app.route("/api/data/test-run/checkpoint", methods=["PUT"])
def put_test_run_checkpoint():
    """Persist in-progress test or validation run so a report can be saved after unclean shutdown."""
    try:
        gate = _require_auth()
        if gate:
            return gate
        gate = _require_any_session_internal(
            ["quick-test", "recipe-test", "validation-test"],
            "Forbidden. You do not have permission to run tests or validation.",
        )
        if gate:
            return gate
        body = request.get_json(force=True, silent=True) or {}
        if not body:
            return jsonify({"ok": False, "error": "Checkpoint body required"}), 400
        # Preserve the earliest Start-send timestamp across heartbeat syncs.
        prev = data_service.get_test_run_data()
        if isinstance(prev, dict) and prev:
            prev_start = prev.get("testStartTime") or (
                (prev.get("testData") or {}).get("testStartTime")
                if isinstance(prev.get("testData"), dict)
                else None
            )
            body_start = body.get("testStartTime") or (
                (body.get("testData") or {}).get("testStartTime")
                if isinstance(body.get("testData"), dict)
                else None
            )
            prev_dt = _parse_report_dt(prev_start)
            body_dt = _parse_report_dt(body_start)
            keep_start = None
            if prev_dt is not None and body_dt is not None:
                keep_start = prev_start if prev_dt <= body_dt else body_start
            elif prev_start:
                keep_start = prev_start
            if keep_start:
                body["testStartTime"] = keep_start
                td = body.get("testData") if isinstance(body.get("testData"), dict) else {}
                td = dict(td)
                td["testStartTime"] = keep_start
                body["testData"] = td
            if prev.get("_testStartedAudited") and not body.get("_testStartedAudited"):
                body["_testStartedAudited"] = True
            if prev.get("_espCommandSentAt") and not body.get("_espCommandSentAt"):
                body["_espCommandSentAt"] = prev.get("_espCommandSentAt")
                body["_espCommand"] = prev.get("_espCommand") or body.get("_espCommand")
        # START (or first post-START update) commits the run as started for power-loss recovery.
        body = _audit_test_started_on_checkpoint_save(body)
        data_service.save_test_run_data(body)
        return jsonify({"ok": True, "testStartedAudited": bool(body.get("_testStartedAudited"))}), 200
    except Exception as e:
        app.logger.exception("Error saving test run checkpoint")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/test-run/checkpoint", methods=["DELETE"])
def delete_test_run_checkpoint():
    try:
        gate = _require_auth()
        if gate:
            return gate
        data_service.clear_test_run_data()
        return jsonify({"ok": True}), 200
    except Exception as e:
        app.logger.exception("Error clearing test run checkpoint")
        return jsonify({"ok": False, "error": str(e)}), 500


# =================== DATA: REPORTS ==========================


@app.route("/api/data/reports", methods=["GET"])
def get_reports():
    try:
        # Approve-only profiles (report-approve cards, no run / no reports-view) must list Unapproved.
        gate = _require_any_session_internal(
            _report_view_or_approve_internal_keys(),
            "Forbidden. You do not have permission to view reports.",
        )
        if gate:
            return gate
        filter_type = request.args.get("filter", "all")
        # Without reports-view, only pending approval queue — do not expose the full archive.
        if not _session_has_reports_view():
            filter_type = "unapproved"
        reports = data_service.list_reports(filter_type)
        if not _session_has_reports_view():
            # Further restrict to types this session may approve.
            filtered = []
            for r in reports or []:
                if not isinstance(r, dict):
                    continue
                rt = str(r.get("type") or "test").strip().lower() or "test"
                if _session_can_approve_report_type(rt):
                    filtered.append(r)
            reports = filtered
        return jsonify({"reports": reports}), 200
    except Exception as e:
        app.logger.exception("Error listing reports")
        return jsonify({"error": str(e)}), 500




def _audit_report_created(report_id, enriched):
    """Write audit row for a newly saved report/test/validation."""
    details = _format_report_audit_details(report_id, enriched)
    approval_st = str(enriched.get("reportApprovalStatus") or "").strip().lower()
    if approval_st == "pending":
        details = "{} | awaiting approval (listed under Unapproved)".format(details)
    elif approval_st == "aborted":
        details = "{} | aborted".format(details)
    rtype = (enriched.get("type") or "").strip().lower()
    if rtype == "test":
        td = enriched.get("testData") or {}
        recipe = enriched.get("recipe") or td.get("recipe") or {}
        pname = str(recipe.get("productName") or td.get("productName") or "").strip()
        recipe_id = recipe.get("id")
        is_quick = pname.lower() == "quick test" or (recipe_id is None and bool(pname))
        action = "Quick test performed" if is_quick else "Test performed"
        _audit(None, None, action, details)
    elif rtype == "validation":
        _audit(None, None, "Validation performed", details)
    else:
        _audit(None, None, "Report saved", details)

@app.route("/api/data/reports", methods=["POST"])
def create_report():
    try:
        report_data = request.get_json(force=True, silent=True) or {}
        rtype = (report_data.get("type") or "").strip().lower()
        if rtype == "validation":
            gate = _require_session_internal(
                "validation-test",
                "Forbidden. You do not have permission to run validation.",
            )
        elif rtype == "test":
            gate = _require_any_session_internal(
                ["quick-test", "recipe-test"],
                "Forbidden. You do not have permission to save test reports.",
            )
        elif rtype == "calibration":
            gate = _require_session_internal(
                "calibration-menu",
                "Forbidden. You do not have permission to save calibration reports.",
            )
        else:
            gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to save reports.")
        if gate:
            return gate
        recipe = report_data.get("recipe") or (report_data.get("testData") or {}).get("recipe")
        enriched = report_service.generate_report(
            report_data,
            recipe=recipe,
            factory_settings=report_data.get("factorySettings"),
        )
        if (enriched.get("type") or "").strip().lower() in ("test", "validation", "calibration"):
            enriched = _stamp_report_operator(enriched)
            td = enriched.get("testData") if isinstance(enriched.get("testData"), dict) else {}
            run_status = str(td.get("status") or enriched.get("status") or "").strip().lower()
            leak_abort = _is_leak_abort_report(enriched) or _is_leak_abort_report(report_data)
            # Approve later: Pass/Fail is decided on the approval panel, not baked into the title.
            # Clean operator abort → aborted (no approve). Leak/sample-failure abort → pending approve.
            if run_status == "aborted" and not leak_abort:
                enriched["reportApprovalStatus"] = "aborted"
                if (enriched.get("type") or "").strip().lower() == "validation":
                    enriched["name"] = _validation_report_name_for_outcome(enriched, "Aborted")
            else:
                enriched["reportApprovalStatus"] = "pending"
                for k in ("approvalPassFail", "approvalRemarks", "approvedBy", "approvedAt", "approvedByUsername"):
                    enriched.pop(k, None)
                if (enriched.get("type") or "").strip().lower() == "validation":
                    nm = str(enriched.get("name") or "")
                    if re.search(r"pending\s*approval", nm, flags=re.I) or not nm.strip():
                        enriched["name"] = _validation_report_name_for_outcome(enriched, None)
        report_id = data_service.save_report(enriched)
        enriched = report_service.enrich_report_context({**enriched, "id": report_id})
        data_service.save_report(enriched)
        approval_st = str(enriched.get("reportApprovalStatus") or "").strip().lower()
        if approval_st == "pending":
            _remove_report_pdf_file(report_id)
        else:
            try:
                print_service.save_report_text_files(enriched, report_id, REPORTS_DIR)
            except Exception:
                pass
        _audit_report_created(report_id, enriched)
        return jsonify({"id": report_id, "report": enriched}), 201
    except Exception as e:
        app.logger.exception("Error creating report")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/reports/<int:report_id>/approve", methods=["POST"])
def approve_report(report_id):
    try:
        token = (request.headers.get("X-Approval-Verify-Token") or "").strip()
        verified = None
        if token:
            verified, verify_err = _consume_approval_verify_token("report")
            if verify_err:
                return jsonify({"ok": False, "error": verify_err}), 401
        else:
            # Factory: no verifier modal — same trust model as recipe save (header + server session).
            if _effective_request_role() != "factory":
                return jsonify({"ok": False, "error": "Approval verification is required."}), 401
            cur = data_service.get_current_user() or {}
            display_name = (request.headers.get("X-User-Name") or "").strip() or (
                (cur.get("name") or "").strip() or (cur.get("username") or "").strip() or "Factory"
            )
            username_raw = (
                (request.headers.get("X-User-Username") or "").strip()
                or (cur.get("username") or "").strip()
                or (cur.get("name") or "").strip()
                or display_name
            )
            verified = {
                "username": username_raw,
                "name": display_name,
                "role": "factory",
            }
        body = request.get_json(force=True, silent=True) or {}
        # Hardness: single Pass/Fail (TapDensity-style). Do not require drum1/drum2.
        pf = (body.get("passFail") or body.get("pass_fail") or "").strip().upper()
        if pf not in ("PASS", "FAIL"):
            return jsonify({"ok": False, "error": "passFail must be PASS or FAIL"}), 400
        remarks = (body.get("remarks") or "").strip()
        approver_name = (body.get("approverName") or "").strip()
        role_header = (request.headers.get("X-User-Role") or "").strip()
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"ok": False, "error": "Report not found"}), 404
        if token and verified:
            token_report_type = str(verified.get("reportType") or "test").strip().lower() or "test"
            actual_report_type = str(report.get("type") or "test").strip().lower() or "test"
            if token_report_type != actual_report_type:
                return jsonify(
                    {"ok": False, "error": "Approval verification was issued for a different report type."}
                ), 401
        verified_username = _norm_username(verified.get("username"))
        verified_username_display = _username_display(verified.get("username")) or verified_username
        st_raw = report.get("reportApprovalStatus")
        st = str(st_raw or "").strip().lower()
        if st_raw is None:
            return jsonify({"ok": False, "error": "Report does not require approval"}), 400
        if st == "approved":
            existing_approver = _norm_username(report.get("approvedByUsername"))
            if existing_approver and existing_approver == verified_username:
                return jsonify({"ok": False, "error": "Same person cannot approve twice"}), 409
            return jsonify({"ok": True, "report": report, "preview": report_service.get_report_preview_data(report)}), 200
        if st == "aborted":
            return jsonify({
                "ok": False,
                "error": "Report was aborted (power interruption) and cannot be approved.",
                "reportApprovalStatus": "aborted",
            }), 400
        if st != "pending":
            return jsonify({
                "ok": False,
                "error": "Invalid approval state",
                "reportApprovalStatus": st_raw,
            }), 400
        op_username = _report_operated_by_username(report)
        if op_username and verified_username == op_username and _effective_request_role() != "factory":
            _audit_self_approval_rejected(
                "report",
                verified,
                entity_type="report",
                entity_id=report_id,
                entity_name="report id {}".format(report_id),
            )
            return jsonify({"ok": False, "error": "Operator cannot approve their own report."}), 403
        verified_name = (verified.get("name") or verified.get("username") or approver_name or "—").strip()
        # Name + employee id only (same shape as Operated by) — do not append role.
        by_line = verified_name
        report["reportApprovalStatus"] = "approved"
        report["approvalPassFail"] = pf
        report["status"] = pf
        report["approvalRemarks"] = remarks
        report["approvedBy"] = by_line
        report["approvedByUsername"] = verified_username_display
        report["approvedByEmployeeId"] = verified_username_display or "--"
        report["approvedAt"] = _utc_now_iso()
        # Drop TapDensity drum fields if present on older records
        report.pop("drumPassFail", None)
        td = report.get("testData")
        if isinstance(td, dict):
            td = dict(td)
            td["approvalPassFail"] = pf
            td["status"] = pf
            td["approvedBy"] = by_line
            td["approvedByUsername"] = verified_username_display
            td["approvedByEmployeeId"] = verified_username_display or "--"
            td.pop("drumPassFail", None)
            report["testData"] = td
        report = _apply_validation_name_after_approval(report, pf)
        data_service.save_report(report)
        try:
            print_service.save_report_text_files(report, report_id, REPORTS_DIR)
        except Exception:
            pass
        pdf_ok = False
        try:
            pdf_ok = _generate_report_pdf_file(report_id, write_audit=False)
        except Exception:
            app.logger.exception("Approved-report PDF generation failed for id %s", report_id)
        rtype = (report.get("type") or "").strip().lower()
        if pf == "PASS" and rtype in ("validation", "calibration"):
            try:
                # Due dates are already persisted + audited at confirmCalibrationDue
                # ("Calibration due date set"). Re-apply stash silently if needed; no second audit.
                applied = report_service.apply_pending_validation_due_dates(report)
                if applied and report.get("pendingValidationDue") is not None:
                    report.pop("pendingValidationDue", None)
                    data_service.save_report(report)
            except Exception:
                app.logger.exception("Failed to apply pending validation due dates after approval")
        if pdf_ok:
            _audit_report_pdf_generated(report_id, report)
        ctx = _format_report_audit_details(report_id, report)
        appr_detail = "{} | {} | verified by {} ({})".format(
            ctx, pf, verified_name, verified_username_display or "--"
        )
        v_audit_user = verified.get("username") or verified_username_display or verified_name
        v_audit_role = (verified.get("role") or "").strip() or "--"
        _audit(
            v_audit_user,
            v_audit_role,
            "Report approved",
            appr_detail,
        )
        return jsonify({"ok": True, "report": report, "preview": report_service.get_report_preview_data(report)}), 200
    except Exception as e:
        app.logger.exception("Error approving report")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/reports/<int:report_id>/abort", methods=["POST"])
def abort_report(report_id):
    """Discard a pending report that was never approved (not listed until approved)."""
    try:
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"ok": False, "error": "Report not found"}), 404
        rtype = (report.get("type") or "").strip().lower()
        if rtype == "validation":
            gate = _require_session_internal(
                "validation-test",
                "Forbidden. You do not have permission to abort validation reports.",
            )
        elif rtype == "test":
            gate = _require_any_session_internal(
                ["quick-test", "recipe-test"],
                "Forbidden. You do not have permission to abort test reports.",
            )
        elif rtype == "calibration":
            gate = _require_session_internal(
                "calibration-menu",
                "Forbidden. You do not have permission to abort calibration reports.",
            )
        else:
            gate = _require_session_internal("reports-view", "Forbidden.")
        if gate:
            return gate
        if rtype not in ("test", "validation", "calibration"):
            return jsonify({"ok": False, "error": "Report type cannot be aborted"}), 400
        st = (report.get("reportApprovalStatus") or "").strip().lower()
        if st != "pending":
            return jsonify({"ok": False, "error": "Only unapproved reports can be discarded"}), 400
        cur = data_service.get_current_user() or {}
        session_un = _norm_username(cur.get("username") or cur.get("name"))
        op_un = _report_operated_by_username(report)
        role = _effective_request_role()
        if role != "factory" and session_un != op_un:
            return jsonify({"ok": False, "error": "Only the operator or Factory can discard this report."}), 403
        ctx = _format_report_audit_details(report_id, report)
        data_service.delete_report(report_id)
        _remove_report_pdf_file(report_id)
        _audit(session_un or None, role or None, "Pending report discarded", ctx)
        return jsonify({"ok": True, "discarded": True}), 200
    except Exception as e:
        app.logger.exception("Error discarding pending report")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/reports/<int:report_id>/discard", methods=["POST"])
def discard_pending_report(report_id):
    """Remove an unapproved pending report when preview is closed without approval."""
    try:
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"ok": False, "error": "Report not found"}), 404
        st = (report.get("reportApprovalStatus") or "").strip().lower()
        if st != "pending":
            return jsonify({"ok": False, "error": "Only unapproved reports can be discarded"}), 400
        rtype = (report.get("type") or "").strip().lower()
        if rtype == "validation":
            gate = _require_session_internal(
                "validation-test",
                "Forbidden.",
            )
        elif rtype == "test":
            gate = _require_any_session_internal(
                ["quick-test", "recipe-test", "reports-view"],
                "Forbidden.",
            )
        elif rtype == "calibration":
            gate = _require_any_session_internal(
                ["calibration-menu", "reports-view"],
                "Forbidden.",
            )
        else:
            gate = _require_session_internal("reports-view", "Forbidden.")
        if gate:
            return gate
        ctx = _format_report_audit_details(report_id, report)
        data_service.delete_report(report_id)
        _remove_report_pdf_file(report_id)
        cur = data_service.get_current_user() or {}
        session_un = _norm_username(cur.get("username") or cur.get("name"))
        role = _effective_request_role()
        _audit(session_un or None, role or None, "Pending report discarded", ctx)
        return jsonify({"ok": True, "discarded": True}), 200
    except Exception as e:
        app.logger.exception("Error discarding pending report")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/reports/<int:report_id>", methods=["GET"])
def get_report(report_id):
    try:
        gate = _require_any_session_internal(
            _report_view_or_approve_internal_keys(),
            "Forbidden. You do not have permission to view reports.",
        )
        if gate:
            return gate
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"error": "Report not found"}), 404
        # Approve-only sessions may open pending reports they are allowed to approve.
        if not _session_has_reports_view():
            st = str(report.get("reportApprovalStatus") or "").strip().lower()
            rt = str(report.get("type") or "test").strip().lower() or "test"
            if st != "pending" or not _session_can_approve_report_type(rt):
                return jsonify({"error": "Forbidden. You do not have permission to view reports."}), 403
        return jsonify({"report": report}), 200
    except Exception as e:
        app.logger.exception("Error getting report")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/reports/<int:report_id>", methods=["DELETE"])
def delete_report(report_id):
    try:
        gate = _require_session_internal("reports-delete", "Forbidden. You do not have permission to delete reports.")
        if gate:
            return gate
        existing = data_service.get_report(report_id)
        success = data_service.delete_report(report_id)
        if success:
            details = (
                _format_report_audit_details(report_id, existing)
                if existing
                else str(report_id)
            )
            _audit(None, None, "Report deleted", details)
            return jsonify({"success": True}), 200
        return jsonify({"error": "Report not found"}), 404
    except Exception as e:
        app.logger.exception("Error deleting report")
        return jsonify({"error": str(e)}), 500


# =================== DATA: MEMBERS ==========================


@app.route("/api/data/members", methods=["GET"])
def get_members():
    try:
        # user-manage OR user-add: add-member uniqueness check must refresh the directory.
        gate = _require_any_session_internal(
            ["user-manage", "user-add"],
            "Forbidden. You do not have permission to manage users.",
        )
        if gate:
            return gate
        members = data_service.list_members()
        safe = [data_service.sanitize_member_for_client(m) or m for m in members]
        return jsonify({"members": safe}), 200
    except Exception as e:
        app.logger.exception("Error listing members")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members", methods=["POST"])
def create_member():
    try:
        gate = _require_session_internal("user-add", "Forbidden. You do not have permission to add users.")
        if gate:
            return gate
        member_data = request.get_json(force=True, silent=True) or {}
        # TTA51_CREATE_MEMBER_PASSWORD_CHECK
        _pwd_new = member_data.get("password")
        if _pwd_new is not None and str(_pwd_new) != "":
            _pwd_err = _password_strength_error(str(_pwd_new))
            if _pwd_err:
                return jsonify({"error": _pwd_err}), 400
        _uname = str(member_data.get("username") or "").strip()
        if _uname and data_service.get_member_by_username(_uname):
            return jsonify({"error": "Username already exists."}), 409
        if _payload_has_protected_feature_overrides(member_data):
            return jsonify({"error": "Protected features cannot be overridden."}), 400
        if data_service.has_non_empty_feature_overrides(member_data) and not _can_assign_feature_overrides():
            return jsonify({"error": "Forbidden. You do not have permission to assign permission cards."}), 403
        member_id = data_service.save_member(member_data)
        created = data_service.get_member(member_id) or dict(member_data)
        cur = data_service.get_current_user() or {}
        sig = {
            "mode": "session",
            "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
            "role": (cur.get("role") or "").strip() or "--",
        }
        uname = created.get("username") or created.get("name") or ""
        urole = created.get("role") or ""
        _audit_event(
            action="Added new user",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=uname,
            details=_member_permission_initial_detail(created, uname, urole),
            target_user=uname,
            after=data_service.sanitize_member_for_client(created) or created,
            signature=sig,
        )
        safe = data_service.sanitize_member_for_client(created) or dict(created)
        return jsonify({"id": member_id, "member": safe}), 201
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error creating member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>", methods=["GET"])
def get_member(member_id):
    try:
        gate = _require_user_manage_or_self(member_id)
        if gate:
            return gate
        member = data_service.get_member(member_id)
        if member:
            return jsonify({"member": data_service.sanitize_member_for_client(member) or member}), 200
        return jsonify({"error": "Member not found"}), 404
    except Exception as e:
        app.logger.exception("Error getting member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>", methods=["PUT"])
def update_member(member_id):
    try:
        gate = _require_user_manage_or_self(member_id)
        if gate:
            return gate
        member_data = request.get_json(force=True, silent=True) or {}
        before_member = data_service.get_member(member_id)
        if not before_member:
            return jsonify({"error": "Member not found"}), 404
        is_self = _is_self_member(member_id)
        if is_self:
            try:
                member_data = _self_profile_payload_from_request(before_member, member_data)
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
        elif _payload_has_protected_feature_overrides(member_data):
            return jsonify({"error": "Protected features cannot be overridden."}), 400
        if not is_self and data_service.has_non_empty_feature_overrides(member_data) and not _can_assign_feature_overrides():
            return jsonify({"error": "Forbidden. You do not have permission to assign permission cards."}), 403
        member_data["id"] = member_id
        cur = data_service.get_current_user() or {}
        acting_id = cur.get("id")
        old_password = str((before_member or {}).get("password") or "")
        new_password = str(member_data.get("password") or "")
        password_changed = "password" in member_data and new_password not in ("", old_password)
        data_service.save_member(member_data, acting_user_id=acting_id)
        updated = data_service.get_member(member_id) or dict(member_data)
        sig = {
            "mode": "session",
            "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
            "role": (cur.get("role") or "").strip() or "--",
        }
        uname = updated.get("username") or updated.get("name") or ""
        permission_detail = _member_permission_change_detail(before_member, updated, uname)
        profile_detail = _member_profile_change_detail(before_member, updated, uname)
        profile_or_perms_changed = bool(permission_detail or profile_detail)
        if password_changed and not profile_or_perms_changed:
            _audit_event(
                action="Password changed",
                outcome="success",
                entity_type="member",
                entity_id=member_id,
                entity_name=uname,
                details="Password changed for user: {}".format(uname),
                target_user=uname,
                signature=sig,
            )
        elif profile_or_perms_changed:
            parts = []
            if profile_detail:
                parts.append(profile_detail)
            if permission_detail:
                parts.append(permission_detail)
            if password_changed:
                parts.append("Password also changed")
            update_details = " | ".join(parts) if parts else "Profile updated for {}".format(uname or "--")
            _audit_event(
                action="Profile updated",
                outcome="success",
                entity_type="member",
                entity_id=member_id,
                entity_name=uname,
                details=update_details,
                target_user=uname,
                before=data_service.sanitize_member_for_client(before_member) if before_member else None,
                after=data_service.sanitize_member_for_client(updated) or updated,
                signature=sig,
            )
        safe = data_service.sanitize_member_for_client(updated) or dict(updated)
        return jsonify({"id": member_id, "member": safe}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error updating member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>", methods=["DELETE"])
def delete_member(member_id):
    try:
        gate = _require_any_session_internal(
            ["user-delete", "user-manage"],
            "Forbidden. You do not have permission to disable users.",
        )
        if gate:
            return gate
        member = data_service.get_member(member_id)
        if not member:
            return jsonify({"error": "Member not found"}), 404
        target_username = (member.get("username") or "").strip()
        target_name = (member.get("name") or target_username or "").strip() or "--"
        if str(target_username).strip().upper() == data_service.FACTORY_USERNAME.upper():
            return jsonify({"error": "The factory profile cannot be disabled."}), 403

        actor = _audit_actor()
        disabler_username = (actor.get("user") or "").strip() or "--"
        disabler_name = (actor.get("name") or disabler_username).strip() or "--"
        disabler_role = (actor.get("role") or "").strip() or "--"
        sig = {
            "mode": "session",
            "username": disabler_username,
            "role": disabler_role,
        }
        before_member = dict(member)
        template_id = member.get("fingerprintTemplateId")
        if template_id is not None:
            deleted = biometric_service.delete_template(template_id)
            if not deleted.get("ok"):
                detail = "Member disable failed (fingerprint): {} ({}) | Disabled by: {} ({}) | {}".format(
                    target_name,
                    target_username or "--",
                    disabler_name,
                    disabler_username,
                    deleted.get("error") or "sensor template delete failed",
                )
                _audit_event(
                    action="User disable",
                    outcome="failed",
                    entity_type="member",
                    entity_id=member_id,
                    entity_name=target_username or target_name,
                    details=detail,
                    target_user=target_username,
                    before=before_member,
                    signature=sig,
                    extra={"templateId": template_id},
                )
                return jsonify({
                    "error": deleted.get("error") or "Failed to delete fingerprint template from sensor",
                    "templateId": int(template_id)
                }), 400
            data_service.clear_member_biometric(member_id)
        member = data_service.disable_member(member_id)
        detail = _member_status_change_audit_detail("disabled", member, actor)
        _audit_event(
            action="User disabled",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=target_username or target_name,
            details=detail,
            target_user=target_username,
            before=before_member,
            after=member,
            signature=sig,
            extra={
                "templateIdFreed": template_id,
                "disabledMemberUsername": target_username,
                "disabledMemberName": target_name,
                "disabledByUsername": disabler_username,
                "disabledByName": disabler_name,
                "disabledByRole": disabler_role,
            },
        )
        return jsonify({"success": True, "member": member}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error deleting member")
        return jsonify({"error": str(e)}), 500


def _member_status_change_audit_detail(verb_past, target_member, actor):
    """Human-readable audit line for enable/unlock (no approval workflow)."""
    target_name = str((target_member or {}).get("name") or "").strip() or "--"
    target_username = str((target_member or {}).get("username") or "").strip() or "--"
    actor_name = str((actor or {}).get("name") or (actor or {}).get("user") or "").strip() or "--"
    actor_username = str((actor or {}).get("user") or (actor or {}).get("name") or "").strip() or "--"
    verb_past = str(verb_past or "updated").strip().lower()
    return "Member {}: {} ({}) | {} by: {} ({})".format(
        verb_past,
        target_name,
        target_username,
        verb_past.capitalize(),
        actor_name,
        actor_username,
    )



@app.route("/api/data/reports/<int:report_id>/defer-approval", methods=["POST"])
def defer_report_approval(report_id):
    """Mark a pending report as Approve later — stay in Unapproved until opened and approved."""
    try:
        gate = _require_auth()
        if gate:
            return gate
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"ok": False, "error": "Report not found"}), 404
        rtype = (report.get("type") or "").strip().lower()
        if rtype not in ("test", "validation", "calibration"):
            return jsonify({"ok": False, "error": "Only test/validation/calibration reports can defer approval"}), 400
        st = (report.get("reportApprovalStatus") or "").strip().lower()
        if st != "pending":
            return jsonify({"ok": False, "error": "Only pending reports can defer approval"}), 400
        cur = data_service.get_current_user() or {}
        report["approvalDeferred"] = True
        report["approvalDeferredAt"] = _utc_now_iso()
        report["approvalDeferredBy"] = str(cur.get("username") or cur.get("name") or "").strip() or "--"
        data_service.save_report(report)
        try:
            if hasattr(data_service, "clear_test_run_data"):
                data_service.clear_test_run_data()
        except Exception:
            app.logger.exception("Failed to clear checkpoint after deferring report %s", report_id)
        preview = None
        try:
            import report_service
            preview = report_service.get_report_preview_data(report)
        except Exception:
            preview = report
        return jsonify({"ok": True, "report": report, "preview": preview}), 200
    except Exception as e:
        app.logger.exception("Error deferring report approval")
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/data/members/<int:member_id>/unlock", methods=["POST"])
def unlock_member_route(member_id):
    gate = _require_any_session_internal(
        ["user-unlock", "user-manage"],
        "Forbidden. Unlock requires profile management permission.",
    )
    if gate:
        return gate
    try:
        before_member = data_service.get_member(member_id)
        if not before_member:
            return jsonify({"error": "Member not found"}), 404
        actor = _audit_actor()
        sig = {
            "mode": "session",
            "username": (actor.get("user") or "").strip() or "--",
            "role": (actor.get("role") or "").strip() or "--",
        }
        member = data_service.unlock_member(member_id)
        target_username = str(member.get("username") or "").strip()
        target_name = str(member.get("name") or target_username or "").strip() or "--"
        detail = _member_status_change_audit_detail("unlocked", member, actor)
        _audit_event(
            action="User unlocked",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=target_username or target_name,
            details=detail,
            target_user=target_username,
            before=data_service.sanitize_member_for_client(before_member) if before_member else None,
            after=data_service.sanitize_member_for_client(member) or member,
            signature=sig,
            extra={
                "unlockedMemberUsername": target_username,
                "unlockedMemberName": target_name,
                "unlockedByUsername": actor.get("user"),
                "unlockedByName": actor.get("name"),
                "unlockedByRole": actor.get("role"),
                "passwordResetRequired": True,
            },
        )
        safe = data_service.sanitize_member_for_client(member) or dict(member)
        return jsonify({"success": True, "member": safe}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error unlocking member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>/reset-password", methods=["POST"])
def reset_member_password_route(member_id):
    """Admin unlock/enable follow-up: set a temporary password; user must change it on next login."""
    gate = _require_any_session_internal(
        ["user-unlock", "user-manage", "user-enable"],
        "Forbidden. Password reset requires unlock, enable, or profile management permission.",
    )
    if gate:
        return gate
    try:
        before_member = data_service.get_member(member_id)
        if not before_member:
            return jsonify({"error": "Member not found"}), 404
        payload = request.get_json(force=True, silent=True) or {}
        new_pwd = str(payload.get("password") or payload.get("newPassword") or "").strip()
        confirm = str(payload.get("confirmPassword") or "").strip()
        if not new_pwd:
            return jsonify({"error": "New password is required."}), 400
        if confirm and confirm != new_pwd:
            return jsonify({"error": "Password and Confirm Password do not match."}), 400
        pwd_err = _password_strength_error(new_pwd)
        if pwd_err:
            return jsonify({"error": pwd_err}), 400
        if hasattr(data_service, "apply_admin_temporary_password"):
            updated = data_service.apply_admin_temporary_password(member_id, new_pwd)
        else:
            update = dict(before_member)
            update["id"] = member_id
            update["password"] = new_pwd
            update["mustChangePassword"] = True
            update["failedAttempts"] = 0
            update["status"] = "active"
            cur = data_service.get_current_user() or {}
            data_service.save_member(update, acting_user_id=cur.get("id"))
            updated = data_service.get_member(member_id) or update
        actor = _audit_actor()
        uname = updated.get("username") or updated.get("name") or ""
        sig = {
            "mode": "session",
            "username": (actor.get("user") or "").strip() or "--",
            "role": (actor.get("role") or "").strip() or "--",
        }
        _audit_event(
            action="Password reset",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=uname,
            details="Temporary password set for {} by {} (user must change on next login)".format(
                uname, actor.get("user") or "--"
            ),
            target_user=uname,
            signature=sig,
        )
        safe = data_service.sanitize_member_for_client(updated) or dict(updated)
        return jsonify({"success": True, "member": safe, "mustChangePassword": True}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error resetting member password")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>/enable", methods=["POST"])
def enable_member_route(member_id):
    gate = _require_any_session_internal(
        ["user-enable", "user-manage"],
        "Forbidden. Enable requires profile management permission.",
    )
    if gate:
        return gate
    try:
        before_member = data_service.get_member(member_id)
        if not before_member:
            return jsonify({"error": "Member not found"}), 404
        actor = _audit_actor()
        sig = {
            "mode": "session",
            "username": (actor.get("user") or "").strip() or "--",
            "role": (actor.get("role") or "").strip() or "--",
        }
        member = data_service.enable_member(member_id)
        target_username = str(member.get("username") or "").strip()
        target_name = str(member.get("name") or target_username or "").strip() or "--"
        detail = _member_status_change_audit_detail("enabled", member, actor)
        _audit_event(
            action="User enabled",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=target_username or target_name,
            details=detail,
            target_user=target_username,
            before=data_service.sanitize_member_for_client(before_member) if before_member else None,
            after=data_service.sanitize_member_for_client(member) or member,
            signature=sig,
            extra={
                "enabledMemberUsername": target_username,
                "enabledMemberName": target_name,
                "enabledByUsername": actor.get("user"),
                "enabledByName": actor.get("name"),
                "enabledByRole": actor.get("role"),
            },
        )
        safe = data_service.sanitize_member_for_client(member) or dict(member)
        return jsonify({"success": True, "member": safe}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error enabling member")
        return jsonify({"error": str(e)}), 500


# =================== DATA: FACTORY SETTINGS ==========================


@app.route("/api/data/factory-settings", methods=["GET"])
def get_factory_settings():
    try:
        settings = data_service.get_factory_settings() or {}
        return jsonify({"settings": settings}), 200
    except Exception as e:
        app.logger.exception("Error getting factory settings")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/factory-settings", methods=["POST"])
def save_factory_settings():
    try:
        # Factory settings UI writes are factory-role only (Admin/Supervisor cannot change).
        if _effective_request_role() != "factory":
            return jsonify({"error": "Forbidden. Factory role required to change factory settings."}), 403
        settings = request.get_json(force=True, silent=True) or {}
        if not isinstance(settings, dict):
            settings = {}
        before = data_service.get_factory_settings() or {}
        data_service.save_factory_settings(settings)
        saved = data_service.get_factory_settings() or {}
        date_keys = {"lastValidationDate", "nextValidationDate", "dueIntervalMonths", "dueKind"}
        changed = []
        for key in set(list(before.keys()) + list(saved.keys())):
            if before.get(key) != saved.get(key):
                changed.append(key)
        non_date_changed = [k for k in changed if k not in date_keys]
        # Defense in depth: date-only writes must never look like Factory Settings edits.
        # Use POST /api/data/factory-settings/validation-dates for due-date audits.
        if non_date_changed:
            _audit(
                None,
                None,
                "Factory settings changed",
                "Changed: {}".format(", ".join(sorted(non_date_changed))),
            )
        return jsonify({"success": True, "settings": saved}), 200
    except Exception as e:
        app.logger.exception("Error saving factory settings")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/factory-settings/validation-dates", methods=["POST"])
def save_validation_due_dates():
    """Persist last/next validation due dates without a Factory Settings audit."""
    try:
        gate = _require_any_session_internal(
            ["validation-test", "calibration-menu", "validation-report-approve", "calibration-report-approve"],
            "Forbidden. You do not have permission to update validation due dates.",
        )
        if gate:
            return gate
        body = request.get_json(force=True, silent=True) or {}
        last = str(body.get("lastValidationDate") or "").strip()
        nxt = str(body.get("nextValidationDate") or "").strip()
        try:
            months = int(body.get("months") or 0)
        except (TypeError, ValueError):
            months = 0
        due_kind = str(body.get("dueKind") or body.get("due_kind") or "").strip().lower()
        if due_kind not in ("validation", "calibration"):
            due_kind = "calibration"
        if months not in (3, 6, 12):
            return jsonify({"ok": False, "error": "months must be 3, 6, or 12"}), 400
        if not last or not nxt:
            return jsonify({"ok": False, "error": "lastValidationDate and nextValidationDate are required"}), 400
        stored = data_service.get_factory_settings() or {}
        before_last = stored.get("lastValidationDate")
        before_next = stored.get("nextValidationDate")
        before_months = stored.get("dueIntervalMonths")
        before_kind = stored.get("dueKind")
        updated = dict(stored)
        updated["lastValidationDate"] = last
        updated["nextValidationDate"] = nxt
        updated["dueIntervalMonths"] = months
        updated["dueKind"] = due_kind
        data_service.save_factory_settings(updated)
        if before_last != last or before_next != nxt or before_months != months or before_kind != due_kind:
            audit_action = (
                "Validation due date set" if due_kind == "validation" else "Calibration due date set"
            )
            _audit(
                None,
                None,
                audit_action,
                "Last: {} | Next: {} | Interval: {} months".format(last, nxt, months),
            )
        saved = data_service.get_factory_settings() or {}
        return jsonify({
            "ok": True,
            "lastValidationDate": saved.get("lastValidationDate"),
            "nextValidationDate": saved.get("nextValidationDate"),
            "dueIntervalMonths": saved.get("dueIntervalMonths"),
            "dueKind": due_kind,
        }), 200
    except Exception as e:
        app.logger.exception("Error saving validation due dates")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/reports/<int:report_id>/pending-due", methods=["POST"])
def set_report_pending_validation_due(report_id):
    """Stash operator-chosen 3/6/12 due dates on the report until approval Pass."""
    try:
        gate = _require_any_session_internal(
            ["validation-test", "calibration-menu"],
            "Forbidden. You do not have permission to set validation due dates.",
        )
        if gate:
            return gate
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"ok": False, "error": "Report not found"}), 404
        rtype = str(report.get("type") or "").strip().lower()
        if rtype not in ("validation", "calibration"):
            return jsonify({"ok": False, "error": "Only validation/calibration reports accept pending due dates"}), 400
        body = request.get_json(force=True, silent=True) or {}
        try:
            months = int(body.get("months") or 0)
        except (TypeError, ValueError):
            months = 0
        if months not in (3, 6, 12):
            return jsonify({"ok": False, "error": "months must be 3, 6, or 12"}), 400
        last = str(body.get("lastValidationDate") or "").strip()
        nxt = str(body.get("nextValidationDate") or "").strip()
        due_kind = str(body.get("dueKind") or body.get("due_kind") or rtype).strip().lower()
        if due_kind not in ("validation", "calibration"):
            due_kind = rtype
        if not last or not nxt:
            return jsonify({"ok": False, "error": "lastValidationDate and nextValidationDate are required"}), 400
        report["pendingValidationDue"] = {
            "months": months,
            "lastValidationDate": last,
            "nextValidationDate": nxt,
            "dueKind": due_kind,
        }
        fs = report.get("factorySettings") if isinstance(report.get("factorySettings"), dict) else {}
        fs = dict(fs)
        fs["lastValidationDate"] = last
        fs["nextValidationDate"] = nxt
        fs["dueIntervalMonths"] = months
        fs["dueKind"] = due_kind
        report["factorySettings"] = fs
        data_service.save_report(report)
        return jsonify({"ok": True, "pendingValidationDue": report["pendingValidationDue"]}), 200
    except Exception as e:
        app.logger.exception("Error setting pending validation due")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/factory-reset", methods=["POST"])
def factory_reset():
    try:
        user = data_service.get_current_user()
        if not user or (user.get("role") or "").strip().lower() != "factory":
            return jsonify({"error": "Forbidden. Factory role required."}), 403

        data_service.delete_session_power_audit_pending()

        biometric_cleared = False
        biometric_error = None
        biometric_remaining = None
        sensor_present = False
        try:
            sensor_present = bool(biometric_service.sensor_available())
            bio_result = biometric_service.clear_templates()
            biometric_cleared = bool(bio_result and bio_result.get("ok"))
            if bio_result:
                biometric_remaining = bio_result.get("templatesRemaining")
                if not biometric_cleared:
                    biometric_error = bio_result.get("error") or "Failed to clear biometric templates"
                    app.logger.error("Factory reset: biometric clear failed: %s", biometric_error)
                else:
                    app.logger.info("Factory reset: biometric templates cleared")
        except Exception as bio_err:
            biometric_error = str(bio_err)
            app.logger.warning("Factory reset: biometric clear skipped: %s", bio_err)

        if sensor_present and not biometric_cleared:
            return jsonify({
                "success": False,
                "error": "Factory reset aborted: fingerprint sensor still holds old templates. {}".format(
                    biometric_error or "Clear the sensor and retry."
                ),
                "biometricTemplatesCleared": False,
                "biometricTemplatesRemaining": biometric_remaining,
                "biometricClearError": biometric_error,
            }), 500

        result = data_service.factory_reset()
        data_service.touch_app_clean_stop_flag()

        audit_db_dirs = []
        try:
            audit_db_dirs = [pathlib.Path(p) for p in (result.get("auditDbDirs") or [])]
        except Exception:
            audit_db_dirs = []
        if not audit_db_dirs:
            try:
                audit_db_dirs = list(data_service.all_known_audit_db_dirs())
            except Exception:
                audit_db_dirs = [AUDIT_DB_DIR]

        audit_removed = audit_service.clear_all_entries(extra_db_dirs=audit_db_dirs)
        audit_remaining = audit_service.entry_count()
        if audit_remaining > 0:
            audit_removed += audit_service.clear_all_entries(extra_db_dirs=audit_db_dirs)
            audit_remaining = audit_service.entry_count()

        # Clear datetime on every known storage root (USB + SD), not only active path.
        for storage_dir in data_service.all_known_storage_dirs():
            dt_path = storage_dir / "datetime.json"
            if dt_path.exists():
                try:
                    dt_path.unlink()
                except Exception:
                    pass
        if DATETIME_STORAGE.exists():
            try:
                DATETIME_STORAGE.unlink()
            except Exception:
                pass

        # Re-check members were actually wiped (durability paths must not resurrect them).
        leftover_members = []
        try:
            leftover_members = data_service.list_members() or []
        except Exception:
            leftover_members = []
        if leftover_members:
            app.logger.error(
                "Factory reset: %s member(s) still present after wipe — forcing second wipe",
                len(leftover_members),
            )
            try:
                data_service.wipe_members_storage()
                leftover_members = data_service.list_members() or []
            except Exception:
                app.logger.exception("Factory reset: second members wipe failed")

        # Re-check reports cannot be resurrected from SD mirror after USB wipe.
        leftover_reports = 0
        try:
            leftover_reports = len(data_service._load_reports_raw() or [])
            if leftover_reports > 0:
                app.logger.error(
                    "Factory reset: %s report(s) still present after wipe — forcing empty on all roots",
                    leftover_reports,
                )
                for storage_dir in data_service.all_known_storage_dirs():
                    try:
                        data_service._save_json_file(storage_dir / "reports.json", [], backup=False)
                    except Exception:
                        pass
                leftover_reports = len(data_service._load_reports_raw() or [])
        except Exception:
            app.logger.exception("Factory reset: leftover reports verification failed")

        return jsonify({
            "success": True,
            "deleted": result["deleted"],
            "auditRowsRemoved": audit_removed,
            "auditRowsRemaining": audit_remaining,
            "biometricTemplatesCleared": biometric_cleared,
            "biometricTemplatesRemaining": biometric_remaining,
            "biometricClearError": biometric_error,
            "membersRemaining": len(leftover_members),
            "reportsRemaining": leftover_reports,
            "requiresLogin": True,
            "settings": result.get("factorySettings") or {},
            "preservedFactorySettings": bool(result.get("preservedFactorySettings")),
        }), 200
    except Exception as e:
        app.logger.exception("Error during factory reset")
        return jsonify({"error": str(e)}), 500


# =================== DATA: AUTH ==========================


def _password_strength_error(password: str) -> str:
    pwd = str(password or "")
    if len(pwd) < 8:
        return "Password must be at least 8 characters."
    if not any(ch.isupper() for ch in pwd):
        return "Password must include at least one uppercase letter."
    if not any(ch.islower() for ch in pwd):
        return "Password must include at least one lowercase letter."
    if not any(ch.isdigit() for ch in pwd):
        return "Password must include at least one numeric digit."
    if pwd.isalnum():
        return "Password must include at least one special character."
    return ""


@app.route("/api/data/auth/login", methods=["POST"])
def login():
    try:
        credentials = request.get_json(force=True, silent=True) or {}
        if not isinstance(credentials, dict):
            credentials = {}
        username = (credentials.get("username") or "").strip()
        raw_pw = credentials.get("password")
        if isinstance(raw_pw, str):
            password = raw_pw
        elif raw_pw is None:
            password = ""
        else:
            password = str(raw_pw)
        # Factory user: special case, not subject to lockout
        if username.upper() == data_service.FACTORY_USERNAME.upper():
            user = data_service.authenticate_user(username, password)
            if user:
                data_service.save_current_user(user)
                data_service.write_session_power_audit_pending(user)
                _audit_event(
                    action="Login",
                    outcome="success",
                    entity_type="session",
                    entity_name="password",
                    details="User logged in: {}".format(username),
                    target_user=username,
                    after={"username": user.get("username"), "role": user.get("role")},
                )
                return jsonify({"success": True, "user": data_service.sanitize_member_for_client(user) or user}), 200
            _fac = _attempted_login_actor(
                {"username": username or data_service.FACTORY_USERNAME, "role": "Factory", "name": "Factory"},
                username or data_service.FACTORY_USERNAME,
            )
            _audit_event(
                action="Login",
                outcome="denied",
                entity_type="session",
                entity_name="password",
                details="User {} (Factory) entered the wrong password; attempt not counted for the factory account".format(
                    username or data_service.FACTORY_USERNAME
                ),
                target_user=username or data_service.FACTORY_USERNAME,
                actor_user=_fac["user"],
                actor_role=_fac["role"],
                actor_name=_fac["name"],
            )
            return jsonify({"error": "Invalid username or password"}), 401

        # Normal member: check status first
        member = data_service.get_member_by_username(username)
        if member:
            status = str(member.get("status") or "active").strip().lower()
            attempted = _attempted_login_actor(member, username)
            if status == "locked":
                _audit_event(
                    action="Login",
                    outcome="denied",
                    entity_type="session",
                    entity_name="password",
                    details=_locked_login_audit_details(member, username),
                    target_user=username,
                    actor_user=attempted["user"],
                    actor_role=attempted["role"],
                    actor_name=attempted["name"],
                )
                return jsonify({"error": "Account locked. Contact admin."}), 403
            if status == "disabled":
                _audit_event(
                    action="Login",
                    outcome="denied",
                    entity_type="session",
                    entity_name="password",
                    details=_disabled_login_audit_details(member, username),
                    target_user=username,
                    actor_user=attempted["user"],
                    actor_role=attempted["role"],
                    actor_name=attempted["name"],
                )
                return jsonify({"error": "Account disabled by admin."}), 403

        # Try authenticate
        user = data_service.authenticate_user(username, password)
        if user:
            member = data_service.get_member_by_username(username)
            if member:
                attempted = _attempted_login_actor(member, username)
                if bool(member.get("mustChangePassword")):
                    _audit_event(
                        action="Login",
                        outcome="denied",
                        entity_type="session",
                        entity_name="password",
                        details="Mandatory password reset required before login",
                        target_user=username,
                        actor_user=attempted["user"],
                        actor_role=attempted["role"],
                        actor_name=attempted["name"],
                    )
                    return jsonify(
                        {
                            "error": "Password change required before login.",
                            "passwordChangeRequired": True,
                            "username": username,
                        }
                    ), 403
                expiry = data_service.get_member_password_expiry_state(member)
                if bool(expiry.get("expired")):
                    _audit_event(
                        action="Login",
                        outcome="denied",
                        entity_type="session",
                        entity_name="password",
                        details="Password expired - reset required",
                        target_user=username,
                        actor_user=attempted["user"],
                        actor_role=attempted["role"],
                        actor_name=attempted["name"],
                        extra={"passwordExpiry": expiry},
                    )
                    return jsonify({
                        "error": "Password expired. Reset required.",
                        "passwordExpired": True,
                        "username": username,
                        "expiry": expiry,
                    }), 403
            data_service.record_successful_login(username)
            data_service.save_current_user(user)
            data_service.refresh_current_user_from_member()
            data_service.write_session_power_audit_pending(data_service.get_current_user() or user)
            _audit_event(
                action="Login",
                outcome="success",
                entity_type="session",
                entity_name="password",
                details="User logged in: {}".format(username),
                target_user=username,
                after={"username": user.get("username"), "role": user.get("role")},
            )
            safe_user = data_service.sanitize_member_for_client(data_service.get_current_user() or user) or user
            return jsonify({"success": True, "user": safe_user}), 200

        # Wrong password: increment failedAttempts (may lock at 3)
        updated = data_service.record_failed_login(username)
        if updated:
            status = str(updated.get("status") or "").strip().lower()
            try:
                fa = int(updated.get("failedAttempts") or 0)
            except (TypeError, ValueError):
                fa = 0
            maximum = data_service.MAX_FAILED_LOGIN_ATTEMPTS
            remaining = max(0, maximum - fa)
            details = _wrong_password_audit_details(updated, username, fa, maximum)
            attempted = _attempted_login_actor(updated, username)
            _audit_event(
                action="Login",
                outcome="denied",
                entity_type="session",
                entity_name="password",
                details=details,
                target_user=updated.get("username") or username,
                actor_user=attempted["user"],
                actor_role=attempted["role"],
                actor_name=attempted["name"],
                extra={
                    "failedAttempts": fa,
                    "maximumAttempts": maximum,
                    "remainingAttempts": remaining,
                },
            )
            # If this attempt caused the account to become locked, show lockout immediately
            if status == "locked":
                return jsonify({
                    "error": "Account locked. Contact admin.",
                    "remainingAttempts": 0
                }), 403
            return jsonify({
                "error": "Invalid username or password.",
                "remainingAttempts": remaining
            }), 401
        if username:
            attempted = _attempted_login_actor(None, username)
            _audit_event(
                action="Login",
                outcome="denied",
                entity_type="session",
                entity_name="password",
                details="Unknown user ID {} entered invalid login credentials; attempt not counted".format(username),
                target_user=username,
                actor_user=attempted["user"],
                actor_role=attempted["role"],
                actor_name=attempted["name"],
            )
        return jsonify({"error": "Invalid username or password"}), 401
    except OSError as e:
        app.logger.exception("Error during login (storage)")
        # Auto-repair once for remount-ro, then ask user to retry.
        try:
            if data_service.ensure_storage_writable(repair=True):
                return jsonify({
                    "error": "Storage recovered after a power interruption. Please try login again.",
                    "storageRepaired": True,
                }), 503
        except Exception:
            pass
        msg = str(e)
        if "read-only" in msg.lower() or getattr(e, "errno", None) == 30:
            return jsonify({
                "error": "Internal storage is read-only (power interruption). Wait a moment and retry.",
                "storageReadOnly": True,
            }), 503
        return jsonify({"error": msg}), 500
    except Exception as e:
        app.logger.exception("Error during login")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/auth/password-expired-reset", methods=["POST"])
def password_expired_reset():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        username = str(payload.get("username") or "").strip()
        old_password = str(payload.get("oldPassword") or "")
        new_password = str(payload.get("newPassword") or "")
        if not username or not old_password or not new_password:
            return jsonify({"ok": False, "error": "username, oldPassword and newPassword are required"}), 400
        member = data_service.get_member_by_username(username)
        if not member:
            return jsonify({"ok": False, "error": "Invalid username or password"}), 401
        if str(member.get("username", "")).strip().upper() == data_service.FACTORY_USERNAME.upper():
            return jsonify({"ok": False, "error": "Factory account is excluded from this flow"}), 403
        auth_user = data_service.authenticate_user(username, old_password)
        if not auth_user:
            return jsonify({"ok": False, "error": "Invalid username or password"}), 401
        expiry = data_service.get_member_password_expiry_state(member)
        if not bool(expiry.get("expired")):
            return jsonify({"ok": False, "error": "Password is not expired for this account"}), 400
        pwd_err = _password_strength_error(new_password)
        if pwd_err:
            return jsonify({"ok": False, "error": pwd_err}), 400
        if old_password == new_password:
            return jsonify({"ok": False, "error": "New password must be different from old password"}), 400
        updated_member = data_service.set_member_password(int(member.get("id")), new_password)
        data_service.clear_mandatory_password_reset_flags(int(member.get("id")))
        updated_member = data_service.get_member(int(member.get("id"))) or updated_member
        # Expired reset also requires a fresh login with the new password.
        try:
            data_service.clear_current_user()
        except Exception:
            pass
        try:
            data_service.delete_session_power_audit_pending()
        except Exception:
            pass
        safe_member = data_service.sanitize_member_for_client(updated_member) or dict(updated_member)
        _audit_event(
            action="Password reset",
            outcome="success",
            entity_type="member",
            entity_id=updated_member.get("id"),
            entity_name=updated_member.get("username") or updated_member.get("name") or "",
            details="Password reset after expiry",
            target_user=updated_member.get("username") or "",
        )
        return jsonify({"ok": True, "member": safe_member}), 200
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error resetting expired password")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/auth/mandatory-password-reset", methods=["POST"])
def mandatory_password_reset():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        username = str(payload.get("username") or "").strip()
        old_password = str(payload.get("oldPassword") or "")
        new_password = str(payload.get("newPassword") or "")
        if not username or not old_password or not new_password:
            return jsonify({"ok": False, "error": "username, oldPassword and newPassword are required"}), 400
        member = data_service.get_member_by_username(username)
        if not member:
            return jsonify({"ok": False, "error": "Invalid username or password"}), 401
        if str(member.get("username", "")).strip().upper() == data_service.FACTORY_USERNAME.upper():
            return jsonify({"ok": False, "error": "Factory account is excluded from this flow"}), 403
        if not bool(member.get("mustChangePassword")):
            return jsonify({"ok": False, "error": "Password change is not required for this account"}), 400
        auth_user = data_service.authenticate_user(username, old_password)
        if not auth_user:
            return jsonify({"ok": False, "error": "Invalid username or password"}), 401
        pwd_err = _password_strength_error(new_password)
        if pwd_err:
            return jsonify({"ok": False, "error": pwd_err}), 400
        if old_password == new_password:
            return jsonify({"ok": False, "error": "New password must be different from your current password."}), 400
        if data_service.new_password_matches_creation_commitment(member, new_password):
            return jsonify(
                {"ok": False, "error": "New password must be different from the temporary password set by an administrator."}
            ), 400
        data_service.complete_mandatory_password_reset(username, new_password)
        # Do not open a session here — UI must force a fresh login with the new password.
        try:
            data_service.clear_current_user()
        except Exception:
            pass
        try:
            data_service.delete_session_power_audit_pending()
        except Exception:
            pass
        refreshed = data_service.get_member(int(member.get("id")))
        user = dict(refreshed) if refreshed else dict(auth_user)
        user.pop("password", None)
        user.pop("creationPasswordSalt", None)
        user.pop("creationPasswordHash", None)
        safe_user = data_service.sanitize_member_for_client(user) or user
        _audit_event(
            action="Password reset",
            outcome="success",
            entity_type="member",
            entity_id=member.get("id"),
            entity_name=member.get("username") or member.get("name") or "",
            details="Mandatory password reset completed",
            target_user=member.get("username") or "",
        )
        return jsonify({"ok": True, "user": safe_user, "requireLogin": True}), 200
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error during mandatory password reset")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/auth/login-biometric", methods=["POST"])
def login_biometric():
    try:
        if not _is_biometric_enabled():
            return jsonify({"error": "Biometric login is disabled by Factory Settings."}), 403
        payload = request.get_json(force=True, silent=True) or {}
        timeout_sec = float(payload.get("timeoutSec") or BIOMETRIC_LOGIN_TIMEOUT_SEC)
        identified = biometric_service.identify(timeout_sec=timeout_sec)
        if not identified.get("ok"):
            return jsonify({"error": identified.get("error") or "Fingerprint not recognized"}), 401

        template_id = identified.get("templateId")
        member = data_service.get_member_by_fingerprint_template(template_id)
        if not member:
            try:
                deleted = biometric_service.delete_template(int(template_id))
                if deleted.get("ok"):
                    app.logger.warning(
                        "Removed orphaned biometric template %s with no member link",
                        template_id,
                    )
            except Exception:
                pass
            return jsonify({"error": "Fingerprint is not linked to any member account"}), 404

        username = member.get("username") or ""
        status = str(member.get("status") or "active").strip().lower()
        attempted = _attempted_login_actor(member, username)
        if status == "locked":
            _audit_event(
                action="Biometric login",
                outcome="denied",
                entity_type="session",
                entity_name="biometric",
                details=_locked_login_audit_details(member, username),
                target_user=username,
                actor_user=attempted["user"],
                actor_role=attempted["role"],
                actor_name=attempted["name"],
                extra={"templateId": template_id},
            )
            return jsonify({"error": "Account locked. Contact admin."}), 403
        if status == "disabled":
            _audit_event(
                action="Biometric login",
                outcome="denied",
                entity_type="session",
                entity_name="biometric",
                details=_disabled_login_audit_details(member, username),
                target_user=username,
                actor_user=attempted["user"],
                actor_role=attempted["role"],
                actor_name=attempted["name"],
                extra={"templateId": template_id},
            )
            return jsonify({"error": "Account disabled by admin."}), 403

        if not bool(member.get("biometricEnabled", True)):
            _audit_event(
                action="Biometric login",
                outcome="denied",
                entity_type="session",
                entity_name="biometric",
                details="Biometric disabled for member",
                target_user=username,
                actor_user=attempted["user"],
                actor_role=attempted["role"],
                actor_name=attempted["name"],
                extra={"templateId": template_id},
            )
            return jsonify({"error": "Biometric login is disabled for this account"}), 403

        if bool(member.get("mustChangePassword")):
            _audit_event(
                action="Biometric login",
                outcome="denied",
                entity_type="session",
                entity_name="biometric",
                details="Mandatory password reset required before login",
                target_user=username,
                actor_user=attempted["user"],
                actor_role=attempted["role"],
                actor_name=attempted["name"],
                extra={"templateId": template_id},
            )
            return jsonify(
                {
                    "error": "Password change required before login.",
                    "passwordChangeRequired": True,
                    "username": username,
                }
            ), 403

        expiry = data_service.get_member_password_expiry_state(member)
        if bool(expiry.get("expired")):
            _audit_event(
                action="Biometric login",
                outcome="denied",
                entity_type="session",
                entity_name="biometric",
                details="Password expired - reset required",
                target_user=username,
                actor_user=attempted["user"],
                actor_role=attempted["role"],
                actor_name=attempted["name"],
                extra={"templateId": template_id, "passwordExpiry": expiry},
            )
            return jsonify({
                "error": "Password expired. Reset required.",
                "passwordExpired": True,
                "username": username,
                "expiry": expiry,
            }), 403

        user = dict(member)
        user.pop("password", None)
        user.pop("creationPasswordSalt", None)
        user.pop("creationPasswordHash", None)
        data_service.record_successful_login(username)
        data_service.save_current_user(user)
        data_service.write_session_power_audit_pending(user)
        _audit_event(
            action="Biometric login",
            outcome="success",
            entity_type="session",
            entity_name="biometric",
            details="User logged in (biometric): {}".format(username),
            target_user=username,
            after={"username": user.get("username"), "role": user.get("role")},
            extra={"templateId": template_id, "confidence": identified.get("confidence")},
        )
        return jsonify({"success": True, "user": data_service.sanitize_member_for_client(user) or user, "templateId": template_id, "confidence": identified.get("confidence")}), 200
    except Exception as e:
        app.logger.exception("Error during biometric login")
        return jsonify({"error": str(e)}), 500


def _audit_session_logout(user, reason, *, request_source=None):
    """Write one session Logout row for the given user and logout reason."""
    if not user:
        return
    un = (user.get("username") or user.get("name") or "").strip()
    role = (user.get("role") or "").strip()
    reason = str(reason or "user").strip().lower()
    src = request_source or _audit_request_source()
    # Skip duplicate Power interruption logout for same user within ~2s
    # (startup pending + session-ui-reset / parallel callers).
    if reason == "power_interruption":
        now_ms = int(time.time() * 1000)
        key = (un or "--").strip().lower()
        last_map = getattr(app, "_last_power_interrupt_logout_ms", None)
        if not isinstance(last_map, dict):
            last_map = {}
        prev = int(last_map.get(key) or 0)
        if prev and (now_ms - prev) <= 2000:
            return
        last_map[key] = now_ms
        app._last_power_interrupt_logout_ms = last_map
    if audit_service.is_hidden_factory_actor(un, role):
        # Factory privileged sessions must never appear in audit trails.
        return
    if reason == "inactivity":
        fs = data_service.get_factory_settings() or {}
        mins = fs.get("autoLogoutMinutes")
        try:
            mins = int(mins) if mins is not None else 0
        except (TypeError, ValueError):
            mins = 0
        detail = "User logged out due to inactivity timeout: {}".format(un)
        _audit_event(
            action="Logout (inactivity timeout)",
            outcome="success",
            entity_type="session",
            entity_name="logout",
            details=detail,
            target_user=un,
            extra={"autoLogoutMinutes": mins} if mins > 0 else None,
        )
    elif reason == "power_interruption":
        _audit_event(
            action="Power interruption logout",
            outcome="success",
            entity_type="session",
            entity_name="logout",
            details="User logged out due to {}: {}".format(POWER_INTERRUPTION_REMARKS, un),
            reason=POWER_INTERRUPTION_REMARKS,
            target_user=un,
        )
    else:
        _audit_event(
            action="Logout",
            outcome="success",
            entity_type="session",
            entity_name="logout",
            details="User logged out: {}".format(un),
            target_user=un,
        )


@app.route("/api/data/auth/logout", methods=["POST"])
def logout():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        reason = str(payload.get("reason") or "user").strip().lower()
        user = data_service.get_current_user()
        if user:
            # Debounce duplicate logout posts within 2s (parallel callers).
            un = (user.get("username") or user.get("name") or "").strip().lower()
            now_ms = int(time.time() * 1000)
            last = getattr(app, "_last_logout_audit", {}) or {}
            prev = last.get(un) or 0
            if not un or (now_ms - int(prev)) > 2000:
                _audit_session_logout(user, reason, request_source="POST /api/data/auth/logout")
                last[un or "_"] = now_ms
                app._last_logout_audit = last
        data_service.touch_app_clean_stop_flag()
        data_service.delete_session_power_audit_pending()
        data_service.clear_current_user()
        return jsonify({"success": True}), 200
    except Exception as e:
        app.logger.exception("Error during logout")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/auth/session-ui-reset", methods=["POST"])
def session_ui_reset():
    """Clear persisted kiosk session when the browser loads or refreshes.

    If a user was still logged in on the bridge, record Logout (power interruption)
    so audit trails do not show the prior session as still active after re-login.
    """
    try:
        user = data_service.get_current_user()
        if user:
            un = (user.get("username") or user.get("name") or "").strip().lower()
            now_ms = int(time.time() * 1000)
            last = getattr(app, "_last_session_ui_reset_audit", {}) or {}
            prev = last.get(un) or 0
            if not un or (now_ms - int(prev)) > 2000:
                _audit_session_logout(
                    user,
                    "power_interruption",
                    request_source="POST /api/data/auth/session-ui-reset",
                )
                last[un or "_"] = now_ms
                app._last_session_ui_reset_audit = last
        data_service.delete_session_power_audit_pending()
        data_service.clear_current_user()
        return jsonify({"success": True}), 200
    except Exception as e:
        app.logger.exception("Error during session UI reset")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/auth/approval-verify", methods=["POST"])
def approval_verify():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        method = str(payload.get("method") or "credentials").strip().lower()
        purpose = str(payload.get("purpose") or "recipe").strip().lower()
        if purpose not in ("recipe", "report", "user_admin", "export", "recipe_disable", "recipe_enable", "calibration"):
            return jsonify({"ok": False, "error": "purpose must be recipe, report, user_admin, export, recipe_disable, recipe_enable, or calibration"}), 400
        verifier = None
        username = (payload.get("username") or "").strip()

        if method == "credentials":
            password = str(payload.get("password") or "").strip()
            if not username or not password:
                return jsonify({"ok": False, "error": "Username and password are required"}), 400
            verifier = data_service.authenticate_user(username, password)
            if not verifier:
                _audit_event(
                    action="Approval verification",
                    outcome="failed",
                    entity_type="verification",
                    entity_name=purpose,
                    details="Invalid credentials",
                    target_user=username,
                    extra={"purpose": purpose, "attemptedUser": username, "method": "credentials"},
                )
                return jsonify({"ok": False, "error": "Invalid verifier username or password"}), 401
        elif method == "biometric":
            if not _is_biometric_enabled():
                return jsonify({"ok": False, "error": "Biometric login is disabled by Factory Settings."}), 403
            timeout_sec = float(payload.get("timeoutSec") or BIOMETRIC_LOGIN_TIMEOUT_SEC)
            identified = biometric_service.identify(timeout_sec=timeout_sec)
            if not identified.get("ok"):
                _audit_event(
                    action="Approval verification",
                    outcome="failed",
                    entity_type="verification",
                    entity_name=purpose,
                    details=identified.get("error") or "Biometric identify failed",
                    target_user="--",
                    extra={"purpose": purpose, "method": "biometric"},
                )
                return jsonify({"ok": False, "error": identified.get("error") or "Fingerprint not recognized"}), 401
            template_id = identified.get("templateId")
            member = data_service.get_member_by_fingerprint_template(template_id)
            if not member:
                _audit_event(
                    action="Approval verification",
                    outcome="failed",
                    entity_type="verification",
                    entity_name=purpose,
                    details="No member mapped to fingerprint",
                    target_user="--",
                    extra={"purpose": purpose, "method": "biometric", "templateId": template_id},
                )
                return jsonify({"ok": False, "error": "Fingerprint is not linked to any member account"}), 404
            status = str(member.get("status") or "active").strip().lower()
            if status != "active":
                _audit_event(
                    action="Approval verification",
                    outcome="denied",
                    entity_type="verification",
                    entity_name=purpose,
                    details="Verifier account not active",
                    target_user=member.get("username") or "--",
                    extra={"purpose": purpose, "method": "biometric", "templateId": template_id},
                )
                return jsonify({"ok": False, "error": "Verifier account is not active"}), 403
            if not bool(member.get("biometricEnabled", True)):
                _audit_event(
                    action="Approval verification",
                    outcome="denied",
                    entity_type="verification",
                    entity_name=purpose,
                    details="Verifier biometric disabled",
                    target_user=member.get("username") or "--",
                    extra={"purpose": purpose, "method": "biometric", "templateId": template_id},
                )
                return jsonify({"ok": False, "error": "Biometric login is disabled for this account"}), 403
            verifier = dict(member)
            username = verifier.get("username") or ""
        else:
            return jsonify({"ok": False, "error": "Unsupported verification method"}), 400

        verifier_role = str(verifier.get("role") or "").strip().lower()
        report_type_for_verify = None
        if purpose == "report":
            report_type_for_verify = _resolve_report_type_for_approval_verify(payload)
            eligible = _approval_verifier_eligible_for_report(verifier, report_type_for_verify)
        elif purpose == "recipe":
            eligible = _approval_verifier_eligible_for_recipe(verifier)
        elif purpose == "recipe_disable":
            eligible = _approval_verifier_eligible_for_recipe_disable(verifier)
        elif purpose == "recipe_enable":
            eligible = _approval_verifier_eligible_for_recipe_enable(verifier)
        elif purpose == "export":
            eligible = _approval_verifier_eligible_for_export(verifier)
            # Same person who is exporting cannot approve their own export (friability parity).
            if eligible:
                cur = data_service.get_current_user() or {}
                exporter_un = _norm_username(cur.get("username") or cur.get("name"))
                verifier_un = _norm_username(verifier.get("username") or username)
                if exporter_un and verifier_un and exporter_un == verifier_un:
                    _audit_self_approval_rejected(
                        "export",
                        verifier,
                        entity_type="export",
                        entity_name="USB export",
                        extra={"method": method},
                    )
                    return jsonify({
                        "ok": False,
                        "error": "You cannot approve your own export. Another user with export approval permission must verify.",
                    }), 403
        elif purpose == "calibration":
            eligible = _approval_verifier_eligible_for_calibration_start(verifier)
        else:
            eligible = _approval_verifier_eligible_for_user_admin(verifier)
        if not eligible:
            _audit_event(
                action="Approval verification",
                outcome="denied",
                entity_type="verification",
                entity_name=purpose,
                details="Verifier lacks required permission",
                target_user=verifier.get("username") or username,
                extra={"purpose": purpose, "verifierRole": verifier_role, "method": method},
            )
            return jsonify({"ok": False, "error": "Verifier does not have permission for this approval"}), 403

        if verifier_role != "factory":
            member = data_service.get_member_by_username(verifier.get("username") or username)
            if member:
                status = str(member.get("status") or "active").strip().lower()
                if status != "active":
                    _audit_event(
                        action="Approval verification",
                        outcome="denied",
                        entity_type="verification",
                        entity_name=purpose,
                        details="Verifier account not active",
                        target_user=verifier.get("username") or username,
                        extra={"purpose": purpose, "method": method},
                    )
                    return jsonify({"ok": False, "error": "Verifier account is not active"}), 403
        self_err = _approval_verify_self_approval_blocked(purpose, verifier, payload)
        if self_err:
            return jsonify({"ok": False, "error": self_err}), 403


        token, token_payload = _issue_approval_verify_token(
            verifier, purpose, report_type=report_type_for_verify if purpose == "report" else None
        )
        vname = verifier.get("username") or username
        vdisplay = (verifier.get("name") or vname or "--").strip() or "--"
        session_actor = _audit_actor()
        verify_detail = (
            "Verified by {} ({}) for {} | method {} | requested by {}"
        ).format(
            vdisplay,
            vname,
            purpose,
            method,
            session_actor.get("user") or "--",
        )
        # TTA_AUDIT_ROLE: attribute Roles column to verifier (Admin), not session operator (User)
        _audit_event(
            action="Approval verification",
            outcome="success",
            entity_type="verification",
            entity_name=purpose,
            details=verify_detail,
            target_user=vname,
            actor_user=vname,
            actor_role=verifier_role or "--",
            actor_name=vdisplay,
            signature={"mode": method, "username": vname, "role": verifier_role},
            extra={"purpose": purpose, "method": method, "verifierUsername": vname, "verifierName": vdisplay},
        )
        return jsonify(
            {
                "ok": True,
                "token": token,
                "expiresInSec": APPROVAL_VERIFY_TTL_SECONDS,
                "verifier": {
                    "username": token_payload.get("username"),
                    "name": token_payload.get("name"),
                    "role": token_payload.get("role"),
                },
            }
        ), 200
    except Exception as e:
        app.logger.exception("Error during approval verification")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/data/auth/current-user", methods=["GET"])
def get_current_user_route():
    try:
        user = data_service.refresh_current_user_from_member() or data_service.get_current_user()
        # Never return a non-dict (e.g. [] from legacy JSON defaults) — browsers treat
        # empty arrays as truthy and would skip the login screen.
        if not isinstance(user, dict):
            user = None
        elif user:
            user = data_service.sanitize_member_for_client(user) or user
            if not isinstance(user, dict):
                user = None
        return jsonify({"user": user}), 200
    except Exception as e:
        app.logger.exception("Error getting current user")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/auth/profile", methods=["GET"])
def get_own_profile():
    """Any logged-in member may read their own profile (for the User Profile screen)."""
    try:
        err = _require_auth()
        if err:
            return err
        member, cur = _resolve_session_member_record()
        if member:
            return jsonify({"member": data_service.sanitize_member_for_client(member) or member}), 200
        if cur:
            return jsonify({"member": data_service.sanitize_member_for_client(cur) or cur}), 200
        return jsonify({"error": "Member not found"}), 404
    except Exception as e:
        app.logger.exception("Error getting own profile")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/auth/profile", methods=["PUT"])
def update_own_profile():
    """Logged-in member may change their own password only (identity is locked)."""
    try:
        err = _require_auth()
        if err:
            return err
        payload = request.get_json(force=True, silent=True) or {}
        member, cur = _resolve_session_member_record()
        if not member:
            if cur and str((cur.get("username") or "")).strip().upper() == data_service.FACTORY_USERNAME.upper():
                return jsonify({"error": "Factory profile is managed locally on this device."}), 400
            return jsonify({"error": "Member not found"}), 404
        member_id = int(member.get("id"))
        before_member = dict(member)
        new_password = str(payload.get("password") or "").strip()
        old_password = str(payload.get("oldPassword") or payload.get("old_password") or "")
        if not new_password:
            return jsonify({"error": "New password is required."}), 400
        if not old_password:
            return jsonify({"error": "Current password is required."}), 400
        username = str(member.get("username") or "").strip()
        auth_user = data_service.authenticate_user(username, old_password)
        if not auth_user:
            return jsonify({"error": "Current password is incorrect."}), 401
        if old_password == new_password:
            return jsonify({"error": "New password must be different from current password."}), 400
        try:
            member_data = _self_profile_payload_from_request(before_member, {"password": new_password})
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        acting_id = _session_member_id()
        data_service.save_member(member_data, acting_user_id=acting_id)
        updated = data_service.get_member(member_id) or member_data
        data_service.refresh_current_user_from_member()
        cur_after = data_service.get_current_user() or {}
        sig = {
            "mode": "self",
            "username": (cur_after.get("username") or cur_after.get("name") or "").strip() or "--",
            "role": (cur_after.get("role") or "").strip() or "--",
        }
        uname = updated.get("username") or updated.get("name") or ""
        _audit_event(
            action="Password changed",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=uname,
            details="Password changed (self) for user: {}".format(uname),
            target_user=uname,
            signature=sig,
        )
        safe = data_service.sanitize_member_for_client(updated) or dict(updated)
        return jsonify({"ok": True, "member": safe}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error updating own profile")
        return jsonify({"error": str(e)}), 500


# =================== DATA: AUDIT LOG ==========================


def _require_export_usb_and_verification_json():
    """Return (error_response_or_None, export_approval_verifier_payload_or_None).

    Consumes the export approval token (non-factory) and returns the verifier so
    export audit rows can record who approved. Same-person export approval is blocked
    (leaktest/friability parity): initiator needs export-usb; a different user with
    export-approve must verify.
    """
    cur = data_service.get_current_user()
    if not cur:
        return (jsonify({"success": False, "error": "Unauthorized"}), 401), None
    data_service.refresh_current_user_from_member()
    if not _session_has_internal("export-usb"):
        return (
            jsonify(
                {
                    "success": False,
                    "error": "Forbidden. Export to USB is not permitted for this account.",
                }
            ),
            403,
        ), None
    role = str(cur.get("role") or "").strip().lower()
    verifier = None
    if role != "factory":
        verified, verify_err = _consume_approval_verify_token("export")
        if verify_err:
            return (jsonify({"success": False, "error": verify_err}), 401), None
        # Same person who is exporting cannot approve their own export.
        exporter_un = _norm_username(cur.get("username") or cur.get("name"))
        verifier_un = _norm_username((verified or {}).get("username") or (verified or {}).get("name"))
        if exporter_un and verifier_un and exporter_un == verifier_un:
            _audit_self_approval_rejected(
                "export",
                verified,
                entity_type="export",
                entity_name="USB export",
            )
            return (
                jsonify(
                    {
                        "success": False,
                        "error": "You cannot approve your own export. Another user with export approval permission must verify.",
                    }
                ),
                403,
            ), None
        verifier = verified
    return None, verifier


def _export_actor_labels(user_dict):
    """Username / display name / role for export audit 'exported by' / 'approved by'."""
    if not user_dict:
        return "--", "--", "--"
    username = str(
        user_dict.get("username") or user_dict.get("name") or ""
    ).strip() or "--"
    name = str(user_dict.get("name") or username).strip() or "--"
    role = str(user_dict.get("role") or "").strip() or "--"
    return username, name, role


def _export_approved_by_from_verifier(verifier, cur=None):
    """Resolve export approver: verifier when present, else factory session user."""
    if verifier:
        return _export_actor_labels(verifier)
    cur = cur if cur is not None else (data_service.get_current_user() or {})
    role = str((cur or {}).get("role") or "").strip().lower()
    if role == "factory":
        return _export_actor_labels(cur)
    return "--", "--", "--"


def _format_export_approved_by_clause(verifier, cur=None):
    """'approved by Name (username)' for audit details."""
    username, name, _role = _export_approved_by_from_verifier(verifier, cur=cur)
    if username == "--" and name == "--":
        return "approved by --"
    if name and name != username and username != "--":
        return "approved by {} ({})".format(name, username)
    return "approved by {}".format(name if name != "--" else username)


def _audit_export_action(action, base_details, cur, verifier, *, outcome="success"):
    """Write export audit with exporter as actor and approver named in details.

    ``outcome`` must be ``success`` or ``failed`` so Audit Trails show pass/fail
    correctly (legacy ``_audit`` always stored success).
    """
    cur = cur or data_service.get_current_user() or {}
    ex_u, ex_n, ex_r = _export_actor_labels(cur)
    ap_u, ap_n, ap_r = _export_approved_by_from_verifier(verifier, cur=cur)
    detail = "{} | exported by {} ({}) | approved by {} ({})".format(
        base_details,
        ex_n,
        ex_u,
        ap_n,
        ap_u,
    )
    outcome_norm = str(outcome or "success").strip().lower() or "success"
    if outcome_norm not in ("success", "failed", "denied"):
        outcome_norm = "success"
    _audit_event(
        action=action,
        outcome=outcome_norm,
        entity_type="export",
        entity_name=action,
        details=detail,
        actor_user=ex_u if ex_u != "--" else None,
        actor_role=ex_r if ex_r != "--" else None,
        actor_name=ex_n if ex_n != "--" else None,
    )
    # Dedicated row so the approver appears in the User column (success only).
    if outcome_norm == "success" and (ap_u != "--" or ap_n != "--"):
        _audit_event(
            action="Export approved",
            outcome="success",
            entity_type="export",
            entity_name=action,
            details="{} | {}".format(action, detail),
            actor_user=ap_u if ap_u != "--" else ap_n,
            actor_role=ap_r if ap_r != "--" else None,
            actor_name=ap_n if ap_n != "--" else None,
        )


def _audit_error_from_response(resp) -> str:
    try:
        if resp is not None:
            data = resp.get_json(silent=True) or {}
            return str(data.get("error") or data.get("message") or "").strip()
    except Exception:
        pass
    return ""


def _audit_report_ids_label(report_ids) -> str:
    out = []
    for rid in report_ids or []:
        try:
            out.append(str(int(rid)))
        except (TypeError, ValueError):
            continue
    return ", ".join(out)


def _export_failure_audit_detail(reason) -> str:
    """Prefer a clear operator-facing failure line for audit trails."""
    raw = str(reason or "").strip()
    if not raw:
        return _friendly_export_error("export failed")
    low = raw.lower()
    if (
        "cannot approve" in low
        or "must be approved" in low
        or "forbidden" in low
        or "unauthorized" in low
        or "no report" in low
        or "format the pendrive" in low
        or "no external pendrive" in low
        or "multiple pendrives" in low
        or "pendrive is full" in low
        or "could not access the pendrive" in low
        or "operator reported" in low
    ):
        return raw
    return _friendly_export_error(raw)


def _log_reports_export_failure(cur, verifier, reason, report_ids=None, extra=None) -> None:
    detail = _export_failure_audit_detail(reason)
    label = _audit_report_ids_label(report_ids)
    if label:
        detail = "{} | report ids: {}".format(detail, label)
    fail_extra = dict(extra or {})
    if label:
        fail_extra["reportIds"] = label
    raw = str(reason or "").strip()
    if raw and raw not in detail:
        fail_extra["rawError"] = raw[:500]
    _audit_export_action(
        "Reports export failed",
        detail,
        cur,
        None,
        outcome="failed",
    )


def _log_audit_export_failure(cur, verifier, reason, extra=None) -> None:
    detail = _export_failure_audit_detail(reason)
    raw = str(reason or "").strip()
    if raw and raw not in detail:
        detail = "{} | {}".format(detail, raw[:200])
    _audit_export_action(
        "Audit trail export failed",
        detail,
        cur,
        None,
        outcome="failed",
    )


def _usb_export_pdf_basename(product, report_id, created_at) -> str:
    """Short FAT-safe PDF name — long product/ISO stamps cause intermittent VFAT write failures."""
    safe_name = "".join(c for c in str(product or "") if c.isalnum() or c in "-_") or "report"
    safe_name = safe_name[:40]
    safe_ts = "".join(c for c in str(created_at or "") if c.isalnum() or c in "-_")[:20] or "ts"
    return "{}_{}_{}.pdf".format(safe_name, report_id, safe_ts)


@app.route("/api/data/audit-log", methods=["GET"])
def get_audit_log():
    """Return audit log entries. Requires audit-view permission (Factory bypass in RBAC)."""
    try:
        cur = data_service.get_current_user()
        if not cur:
            return jsonify({"error": "Unauthorized"}), 401
        if not _session_has_internal("audit-view"):
            return jsonify({"error": "Forbidden. You do not have permission to view the audit log."}), 403

        if str(request.args.get("log_view") or "").strip() == "1":
            _audit(
                cur.get("username") or cur.get("name"),
                cur.get("role"),
                "Audit log viewed",
                "",
            )

        user = request.args.get("user")
        filter_role = request.args.get("role")
        action = request.args.get("action")
        from_ts = request.args.get("from")
        to_ts = request.args.get("to")
        filters = {}
        if user:
            filters["user"] = user
        if filter_role:
            filters["role"] = filter_role
        if action:
            filters["action"] = action
        if from_ts:
            try:
                filters["from"] = int(from_ts)
            except (TypeError, ValueError):
                pass
        if to_ts:
            try:
                filters["to"] = int(to_ts)
            except (TypeError, ValueError):
                pass
        entries = audit_service.list_entries(filters)
        return jsonify({"entries": _prepare_audit_entries_for_display(entries)}), 200
    except Exception as e:
        app.logger.exception("Error listing audit log")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/audit-log/event", methods=["POST"])
def create_client_audit_event():
    """Allow UI to emit lifecycle audit events for run navigation/actions."""
    try:
        cur = data_service.get_current_user()
        if not cur or not (cur.get("username") or cur.get("name")):
            return jsonify({"ok": False, "error": "Authentication required"}), 401
        payload = request.get_json(force=True, silent=True) or {}
        action = str(payload.get("action") or "").strip()
        details = str(payload.get("details") or "").strip()
        if not action:
            return jsonify({"ok": False, "error": "action is required"}), 400
        actor = _audit_actor()
        outcome = str(payload.get("outcome") or "success").strip() or "success"
        event_type = str(payload.get("eventType") or payload.get("event_type") or "lifecycle").strip() or "lifecycle"
        entity_type = str(payload.get("entityType") or payload.get("entity_type") or "").strip()
        entity_name = str(payload.get("entityName") or payload.get("entity_name") or "").strip()
        entity_id = payload.get("entityId", payload.get("entity_id"))
        reason = str(payload.get("reason") or "").strip()
        extra = payload.get("extra")
        if extra is None and payload.get("extraJson"):
            extra = payload.get("extraJson")
        audit_time = _audit_time_fields()
        audit_service.log_structured_event(
            user=actor.get("user"),
            role=actor.get("role"),
            action=action,
            details=details,
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_name=entity_name,
            outcome=outcome,
            reason=reason,
            session_user=actor.get("user"),
            session_role=actor.get("role"),
            request_source="POST /api/data/audit-log/event",
            extra=extra,
            timestamp_ms=audit_time.get("timestamp_ms"),
            date_time=audit_time.get("date_time"),
        )
        return jsonify({"ok": True}), 200
    except Exception as e:
        app.logger.exception("Error creating client audit event")
        return jsonify({"ok": False, "error": str(e)}), 500


def _html_escape(value):
    """HTML-escape a value, treating None as empty."""
    if value is None:
        return ""
    s = str(value)
    return (
        s.replace("&", "&amp;")
         .replace("<", "&lt;")
         .replace(">", "&gt;")
         .replace('"', "&quot;")
         .replace("'", "&#39;")
    )


def _format_wall_datetime_for_audit(dt_value) -> str:
    """Human-readable date/time for audit details (dd/mm/yyyy HH:MM:SS)."""
    if dt_value is None:
        return "--"
    s = str(dt_value).strip()
    if not s:
        return "--"
    try:
        clean = s.replace("Z", "").strip()
        if "+" in clean:
            clean = clean.split("+", 1)[0].strip()
        if clean.count("-") > 2:
            clean = clean.rsplit("-", 1)[0].strip()
        dt_obj = datetime.fromisoformat(clean)
        if getattr(dt_obj, "tzinfo", None) is not None:
            dt_obj = dt_obj.replace(tzinfo=None)
        return dt_obj.strftime("%d/%m/%Y %H:%M:%S")
    except Exception:
        return s


def _humanize_audit_details(action: str, details: str) -> str:
    """Normalize verbose/internal audit detail text for UI and PDF export."""
    action = str(action or "").strip()
    details = audit_service._details_audit_display(details)
    if not details:
        return details
    if action in ("Power interruption", "Power interruption logout"):
        import re
        if "privileged factory session" in details.lower():
            return "Unclean shutdown during factory session"
        m = re.search(r"User\s+([^\s]+)\s+was logged in", details, re.I)
        if m:
            return "Unclean shutdown while {} was logged in".format(m.group(1))
        m2 = re.search(r"Unclean shutdown while\s+([^\s]+)", details, re.I)
        if m2:
            return "Unclean shutdown while {} was logged in".format(m2.group(1))
        if "kiosk-bridge" in details.lower() or "clean shutdown" in details.lower():
            return "Unclean shutdown during active session"
        return details
    if action == "Reports exported" or action == "Export approved":
        import re
        if "approved by" in details.lower() or details.lower().startswith("exported "):
            return details
        m = re.search(r"\bok=(\d+)", details)
        if m:
            n = int(m.group(1))
            return "Exported {} report{} to USB".format(n, "" if n == 1 else "s")
        return details if details else "Exported report(s) to USB"
    if action in ("Audit trail exported", "Recipes exported", "Audit export cycle started"):
        return details
    if action in ("Print thermal", "Print A4"):
        details = (
            details.replace(" | full data", "")
            .replace("| full data", "")
            .replace(" | inline", "")
            .replace("| inline", "")
            .strip()
        )
        import re
        m = re.search(r"report\s+id\s+(\d+)", details, re.I)
        if m:
            return "Report id {}".format(m.group(1))
        return details
    if action == "Report PDF generated":
        import re
        m = re.search(r"report\s+id\s+(\d+)", details, re.I)
        if not m:
            m = re.search(r"report\s+(\d+)", details, re.I)
        if m:
            rid = m.group(1)
            if "aborted PDF" in details:
                return "Report id {} | aborted PDF".format(rid)
            pf = re.search(r"\|\s*(PASS|FAIL)\s*\|", details, re.I)
            if pf and "approved PDF" in details:
                return "Report id {} | {} | approved PDF".format(rid, pf.group(1))
            if "approved PDF" in details:
                return "Report id {} | approved PDF".format(rid)
            return "Report id {}".format(rid)
        return "Report PDF saved"
    if action in ("Report aborted", "Report aborted (power loss)", "Report approved (power off)",
                  "Pending report discarded", "Report approved", "Test performed", "Quick test performed", "Validation performed"):
        import re
        details = re.sub(
            r"\s*\|\s*awaiting approval \(PDF after approval\)",
            " | awaiting approval",
            details,
            flags=re.I,
        )
        return details
    if action == "System date change":
        if details.lower().startswith("changed from"):
            return details
        import re
        if re.match(r"^\d{4}-\d{2}-\d{2}T", details):
            return "Set to {}".format(_format_wall_datetime_for_audit(details))
        return _format_wall_datetime_for_audit(details)
    if "/opt/kiosk/" in details or "/media/" in details:
        import re
        details = re.sub(
            r"report\s+(\d+)\s*->\s*\S+",
            r"Report id \1",
            details,
            flags=re.I,
        )
        details = re.sub(r"\s*\|\s*dir\s+\S+", "", details, flags=re.I)
    return details


def _audit_entry_should_omit(entry: dict) -> bool:
    """Drop noisy or sensitive rows from operator-facing audit views."""
    action = str(entry.get("action") or "").strip()
    outcome = str(entry.get("outcome") or "").strip().lower()
    details = str(entry.get("details") or "").strip().lower()
    if action == "Login" and "invalid username" in details:
        return True
    if "privileged factory session" in details:
        return True
    if "factory session started" in details or "factory session ended" in details:
        return True
    if "unclean shutdown during factory session" in details:
        return True
    return False


def _audit_entry_wall_sort_key(entry):
    """Sort key: wall-clock dateTime (latest first), then timestamp/id."""
    raw = str((entry or {}).get("dateTime") or (entry or {}).get("date_time") or "").strip()
    dt_obj = None
    if raw:
        for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt_obj = datetime.strptime(raw[:19].replace("Z", ""), fmt) if fmt.startswith("%Y-%m-%dT") else datetime.strptime(raw, fmt)
                break
            except Exception:
                dt_obj = None
        if dt_obj is None and "T" in raw:
            try:
                dt_obj = datetime.fromisoformat(raw.replace("Z", "+00:00").split("+")[0])
            except Exception:
                dt_obj = None
    ts = 0
    try:
        ts = int((entry or {}).get("timestamp") or 0)
    except (TypeError, ValueError):
        ts = 0
    eid = 0
    try:
        eid = int((entry or {}).get("id") or 0)
    except (TypeError, ValueError):
        eid = 0
    wall = dt_obj.timestamp() if dt_obj is not None else (ts / 1000.0 if ts else 0)
    return (wall, ts, eid)


def _prepare_audit_entries_for_display(entries):
    out = []
    for entry in entries or []:
        if _audit_entry_should_omit(entry):
            continue
        row = dict(entry)
        row["role"] = _display_role_label(row.get("role"))
        row["details"] = _humanize_audit_details(row.get("action"), row.get("details"))
        out.append(row)
    # Latest wall-clock first (monotonic timestamp bumps can disagree with dateTime).
    out.sort(key=_audit_entry_wall_sort_key, reverse=True)
    return out


def _build_audit_trail_html(entries, filters, factory):
    """Build a printable A4 audit-trail HTML document.

    Layout: branded header (company/model/serial from factory settings),
    filter summary, then a wide rows-table. Long detail strings wrap. The
    document is rendered to PDF by pdf_generator.render_html_to_pdf, which
    produces an inherently write-protected file.
    """
    factory = factory or {}
    company = _html_escape(factory.get("companyName") or "")
    model = _html_escape(factory.get("modelNo") or "")
    serial = _html_escape(factory.get("serialNo") or "")
    location = _html_escape(factory.get("companyLocation") or factory.get("location") or "")
    instrument_no = _html_escape(factory.get("instrumentId") or "")
    generated_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    def _fmt_ts(ts):
        try:
            ts_int = int(ts)
        except (TypeError, ValueError):
            return _html_escape(ts) if ts else ""
        if ts_int <= 0:
            return ""
        if ts_int > 10 ** 12:
            ts_int = ts_int // 1000
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts_int))

    def _split_date_time_cell(raw, timestamp_fallback):
        """Return (date_html, time_html). Splits any 'DATE TIME' string on the first space.

        Accepts the pre-formatted 'dateTime' string from the audit entry (preferred)
        or a numeric timestamp fallback. Either field is HTML-escaped before return.
        Empty inputs yield ('--', '').
        """
        raw_str = ""
        if raw:
            raw_str = str(raw).strip()
        elif timestamp_fallback is not None:
            raw_str = _fmt_ts(timestamp_fallback).strip()
        if not raw_str:
            return ("--", "")
        date_part, time_part = raw_str, ""
        idx = raw_str.find(" ")
        if idx > 0:
            date_part = raw_str[:idx].strip()
            time_part = raw_str[idx + 1:].strip()
        return (_html_escape(date_part), _html_escape(time_part))

    chips = []
    if filters.get("user"):
        chips.append("User = " + _html_escape(filters["user"]))
    if filters.get("role"):
        chips.append("Role = " + _html_escape(filters["role"]))
    if filters.get("action"):
        chips.append("Action = " + _html_escape(filters["action"]))
    if filters.get("from"):
        chips.append("From = " + _fmt_ts(filters["from"]))
    if filters.get("to"):
        chips.append("To = " + _fmt_ts(filters["to"]))
    chips_html = (
        '<div class="chips">' +
        "".join('<span class="chip">' + c + "</span>" for c in chips) +
        "</div>"
    ) if chips else '<div class="chips muted">No filters applied (all entries).</div>'

    if entries:
        rows = []
        for i, e in enumerate(entries, start=1):
            date_part, time_part = _split_date_time_cell(e.get("dateTime"), e.get("timestamp"))
            usr = _html_escape(e.get("user") or "--")
            rol = _html_escape(e.get("role") or "--")
            act = _html_escape(e.get("action") or "")
            det = _html_escape(e.get("details") or "")
            outcome = _html_escape(e.get("outcome") or "")
            rows.append(
                "<tr>"
                "<td class=\"col-sl\">{sl}</td>"
                "<td class=\"col-dt\">"
                  "<span class=\"dt-date\">{d}</span>"
                  "<span class=\"dt-time\">{t}</span>"
                "</td>"
                "<td>{usr}</td>"
                "<td>{rol}</td>"
                "<td>{act}</td>"
                "<td class=\"col-out\">{out}</td>"
                "<td class=\"col-det\">{det}</td>"
                "</tr>".format(sl=i, d=date_part, t=time_part, usr=usr, rol=rol, act=act, out=outcome, det=det)
            )
        rows_html = "".join(rows)
    else:
        rows_html = '<tr><td colspan="7" class="empty">No audit entries match the filters.</td></tr>'

    return (
        '<!doctype html><html><head><meta charset="utf-8"><title>Audit Trail Export</title>'
        '<style>'
        '@page { size: A4 portrait; margin: 10mm; }'
        'html, body { margin: 0; padding: 0; background:#ffffff; color:#111;'
        '   font-family: "Inter", "Segoe UI", Roboto, Arial, sans-serif; font-size: 9.5pt; }'
        'h1 { font-size: 14pt; margin: 0 0 4px 0; letter-spacing: 0.5px; }'
        'h2 { font-size: 11pt; margin: 0 0 8px 0; color:#444; font-weight: 600; }'
        '.brand { display:flex; justify-content:space-between; align-items:flex-end; '
        '         border-bottom: 2px solid #111; padding-bottom: 6px; margin-bottom: 8px; }'
        '.brand .meta { text-align: right; font-size: 9pt; color:#333; }'
        '.brand .meta div { line-height: 1.35; }'
        '.brand .meta strong { color:#111; }'
        '.chips { margin: 4px 0 8px 0; }'
        '.chip { display:inline-block; padding: 2px 8px; margin-right: 6px; margin-bottom: 4px;'
        '        background:#eef2ff; color:#1e3a8a; border-radius: 12px; font-size: 8.5pt; }'
        '.muted { color:#666; font-style: italic; font-size: 8.5pt; }'
        'table { width:100%; border-collapse: collapse; table-layout: fixed; }'
        'thead th { background:#111827; color:#fff; padding: 6px 6px; text-align: left;'
        '           font-weight:600; font-size: 9pt; border: 1px solid #111827; }'
        'tbody td { border: 1px solid #d1d5db; padding: 5px 6px; vertical-align: top;'
        '           word-wrap: break-word; overflow-wrap: break-word; }'
        'tbody tr:nth-child(even) td { background: #f9fafb; }'
        '.col-sl  { width: 4%; text-align: right; font-variant-numeric: tabular-nums; }'
        '.col-dt  { width: 11%; font-variant-numeric: tabular-nums; line-height: 1.25; }'
        '.col-dt .dt-date { display: block; white-space: nowrap; font-weight: 600; }'
        '.col-dt .dt-time { display: block; white-space: nowrap; font-size: 8.5pt; color: #444; }'
        '.col-out { width: 9%; }'
        '.col-det { width: 36%; }'
        '.empty { text-align: center; padding: 18px 0; color:#666; font-style: italic; }'
        '.footer { margin-top: 10px; font-size: 8pt; color:#555; '
        '          border-top: 1px solid #d1d5db; padding-top: 6px; }'
        '.footer .left  { float: left; }'
        '.footer .right { float: right; }'
        '.footer::after { content: ""; display: block; clear: both; }'
        '</style></head><body>'
        '<div class="brand">'
        '  <div>'
        '    <h1>AUDIT TRAIL EXPORT</h1>'
        '    <h2>' + (company or "Tablet Hardness Tester") + '</h2>'
        '  </div>'
        '  <div class="meta">'
        '    <div><strong>Model:</strong> ' + (model or "--") + '</div>'
        '    <div><strong>Serial:</strong> ' + (serial or "--") + '</div>'
        '    <div><strong>Instrument:</strong> ' + (instrument_no or "--") + '</div>'
        '    <div><strong>Location:</strong> ' + (location or "--") + '</div>'
        '    <div><strong>Generated:</strong> ' + _html_escape(generated_at) + '</div>'
        '    <div><strong>Entries:</strong> ' + str(len(entries)) + '</div>'
        '  </div>'
        '</div>'
        + chips_html +
        '<table>'
        '  <thead><tr>'
        '    <th class="col-sl">#</th>'
        '    <th class="col-dt">Date &amp; Time</th>'
        '    <th>User</th>'
        '    <th>Role</th>'
        '    <th>Action</th>'
        '    <th class="col-out">Outcome</th>'
        '    <th class="col-det">Details</th>'
        '  </tr></thead>'
        '  <tbody>' + rows_html + '</tbody>'
        '</table>'
        '<div class="footer">'
        '  <span class="left">This document is auto-generated and write-protected (PDF).</span>'
        '  <span class="right">' + _html_escape(generated_at) + '</span>'
        '</div>'
        '</body></html>'
    )


def _parse_audit_export_filters(data):
    filters_in = (data or {}).get("filters") or {}
    filters = {}
    if filters_in.get("user"):
        filters["user"] = filters_in.get("user")
    if filters_in.get("role"):
        filters["role"] = filters_in.get("role")
    if filters_in.get("action"):
        filters["action"] = filters_in.get("action")
    for key in ("from", "to"):
        if filters_in.get(key) is not None:
            try:
                filters[key] = int(filters_in.get(key))
            except (TypeError, ValueError):
                pass
    return filters


@app.route("/api/audit/export/stage", methods=["POST"])
def audit_export_stage():
    """Stage filtered audit entries for verified USB export (24h purge tracking)."""
    try:
        audit_gate = _require_session_internal(
            "audit-view",
            "Forbidden. You do not have permission to export audit trails.",
        )
        if audit_gate:
            return audit_gate
        cur = data_service.get_current_user()
        data = request.get_json(force=True, silent=True) or {}
        filters = _parse_audit_export_filters(data)
        entries = audit_service.list_entries(filters)
        entry_ids = [e.get("id") for e in entries if e.get("id") is not None]
        exporter = str((cur or {}).get("username") or (cur or {}).get("name") or "").strip()
        batch = audit_service.stage_audit_export(entry_ids, exporter, "", filters=filters)
        return jsonify({
            "success": True,
            "batchId": batch.get("id"),
            "export_id": batch.get("id"),
            "entryCount": len(entry_ids),
            "entryIds": entry_ids,
            "deprecated": "Prefer /api/audit/export then /api/audit/export/confirm",
        }), 200
    except Exception as e:
        app.logger.exception("Error staging audit export")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/reports/export/stage", methods=["POST"])
def reports_export_stage():
    """Stage report IDs for verified USB export (24h purge tracking)."""
    try:
        cur = data_service.get_current_user()
        if not cur:
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        if not _session_has_internal("export-usb"):
            return jsonify({"success": False, "error": "Forbidden. Export to USB is not permitted for this account."}), 403
        data = request.get_json(force=True, silent=True) or {}
        raw_ids = data.get("report_ids", [])
        report_ids = []
        for rid in raw_ids:
            try:
                report_ids.append(int(rid))
            except (TypeError, ValueError):
                continue
        if not report_ids:
            return jsonify({"success": False, "error": "No report IDs provided"}), 400
        exporter = str((cur or {}).get("username") or (cur or {}).get("name") or "").strip()
        batch = data_service.stage_report_export(report_ids, exporter, "")
        return jsonify({
            "success": True,
            "batchId": batch.get("id"),
            "export_id": batch.get("id"),
            "reportCount": len(report_ids),
            "reportIds": report_ids,
            "deprecated": "Prefer stream/export then /api/reports/export/confirm",
        }), 200
    except Exception as e:
        app.logger.exception("Error staging report export")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/audit/export", methods=["POST"])
def export_audit_trails():
    """Export filtered audit entries as a write-protected PDF on the external pendrive.

    Success audit is written only after the operator verifies the USB copy
    (``/api/audit/export/confirm``). Failures are audited immediately.
    """
    mounted_now = None
    cur = None
    export_verifier = None
    try:
        gate, export_verifier = _require_export_usb_and_verification_json()
        cur = data_service.get_current_user()
        if gate is not None:
            err_msg = _audit_error_from_response(gate[0]) or "Export approval or permission denied"
            if "cannot approve your own export" not in err_msg.lower():
                _log_audit_export_failure(cur, export_verifier, err_msg)
            return gate
        audit_gate = _require_session_internal(
            "audit-view",
            "Forbidden. You do not have permission to export audit trails.",
        )
        if audit_gate:
            _log_audit_export_failure(
                cur,
                export_verifier,
                _audit_error_from_response(audit_gate[0])
                or "Forbidden. You do not have permission to export audit trails.",
            )
            return audit_gate

        data = request.get_json(force=True, silent=True) or {}
        filters_in = data.get("filters") or {}
        device_path = (data.get("device_path") or "").strip() or None
        export_path = (data.get("export_path") or "").strip() or None

        user = filters_in.get("user")
        filter_role = filters_in.get("role")
        action = filters_in.get("action")
        from_ts = filters_in.get("from")
        to_ts = filters_in.get("to")
        filters = {}
        if user:
            filters["user"] = user
        if filter_role:
            filters["role"] = filter_role
        if action:
            filters["action"] = action
        if from_ts:
            try:
                filters["from"] = int(from_ts)
            except (TypeError, ValueError):
                pass
        if to_ts:
            try:
                filters["to"] = int(to_ts)
            except (TypeError, ValueError):
                pass

        export_dir, err, devices, mounted_now = _resolve_export_destination(device_path, export_path)
        if err == "MULTIPLE_PENDRIVES":
            _log_audit_export_failure(cur, export_verifier, "Multiple pendrives detected. Choose one.")
            return jsonify({"success": False, "error": "Multiple pendrives detected. Choose one.", "devices": devices, "code": "MULTIPLE_PENDRIVES"}), 409
        if err:
            _log_audit_export_failure(cur, export_verifier, err)
            return jsonify({"success": False, "error": _friendly_export_error(err), "devices": devices}), 400
        try:
            export_dir.mkdir(parents=True, exist_ok=True)
        except OSError as oe:
            _log_audit_export_failure(cur, export_verifier, oe)
            return jsonify({"success": False, "error": _friendly_export_error(oe)}), 500

        entries = _prepare_audit_entries_for_display(audit_service.list_entries(filters))
        try:
            factory = data_service.get_factory_settings() or {}
        except Exception:
            factory = {}
        html = _build_audit_trail_html(entries, filters, factory)
        timestamp = time.strftime("%Y-%m-%d_%H%M%S", time.localtime())
        out_path = export_dir / "audit_trail_{}.pdf".format(timestamp)
        try:
            pdf_generator.render_html_to_pdf(html, out_path)
        except Exception as render_err:
            _log_audit_export_failure(cur, export_verifier, render_err)
            return jsonify({"success": False, "error": _friendly_export_error(render_err)}), 500
        # Make the file read-only on the filesystem if the target FS supports it.
        # vfat ignores chmod, but ext4 / exfat-utils etc. will keep it.
        try:
            os.chmod(out_path, 0o444)
        except OSError:
            pass

        power_off = bool(data.get("power_off") or False)
        unmount_detail = _finalize_usb_export(
            export_dir, mounted_now, export_path=export_path, power_off=power_off
        )
        mounted_now = None

        batch_id = (data.get("batch_id") or data.get("batchId") or data.get("export_id") or "").strip()
        ap_u, _ap_n, _ap_r = _export_approved_by_from_verifier(export_verifier, cur=cur)
        if not batch_id:
            entry_ids = [e.get("id") for e in entries if e.get("id") is not None]
            exporter = str((cur or {}).get("username") or (cur or {}).get("name") or "").strip()
            batch = audit_service.stage_audit_export(entry_ids, exporter, ap_u or "", filters=filters)
            batch_id = str(batch.get("id") or "")
        # Do not confirm yet — operator must verify USB via /api/audit/export/confirm
        # Success audit is deferred until that verify (leaktest/friability parity).
        try:
            batches = audit_service.read_audit_export_schedule()
            for b in batches:
                if str(b.get("id")) == str(batch_id):
                    b["pdfPath"] = str(out_path)
                    if ap_u:
                        b["approverUsername"] = ap_u
                    break
            audit_service.write_audit_export_schedule(batches)
        except Exception:
            app.logger.exception("Failed attaching pdfPath to staged audit export")
        return jsonify({
            "success": True,
            "path": str(out_path),
            "export_directory": str(export_dir),
            "format": "pdf",
            "entries": len(entries),
            "unmount_detail": unmount_detail,
            "batchId": batch_id or None,
            "export_id": batch_id or None,
            "entries_staged": len(entries) if batch_id else 0,
            "retentionNote": "After you verify the USB copy, exported audit rows are purged from this device after 24 hours.",
            "approvedBy": ap_u,
        }), 200
    except Exception as e:
        try:
            _finalize_usb_export(None, mounted_now, export_path=None, power_off=False)
        except Exception:
            pass
        app.logger.exception("Error exporting audit trails")
        try:
            _log_audit_export_failure(cur or data_service.get_current_user(), export_verifier, e)
        except Exception:
            app.logger.exception("Failed to write audit-trail export failure audit row")
        return jsonify({"success": False, "error": _friendly_export_error(e)}), 500




@app.route("/api/audit/export/confirm", methods=["POST"])
def confirm_audit_export():
    """Operator confirmed USB audit export; starts 24h retention timer (LeakTest contract)."""
    try:
        cur = data_service.get_current_user()
        if not cur:
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        audit_gate = _require_session_internal(
            "audit-view",
            "Forbidden. You do not have permission to export audit trails.",
        )
        if audit_gate:
            return audit_gate
        data = request.get_json(force=True, silent=True) or {}
        export_id = (data.get("export_id") or data.get("batchId") or data.get("batch_id") or "").strip()
        verified = bool(data.get("verified"))
        if not verified:
            rejected = None
            if export_id:
                try:
                    reject_fn = getattr(audit_service, "reject_audit_export_pending", None)
                    if callable(reject_fn):
                        rejected = reject_fn(export_id)
                except Exception:
                    app.logger.exception("Failed rejecting audit export staging")
            try:
                _log_audit_export_failure(
                    cur,
                    None,
                    "Operator reported USB export unsuccessful | export_id={}".format(export_id or ""),
                )
            except Exception:
                app.logger.exception("Failed writing audit export failure row")
            return jsonify({"success": True, "verified": False, "scheduled": False, "retry": True, "rejected": bool(rejected)}), 200
        if not export_id:
            return jsonify({"success": False, "error": "Missing export_id"}), 400
        scheduled = audit_service.confirm_audit_export_verified(export_id)
        if not scheduled:
            # Fallback: treat as batch confirm if helper missing mapping
            scheduled_batch = audit_service.confirm_audit_export_batch(export_id)
            if not scheduled_batch:
                return jsonify({"success": False, "error": "Export session expired or invalid. Export again."}), 400
            scheduled = {
                "entry_ids": list(scheduled_batch.get("entryIds") or []),
                "purge_at_ms": int(scheduled_batch.get("confirmedAt") or 0),
            }
        n_entries = len(scheduled.get("entry_ids") or [])
        try:
            _audit_export_action(
                "Export completed",
                "Audit trail export successful | {} entries scheduled for removal after 24 hours".format(n_entries),
                cur,
                None,
                outcome="success",
            )
        except Exception:
            app.logger.exception("Failed writing audit export completed row")
        return jsonify({
            "success": True,
            "verified": True,
            "scheduled": True,
            "purge_at_ms": int(scheduled.get("purge_at_ms") or 0),
            "entries_scheduled": n_entries,
            "batchId": export_id,
            "export_id": export_id,
        }), 200
    except Exception as e:
        app.logger.exception("Error confirming audit export")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/reports/export/confirm", methods=["POST"])
def confirm_report_export():
    """Operator confirmed USB report export; starts 24h retention timer (LeakTest contract)."""
    try:
        cur = data_service.get_current_user()
        if not cur:
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        if not _session_has_internal("export-usb"):
            return jsonify({"success": False, "error": "Forbidden."}), 403
        data = request.get_json(force=True, silent=True) or {}
        export_id = (data.get("export_id") or data.get("batchId") or data.get("batch_id") or "").strip()
        verified = bool(data.get("verified"))
        if not verified:
            rejected = None
            if export_id:
                try:
                    reject_fn = getattr(data_service, "reject_report_export_pending", None)
                    if callable(reject_fn):
                        rejected = reject_fn(export_id)
                except Exception:
                    app.logger.exception("Failed rejecting report export staging")
            try:
                _log_reports_export_failure(
                    cur,
                    None,
                    "Operator reported USB export unsuccessful | export_id={}".format(export_id or ""),
                )
            except Exception:
                app.logger.exception("Failed writing report export failure row")
            return jsonify({"success": True, "verified": False, "scheduled": False, "retry": True, "rejected": bool(rejected)}), 200
        if not export_id:
            return jsonify({"success": False, "error": "Missing export_id"}), 400
        scheduled = data_service.confirm_report_export_verified(export_id)
        if not scheduled:
            scheduled_batch = data_service.confirm_report_export_batch(export_id)
            if not scheduled_batch:
                return jsonify({"success": False, "error": "Export session expired or invalid. Export again."}), 400
            scheduled = {"report_ids": list(scheduled_batch.get("reportIds") or [])}
        n_reports = len(scheduled.get("report_ids") or [])
        try:
            _audit_export_action(
                "Export completed",
                "Report export successful | {} report(s) scheduled for removal after 24 hours".format(n_reports),
                cur,
                None,
                outcome="success",
            )
        except Exception:
            app.logger.exception("Failed writing report export completed row")
        return jsonify({
            "success": True,
            "verified": True,
            "scheduled": True,
            "purge_at_ms": int(scheduled.get("purge_at_ms") or 0),
            "reports_scheduled": n_reports,
            "batchId": export_id,
            "export_id": export_id,
        }), 200
    except Exception as e:
        app.logger.exception("Error confirming report export")
        return jsonify({"success": False, "error": str(e)}), 500


# =================== CALCULATE ==========================


@app.route("/api/calculate/recipe-validate", methods=["POST"])
def validate_recipe_endpoint():
    try:
        gate = _require_any_session_internal(
            ["recipe-manage", "recipe-test", "quick-test"],
            "Forbidden. You do not have permission to manage recipes.",
        )
        if gate:
            return gate
        recipe_data = request.get_json(force=True, silent=True) or {}
        result = calculation_service.validate_recipe(recipe_data)
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("Error validating recipe")
        return jsonify({"error": str(e)}), 500


@app.route("/api/calculate/unit-convert", methods=["POST"])
def convert_unit_endpoint():
    try:
        gate = _require_any_session_internal(
            ["recipe-manage", "recipe-test", "quick-test", "calibration-menu"],
            "Forbidden.",
        )
        if gate:
            return gate
        data = request.get_json(force=True, silent=True) or {}
        value = float(data.get("value", 0))
        from_unit = data.get("from_unit", "Newton (N)")
        to_unit = data.get("to_unit", "Newton (N)")
        conversion_factor = data.get("conversion_factor")
        result = calculation_service.convert_unit(value, from_unit, to_unit, conversion_factor)
        return jsonify({"value": result, "unit": to_unit}), 200
    except Exception as e:
        app.logger.exception("Error converting unit")
        return jsonify({"error": str(e)}), 500


@app.route("/api/calculate/statistics", methods=["POST"])
def calculate_statistics_endpoint():
    try:
        gate = _require_any_session_internal(
            ["recipe-test", "quick-test", "reports-view"],
            "Forbidden.",
        )
        if gate:
            return gate
        data = request.get_json(force=True, silent=True) or {}
        data_points = data.get("data_points", [])
        result = calculation_service.calculate_statistics(data_points)
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("Error calculating statistics")
        return jsonify({"error": str(e)}), 500


@app.route("/api/calculate/tolerance-check", methods=["POST"])
def check_tolerance_endpoint():
    try:
        gate = _require_any_session_internal(
            ["recipe-test", "quick-test", "recipe-manage"],
            "Forbidden.",
        )
        if gate:
            return gate
        data = request.get_json(force=True, silent=True) or {}
        value = float(data.get("value", 0))
        nominal = float(data.get("nominal", 0))
        tolerance_config = data.get("tolerance_config", {})
        result = calculation_service.check_tolerance(value, nominal, tolerance_config)
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("Error checking tolerance")
        return jsonify({"error": str(e)}), 500


@app.route("/api/calculate/tolerance-check-t1t2", methods=["POST"])
def check_tolerance_t1t2_endpoint():
    try:
        gate = _require_any_session_internal(
            ["recipe-test", "quick-test", "recipe-manage"],
            "Forbidden.",
        )
        if gate:
            return gate
        data = request.get_json(force=True, silent=True) or {}
        value = float(data.get("value", 0))
        nominal = float(data.get("nominal", 0))
        tolerance_config = data.get("tolerance_config", {})
        result = calculation_service.check_tolerance_t1_t2(value, nominal, tolerance_config)
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("Error checking T1/T2 tolerance")
        return jsonify({"error": str(e)}), 500


# =================== REPORTS PREVIEW / EXPORT ==========================


@app.route("/api/recipes/export", methods=["POST"])
def export_recipes():
    """Export one or more recipes as 80-char A4 + thermal text files to external USB.

    Body:
      recipe_ids:   [int, ...]           (optional if recipe_data provided)
      recipe_data:  { ... }              (optional single recipe payload from preview)
      device_path:  "/dev/sdb1"          (optional; required if multiple pendrives)
      export_path:  "/abs/path"          (optional; override for dev)
    """
    mounted_now = None
    export_dir = None
    try:
        data = request.get_json(force=True, silent=True) or {}
        gate, export_verifier = _require_export_usb_and_verification_json()
        if gate is not None:
            return gate
        gate2 = _require_any_session_internal(
            ["recipe-list", "recipe-edit", "recipe-manage", "export-usb"],
            "Forbidden. You do not have permission to export recipes.",
        )
        if gate2 is not None:
            return gate2

        device_path = (data.get("device_path") or "").strip() or None
        requested_export_path = (data.get("export_path") or "").strip() or None
        export_dir, err, devices, mounted_now = _resolve_export_destination(device_path, requested_export_path)
        if err == "MULTIPLE_PENDRIVES":
            return jsonify({"success": False, "error": "Multiple pendrives detected. Choose one.", "devices": devices, "code": "MULTIPLE_PENDRIVES"}), 409
        if err:
            return jsonify({"success": False, "error": err, "devices": devices}), 400

        recipes = []
        raw_ids = data.get("recipe_ids") or []
        for rid in raw_ids:
            try:
                rid_i = int(rid)
            except (TypeError, ValueError):
                continue
            rec = data_service.get_recipe(rid_i)
            if rec:
                recipes.append(rec)
        single = data.get("recipe_data")
        if isinstance(single, dict) and (single.get("productName") or single.get("name") or single.get("parameters")):
            recipes.append(single)
        if not recipes:
            return jsonify({"success": False, "error": "No recipe data to export."}), 400

        export_dir.mkdir(parents=True, exist_ok=True)
        try:
            factory = report_service.enrich_factory_settings(data_service.get_factory_settings() or {})
        except Exception:
            factory = {}

        exported_files = []
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        for idx, recipe in enumerate(recipes):
            recipe = dict(recipe)
            if not recipe.get("factorySettings"):
                recipe["factorySettings"] = factory
            rid = recipe.get("id")
            safe_name = "".join(
                c if c.isalnum() or c in ("-", "_") else "_"
                for c in str(recipe.get("productName") or recipe.get("name") or "recipe")
            )[:40].strip("_") or "recipe"
            base = "recipe_{}_{}_{}".format(safe_name, rid if rid is not None else idx + 1, stamp)
            text_a4 = print_service._format_recipe_text(recipe, width=print_service.A4_TEXT_WIDTH)
            text_a4 = text_a4.rstrip() + "\r\n\x0c"
            text_th = print_service._format_recipe_text(recipe, width=print_service.THERMAL_WIDTH)
            path_a4 = export_dir / (base + "_a4.txt")
            path_th = export_dir / (base + "_thermal.txt")
            path_a4.write_text(text_a4, encoding="utf-8")
            path_th.write_text(text_th, encoding="utf-8")
            exported_files.append(str(path_a4))
            exported_files.append(str(path_th))

        cur = data_service.get_current_user()
        _audit_export_action(
            "Recipes exported",
            "Exported {} recipe file set(s) to USB".format(len(recipes)),
            cur,
            export_verifier,
        )
        power_off = bool(data.get("power_off") or False)
        unmount_detail = _finalize_usb_export(
            export_dir, mounted_now, export_path=requested_export_path, power_off=power_off
        )
        mounted_now = None

        return jsonify({
            "success": True,
            "count": len(recipes),
            "exported_files": exported_files,
            "export_directory": str(export_dir),
            "unmount_detail": unmount_detail,
            "device_path": device_path or (devices[0]["path"] if len(devices) == 1 else None),
        }), 200
    except Exception as e:
        if export_dir is not None or mounted_now:
            try:
                _finalize_usb_export(export_dir, mounted_now, export_path=None, power_off=False)
            except Exception:
                pass
        app.logger.exception("Error exporting recipes")
        return jsonify({"success": False, "error": _friendly_export_error(e)}), 500


@app.route("/api/reports/<int:report_id>/preview", methods=["GET"])
def get_report_preview(report_id):
    try:
        gate = _require_any_session_internal(
            [
                "reports-view",
                "quick-test",
                "recipe-test",
                "validation-test",
                "calibration-menu",
                "test-report-approve",
                "validation-report-approve",
                "calibration-report-approve",
            ],
            "Forbidden. You do not have permission to view reports.",
        )
        if gate:
            return gate
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"error": "Report not found"}), 404
        rtype = (report.get("type") or "").strip().lower() or "report"
        # Audit intentional opens only. Polls / silent refresh use silent=1 or omit audit=1.
        silent_flag = str(request.args.get("silent") or "0").strip().lower()
        silent = silent_flag in ("1", "true", "yes") or (
            str(request.headers.get("X-Audit-Silent") or "").strip() == "1"
        )
        audit_flag = str(request.args.get("audit") or "0").strip().lower()
        if (not silent) and audit_flag in ("1", "true", "yes"):
            _audit(
                None,
                None,
                "Report preview viewed",
                "Report id {} | type {}".format(report_id, rtype),
            )
        preview_data = report_service.get_report_preview_data(report)
        return jsonify({"preview": preview_data}), 200
    except Exception as e:
        app.logger.exception("Error getting report preview")
        return jsonify({"error": str(e)}), 500


@app.route("/api/usb/list", methods=["GET"])
def list_usb_pendrives():
    """List external pendrives suitable for export (excludes OS root + internal USB)."""
    try:
        gate = _require_session_internal("export-usb", "Forbidden. Export to USB is not permitted for this account.")
        if gate:
            return gate
        devices = usb_export.list_external_pendrives()
        return jsonify({"success": True, "devices": devices}), 200
    except Exception as e:
        app.logger.exception("Error listing USB devices")
        return jsonify({"success": False, "error": str(e), "devices": []}), 500


def _report_pdf_path(report_id):
    return REPORTS_DIR / "report_{}.pdf".format(int(report_id))


def _report_pdf_status_allowed(report: dict) -> bool:
    """PDF files are written only for approved or aborted test/validation reports."""
    if not report or not _report_requires_approval(report):
        return True
    st = str(report.get("reportApprovalStatus") or "").strip().lower()
    return st in ("approved", "aborted")


def _remove_report_pdf_file(report_id: int) -> None:
    try:
        path = _report_pdf_path(report_id)
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _generate_report_pdf_file(
    report_id: int, write_audit: bool = True, *, timestamp_kind: str = "printed"
) -> bool:
    """Render report PDF from A4 plain-text layout (same as dot-matrix print). Overwrites any existing file."""
    report = data_service.get_report(report_id)
    if not report:
        return False
    if not _report_pdf_status_allowed(report):
        _remove_report_pdf_file(report_id)
        return False
    try:
        # CFR 21: always use server A4 text formatter (====, ----, ****), never UI preview HTML.
        html = report_service.build_report_pdf_html(report, timestamp_kind=timestamp_kind)
        out_path = _report_pdf_path(report_id)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_generator.render_html_to_pdf(html, out_path)
        ok = out_path.exists() and out_path.stat().st_size > 0
        if ok and write_audit:
            _audit_report_pdf_generated(report_id, report)
        return ok
    except Exception:
        app.logger.exception("Report PDF generation failed for id %s", report_id)
        return False


def _friendly_export_error(exc_or_msg):
    """Translate any internal export failure into a single short user-facing message.

    The audit/reports export pipeline touches Chromium, udisks2, polkit, vfat/exFAT,
    and the kernel block layer. Their raw messages (dbus warnings, polkit codes,
    SCSI I/O errors, FAT short-name issues, ...) are useless to operators. Almost
    every recoverable failure on this hardware is resolved by re-formatting the
    pendrive cleanly, so we surface a single instruction when no better match exists.
    """
    text = (str(exc_or_msg) if exc_or_msg is not None else "").lower()
    if "no external pendrive" in text or "not detected" in text:
        return "No external pendrive detected. Please connect a USB pendrive and try again."
    if "multiple pendrives" in text:
        return "Multiple pendrives detected. Please disconnect extras and try again."
    if "could not mount" in text or "mount failed" in text or "not authorized" in text:
        return "Could not access the pendrive. Reconnect it and try again."
    if "no space left" in text or "disk full" in text:
        return "Pendrive is full. Free space or use a different pendrive."
    if "cannot approve your own export" in text or "own export" in text:
        return "You cannot approve your own export. Another user with export approval permission must verify."
    if "must be approved" in text or "before print or export" in text or "before export" in text:
        return "This report must be approved before export."
    if "no report ids" in text:
        return "No reports selected to export."
    if "unauthorized" in text:
        return "Unauthorized"
    if "forbidden" in text or "not permitted" in text:
        return "Forbidden. Export to USB is not permitted for this account."
    return "Failed to export. Please format the pendrive (FAT32 or exFAT) and try again."


@app.route("/api/reports/<int:report_id>/pdf", methods=["POST"])
def save_report_pdf(report_id):
    """Render report PDF from A4 plain-text layout (same as dot-matrix print).

    Body is optional (legacy ``html`` field is ignored).
    """
    try:
        gate = _require_any_session_internal(
            _report_view_or_approve_internal_keys(),
            "Forbidden. You do not have permission to view reports.",
        )
        if gate:
            return gate
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"success": False, "error": "Report not found"}), 404
        if not _report_pdf_status_allowed(report):
            return jsonify({
                "success": False,
                "error": "PDF is available only after the report is approved or marked aborted.",
            }), 403
        # Approve path already audits PDF generation; client silent save must not double-audit.
        already_exists = _report_pdf_path(report_id).exists()
        if not _generate_report_pdf_file(report_id, write_audit=not already_exists):
            return jsonify({"success": False, "error": "PDF generation failed"}), 500
        out_path = _report_pdf_path(report_id)
        return jsonify({"success": True, "path": str(out_path), "size_bytes": out_path.stat().st_size}), 200
    except Exception as e:
        app.logger.exception("Error rendering report PDF")
        return jsonify({"success": False, "error": str(e)}), 500


def _resolve_export_destination(device_path, requested_export_path):
    """Pick the destination directory on the external pendrive.

    Returns (pathlib.Path | None, error_str, devices_list, mounted_now_device_path | None).
    Always (re)ensures a writable mount — consecutive audit/report exports previously
    raced a prior unmount and failed vice-versa on the same stick.
    """
    if requested_export_path:
        # Caller forced a path (typically used by dev). No mount magic.
        return pathlib.Path(requested_export_path), None, [], None
    devices = usb_export.list_external_pendrives()
    if not devices:
        # Brief settle after previous export unmount / kernel rescan.
        time.sleep(0.4)
        devices = usb_export.list_external_pendrives()
    if not devices:
        return None, "No external pendrive detected. Please connect a USB pendrive and try again.", [], None
    if device_path:
        match = next((d for d in devices if d.get("path") == device_path), None)
        if not match:
            time.sleep(0.4)
            devices = usb_export.list_external_pendrives()
            match = next((d for d in devices if d.get("path") == device_path), None)
        if not match:
            return None, "Selected pendrive '{}' is no longer connected.".format(device_path), devices, None
        chosen = match
    elif len(devices) == 1:
        chosen = devices[0]
    else:
        return None, "MULTIPLE_PENDRIVES", devices, None
    mount_res = usb_export.ensure_pendrive_mounted(chosen["path"])
    if not mount_res.get("ok"):
        return None, "Could not mount {}: {}".format(chosen["path"], mount_res.get("error") or "unknown"), devices, None
    chosen["mountpoint"] = mount_res.get("mountpoint")
    mounted_now = None if mount_res.get("already_mounted") else chosen["path"]
    mountpoint = chosen.get("mountpoint")
    if not mountpoint:
        return None, "Pendrive {} reported no mountpoint.".format(chosen.get("path")), devices, mounted_now
    try:
        mp_path = pathlib.Path(mountpoint)
        if not mp_path.is_dir() or not os.access(str(mp_path), os.W_OK | os.X_OK):
            return None, "Pendrive mountpoint is not writable. Reconnect the USB and try again.", devices, mounted_now
    except OSError:
        return None, "Pendrive mountpoint is not writable. Reconnect the USB and try again.", devices, mounted_now
    subfolder_rel = usb_export.export_subfolder_name(EXPORT_SUBFOLDER)
    export_dir = pathlib.Path(mountpoint) / subfolder_rel
    return export_dir, None, devices, mounted_now


def _finalize_usb_export(export_dir, mounted_now, export_path=None, power_off=False):
    """Flush USB writes; unmount only when power_off is requested.

    Leaving the stick mounted (default) lets audit then report exports (and vice
    versa) reuse the same pendrive without remount races.
    """
    detail = {}
    try:
        detail = usb_export.sync_pendrive_writes(
            export_dir=str(export_dir) if export_dir else None,
            device_path=mounted_now,
        ) or {}
    except Exception as e:
        app.logger.warning("[EXPORT] sync_pendrive_writes failed: %s", e)
        detail = {"synced": False, "error": str(e)}
    if mounted_now and not export_path and power_off:
        try:
            um = usb_export.sync_and_unmount_pendrive(mounted_now, power_off=True)
            if isinstance(um, dict):
                detail.update(um)
        except Exception as e:
            app.logger.warning("[EXPORT] unmount after power_off failed: %s", e)
            detail["unmount_error"] = str(e)
    return detail


@app.route("/api/reports/export", methods=["POST"])
def export_reports():
    """Export selected reports (PDFs) to the connected external pendrive.

    Body:
      report_ids:        [int, ...]                       (required)
      pdf_html_by_id:    { "<id>": "<html>", ... }        (required; client preview HTML)
      device_path:       "/dev/sdb1"                      (optional; required if multiple pendrives)
      export_path:       "/abs/path"                      (optional; override mount detection for dev)

    PDFs are rendered from client-supplied preview HTML (TapDensity export architecture).

    Returns 409 with `devices` list when multiple pendrives are connected and none chosen.
    """
    mounted_now = None
    export_dir = None
    cur = None
    export_verifier = None
    report_ids = []
    try:
        data = request.get_json(force=True, silent=True) or {}
        raw_ids = data.get("report_ids", [])
        report_ids = []
        for rid in raw_ids:
            try:
                report_ids.append(int(rid))
            except (TypeError, ValueError):
                continue
        if not report_ids:
            cur = data_service.get_current_user()
            _log_reports_export_failure(cur, None, "No report IDs provided", report_ids=[])
            return jsonify({"success": False, "error": "No report IDs provided"}), 400
        gate, export_verifier = _require_export_usb_and_verification_json()
        cur = data_service.get_current_user()
        if gate is not None:
            err_msg = _audit_error_from_response(gate[0]) or "Export approval or permission denied"
            if "cannot approve your own export" not in err_msg.lower():
                _log_reports_export_failure(cur, export_verifier, err_msg, report_ids=report_ids)
            return gate
        batch_id = str(data.get("batch_id") or data.get("batchId") or "").strip()
        device_path = (data.get("device_path") or "").strip() or None
        requested_export_path = (data.get("export_path") or "").strip() or None

        pdf_html_by_id = data.get("pdf_html_by_id") or {}
        if isinstance(pdf_html_by_id, dict):
            pdf_html_by_id = {str(k): v for k, v in pdf_html_by_id.items()}
        else:
            pdf_html_by_id = {}
        for rid in report_ids:
            html = pdf_html_by_id.get(str(rid))
            if not html or not str(html).strip():
                err_msg = (
                    "Missing pdf_html_by_id for report {}. "
                    "Open preview from the app or ensure the UI sends HTML."
                ).format(rid)
                _log_reports_export_failure(cur, export_verifier, err_msg, report_ids=report_ids)
                return jsonify({"success": False, "error": err_msg}), 400

        for rid in report_ids:
            blocked = _check_report_approved_for_print_export(report_id=rid)
            if blocked is not None:
                _log_reports_export_failure(
                    cur,
                    export_verifier,
                    _audit_error_from_response(blocked[0]) or "Report must be approved before export",
                    report_ids=report_ids,
                )
                return blocked

        export_dir, err, devices, mounted_now = _resolve_export_destination(device_path, requested_export_path)
        if err == "MULTIPLE_PENDRIVES":
            _log_reports_export_failure(
                cur, export_verifier, "Multiple pendrives detected. Choose one.", report_ids=report_ids
            )
            return jsonify({"success": False, "error": "Multiple pendrives detected. Choose one.", "devices": devices, "code": "MULTIPLE_PENDRIVES"}), 409
        if err:
            _log_reports_export_failure(cur, export_verifier, err, report_ids=report_ids)
            return jsonify({"success": False, "error": _friendly_export_error(err), "devices": devices}), 400

        try:
            export_dir.mkdir(parents=True, exist_ok=True)
        except OSError as oe:
            _log_reports_export_failure(cur, export_verifier, oe, report_ids=report_ids)
            return jsonify({"success": False, "error": _friendly_export_error(oe)}), 500
        result = report_service.export_reports_to_usb(
            report_ids, str(export_dir), pdf_html_by_id=pdf_html_by_id
        )
        if not result.get("success"):
            _log_reports_export_failure(
                cur,
                export_verifier,
                result.get("error") or "Report export failed",
                report_ids=report_ids,
            )
            return jsonify({
                "success": False,
                "error": _friendly_export_error(result.get("error") or "export failed"),
                "failed": result.get("failed") or [],
            }), 400

        exported_files = result.get("exported_files") or []
        ok_count = len(exported_files)
        if ok_count == 0:
            _log_reports_export_failure(
                cur, export_verifier, "No reports were copied to the pendrive", report_ids=report_ids
            )
            return jsonify({
                "success": False,
                "error": _friendly_export_error("export failed"),
                "count": 0,
                "exported_files": [],
                "failed": report_ids,
            }), 400
        # Success audit deferred until /api/reports/export/confirm (USB verify).
        if not batch_id and exported_files:
            exporter = str((cur or {}).get("username") or (cur or {}).get("name") or "").strip()
            ap_u, _ap_n, _ap_r = _export_approved_by_from_verifier(export_verifier, cur=cur)
            batch = data_service.stage_report_export(
                [int(x) for x in report_ids if x is not None],
                exporter,
                ap_u or "",
            )
            batch_id = str(batch.get("id") or "")
        power_off = bool(data.get("power_off") or False)
        unmount_detail = _finalize_usb_export(
            export_dir, mounted_now, export_path=requested_export_path, power_off=power_off
        )
        mounted_now = None

        return jsonify({
            "success": True,
            "count": ok_count,
            "exported_files": exported_files,
            "failed": [],
            "export_directory": str(export_dir),
            "unmount_detail": unmount_detail,
            "device_path": device_path or (devices[0]["path"] if len(devices) == 1 else None),
            "batchId": batch_id or None,
            "export_id": batch_id or None,
        }), 200
    except Exception as e:
        if export_dir is not None or mounted_now:
            try:
                _finalize_usb_export(export_dir, mounted_now, export_path=None, power_off=False)
            except Exception:
                pass
        app.logger.exception("Error exporting reports")
        try:
            _log_reports_export_failure(
                cur or data_service.get_current_user(),
                export_verifier,
                e,
                report_ids=report_ids,
            )
        except Exception:
            pass
        return jsonify({"success": False, "error": _friendly_export_error(e)}), 500


@app.route("/api/reports/export/stream", methods=["POST"])
def export_reports_stream():
    """NDJSON progress stream for bulk report export.

    Emits one JSON object per line. Events:
      {event:"start", total:N}
      {event:"stage", stage:"detect-usb"|"mount"|"copying"|"unmount", percent:int}
      {event:"report", current:i, total:N, percent:int, id:<rid>, status:"generating"|"copied"|"failed"}
      {event:"done", ok:bool, count:int, failed:[...], export_directory:str, percent:100}
      {event:"error", message:str}

    Why streaming: lets the UI show a real progress bar with percentage as each
    report PDF is rendered + copied, instead of a static spinner.
    """
    data = request.get_json(force=True, silent=True) or {}
    batch_id = (data.get("batch_id") or data.get("batchId") or "").strip()
    raw_ids = data.get("report_ids", [])
    report_ids = []
    for rid in raw_ids:
        try:
            report_ids.append(int(rid))
        except (TypeError, ValueError):
            continue
    if not report_ids:
        _log_reports_export_failure(data_service.get_current_user(), None, "No report IDs provided", report_ids=[])
        return jsonify({"success": False, "error": "No report IDs provided"}), 400
    device_path = (data.get("device_path") or "").strip() or None
    requested_export_path = (data.get("export_path") or "").strip() or None
    power_off = bool(data.get("power_off") or False)

    gate, export_verifier = _require_export_usb_and_verification_json()
    cur = data_service.get_current_user()
    if gate is not None:
        err_msg = _audit_error_from_response(gate[0]) or "Export approval or permission denied"
        if "cannot approve your own export" not in err_msg.lower():
            _log_reports_export_failure(cur, export_verifier, err_msg, report_ids=report_ids)
        return gate
    for rid in report_ids:
        blocked = _check_report_approved_for_print_export(report_id=rid)
        if blocked is not None:
            _log_reports_export_failure(
                cur,
                export_verifier,
                _audit_error_from_response(blocked[0]) or "Report must be approved before export",
                report_ids=report_ids,
            )
            return blocked

    def _emit(obj):
        return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")

    def gen():
        nonlocal batch_id
        audit_logged = False

        def _audit_stream_failure(reason, extra=None):
            nonlocal audit_logged
            if audit_logged:
                return
            audit_logged = True
            _log_reports_export_failure(cur, export_verifier, reason, report_ids=report_ids, extra=extra)

        def _audit_stream_finish():
            nonlocal audit_logged
            if audit_logged:
                return
            audit_logged = True
            failed = result.get("failed") or []
            ok_count = int(result.get("count") or 0)
            if ok_count > 0 and not failed:
                # Success audit deferred until operator verifies USB via /confirm.
                return
            io_fail = bool(failed) and all(
                str((item or {}).get("reason") or "").strip().lower() in ("copy", "render", "pending")
                for item in failed
            )
            if ok_count == 0 and io_fail and any(
                str((item or {}).get("reason") or "").strip().lower() in ("copy", "render")
                for item in failed
            ):
                fail_detail = _friendly_export_error("export copy/render failed")
            else:
                fail_detail = "Exported {} of {} report(s) (stream)".format(ok_count, total)
                if failed:
                    fail_detail = "{} | failures: {}".format(fail_detail, failed)
            _log_reports_export_failure(
                cur, export_verifier, fail_detail, report_ids=report_ids, extra={"failed": failed}
            )

        total = len(report_ids)
        # Budget allocation (sums to 100):
        #   3% detect-usb, 7% mount, 80% per-report PDF + copy, 8% sync+unmount, 2% done
        gen_copy_budget = 80.0
        per_report_pct = (gen_copy_budget / total) if total else 0.0
        accumulated = 10.0  # after detect + mount stages
        mounted_now = None
        result = {
            "ok": False,
            "count": 0,
            "exported_files": [],
            "exported_report_ids": [],
            "failed": [],
            "export_directory": None,
            "device_path": None,
        }
        try:
            yield _emit({"event": "start", "total": total, "percent": 0})

            yield _emit({"event": "stage", "stage": "detect-usb", "percent": 3,
                         "message": "Detecting external pendrive..."})

            export_dir, err, devices, mounted_now = _resolve_export_destination(device_path, requested_export_path)
            if err == "MULTIPLE_PENDRIVES":
                _audit_stream_failure("Multiple pendrives detected. Choose one.")
                yield _emit({"event": "error", "code": "MULTIPLE_PENDRIVES",
                             "message": "Multiple pendrives detected. Choose one.",
                             "devices": devices})
                return
            if err:
                _audit_stream_failure(_friendly_export_error(err))
                yield _emit({"event": "error", "message": _friendly_export_error(err), "devices": devices})
                return
            result["export_directory"] = str(export_dir)
            result["device_path"] = device_path or (devices[0]["path"] if devices and len(devices) == 1 else None)

            yield _emit({"event": "stage", "stage": "mount", "percent": 10,
                         "message": "Mounted pendrive. Preparing files..."})

            try:
                export_dir.mkdir(parents=True, exist_ok=True)
            except OSError as oe:
                _audit_stream_failure(_friendly_export_error(oe))
                yield _emit({"event": "error", "message": _friendly_export_error(oe)})
                return

            for i, rid in enumerate(report_ids, start=1):
                this_progress_at = accumulated + per_report_pct * (i - 1)
                next_progress_at = accumulated + per_report_pct * i
                report = data_service.get_report(rid) or {}
                if _report_requires_approval(report):
                    st = str(report.get("reportApprovalStatus") or "").strip().lower()
                    if st == "pending":
                        result["failed"].append({"id": rid, "reason": "pending"})
                        yield _emit({"event": "report", "current": i, "total": total,
                                     "percent": int(next_progress_at), "id": rid,
                                     "status": "failed"})
                        continue
                # 1) Regenerate PDF from A4 plain-text layout (same as dot-matrix print).
                pdf_src = _report_pdf_path(rid)
                yield _emit({"event": "report", "current": i, "total": total,
                             "percent": int(this_progress_at + per_report_pct * 0.3), "id": rid,
                             "status": "generating",
                             "message": "Generating PDF for report {} of {}...".format(i, total)})
                if not _generate_report_pdf_file(rid, write_audit=False, timestamp_kind="export"):
                    result["failed"].append({"id": rid, "reason": "render"})
                    yield _emit({"event": "report", "current": i, "total": total,
                                 "percent": int(next_progress_at), "id": rid,
                                 "status": "failed"})
                    continue

                # 2) Copy to pendrive destination (short FAT-safe name + verified copy).
                recipe = report.get("recipe") if isinstance(report.get("recipe"), dict) else {}
                product = recipe.get("productName") or report.get("name") or "report"
                dest = export_dir / _usb_export_pdf_basename(product, rid, report.get("createdAt"))
                yield _emit({"event": "report", "current": i, "total": total,
                             "percent": int(this_progress_at + per_report_pct * 0.7), "id": rid,
                             "status": "copying",
                             "message": "Writing report {} of {} to pendrive...".format(i, total)})
                try:
                    pdf_generator._copy_to_destination(pdf_src, dest)
                    result["exported_files"].append(str(dest))
                    result["exported_report_ids"].append(int(rid))
                    result["count"] += 1
                    yield _emit({"event": "report", "current": i, "total": total,
                                 "percent": int(next_progress_at), "id": rid,
                                 "status": "copied", "file": str(dest)})
                except Exception as e:
                    app.logger.warning("[EXPORT-STREAM] Copy failed for %s: %s", rid, e)
                    result["failed"].append({"id": rid, "reason": "copy", "error": str(e)[:200]})
                    yield _emit({"event": "report", "current": i, "total": total,
                                 "percent": int(next_progress_at), "id": rid,
                                 "status": "failed"})

            yield _emit({"event": "stage", "stage": "unmount", "percent": 95,
                         "message": "Syncing pendrive..."})
            unmount_detail = _finalize_usb_export(
                result.get("export_directory"),
                mounted_now,
                export_path=requested_export_path,
                power_off=power_off,
            )
            mounted_now = None

            result["ok"] = (len(result["failed"]) == 0 and result["count"] > 0)
            if result["ok"] and not batch_id:
                exporter = str((cur or {}).get("username") or (cur or {}).get("name") or "").strip()
                ap_u, _ap_n, _ap_r = _export_approved_by_from_verifier(export_verifier, cur=cur)
                try:
                    batch = data_service.stage_report_export(
                        result["exported_report_ids"] or report_ids, exporter, ap_u or ""
                    )
                    batch_id = str(batch.get("id") or "")
                except Exception:
                    app.logger.exception("Failed staging report export after stream")
            _audit_stream_finish()
            yield _emit({
                "event": "done",
                "percent": 100,
                "ok": result["ok"],
                "count": result["count"],
                "failed": result["failed"],
                "exported_files": result["exported_files"],
                "export_directory": result["export_directory"],
                "device_path": result["device_path"],
                "unmount_detail": unmount_detail,
                "batchId": batch_id or None,
                "export_id": batch_id or None,
            })
        except Exception as e:
            app.logger.exception("[EXPORT-STREAM] Unexpected failure")
            _audit_stream_failure(_friendly_export_error(e))
            try:
                yield _emit({"event": "error", "message": _friendly_export_error(e)})
            except Exception:
                pass
        finally:
            # Flush writes on early exit; keep mounted for the next export attempt.
            if mounted_now or result.get("export_directory"):
                try:
                    _finalize_usb_export(
                        result.get("export_directory"),
                        mounted_now,
                        export_path=requested_export_path,
                        power_off=False,
                    )
                except Exception:
                    pass

    return Response(stream_with_context(gen()), mimetype="application/x-ndjson")



def _load_report_data_for_print(report_id, report_data_fallback=None):
    """Load full saved report (including testData) for printing."""
    if report_id is not None:
        stored = data_service.get_report(int(report_id))
        if stored:
            return report_service.enrich_report_context(dict(stored))
    if report_data_fallback:
        rd = dict(report_data_fallback)
        if not rd.get("factorySettings"):
            try:
                rd["factorySettings"] = report_service.enrich_factory_settings(
                    data_service.get_factory_settings() or {}
                )
            except Exception:
                pass
        return report_service.enrich_report_context(rd)
    return None

# =================== PRINT ==========================


@app.route("/api/print/a4", methods=["POST"])
def print_a4():
    try:
        data = request.get_json(force=True, silent=True) or {}
        if data.get("type") == "recipe" and data.get("recipe_data"):
            gate = _require_any_session_internal(
                ["recipe-list", "recipe-edit", "reports-view"],
                "Forbidden. You do not have permission to print recipes.",
            )
            if gate:
                return gate
        else:
            gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to print reports.")
            if gate:
                return gate
        if data.get("type") == "recipe" and data.get("recipe_data"):
            recipe_data = dict(data["recipe_data"])
            if not recipe_data.get("factorySettings"):
                try:
                    recipe_data["factorySettings"] = report_service.enrich_factory_settings(
                        data_service.get_factory_settings() or {}
                    )
                except Exception:
                    pass
            result = print_service.print_recipe_a4(recipe_data)
            rname = recipe_data.get("productName") or recipe_data.get("name") or ""
            _audit(None, None, "Print A4", "recipe | {}".format(rname or "—"))
            return jsonify(result), 200
        report_data = data.get("report_data", {}) or {}
        report_id = report_data.get("id")
        if report_id is not None:
            blocked = _check_report_approved_for_print_export(report_id=report_id)
            if blocked is not None:
                return blocked
            loaded = _load_report_data_for_print(report_id, report_data)
            if loaded:
                report_data = loaded
                try:
                    print_service.save_report_text_files(report_data, int(report_id), REPORTS_DIR)
                except Exception:
                    pass
                result = print_service.print_a4_report(report_data)
                if result.get("success"):
                    _audit(None, None, "Print A4", "Report id {}".format(report_id))
                return jsonify(result), 200 if result.get("success") else 500
        blocked = _check_report_approved_for_print_export(report_data=report_data)
        if blocked is not None:
            return blocked
        if not report_data.get("factorySettings"):
            try:
                report_data = dict(report_data)
                report_data["factorySettings"] = report_service.enrich_factory_settings(
                    data_service.get_factory_settings() or {}
                )
            except Exception:
                pass
        report_data = report_service.enrich_report_context(dict(report_data))
        result = print_service.print_a4_report(report_data)
        rid = report_data.get("id")
        _audit(
            None,
            None,
            "Print A4",
            "Report id {}".format(rid if rid is not None else "—"),
        )
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("Error printing A4")
        return jsonify({"error": str(e)}), 500


@app.route("/api/print/thermal", methods=["POST"])
def print_thermal():
    try:
        data = request.get_json(force=True, silent=True) or {}
        if data.get("type") == "recipe" and data.get("recipe_data"):
            gate = _require_any_session_internal(
                ["recipe-list", "recipe-edit", "reports-view"],
                "Forbidden. You do not have permission to print recipes.",
            )
            if gate:
                return gate
        else:
            gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to print reports.")
            if gate:
                return gate
        if data.get("type") == "recipe" and data.get("recipe_data"):
            recipe_data = dict(data["recipe_data"])
            if not recipe_data.get("factorySettings"):
                try:
                    recipe_data["factorySettings"] = report_service.enrich_factory_settings(
                        data_service.get_factory_settings() or {}
                    )
                except Exception:
                    pass
            result = print_service.print_recipe_thermal(recipe_data)
            rname = recipe_data.get("productName") or recipe_data.get("name") or ""
            _audit(None, None, "Print thermal", "recipe | {}".format(rname or "—"))
            return jsonify(result), 200
        report_data = data.get("report_data", {}) or {}
        report_id = report_data.get("id")
        if report_id is not None:
            blocked = _check_report_approved_for_print_export(report_id=report_id)
            if blocked is not None:
                return blocked
            loaded = _load_report_data_for_print(report_id, report_data)
            if loaded:
                report_data = loaded
                try:
                    print_service.save_report_text_files(report_data, int(report_id), REPORTS_DIR)
                except Exception:
                    pass
                result = print_service.print_thermal_report(report_data)
                if result.get("success"):
                    _audit(None, None, "Print thermal", "Report id {}".format(report_id))
                return jsonify(result), 200 if result.get("success") else 500
        blocked = _check_report_approved_for_print_export(report_data=report_data)
        if blocked is not None:
            return blocked
        if not report_data.get("factorySettings"):
            try:
                report_data = dict(report_data)
                report_data["factorySettings"] = report_service.enrich_factory_settings(
                    data_service.get_factory_settings() or {}
                )
            except Exception:
                pass
        report_data = report_service.enrich_report_context(dict(report_data))
        result = print_service.print_thermal_report(report_data)
        rid = report_data.get("id")
        _audit(
            None,
            None,
            "Print thermal",
            "Report id {}".format(rid if rid is not None else "—"),
        )
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("Error printing thermal")
        return jsonify({"error": str(e)}), 500


@app.route("/api/print/status", methods=["GET"])
def print_status():
    try:
        printer_type = request.args.get("type", "a4")
        status = print_service.check_printer_status(printer_type)
        return jsonify(status), 200
    except Exception as e:
        app.logger.exception("Error checking printer status")
        return jsonify({"error": str(e)}), 500


# =================== HARDWARE ==========================


def _hw_gate():
    return _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu"],
        "Forbidden. You do not have permission to use hardware controls.",
    )


@app.route("/api/hardware/stream", methods=["GET"])
def hardware_stream():
    gate = _hw_gate()
    if gate:
        return gate
    return hardware_service.start_sse_stream()


@app.route("/api/hardware/command", methods=["POST"])
def hardware_command():
    gate = _hw_gate()
    if gate:
        return gate
    data = request.get_json(force=True, silent=True) or {}
    cmd = data.get("command", "")
    if not cmd:
        return jsonify({"error": "No command provided"}), 400
    result = hardware_service.send_command(cmd)
    return jsonify(result)


@app.route("/api/hardware/status", methods=["GET"])
def hardware_status():
    gate = _hw_gate()
    if gate:
        return gate
    result = hardware_service.send_command("S,PING*")
    return jsonify(result)


@app.route("/api/hardware/calibrate/tare", methods=["POST"])
def calibrate_tare():
    gate = _require_session_internal("calibration-menu", "Forbidden. You do not have permission to calibrate.")
    if gate:
        return gate
    result = hardware_service.send_command("C,TARE*")
    return jsonify(result)


@app.route("/api/hardware/calibrate/load", methods=["POST"])
def calibrate_load():
    gate = _require_session_internal("calibration-menu", "Forbidden. You do not have permission to calibrate.")
    if gate:
        return gate
    result = hardware_service.send_command("C,LOAD*")
    return jsonify(result)


@app.route("/api/hardware/calibrate/distance/zero", methods=["POST"])
def calibrate_distance_zero():
    gate = _require_session_internal("calibration-menu", "Forbidden. You do not have permission to calibrate.")
    if gate:
        return gate
    result = hardware_service.send_command("C,DZ*", timeout=None)
    if not result.get("ok"):
        return jsonify(result)
    resp = (result.get("response") or "").upper()
    if "DZ,ERR" in resp:
        return jsonify({"ok": False, "error": "Distance zero failed", "response": result.get("response")})
    wait_result = hardware_service.wait_for_line_containing("T,HOME,OK", timeout=60.0)
    if not wait_result.get("ok"):
        return jsonify(wait_result)
    return jsonify({"ok": True})


@app.route("/api/hardware/calibrate/distance/span", methods=["POST"])
def calibrate_distance_span():
    gate = _require_session_internal("calibration-menu", "Forbidden. You do not have permission to calibrate.")
    if gate:
        return gate
    result = hardware_service.send_command("C,DS*", timeout=None)
    if result.get("ok"):
        resp = (result.get("response") or "").upper()
        if "DS,ERR" in resp:
            return jsonify({"ok": False, "error": "Distance span failed", "response": result.get("response")})
    return jsonify(result)


@app.route("/api/hardware/test/dimension", methods=["POST"])
def test_dimension():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test"],
        "Forbidden. You do not have permission to run hardware tests.",
    )
    if gate:
        return gate
    data = request.get_json(force=True, silent=True) or {}
    no_timeout = data.get("noTimeout", False)
    result = hardware_service.send_command(
        "T,DIM*", timeout=None if no_timeout else hardware_service.TEST_COMMAND_TIMEOUT
    )
    if not result.get("ok"):
        return jsonify(result), 503
    _mark_checkpoint_esp_command("T,DIM")
    return jsonify(result)


@app.route("/api/hardware/test/hardness", methods=["POST"])
def test_hardness():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test"],
        "Forbidden. You do not have permission to run hardware tests.",
    )
    if gate:
        return gate
    result = hardware_service.send_command(
        "T,HARD*", timeout=hardware_service.TEST_COMMAND_TIMEOUT
    )
    if not result.get("ok"):
        return jsonify(result), 503
    _mark_checkpoint_esp_command("T,HARD")
    return jsonify(result)


@app.route("/api/hardware/test/home", methods=["POST"])
def test_home():
    # Any logged-in profile may home the axis (used on login + abort). Do not require test/cal cards.
    err = _require_auth()
    if err:
        return err
    result = hardware_service.send_command("T,HOME*")
    return jsonify(result)


@app.route("/api/hardware/test/backoff", methods=["POST"])
def test_backoff():
    gate = _hw_gate()
    if gate:
        return gate
    data = request.get_json(force=True, silent=True) or {}
    mm = data.get("mm", 0.0)
    add_mm = data.get("addMm", 2)
    no_timeout = data.get("noTimeout", False)
    try:
        mm = float(mm) + float(add_mm)
    except (ValueError, TypeError):
        mm = 2.0
    cmd = "T,BO,{}*".format(mm)
    result = hardware_service.send_command(cmd, timeout=None if no_timeout else hardware_service.COMMAND_TIMEOUT)
    if result.get("ok"):
        # Only stamps when a START checkpoint is already active (prep BO before START is ignored).
        _mark_checkpoint_esp_command("T,BO")
    return jsonify(result)


@app.route("/api/hardware/validation/load/start", methods=["POST"])
def validation_load_start():
    gate = _require_session_internal("validation-test", "Forbidden. You do not have permission to run validation.")
    if gate:
        return gate
    result = hardware_service.send_command("V,L,1*")
    return jsonify(result)


@app.route("/api/hardware/validation/load/stop", methods=["POST"])
def validation_load_stop():
    gate = _require_session_internal("validation-test", "Forbidden. You do not have permission to run validation.")
    if gate:
        return gate
    result = hardware_service.send_command("V,L,0*")
    return jsonify(result)


@app.route("/api/scale/status", methods=["GET"])
def scale_status():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "calibration-menu"],
        "Forbidden.",
    )
    if gate:
        return gate
    try:
        return jsonify(scale_service.get_status()), 200
    except Exception as e:
        app.logger.exception("scale status")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/scale/read", methods=["POST"])
def scale_read():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "calibration-menu"],
        "Forbidden.",
    )
    if gate:
        return gate
    try:
        data = request.get_json(force=True, silent=True) or {}
        timeout = float(data.get("timeout", 3.0))
        result = scale_service.read_weight_blocking(timeout=timeout)
        return jsonify(result), (200 if result.get("ok") else 504)
    except Exception as e:
        app.logger.exception("scale read")
        return jsonify({"ok": False, "error": str(e)}), 500


# =================== BIOMETRIC ==========================
# =================== BIOMETRIC ==========================


@app.route("/api/biometric/status", methods=["GET"])
def biometric_status():
    try:
        if not _is_biometric_enabled():
            return jsonify({"ok": False, "error": "Biometric disabled by factory settings"}), 403
        result = biometric_service.status()
        return jsonify(result), 200 if result.get("ok") else 500
    except Exception as e:
        app.logger.exception("Error checking biometric status")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/biometric/enroll", methods=["POST"])
def biometric_enroll():
    try:
        if not _is_biometric_enabled():
            return jsonify({"ok": False, "error": "Biometric enrollment is disabled by Factory Settings."}), 403
        payload = request.get_json(force=True, silent=True) or {}
        username = str(payload.get("username") or "").strip()
        if not username:
            return jsonify({"ok": False, "error": "username is required"}), 400
        member = data_service.get_member_by_username(username)
        if not member:
            _audit_event(action="Biometric enroll", outcome="failed", entity_type="member", entity_name=username, details="Member not found for provided username", target_user=username)
            return jsonify({"ok": False, "error": "Member not found for the provided username"}), 404
        before_member = dict(member)
        status = str(member.get("status") or "active").strip().lower()
        enable_pending = bool(isinstance(payload, dict) and (payload.get("enablePending") or payload.get("allowDisabled") or payload.get("enableFlow")))
        if status != "active" and not (enable_pending and status == "disabled"):
            _audit_event(action="Biometric enroll", outcome="denied", entity_type="member", entity_id=member.get("id"), entity_name=username, details="Member account is not active", target_user=username, before=before_member)
            return jsonify({"ok": False, "error": "Member account is not active"}), 403
        template_id = data_service.resolve_enroll_template_id(member, payload.get("templateId"))
        timeout_sec = float(payload.get("captureTimeoutSec") or BIOMETRIC_ENROLL_TIMEOUT_SEC)
        enrolled = biometric_service.enroll(template_id, capture_timeout_sec=timeout_sec) or {}
        if not enrolled.get("ok"):
            _audit_event(action="Biometric enroll", outcome="failed", entity_type="member", entity_id=member.get("id"), entity_name=username, details=enrolled.get("error") or "Unknown error", target_user=username, before=before_member, extra={"templateId": template_id})
            return jsonify(enrolled), 400
        previous_owner = data_service.get_member_by_fingerprint_template(template_id)
        if previous_owner and previous_owner.get("id") != member.get("id"):
            previous_owner["fingerprintTemplateId"] = None
            previous_owner["biometricEnrollmentStatus"] = "not_enrolled"
            previous_owner["biometricEnrolledAt"] = None
            data_service.save_member(previous_owner)
        member["fingerprintTemplateId"] = template_id
        member["biometricEnrollmentStatus"] = "enrolled"
        member["biometricEnrolledAt"] = int(time.time())
        member["biometricEnabled"] = True
        data_service.save_member(member)
        _audit_event(
            action="Biometric enroll",
            outcome="success",
            entity_type="member",
            entity_id=member.get("id"),
            entity_name=username,
            details="Fingerprint enrolled and linked",
            target_user=username,
            before=before_member,
            after=member,
            extra={"templateId": template_id},
        )
        return jsonify({"ok": True, "templateId": template_id, "linked": True, "memberId": member.get("id")}), 200
    except Exception as e:
        app.logger.exception("Error during biometric enrollment")
        return jsonify({"ok": False, "error": str(e)}), 500




def _clear_enroll_session(username):
    key = str(username or "").strip().lower()
    if not key:
        return
    with _enroll_sessions_lock:
        _enroll_sessions.pop(key, None)


def _get_enroll_session(username):
    key = str(username or "").strip().lower()
    with _enroll_sessions_lock:
        return dict(_enroll_sessions.get(key) or {})


def _set_enroll_session(username, data):
    key = str(username or "").strip().lower()
    with _enroll_sessions_lock:
        _enroll_sessions[key] = dict(data or {})


@app.route("/api/biometric/enroll/capture", methods=["POST"])
def biometric_enroll_capture():
    """Step 1 or 2 of fingerprint enrollment (two scans of the same finger)."""
    try:
        if not _is_biometric_enabled():
            return jsonify({"ok": False, "error": "Biometric enrollment is disabled by Factory Settings."}), 403
        payload = request.get_json(force=True, silent=True) or {}
        username = str(payload.get("username") or "").strip()
        if not username:
            return jsonify({"ok": False, "error": "username is required"}), 400
        try:
            step = int(payload.get("step") or 0)
        except (TypeError, ValueError):
            step = 0
        if step not in (1, 2):
            return jsonify({"ok": False, "error": "step must be 1 or 2"}), 400
        member = data_service.get_member_by_username(username)
        # New-member draft enroll must not attach a fingerprint to an existing username.
        if bool(payload.get("draftEnroll")) and member:
            return jsonify({"ok": False, "error": "Username already exists"}), 409
        draft_enroll = bool(payload.get("draftEnroll")) and not member
        if not member and not draft_enroll:
            return jsonify({"ok": False, "error": "Member not found for the provided username"}), 404
        if member:
            status = str(member.get("status") or "active").strip().lower()
            enable_pending = bool(isinstance(payload, dict) and (payload.get("enablePending") or payload.get("allowDisabled") or payload.get("enableFlow")))
            if status != "active" and not (enable_pending and status == "disabled"):
                return jsonify({"ok": False, "error": "Member account is not active"}), 403
            before_member = dict(member)
        else:
            before_member = {}
        timeout_sec = float(payload.get("captureTimeoutSec") or BIOMETRIC_ENROLL_TIMEOUT_SEC)

        if step == 1:
            try:
                if member:
                    template_id = data_service.resolve_enroll_template_id(member, payload.get("templateId"))
                else:
                    template_id = data_service.get_next_fingerprint_template_id()
            except ValueError as ve:
                return jsonify({"ok": False, "error": str(ve)}), 400
            captured = biometric_service.capture_enroll_finger(0x01, timeout_sec=timeout_sec) or {}
            if not captured.get("ok"):
                _clear_enroll_session(username)
                return jsonify(captured), 400
            _set_enroll_session(username, {"templateId": template_id, "step1Done": True, "startedAt": int(time.time())})
            return jsonify({
                "ok": True,
                "step": 1,
                "nextStep": 2,
                "templateId": template_id,
                "message": "First scan complete. Remove your finger from the scanner.",
                "nextMessage": "Place the same finger on the scanner again for the second scan.",
            }), 200

        session = _get_enroll_session(username)
        if not session.get("step1Done"):
            return jsonify({"ok": False, "error": "Complete capture step 1 before step 2."}), 400
        template_id = int(session.get("templateId") or 0)
        if template_id <= 0:
            _clear_enroll_session(username)
            return jsonify({"ok": False, "error": "Enrollment session expired. Start again."}), 400

        captured = biometric_service.capture_enroll_finger(0x02, timeout_sec=timeout_sec) or {}
        if not captured.get("ok"):
            _clear_enroll_session(username)
            return jsonify(captured if captured else {"ok": False, "error": "Fingerprint capture failed"}), 400

        finalized = biometric_service.finalize_enroll(template_id) or {}
        _clear_enroll_session(username)
        if not finalized.get("ok"):
            app.logger.warning(
                "[BIOMETRIC] enroll finalize failed user=%s draft=%s code=%s err=%s",
                username,
                bool(draft_enroll or not member),
                finalized.get("code"),
                finalized.get("error"),
            )
            if member:
                _audit_event(
                    action="Biometric enroll",
                    outcome="failed",
                    entity_type="member",
                    entity_id=member.get("id"),
                    entity_name=username,
                    details=finalized.get("error") or "Unknown error",
                    target_user=username,
                    before=before_member,
                    extra={"templateId": template_id, "code": finalized.get("code")},
                )
            return jsonify(finalized if finalized else {"ok": False, "error": "Fingerprint enrollment failed"}), 400

        if draft_enroll or not member:
            _set_enroll_session(username, {
                "templateId": template_id,
                "pendingLink": True,
                "draftEnroll": True,
                "finishedAt": int(time.time()),
            })
            return jsonify({
                "ok": True,
                "step": 2,
                "templateId": template_id,
                "linked": False,
                "pendingLink": True,
                "message": "Fingerprint captured. Complete profile save to link it.",
            }), 200

        previous_owner = data_service.get_member_by_fingerprint_template(template_id)
        if previous_owner and previous_owner.get("id") != member.get("id"):
            previous_owner["fingerprintTemplateId"] = None
            previous_owner["biometricEnrollmentStatus"] = "not_enrolled"
            previous_owner["biometricEnrolledAt"] = None
            data_service.save_member(previous_owner)
        member["fingerprintTemplateId"] = template_id
        member["biometricEnrollmentStatus"] = "enrolled"
        member["biometricEnrolledAt"] = int(time.time())
        member["biometricEnabled"] = True
        data_service.save_member(member)
        _audit_event(
            action="Biometric enroll",
            outcome="success",
            entity_type="member",
            entity_id=member.get("id"),
            entity_name=username,
            details="Fingerprint enrolled and linked (2 captures)",
            target_user=username,
            before=before_member,
            after=member,
            extra={"templateId": template_id},
        )
        return jsonify({
            "ok": True,
            "step": 2,
            "templateId": template_id,
            "linked": True,
            "memberId": member.get("id"),
            "message": "Fingerprint registered successfully.",
        }), 200
    except Exception as e:
        app.logger.exception("Error during biometric enroll capture")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/biometric/enroll/cancel", methods=["POST"])
def biometric_enroll_cancel():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        username = str(payload.get("username") or "").strip()
        if username:
            session = _get_enroll_session(username)
            tid = session.get("templateId")
            if session.get("pendingLink") or session.get("draftEnroll"):
                try:
                    if tid is not None:
                        biometric_service.delete_template(int(tid))
                except Exception:
                    pass
            _clear_enroll_session(username)
        try:
            if hasattr(biometric_service, "request_cancel"):
                biometric_service.request_cancel()
        except Exception:
            pass
        try:
            if hasattr(biometric_service, "cancel_and_idle"):
                biometric_service.cancel_and_idle()
        except Exception:
            pass
        return jsonify({"ok": True, "cancelled": True}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/biometric/delete", methods=["POST"])
def biometric_delete():
    try:
        payload = request.get_json(force=True, silent=True) or {}
        template_id = payload.get("templateId")
        if template_id is None:
            return jsonify({"ok": False, "error": "templateId is required"}), 400
        result = biometric_service.delete_template(template_id)
        if result.get("ok"):
            _audit_event(action="Biometric template delete", outcome="success", entity_type="biometric_template", entity_id=template_id, entity_name="template {}".format(template_id), details="Template deleted from sensor", extra={"templateId": int(template_id)})
            return jsonify({"ok": True, "templateId": int(template_id)}), 200
        _audit_event(action="Biometric template delete", outcome="failed", entity_type="biometric_template", entity_id=template_id, entity_name="template {}".format(template_id), details=result.get("error") or "Delete failed", extra={"templateId": int(template_id)})
        return jsonify(result), 400
    except Exception as e:
        app.logger.exception("Error deleting biometric template")
        return jsonify({"ok": False, "error": str(e)}), 500


# =================== DATETIME / RTC ==========================


def _get_stored_datetime():
    """Return local wall time from the DS1307 (hwclock on /dev/rtc0), not NTP/network."""
    return rtc_service.get_device_wall_datetime_payload()


@app.route("/api/get_datetime", methods=["GET"])
def get_datetime():
    return jsonify(_get_stored_datetime())


@app.route("/api/system/network-addresses", methods=["GET"])
def get_network_addresses():
    denied = _require_auth()
    if denied:
        return denied
    try:
        payload = network_service.list_non_tailscale_addresses()
        return jsonify(payload), 200
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "wlan": None, "lan": None}), 500


def _set_datetime_common():
    denied = _require_edit_datetime()
    if denied:
        return denied
    data = request.get_json(force=True, silent=True) or {}
    dt_str = data.get("datetime", "")
    if not dt_str:
        return jsonify({"ok": False, "error": "datetime required"}), 400
    prev_payload = _get_stored_datetime()
    prev_raw = (prev_payload.get("datetime") or "").strip()
    try:
        clean = dt_str.strip().replace("Z", "")
        if "+" in clean:
            clean = clean.split("+", 1)[0]
        if clean.count("-") > 2:
            clean = clean.rsplit("-", 1)[0]
        dt_obj = datetime.fromisoformat(clean)
        if getattr(dt_obj, "tzinfo", None) is not None:
            dt_obj = dt_obj.replace(tzinfo=None)
    except Exception:
        return jsonify({"ok": False, "error": "invalid datetime"}), 400
    rtc_ok, rtc_err = rtc_service.apply_user_wall_time(dt_obj)
    if not rtc_ok:
        return jsonify({"ok": False, "error": rtc_err or "Failed to set RTC time"}), 500
    try:
        STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        with open(DATETIME_STORAGE, "w", encoding="utf-8") as f:
            json.dump({"datetime": dt_obj.strftime("%Y-%m-%dT%H:%M:%S"), "last_tick": time.time()}, f)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    applied = rtc_service.get_device_wall_datetime_payload()
    new_raw = (applied.get("datetime") or dt_obj.strftime("%Y-%m-%dT%H:%M:%S")).strip()
    _audit(
        None,
        None,
        "System date change",
        "Changed from {} to {}".format(
            _format_wall_datetime_for_audit(prev_raw),
            _format_wall_datetime_for_audit(new_raw),
        ),
    )
    return jsonify({
        "ok": True,
        "datetime": applied.get("datetime") or dt_obj.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": applied.get("source", "rtc"),
    })


@app.route("/api/set_datetime", methods=["POST"])
def set_datetime():
    # Backward-compatible route used by older frontend builds.
    return _set_datetime_common()


@app.route("/api/set_device_datetime", methods=["POST"])
def set_device_datetime():
    # Reference-project route used by updated frontend flow.
    return _set_datetime_common()


@app.route("/api/rtc/date", methods=["GET"])
def get_rtc_date():
    result = rtc_service.get_rtc_date()
    return jsonify(result), 200


@app.route("/api/rtc/date", methods=["POST"])
def set_rtc_date_route():
    denied = _require_edit_datetime()
    if denied:
        return denied
    data = request.get_json(force=True, silent=True) or {}
    dt_str = data.get("datetime", "")
    if not dt_str:
        return jsonify({"success": False, "error": "datetime required"}), 400
    try:
        from datetime import datetime
        # Naive local IST wall time only (strip Z/+offset so UTC is never treated as local).
        clean = dt_str.strip().replace("Z", "")
        if "+" in clean:
            clean = clean.split("+", 1)[0]
        if clean.count("-") > 2:
            clean = clean.rsplit("-", 1)[0]
        dt_obj = datetime.fromisoformat(clean)
        if getattr(dt_obj, "tzinfo", None) is not None:
            dt_obj = dt_obj.replace(tzinfo=None)
    except Exception:
        return jsonify({"success": False, "error": "invalid datetime"}), 400
    result = rtc_service.set_rtc_date(dt_obj)
    if result.get("success"):
        _audit(None, None, "RTC date set", dt_str)
    return jsonify(result), 200 if result.get("success") else 500


def _export_purge_loop():
    while True:
        try:
            audit_removed = audit_service.purge_due_audit_exports()
            report_removed = data_service.purge_due_report_exports(REPORTS_DIR)
            if audit_removed or report_removed:
                app.logger.info(
                    "Export purge: audit_rows=%s reports=%s", audit_removed, report_removed
                )
        except Exception:
            app.logger.exception("Export purge loop error")
        time.sleep(300)


def _start_export_purge_thread():
    t = threading.Thread(target=_export_purge_loop, daemon=True, name="export-purge")
    t.start()


_startup_session_power_audit()
_register_clean_shutdown_signals()
_register_clean_shutdown_atexit()
_start_export_purge_thread()


# =================== MAIN ==========================


if __name__ == "__main__":
    app.run(host=FLASK_HOST, port=FLASK_PORT, debug=False, threaded=True)
