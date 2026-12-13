 #!/usr/bin/env python3
"""
app.py - Flask application for Friability Tester
Serves static files and REST API for data, auth, audit, reports, and print.
"""

import json
import os
import pathlib
import secrets
import atexit
import signal
import subprocess
import sys
import time
import threading
from datetime import datetime, timedelta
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
FLASK_HOST = os.environ.get("FLASK_HOST", "127.0.0.1")
FLASK_PORT = int(os.environ.get("FLASK_PORT", "5000"))
EXPORT_SUBFOLDER = "Friability-Reports-Exported"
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
}

data_service.init(config)
audit_service.init(config)
calculation_service.init()
report_service.init(config)
print_service.init(config)
hardware_service.init(app, config)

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
    actor_override=None,
):
    # Logged-in session always stays in sessionUser/sessionRole, even when the
    # primary actor column is overridden (e.g. verifier who signed while another
    # user holds the kiosk session).
    session = _audit_actor()
    actor = dict(actor_override) if actor_override else dict(session)
    actor_user = str(actor.get("user") or actor.get("username") or actor.get("name") or "--").strip() or "--"
    actor_role = str(actor.get("role") or "--").strip() or "--"
    actor["user"] = actor_user
    actor["role"] = actor_role
    actor["name"] = str(actor.get("name") or actor_user).strip() or actor_user
    session_user = str(session.get("user") or session.get("username") or session.get("name") or "--").strip() or "--"
    session_role = str(session.get("role") or "--").strip() or "--"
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
        session_user=session_user,
        session_role=session_role,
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




POWER_INTERRUPTION_REMARKS = "power interruption"
OPERATOR_ABORT_REMARKS = "Not Completed"
ABORT_CAUSE_OPERATOR = "operator"
ABORT_CAUSE_POWER = "power_interruption"
_RECOVERABLE_CHECKPOINT_PHASES = frozenset({
    "running",
    "awaiting-dispense-or-weights",
    "awaiting-save",
    "awaiting-approval",
    "aborted",
})


def _report_test_status(report: dict) -> str:
    td = report.get("testData") if isinstance((report or {}).get("testData"), dict) else {}
    return str((td or {}).get("status") or (report or {}).get("status") or "").strip().lower()


def _report_abort_cause(report: dict) -> str:
    """Return 'operator', 'power_interruption', or '' for a report/checkpoint payload."""
    report = report or {}
    td = report.get("testData") if isinstance(report.get("testData"), dict) else {}
    cause = str(report.get("abortCause") or (td or {}).get("abortCause") or "").strip().lower()
    if cause in ("operator", "user"):
        return ABORT_CAUSE_OPERATOR
    if cause in ("power_interruption", "power_loss", "power"):
        return ABORT_CAUSE_POWER
    remarks = str(
        report.get("approvalRemarks")
        or report.get("remarks")
        or (td or {}).get("remarks")
        or ""
    ).strip().lower()
    if POWER_INTERRUPTION_REMARKS in remarks:
        return ABORT_CAUSE_POWER
    approved_by = str(report.get("approvedBy") or "").strip().lower()
    if "power interruption" in approved_by:
        return ABORT_CAUSE_POWER
    # Already aborted (operator pressed Abort) before unclean shutdown.
    if _report_test_status(report) == "aborted":
        return ABORT_CAUSE_OPERATOR
    return ""


def _has_recoverable_test_run_checkpoint() -> bool:
    """True when test_run.json holds an in-progress test/validation worth recovering after power loss."""
    cp = data_service.get_test_run_data()
    if not isinstance(cp, dict) or not cp:
        return False
    rtype = (cp.get("type") or "").strip().lower()
    if rtype not in ("test", "validation"):
        return False
    phase = str(cp.get("_checkpointPhase") or "").strip().lower()
    if phase in _RECOVERABLE_CHECKPOINT_PHASES:
        return True
    if cp.get("_pendingReportId") is not None:
        return True
    td = cp.get("testData") if isinstance(cp.get("testData"), dict) else {}
    st = str(td.get("status") or cp.get("status") or "").strip().lower()
    if st in ("running", "completed", "in_progress") and not cp.get("_pendingReportId"):
        return True
    if st in ("aborted", "pass", "fail", "failed"):
        return phase in _RECOVERABLE_CHECKPOINT_PHASES
    # Start-just-saved checkpoint: product + start stamp, phase may be blank.
    has_product = bool(
        cp.get("recipe")
        or td.get("recipe")
        or td.get("productName")
        or cp.get("productName")
        or cp.get("name")
    )
    has_start = bool(
        cp.get("_checkpointAt")
        or cp.get("testStartTime")
        or td.get("testStartTime")
        or td.get("validationStartTime")
    )
    return bool(has_product and has_start)


def _parse_report_wall_datetime(value) -> Optional[datetime]:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _read_duration_seconds_candidate(td: dict, report: dict) -> Optional[int]:
    for src in (td, report):
        if not isinstance(src, dict):
            continue
        for key in ("durationSeconds", "elapsedSeconds", "durationSec", "validationDurationSec"):
            val = src.get(key)
            if val is None or val == "":
                continue
            try:
                return max(0, int(val))
            except (TypeError, ValueError):
                continue
    return None


def _format_report_wall_iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _stamp_power_cut_run_duration(report: dict) -> dict:
    """Set duration to actual run time captured before power loss (not 00:00:00).

    Uses checkpoint elapsed/duration and start→checkpoint timestamps.
    Does not use recovery-time "now", which would include reboot delay.
    Reconstructs start/end when checkpoint incorrectly stored them as equal.
    """
    report = dict(report or {})
    td = report.get("testData")
    if not isinstance(td, dict):
        td = {}
    else:
        td = dict(td)
    existing = _read_duration_seconds_candidate(td, report)
    approval_st = str(report.get("reportApprovalStatus") or "").strip().lower()
    # Pending-approval reports already finished — keep their stored duration.
    if approval_st == "pending" and existing is not None and existing > 0:
        report["testData"] = td
        return report

    start_raw = (
        td.get("testStartTime")
        or report.get("testStartTime")
        or td.get("validationStartTime")
        or report.get("validationStartTime")
    )
    end_raw = (
        report.get("_checkpointAt")
        or report.get("_checkpointSavedAt")
        or td.get("testEndTime")
        or report.get("testEndTime")
        or td.get("validationEndTime")
        or report.get("validationEndTime")
        or report.get("completedAt")
        or td.get("completedAt")
    )
    start_dt = _parse_report_wall_datetime(start_raw)
    end_dt = _parse_report_wall_datetime(end_raw)
    wall_secs = None
    if start_dt is not None and end_dt is not None and end_dt >= start_dt:
        wall_secs = max(0, int((end_dt - start_dt).total_seconds()))

    duration = existing if existing is not None else 0
    if wall_secs is not None:
        duration = max(duration, wall_secs)

    # Prefer last durable checkpoint instant as end; never inflate with reboot "now".
    # When start≈end (common checkpoint bug: both written as sync "now"), keep end at the
    # checkpoint and rewind start by elapsed duration so reports show the real run window.
    if duration > 0 and end_dt is not None and (
        start_dt is None or wall_secs == 0 or (start_dt is not None and end_dt <= start_dt)
    ):
        start_dt = end_dt - timedelta(seconds=duration)
    elif duration > 0 and start_dt is not None and end_dt is None:
        end_dt = start_dt + timedelta(seconds=duration)

    if start_dt is not None:
        start_iso = _format_report_wall_iso(start_dt)
        td["testStartTime"] = start_iso
        if td.get("validationStartTime") or report.get("validationStartTime") or str(report.get("type") or "").strip().lower() == "validation":
            td["validationStartTime"] = td.get("validationStartTime") or start_iso
            report["validationStartTime"] = report.get("validationStartTime") or start_iso
        report["testStartTime"] = start_iso
    else:
        start_iso = start_raw

    if end_dt is not None:
        end_iso = _format_report_wall_iso(end_dt)
    else:
        end_iso = end_raw if end_raw else (start_iso if start_iso else _utc_now_iso())

    td["durationSeconds"] = duration
    td["elapsedSeconds"] = duration
    td["durationSec"] = duration
    td["validationDurationSec"] = duration
    td["testEndTime"] = end_iso
    if td.get("validationStartTime") or report.get("validationStartTime") or str(report.get("type") or "").strip().lower() == "validation":
        td["validationEndTime"] = end_iso
        report["validationEndTime"] = end_iso
    report["testData"] = td
    report["testEndTime"] = end_iso
    # completedAt must be power-cut instant, not reboot time
    report["completedAt"] = end_iso
    report["durationSeconds"] = duration
    report["durationSec"] = duration

    val_runs = td.get("validationRuns")
    if isinstance(val_runs, list):
        for idx, run in enumerate(val_runs):
            if not isinstance(run, dict):
                continue
            run = dict(run)
            run_existing = None
            try:
                if run.get("durationSec") is not None:
                    run_existing = max(0, int(run.get("durationSec")))
            except (TypeError, ValueError):
                run_existing = None
            run_duration = duration if (run_existing is None or run_existing == 0) else max(run_existing, duration)
            run["durationSec"] = run_duration
            run["durationSeconds"] = run_duration
            run["validationDurationSec"] = run_duration
            if start_iso:
                run["validationStartTime"] = run.get("validationStartTime") or start_iso
                run["testStartTime"] = run.get("testStartTime") or start_iso
            run["validationEndTime"] = end_iso
            run["testEndTime"] = end_iso
            run["completedAt"] = end_iso
            val_runs[idx] = run
        td["validationRuns"] = val_runs
        report["testData"] = td
        if isinstance(report.get("validationRuns"), list):
            report["validationRuns"] = val_runs

    try:
        recipe = report.get("recipe") if isinstance(report.get("recipe"), dict) else {}
        if str(report.get("type") or "").strip().lower() == "test":
            report["reportDerived"] = report_service.build_test_report_derived(
                td, recipe, report.get("id")
            )
    except Exception:
        app.logger.exception("Failed to refresh reportDerived after power-cut duration stamp")
    return report


def _apply_power_interruption_finalize_to_report(report: dict) -> dict:
    """Finalize a report after power loss: Completed, system-approved, Pass/Fail FAIL."""
    report = _stamp_power_cut_run_duration(report)
    report = dict(report or {})
    td = report.get("testData")
    if not isinstance(td, dict):
        td = {}
    else:
        td = dict(td)
    td["abortCause"] = ABORT_CAUSE_POWER
    td["approvalPassFail"] = "FAIL"
    rtype = str(report.get("type") or "").strip().lower()
    if rtype == "validation":
        td["status"] = "Fail"
    else:
        td["status"] = "aborted"
    results = td.get("stepResults")
    if isinstance(results, list):
        drum_pf = {}
        for idx, row in enumerate(results):
            if not isinstance(row, dict):
                continue
            row = dict(row)
            row["approvalPassFail"] = "FAIL"
            if not row.get("resultText") or str(row.get("resultText")).strip() in ("", "__"):
                row["resultText"] = "FAIL"
            if not row.get("drumLabel"):
                row["drumLabel"] = "Drum {}".format(idx + 1)
            results[idx] = row
            drum_pf["drum{}".format(idx + 1)] = "FAIL"
        td["stepResults"] = results
        if drum_pf:
            td["drumPassFail"] = drum_pf
    val_runs = td.get("validationRuns")
    if isinstance(val_runs, list):
        for idx, run in enumerate(val_runs):
            if not isinstance(run, dict):
                continue
            run = dict(run)
            run["status"] = "Fail"
            val_runs[idx] = run
        td["validationRuns"] = val_runs
    td["remarks"] = POWER_INTERRUPTION_REMARKS
    report["testData"] = td
    report["status"] = "Aborted"
    report["remarks"] = POWER_INTERRUPTION_REMARKS
    report["approvalRemarks"] = POWER_INTERRUPTION_REMARKS
    report["abortCause"] = ABORT_CAUSE_POWER
    report["reportApprovalStatus"] = "approved"
    report["approvedBy"] = "System"
    report["approvedByUsername"] = "system"
    report["approvedAt"] = _utc_now_iso()
    report["approvalPassFail"] = "FAIL"
    if td.get("drumPassFail"):
        report["drumPassFail"] = dict(td["drumPassFail"])
    val_runs_top = report.get("validationRuns")
    if isinstance(val_runs_top, list):
        for idx, run in enumerate(val_runs_top):
            if not isinstance(run, dict):
                continue
            run = dict(run)
            run["status"] = "Fail"
            val_runs_top[idx] = run
        report["validationRuns"] = val_runs_top
    # Keep completedAt from duration stamp (last checkpoint), never reboot wall clock.
    if not report.get("completedAt"):
        td_end = (report.get("testData") or {}).get("testEndTime") if isinstance(report.get("testData"), dict) else None
        report["completedAt"] = td_end or _utc_now_iso()
    report.pop("_checkpointAt", None)
    report.pop("_checkpointSavedAt", None)
    report.pop("_checkpointPhase", None)
    report.pop("_pendingReportId", None)
    try:
        if str(report.get("type") or "").strip().lower() == "test":
            recipe = report.get("recipe") if isinstance(report.get("recipe"), dict) else {}
            td_final = report.get("testData") if isinstance(report.get("testData"), dict) else {}
            report["reportDerived"] = report_service.build_test_report_derived(
                td_final, recipe, report.get("id")
            )
    except Exception:
        app.logger.exception("Failed to refresh reportDerived after power-interruption finalize")
    return report


def _apply_unclean_shutdown_abort_fields(
    report: dict,
    *,
    remarks: str,
    approved_by: str,
    abort_cause: str,
) -> dict:
    """Shared finalize fields for unclean-shutdown abort (operator or power loss)."""
    report = dict(report or {})
    td = report.get("testData")
    if not isinstance(td, dict):
        td = {}
    else:
        td = dict(td)
    td["status"] = "aborted"
    td["remarks"] = remarks
    td["abortCause"] = abort_cause
    # Clear any draft pass/fail so recovery path never asks for approval of FAIL.
    for k in ("approvalPassFail", "drumPassFail"):
        td.pop(k, None)
    results = td.get("stepResults")
    if isinstance(results, list):
        for idx, row in enumerate(results):
            if not isinstance(row, dict):
                continue
            row = dict(row)
            row["resultText"] = "Not Completed"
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
    report["remarks"] = remarks
    report["status"] = "Aborted"
    report["approvalRemarks"] = remarks
    report["abortCause"] = abort_cause
    # Persist as aborted (visible in report history) without Pass/Fail approval.
    report["reportApprovalStatus"] = "aborted"
    report["approvedBy"] = approved_by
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
        report["completedAt"] = _utc_now_iso()
    return report


