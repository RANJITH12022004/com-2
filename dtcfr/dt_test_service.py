#!/usr/bin/env python3
"""
dt_test_service.py - Server-authoritative per-beaker disintegration test state machine.

States: IDLE -> PREHEAT -> READY -> AWAIT_CONFIRM -> RUNNING -> COMPLETE | ABORTED

Persists checkpoint to storage/test_run.json via data_service so power-loss recovery works.
"""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

import dt_hardware_service as hw

try:
    import data_service
except ImportError:
    data_service = None

try:
    import rtc_service
except ImportError:
    rtc_service = None

_lock = threading.Lock()
_logger = None
_audit_fn: Optional[Callable] = None
_save_report_fn: Optional[Callable] = None
_runs: Dict[int, Dict[str, Any]] = {}  # basket_id -> run state
_last_saved_reports: Dict[int, Dict[str, Any]] = {}  # basket_id -> last auto-saved report
_watchdog_started = False
# Gate persist-clear until app finishes unclean-shutdown / checkpoint recovery.
# Otherwise the watchdog can wipe test_run.json before startup recovery reads it.
_persist_enabled = False

STATES = ("IDLE", "PREHEAT", "READY", "AWAIT_CONFIRM", "RUNNING", "STOPPING", "COMPLETE", "ABORTED")
# Power-cut reports are required only after ESP start (RUNNING). Preheat/ready
# must not leave a mid-test checkpoint that fabricates a zero-duration report.
ACTIVE_CHECKPOINT_STATES = ("RUNNING",)


def _fmt_duration_min(val) -> str:
    """Truncate duration minutes to 2 decimal places for audit details (never raw float noise)."""
    try:
        x = float(val)
    except (TypeError, ValueError):
        return "--"
    x = math.trunc(x * 100) / 100.0
    return "{:.2f}".format(x)


def init(logger=None, audit_fn: Optional[Callable] = None, save_report_fn: Optional[Callable] = None) -> None:
    global _logger, _audit_fn, _save_report_fn, _watchdog_started
    _logger = logger
    _audit_fn = audit_fn
    if save_report_fn is not None:
        _save_report_fn = save_report_fn
    # Do not start the watchdog here — app must call start_watchdog() after
    # power-loss checkpoint recovery, or mid-run test_run.json is deleted first.


def enable_persist() -> None:
    """Allow checkpoint writes/clears after startup recovery has finished."""
    global _persist_enabled
    _persist_enabled = True


def start_watchdog() -> None:
    """Start the DT watchdog after power-loss recovery has consumed any checkpoint."""
    global _watchdog_started
    enable_persist()
    if not _watchdog_started:
        _watchdog_started = True
        threading.Thread(target=_watchdog_loop, daemon=True, name="dt-test-watchdog").start()


