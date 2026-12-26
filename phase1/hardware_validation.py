#!/usr/bin/env python3
"""Interactive offline hardware validation runner for Reticle Phase 1 (Sony A7 II).

Designed to run completely offline while the laptop is connected to the camera's
DIRECT- Wi-Fi network. Covers all 16 items of the Phase 1 physical validation
checklist, prints explicit prompts for every physical action (when to toggle
Wi-Fi, press Ctrl+C, remove/reinsert the SD card, or operate the camera body),
and writes full JSONL traces plus ``report.json`` / ``report.md`` under
``artifacts/phase1-hw-<timestamp>/``.

Usage:
    python phase1/hardware_validation.py
    python phase1/hardware_validation.py --list
    python phase1/hardware_validation.py --from 07
    python phase1/hardware_validation.py --only 00,01,10
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from phase0.reticle0 import events as _events  # noqa: E402
from phase0.reticle0 import net as _net  # noqa: E402
from phase0.reticle0.recorder import Recorder  # noqa: E402
from phase0.reticle0.sony import SonyCamera  # noqa: E402
from phase0.reticle0.verify import verify_setting  # noqa: E402
from phase1.engine.camera import CameraIdentity, EndpointCandidate, SonyCameraLink  # noqa: E402
from phase1.engine.policy import DEFAULT_POLICY  # noqa: E402
from phase1.engine.recovery import UserDecision  # noqa: E402
from phase1.engine.scheduler import SchedulerMode  # noqa: E402
from phase1.engine.session import CaptureSession, InterventionRequest, SessionSummary  # noqa: E402
from phase1.engine.state import FrameState, SessionState  # noqa: E402


# --------------------------------------------------------------------- helpers


def _banner(title: str) -> None:
    line = "=" * 72
    print(f"\n{line}\n{title}\n{line}", flush=True)


def _action(msg: str) -> None:
    print(f"\n  >>> ACTION: {msg}", flush=True)


def _ask(prompt: str, *, default: str = "") -> str:
    try:
        ans = input(prompt).strip()
    except EOFError:
        return default
    return ans if ans else default


def _pause_before(test_id: str, title: str, prep: list[str]) -> str:
    """Wait for operator confirmation before running a test. Returns 'run' | 'skip' | 'quit'."""
    _banner(f"[{test_id}] {title}")
    for step in prep:
        print(f"  - {step}")
    ans = _ask("\n  Press [Enter] to run, [s] to skip, [q] to quit: ").lower()
    if ans in ("s", "skip"):
        return "skip"
    if ans in ("q", "quit"):
        return "quit"
    return "run"


def _interactive_intervention(req: InterventionRequest) -> UserDecision:
    print("\n  *** RETICLE SUSPENDED — USER INTERVENTION REQUIRED ***", flush=True)
    print(f"  phase    : {req.phase}")
    print(f"  critical : {req.critical}")
    print(f"  reason   : {req.reason}")
    print(f"  progress : {req.finalized_frames}/{req.target_frames} finalized (active={req.active_frame_id})")
    while True:
        choice = _ask("  After fixing the issue on camera/Wi-Fi, choose [r]econnect or [t]erminate: ").lower()
        if choice in ("r", "reconnect"):
            return UserDecision.RECONNECT
        if choice in ("t", "terminate", "q", "quit"):
            return UserDecision.TERMINATE


def _set_shutter_speed(link: SonyCameraLink, target: str, recorder: Recorder) -> tuple[bool, str]:
    """Set camera shutter speed using Phase 0 SonyCamera + readback verification.

    Falls back to asking the operator to set it manually if the camera rejects
    or does not expose ``setShutterSpeed`` in its current dial mode.
    """
    cam = SonyCamera(link.endpoint, recorder=recorder)
    resolved, options, err = cam.resolve_shutter_speed(target)
    if err is None and resolved is not None:
        applied = cam.set_shutter_speed(resolved, validate=False)
        if applied.ok:
            ver = verify_setting(
                cam.get_shutter_speed,
                expected=resolved,
                matches=lambda obs, exp: obs == exp,
                timeout_seconds=3.0,
                interval_seconds=0.2,
            )
            if ver.status == "verified":
                print(f"  [camera] shutter set and verified: {ver.observed}", flush=True)
                return True, str(ver.observed)

    # Fallback: manual dial adjustment
    print(f"  [camera] could not auto-set shutter to {target!r} (ensure camera dial is in M mode).", flush=True)
    _action(f"Set camera shutter speed manually to {target} (M mode), then press [Enter].")
    _ask("  Press [Enter] once shutter is set: ")
    cur_str, _ = link.read_shutter_speed()
    print(f"  [camera] readback shutter: {cur_str!r}", flush=True)
    return cur_str is not None, str(cur_str or target)


def _dump_raw_event_storage(link: SonyCameraLink, recorder: Recorder) -> Any:
    """Capture raw ``storageInformation`` event JSON from the camera for forensic logging."""
    cam = SonyCamera(link.endpoint, recorder=recorder)
    res = cam.get_event(polling=False, timeout=10.0)
    if not res.ok:
        return {"_error": res.error_message or res.transport_error}
    if isinstance(res.result, list):
        nested: list[dict[str, Any]] = []
        for entry in res.result:
            if isinstance(entry, list):
                for item in entry:
                    if isinstance(item, dict) and item.get("type") == "storageInformation":
                        nested.append(item)
        if nested:
            return nested
    ev = _events.flatten(res.result)
    return ev.get("storageInformation")


@dataclass
class CheckResult:
    test_id: str
    title: str
    checklist_items: list[str]
    status: str  # PASS | FAIL | OBSERVED | SKIPPED | ERROR
    details: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    trace_file: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "test_id": self.test_id,
            "title": self.title,
            "checklist_items": self.checklist_items,
            "status": self.status,
            "details": self.details,
            "notes": self.notes,
            "trace_file": self.trace_file,
        }


@dataclass
class ValidationContext:
    out_dir: Path
    endpoint: str = ""
    baseline_identity: CameraIdentity | None = None
    expected_arw_shots: int = 0
    ambiguous_shots: int = 0
    results: list[CheckResult] = field(default_factory=list)

    def make_recorder(self, test_id: str, *, echo: bool = True) -> Recorder:
        return Recorder(self.out_dir / f"{test_id}-trace.jsonl", echo=echo)

    def make_link(self, recorder: Recorder, *, use_cached: bool = True) -> SonyCameraLink:
        ep = self.endpoint if use_cached else ""
        desc_info = None
        if use_cached and self.baseline_identity is not None and self.baseline_identity.endpoint == ep:
            bi = self.baseline_identity
            desc_info = EndpointCandidate(
                endpoint=bi.endpoint,
                model_name=bi.model_name,
                friendly_name=bi.friendly_name,
                location=bi.descriptor_location,
                udn=bi.udn,
                serial_number=bi.serial_number,
                usn=bi.usn,
            )
        link = SonyCameraLink(ep, recorder=recorder, descriptor_info=desc_info)
        if link.is_simulated:
            recorder.simulated = True
        return link


# ------------------------------------------------------------------ tests


def test_00_ssdp_pair(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("00-ssdp-pair")
    rec.event("net_baseline", **_net.baseline())

    link = SonyCameraLink("", recorder=rec)
    print("  Sending SSDP M-SEARCH on all interfaces...", flush=True)
    candidates = link.discover()
    if not candidates:
        return CheckResult(
            test_id="00-ssdp-pair",
            title="SSDP discovery & pairing",
            checklist_items=["Verify stable camera identity across reconnections"],
            status="FAIL",
            notes=[
                "No ScalarWebAPI responder found.",
                "Ensure laptop Wi-Fi is connected to the camera's DIRECT- SSID and Smart Remote Control is running.",
            ],
            trace_file=rec.path.name,
        )

    cand = candidates[0]
    ctx.endpoint = cand.endpoint
    link.connect(cand.endpoint)
    ident, err = link.verify_identity()
    if ident is None:
        return CheckResult(
            test_id="00-ssdp-pair",
            title="SSDP discovery & pairing",
            checklist_items=["Verify stable camera identity across reconnections"],
            status="FAIL",
            notes=[f"Identity verification failed: {err}"],
            trace_file=rec.path.name,
        )

    ctx.baseline_identity = ident
    snap = link.read_snapshot()
    if snap.ok and snap.camera_status == "NotReady":
        ok_rec, msg_rec = link.ensure_rec_mode()
        print(f"  ensure_rec_mode: {ok_rec} ({msg_rec})")
        if ok_rec:
            settle_deadline = time.monotonic() + DEFAULT_POLICY.rec_mode_settle_timeout_s
            while time.monotonic() < settle_deadline:
                snap = link.read_snapshot()
                if snap.is_ready_for_capture or snap.critical_intervention_reason or not snap.ok:
                    break
                time.sleep(min(DEFAULT_POLICY.rec_mode_settle_interval_s, max(0.0, settle_deadline - time.monotonic())))

    shutter_str, exp_s = link.read_shutter_speed()
    raw_probe = link.ensure_raw_capture(enforce=False)
    raw_storage = _dump_raw_event_storage(link, rec)

    print(f"  endpoint         : {ident.endpoint}")
    print(f"  model / friendly : {ident.model_name} / {ident.friendly_name}")
    print(f"  application      : {ident.application_name} (API {ident.api_version})")
    print(f"  UDN              : {ident.udn}")
    print(f"  USN              : {ident.usn}")
    print(f"  serialNumber     : {ident.serial_number}")
    print(f"  stable_device_id : {ident.stable_device_id}")
    print(f"  status / ready   : {snap.camera_status} / ready={snap.is_ready_for_capture}")
    print(f"  storage_status   : {snap.storage_status} (raw={raw_storage})")
    print(f"  shutter          : {shutter_str} ({exp_s} s)")
    print(f"  RAW API probe    : {raw_probe.status.value} ({raw_probe.detail})")

    ok = snap.is_ready_for_capture and ident.stable_device_id is not None
    notes = []
    if ident.stable_device_id is None:
        notes.append("WARNING: no UDN/USN/serialNumber found in descriptor/SSDP; identity will fall back to endpoint pinning.")
    if not snap.is_ready_for_capture:
        notes.append(f"Camera not ready after init: status={snap.camera_status}, critical={snap.critical_intervention_reason}")

    return CheckResult(
        test_id="00-ssdp-pair",
        title="SSDP discovery & pairing",
        checklist_items=["Verify stable camera identity across reconnections"],
        status="PASS" if ok else "OBSERVED",
        details={
            "identity": ident.as_dict(),
            "camera_status": snap.camera_status,
            "ready": snap.is_ready_for_capture,
            "storage_status": snap.storage_status,
            "raw_storage_event": raw_storage,
            "shutter": shutter_str,
            "raw_probe": raw_probe.as_dict(),
        },
        notes=notes,
        trace_file=rec.path.name,
    )


def test_01_raw_gate(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("01-raw-gate")
    link = ctx.make_link(rec)
    link.discover()  # populate known UDN for this endpoint

    # 1) Without raw_confirmed_on_camera: on A7 II (no stillQuality API), session MUST refuse to start
    s_unconfirmed = CaptureSession(
        link,
        target_frames=1,
        mode=SchedulerMode.IMMEDIATE,
        raw_confirmed_on_camera=False,
        intervention_handler=lambda _req: UserDecision.TERMINATE,
        trace=rec,
    )
    sum_unconf = s_unconfirmed.run()
    rv = sum_unconf.raw_validation or {}
    print(f"  Without confirmation -> state={sum_unconf.final_state.value}, raw_validation={rv}")

    if rv.get("status") in ("VERIFIED", "ENFORCED"):
        # Camera actually supports stillQuality API!
        ctx.expected_arw_shots += sum_unconf.acknowledged
        return CheckResult(
            test_id="01-raw-gate",
            title="Verify RAW confirmation requirement",
            checklist_items=["Verify RAW confirmation requirement"],
            status="PASS",
            details={"unconfirmed_run": sum_unconf.as_dict()},
            notes=["Camera exposed stillQuality over API and verified/enforced RAW directly."],
            trace_file=rec.path.name,
        )

    gate_blocked = (
        sum_unconf.final_state is SessionState.TERMINATED
        and sum_unconf.finalized == 0
        and rv.get("status") in ("UNSUPPORTED_BY_API", "NOT_RAW")
    )

    _action("Confirm on the camera LCD/menu that Quality is set to RAW or RAW+JPEG.")
    _ask("  Press [Enter] once you have confirmed RAW is set on the camera: ")

    return CheckResult(
        test_id="01-raw-gate",
        title="Verify RAW confirmation requirement",
        checklist_items=["Verify RAW confirmation requirement"],
        status="PASS" if gate_blocked else "FAIL",
        details={"unconfirmed_run": sum_unconf.as_dict()},
        notes=[
            "Session blocked start without operator RAW confirmation (0 shutter actuations)."
            if gate_blocked
            else "ERROR: Session did not block unconfirmed RAW start!"
        ],
        trace_file=rec.path.name,
    )


def _measure_comm_overhead(trace_path: Path) -> dict[str, float]:
    """Separate snapshot RTT, session-init overhead, and per-frame communication overhead from JSONL trace.

    Excludes ``actTakePicture`` and ``awaitTakePicture`` (which include exposure,
    in-camera processing, and SD card saving) as well as pre-test shutter setup RPCs.
    """
    init_ms = 0.0
    frame_ms = 0.0
    in_session = False
    in_running = False
    for raw in trace_path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        kind = rec.get("kind")
        if kind == "rpc":
            method = rec.get("method")
            lat = float(rec.get("latency_ms") or 0.0)
            if not in_session and method == "getApplicationInfo":
                in_session = True
            if in_session and not in_running:
                init_ms += lat
            elif in_running and method not in ("actTakePicture", "awaitTakePicture"):
                frame_ms += lat
        elif kind == "transition" and rec.get("machine") == "session":
            if rec.get("dst") == "RUNNING":
                in_running = True
            elif rec.get("dst") in ("COMPLETED", "TERMINATED"):
                in_running = False
    return {
        "session_init_comm_overhead_ms": round(init_ms, 1),
        "frame_comm_overhead_ms": round(frame_ms, 1),
        "total_comm_overhead_ms": round(init_ms + frame_ms, 1),
    }


def test_02_short_exposure(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("02-short-exposure")
    link = ctx.make_link(rec)
    _set_shutter_speed(link, "1/100", rec)

    # Measure standalone snapshot RTT separately from full session/frame communication overhead
    t0 = time.monotonic()
    _ = link.read_snapshot()
    snap_ms = (time.monotonic() - t0) * 1000.0

    completed_frames = []
    session = CaptureSession(
        link,
        target_frames=1,
        mode=SchedulerMode.IMMEDIATE,
        raw_confirmed_on_camera=True,
        trace=rec,
        on_frame_completed=lambda f: completed_frames.append(f.as_dict()),
    )
    summary = session.run()
    ctx.expected_arw_shots += summary.acknowledged

    post_snap = link.read_snapshot()
    ready_after = post_snap.is_ready_for_capture
    overhead = _measure_comm_overhead(rec.path)
    frame_overhead_s = overhead["frame_comm_overhead_ms"] / 1000.0
    total_overhead_s = overhead["total_comm_overhead_ms"] / 1000.0

    print(f"  outcome                : {summary.final_state.value} (ACK={summary.acknowledged})")
    print(f"  elapsed_s              : {summary.elapsed_s:.3f} s")
    print(f"  api_requests           : {summary.total_api_requests} (max/frame={summary.max_api_requests_per_frame})")
    print(f"  snapshot RTT           : {snap_ms:.1f} ms")
    print(f"  session init overhead  : {overhead['session_init_comm_overhead_ms']:.1f} ms")
    print(f"  frame comm overhead    : {overhead['frame_comm_overhead_ms']:.1f} ms (< 1000 ms target: {frame_overhead_s < 1.0})")
    print(f"  total comm overhead    : {overhead['total_comm_overhead_ms']:.1f} ms (< 1000 ms: {total_overhead_s < 1.0})")
    print(f"  post-save ready        : status={post_snap.camera_status}, actTakePicture={'actTakePicture' in post_snap.available_apis}")

    ok = (
        summary.final_state is SessionState.COMPLETED
        and summary.acknowledged == 1
        and ready_after
        and frame_overhead_s < 1.0
    )
    return CheckResult(
        test_id="02-short-exposure",
        title="Short exposure: 1/100 s + readiness + overhead",
        checklist_items=[
            "Short exposure: 1/100 s",
            "Verify IDLE and actTakePicture availability after saving",
            "Measure communication overhead (< 1 s target)",
        ],
        status="PASS" if ok else "FAIL",
        details={
            "summary": summary.as_dict(),
            "frames": completed_frames,
            "snapshot_rtt_ms": round(snap_ms, 1),
            **overhead,
            "post_save_status": post_snap.camera_status,
            "post_save_act_available": "actTakePicture" in post_snap.available_apis,
        },
        trace_file=rec.path.name,
    )


def test_03_long_exposure_30s(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("03-long-exposure-30s")
    link = ctx.make_link(rec)
    _set_shutter_speed(link, "30", rec)
    print("  Starting 30 s exposure (do NOT touch camera or Wi-Fi; may take 30–65 s if LENR is on)...", flush=True)

    completed_frames = []
    session = CaptureSession(
        link,
        target_frames=1,
        mode=SchedulerMode.IMMEDIATE,
        raw_confirmed_on_camera=True,
        trace=rec,
        on_frame_completed=lambda f: completed_frames.append(f.as_dict()),
    )
    summary = session.run()
    ctx.expected_arw_shots += summary.acknowledged

    post_snap = link.read_snapshot()
    frame_api = completed_frames[0]["api_requests"] if completed_frames else summary.total_api_requests
    within_5 = frame_api <= 5

    print(f"  outcome         : {summary.final_state.value} (ACK={summary.acknowledged})")
    print(f"  elapsed_s       : {summary.elapsed_s:.2f} s")
    print(f"  frame API calls : {frame_api} (<= 5 target with LENR off: {within_5})")
    print(f"  post-save ready : status={post_snap.camera_status}, actTakePicture={'actTakePicture' in post_snap.available_apis}")

    ok = (
        summary.final_state is SessionState.COMPLETED
        and summary.acknowledged == 1
        and within_5
        and post_snap.is_ready_for_capture
    )
    return CheckResult(
        test_id="03-long-exposure-30s",
        title="Long exposure: 30 s (<= 5 API requests, LENR off)",
        checklist_items=[
            "Long exposure: 30 s, at most 5 API requests (LENR disabled)",
            "Verify IDLE and actTakePicture availability after saving",
        ],
        status="PASS" if ok else "FAIL",
        details={
            "summary": summary.as_dict(),
            "frames": completed_frames,
            "frame_api_requests": frame_api,
            "within_5_api_requests": within_5,
            "post_save_status": post_snap.camera_status,
            "post_save_act_available": "actTakePicture" in post_snap.available_apis,
        },
        trace_file=rec.path.name,
    )


def test_04_immediate_5(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("04-immediate-5")
    link = ctx.make_link(rec)
    _set_shutter_speed(link, "1/100", rec)

    completed_frames = []
    session = CaptureSession(
        link,
        target_frames=5,
        mode=SchedulerMode.IMMEDIATE,
        auto_refill_immediate=True,
        raw_confirmed_on_camera=True,
        trace=rec,
        on_frame_completed=lambda f: completed_frames.append(f.as_dict()),
    )
    summary = session.run()
    ctx.expected_arw_shots += summary.acknowledged

    print(f"  outcome : {summary.final_state.value} (ACK={summary.acknowledged}/5, elapsed={summary.elapsed_s:.2f}s)")
    print(f"  max API : {summary.max_api_requests_per_frame}/frame, total={summary.total_api_requests}")

    ok = summary.final_state is SessionState.COMPLETED and summary.acknowledged == 5
    return CheckResult(
        test_id="04-immediate-5",
        title="Immediate mode: 5 consecutive captures",
        checklist_items=["Immediate mode: 5 consecutive captures"],
        status="PASS" if ok else "FAIL",
        details={"summary": summary.as_dict(), "frames": completed_frames},
        trace_file=rec.path.name,
    )


def test_05_interval_longer(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("05-interval-longer")
    link = ctx.make_link(rec)
    _set_shutter_speed(link, "1/100", rec)
    print("  Running 3 frames at 8 s interval (shutter 1/100 s)...", flush=True)

    completed_frames = []
    session = CaptureSession(
        link,
        target_frames=3,
        mode=SchedulerMode.INTERVAL,
        interval_s=8.0,
        raw_confirmed_on_camera=True,
        trace=rec,
        on_frame_completed=lambda f: completed_frames.append(f.as_dict()),
    )
    summary = session.run()
    ctx.expected_arw_shots += summary.acknowledged

    dispatches = [f["dispatched_at"] for f in completed_frames if f.get("dispatched_at") is not None]
    gaps = [round(dispatches[i] - dispatches[i - 1], 3) for i in range(1, len(dispatches))]
    print(f"  outcome : {summary.final_state.value} (ACK={summary.acknowledged}/3)")
    print(f"  gaps_s  : {gaps} (missed={summary.missed_slots}, late={summary.late_dispatches})")

    ok = (
        summary.final_state is SessionState.COMPLETED
        and summary.acknowledged == 3
        and summary.missed_slots == 0
    )
    return CheckResult(
        test_id="05-interval-longer",
        title="Interval longer than exposure duration",
        checklist_items=["Interval longer than exposure duration"],
        status="PASS" if ok else "FAIL",
        details={"summary": summary.as_dict(), "frames": completed_frames, "dispatch_gaps_s": gaps},
        trace_file=rec.path.name,
    )


def test_06_interval_shorter(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("06-interval-shorter")
    link = ctx.make_link(rec)
    _set_shutter_speed(link, "5", rec)
    print("  Running 3 frames at 3 s interval with 5 s exposure (verifying no catch-up burst)...", flush=True)

    completed_frames = []
    session = CaptureSession(
        link,
        target_frames=3,
        mode=SchedulerMode.INTERVAL,
        interval_s=3.0,
        raw_confirmed_on_camera=True,
        trace=rec,
        on_frame_completed=lambda f: completed_frames.append(f.as_dict()),
    )
    summary = session.run()
    ctx.expected_arw_shots += summary.acknowledged

    dispatches = [f["dispatched_at"] for f in completed_frames if f.get("dispatched_at") is not None]
    gaps = [round(dispatches[i] - dispatches[i - 1], 3) for i in range(1, len(dispatches))]
    print(f"  outcome : {summary.final_state.value} (ACK={summary.acknowledged}/3)")
    print(f"  gaps_s  : {gaps} (missed={summary.missed_slots}, late={summary.late_dispatches})")

    ok = (
        summary.final_state is SessionState.COMPLETED
        and summary.acknowledged == 3
        and summary.missed_slots > 0
        and all(g >= 5.0 for g in gaps)
    )
    return CheckResult(
        test_id="06-interval-shorter",
        title="Interval shorter than exposure — no accumulated bursts",
        checklist_items=["Interval shorter than exposure duration — no accumulated bursts"],
        status="PASS" if ok else "FAIL",
        details={"summary": summary.as_dict(), "frames": completed_frames, "dispatch_gaps_s": gaps},
        trace_file=rec.path.name,
    )


def test_07_cancel_waiting(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("07-cancel-waiting")
    link = ctx.make_link(rec)
    _set_shutter_speed(link, "1/100", rec)

    completed_frames = []
    session = CaptureSession(
        link,
        target_frames=5,
        mode=SchedulerMode.INTERVAL,
        interval_s=15.0,
        raw_confirmed_on_camera=True,
        trace=rec,
        on_frame_completed=lambda f: (
            completed_frames.append(f.as_dict()),
            _action("FRAME 1 DONE — WE ARE NOW WAITING 15s FOR FRAME 2. PRESS Ctrl+C NOW!"),
        ),
    )

    def _on_sigint(_signum, _frame) -> None:
        print("\n  [SIGINT received] cancelling session...", flush=True)
        session.cancel("operator SIGINT while waiting")

    prev = signal.signal(signal.SIGINT, _on_sigint)
    try:
        summary = session.run()
    finally:
        signal.signal(signal.SIGINT, prev)

    ctx.expected_arw_shots += summary.acknowledged
    print(f"  outcome : {summary.final_state.value} (ACK={summary.acknowledged}, finalized={summary.finalized})")
    ok = summary.final_state is SessionState.TERMINATED and summary.acknowledged == 1 and summary.finalized == 1
    return CheckResult(
        test_id="07-cancel-waiting",
        title="Cancel while waiting for next scheduled capture",
        checklist_items=["Cancel while waiting for the next scheduled capture"],
        status="PASS" if ok else "FAIL",
        details={"summary": summary.as_dict(), "frames": completed_frames},
        trace_file=rec.path.name,
    )


def test_08_cancel_during_exposure(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("08-cancel-during-exposure")
    link = ctx.make_link(rec)
    _set_shutter_speed(link, "10", rec)

    orig_take = link.take_picture
    take_calls = 0

    def _notifying_take(*, timeout: float = 40.0):
        nonlocal take_calls
        take_calls += 1
        _action("10s EXPOSURE STARTED! PRESS Ctrl+C RIGHT NOW (while shutter is open)!")
        return orig_take(timeout=timeout)

    link.take_picture = _notifying_take  # type: ignore[method-assign]

    completed_frames = []
    session = CaptureSession(
        link,
        target_frames=3,
        mode=SchedulerMode.INTERVAL,
        interval_s=20.0,
        raw_confirmed_on_camera=True,
        trace=rec,
        on_frame_completed=lambda f: completed_frames.append(f.as_dict()),
    )

    def _on_sigint(_signum, _frame) -> None:
        print("\n  [SIGINT received] cancelling session during exposure...", flush=True)
        session.cancel("operator SIGINT during exposure")

    prev = signal.signal(signal.SIGINT, _on_sigint)
    try:
        summary = session.run()
    finally:
        signal.signal(signal.SIGINT, prev)

    # Wait briefly for camera to finish saving if cancelled mid-10s exposure
    time.sleep(2.0)
    ctx.expected_arw_shots += summary.acknowledged
    ctx.ambiguous_shots += summary.ambiguous

    print(f"  outcome    : {summary.final_state.value} (ACK={summary.acknowledged}, AMB={summary.ambiguous}, FAIL={summary.failed})")
    print(f"  take_calls : {take_calls} (must be 1 — no frame 2 admitted)")

    ok = summary.final_state is SessionState.TERMINATED and take_calls == 1 and summary.finalized == 1
    return CheckResult(
        test_id="08-cancel-during-exposure",
        title="Cancel during exposure",
        checklist_items=["Cancel during exposure"],
        status="PASS" if ok else "FAIL",
        details={"summary": summary.as_dict(), "frames": completed_frames, "take_calls": take_calls},
        trace_file=rec.path.name,
    )


def test_09_wifi_drop_idle(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("09-wifi-drop-idle")
    link = ctx.make_link(rec)
    link.discover()  # ensure baseline UDN cached on this link
    _set_shutter_speed(link, "1/100", rec)

    completed_frames = []

    def _on_completed(frame) -> None:
        completed_frames.append(frame.as_dict())
        if frame.sequence == 1:
            _action(
                "FRAME 1 COMPLETE! TURN OFF LAPTOP WI-FI NOW (wait ~8s so Frame 2 hits disconnect), "
                "then TURN WI-FI BACK ON and reconnect to the camera's DIRECT- SSID!"
            )
            print("  (If auto-recovery finishes within 60s it will resume automatically; otherwise press [r] when prompted.)", flush=True)

    session = CaptureSession(
        link,
        target_frames=2,
        mode=SchedulerMode.INTERVAL,
        interval_s=10.0,
        raw_confirmed_on_camera=True,
        trace=rec,
        intervention_handler=_interactive_intervention,
        on_frame_completed=_on_completed,
    )
    summary = session.run()
    ctx.expected_arw_shots += summary.acknowledged

    id_matched = (
        ctx.baseline_identity is not None
        and session.identity is not None
        and ctx.baseline_identity.matches(session.identity)
    )
    print(f"  outcome    : {summary.final_state.value} (ACK={summary.acknowledged}/2)")
    print(f"  recoveries : {summary.successful_recoveries}/{summary.recovery_episodes} (attempts={summary.recovery_attempts})")
    print(f"  rebased    : {summary.rebased_count}")
    print(f"  ID match   : {id_matched} (UDN={session.identity.udn if session.identity else None})")

    ok = (
        summary.final_state is SessionState.COMPLETED
        and summary.acknowledged == 2
        and summary.successful_recoveries >= 1
        and id_matched
    )
    return CheckResult(
        test_id="09-wifi-drop-idle",
        title="Disconnect Wi-Fi while idle, then reconnect + identity verification",
        checklist_items=[
            "Disconnect Wi-Fi while idle, then reconnect",
            "Verify stable camera identity across reconnections",
        ],
        status="PASS" if ok else "FAIL",
        details={
            "summary": summary.as_dict(),
            "frames": completed_frames,
            "identity_matched_baseline": id_matched,
        },
        trace_file=rec.path.name,
    )


def test_10_wifi_drop_exposure(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("10-wifi-drop-exposure")
    link = ctx.make_link(rec)
    link.discover()
    _set_shutter_speed(link, "15", rec)

    orig_take = link.take_picture
    take_calls = 0

    def _notifying_take(*, timeout: float = 40.0):
        nonlocal take_calls
        take_calls += 1
        if take_calls == 1:
            _action(
                "15s EXPOSURE FIRED! TURN OFF LAPTOP WI-FI RIGHT NOW! "
                "Keep Wi-Fi OFF until you see F0001 -> AMBIGUOUS and recovery starts, "
                "then TURN WI-FI BACK ON, reconnect to DIRECT-, and authorize [r] if prompted."
            )
        return orig_take(timeout=timeout)

    link.take_picture = _notifying_take  # type: ignore[method-assign]

    completed_frames = []
    session = CaptureSession(
        link,
        target_frames=2,
        mode=SchedulerMode.INTERVAL,
        interval_s=20.0,
        raw_confirmed_on_camera=True,
        trace=rec,
        intervention_handler=_interactive_intervention,
        on_frame_completed=lambda f: completed_frames.append(f.as_dict()),
    )
    summary = session.run()
    ctx.expected_arw_shots += summary.acknowledged
    ctx.ambiguous_shots += summary.ambiguous

    f1 = completed_frames[0] if len(completed_frames) >= 1 else {}
    f2 = completed_frames[1] if len(completed_frames) >= 2 else {}
    no_duplicate = (
        f1.get("state") == "AMBIGUOUS"
        and f1.get("shutter_attempts") == 1
        and f2.get("state") == "ACKNOWLEDGED"
        and f2.get("shutter_attempts") == 1
        and take_calls == 2
    )
    id_matched = (
        ctx.baseline_identity is not None
        and session.identity is not None
        and ctx.baseline_identity.matches(session.identity)
    )

    print(f"  outcome      : {summary.final_state.value} (ACK={summary.acknowledged}, AMB={summary.ambiguous}, FAIL={summary.failed})")
    print(f"  F0001        : state={f1.get('state')}, shutter_attempts={f1.get('shutter_attempts')}")
    print(f"  F0002        : state={f2.get('state')}, shutter_attempts={f2.get('shutter_attempts')}")
    print(f"  total shots  : actTakePicture called {take_calls} time(s) (expected 2: 1 for F0001, 1 for F0002 — NO duplicate!)")
    print(f"  ID match     : {id_matched}")

    ok = summary.final_state is SessionState.COMPLETED and no_duplicate and id_matched
    return CheckResult(
        test_id="10-wifi-drop-exposure",
        title="Disconnect Wi-Fi during exposure — no duplicate capture",
        checklist_items=[
            "Disconnect Wi-Fi during exposure — no duplicate capture",
            "Verify stable camera identity across reconnections",
        ],
        status="PASS" if ok else "FAIL",
        details={
            "summary": summary.as_dict(),
            "frames": completed_frames,
            "take_calls": take_calls,
            "no_duplicate": no_duplicate,
            "identity_matched_baseline": id_matched,
        },
        trace_file=rec.path.name,
    )


def test_11_remove_sd_card(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("11-remove-sd-card")
    link = ctx.make_link(rec)
    _set_shutter_speed(link, "1/100", rec)

    _action("REMOVE THE SD CARD FROM THE CAMERA NOW (while camera stays on Wi-Fi), then press [Enter].")
    _ask("  Press [Enter] once SD card is removed: ")

    raw_storage_no_card = _dump_raw_event_storage(link, rec)
    snap_no_card = link.read_snapshot()
    print(f"  [observed no-card event] raw storageInformation = {raw_storage_no_card}")
    print(f"  [observed no-card snap ] status={snap_no_card.camera_status}, "
          f"actTakePicture={'actTakePicture' in snap_no_card.available_apis}, "
          f"storage_status={snap_no_card.storage_status}, "
          f"critical={snap_no_card.critical_intervention_reason}")

    interventions: list[dict[str, Any]] = []
    take_calls_before_reinsert = 0
    card_reinserted = False
    orig_take = link.take_picture

    def _guarded_take(*, timeout: float = 40.0):
        nonlocal take_calls_before_reinsert
        if not card_reinserted:
            take_calls_before_reinsert += 1
        return orig_take(timeout=timeout)

    link.take_picture = _guarded_take  # type: ignore[method-assign]

    def _sd_intervention(req: InterventionRequest) -> UserDecision:
        nonlocal card_reinserted
        interventions.append(
            {"phase": req.phase, "critical": req.critical, "reason": req.reason}
        )
        print(f"\n  *** USER NOTIFICATION RECEIVED: critical={req.critical}, reason={req.reason} ***", flush=True)
        _action("RE-INSERT THE SD CARD INTO THE CAMERA NOW, wait 3 seconds, then choose [r]econnect.")
        decision = _interactive_intervention(req)
        if decision is UserDecision.RECONNECT:
            card_reinserted = True
        return decision

    session = CaptureSession(
        link,
        target_frames=1,
        mode=SchedulerMode.IMMEDIATE,
        raw_confirmed_on_camera=True,
        trace=rec,
        intervention_handler=_sd_intervention,
    )
    summary = session.run()
    ctx.expected_arw_shots += summary.acknowledged

    print(f"  interventions             : {len(interventions)} -> {interventions}")
    print(f"  shutter calls w/o SD card : {take_calls_before_reinsert} (must be 0)")
    print(f"  outcome                   : {summary.final_state.value} (ACK={summary.acknowledged})")

    ok = (
        len(interventions) >= 1
        and all(i["critical"] for i in interventions)
        and take_calls_before_reinsert == 0
        and summary.final_state is SessionState.COMPLETED
        and summary.acknowledged == 1
    )
    return CheckResult(
        test_id="11-remove-sd-card",
        title="Remove SD card while idle — verify user notification",
        checklist_items=["Remove SD card while idle — verify user notification"],
        status="PASS" if ok else "FAIL",
        details={
            "raw_storage_without_card": raw_storage_no_card,
            "snapshot_without_card": {
                "camera_status": snap_no_card.camera_status,
                "act_available": "actTakePicture" in snap_no_card.available_apis,
                "storage_status": snap_no_card.storage_status,
                "critical_reason": snap_no_card.critical_intervention_reason,
            },
            "interventions": interventions,
            "shutter_calls_without_card": take_calls_before_reinsert,
            "summary": summary.as_dict(),
        },
        trace_file=rec.path.name,
    )


def test_12_manual_operation(ctx: ValidationContext) -> CheckResult:
    rec = ctx.make_recorder("12-manual-operation")
    link = ctx.make_link(rec)
    _set_shutter_speed(link, "1/100", rec)

    completed_frames = []

    def _on_completed(frame) -> None:
        completed_frames.append(frame.as_dict())
        if frame.sequence == 1:
            _action(
                "FRAME 1 COMPLETE! NOW OPERATE THE CAMERA MANUALLY (press MENU or turn a dial / "
                "enter Playback on the camera body for ~12s), then exit MENU back to shooting screen."
            )

    session = CaptureSession(
        link,
        target_frames=3,
        mode=SchedulerMode.INTERVAL,
        interval_s=10.0,
        raw_confirmed_on_camera=True,
        trace=rec,
        intervention_handler=_interactive_intervention,
        on_frame_completed=_on_completed,
    )
    summary = session.run()
    ctx.expected_arw_shots += summary.acknowledged
    ctx.ambiguous_shots += summary.ambiguous

    note = _ask("  Briefly note what you pressed on the camera body & what happened: ", default="manual menu/dial test")
    return CheckResult(
        test_id="12-manual-operation",
        title="Camera operated manually during active session",
        checklist_items=["Check behaviour when camera is operated manually during an active session"],
        status="PASS" if summary.final_state is SessionState.COMPLETED else "OBSERVED",
        details={"summary": summary.as_dict(), "frames": completed_frames},
        notes=[f"Operator note: {note}"],
        trace_file=rec.path.name,
    )


def test_13_sd_card_arw_check(ctx: ValidationContext) -> CheckResult:
    print(f"  Expected acknowledged shots : {ctx.expected_arw_shots}")
    print(f"  Ambiguous shots (may exist) : {ctx.ambiguous_shots} (test 08/10 Wi-Fi drop during exposure)")
    _action(
        "Inspect the SD card (on camera playback or card reader) and confirm:\n"
        "    1. Actual .ARW files were written for the captures (including the 30 s exposure).\n"
        "    2. Test 10 (Wi-Fi drop during 15 s exposure) produced at most ONE photo for F0001 + ONE for F0002 (NO duplicate!)."
    )
    arw_ok = _ask("  Did you confirm actual .ARW files (including 30 s) with NO duplicate from Test 10? [y/n]: ").lower()
    note = _ask("  Any SD card observations (file count, sizes, notes): ", default="")

    return CheckResult(
        test_id="13-sd-card-arw-check",
        title="Confirm actual ARW files on SD card",
        checklist_items=["Confirm actual ARW files on SD card"],
        status="PASS" if arw_ok in ("y", "yes") else "FAIL",
        details={
            "expected_acknowledged": ctx.expected_arw_shots,
            "ambiguous_shots": ctx.ambiguous_shots,
            "operator_confirmed_arw": arw_ok in ("y", "yes"),
        },
        notes=[note] if note else [],
    )


# ----------------------------------------------------------------- registry


@dataclass(frozen=True)
class TestSpec:
    test_id: str
    title: str
    prep: list[str]
    fn: Callable[[ValidationContext], CheckResult]


TESTS: tuple[TestSpec, ...] = (
    TestSpec(
        "00-ssdp-pair",
        "SSDP discovery & initial pairing",
        [
            "Turn on Sony A7 II, launch 'Smart Remote Control', dial set to M mode.",
            "Connect laptop Wi-Fi to the camera's DIRECT- SSID.",
            "Insert an SD card with free space.",
        ],
        test_00_ssdp_pair,
    ),
    TestSpec(
        "01-raw-gate",
        "Verify RAW confirmation requirement",
        ["No physical changes needed; tests pre-session RAW gate (0 shutters on A7 II)."],
        test_01_raw_gate,
    ),
    TestSpec(
        "02-short-exposure",
        "Short exposure: 1/100 s + IDLE/actTakePicture + overhead < 1 s",
        ["Lens cap can be on or off; 1 shutter actuation at 1/100 s."],
        test_02_short_exposure,
    ),
    TestSpec(
        "03-long-exposure-30s",
        "Long exposure: 30 s (<= 5 API requests, LENR off) + IDLE/actTakePicture",
        [
            "Ensure 'Long Exposure NR' (LENR) is OFF in the camera menu (standard astro setting).",
            "1 shutter actuation at 30 s (~35–40 s total with LENR OFF).",
        ],
        test_03_long_exposure_30s,
    ),
    TestSpec(
        "04-immediate-5",
        "Immediate mode: 5 consecutive captures",
        ["5 consecutive shutter actuations at 1/100 s."],
        test_04_immediate_5,
    ),
    TestSpec(
        "05-interval-longer",
        "Interval longer than exposure duration (3 x 8 s @ 1/100 s)",
        ["3 shutter actuations spaced 8 s apart (~16 s total)."],
        test_05_interval_longer,
    ),
    TestSpec(
        "06-interval-shorter",
        "Interval shorter than exposure duration (3 x 3 s @ 5 s) — no bursts",
        ["3 shutter actuations at 5 s each with 3 s interval (~20–35 s total)."],
        test_06_interval_shorter,
    ),
    TestSpec(
        "07-cancel-waiting",
        "Cancel while waiting for next scheduled capture",
        [
            "Takes Frame 1 at 1/100 s, then waits 15 s for Frame 2.",
            "Press Ctrl+C when prompted during the 15 s wait.",
        ],
        test_07_cancel_waiting,
    ),
    TestSpec(
        "08-cancel-during-exposure",
        "Cancel during exposure",
        [
            "Starts a 10 s exposure.",
            "Press Ctrl+C right after you see the banner '10s EXPOSURE STARTED!'.",
        ],
        test_08_cancel_during_exposure,
    ),
    TestSpec(
        "09-wifi-drop-idle",
        "Disconnect Wi-Fi while idle, then reconnect + identity verification",
        [
            "Takes Frame 1 at 1/100 s, then waits 10 s for Frame 2.",
            "When prompted after Frame 1: TURN OFF LAPTOP WI-FI, wait ~8 s, then TURN WI-FI BACK ON & reconnect to DIRECT-.",
        ],
        test_09_wifi_drop_idle,
    ),
    TestSpec(
        "10-wifi-drop-exposure",
        "MOST IMPORTANT: Disconnect Wi-Fi during exposure — no duplicate capture",
        [
            "Starts a 15 s exposure (Frame 1 of 2).",
            "AS SOON AS YOU SEE '15s EXPOSURE FIRED!': TURN OFF LAPTOP WI-FI IMMEDIATELY!",
            "Wait until F0001 logs AMBIGUOUS and recovery starts, then TURN WI-FI BACK ON & reconnect to DIRECT-.",
        ],
        test_10_wifi_drop_exposure,
    ),
    TestSpec(
        "11-remove-sd-card",
        "Remove SD card while idle — verify user notification",
        [
            "You will be prompted to REMOVE the SD card while camera stays on.",
            "After Reticle notifies you, RE-INSERT the SD card and authorize [r]econnect.",
        ],
        test_11_remove_sd_card,
    ),
    TestSpec(
        "12-manual-operation",
        "Camera operated manually during active session",
        [
            "Takes 3 frames at 10 s interval.",
            "After Frame 1: press MENU / Playback or turn dials on camera body for ~12 s, then exit back to shooting.",
        ],
        test_12_manual_operation,
    ),
    TestSpec(
        "13-sd-card-arw-check",
        "Confirm actual ARW files on SD card & zero duplicates",
        ["Check SD card playback or card reader for .ARW files and verify Test 10 had no duplicate."],
        test_13_sd_card_arw_check,
    ),
)


def _render_markdown(ctx: ValidationContext) -> str:
    lines = [
        "# Reticle Phase 1 — Physical Hardware Validation Report",
        "",
        f"- Generated: `{datetime.now().isoformat(timespec='seconds')}`",
        f"- Endpoint: `{ctx.endpoint or 'N/A'}`",
        f"- Identity: `{json.dumps(ctx.baseline_identity.as_dict()) if ctx.baseline_identity else 'N/A'}`",
        f"- Expected ACK shots: `{ctx.expected_arw_shots}` | Ambiguous shots: `{ctx.ambiguous_shots}`",
        "",
        "## Test Results",
        "",
        "| Test | Status | Checklist Items | Trace |",
        "| --- | --- | --- | --- |",
    ]
    for r in ctx.results:
        items = "; ".join(r.checklist_items)
        lines.append(f"| `{r.test_id}` {r.title} | **{r.status}** | {items} | `{r.trace_file or '-'}` |")

    lines.append("")
    lines.append("## Details & Notes")
    lines.append("")
    for r in ctx.results:
        lines.append(f"### `{r.test_id}` — {r.title} ({r.status})")
        for note in r.notes:
            lines.append(f"- {note}")
        if r.details:
            lines.append("```json")
            lines.append(json.dumps(r.details, indent=2, default=str)[:4000])
            lines.append("```")
        lines.append("")
    return "\n".join(lines)


def _write_reports(ctx: ValidationContext) -> None:
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "endpoint": ctx.endpoint,
        "baseline_identity": ctx.baseline_identity.as_dict() if ctx.baseline_identity else None,
        "expected_arw_shots": ctx.expected_arw_shots,
        "ambiguous_shots": ctx.ambiguous_shots,
        "results": [r.as_dict() for r in ctx.results],
    }
    (ctx.out_dir / "report.json").write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    (ctx.out_dir / "report.md").write_text(_render_markdown(ctx), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Interactive offline Phase 1 hardware validation for Sony A7 II")
    parser.add_argument("--list", action="store_true", help="list all tests and exit")
    parser.add_argument("--from", dest="start_from", default="", help="start from test prefix (e.g. 07)")
    parser.add_argument("--only", default="", help="comma-separated test prefixes to run (e.g. 00,01,10)")
    parser.add_argument("--endpoint", default="", help="optional endpoint (skips needing 00 if resuming)")
    args = parser.parse_args(argv)

    if args.list:
        for spec in TESTS:
            print(f"{spec.test_id:<26} {spec.title}")
        return 0

    only_prefixes = [p.strip() for p in args.only.split(",") if p.strip()] if args.only else []
    selected: list[TestSpec] = []
    started = not bool(args.start_from)
    for spec in TESTS:
        if args.start_from and spec.test_id.startswith(args.start_from):
            started = True
        if only_prefixes:
            if any(spec.test_id.startswith(p) for p in only_prefixes):
                selected.append(spec)
        elif started:
            selected.append(spec)

    if not selected:
        print("No tests matched selection.")
        return 2

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = REPO / "artifacts" / f"phase1-hw-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx = ValidationContext(out_dir=out_dir, endpoint=args.endpoint)

    _banner("Reticle Phase 1 — Offline Physical Hardware Validation (Sony A7 II)")
    print(f"  Artifacts directory: {out_dir}")
    print(f"  Tests queued       : {len(selected)}")

    # If resuming without 00-ssdp-pair and no --endpoint given, auto-pair first.
    if not ctx.endpoint and selected[0].test_id != "00-ssdp-pair":
        print("\n  Resuming without --endpoint; running SSDP pairing first...")
        pair_res = test_00_ssdp_pair(ctx)
        ctx.results.append(pair_res)
        _write_reports(ctx)
        if not ctx.endpoint:
            print("\n  Cannot proceed without camera endpoint. Reconnect to DIRECT- Wi-Fi and retry.")
            return 2

    for spec in selected:
        choice = _pause_before(spec.test_id, spec.title, spec.prep)
        if choice == "quit":
            break
        if choice == "skip":
            ctx.results.append(
                CheckResult(test_id=spec.test_id, title=spec.title, checklist_items=[], status="SKIPPED")
            )
            _write_reports(ctx)
            continue

        try:
            res = spec.fn(ctx)
        except Exception as exc:  # noqa: BLE001
            res = CheckResult(
                test_id=spec.test_id,
                title=spec.title,
                checklist_items=[],
                status="ERROR",
                notes=[f"{type(exc).__name__}: {exc}"],
            )
        ctx.results.append(res)
        _write_reports(ctx)
        print(f"\n  ==> [{res.test_id}] {res.status}", flush=True)
        for note in res.notes:
            print(f"      note: {note}", flush=True)

        if spec.test_id == "00-ssdp-pair" and not ctx.endpoint:
            print("\n  SSDP pairing failed; stopping here. Reconnect to camera Wi-Fi and re-run.")
            break

    _banner("Hardware Validation Finished")
    for r in ctx.results:
        print(f"  {r.test_id:<26} {r.status}")
    print(f"\n  Report (Markdown): {out_dir / 'report.md'}")
    print(f"  Report (JSON)    : {out_dir / 'report.json'}")
    print("  Reconnect to internet and share report.md (or report.json) for review!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