def _apply_power_loss_abort_to_report(report: dict) -> dict:
    """Mark a report completed after power loss with system approval and mandatory FAIL."""
    return _apply_power_interruption_finalize_to_report(report)


def _apply_operator_abort_finalize_to_report(report: dict) -> dict:
    """Finalize an operator-aborted pending report after unclean shutdown.

    Keeps Test Status / remarks as Aborted — never relabels as power interruption.
    """
    td = report.get("testData") if isinstance((report or {}).get("testData"), dict) else {}
    existing = str(
        (report or {}).get("remarks")
        or (td or {}).get("remarks")
        or ""
    ).strip()
    if existing and POWER_INTERRUPTION_REMARKS not in existing.lower():
        remarks = existing
    else:
        remarks = OPERATOR_ABORT_REMARKS
    return _apply_unclean_shutdown_abort_fields(
        report,
        remarks=remarks,
        approved_by="System",
        abort_cause=ABORT_CAUSE_OPERATOR,
    )


def _persist_unclean_shutdown_aborted_report(report: dict, *, force_power_interruption: bool = False) -> dict:
    """Save unclean-shutdown report and write print artifacts.

    Operator-aborted pending reports stay labeled Aborted.
    Power interruption → Aborted, system-approved, with the checkpoint start and stop times.
    """
    if force_power_interruption or _report_abort_cause(report) != ABORT_CAUSE_OPERATOR:
        report = _apply_power_interruption_finalize_to_report(report)
    else:
        report = _apply_operator_abort_finalize_to_report(report)
    report_id = report.get("id")
    if report_id is None:
        report_id = data_service.save_report(report)
        report["id"] = report_id
    else:
        data_service.save_report(report)
    try:
        print_service.save_report_text_files(report, int(report_id), REPORTS_DIR)
    except Exception:
        app.logger.exception("Failed to save report text files after unclean-shutdown abort for id %s", report_id)
    try:
        _generate_report_pdf_file(int(report_id), write_audit=False)
    except Exception:
        app.logger.exception("Failed to generate PDF after unclean-shutdown abort for id %s", report_id)
    return report


def _persist_power_loss_aborted_report(report: dict) -> dict:
    """Backward-compatible alias: choose operator vs power-interruption labeling."""
    return _persist_unclean_shutdown_aborted_report(report)


def _audit_power_interruption_report(report: dict) -> None:
    """Hardness-parity: Power interruption + Report aborted (power loss)."""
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
    if duration_i is not None:
        h, rem = divmod(max(0, duration_i), 3600)
        m, s = divmod(rem, 60)
        dur_txt = "{:02d}:{:02d}:{:02d}".format(h, m, s)
    else:
        dur_txt = "--"
    start_txt = td.get("testStartTime") or report.get("testStartTime") or "--"
    end_txt = td.get("testEndTime") or report.get("testEndTime") or "--"
    pl_detail = (
        "Power interruption report saved | {} | duration: {} | "
        "start: {} | end: {} | unclean shutdown | status: aborted | remarks: {} | "
        "approved by System (power interruption)"
    ).format(ctx, dur_txt, start_txt, end_txt, POWER_INTERRUPTION_REMARKS)
    _audit("--", "--", "Power interruption", pl_detail)
    _audit("--", "--", "Report aborted (power loss)", pl_detail)


def _audit_power_interruption_logout(user_info: dict, request_source: str = "system/startup") -> None:
    """Hardness-parity: user logged out due to power interruption."""
    user_info = user_info if isinstance(user_info, dict) else {}
    un = (user_info.get("username") or user_info.get("name") or "").strip()
    role = (user_info.get("role") or "").strip()
    audit_time = _audit_time_fields()
    if audit_service.is_hidden_factory_actor(un, role):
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


def _audit_unclean_shutdown_aborted_report(report: dict) -> None:
    """Audit row for a report finalized after unclean shutdown."""
    rid = report.get("id")
    if rid is None:
        return
    cause = _report_abort_cause(report) or ABORT_CAUSE_POWER
    if cause == ABORT_CAUSE_OPERATOR:
        ctx = _format_report_audit_details(int(rid), report)
        remarks = str(report.get("approvalRemarks") or report.get("remarks") or "").strip()
        detail = "{} | unclean shutdown | status: aborted | remarks: {}".format(
            ctx,
            remarks or OPERATOR_ABORT_REMARKS,
        )
        _audit(None, None, "Report aborted", detail)
        return
    _audit_power_interruption_report(report)


def _audit_power_loss_aborted_report(report: dict) -> None:
    """Backward-compatible alias."""
    _audit_unclean_shutdown_aborted_report(report)


def _report_is_approval_deferred(report: dict) -> bool:
    """True when operator chose Approve later — leave pending in Unapproved Reports."""
    if not isinstance(report, dict):
        return False
    val = report.get("approvalDeferred")
    if val is True or val == 1:
        return True
    if isinstance(val, str) and val.strip().lower() in ("1", "true", "yes", "on"):
        return True
    return False


def _abort_pending_reports_after_power_loss(session_username=None):
    """Finalize pending test/validation reports after unclean shutdown.

    - Operator already aborted → keep Aborted (not power interruption).
    - Approve-later (approvalDeferred) reports stay pending in Unapproved Reports.
    - Completed test/validation awaiting approval → power interruption.
    When session_username is set, only that operator's pending reports are finalized
    (leaktest parity — avoids attributing another user's deferred work).
    """
    un = _norm_username(session_username)
    aborted = 0
    for report in data_service.list_reports("all", include_pending=True) or []:
        rtype = (report.get("type") or "").strip().lower()
        if rtype not in ("test", "validation"):
            continue
        if (report.get("reportApprovalStatus") or "").strip().lower() != "pending":
            continue
        if _report_is_approval_deferred(report):
            continue
        if un and _report_operated_by_username(report) != un:
            continue
        report = _persist_unclean_shutdown_aborted_report(report)
        _audit_unclean_shutdown_aborted_report(report)
        aborted += 1
    return aborted


def _create_aborted_report_from_power_loss_checkpoint(session_username=None):
    """If a test/validation was in progress (checkpoint) but no pending report existed, save an aborted report.

    Mid-test power cut → power interruption.
    Checkpoint already marked operator-aborted → Aborted (not power interruption).
    """
    un = _norm_username(session_username)
    cp = data_service.get_test_run_data()
    if not isinstance(cp, dict) or not cp:
        return 0
    if not _has_recoverable_test_run_checkpoint():
        data_service.clear_test_run_data()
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
            report = _persist_unclean_shutdown_aborted_report(existing)
            _audit_unclean_shutdown_aborted_report(report)
            data_service.clear_test_run_data()
            return 1
        if existing and str(existing.get("reportApprovalStatus") or "").strip().lower() == "aborted":
            data_service.clear_test_run_data()
            return 0
    rtype = (cp.get("type") or "").strip().lower()
    if rtype not in ("test", "validation"):
        data_service.clear_test_run_data()
        return 0
    td = cp.get("testData") if isinstance(cp.get("testData"), dict) else {}
    op = _norm_username(
        cp.get("operatedByUsername")
        or td.get("operatedByUsername")
        or td.get("employeeId")
        or cp.get("employeeId")
        or cp.get("username")
        or ""
    )
    if op and un and op != un:
        app.logger.warning(
            "Power-loss checkpoint operator %s != session %s; still creating report",
            op,
            un,
        )
    report_data = dict(cp)
    # Keep checkpoint timestamps available for duration stamping, then strip meta keys.
    enriched_input = dict(report_data)
    for k in ("_checkpointAt", "_checkpointPhase", "_pendingReportId", "_checkpointSavedAt"):
        report_data.pop(k, None)
    stamp_un = un or op
    if stamp_un:
        report_data.setdefault("operatedByUsername", stamp_un)
        report_data.setdefault("employeeId", stamp_un)
        if isinstance(report_data.get("testData"), dict):
            report_data["testData"] = dict(report_data["testData"])
            report_data["testData"].setdefault("operatedByUsername", stamp_un)
            report_data["testData"].setdefault("employeeId", stamp_un)
    recipe = report_data.get("recipe") or (td.get("recipe") if isinstance(td, dict) else None)
    try:
        enriched = report_service.generate_report(
            report_data,
            recipe=recipe,
            factory_settings=report_data.get("factorySettings"),
        )
        # Preserve checkpoint timing meta for duration resolution during finalize.
        for k in ("_checkpointAt", "_checkpointSavedAt"):
            if enriched_input.get(k) and not enriched.get(k):
                enriched[k] = enriched_input.get(k)
        enriched = _stamp_report_operator(enriched)
        # Mid-test cut (still running / completed checkpoint) → power interruption.
        # Operator-abort checkpoint (status already aborted) → keep Aborted.
        force_power = _report_abort_cause(enriched) != ABORT_CAUSE_OPERATOR
        enriched = _persist_unclean_shutdown_aborted_report(
            enriched,
            force_power_interruption=force_power,
        )
        _audit_unclean_shutdown_aborted_report(enriched)
        data_service.clear_test_run_data()
        app.logger.info(
            "Power-loss report created id=%s type=%s operator=%s",
            enriched.get("id"),
            rtype,
            stamp_un or "--",
        )
        return 1
    except Exception:
        app.logger.exception("Failed creating power-loss report from checkpoint")
        return 0


def _session_pending_from_checkpoint(cp: dict) -> dict:
    """Operator stamp stored on the test checkpoint, used when the session file was cleared."""
    td = cp.get("testData") if isinstance(cp.get("testData"), dict) else {}
    username = str(
        cp.get("operatedByUsername")
        or td.get("operatedByUsername")
        or td.get("employeeId")
        or cp.get("employeeId")
        or cp.get("operatorName")
        or td.get("operatorName")
        or ""
    ).strip()
    role = str(
        cp.get("operatedByRole")
        or td.get("operatedByRole")
        or cp.get("operatorRole")
        or ""
    ).strip()
    return {"username": username, "role": role}


def _mark_open_test_for_power_cut(body: dict) -> None:
    """Test start is an open session: keep a power-cut marker until the run ends or is aborted."""
    user = data_service.get_current_user() or {}
    td = body.get("testData") if isinstance(body.get("testData"), dict) else {}
    username = str(
        user.get("username")
        or user.get("name")
        or body.get("operatedByUsername")
        or body.get("operatorName")
        or td.get("operatedByUsername")
        or td.get("operatorName")
        or ""
    ).strip()
    role = str(user.get("role") or body.get("operatedByRole") or td.get("operatedByRole") or "").strip()
    if username or role:
        data_service.write_session_power_audit_pending({"username": username, "role": role})
    else:
        data_service.clear_app_clean_stop_flag()


def _startup_session_power_audit():
    """If the last run ended without a clean stop while a session was active, log one power-interruption row."""
    lock_fd = None
    try:
        lock_fd = data_service.acquire_storage_lock()
        had_clean_shutdown = data_service.consume_app_clean_stop_flag()
        pending = data_service.read_session_power_audit_pending()
        checkpoint_recoverable = _has_recoverable_test_run_checkpoint()
        checkpoint_snapshot = data_service.get_test_run_data() if checkpoint_recoverable else None
        operator_abort = (
            _report_abort_cause(checkpoint_snapshot) == ABORT_CAUSE_OPERATOR
            if isinstance(checkpoint_snapshot, dict)
            else False
        )
        # In-progress checkpoints always finalize — a leftover clean-stop flag (or SIGTERM
        # that precedes hard power loss) must not drop a live test/validation report.
        should_finalize_checkpoint = checkpoint_recoverable
        # Pending-approval reports stay pending across intentional clean restarts.
        should_finalize_pending = not had_clean_shutdown
        # A started test that was neither finished nor operator-aborted is an open session,
        # even when logout left a clean-stop flag or the browser cleared the session file.
        should_log_power_logout = (not operator_abort) and (
            checkpoint_recoverable
            or (
                bool(pending)
                and not pending.get("powerAuditLogged")
                and should_finalize_pending
            )
        )
        # Resolve operator: mid-test checkpoint wins over a stale pending file so
        # person X's cut is never audited as person Y from a previous session.
        cp_pending = (
            _session_pending_from_checkpoint(checkpoint_snapshot)
            if isinstance(checkpoint_snapshot, dict)
            else {"username": "", "role": ""}
        )
        if should_log_power_logout and not pending:
            pending = cp_pending
        elif checkpoint_recoverable and isinstance(pending, dict):
            cp_un = (cp_pending.get("username") or "").strip()
            pend_un = (pending.get("username") or "").strip()
            if cp_un and (not pend_un or _norm_username(cp_un) != _norm_username(pend_un)):
                app.logger.warning(
                    "Power-loss pending user %s != checkpoint operator %s; using checkpoint",
                    pend_un or "--",
                    cp_un,
                )
                merged = dict(cp_pending)
                if not (merged.get("role") or "").strip():
                    merged["role"] = (pending.get("role") or "").strip()
                pending = merged

        session_un = ""
        session_role = ""
        if isinstance(pending, dict):
            session_un = (pending.get("username") or "").strip()
            session_role = (pending.get("role") or "").strip()
        if not session_un and checkpoint_recoverable:
            session_un = (cp_pending.get("username") or "").strip()
            if not session_role:
                session_role = (cp_pending.get("role") or "").strip()

        if should_finalize_checkpoint or should_finalize_pending:
            try:
                n_pending = 0
                n_checkpoint = 0
                if should_finalize_pending:
                    n_pending = _abort_pending_reports_after_power_loss(session_un or None)
                if should_finalize_checkpoint:
                    n_checkpoint = _create_aborted_report_from_power_loss_checkpoint(
                        session_un or None
                    )
                app.logger.info(
                    "Unclean shutdown report recovery: pending_finalized=%s checkpoint_finalized=%s "
                    "session_pending=%s checkpoint_recoverable=%s had_clean_shutdown=%s operator=%s",
                    n_pending,
                    n_checkpoint,
                    bool(pending),
                    checkpoint_recoverable,
                    had_clean_shutdown,
                    session_un or "--",
                )
            except Exception:
                app.logger.exception("Abort pending reports after power loss failed")
            if should_log_power_logout:
                try:
                    _audit_power_interruption_logout(
                        {"username": session_un, "role": session_role, "name": session_un}
                    )
                except Exception:
                    app.logger.exception("Power interruption logout audit failed")
                pending = dict(pending or {"username": session_un, "role": session_role})
                pending["username"] = session_un
                pending["role"] = session_role
                pending["powerAuditLogged"] = True
                data_service.write_session_power_audit_pending(pending)
        elif pending and had_clean_shutdown and pending.get("powerAuditLogged"):
            pending = dict(pending)
            pending.pop("powerAuditLogged", None)
            data_service.write_session_power_audit_pending(pending)
        # Clean stop (service restart / orderly shutdown): leave pending reports alone.
        # They stay awaiting approval so a verifier can still sign after reboot.
        # Only unclean power loss (branch above) converts pending -> aborted.
        # Exception: in-progress checkpoints always finalize (above).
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
    finally:
        data_service.release_storage_lock(lock_fd)


