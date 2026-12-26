#!/usr/bin/env python3
"""Reticle Phase 1 command-line entrypoint.

Runs bounded interval or immediate capture sessions using the five Phase 1
state machines, writing a JSONL evidence trace and a final ``summary.json``
under ``artifacts/``.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from phase0.reticle0.recorder import Recorder  # noqa: E402
from phase1.engine import __version__  # noqa: E402
from phase1.engine.camera import SonyCameraLink  # noqa: E402
from phase1.engine.policy import DEFAULT_POLICY, MAX_SESSION_FRAMES  # noqa: E402
from phase1.engine.recovery import UserDecision  # noqa: E402
from phase1.engine.scheduler import SchedulerMode  # noqa: E402
from phase1.engine.session import CaptureSession, InterventionRequest  # noqa: E402
from phase1.engine.state import SessionState  # noqa: E402


def _artifact_dir(tag: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = REPO / "artifacts" / f"{stamp}-phase1-{tag}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _interactive_intervention(req: InterventionRequest) -> UserDecision:
    print(f"\n[INTERVENTION REQUIRED] phase={req.phase} critical={req.critical}")
    print(f"  reason   : {req.reason}")
    print(f"  progress : {req.finalized_frames}/{req.target_frames} finalized (active={req.active_frame_id})")
    while True:
        try:
            choice = input("  Authorize [r]econnect or [t]erminate? ").strip().lower()
        except EOFError:
            return UserDecision.TERMINATE
        if choice in ("r", "reconnect"):
            return UserDecision.RECONNECT
        if choice in ("t", "terminate", "q", "quit"):
            return UserDecision.TERMINATE


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="phase1/run.py",
        description="Reticle Phase 1 - reliable remote capture and interval photography",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--mode", choices=("interval", "immediate"), default="interval")
    parser.add_argument("--count", type=int, required=True, help=f"logical frames (1..{MAX_SESSION_FRAMES})")
    parser.add_argument("--interval", type=float, default=None, help="interval in seconds (required for interval mode)")
    parser.add_argument("--endpoint", default="", help="skip SSDP discovery and connect directly")
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="automatically terminate instead of prompting when user intervention is required",
    )
    parser.add_argument(
        "--raw-confirmed",
        action="store_true",
        help="confirm RAW is configured on-camera when firmware does not expose stillQuality via API (e.g. Sony A7 II)",
    )
    parser.add_argument(
        "--allow-non-raw",
        action="store_true",
        help="explicitly opt out of pre-session RAW capture validation",
    )
    parser.add_argument("--quiet", action="store_true", help="suppress per-RPC console echo")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    mode = SchedulerMode.INTERVAL if args.mode == "interval" else SchedulerMode.IMMEDIATE
    if not (1 <= args.count <= MAX_SESSION_FRAMES):
        print(f"Error: --count must be in [1, {MAX_SESSION_FRAMES}]")
        return 2
    if mode is SchedulerMode.INTERVAL and (args.interval is None or args.interval <= 0):
        print("Error: --interval > 0 is required in interval mode")
        return 2

    out = _artifact_dir(args.mode)
    recorder = Recorder(out / "trace.jsonl", echo=not args.quiet)
    link = SonyCameraLink(args.endpoint, recorder=recorder)
    if link.is_simulated:
        recorder.simulated = True
        print("*** SIMULATED CAMERA - results are not hardware measurements ***")

    handler = (lambda _req: UserDecision.TERMINATE) if args.non_interactive else _interactive_intervention
    session = CaptureSession(
        link,
        target_frames=args.count,
        mode=mode,
        interval_s=args.interval,
        require_raw=not args.allow_non_raw,
        raw_confirmed_on_camera=args.raw_confirmed,
        policy=DEFAULT_POLICY,
        trace=recorder,
        intervention_handler=handler,
        on_frame_completed=lambda f: print(
            f"  frame {f.frame_id} ({f.sequence}/{args.count}) -> {f.state.value} "
            f"(attempts={f.shutter_attempts}, api={f.api_requests})"
        ),
    )

    def _on_sigint(_signum, _frame) -> None:
        print("\nCancellation requested; closing scheduler and resolving active work...")
        session.cancel("SIGINT")

    prev_handler = signal.signal(signal.SIGINT, _on_sigint)
    try:
        summary = session.run()
    finally:
        signal.signal(signal.SIGINT, prev_handler)

    summary_path = out / "summary.json"
    summary_path.write_text(json.dumps(summary.as_dict(), indent=2), encoding="utf-8")

    print("\nSession Summary")
    print("---------------")
    print(f"state        : {summary.final_state.value}")
    print(f"provenance   : {'simulated' if summary.simulated else 'hardware'}")
    print(f"RAW check    : {(summary.raw_validation or {}).get('status', 'N/A')}")
    print(f"frames       : {summary.finalized}/{summary.target_frames} "
          f"(ACK={summary.acknowledged}, FAILED={summary.failed}, AMBIGUOUS={summary.ambiguous})")
    print(f"retries      : {summary.total_retries}")
    print(f"API requests : {summary.total_api_requests}")
    print(f"recoveries   : {summary.successful_recoveries}/{summary.recovery_episodes} "
          f"(attempts={summary.recovery_attempts}, user_interventions={summary.user_interventions})")
    print(f"summary      : {summary_path}")
    print(f"trace        : {out / 'trace.jsonl'}")

    return 0 if summary.final_state is SessionState.COMPLETED else 4


if __name__ == "__main__":
    raise SystemExit(main())