def _now_iso() -> str:
    """Device wall-clock ISO (naive local RTC) — matches report completedAt / audits."""
    if rtc_service is not None:
        try:
            dt = rtc_service.read_rtc_wall_datetime()
            if dt is not None:
                return dt.strftime("%Y-%m-%dT%H:%M:%S")
        except Exception:
            pass
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _parse_wall_ts(value: Any) -> Optional[datetime]:
    """Parse stored timestamps (UTC-Z or naive local) into naive local wall time."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.astimezone().replace(tzinfo=None)
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            return dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _format_wall_ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _elapsed_seconds_since(started_at: Any, *, fallback: int = 0) -> int:
    start = _parse_wall_ts(started_at)
    if start is None:
        return max(0, int(fallback or 0))
    now = _parse_wall_ts(_now_iso()) or datetime.now()
    return max(0, int((now - start).total_seconds()))


def finalize_run_times_for_power_loss(run: Dict[str, Any]) -> Dict[str, Any]:
    """Stamp endedAt / duration from the last known in-test moment (not boot recovery time).

    Prefers checkpoint updatedAt / last tube tap, else startedAt + elapsedSeconds.
    """
    out = dict(run or {})
    start = _parse_wall_ts(out.get("startedAt"))
    updated = _parse_wall_ts(out.get("updatedAt"))
    elapsed = 0
    try:
        elapsed = max(0, int(out.get("elapsedSeconds") or 0))
    except (TypeError, ValueError):
        elapsed = 0

    last_hole: Optional[datetime] = None
    for ts in (out.get("holeCompletionTimestamps") or {}).values():
        t = _parse_wall_ts(ts)
        if t is not None and (last_hole is None or t > last_hole):
            last_hole = t

    end = updated or last_hole
    if start is not None and end is not None:
        wall_elapsed = max(0, int((end - start).total_seconds()))
        elapsed = max(elapsed, wall_elapsed)
    elif start is not None and elapsed > 0:
        end = start + timedelta(seconds=elapsed)
    elif start is not None and end is None:
        end = start

    if end is None:
        end = _parse_wall_ts(_now_iso()) or datetime.now()
    if start is not None and elapsed <= 0:
        elapsed = max(0, int((end - start).total_seconds()))

    if start is not None:
        out["startedAt"] = _format_wall_ts(start)
    out["endedAt"] = _format_wall_ts(end)
    out["elapsedSeconds"] = max(0, int(elapsed))
    out["updatedAt"] = out.get("updatedAt") or out["endedAt"]
    return out


def _audit(action: str, details: str = "", **extra) -> None:
    if not _audit_fn:
        return
    try:
        _audit_fn(action, details, **extra)
    except Exception:
        if _logger:
            _logger.exception("dt_test audit failed")


def _normalized_mode(mode: Any) -> str:
    return "timer" if str(mode or "manual").strip().lower() == "timer" else "manual"


def _remaining_seconds_for_timer(mode: Any, duration_minutes: Any) -> Optional[int]:
    if _normalized_mode(mode) != "timer":
        return None
    try:
        dur = float(duration_minutes)
    except (TypeError, ValueError):
        return None
    if dur <= 0:
        return None
    return int(round(dur * 60))


def _empty_run(basket: int) -> Dict[str, Any]:
    return {
        "basket": basket,
        "state": "IDLE",
        "mode": "manual",
        "setTemperature": None,
        "setDurationMinutes": None,
        "basketConfig": 6,
        "productName": "",
        "batchNumber": "",
        "arNumber": "",
        "media": None,
        "mesh": None,
        "recipeId": None,
        "recipeName": "",
        "preheatStartedAt": None,
        "readyAt": None,
        "startedAt": None,
        "endedAt": None,
        "elapsedSeconds": 0,
        "remainingSeconds": None,
        "minTemp": None,
        "maxTemp": None,
        "meanTemp": None,
        "recordedTemps": [],
        "vesselTimes": {},
        "holeCompletionTimes": {},
        "holeCompletionTimestamps": {},
        "completedHoles": {},
        "status": None,
        "aborted": False,
        "abortReason": None,
        "mock": hw.is_mock_mode(),
        "operatorName": None,
        "operatorId": None,
        "operatorUsername": None,
        "updatedAt": _now_iso(),
    }


def _checkpoint_report_from_run(run: Dict[str, Any]) -> Dict[str, Any]:
    """Build a report-shaped mid-run checkpoint entry for power-loss recovery."""
    rep = build_report_payload(run)
    basket = int(run.get("basket") or 1)
    if run.get("aborted"):
        rep["status"] = "aborted"
        rep["abortCause"] = "operator"
        rep["remarks"] = "Aborted"
        rep["aborted"] = True
    else:
        rep["status"] = "running"
    rep["_checkpointPhase"] = "running"
    rep["_dtBasket"] = basket
    return rep


def _persist() -> None:
    """Persist DT mid-run checkpoint as type=dt_checkpoint with reports[] for power-loss recovery.

    When no basket is active, clear a prior DT checkpoint. Leave classic (non-DT)
    report-shaped checkpoints untouched when DT never owned the file.
    """
    import copy

    if not data_service:
        return
    if not _persist_enabled:
        # Startup race: empty in-memory IDLE state must not erase a mid-run
        # checkpoint before app._startup_session_power_audit() recovers it.
        return
    try:
        with _lock:
            # Deep copy so beaker 1/2 tube maps never alias each other in the
            # on-disk checkpoint (shallow dict() kept shared nested refs).
            baskets = {str(k): copy.deepcopy(v) for k, v in _runs.items()}
        reports: List[Dict[str, Any]] = []
        for bkey, run in baskets.items():
            st = str(run.get("state") or "")
            if st not in ACTIVE_CHECKPOINT_STATES:
                continue
            reports.append(_checkpoint_report_from_run(run))
        if not reports:
            existing = {}
            if hasattr(data_service, "get_test_run_data"):
                existing = data_service.get_test_run_data() or {}
            if isinstance(existing, dict) and (
                str(existing.get("type") or "").strip().lower() == "dt_checkpoint"
                or isinstance(existing.get("baskets"), dict)
            ):
                if hasattr(data_service, "clear_test_run_data"):
                    data_service.clear_test_run_data()
            return
        payload = {
            "type": "dt_checkpoint",
            "updatedAt": _now_iso(),
            "mock": hw.is_mock_mode(),
            "baskets": baskets,
            "reports": reports,
        }
        if hasattr(data_service, "save_test_run_data"):
            data_service.save_test_run_data(payload)
        elif hasattr(data_service, "save_test_run"):
            data_service.save_test_run(payload)
    except Exception as e:
        if _logger:
            _logger.debug("test_run persist: %s", e)


def reset_all_runs_after_power_loss() -> None:
    """Clear in-memory basket state after unclean-shutdown recovery consumed the checkpoint."""
    with _lock:
        _runs.clear()
        _last_saved_reports.clear()
        for b in (1, 2):
            _runs[b] = _empty_run(b)
    if data_service and hasattr(data_service, "clear_test_run_data"):
        try:
            data_service.clear_test_run_data()
        except Exception:
            pass



def get_run(basket: int, *, consume_saved: bool = False) -> Dict[str, Any]:
    """Return run snapshot.

    lastSavedReport is attached when present. Pass consume_saved=True only from the
    client-facing GET so a one-shot handoff still works; internal callers (watchdog)
    must not consume it or the UI never sees the report id.
    """
    basket = int(basket)
    with _lock:
        if basket not in _runs:
            _runs[basket] = _empty_run(basket)
        out = dict(_runs[basket])
        if consume_saved:
            saved = _last_saved_reports.pop(basket, None)
        else:
            saved = _last_saved_reports.get(basket)
    if saved:
        out["savedReport"] = dict(saved) if isinstance(saved, dict) else saved
        out["lastSavedReport"] = out["savedReport"]
    return out


def clear_last_saved_report(basket: int) -> None:
    basket = int(basket)
    with _lock:
        _last_saved_reports.pop(basket, None)


def get_all_runs() -> Dict[str, Any]:
    with _lock:
        for b in (1, 2):
            if b not in _runs:
                _runs[b] = _empty_run(b)
        return {"ok": True, "mock": hw.is_mock_mode(), "baskets": {str(k): dict(v) for k, v in _runs.items()}}


def _set_state(basket: int, state: str, **fields) -> Dict[str, Any]:
    with _lock:
        if basket not in _runs:
            _runs[basket] = _empty_run(basket)
        run = _runs[basket]
        run["state"] = state
        run["updatedAt"] = _now_iso()
        run["mock"] = hw.is_mock_mode()
        for k, v in fields.items():
            run[k] = v
        out = dict(run)
    _persist()
    return out


def start_preheat(
    basket: int,
    *,
    set_temperature: float,
    mode: str = "manual",
    duration_minutes: Optional[float] = None,
    basket_config: int = 6,
    product_name: str = "",
    batch_number: str = "",
    ar_number: str = "",
    recipe_id=None,
    recipe_name: str = "",
    media: Optional[str] = None,
    mesh: Optional[str] = None,
    operator_name: str = "",
    operator_id: str = "",
    operator_username: str = "",
) -> Dict[str, Any]:
    basket = int(basket)
    if basket not in (1, 2):
        return {"ok": False, "error": "basket must be 1 or 2"}
    mode = str(mode or "manual").strip().lower()
    if mode not in ("manual", "timer"):
        return {"ok": False, "error": "mode must be manual or timer"}
    try:
        temp = float(set_temperature)
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid setTemperature"}
    if temp < 20 or temp > 55:
        return {"ok": False, "error": "setTemperature must be 20-55°C"}
    try:
        cfg = int(basket_config)
    except (TypeError, ValueError):
        cfg = 6
    if cfg not in (1, 3, 6):
        return {"ok": False, "error": "basketConfig must be 1, 3, or 6"}

    current = get_run(basket)
    if current.get("state") in ("PREHEAT", "READY", "AWAIT_CONFIRM", "RUNNING"):
        return {"ok": False, "error": f"basket {basket} already in state {current.get('state')}"}

    clear_last_saved_report(basket)

    dur = None
    if mode == "timer":
        try:
            dur = float(duration_minutes)
            if dur <= 0:
                return {"ok": False, "error": "duration_minutes required for timer mode"}
        except (TypeError, ValueError):
            return {"ok": False, "error": "duration_minutes required for timer mode"}

    # Shared bath: claim ownership; reject if another basket holds a different setpoint
    owner = f"basket{basket}"
    hw_result = hw.request_bath(owner, temp)
    if not hw_result.get("ok"):
        err = hw_result.get("error") or hw_result.get("code") or "preheat failed"
        return {
            "ok": False,
            "error": err,
            "code": hw_result.get("code") or err,
            "message": hw_result.get("message") or err,
            "currentTemp": hw_result.get("currentTemp"),
            "owners": hw_result.get("owners"),
            "hardware": hw_result,
        }

    media_val = str(media).strip() if media is not None else None
    if media_val == "":
        media_val = None
    mesh_val = str(mesh).strip() if mesh is not None else None
    if mesh_val == "":
        mesh_val = None

    run = _set_state(
        basket,
        "PREHEAT",
        mode=mode,
        setTemperature=temp,
        setDurationMinutes=dur,
        basketConfig=cfg,
        productName=str(product_name or ""),
        batchNumber=str(batch_number or ""),
        arNumber=str(ar_number or "").strip(),
        media=media_val,
        mesh=mesh_val,
        recipeId=recipe_id,
        recipeName=str(recipe_name or product_name or ""),
        preheatStartedAt=_now_iso(),
        readyAt=None,
        startedAt=None,
        endedAt=None,
        elapsedSeconds=0,
        remainingSeconds=_remaining_seconds_for_timer(mode, dur),
        minTemp=None,
        maxTemp=None,
        meanTemp=None,
        recordedTemps=[],
        vesselTimes={},
        holeCompletionTimes={},
        holeCompletionTimestamps={},
        completedHoles={},
        status=None,
        aborted=False,
        abortReason=None,
        operatorName=operator_name,
        operatorId=operator_id,
        operatorUsername=operator_username,
    )
    product = product_name or run.get("productName") or run.get("recipeName") or "--"
    batch = batch_number or run.get("batchNumber") or "--"
    _audit(
        "Test preheat started",
        f"Beaker {basket} | product {product} | batch {batch} | setpoint {temp}°C | mode {mode}"
        + (f" | duration {_fmt_duration_min(dur)} min" if dur else ""),
        entity_type="test_run",
        entity_id=str(basket),
        extra={
            "basket": basket,
            "setTemperature": temp,
            "mode": mode,
            "basketConfig": cfg,
            "productName": product_name,
            "batchNumber": batch_number,
            "arNumber": str(ar_number or "").strip(),
            "mock": hw.is_mock_mode(),
        },
    )
    return {"ok": True, "run": run, "hardware": hw_result}


def on_temp_ready(basket: int) -> Dict[str, Any]:
    """Called when TR1/TR2 arrives (or polled). Transitions PREHEAT -> READY/AWAIT_CONFIRM."""
    basket = int(basket)
    current = get_run(basket)
    if current.get("state") != "PREHEAT":
        return {"ok": False, "error": f"basket {basket} not in PREHEAT", "run": current}
    run = _set_state(basket, "AWAIT_CONFIRM", readyAt=_now_iso())
    # Also mark READY for clients that look for it
    run["state"] = "AWAIT_CONFIRM"
    _audit("Test ready", "Bath temperature reached — awaiting confirm to start", entity_type="test_run", entity_id=str(basket))
    return {"ok": True, "run": run}


def rearm_preheat_for_setpoint_change(temp: Optional[float] = None) -> Dict[str, Any]:
    """Re-enter PREHEAT for any non-running formal session after bath setpoint changes.

    Motors already running are left alone. Ready/await sessions return to PREHEAT so
    the next bath TR can arm Start again.
    """
    rearmed: List[int] = []
    skipped: List[int] = []
    try:
        target = float(temp) if temp is not None and str(temp).strip() != "" else None
    except (TypeError, ValueError):
        target = None
    for basket in (1, 2):
        current = get_run(basket)
        state = str(current.get("state") or "")
        if state == "RUNNING":
            skipped.append(basket)
            continue
        if state not in ("PREHEAT", "READY", "AWAIT_CONFIRM"):
            continue
        fields: Dict[str, Any] = {"readyAt": None}
        if target is not None and 20 <= target <= 55:
            fields["setTemperature"] = target
        _set_state(basket, "PREHEAT", **fields)
        rearmed.append(basket)
    return {"ok": True, "rearmed": rearmed, "skippedRunning": skipped}


def apply_run_setup(
    basket: int,
    *,
    product_name: str = "",
    batch_number: str = "",
    ar_number: str = "",
    mode: Optional[str] = None,
    duration_minutes: Optional[float] = None,
    media: Optional[str] = None,
    mesh: Optional[str] = None,
    recipe_name: Optional[str] = None,
    set_temperature: Optional[float] = None,
) -> Dict[str, Any]:
    """Update product/batch/mode/setpoint on an in-progress preheat/ready run (quick test)."""
    basket = int(basket)
    current = get_run(basket)
    if current.get("state") not in ("PREHEAT", "READY", "AWAIT_CONFIRM"):
        return {"ok": False, "error": f"basket {basket} not awaiting start (state={current.get('state')})"}

    fields: Dict[str, Any] = {}
    setpoint_changed = False
    name = str(product_name or "").strip()
    if name:
        fields["productName"] = name
        fields["recipeName"] = str(recipe_name or name)
    batch = str(batch_number or "").strip()
    if batch:
        fields["batchNumber"] = batch
    fields["arNumber"] = str(ar_number or "").strip()
    if set_temperature is not None and str(set_temperature).strip() != "":
        try:
            temp = float(set_temperature)
            if 20 <= temp <= 55:
                # Shared bath: changing setpoint while another owner holds a different
                # temperature is rejected; same setpoint is a no-op claim.
                owner = f"basket{basket}"
                bath = hw.request_bath(owner, temp)
                if not bath.get("ok"):
                    return {
                        "ok": False,
                        "error": bath.get("error") or bath.get("code") or "bath_temp_conflict",
                        "code": bath.get("code") or "bath_temp_conflict",
                        "message": bath.get("message"),
                        "currentTemp": bath.get("currentTemp"),
                        "owners": bath.get("owners"),
                        "hardware": bath,
                    }
                prev = current.get("setTemperature")
                try:
                    prev_f = float(prev) if prev is not None else None
                except (TypeError, ValueError):
                    prev_f = None
                if prev_f is None or abs(prev_f - temp) > 0.05:
                    setpoint_changed = True
                fields["setTemperature"] = temp
        except (TypeError, ValueError):
            pass
    if mode is not None:
        mode_l = str(mode or "manual").strip().lower()
        if mode_l not in ("manual", "timer"):
            return {"ok": False, "error": "mode must be manual or timer"}
        fields["mode"] = mode_l
        if mode_l == "timer":
            try:
                dur = float(duration_minutes)
                if dur <= 0:
                    return {"ok": False, "error": "duration_minutes required for timer mode"}
            except (TypeError, ValueError):
                return {"ok": False, "error": "duration_minutes required for timer mode"}
            fields["setDurationMinutes"] = dur
            fields["remainingSeconds"] = _remaining_seconds_for_timer(mode_l, dur)
        else:
            fields["setDurationMinutes"] = None
            fields["remainingSeconds"] = None
    if media is not None:
        fields["media"] = str(media).strip() or None
    if mesh is not None:
        fields["mesh"] = str(mesh).strip() or None
    if not fields:
        return {"ok": False, "error": "no setup fields provided"}
    # Setpoint change before motors start → return to PREHEAT so next TR re-arms Start.
    next_state = "PREHEAT" if setpoint_changed else (current.get("state") or "AWAIT_CONFIRM")
    if setpoint_changed:
        fields["readyAt"] = None
        # Shared bath: mirror PREHEAT re-arm on the sibling beaker when applicable.
        rearm_preheat_for_setpoint_change(fields.get("setTemperature"))
    run = _set_state(basket, next_state, **fields)
    return {"ok": True, "run": run, "setpointChanged": setpoint_changed}


def confirm_start(basket: int) -> Dict[str, Any]:
    basket = int(basket)
    current = get_run(basket)
    state = str(current.get("state") or "")
    if state not in ("READY", "AWAIT_CONFIRM", "PREHEAT"):
        return {
            "ok": False,
            "error": f"basket {basket} not ready to start (state={state or 'IDLE'})",
            "run": current,
        }

    temp = float(current.get("setTemperature") or 37.0)
    if basket == 1:
        hw_result = hw.cmd_start_b1(temp)
    else:
        hw_result = hw.cmd_start_b2(temp)
    if not hw_result.get("ok"):
        return {"ok": False, "error": hw_result.get("error") or "start failed", "hardware": hw_result}

    dur = current.get("setDurationMinutes")
    remaining = _remaining_seconds_for_timer(current.get("mode"), dur)
    run = _set_state(
        basket,
        "RUNNING",
        startedAt=_now_iso(),
        elapsedSeconds=0,
        remainingSeconds=remaining,
        minTemp=None,
        maxTemp=None,
        meanTemp=None,
        recordedTemps=[],
        vesselTimes={},
        holeCompletionTimes={},
        holeCompletionTimestamps={},
        completedHoles={},
    )
    product = run.get("productName") or run.get("recipeName") or "--"
    batch = run.get("batchNumber") or "--"
    mode = run.get("mode") or "manual"
    temp = run.get("setTemperature")
    detail_parts = [
        f"Beaker {basket}",
        f"product {product}",
        f"batch {batch}",
        f"mode {mode}",
    ]
    if temp is not None:
        detail_parts.append(f"setpoint {temp}°C")
    if mode == "timer" and run.get("setDurationMinutes") is not None:
        detail_parts.append(f"duration {_fmt_duration_min(run.get('setDurationMinutes'))} min")
    _audit(
        "Test started",
        " | ".join(detail_parts),
        entity_type="test_run",
        entity_id=str(basket),
        extra={"basket": basket, "mock": hw.is_mock_mode()},
    )
    return {"ok": True, "run": run, "hardware": hw_result}


def record_temp_sample(basket: int, temp_c: float) -> None:
    basket = int(basket)
    try:
        t = float(temp_c)
    except (TypeError, ValueError):
        return
    with _lock:
        run = _runs.get(basket)
        if not run or run.get("state") != "RUNNING":
            return
        run["recordedTemps"].append({"t": _now_iso(), "temp": t})
        # Keep last 500 samples
        if len(run["recordedTemps"]) > 500:
            run["recordedTemps"] = run["recordedTemps"][-500:]
        if run["minTemp"] is None or t < float(run["minTemp"]):
            run["minTemp"] = t
        if run["maxTemp"] is None or t > float(run["maxTemp"]):
            run["maxTemp"] = t
        temps = []
        for sample in run.get("recordedTemps") or []:
            try:
                temps.append(float(sample.get("temp")))
            except (TypeError, ValueError, AttributeError):
                continue
        if temps:
            run["meanTemp"] = round(sum(temps) / len(temps), 2)
        run["updatedAt"] = _now_iso()


def tap_vessel(basket: int, vessel: int) -> Dict[str, Any]:
    """Operator marks a tube complete (manual mode). Server stamps RTC time."""
    basket = int(basket)
    vessel = int(vessel)
    current = get_run(basket)
    if current.get("state") != "RUNNING":
        return {"ok": False, "error": "test not running"}
    if current.get("mode") != "manual":
        return {"ok": False, "error": "hole tapping disabled in timer mode"}
    cfg = int(current.get("basketConfig") or 6)
    if vessel < 1 or vessel > cfg:
        return {"ok": False, "error": f"vessel must be 1..{cfg}"}

    started = current.get("startedAt")
    elapsed = _elapsed_seconds_since(started, fallback=int(current.get("elapsedSeconds") or 0))

    hh = elapsed // 3600
    mm = (elapsed % 3600) // 60
    ss = elapsed % 60
    formatted = f"{hh:02d}:{mm:02d}:{ss:02d}"

    with _lock:
        run = _runs[basket]
        holes = dict(run.get("completedHoles") or {})
        if holes.get(str(vessel)):
            out = dict(run)
            already = True
        else:
            already = False
            holes[str(vessel)] = True
            run["completedHoles"] = holes
            vt = dict(run.get("vesselTimes") or {})
            vt[str(vessel)] = formatted
            run["vesselTimes"] = vt
            hct = dict(run.get("holeCompletionTimes") or {})
            hct[str(vessel)] = elapsed
            run["holeCompletionTimes"] = hct
            hcts = dict(run.get("holeCompletionTimestamps") or {})
            hcts[str(vessel)] = _now_iso()
            run["holeCompletionTimestamps"] = hcts
            run["updatedAt"] = _now_iso()
            out = dict(run)
    if not already:
        _persist()
        # Intentionally no per-tube audit — trails stay readable (start / finish / abort only).
        pass

    # All vessels done? (also on re-tap of an already-marked tube so a missed
    # auto-stop cannot leave the stroke motor running.)
    if len(out.get("completedHoles") or {}) >= cfg and out.get("state") == "RUNNING":
        return stop_test(basket, aborted=False, reason="all_tubes_complete")
    return {"ok": True, "run": out, "already": already}


def stop_test(basket: int, *, aborted: bool = False, reason: str = "") -> Dict[str, Any]:
    basket = int(basket)
    # Claim STOPPING under lock so watchdog + HTTP/tap cannot both persist a report.
    with _lock:
        if basket not in _runs:
            _runs[basket] = _empty_run(basket)
        current = dict(_runs[basket])
        prior_state = str(current.get("state") or "")
        if prior_state in ("STOPPING", "COMPLETE", "ABORTED"):
            saved = _last_saved_reports.get(basket)
            return {
                "ok": True,
                "run": current,
                "report": None,
                "savedReport": dict(saved) if isinstance(saved, dict) else saved,
                "alreadyStopped": True,
            }
        if prior_state not in ("RUNNING", "PREHEAT", "READY", "AWAIT_CONFIRM"):
            return {"ok": False, "error": f"basket {basket} not active", "run": current}
        run_claim = _runs[basket]
        run_claim["state"] = "STOPPING"
        run_claim["updatedAt"] = _now_iso()
        current = dict(run_claim)

    hw.cmd_stop(basket)
    # Release shared-bath ownership so stopping basket 1 never cools basket 2
    try:
        hw.release_bath(f"basket{basket}")
    except Exception:
        pass

    # Pure preheat / await-confirm stop (motor never started) — Hardness-style lifecycle audit
    preheat_phase = prior_state in ("PREHEAT", "READY", "AWAIT_CONFIRM")
    reason_l = str(reason or "").strip().lower()
    is_preheat_stop = preheat_phase and (
        aborted
        or reason_l in (
            "preheat_abort",
            "start_cancelled",
            "nav_abort",
            "operator_abort",
        )
    )

    started = current.get("startedAt")
    elapsed = int(current.get("elapsedSeconds") or 0)
    if started and prior_state == "RUNNING":
        elapsed = _elapsed_seconds_since(started, fallback=elapsed)

    status = "Test Aborted" if aborted else "Completed"
    final_state = "ABORTED" if aborted else "COMPLETE"
    run = _set_state(
        basket,
        final_state,
        endedAt=_now_iso(),
        elapsedSeconds=elapsed,
        status=status,
        aborted=bool(aborted),
        abortReason=reason or ("operator_abort" if aborted else ""),
    )
    report = build_report_payload(run)
    product = run.get("productName") or run.get("recipeName") or "--"
    batch = run.get("batchNumber") or "--"
    tubes = len(run.get("completedHoles") or {})
    cfg = int(run.get("basketConfig") or 6)
    mm, ss = (elapsed // 60), (elapsed % 60)
    elapsed_str = f"{mm:02d}:{ss:02d}"
    set_t = run.get("setTemperature")

    if is_preheat_stop:
        detail = (
            f"Beaker {basket} | product {product} | batch {batch} | preheat stopped"
            + (f" | setpoint {set_t}°C" if set_t is not None else "")
            + (f" | reason {reason}" if reason else "")
        )
        action = "Test preheat stopped"
        outcome = "aborted" if aborted else "success"
    elif aborted:
        reason_txt = reason or "operator_abort"
        detail = (
            f"Beaker {basket} | product {product} | batch {batch} | aborted ({reason_txt}) "
            f"| elapsed {elapsed_str} | tubes {tubes}/{cfg}"
        )
        action = "Test aborted"
        outcome = "aborted"
    else:
        detail = (
            f"Beaker {basket} | product {product} | batch {batch} | completed "
            f"| elapsed {elapsed_str} | tubes {tubes}/{cfg}"
        )
        action = "Test finished"
        outcome = "success"
    _audit(
        action,
        detail,
        entity_type="test_run",
        entity_id=str(basket),
        outcome=outcome,
        extra={
            "basket": basket,
            "status": status,
            "reason": reason,
            "priorState": prior_state,
            "mock": hw.is_mock_mode(),
        },
    )
    saved = None
    # Do not auto-save a pending report for preheat-only stop (operator never started the test)
    if is_preheat_stop:
        clear_run(basket)
        return {"ok": True, "run": run, "report": None, "savedReport": None, "preheatStopped": True}

    if _save_report_fn and report:
        try:
            to_save = dict(report)
            to_save["reportApprovalStatus"] = "pending"
            for k in ("approvalPassFail", "approvalRemarks", "approvedBy", "approvedAt", "approvedByUsername"):
                to_save.pop(k, None)
            saved = _save_report_fn(to_save)
            with _lock:
                if saved:
                    _last_saved_reports[basket] = dict(saved) if isinstance(saved, dict) else {"id": saved}
            clear_run(basket)
        except Exception as e:
            if _logger:
                _logger.exception("auto-save report from stop_test failed: %s", e)
    return {"ok": True, "run": run, "report": report, "savedReport": saved}


def build_report_payload(run: Dict[str, Any]) -> Dict[str, Any]:
    basket = int(run.get("basket") or 1)
    mode = run.get("mode") or "manual"
    set_dur = run.get("setDurationMinutes")
    set_dur_sec = int(float(set_dur) * 60) if set_dur is not None else None
    elapsed = int(run.get("elapsedSeconds") or 0)
    hh, mm, ss = elapsed // 3600, (elapsed % 3600) // 60, elapsed % 60
    duration_str = f"{hh:02d}:{mm:02d}:{ss:02d}"
    name = run.get("recipeName") or run.get("productName") or f"Basket {basket} Test"
    product = run.get("productName") or name
    batch = run.get("batchNumber") or ""
    ar_number = str(run.get("arNumber") or "").strip()
    media_val = run.get("media")
    mesh_val = run.get("mesh")
    mean_temp = run.get("meanTemp")
    if mean_temp is None:
        temps = []
        for sample in run.get("recordedTemps") or []:
            try:
                temps.append(float(sample.get("temp")))
            except (TypeError, ValueError, AttributeError):
                continue
        if temps:
            mean_temp = round(sum(temps) / len(temps), 2)
    op_name = run.get("operatorName") or ""
    op_user = str(run.get("operatorUsername") or "").strip()
    op_id = str(run.get("operatorId") or "").strip() or op_user
    emp_id = op_id or op_user
    created_at = run.get("startedAt") or run.get("readyAt") or run.get("preheatStartedAt") or _now_iso()
    completed_at = run.get("endedAt")
    report = {
        "type": "test",
        "validationSubtype": None,
        "name": name,
        "productName": product,
        "productName1": run.get("productName") if basket == 1 else None,
        "productName2": run.get("productName") if basket == 2 else None,
        "batch1": run.get("batchNumber") if basket == 1 else None,
        "batch2": run.get("batchNumber") if basket == 2 else None,
        "batchNumber": batch,
        "arNumber": ar_number,
        "media": media_val,
        "mesh": mesh_val,
        "recipe": {
            "id": run.get("recipeId"),
            "name": name,
            "productName": product,
            "batchNumber": batch,
            "arNumber": ar_number,
            "media": media_val,
            "mesh": mesh_val,
            "quickTest": not bool(run.get("recipeId")),
        },
        "mode": mode,
        "setTemperature": run.get("setTemperature"),
        "setDuration": set_dur_sec,
        "setDurationMinutes": set_dur,
        "duration": duration_str,
        "durationSeconds": elapsed,
        "status": run.get("status") or "Completed",
        "beaker": basket,
        "basket": basket,
        "basketConfig": run.get("basketConfig") or 6,
        "holeCompletionTimes": dict(run.get("holeCompletionTimes") or {}),
        "holeCompletionTimestamps": dict(run.get("holeCompletionTimestamps") or {}),
        "vesselTimes": dict(run.get("vesselTimes") or {}),
        "completedHoles": dict(run.get("completedHoles") or {}),
        "testStartTime": run.get("startedAt"),
        "testEndTime": run.get("endedAt"),
        "minTemp": run.get("minTemp"),
        "maxTemp": run.get("maxTemp"),
        "meanTemp": mean_temp,
        "operatorName": op_name,
        "operatorId": op_id,
        "operatorUsername": op_user,
        "operatedByUsername": op_user or op_id,
        "employeeId": emp_id,
        "mock": bool(run.get("mock")),
        "createdAt": created_at,
        "completedAt": completed_at,
    }
    if run.get("aborted"):
        report["aborted"] = True
        report["abortCause"] = "operator"
        report["abortReason"] = run.get("abortReason") or "operator_abort"
        report["remarks"] = "Aborted"
        # Keep human-readable status from stop_test ("Test Aborted") when present
        if not report.get("status") or str(report.get("status")).strip().lower() in ("completed",):
            report["status"] = "Test Aborted"
    return report


def clear_run(basket: int) -> Dict[str, Any]:
    basket = int(basket)
    with _lock:
        _runs[basket] = _empty_run(basket)
        out = dict(_runs[basket])
    _persist()
    return {"ok": True, "run": out}


def _watchdog_loop() -> None:
    """Update elapsed time, accumulate temps, auto-stop timer mode, detect TR ready.

    Checkpoint persist runs even when ESP live-state reads fail so mid-test power
    cuts always have a durable RUNNING snapshot on USB.
    """
    while True:
        try:
            live: Dict[str, Any] = {}
            temps: Dict[str, Any] = {}
            try:
                live = hw.get_live_state() or {}
                temps = hw.get_latest_temps() or {}
            except Exception as e:
                if _logger:
                    _logger.debug("dt_test watchdog live-state: %s", e)

            for basket in (1, 2):
                run = get_run(basket)
                state = run.get("state")
                # Shared bath TR: one ready signal marks every preheating basket
                bath_ready = bool(live.get("TR") or live.get(f"TR{basket}"))
                if state == "PREHEAT" and bath_ready:
                    on_temp_ready(basket)
                    continue
                if state != "RUNNING":
                    continue
                # Temp sample from shared bath IR (mirrored into IR1/IR2)
                ir = temps.get("IR1")
                if ir is None:
                    ir = temps.get("IR2")
                if ir is not None:
                    try:
                        record_temp_sample(basket, float(ir))
                    except Exception:
                        pass
                # Elapsed / countdown from wall clock (not a fragile counter)
                started = run.get("startedAt")
                if not started:
                    continue
                elapsed = _elapsed_seconds_since(
                    started, fallback=int(run.get("elapsedSeconds") or 0) + 1
                )
                timer_expired = False
                with _lock:
                    if basket in _runs and _runs[basket].get("state") == "RUNNING":
                        _runs[basket]["elapsedSeconds"] = elapsed
                        _runs[basket]["updatedAt"] = _now_iso()
                        if _normalized_mode(_runs[basket].get("mode")) == "timer":
                            dur = _runs[basket].get("setDurationMinutes")
                            total = int(float(dur) * 60) if dur else 0
                            remaining = max(0, total - elapsed)
                            _runs[basket]["remainingSeconds"] = remaining
                            if remaining <= 0 and total > 0:
                                timer_expired = True
                if timer_expired:
                    stop_test(basket, aborted=False, reason="timer_complete")
            # Durable USB checkpoint (atomic + fsync via data_service)
            _persist()
        except Exception as e:
            if _logger:
                _logger.debug("dt_test watchdog: %s", e)
        time.sleep(0.5)