def _should_mark_clean_shutdown() -> bool:
    """False while a test/validation checkpoint is active — power loss often gets SIGTERM first."""
    try:
        return not _has_recoverable_test_run_checkpoint()
    except Exception:
        return True


def _register_clean_shutdown_atexit():
    """Mark clean shutdown on normal process exit (pending reports recovered on next start)."""

    def _on_exit():
        try:
            if _should_mark_clean_shutdown():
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
            if _should_mark_clean_shutdown():
                data_service.touch_app_clean_stop_flag()
        except Exception:
            pass
        # The previous handler swallowed SIGTERM, so systemd could not stop the
        # process and a second bridge started and raced the report index.
        try:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
        except Exception:
            os._exit(128 + int(signum))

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
    """Recipe disable: recipe-approve OR recipe-manage (Factory bypass). Hardness parity."""
    vm = _approval_verifier_member(verifier)
    role = str(vm.get("role") or "").strip().lower()
    if role == "factory":
        return True
    return (
        rbac_service.member_has_internal(vm, "recipe-approve")
        or rbac_service.member_has_internal(vm, "recipe-manage")
    )


def _approval_verifier_eligible_for_recipe_enable(verifier: dict) -> bool:
    """Recipe enable: recipe-approve OR recipe-manage (Factory bypass). Hardness parity."""
    return _approval_verifier_eligible_for_recipe_disable(verifier)


def _report_approval_internal_key(report_type: str) -> str:
    """Internal RBAC key for approving a report by type."""
    if str(report_type or "").strip().lower() == "validation":
        return "validation-report-approve"
    return "test-report-approve"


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


def _norm_username(val):
    return str(val or "").strip().lower()


def _session_printed_by():
    """Current session user for Printed By name + User ID on print/export/PDF."""
    cur = data_service.get_current_user() or {}
    name = (cur.get("name") or cur.get("username") or "").strip()
    username = (cur.get("username") or cur.get("name") or "").strip()
    return {
        "name": name or "--",
        "username": username or "--",
    }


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
    return rtype in ("test", "validation")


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
    uname_disp = str(verified.get("name") or uname or "--").strip() or "--"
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
            actor_override={
                "user": str(uname or "--").strip() or "--",
                "role": str(role or "--").strip() or "--",
                "name": uname_disp,
            },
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
    """Self-service profile: name, optional password, and permission cards. User ID/role locked.

    Password changes should normally use POST /api/data/auth/change-password (current + new),
    but direct PUT with a new password is still honored for parity with other self-edit flows.
    """
    out = dict(existing)
    out["username"] = existing.get("username")
    out["role"] = existing.get("role")
    if "status" in existing:
        out["status"] = existing.get("status")
    if "failedAttempts" in existing:
        out["failedAttempts"] = existing.get("failedAttempts")
    if "name" in payload:
        name = str(payload.get("name") or "").strip()
        if name:
            out["name"] = name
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


@app.route("/api/data/auth/change-password", methods=["POST"])
def change_password():
    """Logged-in user changes password with current + new (profile Edit Password)."""
    try:
        gate = _require_auth()
        if gate:
            return gate
        payload = request.get_json(force=True, silent=True) or {}
        old_password = str(payload.get("oldPassword") or "")
        new_password = str(payload.get("newPassword") or "")
        if not old_password or not new_password:
            return jsonify({"ok": False, "error": "oldPassword and newPassword are required"}), 400
        member, cur = _resolve_session_member_record()
        if not member:
            return jsonify({"ok": False, "error": "Factory account cannot change password here."}), 403
        username = str(member.get("username") or cur.get("username") or "").strip()
        if not username:
            return jsonify({"ok": False, "error": "Not logged in"}), 401
        auth_user = data_service.authenticate_user(username, old_password)
        if not auth_user:
            return jsonify({"ok": False, "error": "Current password is incorrect"}), 401
        pwd_err = _password_strength_error(new_password)
        if pwd_err:
            return jsonify({"ok": False, "error": pwd_err}), 400
        if old_password == new_password:
            return jsonify({"ok": False, "error": "New password must be different from your current password."}), 400
        mid = int(member.get("id"))
        updated_member = data_service.set_member_password(mid, new_password)
        data_service.clear_mandatory_password_reset_flags(mid)
        updated_member = data_service.get_member(mid) or updated_member
        safe_member = data_service.sanitize_member_for_client(updated_member) or dict(updated_member)
        _audit_event(
            action="Password changed",
            outcome="success",
            entity_type="member",
            entity_id=updated_member.get("id"),
            entity_name=updated_member.get("username") or updated_member.get("name") or "",
            details="Password changed from profile",
            target_user=updated_member.get("username") or "",
        )
        return jsonify({"ok": True, "member": safe_member}), 200
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error changing password")
        return jsonify({"ok": False, "error": str(e)}), 500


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


def _recipe_display_name(recipe) -> str:
    return str((recipe or {}).get("productName") or (recipe or {}).get("name") or "").strip()


def _recipe_save_blocked(processed, exclude_id=None):
    """Return a Flask error response, or None when this recipe may be stored.

    Unapproved recipes are not written. A second copy of the same name is not written.
    """
    if str((processed or {}).get("recipeApprovalStatus") or "").strip().lower() != "approved":
        return jsonify({
            "error": "Recipe is not approved. Only an approved recipe is saved.",
        }), 403
    name = _recipe_display_name(processed).lower()
    if not name:
        return jsonify({"error": "Recipe name is required."}), 400
    skip = data_service._norm_recipe_id(exclude_id)
    for existing in data_service.list_recipes() or []:
        if skip is not None and data_service._norm_recipe_id(existing.get("id")) == skip:
            continue
        if _recipe_display_name(existing).lower() == name:
            return jsonify({
                "error": "A recipe with this name is already saved.",
            }), 409
    return None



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
    verified_username = _norm_username(verified.get("username"))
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
            return None, "Verifier does not have test report approval permission."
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
    return jsonify({"status": "ok"}), 200


@app.route("/")
def serve_index():
    return send_from_directory(APP_ROOT, "index.html")


@app.route("/<path:path>")
def serve_static(path):     
    return send_from_directory(APP_ROOT, path)


# =================== DATA: RECIPES ==========================


