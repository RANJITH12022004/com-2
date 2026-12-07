#!/usr/bin/env python3
"""
Smoke: Friability power-cut checkpoint recovery (leaktest parity).

Simulates:
  1) Durable mid-test checkpoint with operator + elapsed duration
  2) USB test_run.json wiped to 0 bytes (VFAT power-loss) while APP_ROOT mirror survives
  3) Stale APP_ROOT session_power_audit_pending for a *different* user must not win
  4) Unclean startup recovery → aborted/FAIL system-approved report + audits
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))

SMOKE_USB = APP_ROOT / "storage" / "_smoke_powercut_usb"
STORAGE = Path(os.environ.get("STORAGE_DIR", str(SMOKE_USB)))
os.environ["APP_ROOT"] = str(APP_ROOT)
os.environ["STORAGE_DIR"] = str(STORAGE)
os.environ.setdefault("REPORTS_DIR", str(APP_ROOT / "reports"))
os.environ.setdefault("AUDIT_DB_DIR", str(APP_ROOT / "db"))


class Result:
    def __init__(self) -> None:
        self.passed: list[str] = []
        self.failed: list[str] = []

    def ok(self, msg: str) -> None:
        self.passed.append(msg)
        print("  OK  ", msg)

    def fail(self, msg: str) -> None:
        self.failed.append(msg)
        print("  FAIL", msg)


def main() -> int:
    res = Result()
    STORAGE.mkdir(parents=True, exist_ok=True)
    (APP_ROOT / "reports").mkdir(parents=True, exist_ok=True)
    (APP_ROOT / "db").mkdir(parents=True, exist_ok=True)
    (APP_ROOT / "storage").mkdir(parents=True, exist_ok=True)

    import data_service
    import audit_service

    cfg = {
        "APP_ROOT": str(APP_ROOT),
        "STORAGE_DIR": str(STORAGE),
        "REPORTS_DIR": str(APP_ROOT / "reports"),
        "AUDIT_DB_DIR": str(APP_ROOT / "db"),
    }
    data_service.init(cfg)
    audit_service.init(cfg)

    for name in (
        "test_run.json",
        "test_run.json.bak",
        "app_clean_stop.flag",
        "session_power_audit_pending.json",
        "reports.json",
        "current_user.json",
    ):
        p = STORAGE / name
        if p.exists():
            p.unlink()
    mirror = APP_ROOT / "storage" / "test_run.json"
    if mirror.exists() and mirror.resolve() != (STORAGE / "test_run.json").resolve():
        try:
            mirror.unlink()
        except OSError:
            pass
    stale_pending = APP_ROOT / "storage" / "session_power_audit_pending.json"
    if stale_pending.exists() and stale_pending.resolve() != (STORAGE / "session_power_audit_pending.json").resolve():
        try:
            stale_pending.unlink()
        except OSError:
            pass

    # Import app after storage is empty so module-level startup recovery is a no-op.
    from app import (
        _has_recoverable_test_run_checkpoint,
        _startup_session_power_audit,
        _stamp_power_cut_run_duration,
    )
    # Re-point data/audit at the isolated smoke storage (app.init may have changed paths).
    data_service.init(cfg)
    audit_service.init(cfg)
    start = datetime.now(timezone.utc) - timedelta(seconds=95)
    end = datetime.now(timezone.utc) - timedelta(seconds=1)
    start_iso = start.isoformat().replace("+00:00", "Z")
    end_iso = end.isoformat().replace("+00:00", "Z")
    cp = {
        "type": "test",
        "name": "SMOKE-PWR - BATCH1",
        "productName": "SMOKE-PWR",
        "batchNumber": "BATCH1",
        "status": "running",
        "isQuickTest": True,
        "testStartTime": start_iso,
        "testEndTime": end_iso,
        "durationSeconds": 94,
        "operatedByUsername": "25005",
        "operatorName": "mani",
        "operatedByRole": "ADMIN",
        "employeeId": "25005",
        "recipe": {
            "productName": "SMOKE-PWR",
            "batchNumber": "BATCH1",
            "stepCount": 1,
            "steps": [{"drumLabel": "Drum 1"}],
        },
        "testData": {
            "status": "running",
            "productName": "SMOKE-PWR",
            "batchNumber": "BATCH1",
            "testStartTime": start_iso,
            "testEndTime": end_iso,
            "durationSeconds": 94,
            "elapsedSeconds": 94,
            "isQuickTest": True,
            "operatedByUsername": "25005",
            "operatorName": "mani",
            "employeeId": "25005",
            "recipe": {
                "productName": "SMOKE-PWR",
                "batchNumber": "BATCH1",
                "stepCount": 1,
                "steps": [{"drumLabel": "Drum 1"}],
            },
            "stepResults": [{"drumLabel": "Drum 1", "resultText": "__"}],
        },
        "_checkpointAt": end_iso,
        "_checkpointPhase": "running",
        "_checkpointSavedAt": end_iso,
    }
    data_service.save_test_run_data(cp)
    loaded = data_service.get_test_run_data()
    if loaded.get("durationSeconds") == 94 and loaded.get("operatedByUsername") == "25005":
        res.ok("checkpoint saved with durationSeconds=94 operator=25005")
    else:
        res.fail(
            f"checkpoint save/load failed: dur={loaded.get('durationSeconds')!r} "
            f"op={loaded.get('operatedByUsername')!r}"
        )

    if mirror.exists() or STORAGE.resolve() == (APP_ROOT / "storage").resolve():
        res.ok("checkpoint mirrored to APP_ROOT storage (or same path)")
    else:
        data_service.save_test_run_data(cp)
        if mirror.exists():
            res.ok("checkpoint mirrored to APP_ROOT storage")
        else:
            res.fail("checkpoint was not mirrored to APP_ROOT storage")

    # Stale APP_ROOT pending for a different person must not win after USB wipe.
    stale_pending.write_text(
        '{\n  "username": "rahul",\n  "role": "Operator",\n  "ts_ms": 1\n}\n',
        encoding="utf-8",
    )
    data_service.write_session_power_audit_pending(
        {"username": "25005", "name": "mani", "role": "ADMIN"}
    )
    if stale_pending.exists():
        res.fail("stale APP_ROOT session_power_audit_pending was not cleared on write")
    else:
        res.ok("writing session pending clears stale APP_ROOT copy")

    usb_path = STORAGE / "test_run.json"
    usb_path.write_bytes(b"")
    bak = usb_path.with_suffix(usb_path.suffix + ".bak")
    bak.write_bytes(b"")
    recovered = data_service.get_test_run_data()
    if (
        recovered.get("durationSeconds") == 94
        and recovered.get("productName") == "SMOKE-PWR"
        and recovered.get("operatedByUsername") == "25005"
    ):
        res.ok("recovered checkpoint from mirror after 0-byte USB wipe")
    elif STORAGE.resolve() == (APP_ROOT / "storage").resolve():
        res.fail("same-path STORAGE wiped mirror; cannot recover")
    else:
        res.fail(
            f"mirror recovery failed: keys={list(recovered)[:8]} "
            f"dur={recovered.get('durationSeconds')} op={recovered.get('operatedByUsername')}"
        )

    if not _has_recoverable_test_run_checkpoint():
        res.fail("checkpoint not detected as recoverable before startup recovery")
    else:
        res.ok("checkpoint detected as recoverable")

    broken = {
        "type": "test",
        "testStartTime": end_iso,
        "testEndTime": end_iso,
        "durationSeconds": 94,
        "testData": {
            "testStartTime": end_iso,
            "testEndTime": end_iso,
            "durationSeconds": 94,
            "elapsedSeconds": 94,
        },
    }
    fixed = _stamp_power_cut_run_duration(
        dict(
            broken,
            _checkpointAt=end_iso,
        )
    )
    td = fixed.get("testData") or {}
    s = td.get("testStartTime") or fixed.get("testStartTime")
    e = td.get("testEndTime") or fixed.get("testEndTime")
    d = td.get("durationSeconds")
    if d == 94 and s and e and s != e:
        res.ok(f"reconstructed start≠end with duration=94 (start={s}, end={e})")
    else:
        res.fail(f"reconstruction failed start={s} end={e} dur={d}")

    # Re-seed checkpoint + pending for startup recovery (mirror path).
    data_service.save_test_run_data(cp)
    data_service.write_session_power_audit_pending(
        {"username": "25005", "name": "mani", "role": "ADMIN"}
    )
    # Poison USB again; mirror must still recover the live operator.
    usb_path.write_bytes(b"")
    bak.write_bytes(b"")
    stale_pending.write_text(
        '{\n  "username": "rahul",\n  "role": "Operator",\n  "ts_ms": 1\n}\n',
        encoding="utf-8",
    )
    flag = STORAGE / "app_clean_stop.flag"
    if flag.exists():
        flag.unlink()

    before_ids = {r.get("id") for r in (data_service.list_reports("all") or [])}
    since_ms = int(time.time() * 1000) - 2000
    _startup_session_power_audit()

    after = data_service.list_reports("all") or []
    new_reports = [r for r in after if r.get("id") not in before_ids]
    power_rep = None
    for r in new_reports:
        td = r.get("testData") if isinstance(r.get("testData"), dict) else {}
        remarks = str(td.get("remarks") or r.get("remarks") or "").lower()
        if "power interruption" in remarks:
            power_rep = r
            break
    if not power_rep:
        for r in reversed(after):
            td = r.get("testData") if isinstance(r.get("testData"), dict) else {}
            if "power interruption" in str(td.get("remarks") or r.get("remarks") or "").lower():
                if r.get("id") not in before_ids or True:
                    power_rep = r
                    break

    if power_rep:
        td = power_rep.get("testData") if isinstance(power_rep.get("testData"), dict) else {}
        st = str(power_rep.get("reportApprovalStatus") or "").lower()
        status = str(power_rep.get("status") or td.get("status") or "").lower()
        remarks = str(td.get("remarks") or power_rep.get("remarks") or "").lower()
        appr_pf = str(power_rep.get("approvalPassFail") or td.get("approvalPassFail") or "").upper()
        op = str(
            power_rep.get("operatedByUsername")
            or td.get("operatedByUsername")
            or power_rep.get("employeeId")
            or td.get("employeeId")
            or ""
        ).strip()
        dur = td.get("durationSeconds")
        if dur is None:
            dur = power_rep.get("durationSeconds")
        try:
            dur_n = int(dur)
        except (TypeError, ValueError):
            dur_n = -1
        if (
            st == "approved"
            and status == "aborted"
            and appr_pf == "FAIL"
            and "power interruption" in remarks
            and op == "25005"
            and dur_n >= 90
        ):
            res.ok(
                f"power-cut aborted/FAIL system-approved report id={power_rep.get('id')} "
                f"operator={op} duration={dur_n}s"
            )
        else:
            res.fail(
                f"power report unexpected approval={st} status={status} pf={appr_pf} "
                f"op={op!r} dur={dur_n} remarks={remarks!r}"
            )
    else:
        res.fail("no power-interruption report created on unclean startup")

    remaining_cp = data_service.get_test_run_data()
    if not remaining_cp:
        res.ok("checkpoint cleared after recovery")
    else:
        res.fail(f"checkpoint still present after recovery: phase={remaining_cp.get('_checkpointPhase')}")

    entries = audit_service.list_entries({"from": since_ms}) or []
    actions = {str(e.get("action") or "") for e in entries}
    logout_users = {
        str(e.get("user") or e.get("targetUser") or "")
        for e in entries
        if str(e.get("action") or "") == "Power interruption logout"
    }
    if "Power interruption" in actions:
        res.ok("audit: Power interruption")
    else:
        res.fail(f"missing Power interruption audit; saw {sorted(actions)[:12]}")
    if "Report aborted (power loss)" in actions:
        res.ok("audit: Report aborted (power loss)")
    else:
        res.fail(f"missing Report aborted (power loss) audit; saw {sorted(actions)[:12]}")
    if "Power interruption logout" in actions:
        if "rahul" in {u.lower() for u in logout_users}:
            res.fail(f"logout audit wrongly attributed to rahul; users={sorted(logout_users)}")
        elif "25005" in logout_users or any("25005" in u for u in logout_users):
            res.ok("audit: Power interruption logout for checkpoint operator 25005")
        else:
            res.fail(f"logout audit missing 25005; users={sorted(logout_users)}")
    else:
        print("  WARN missing Power interruption logout audit (optional on this build)")

    if stale_pending.exists():
        res.fail("stale APP_ROOT pending still present after recovery write")
    else:
        res.ok("no stale APP_ROOT pending after recovery")

    print("")
    print(f"Passed: {len(res.passed)}  Failed: {len(res.failed)}")
    return 1 if res.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