@app.route("/api/data/recipes", methods=["GET"])
def get_recipes():
    try:
        gate = _require_any_session_internal(
            ["recipe-list", "quick-test", "recipe-test", "recipe-edit"],
            "Forbidden. You do not have permission to view recipes.",
        )
        if gate:
            return gate
        recipes = data_service.list_recipes()
        recipes = [
            r for r in (recipes or [])
            if str((r or {}).get("recipeApprovalStatus") or "").strip().lower() != "pending"
        ]
        return jsonify({"recipes": recipes}), 200
    except Exception as e:
        app.logger.exception("Error listing recipes")
        return jsonify({"error": str(e)}), 500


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
        blocked = _recipe_save_blocked(processed)
        if blocked is not None:
            return blocked
        recipe_id = data_service.save_recipe(processed)
        rlabel = processed.get("name") or processed.get("productName") or ""
        rd = "Recipe created: {}".format(rlabel or ("id {}".format(recipe_id)))
        if recipe_id:
            rd = "{} (id {})".format(rd, recipe_id)
        _audit(None, None, "Recipe created", rd)
        if processed.get("recipeApprovalStatus") == "approved":
            if via_token:
                v_user = processed.get("recipeApprovedByUsername") or "--"
                v_role = (request.headers.get("X-User-Role") or "").strip() or "--"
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
        gate = _require_session_internal(
            "disable-recipes",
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
        blocked = _recipe_save_blocked(processed, exclude_id=recipe_id)
        if blocked is not None:
            return blocked
        data_service.save_recipe(processed)
        rlabel = processed.get("name") or processed.get("productName") or ""
        rd = "Recipe id {}".format(recipe_id)
        if rlabel:
            rd = "{}: {}".format(rd, rlabel)
        _audit(None, None, "Recipe edited", rd)
        if processed.get("recipeApprovalStatus") == "approved":
            if via_token:
                v_user = processed.get("recipeApprovedByUsername") or "--"
                v_role = (request.headers.get("X-User-Role") or "").strip() or "--"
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
        if role == "factory":
            display_name = (request.headers.get("X-User-Name") or "").strip() or disabled_by
            username_raw = (
                (request.headers.get("X-User-Username") or "").strip()
                or (cur.get("username") or "").strip()
                or display_name
            )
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
            _audit(approver_username or None, None, "Recipe disable approved", details)
            return jsonify({"success": True}), 200
        return jsonify({"error": "Recipe not found"}), 404
    except Exception as e:
        app.logger.exception("Error disabling recipe")
        return jsonify({"error": str(e)}), 500



@app.route("/api/data/recipes/<int:recipe_id>/enable", methods=["POST"])
def enable_recipe(recipe_id):
    """Re-enable a disabled recipe; non-factory requires recipe_enable approval
    (verifier must hold recipe-approve or recipe-manage). Hardness parity."""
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
            try:
                # Persist enable-approval metadata on the active record
                recipes_path = data_service._get_storage_path("recipes.json")
                recipes = data_service.list_recipes()
                for i, r in enumerate(recipes):
                    if int(r.get("id") or 0) == int(recipe_id):
                        r = dict(r)
                        r["enableApprovedBy"] = approver_line
                        r["enableApprovedByUsername"] = approver_username or "--"
                        r["enableApprovalRemarks"] = remarks
                        recipes[i] = r
                        data_service._save_json_file(recipes_path, recipes)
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
            _audit(approver_username or None, verified_role or "--", "Recipe enable approved", details)
            return jsonify({"success": True, "recipe": updated}), 200
        return jsonify({"error": "Recipe not found"}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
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
        recipe["recipeApprovedByUsername"] = verified_username
        recipe["recipeApprovalRemarks"] = remarks
        data_service.save_recipe(recipe)
        rname = (recipe.get("productName") or recipe.get("name") or "").strip()
        rdetail = "Recipe id {} | verified by {}".format(recipe_id, verified_name)
        if rname:
            rdetail = "{} | recipe: {}".format(rdetail, rname)
        batch = recipe.get("batchNumber")
        if batch is not None and str(batch).strip():
            rdetail = "{} | batch: {}".format(rdetail, str(batch).strip())
        v_audit_user = verified.get("username") or verified_username or verified_name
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
        rtype = str(body.get("type") or "").strip().lower()
        if rtype not in ("test", "validation"):
            return jsonify({"ok": False, "error": "Checkpoint type must be test or validation"}), 400
        body["_checkpointSavedAt"] = _utc_now_iso()
        if not data_service.get_current_user():
            app.logger.warning(
                "Checkpoint saved without persisted session file (header session restore may apply)"
            )
        data_service.save_test_run_data(body)
        phase = str(body.get("_checkpointPhase") or "").strip().lower()
        td = body.get("testData") if isinstance(body.get("testData"), dict) else {}
        status = str(td.get("status") or "").strip().lower()
        if phase in _RECOVERABLE_CHECKPOINT_PHASES or status in ("running", "completed", "aborted"):
            _mark_open_test_for_power_cut(body)
        return jsonify({"ok": True}), 200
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
        gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to view reports.")
        if gate:
            return gate
        filter_type = request.args.get("filter", "all")
        reports = data_service.list_reports(filter_type)
        return jsonify({"reports": reports}), 200
    except Exception as e:
        app.logger.exception("Error listing reports")
        return jsonify({"error": str(e)}), 500




def _audit_report_created(report_id, enriched):
    """Write audit row for a newly saved report/test/validation."""
    details = _format_report_audit_details(report_id, enriched)
    approval_st = str(enriched.get("reportApprovalStatus") or "").strip().lower()
    if approval_st == "pending":
        details = "{} | awaiting approval (PDF after approval; Approve later → Unapproved Reports)".format(details)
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
        if (enriched.get("type") or "").strip().lower() in ("test", "validation"):
            enriched = _stamp_report_operator(enriched)
            abort_cause = _report_abort_cause(report_data) or _report_abort_cause(enriched)
            status_now = str(enriched.get("status") or report_data.get("status") or "").strip().lower()
            if abort_cause == ABORT_CAUSE_OPERATOR or status_now == "aborted":
                enriched = _apply_operator_abort_finalize_to_report(enriched)
                enriched["reportApprovalStatus"] = "approved"
                enriched["approvedBy"] = "System"
                enriched["approvedByUsername"] = "system"
                if not enriched.get("approvedAt"):
                    enriched["approvedAt"] = _utc_now_iso()
            else:
                enriched["reportApprovalStatus"] = "pending"
                for k in ("approvalPassFail", "approvalRemarks", "approvedBy", "approvedAt", "approvedByUsername"):
                    enriched.pop(k, None)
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
        pf = (body.get("passFail") or body.get("pass_fail") or "").strip().upper()
        drum_raw = body.get("drumPassFail") or body.get("drum_pass_fail") or {}
        drum1_pf = (drum_raw.get("drum1") or body.get("drum1PassFail") or body.get("drum1_pass_fail") or pf or "").strip().upper()
        drum2_pf = (drum_raw.get("drum2") or body.get("drum2PassFail") or body.get("drum2_pass_fail") or pf or "").strip().upper()
        if drum1_pf not in ("PASS", "FAIL") or drum2_pf not in ("PASS", "FAIL"):
            return jsonify({"ok": False, "error": "Each drum passFail must be PASS or FAIL"}), 400
        if pf not in ("PASS", "FAIL"):
            pf = "FAIL" if ("FAIL" in (drum1_pf, drum2_pf)) else "PASS"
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
        verified_username_raw = str(verified.get("username") or "").strip()
        st_raw = report.get("reportApprovalStatus")
        st = str(st_raw or "").strip().lower()
        if st_raw is None:
            return jsonify({"ok": False, "error": "Report does not require approval"}), 400
        if st == "approved":
            existing_approver = _norm_username(report.get("approvedByUsername"))
            if existing_approver and existing_approver == verified_username:
                return jsonify({"ok": False, "error": "Same person cannot approve twice"}), 409
            return jsonify({"ok": True, "report": report, "preview": report_service.get_report_preview_data(report)}), 200
        if st != "pending":
            return jsonify({"ok": False, "error": "Invalid approval state"}), 400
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
        verified_role = (verified.get("role") or role_header or "").strip()
        by_line = verified_name
        if verified_role:
            by_line = "{} ({})".format(verified_name, _display_role_label(verified_role))
        report["reportApprovalStatus"] = "approved"
        report["approvalPassFail"] = pf
        report["drumPassFail"] = {"drum1": drum1_pf, "drum2": drum2_pf}
        report["approvalRemarks"] = remarks
        report["approvedBy"] = by_line
        # Preserve original username casing for display; comparisons use verified_username (lower).
        report["approvedByUsername"] = verified_username_raw or verified_username
        report["approvedAt"] = _utc_now_iso()
        report.pop("approvalDeferred", None)
        report.pop("approvalDeferredAt", None)
        report.pop("approvalDeferredBy", None)
        td = report.get("testData")
        if isinstance(td, dict):
            results = td.get("stepResults")
            drum_pfs = [drum1_pf, drum2_pf]
            if isinstance(results, list):
                for idx, row in enumerate(results):
                    if isinstance(row, dict):
                        row_pf = drum_pfs[idx] if idx < len(drum_pfs) else pf
                        row["resultText"] = row_pf
                        row["approvalPassFail"] = row_pf
                        if not row.get("drumLabel"):
                            row["drumLabel"] = "Drum {}".format(idx + 1)
            td["approvalPassFail"] = pf
            td["drumPassFail"] = {"drum1": drum1_pf, "drum2": drum2_pf}
            report["testData"] = td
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
        if (report.get("type") or "").strip().lower() == "validation":
            try:
                report_service.sync_factory_validation_dates()
            except Exception:
                app.logger.exception("Failed to sync factory validation dates after validation approval")
        if pdf_ok:
            _audit_report_pdf_generated(report_id, report)
        ctx = _format_report_audit_details(report_id, report)
        appr_detail = "{} | {} | verified by {}".format(ctx, pf, verified_name)
        v_audit_user = verified.get("username") or verified_username or verified_name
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
        if rtype not in ("test", "validation"):
            return jsonify({"ok": False, "error": "Only test/validation reports can defer approval"}), 400
        st = (report.get("reportApprovalStatus") or "").strip().lower()
        if st != "pending":
            return jsonify({"ok": False, "error": "Only pending reports can defer approval"}), 400
        cur = data_service.get_current_user() or {}
        report["approvalDeferred"] = True
        report["approvalDeferredAt"] = _utc_now_iso()
        report["approvalDeferredBy"] = str(cur.get("username") or cur.get("name") or "").strip() or "--"
        data_service.save_report(report)
        try:
            data_service.clear_test_run_data()
        except Exception:
            app.logger.exception("Failed to clear checkpoint after deferring report %s", report_id)
        return jsonify({"ok": True, "report": report, "preview": report_service.get_report_preview_data(report)}), 200
    except Exception as e:
        app.logger.exception("Error deferring report approval")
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
        else:
            gate = _require_session_internal("reports-view", "Forbidden.")
        if gate:
            return gate
        if rtype not in ("test", "validation"):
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
        gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to view reports.")
        if gate:
            return gate
        report = data_service.get_report(report_id)
        if report:
            return jsonify({"report": report}), 200
        return jsonify({"error": "Report not found"}), 404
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
        gate = _require_session_internal("user-manage", "Forbidden. You do not have permission to manage users.")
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
        before_status = str((before_member or {}).get("status") or "active").strip().lower()
        after_status = str((updated or {}).get("status") or "active").strip().lower()
        actor_name = str(cur.get("username") or cur.get("name") or "--").strip() or "--"
        # Status flips via PUT must still emit explicit disable/enable audit rows.
        if before_status != "disabled" and after_status == "disabled":
            if password_changed:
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
            _audit_event(
                action="User disable",
                outcome="success",
                entity_type="member",
                entity_id=member_id,
                entity_name=uname,
                # User/Role columns already hold the actor; Details = action only.
                details="Account disabled",
                target_user=uname,
                before=data_service.sanitize_member_for_client(before_member) if before_member else None,
                after=data_service.sanitize_member_for_client(updated) or updated,
                signature=sig,
                extra={"disabledBy": actor_name, "disabledUser": uname or "--", "mode": "profile_update"},
            )
        elif before_status == "disabled" and after_status == "active":
            if password_changed:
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
            _audit_event(
                action="User enabled",
                outcome="success",
                entity_type="member",
                entity_id=member_id,
                entity_name=uname,
                details="Account enabled",
                target_user=uname,
                before=data_service.sanitize_member_for_client(before_member) if before_member else None,
                after=data_service.sanitize_member_for_client(updated) or updated,
                signature=sig,
                extra={"enabledBy": actor_name, "enabledUser": uname or "--", "mode": "profile_update"},
            )
        else:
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
    """Hardness parity: soft-disable profile and delete biometric template from sensor."""
    try:
        gate = _require_session_internal("user-delete", "Forbidden. You do not have permission to delete users.")
        if gate:
            return gate
        member = data_service.get_member(member_id)
        if not member:
            return jsonify({"error": "Member not found"}), 404
        target_username = (member.get("username") or "").strip()
        target_name = (member.get("name") or target_username or "").strip() or "--"
        if str(target_username).strip().upper() == data_service.FACTORY_USERNAME.upper():
            return jsonify({"error": "The factory profile cannot be disabled."}), 403
        before_member = dict(member)
        cur = data_service.get_current_user() or {}
        disabled_by = str(cur.get("username") or cur.get("name") or "--").strip() or "--"
        disabled_user = str(member.get("username") or member.get("name") or "--").strip() or "--"
        sig = {
            "mode": "session",
            "username": disabled_by,
            "role": str((cur or {}).get("role") or "--").strip() or "--",
        }
        template_id = member.get("fingerprintTemplateId")
        if template_id is not None:
            deleted = biometric_service.delete_template(template_id)
            if not deleted.get("ok"):
                _audit_event(
                    action="User disable",
                    outcome="failed",
                    entity_type="member",
                    entity_id=member_id,
                    entity_name=target_username or target_name,
                    details="Member disable failed (fingerprint): {} | {}".format(
                        target_username or "--",
                        deleted.get("error") or "sensor template delete failed",
                    ),
                    target_user=target_username,
                    before=before_member,
                    signature=sig,
                    extra={"templateId": template_id},
                )
                return jsonify({
                    "error": deleted.get("error") or "Failed to delete fingerprint template from sensor",
                    "templateId": int(template_id) if str(template_id).isdigit() or isinstance(template_id, int) else template_id,
                }), 400
            data_service.clear_member_biometric(member_id)
        member = data_service.disable_member(member_id)
        _audit_event(
            action="User disabled",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=target_username or target_name,
            details="Account disabled (biometric template removed)",
            target_user=target_username,
            before=before_member,
            after=member,
            signature=sig,
            extra={
                "disabledBy": disabled_by,
                "disabledUser": disabled_user,
                "templateIdFreed": template_id,
            },
        )
        return jsonify({"success": True, "member": member}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error deleting member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>/unlock", methods=["POST"])
def unlock_member_route(member_id):
    if not _session_has_internal("user-unlock"):
        return jsonify({"error": "Forbidden. Unlock requires profile management permission."}), 403
    try:
        before_member = data_service.get_member(member_id)
        cur = data_service.get_current_user() or {}
        sig = {
            "mode": "session",
            "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
            "role": (cur.get("role") or "").strip() or "--",
        }
        member = data_service.unlock_member(member_id)
        _audit_event(
            action="User unlocked",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=member.get("username") or member.get("name") or "",
            details="Account unlocked",
            target_user=member.get("username") or "",
            before=data_service.sanitize_member_for_client(before_member) if before_member else None,
            after=data_service.sanitize_member_for_client(member) or member,
            signature=sig,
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
    if not (
        _session_has_internal("user-unlock")
        or _session_has_internal("user-manage")
        or _session_has_internal("user-enable")
    ):
        return jsonify({"error": "Forbidden. Password reset requires unlock, enable, or profile management permission."}), 403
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
        cur = data_service.get_current_user() or {}
        uname = updated.get("username") or updated.get("name") or ""
        sig = {
            "mode": "session",
            "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
            "role": (cur.get("role") or "").strip() or "--",
        }
        _audit_event(
            action="Password reset",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=uname,
            details="Temporary password set for {} by {} (user must change on next login)".format(
                uname, sig.get("username") or "--"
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


@app.route("/api/data/members/<int:member_id>/disable", methods=["POST"])
def disable_member_route(member_id):
    """Disable a member and delete biometric template (hardness parity)."""
    if not _session_has_internal("user-delete"):
        return jsonify({"error": "Forbidden. You do not have permission to disable users."}), 403
    try:
        member = data_service.get_member(member_id)
        if not member:
            return jsonify({"error": "Member not found"}), 404
        target_username = (member.get("username") or "").strip()
        if str(target_username).strip().upper() == data_service.FACTORY_USERNAME.upper():
            return jsonify({"error": "The factory profile cannot be disabled."}), 403
        before_member = dict(member)
        cur = data_service.get_current_user() or {}
        disabled_by = str(cur.get("username") or cur.get("name") or "--").strip() or "--"
        disabled_user = str(member.get("username") or member.get("name") or "--").strip() or "--"
        sig = {
            "mode": "session",
            "username": disabled_by,
            "role": (cur.get("role") or "").strip() or "--",
        }
        template_id = member.get("fingerprintTemplateId")
        if template_id is not None:
            deleted = biometric_service.delete_template(template_id)
            if not deleted.get("ok"):
                return jsonify({
                    "error": deleted.get("error") or "Failed to delete fingerprint template from sensor",
                    "templateId": template_id,
                }), 400
            data_service.clear_member_biometric(member_id)
        member = data_service.disable_member(member_id)
        _audit_event(
            action="User disabled",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=member.get("username") or member.get("name") or "",
            details="Account disabled (biometric template removed)",
            target_user=member.get("username") or "",
            before=before_member,
            after=member,
            signature=sig,
            extra={
                "disabledBy": disabled_by,
                "disabledUser": disabled_user,
                "templateIdFreed": template_id,
            },
        )
        safe = data_service.sanitize_member_for_client(member) or dict(member)
        return jsonify({"success": True, "member": safe}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error disabling member")
        return jsonify({"error": str(e)}), 500


@app.route("/api/data/members/<int:member_id>/enable", methods=["POST"])
def enable_member_route(member_id):
    if not _session_has_internal("user-enable"):
        return jsonify({"error": "Forbidden. Enable requires profile management permission."}), 403
    try:
        before_member = data_service.get_member(member_id)
        cur = data_service.get_current_user() or {}
        sig = {
            "mode": "session",
            "username": (cur.get("username") or cur.get("name") or "").strip() or "--",
            "role": (cur.get("role") or "").strip() or "--",
        }
        member = data_service.enable_member(member_id)
        target = (member.get("username") or member.get("name") or "").strip() or "--"
        _audit_event(
            action="User enabled",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=target,
            details="Account enabled",
            target_user=target,
            before=data_service.sanitize_member_for_client(before_member) if before_member else None,
            after=data_service.sanitize_member_for_client(member) or member,
            signature=sig,
        )
        safe = data_service.sanitize_member_for_client(member) or dict(member)
        return jsonify({"success": True, "member": safe}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Error enabling member")
        return jsonify({"error": str(e)}), 500


# =================== DATA: USER GROUPS ==========================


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
        settings = request.get_json(force=True, silent=True) or {}
        data_service.save_factory_settings(settings)
        saved = data_service.get_factory_settings() or {}
        _audit(None, None, "Factory settings changed", "")
        return jsonify({"success": True, "settings": saved}), 200
    except Exception as e:
        app.logger.exception("Error saving factory settings")
        return jsonify({"error": str(e)}), 500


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
            bio_result = biometric_service.clear_all_templates()
            if not isinstance(bio_result, dict):
                bio_result = biometric_service.clear_templates()
            biometric_cleared = bool(bio_result and bio_result.get("ok") and (
                bio_result.get("cleared", True)
            ))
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
        _clear_all_enroll_sessions()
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
        try:
            audit_service.remove_stale_local_audit_database(APP_ROOT)
        except Exception:
            pass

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
                        data_service._save_json_file(storage_dir / "reports.json", [], allow_empty=True)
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
            "biometricError": biometric_error,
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
            # Factory is not subject to lockout; still log Invalid password style (no attempt counter).
            _audit_event(
                action="Login",
                outcome="denied",
                entity_type="session",
                entity_name="password",
                details="Invalid password for {}".format(username),
                target_user=username,
                actor_override={"user": username, "role": "--", "name": username},
                extra={"failedAttempt": 1, "accountType": "factory"},
            )
            return jsonify({"error": "Invalid username or password"}), 401

        # Normal member: check status first
        member = data_service.get_member_by_username(username)
        if member:
            status = str(member.get("status") or "active").strip().lower()
            attempted_username = str(member.get("username") or username or "--").strip() or "--"
            attempted_actor = {
                "user": attempted_username,
                "role": str(member.get("role") or "--").strip() or "--",
                "name": member.get("name") or attempted_username,
            }
            if status == "locked":
                _audit_event(
                    action="Login",
                    outcome="denied",
                    entity_type="session",
                    entity_name="password",
                    details="{} tried to log in. Account is locked.".format(attempted_username),
                    target_user=attempted_username,
                    actor_override=attempted_actor,
                    extra={"accountStatus": "locked"},
                )
                return jsonify({"error": "Account locked. Contact admin."}), 403
            if status == "disabled":
                _audit_event(
                    action="Login",
                    outcome="denied",
                    entity_type="session",
                    entity_name="password",
                    details="{} tried to log in. Account is disabled.".format(attempted_username),
                    target_user=attempted_username,
                    actor_override=attempted_actor,
                    extra={"accountStatus": "disabled"},
                )
                return jsonify({"error": "Account disabled by admin."}), 403

        # Try authenticate
        user = data_service.authenticate_user(username, password)
        if user:
            member = data_service.get_member_by_username(username)
            if member:
                if bool(member.get("mustChangePassword")):
                    _audit_event(
                        action="Login",
                        outcome="denied",
                        entity_type="session",
                        entity_name="password",
                        details="Mandatory password reset required before login",
                        target_user=username,
                        actor_override={
                            "user": username or "--",
                            "role": str(member.get("role") or "--").strip() or "--",
                            "name": member.get("name") or username or "--",
                        },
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
                        actor_override={
                            "user": username or "--",
                            "role": str(member.get("role") or "--").strip() or "--",
                            "name": member.get("name") or username or "--",
                        },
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
            remaining = max(0, 3 - fa)
            attempt_n = min(max(fa, 1), 3)
            attempted_username = str(updated.get("username") or username or "--").strip() or "--"
            attempted_role = str(updated.get("role") or "--").strip() or "--"
            attempted_actor = {
                "user": attempted_username,
                "role": attempted_role,
                "name": updated.get("name") or attempted_username,
            }
            _audit_event(
                action="Login",
                outcome="denied",
                entity_type="session",
                entity_name="password",
                details="Invalid password for {}: attempt {}/3".format(
                    attempted_username, attempt_n
                ),
                target_user=attempted_username,
                actor_override=attempted_actor,
                extra={"failedAttempts": fa, "remainingAttempts": remaining, "attempt": attempt_n},
            )
            # If this attempt caused the account to become locked, emit Login + User locked rows.
            if status == "locked":
                _audit_event(
                    action="Login",
                    outcome="denied",
                    entity_type="session",
                    entity_name="password",
                    details="{} tried to log in. Account is locked.".format(attempted_username),
                    target_user=attempted_username,
                    actor_override=attempted_actor,
                )
                _audit_event(
                    action="User locked",
                    outcome="denied",
                    entity_type="member",
                    entity_name=attempted_username,
                    details="Account locked for {} after failed password attempts (3/3)".format(
                        attempted_username
                    ),
                    target_user=attempted_username,
                    actor_override=attempted_actor,
                    after={"username": attempted_username, "status": "locked", "failedAttempts": fa},
                )
                return jsonify({
                    "error": "Account locked. Contact admin.",
                    "remainingAttempts": 0
                }), 403
            return jsonify({
                "error": "Invalid username or password.",
                "remainingAttempts": remaining
            }), 401
        attempted = (username or "--").strip() or "--"
        _audit_event(
            action="Login",
            outcome="denied",
            entity_type="session",
            entity_name="password",
            details="Invalid password for {} (unknown user)".format(attempted),
            target_user=attempted,
            actor_override={"user": attempted, "role": "--", "name": attempted},
            extra={"unknownUser": True},
        )
        return jsonify({"error": "Invalid username or password"}), 401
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
        uname = str(updated_member.get("username") or username or "").strip() or "--"
        _audit_event(
            action="Password reset",
            outcome="success",
            entity_type="member",
            entity_id=updated_member.get("id"),
            entity_name=updated_member.get("username") or updated_member.get("name") or "",
            details="Password reset after expiry",
            target_user=updated_member.get("username") or "",
            actor_override={
                "user": uname,
                "role": str((updated_member.get("role") if isinstance(updated_member, dict) else None) or (member.get("role") if isinstance(member, dict) else None) or "--").strip() or "--",
                "name": (updated_member.get("name") if isinstance(updated_member, dict) else None) or uname,
            },
        )
        return jsonify({"ok": True, "member": safe_member, "requireLogin": True}), 200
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
        uname = str(member.get("username") or "").strip() or "--"
        _audit_event(
            action="Password reset",
            outcome="success",
            entity_type="member",
            entity_id=member.get("id"),
            entity_name=member.get("username") or member.get("name") or "",
            details="Mandatory password reset completed",
            target_user=member.get("username") or "",
            actor_override={
                "user": uname,
                "role": str(member.get("role") or "--").strip() or "--",
                "name": member.get("name") or uname,
            },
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
        if status == "locked":
            _audit_event(
                action="Biometric login",
                outcome="denied",
                entity_type="session",
                entity_name="biometric",
                details="{} tried to log in. Account is locked.".format(username),
                target_user=username,
                actor_override={
                    "user": username or "--",
                    "role": str(member.get("role") or "--").strip() or "--",
                    "name": member.get("name") or username or "--",
                },
                extra={"templateId": template_id, "accountStatus": "locked"},
            )
            return jsonify({"error": "Account locked. Contact admin."}), 403
        if status == "disabled":
            _audit_event(
                action="Biometric login",
                outcome="denied",
                entity_type="session",
                entity_name="biometric",
                details="{} tried to log in. Account is disabled.".format(username),
                target_user=username,
                actor_override={
                    "user": username or "--",
                    "role": str(member.get("role") or "--").strip() or "--",
                    "name": member.get("name") or username or "--",
                },
                extra={"templateId": template_id, "accountStatus": "disabled"},
            )
            return jsonify({"error": "Account disabled by admin."}), 403

        if not bool(member.get("biometricEnabled", True)):
            _audit_event(action="Biometric login", outcome="denied", entity_type="session", entity_name="biometric", details="Biometric disabled for member", target_user=username, extra={"templateId": template_id})
            return jsonify({"error": "Biometric login is disabled for this account"}), 403

        if bool(member.get("mustChangePassword")):
            _audit_event(
                action="Biometric login",
                outcome="denied",
                entity_type="session",
                entity_name="biometric",
                details="Mandatory password reset required before login",
                target_user=username,
                actor_override={
                    "user": username or "--",
                    "role": str(member.get("role") or "--").strip() or "--",
                    "name": member.get("name") or username or "--",
                },
                extra={"templateId": template_id},
            )
            return jsonify(
                {
                    "error": "Password change required before login.",
                    "passwordChangeRequired": True,
                    "username": username,
                }
            ), 403

        if str(username or "").strip().upper() != data_service.FACTORY_USERNAME.upper():
            expiry = data_service.get_member_password_expiry_state(member)
            if bool(expiry.get("expired")):
                _audit_event(
                    action="Biometric login",
                    outcome="denied",
                    entity_type="session",
                    entity_name="biometric",
                    details="Password expired - reset required",
                    target_user=username,
                    actor_override={
                        "user": username or "--",
                        "role": str(member.get("role") or "--").strip() or "--",
                        "name": member.get("name") or username or "--",
                    },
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
            _audit_session_logout(user, reason, request_source="POST /api/data/auth/logout")
        # A test that is still running must survive logout. The clean-stop flag
        # otherwise makes the next power cut look intentional and drops the report.
        if not _has_recoverable_test_run_checkpoint():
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
        # Browser reload must not erase an in-progress test. Recovery reads that
        # checkpoint on the next start and writes the system-approved report.
        if _has_recoverable_test_run_checkpoint():
            data_service.clear_current_user()
            return jsonify({"success": True, "checkpointKept": True}), 200
        user = data_service.get_current_user()
        if user:
            _audit_session_logout(
                user,
                "power_interruption",
                request_source="POST /api/data/auth/session-ui-reset",
            )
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
        if purpose not in ("recipe", "report", "user_admin", "export", "recipe_disable", "recipe_enable"):
            return jsonify({"ok": False, "error": "purpose must be recipe, report, user_admin, export, recipe_disable, or recipe_enable"}), 400
        verifier = None
        username = (payload.get("username") or "").strip()

        if method == "credentials":
            password = str(payload.get("password") or "").strip()
            if not username or not password:
                return jsonify({"ok": False, "error": "Username and password are required"}), 400
            verifier = data_service.authenticate_user(username, password)
            if not verifier:
                attempted = username or "--"
                member = data_service.get_member_by_username(username)
                attempted_role = str((member or {}).get("role") or "--").strip() or "--"
                attempted_name = str((member or {}).get("name") or attempted).strip() or attempted
                _audit_event(
                    action="Approval verification",
                    outcome="failed",
                    entity_type="verification",
                    entity_name=purpose,
                    details="{} entered wrong password".format(attempted),
                    target_user=attempted,
                    actor_override={
                        "user": attempted,
                        "role": attempted_role,
                        "name": attempted_name,
                    },
                    extra={"purpose": purpose, "attemptedUser": attempted, "method": "credentials"},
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
            # Operator cannot approve their own report (even if another user holds the session).
            if eligible and verifier_role != "factory":
                report_for_self = None
                report_id_raw = payload.get("reportId")
                if report_id_raw is None:
                    report_id_raw = payload.get("report_id")
                if report_id_raw is not None:
                    try:
                        report_for_self = data_service.get_report(int(report_id_raw))
                    except (TypeError, ValueError):
                        report_for_self = None
                if report_for_self:
                    op_username = _report_operated_by_username(report_for_self)
                    verifier_un = _norm_username(verifier.get("username") or username)
                    if op_username and verifier_un and op_username == verifier_un:
                        _audit_self_approval_rejected(
                            "report",
                            verifier,
                            entity_type="report",
                            entity_id=report_id_raw,
                            entity_name="report id {}".format(report_id_raw),
                            extra={"method": method},
                        )
                        return jsonify({
                            "ok": False,
                            "error": "Operator cannot approve their own report.",
                        }), 403
        elif purpose == "recipe":
            eligible = _approval_verifier_eligible_for_recipe(verifier)
        elif purpose == "recipe_disable":
            eligible = _approval_verifier_eligible_for_recipe_disable(verifier)
        elif purpose == "recipe_enable":
            eligible = _approval_verifier_eligible_for_recipe_enable(verifier)
        elif purpose == "export":
            eligible = _approval_verifier_eligible_for_export(verifier)
            # Same person who is exporting cannot approve their own export.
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
        else:
            eligible = _approval_verifier_eligible_for_user_admin(verifier)
        if not eligible:
            _vname = str(verifier.get("username") or username or "--").strip() or "--"
            _vrole = str(verifier_role or verifier.get("role") or "--").strip() or "--"
            _vname_disp = str(verifier.get("name") or _vname).strip() or _vname
            _audit_event(
                action="Approval verification",
                outcome="denied",
                entity_type="verification",
                entity_name=purpose,
                details="{} tried to approve but does not have approval permission".format(_vname),
                target_user=_vname,
                actor_override={
                    "user": _vname,
                    "role": _vrole,
                    "name": _vname_disp,
                },
                signature={
                    "mode": str(method or "credentials").strip() or "credentials",
                    "username": _vname,
                    "role": _vrole,
                },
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

        token, token_payload = _issue_approval_verify_token(
            verifier, purpose, report_type=report_type_for_verify if purpose == "report" else None
        )
        vname = verifier.get("username") or username
        if purpose == "export":
            cur_user = data_service.get_current_user() or {}
            exporter = _export_actor_snapshot(cur_user)
            approver = _export_actor_snapshot(
                {"username": vname, "role": verifier.get("role") or verifier_role}
            )
            verify_details = "Export approval token issued | approved by {} | exporting user {}".format(
                _export_identity_label(approver),
                _export_identity_label(exporter),
            )
        else:
            verify_details = "Verification token issued"
        _vname_disp = str(verifier.get("name") or vname or "--").strip() or "--"
        _audit_event(
            action="Approval verification",
            outcome="success",
            entity_type="verification",
            entity_name=purpose,
            details=verify_details,
            target_user=vname,
            actor_override={
                "user": str(vname or "--").strip() or "--",
                "role": str(verifier_role or verifier.get("role") or "--").strip() or "--",
                "name": _vname_disp,
            },
            signature={"mode": method, "username": vname, "role": verifier_role},
            extra={"purpose": purpose, "method": method},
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
        if user:
            user = data_service.sanitize_member_for_client(user) or user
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
    """Any logged-in member may change their own display name and password."""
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
        try:
            member_data = _self_profile_payload_from_request(before_member, payload)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        name_in = "name" in payload and str(payload.get("name") or "").strip()
        pwd_in = "password" in payload and str(payload.get("password") or "").strip()
        if not name_in and not pwd_in:
            return jsonify({"error": "Provide a name and/or new password to save."}), 400
        acting_id = _session_member_id()
        password_changed = pwd_in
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
        if password_changed:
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
        _audit_event(
            action="Profile updated",
            outcome="success",
            entity_type="member",
            entity_id=member_id,
            entity_name=uname,
            details="Profile updated (self)",
            target_user=uname,
            before=data_service.sanitize_member_for_client(before_member),
            after=data_service.sanitize_member_for_client(updated) or updated,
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
    """Return (error_response_or_None, export_approval_verifier_payload_or_None)."""
    cur = data_service.get_current_user()
    if not cur:
        return (jsonify({"success": False, "error": "Unauthorized"}), 401), None
    data_service.refresh_current_user_from_member()
    if not _session_has_internal("export-usb"):
        return (
            jsonify({"success": False, "error": "Forbidden. Export to USB is not permitted for this account."}),
            403,
        ), None
    role = str(cur.get("role") or "").strip().lower()
    verifier = None
    if role != "factory":
        _verified, verify_err = _consume_approval_verify_token("export")
        if verify_err:
            return (jsonify({"success": False, "error": verify_err}), 401), None
        # Same person who is exporting cannot approve their own export.
        exporter_un = _norm_username(cur.get("username") or cur.get("name"))
        verifier_un = _norm_username((_verified or {}).get("username") or (_verified or {}).get("name"))
        if exporter_un and verifier_un and exporter_un == verifier_un:
            _audit_self_approval_rejected(
                "export",
                _verified,
                entity_type="export",
                entity_name="USB export",
            )
            return (
                jsonify({
                    "success": False,
                    "error": "You cannot approve your own export. Another user with export approval permission must verify.",
                }),
                403,
            ), None
        verifier = _verified
    return None, verifier


def _resolve_employee_id(username: str, role: str = "") -> str:
    uname = str(username or "").strip()
    if not uname:
        return "--"
    member = data_service.get_member_by_username(uname)
    if member:
        emp = member.get("employeeId") or member.get("employee_id")
        if emp is not None and str(emp).strip():
            return str(emp).strip()
    return uname


def _export_actor_snapshot(user_dict: dict) -> dict:
    username = str(user_dict.get("username") or user_dict.get("name") or "").strip() or "--"
    role = str(user_dict.get("role") or "").strip() or "--"
    return {
        "username": username,
        "employee_id": _resolve_employee_id(username, role),
        "role": role,
    }


def _export_actor_from_verifier(verifier: dict) -> dict:
    if not verifier:
        return {}
    return _export_actor_snapshot(
        {
            "username": verifier.get("username") or verifier.get("name"),
            "role": verifier.get("role"),
        }
    )


def _stage_report_usb_export(cur, verifier, exported_report_ids):
    ids = []
    for rid in exported_report_ids or []:
        try:
            n = int(rid)
            if n > 0:
                ids.append(n)
        except (TypeError, ValueError):
            continue
    if not ids:
        return None, None, None
    export_id = secrets.token_urlsafe(16)
    exported_by = _export_actor_snapshot(cur or {})
    approved_by = _export_actor_from_verifier(verifier) if verifier else dict(exported_by)
    data_service.stage_report_export_pending(
        export_id=export_id,
        report_ids=ids,
        exported_by=exported_by,
        approved_by=approved_by,
    )
    return export_id, exported_by, approved_by


def _stage_audit_usb_export(cur, verifier, entry_ids, pdf_path=""):
    ids = []
    for eid in entry_ids or []:
        if eid is None:
            continue
        if isinstance(eid, str):
            s = eid.strip()
            if s:
                ids.append(s)
            continue
        try:
            n = int(eid)
            if n > 0:
                ids.append(str(n))
        except (TypeError, ValueError):
            s = str(eid).strip()
            if s:
                ids.append(s)
    if not ids:
        return None, None, None
    export_id = secrets.token_urlsafe(16)
    exported_by = _export_actor_snapshot(cur or {})
    approved_by = _export_actor_from_verifier(verifier) if verifier else dict(exported_by)
    audit_service.stage_audit_export_pending(
        export_id=export_id,
        entry_ids=ids,
        exported_by=exported_by,
        approved_by=approved_by,
        pdf_path=str(pdf_path or ""),
    )
    return export_id, exported_by, approved_by


def _export_identity_label(actor) -> str:
    """Print login name; include user ID only when it differs from username."""
    actor = actor or {}
    username = str(actor.get("username") or "--").strip() or "--"
    user_id = str(actor.get("employee_id") or "--").strip() or "--"
    if user_id in ("--", "") or user_id.lower() == username.lower():
        return username
    return "username {}, user ID {}".format(username, user_id)


def _export_completed_detail(exported_by, approved_by, what):
    """Who exported, who approved, with username and user ID, and what left the instrument."""
    return "exported by {} | approved by {} | {}".format(
        _export_identity_label(exported_by),
        _export_identity_label(approved_by),
        what,
    )


def _log_export_completed_audit(cur, verifier, export_kind: str, detail: str) -> None:
    """Leaktest-style export completion: prefix kind, attribute to session user via _audit."""
    kind = str(export_kind or "Export").strip() or "Export"
    body = str(detail or "").strip()
    prefix = "{} export completed".format(kind)
    if body.lower().startswith(prefix.lower()):
        audit_detail = body
    elif body:
        audit_detail = "{} | {}".format(prefix, body)
    else:
        audit_detail = prefix
    actor = cur or {}
    if isinstance(verifier, dict) and (verifier.get("username") or verifier.get("name")):
        # Prefer verifier attribution when e-sign was used (same as leaktest USB path intent).
        actor = verifier
    _audit(
        actor.get("username") or actor.get("name"),
        actor.get("role"),
        "Export completed",
        audit_detail,
    )


def _log_audit_export_failure(cur, verifier, reason: str, extra=None) -> None:
    detail = str(reason or "Audit trail export failed").strip() or "Audit trail export failed"
    actor = cur or {}
    _audit(
        actor.get("username") or actor.get("name"),
        actor.get("role"),
        "Audit trail export failed",
        detail,
    )


def _log_reports_export_failure(cur, verifier, reason: str, report_ids=None, extra=None) -> None:
    detail = str(reason or "Reports export failed").strip() or "Reports export failed"
    actor = cur or {}
    _audit(
        actor.get("username") or actor.get("name"),
        actor.get("role"),
        "Reports export failed",
        detail,
    )


def _report_export_kind_summary(report_ids) -> str:
    counts = {}
    labels = {
        "test": "test reports",
        "validation": "validation reports",
        "calibration": "calibration reports",
    }
    for rid in report_ids or []:
        report = data_service.get_report(rid) or {}
        kind = str(report.get("type") or "report").strip().lower() or "report"
        counts[kind] = counts.get(kind, 0) + 1
    if not counts:
        return "reports"
    parts = []
    for kind in sorted(counts.keys()):
        label = labels.get(kind) or "{} reports".format(kind)
        parts.append("{} {}".format(counts[kind], label))
    return ", ".join(parts)


def _format_export_actors_detail(exported_by, approved_by):
    return "exported by {} | approved by {}".format(
        _export_identity_label(exported_by),
        _export_identity_label(approved_by),
    )


def _maybe_purge_scheduled_report_export() -> None:
    try:
        purged = data_service.run_due_report_export_purge(REPORTS_DIR)
    except Exception:
        app.logger.exception("Report export purge check failed")
        return
    if not purged:
        return
    exported = purged.get("exported_by") if isinstance(purged.get("exported_by"), dict) else {}
    approved = purged.get("approved_by") if isinstance(purged.get("approved_by"), dict) else {}
    details = "Report cycle started | Exported by: {} | Approved by: {}".format(
        _export_identity_label(exported),
        _export_identity_label(approved),
    )
    _audit(None, None, "Report cycle started", details)


def _maybe_purge_scheduled_audit_export() -> None:
    try:
        purged = audit_service.run_due_audit_export_purge()
    except Exception:
        app.logger.exception("Audit export purge check failed")
        return
    if not purged:
        return
    exported = purged.get("exported_by") if isinstance(purged.get("exported_by"), dict) else {}
    approved = purged.get("approved_by") if isinstance(purged.get("approved_by"), dict) else {}
    details = "Audit cycle started | Exported by: {} | Approved by: {}".format(
        _export_identity_label(exported),
        _export_identity_label(approved),
    )
    _audit(None, None, "Audit cycle started", details)


def _maybe_purge_scheduled_exports() -> None:
    _maybe_purge_scheduled_audit_export()
    _maybe_purge_scheduled_report_export()


# =================== DATA: AUDIT LOG ==========================


def _legacy_require_export_usb_gate_only():
    """Deprecated single-value gate; prefer _require_export_usb_and_verification_json."""
    gate, _verifier = _require_export_usb_and_verification_json()
    return gate


@app.route("/api/data/audit-log", methods=["GET"])
def get_audit_log():
    """Return audit log entries. Requires audit-view permission (Factory bypass in RBAC)."""
    try:
        cur = data_service.get_current_user()
        if not cur:
            return jsonify({"error": "Unauthorized"}), 401
        if not _session_has_internal("audit-view"):
            return jsonify({"error": "Forbidden. You do not have permission to view the audit log."}), 403

        # Only intentional UI opens send log_view=1 (dropdown backfill / refresh omit it).
        if str(request.args.get("log_view") or "").strip() == "1":
            # Leaktest parity: action only; User/Role columns hold identity (empty details).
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
        # Page enter/exit rows flooded the trail. Real actions still go through.
        if action in ("Entered screen", "Exited screen"):
            return jsonify({"ok": True, "ignored": True}), 200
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
    if action == "Reports exported":
        import re
        if details.lower().startswith("exported "):
            return details
        m = re.search(r"\bok=(\d+)", details)
        if m:
            n = int(m.group(1))
            return "Exported {} report{} to USB".format(n, "" if n == 1 else "s")
        return "Exported report(s) to USB"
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
    """Sort key: wall-clock dateTime (latest first), then timestamp/id.

    Monotonic timestamp bumps after System date change can disagree with dateTime;
    operator-facing lists must follow wall-clock like Hardness.
    """
    raw = str((entry or {}).get("dateTime") or (entry or {}).get("date_time") or "").strip()
    dt_obj = None
    if raw:
        for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                piece = raw[:19].replace("Z", "") if fmt.startswith("%Y-%m-%dT") else raw
                dt_obj = datetime.strptime(piece, fmt)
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
    eid = str((entry or {}).get("id") or "")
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
        '    <h2>' + (company or "Friability Tester") + '</h2>'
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
        batch = audit_service.stage_audit_export(entry_ids, exporter, "")
        return jsonify({
            "success": True,
            "batchId": batch.get("id"),
            "entryCount": len(entry_ids),
            "entryIds": entry_ids,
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
            "reportCount": len(report_ids),
            "reportIds": report_ids,
        }), 200
    except Exception as e:
        app.logger.exception("Error staging report export")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/audit/export", methods=["POST"])
def export_audit_trails():
    """Export filtered audit entries as a write-protected PDF on the external pendrive.

    Restricted to factory/admin roles. The PDF is the read-only "preview" format that
    replaces the previous JSON dump (which was editable).
    """
    mounted_now = None
    try:
        gate, verifier = _require_export_usb_and_verification_json()
        if gate is not None:
            return gate
        audit_gate = _require_session_internal(
            "audit-view",
            "Forbidden. You do not have permission to export audit trails.",
        )
        if audit_gate:
            return audit_gate
        cur = data_service.get_current_user()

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
            return jsonify({"success": False, "error": "Multiple pendrives detected. Choose one.", "devices": devices, "code": "MULTIPLE_PENDRIVES"}), 409
        if err:
            return jsonify({"success": False, "error": err, "devices": devices}), 400
        export_dir.mkdir(parents=True, exist_ok=True)

        entries = _prepare_audit_entries_for_display(audit_service.list_entries(filters))
        try:
            factory = data_service.get_factory_settings() or {}
        except Exception:
            factory = {}
        html = _build_audit_trail_html(entries, filters, factory)
        timestamp = time.strftime("%Y-%m-%d_%H%M%S", time.localtime())
        out_path = export_dir / "audit_trail_{}.pdf".format(timestamp)
        pdf_generator.render_html_to_pdf(html, out_path)
        try:
            os.chmod(out_path, 0o444)
        except OSError:
            pass

        unmount_detail = None
        if mounted_now and not export_path:
            power_off = bool(data.get("power_off") or False)
            unmount_detail = usb_export.sync_and_unmount_pendrive(mounted_now, power_off=power_off)

        entry_ids = []
        for e in entries or []:
            if isinstance(e, dict) and e.get("id") is not None:
                entry_ids.append(e.get("id"))
        export_id, exported_by, approved_by = _stage_audit_usb_export(
            cur, verifier, entry_ids, pdf_path=str(out_path)
        )
        # Success audit deferred until operator verifies USB copy via /api/audit/export/confirm.
        return jsonify({
            "success": True,
            "path": str(out_path),
            "export_directory": str(export_dir),
            "format": "pdf",
            "entries": len(entries),
            "unmount_detail": unmount_detail,
            "export_id": export_id,
            "entries_staged": len(entry_ids) if export_id else 0,
            "retentionNote": "After you verify the USB copy, exported audit rows are purged from this device after 24 hours.",
        }), 200
    except Exception as e:
        if mounted_now:
            try:
                usb_export.sync_and_unmount_pendrive(mounted_now, power_off=False)
            except Exception:
                pass
        app.logger.exception("Error exporting audit trails")
        return jsonify({"success": False, "error": _friendly_export_error(e)}), 500


@app.route("/api/audit/export/confirm", methods=["POST"])
def confirm_audit_export():
    """Operator confirmed USB audit export; starts 24h retention timer."""
    try:
        _maybe_purge_scheduled_audit_export()
        cur = data_service.get_current_user()
        if not cur:
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        if not _session_has_internal("export-usb"):
            return jsonify({"success": False, "error": "Forbidden."}), 403
        data = request.get_json(force=True, silent=True) or {}
        export_id = (data.get("export_id") or "").strip()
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
                    "Operator reported USB export unsuccessful",
                    extra={"export_id": export_id or "", "rejected": bool(rejected)},
                )
            except Exception:
                try:
                    _audit(
                        cur.get("username") or cur.get("name"),
                        cur.get("role"),
                        "Audit trail export failed",
                        "Operator reported USB export unsuccessful",
                    )
                except Exception:
                    app.logger.exception("Failed writing audit export failure row")
            return jsonify({"success": True, "verified": False, "scheduled": False, "retry": True}), 200
        if not export_id:
            return jsonify({"success": False, "error": "Missing export_id"}), 400
        scheduled = audit_service.confirm_audit_export_verified(export_id)
        if not scheduled:
            return jsonify({"success": False, "error": "Export session expired or invalid. Export again."}), 400
        n_entries = len(scheduled.get("entry_ids") or [])
        approved = scheduled.get("approved_by") if isinstance(scheduled.get("approved_by"), dict) else {}
        verifier = None
        if approved.get("username") or approved.get("name"):
            verifier = {
                "username": approved.get("username"),
                "role": approved.get("role"),
                "name": approved.get("name"),
            }
        detail = "Audit trail export successful | {} entries scheduled for removal after 24 hours".format(
            n_entries
        )
        try:
            _log_export_completed_audit(cur, verifier, "Audit trail", detail)
        except Exception:
            _audit(
                cur.get("username") or cur.get("name"),
                cur.get("role"),
                "Export completed",
                detail,
            )
        return jsonify({
            "success": True,
            "verified": True,
            "scheduled": True,
            "purge_at_ms": int(scheduled.get("purge_at_ms") or 0),
            "entries_scheduled": len(scheduled.get("entry_ids") or []),
        }), 200
    except Exception as e:
        app.logger.exception("Error confirming audit export")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/reports/export/confirm", methods=["POST"])
def confirm_report_export():
    """Operator confirmed USB report export; starts 24h retention timer."""
    try:
        _maybe_purge_scheduled_report_export()
        cur = data_service.get_current_user()
        if not cur:
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        if not _session_has_internal("export-usb"):
            return jsonify({"success": False, "error": "Forbidden."}), 403
        data = request.get_json(force=True, silent=True) or {}
        export_id = (data.get("export_id") or "").strip()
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
                    "Operator reported USB export unsuccessful",
                    extra={"export_id": export_id or "", "rejected": bool(rejected)},
                )
            except Exception:
                try:
                    _audit(
                        cur.get("username") or cur.get("name"),
                        cur.get("role"),
                        "Reports export failed",
                        "Operator reported USB export unsuccessful",
                    )
                except Exception:
                    app.logger.exception("Failed writing report export failure row")
            return jsonify({"success": True, "verified": False, "scheduled": False, "retry": True}), 200
        if not export_id:
            return jsonify({"success": False, "error": "Missing export_id"}), 400
        scheduled = data_service.confirm_report_export_verified(export_id)
        if not scheduled:
            return jsonify({"success": False, "error": "Export session expired or invalid. Export again."}), 400
        n_reports = len(scheduled.get("report_ids") or [])
        approved = scheduled.get("approved_by") if isinstance(scheduled.get("approved_by"), dict) else {}
        verifier = None
        if approved.get("username") or approved.get("name"):
            verifier = {
                "username": approved.get("username"),
                "role": approved.get("role"),
                "name": approved.get("name"),
            }
        detail = "Report export successful | {} report(s) scheduled for removal after 24 hours".format(
            n_reports
        )
        try:
            _log_export_completed_audit(cur, verifier, "Report", detail)
        except Exception:
            _audit(
                cur.get("username") or cur.get("name"),
                cur.get("role"),
                "Export completed",
                detail,
            )
        return jsonify({
            "success": True,
            "verified": True,
            "scheduled": True,
            "purge_at_ms": int(scheduled.get("purge_at_ms") or 0),
            "reports_scheduled": len(scheduled.get("report_ids") or []),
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

    
# =================== REPORTS PREVIEW / EXPORT ==========================


@app.route("/api/reports/<int:report_id>/preview", methods=["GET"])
def get_report_preview(report_id):
    try:
        gate = _require_any_session_internal(
            [
                "reports-view",
                "recipe-test",
                "validation-test",
                "test-report-approve",
                "validation-report-approve",
            ],
            "Forbidden. You do not have permission to view reports.",
        )
        if gate:
            return gate
        report = data_service.get_report(report_id)
        if not report:
            return jsonify({"error": "Report not found"}), 404
        # Background poll/refresh uses silent=1 to avoid flooding the audit trail.
        silent = str(request.args.get("silent") or "").strip() in ("1", "true", "yes")
        if not silent:
            rtype = (report.get("type") or "").strip().lower() or "report"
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
    report_id: int,
    write_audit: bool = True,
    *,
    timestamp_kind: Optional[str] = None,
) -> bool:
    """Render report PDF from A4 plain-text layout (same as dot-matrix print). Overwrites any existing file.

    timestamp_kind=None → no Printed/Exported footer (preview/storage).
    timestamp_kind='printed'|'exported' → footer stamped at generation time.
    """
    report = data_service.get_report(report_id)
    if not report:
        return False
    if not _report_pdf_status_allowed(report):
        _remove_report_pdf_file(report_id)
        return False
    try:
        # CFR 21: always use server A4 text formatter (====, ----, ****), never UI preview HTML.
        include_ts = bool(timestamp_kind)
        html = report_service.build_report_pdf_html(
            report,
            include_printed_timestamp=include_ts,
            timestamp_kind=(timestamp_kind or "printed"),
            printed_by=_session_printed_by() if include_ts else None,
        )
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
    pendrive cleanly, so we surface a single instruction.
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
    return "Failed to export. Please format the pendrive (FAT32 or exFAT) and try again."


@app.route("/api/reports/<int:report_id>/pdf", methods=["POST"])
def save_report_pdf(report_id):
    """Render report PDF from A4 plain-text layout (same as dot-matrix print).

    Body is optional (legacy ``html`` field is ignored).
    """
    try:
        gate = _require_session_internal("reports-view", "Forbidden. You do not have permission to view reports.")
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
        # Stamp Printed By / Printed Date-Time of the user downloading the PDF.
        if not _generate_report_pdf_file(
            report_id, write_audit=True, timestamp_kind="printed"
        ):
            return jsonify({"success": False, "error": "PDF generation failed"}), 500
        out_path = _report_pdf_path(report_id)
        return jsonify({"success": True, "path": str(out_path), "size_bytes": out_path.stat().st_size}), 200
    except Exception as e:
        app.logger.exception("Error rendering report PDF")
        return jsonify({"success": False, "error": str(e)}), 500



def _udisks2_active() -> bool:
    """True when udisks2 can serve mounts for USB export.

    udisks2 is Type=dbus: systemd often reports inactive(dead) until activated.
    Nudge via ``udisksctl status`` / ``systemctl start`` then re-check so export
    is not blocked by a false negative on a healthy D-Bus unit.
    """
    def _is_active() -> bool:
        try:
            proc = subprocess.run(
                ["systemctl", "is-active", "--quiet", "udisks2.service"],
                capture_output=True,
                timeout=5,
                check=False,
            )
            return proc.returncode == 0
        except Exception:
            return False

    if _is_active():
        return True
    try:
        subprocess.run(
            ["udisksctl", "status"],
            capture_output=True,
            timeout=8,
            check=False,
        )
    except Exception:
        pass
    if _is_active():
        return True
    try:
        subprocess.run(
            ["sudo", "-n", "systemctl", "start", "udisks2.service"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except Exception:
        pass
    try:
        subprocess.run(
            ["systemctl", "start", "udisks2.service"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except Exception:
        pass
    return _is_active()


def _resolve_export_destination(device_path, requested_export_path):
    """Pick the destination directory on the external pendrive.

    Returns (pathlib.Path | None, error_str, devices_list, mounted_now_device_path | None).
    The caller may unmount mounted_now_device_path after writing.
    """
    if requested_export_path:
        # Caller forced a path (typically used by dev). No mount magic.
        return pathlib.Path(requested_export_path), None, [], None
    devices = usb_export.list_external_pendrives()
    if not devices:
        summary = ""
        try:
            summary = usb_export.summarize_block_devices_for_log()
        except Exception:
            summary = ""
        udisks_ok = _udisks2_active()
        app.logger.warning(
            "USB export: no external pendrive listed (udisks2_active=%s). block devices: %s",
            udisks_ok,
            summary or "(unavailable)",
        )
        if not udisks_ok:
            return (
                None,
                "USB disk service (udisks2) is not running. Restart the instrument and try again.",
                [],
                None,
            )
        return (
            None,
            "No exportable USB found. Connect a FAT32/exFAT pendrive and try again.",
            [],
            None,
        )
    if device_path:
        match = next((d for d in devices if d.get("path") == device_path), None)
        if not match:
            return None, "Selected pendrive '{}' is no longer connected.".format(device_path), devices, None
        chosen = match
    elif len(devices) == 1:
        chosen = devices[0]
    else:
        return None, "MULTIPLE_PENDRIVES", devices, None
    mounted_now = None
    if not chosen.get("mounted") or not chosen.get("mountpoint"):
        if not _udisks2_active():
            app.logger.warning("USB export: udisks2 inactive before mount of %s", chosen.get("path"))
            return (
                None,
                "USB disk service (udisks2) is not running. Restart the instrument and try again.",
                devices,
                None,
            )
        mount_res = usb_export.ensure_pendrive_mounted(chosen["path"])
        if not mount_res.get("ok"):
            raw = mount_res.get("error") or mount_res.get("raw") or "unknown"
            app.logger.warning(
                "USB export: mount failed for %s: %s",
                chosen.get("path"),
                raw,
            )
            return (
                None,
                "Could not mount {}: {}".format(chosen["path"], raw),
                devices,
                None,
            )
        chosen["mountpoint"] = mount_res.get("mountpoint")
        if not mount_res.get("already_mounted"):
            mounted_now = chosen["path"]
    mountpoint = chosen.get("mountpoint")
    if not mountpoint:
        return None, "Pendrive {} reported no mountpoint.".format(chosen.get("path")), devices, mounted_now
    subfolder_rel = usb_export.export_subfolder_name(EXPORT_SUBFOLDER)
    export_dir = pathlib.Path(mountpoint) / subfolder_rel
    return export_dir, None, devices, mounted_now


@app.route("/api/reports/export", methods=["POST"])
def export_reports():
    """Export selected reports (PDFs) to the connected external pendrive.

    Body:
      report_ids:        [int, ...]                       (required)
      device_path:       "/dev/sdb1"                      (optional; required if multiple pendrives)
      export_path:       "/abs/path"                      (optional; override mount detection for dev)

    PDFs are generated server-side from the A4 plain-text layout (same as dot-matrix print).

    Returns 409 with `devices` list when multiple pendrives are connected and none chosen.
    """
    mounted_now = None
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
            return jsonify({"success": False, "error": "No report IDs provided"}), 400
        gate, verifier = _require_export_usb_and_verification_json()
        if gate is not None:
            return gate
        cur = data_service.get_current_user()
        device_path = (data.get("device_path") or "").strip() or None
        requested_export_path = (data.get("export_path") or "").strip() or None

        # Regenerate PDFs from A4 plain-text layout (same as dot-matrix print).
        generated = []
        missing = []
        for rid in report_ids:
            report = data_service.get_report(rid) or {}
            if _report_requires_approval(report):
                st = str(report.get("reportApprovalStatus") or "").strip().lower()
                if st == "pending":
                    missing.append(rid)
                    continue
            if _generate_report_pdf_file(rid, timestamp_kind="exported"):
                generated.append(rid)
            else:
                missing.append(rid)
        if missing:
            return jsonify({
                "success": False,
                "error": (
                    "PDF unavailable for report(s): {}. Approve the report first, "
                    "or ensure aborted reports were saved correctly."
                ).format(", ".join(str(i) for i in missing)),
                "missing_pdfs": missing,
            }), 400

        export_dir, err, devices, mounted_now = _resolve_export_destination(device_path, requested_export_path)
        if err == "MULTIPLE_PENDRIVES":
            return jsonify({"success": False, "error": "Multiple pendrives detected. Choose one.", "devices": devices, "code": "MULTIPLE_PENDRIVES"}), 409
        if err:
            return jsonify({"success": False, "error": err, "devices": devices}), 400

        for rid in report_ids:
            blocked = _check_report_approved_for_print_export(report_id=rid)
            if blocked is not None:
                return blocked

        export_dir.mkdir(parents=True, exist_ok=True)

        exported_files = []
        exported_report_ids = []
        failed = []
        for rid in report_ids:
            src = _report_pdf_path(rid)
            if not src.exists():
                failed.append({"id": rid, "error": "PDF missing"})
                continue
            report = data_service.get_report(rid) or {}
            recipe = report.get("recipe") if isinstance(report.get("recipe"), dict) else {}
            product = (recipe.get("productName") or report.get("name") or "report")
            safe_name = "".join(c for c in str(product) if c.isalnum() or c in "-_") or "report"
            ts_raw = str(report.get("createdAt") or "")
            safe_ts = "".join(c for c in ts_raw if c.isalnum() or c in "-_.T") or "ts"
            dest = export_dir / "{}_{}_{}.pdf".format(safe_name, rid, safe_ts)
            try:
                with open(src, "rb") as fin, open(dest, "wb") as fout:
                    while True:
                        chunk = fin.read(1024 * 1024)
                        if not chunk:
                            break
                        fout.write(chunk)
                exported_files.append(str(dest))
                exported_report_ids.append(int(rid))
            except Exception as e:
                failed.append({"id": rid, "error": str(e)})

        # Best-effort sync + unmount (only if we mounted it here).
        # Default is power_off=False so repeat exports don't require re-plugging.
        unmount_detail = None
        if mounted_now and not requested_export_path:
            power_off = bool(data.get("power_off") or False)
            unmount_detail = usb_export.sync_and_unmount_pendrive(mounted_now, power_off=power_off)

        ok_count = len(exported_files)
        export_id = None
        if exported_report_ids:
            export_id, exported_by, approved_by = _stage_report_usb_export(cur, verifier, exported_report_ids)
            actors = _format_export_actors_detail(exported_by, approved_by)
            ids_label = ", ".join(str(i) for i in exported_report_ids)
            audit_detail = "Exported {} report{} to USB (ids: {}) | {}".format(
                ok_count, "" if ok_count == 1 else "s", ids_label, actors
            )
        else:
            audit_detail = "Exported {} report{} to USB".format(
                ok_count, "" if ok_count == 1 else "s"
            )
        _audit(
            cur.get("username") or cur.get("name") if cur else None,
            cur.get("role") if cur else None,
            "Reports exported",
            audit_detail,
        )
        return jsonify({
            "success": (len(failed) == 0),
            "count": len(exported_files),
            "exported_files": exported_files,
            "failed": failed,
            "export_directory": str(export_dir),
            "generated_pdfs_now": generated,
            "unmount_detail": unmount_detail,
            "device_path": device_path or (devices[0]["path"] if len(devices) == 1 else None),
            "export_id": export_id,
            "reports_staged": len(exported_report_ids),
        }), 200
    except Exception as e:
        if mounted_now:
            try:
                usb_export.sync_and_unmount_pendrive(mounted_now, power_off=False)
            except Exception:
                pass
        app.logger.exception("Error exporting reports")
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
    raw_ids = data.get("report_ids", [])
    report_ids = []
    for rid in raw_ids:
        try:
            report_ids.append(int(rid))
        except (TypeError, ValueError):
            continue
    if not report_ids:
        return jsonify({"success": False, "error": "No report IDs provided"}), 400
    device_path = (data.get("device_path") or "").strip() or None
    requested_export_path = (data.get("export_path") or "").strip() or None
    power_off = bool(data.get("power_off") or False)

    gate, verifier = _require_export_usb_and_verification_json()
    if gate is not None:
        return gate
    cur = data_service.get_current_user()
    for rid in report_ids:
        blocked = _check_report_approved_for_print_export(report_id=rid)
        if blocked is not None:
            return blocked

    def _emit(obj):
        return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")

    def gen():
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
                yield _emit({"event": "error", "code": "MULTIPLE_PENDRIVES",
                             "message": "Multiple pendrives detected. Choose one.",
                             "devices": devices})
                return
            if err:
                yield _emit({"event": "error", "message": _friendly_export_error(err), "devices": devices})
                return
            result["export_directory"] = str(export_dir)
            result["device_path"] = device_path or (devices[0]["path"] if devices and len(devices) == 1 else None)

            yield _emit({"event": "stage", "stage": "mount", "percent": 10,
                         "message": "Mounted pendrive. Preparing files..."})

            try:
                export_dir.mkdir(parents=True, exist_ok=True)
            except OSError as oe:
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
                if not _generate_report_pdf_file(rid, timestamp_kind="exported"):
                    result["failed"].append({"id": rid, "reason": "render"})
                    yield _emit({"event": "report", "current": i, "total": total,
                                 "percent": int(next_progress_at), "id": rid,
                                 "status": "failed"})
                    continue

                # 2) Copy to pendrive destination.
                recipe = report.get("recipe") if isinstance(report.get("recipe"), dict) else {}
                product = recipe.get("productName") or report.get("name") or "report"
                safe_name = "".join(c for c in str(product) if c.isalnum() or c in "-_") or "report"
                ts_raw = str(report.get("createdAt") or "")
                safe_ts = "".join(c for c in ts_raw if c.isalnum() or c in "-_.T") or "ts"
                dest = export_dir / "{}_{}_{}.pdf".format(safe_name, rid, safe_ts)
                yield _emit({"event": "report", "current": i, "total": total,
                             "percent": int(this_progress_at + per_report_pct * 0.7), "id": rid,
                             "status": "copying",
                             "message": "Writing report {} of {} to pendrive...".format(i, total)})
                try:
                    pdf_generator._copy_to_destination(pdf_src, dest)  # robust chunked copy
                    result["exported_files"].append(str(dest))
                    result["exported_report_ids"].append(int(rid))
                    result["count"] += 1
                    yield _emit({"event": "report", "current": i, "total": total,
                                 "percent": int(next_progress_at), "id": rid,
                                 "status": "copied", "file": str(dest)})
                except Exception as e:
                    app.logger.warning("[EXPORT-STREAM] Copy failed for %s: %s", rid, e)
                    result["failed"].append({"id": rid, "reason": "copy"})
                    yield _emit({"event": "report", "current": i, "total": total,
                                 "percent": int(next_progress_at), "id": rid,
                                 "status": "failed"})

            yield _emit({"event": "stage", "stage": "unmount", "percent": 95,
                         "message": "Syncing and unmounting pendrive..."})
            unmount_detail = None
            if mounted_now and not requested_export_path:
                unmount_detail = usb_export.sync_and_unmount_pendrive(mounted_now, power_off=power_off)
                mounted_now = None

            ok_count = result["count"]
            export_id = None
            if result["exported_report_ids"]:
                export_id, exported_by, approved_by = _stage_report_usb_export(
                    cur, verifier, result["exported_report_ids"]
                )
                actors = _format_export_actors_detail(exported_by, approved_by)
                ids_label = ", ".join(str(i) for i in result["exported_report_ids"])
                audit_detail = "Exported {} report{} to USB (ids: {}) | {}".format(
                    ok_count, "" if ok_count == 1 else "s", ids_label, actors
                )
            else:
                audit_detail = "Exported {} report{} to USB".format(
                    ok_count, "" if ok_count == 1 else "s"
                )
            _audit(
                cur.get("username") or cur.get("name") if cur else None,
                cur.get("role") if cur else None,
                "Reports exported",
                audit_detail,
            )

            result["ok"] = (len(result["failed"]) == 0 and result["count"] > 0)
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
                "export_id": export_id,
                "reports_staged": len(result["exported_report_ids"]),
            })
        except Exception as e:
            app.logger.exception("[EXPORT-STREAM] Unexpected failure")
            try:
                yield _emit({"event": "error", "message": _friendly_export_error(e)})
            except Exception:
                pass
        finally:
            # Best-effort unmount on early exit.
            if mounted_now and not requested_export_path:
                try:
                    usb_export.sync_and_unmount_pendrive(mounted_now, power_off=False)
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
                pb = _session_printed_by()
                report_data = dict(report_data)
                report_data["printedBy"] = pb
                result = print_service.print_a4_report(report_data, printed_by=pb)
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
        pb = _session_printed_by()
        report_data = dict(report_data)
        report_data["printedBy"] = pb
        result = print_service.print_a4_report(report_data, printed_by=pb)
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
                pb = _session_printed_by()
                report_data = dict(report_data)
                report_data["printedBy"] = pb
                result = print_service.print_thermal_report(report_data, printed_by=pb)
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
        pb = _session_printed_by()
        report_data = dict(report_data)
        report_data["printedBy"] = pb
        result = print_service.print_thermal_report(report_data, printed_by=pb)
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


@app.route("/api/hardware/stream", methods=["GET"])
def hardware_stream():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    return hardware_service.start_sse_stream()


@app.route("/api/hardware/log", methods=["GET"])
def hardware_log_read():
    """Return tail of ESP↔Pi communication log for mapping / debug."""
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    try:
        max_lines = int(request.args.get("lines", 500))
    except (TypeError, ValueError):
        max_lines = 500
    return jsonify(hardware_service.get_uart_log_tail(max_lines=max_lines))


@app.route("/api/hardware/log/reset", methods=["POST"])
def hardware_log_reset():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    result = hardware_service.reset_uart_log(reason="ui_refresh")
    code = 200 if result.get("ok") else 500
    return jsonify(result), code


@app.route("/api/hardware/command", methods=["POST"])
def hardware_command():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    data = request.get_json(force=True, silent=True) or {}
    cmd = data.get("command", "")
    if not cmd:
        return jsonify({"error": "No command provided"}), 400
    result = hardware_service.send_command(cmd)
    c = str(cmd).strip()
    if len(c) > 120:
        c = c[:117] + "…"
    return jsonify(result)


@app.route("/api/hardware/status", methods=["GET"])
def hardware_status():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test", "calibration-menu"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    result = hardware_service.cmd_status()
    return jsonify(result)


@app.route("/api/hardware/calibrate/tare", methods=["POST"])
def calibrate_tare():
    return jsonify({"ok": False, "error": "Tare command is not supported by current ESP firmware"}), 400




@app.route("/api/hardware/friability/start", methods=["POST"])
def friability_start():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test"],
        "Forbidden. You do not have permission to run hardware tests.",
    )
    if gate:
        return gate
    data = request.get_json(force=True, silent=True) or {}
    rpm = data.get("rpm", 25)
    mode = str(data.get("mode") or "start").strip().lower()
    if mode in ("val", "validation"):
        result = hardware_service.cmd_start_validation(rpm)
    else:
        result = hardware_service.cmd_start_friability(rpm)
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/hardware/friability/pause", methods=["POST"])
def friability_pause():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test"],
        "Forbidden. You do not have permission to run hardware tests.",
    )
    if gate:
        return gate
    result = hardware_service.cmd_pause_friability()
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/hardware/friability/resume", methods=["POST"])
def friability_resume():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test"],
        "Forbidden. You do not have permission to run hardware tests.",
    )
    if gate:
        return gate
    result = hardware_service.cmd_resume_friability()
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/hardware/friability/live", methods=["GET"])
def friability_live():
    """Latest rotation count and RPM parsed from ESP stream."""
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test"],
        "Forbidden. You do not have permission to run hardware tests.",
    )
    if gate:
        return gate
    state = hardware_service.get_live_state()
    return jsonify({"ok": True, **state})


@app.route("/api/hardware/friability/stop", methods=["POST"])
def friability_stop():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test", "validation-test"],
        "Forbidden. You do not have permission to run hardware tests.",
    )
    if gate:
        return gate
    return jsonify(hardware_service.cmd_stop_friability())


@app.route("/api/hardware/friability/initialise", methods=["POST"])
@app.route("/api/hardware/friability/initialize", methods=["POST"])
def friability_initialise():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test"],
        "Forbidden. You do not have permission to run hardware tests.",
    )
    if gate:
        return gate
    result = hardware_service.cmd_initialise()
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/hardware/friability/dispense", methods=["POST"])
def friability_dispense():
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test"],
        "Forbidden. You do not have permission to run hardware tests.",
    )
    if gate:
        return gate
    result = hardware_service.cmd_dispense()
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/hardware/validation/load/start", methods=["POST"])
def validation_load_start():
    """Deprecated — use /api/hardware/friability/start with mode validation."""
    gate = _require_session_internal("validation-test", "Forbidden. You do not have permission to run validation.")
    if gate:
        return gate
    data = request.get_json(force=True, silent=True) or {}
    rpm = data.get("rpm", 25)
    result = hardware_service.cmd_start_validation(rpm)
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/hardware/validation/load/stop", methods=["POST"])
def validation_load_stop():
    """Deprecated — use /api/hardware/friability/stop."""
    gate = _require_session_internal("validation-test", "Forbidden. You do not have permission to run validation.")
    if gate:
        return gate
    return jsonify(hardware_service.cmd_stop_friability())


@app.route("/api/hardware/validation/rpm", methods=["GET"])
def validation_current_rpm():
    """Deprecated — RPM is derived from rotation timing on the client."""
    gate = _require_session_internal("validation-test", "Forbidden. You do not have permission to run validation.")
    if gate:
        return gate
    return jsonify({"ok": True, "rpm": None, "deprecated": True}), 200


@app.route("/api/hardware/adapter/check", methods=["POST"])
def hardware_check_adapter():
    """Deprecated — Friability has no adapter pre-check."""
    gate = _require_any_session_internal(
        ["validation-test", "quick-test", "recipe-test"],
        "Forbidden. You do not have permission to use hardware controls.",
    )
    if gate:
        return gate
    return jsonify({"ok": False, "error": "adapter_check_not_supported", "deprecated": True}), 410


@app.route("/api/hardware/tap/start", methods=["POST"])
def hardware_tap_start():
    """Deprecated — Tap Density commands are not used on the Friability kiosk."""
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test"],
        "Forbidden. You do not have permission to run tests.",
    )
    if gate:
        return gate
    return jsonify({"ok": False, "error": "tap_commands_not_supported", "deprecated": True}), 410


@app.route("/api/hardware/tap/stop", methods=["POST"])
def hardware_tap_stop():
    """Deprecated — use /api/hardware/friability/stop."""
    gate = _require_any_session_internal(
        ["quick-test", "recipe-test"],
        "Forbidden. You do not have permission to run tests.",
    )
    if gate:
        return gate
    return jsonify(hardware_service.cmd_stop_friability())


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
        enable_flow = bool(payload.get("enableFlow"))
        if status != "active" and not (enable_flow and status == "disabled"):
            _audit_event(action="Biometric enroll", outcome="denied", entity_type="member", entity_id=member.get("id"), entity_name=username, details="Member account is not active", target_user=username, before=before_member)
            return jsonify({"ok": False, "error": "Member account is not active"}), 403
        template_id_raw = payload.get("templateId")
        if template_id_raw is None and member.get("fingerprintTemplateId") is not None:
            try:
                template_id = int(member.get("fingerprintTemplateId"))
            except (TypeError, ValueError):
                template_id = data_service.get_next_fingerprint_template_id()
        elif template_id_raw is None:
            template_id = data_service.get_next_fingerprint_template_id()
        else:
            template_id = int(template_id_raw)
        timeout_sec = float(payload.get("captureTimeoutSec") or BIOMETRIC_ENROLL_TIMEOUT_SEC)
        enrolled = biometric_service.enroll(template_id, capture_timeout_sec=timeout_sec)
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




def _clear_all_enroll_sessions():
    with _enroll_sessions_lock:
        _enroll_sessions.clear()
    try:
        biometric_service.request_cancel()
    except Exception:
        pass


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
        if bool(payload.get("draftEnroll")) and member:
            return jsonify({"ok": False, "error": "Username already exists"}), 409
        draft_enroll = bool(payload.get("draftEnroll")) and not member
        enable_flow = bool(payload.get("enableFlow"))
        if not member and not draft_enroll:
            return jsonify({"ok": False, "error": "Member not found for the provided username"}), 404
        if member:
            status = str(member.get("status") or "active").strip().lower()
            # Enable UI keeps the account disabled until enroll/skip commits.
            if status != "active" and not (enable_flow and status == "disabled"):
                return jsonify({"ok": False, "error": "Member account is not active"}), 403
            before_member = dict(member)
        else:
            before_member = {}
        timeout_sec = float(payload.get("captureTimeoutSec") or BIOMETRIC_ENROLL_TIMEOUT_SEC)

        if step == 1:
            template_id_raw = payload.get("templateId")
            if template_id_raw is None and member and member.get("fingerprintTemplateId") is not None:
                # Re-enroll over the preserved template slot (disable no longer clears it).
                try:
                    template_id = int(member.get("fingerprintTemplateId"))
                except (TypeError, ValueError):
                    template_id = data_service.get_next_fingerprint_template_id()
            elif template_id_raw is None:
                template_id = data_service.get_next_fingerprint_template_id()
            else:
                template_id = int(template_id_raw)
            captured = biometric_service.capture_enroll_finger(0x01, timeout_sec=timeout_sec)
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

        captured = biometric_service.capture_enroll_finger(0x02, timeout_sec=timeout_sec)
        if not captured.get("ok"):
            _clear_enroll_session(username)
            return jsonify(captured), 400

        finalized = biometric_service.finalize_enroll(template_id)
        _clear_enroll_session(username)
        if not finalized.get("ok"):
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
                    extra={"templateId": template_id},
                )
            return jsonify(finalized), 400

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


@app.route("/api/biometric/cancel", methods=["POST"])
def biometric_cancel():
    try:
        biometric_service.request_cancel()
        return jsonify({"ok": True}), 200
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
    # Capture epoch before the jump so pending USB-export purge timers keep their
    # remaining retention instead of firing "Report/Audit cycle started" early.
    try:
        prev_epoch_ms = int(datetime.fromisoformat(prev_raw.replace("Z", "")).timestamp() * 1000) if prev_raw else None
    except Exception:
        prev_epoch_ms = None
    if prev_epoch_ms is None:
        prev_epoch_ms = int(time.time() * 1000)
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
    try:
        new_epoch_ms = int(datetime.fromisoformat(new_raw.replace("Z", "")).timestamp() * 1000)
    except Exception:
        new_epoch_ms = int(dt_obj.timestamp() * 1000)
    delta_ms = int(new_epoch_ms) - int(prev_epoch_ms)
    if delta_ms != 0:
        try:
            data_service.shift_report_export_purge_schedule(delta_ms)
        except Exception:
            app.logger.exception("Failed shifting report export purge schedule after clock change")
        try:
            audit_service.shift_audit_export_purge_schedule(delta_ms)
        except Exception:
            app.logger.exception("Failed shifting audit export purge schedule after clock change")
    # Re-anchor in-process monotonic audit stamps to the new wall clock. After a
    # backward jump, keeping a future _last_audit_timestamp_ms would mint more
    # corrupt high timestamp_ms values (date±1y skew) while dateTime shows the past.
    global _last_audit_timestamp_ms
    with _audit_timestamp_lock:
        _last_audit_timestamp_ms = 0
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
        dt_obj = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    except Exception:
        return jsonify({"success": False, "error": "invalid datetime"}), 400
    result = rtc_service.set_rtc_date(dt_obj)
    if result.get("success"):
        _audit(None, None, "RTC date set", dt_str)
    return jsonify(result), 200 if result.get("success") else 500


def _export_purge_loop():
    while True:
        try:
            _maybe_purge_scheduled_exports()
        except Exception:
            app.logger.exception("Export purge loop error")
        time.sleep(60)


def _start_export_purge_thread():
    t = threading.Thread(target=_export_purge_loop, daemon=True, name="export-purge")
    t.start()


if hardware_service.is_primary_kiosk_process():
    _startup_session_power_audit()
    _register_clean_shutdown_signals()
    _register_clean_shutdown_atexit()
    _start_export_purge_thread()
else:
    app.logger.warning(
        "PID %s is not the kiosk owner; skipping power-cut recovery so a live test is not auto-approved",
        os.getpid(),
    )


# =================== MAIN ==========================


if __name__ == "__main__":
    app.run(host=FLASK_HOST, port=FLASK_PORT, debug=False, threaded=True)
