"""Isolated Reticle benchmark worker subprocess.

Each independent benchmark run executes inside a fresh OS process via:
    python -m phase2a.worker --workload-json <path> --endpoint <url> ...

This ensures:
* Clean Python heap, RSS, PeakRSS, and process CPU accounting per run.
* True isolation between the Reticle process and the standalone simulator process.
* Exact real-monotonic decomposition of engine compute, network communication,
  camera processing, and intentional waiting without touching ``phase1/engine/``.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import tracemalloc
from pathlib import Path
from typing import Any

# Measure import time right at process entry for --startup-probe.
_T_WORKER_ENTRY_NS = time.perf_counter_ns()

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from phase1.engine.policy import Policy  # noqa: E402
from phase1.engine.recovery import UserDecision  # noqa: E402
from phase1.engine.scheduler import SchedulerMode  # noqa: E402
from phase1.engine.session import CaptureSession  # noqa: E402
from phase2.phase2a.instrumentation import (  # noqa: E402
    InProcessBenchmarkCameraLink,
    TimedCameraLink,
    TimedClock,
    make_http_camera_link,
)
from phase2.phase2a.metrics import InMemoryMetricsSink, compute_stats  # noqa: E402
from phase2.phase2a.sysinfo import sample_process  # noqa: E402
from phase2.phase2a.workloads import WorkloadSpec  # noqa: E402

_T_IMPORTS_DONE_NS = time.perf_counter_ns()


class _BenchmarkTraceObserver:
    """Zero-allocation-heavy external trace observer capturing recovery episodes & frame start."""

    def __init__(self, clock: TimedClock, link: TimedCameraLink) -> None:
        self._clock = clock
        self._link = link
        self._recovery_start_ns: int | None = None
        self._recovery_start_sleep_s: float = 0.0
        self._recovery_start_net_s: float = 0.0
        self.recovery_episodes: list[dict[str, float]] = []

    def event(self, kind: str, **fields: Any) -> None:
        if kind != "transition":
            return
        machine = fields.get("machine")
        src = fields.get("src")
        dst = fields.get("dst")
        if machine == "recovery":
            if src == "INACTIVE" and dst == "RECOVERING":
                self._recovery_start_ns = time.perf_counter_ns()
                self._recovery_start_sleep_s = self._clock.total_sleep_s
                self._recovery_start_net_s = self._link.total_network_comm_s
            elif src == "RECOVERING" and dst == "INACTIVE" and self._recovery_start_ns is not None:
                total_ms = (time.perf_counter_ns() - self._recovery_start_ns) / 1e6
                wait_ms = (self._clock.total_sleep_s - self._recovery_start_sleep_s) * 1000.0
                net_ms = (self._link.total_network_comm_s - self._recovery_start_net_s) * 1000.0
                self.recovery_episodes.append(
                    {
                        "total_ms": round(total_ms, 4),
                        "backoff_wait_ms": round(wait_ms, 4),
                        "probe_network_ms": round(net_ms, 4),
                        "engine_overhead_ms": round(max(0.0, total_ms - wait_ms - net_ms), 4),
                    }
                )
                self._recovery_start_ns = None


def _run_startup_probe(endpoint: str, descriptor_url: str) -> dict[str, Any]:
    import_ms = (_T_IMPORTS_DONE_NS - _T_WORKER_ENTRY_NS) / 1e6
    c0 = time.process_time_ns()
    t0 = time.perf_counter_ns()

    link = make_http_camera_link(endpoint, descriptor_url, scenario="startup_probe")
    try:
        ident, err = link.verify_identity()
        if ident is None:
            raise RuntimeError(f"startup identity check failed: {err}")
        snap = link.read_snapshot()
        if not snap.is_ready_for_capture:
            raise RuntimeError(f"startup camera not ready: {snap.camera_status}")
    finally:
        link.close()

    init_verify_ms = (time.perf_counter_ns() - t0) / 1e6
    worker_cpu_ms = (time.process_time_ns() - c0) / 1e6
    ps = sample_process()
    return {
        "import_ms": round(import_ms, 3),
        "init_verify_ms": round(init_verify_ms, 3),
        "worker_cpu_ms": round(worker_cpu_ms, 3),
        "worker_rss_mib": round(ps.rss_bytes / (1024 * 1024), 3),
        "worker_peak_rss_mib": round(ps.peak_rss_bytes / (1024 * 1024), 3),
    }


def execute_workload(
    spec: WorkloadSpec,
    *,
    endpoint: str,
    descriptor_url: str,
) -> dict[str, Any]:
    """Execute one workload in this process and return complete decomposed telemetry."""
    tracemalloc.start()
    proc_before = sample_process()
    sink = InMemoryMetricsSink()
    clock = TimedClock(sink=sink, scenario=spec.workload_id)

    if spec.transport == "in_process":
        inner = InProcessBenchmarkCameraLink(spec.sim)
        link = TimedCameraLink(
            inner,
            transport_label="in_process",
            scenario=spec.workload_id,
            sink=sink,
        )
    else:
        link = make_http_camera_link(
            endpoint,
            descriptor_url,
            scenario=spec.workload_id,
            sink=sink,
        )

    observer = _BenchmarkTraceObserver(clock, link)
    policy = Policy(recovery_attempt_delays_s=spec.recovery_attempt_delays_s)
    mode = SchedulerMode.INTERVAL if spec.mode == "INTERVAL" else SchedulerMode.IMMEDIATE

    # Per-frame snapshot baselines (captured after previous frame completes)
    frame_samples: list[dict[str, Any]] = []
    memory_samples: list[dict[str, Any]] = []

    cursor = {
        "wall_ns": 0,
        "cpu_ns": 0,
        "net_s": 0.0,
        "cam_s": 0.0,
        "sleep_s": 0.0,
        "link_cpu_s": 0.0,
        "rebased_before": 0,
    }

    cancel_requested_ns: list[int] = []
    cancel_thread: threading.Thread | None = None
    session_ref: list[CaptureSession] = []

    def _schedule_cancel(delay_ms: float) -> None:
        def _fire() -> None:
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            cancel_requested_ns.append(time.perf_counter_ns())
            if session_ref:
                session_ref[0].cancel("benchmark cancellation")

        nonlocal cancel_thread
        cancel_thread = threading.Thread(target=_fire, daemon=True)
        cancel_thread.start()

    if spec.cancel_mode == "during_exposure":
        # Fire cancellation shortly after first actTakePicture begins
        orig_take = link.take_picture
        fired_cancel = False

        def _cancelling_take(*, timeout: float = 40.0):
            nonlocal fired_cancel
            if not fired_cancel:
                fired_cancel = True
                _schedule_cancel(spec.cancel_delay_ms)
            return orig_take(timeout=timeout)

        link.take_picture = _cancelling_take  # type: ignore[method-assign]

    def _on_frame_completed(frame) -> None:
        now_ns = time.perf_counter_ns()
        cpu_ns = time.process_time_ns()

        wall_ms = (now_ns - cursor["wall_ns"]) / 1e6
        total_cpu_ms = (cpu_ns - cursor["cpu_ns"]) / 1e6
        net_ms = (link.total_network_comm_s - cursor["net_s"]) * 1000.0
        cam_ms = (link.total_camera_processing_s - cursor["cam_s"]) * 1000.0
        wait_ms = (clock.total_sleep_s - cursor["sleep_s"]) * 1000.0
        link_cpu_ms = (link.total_link_cpu_s - cursor["link_cpu_s"]) * 1000.0

        # Engine compute excludes network I/O, simulated camera processing, and intentional sleeps.
        engine_wall_ms = max(0.0, wall_ms - net_ms - cam_ms - wait_ms)
        engine_cpu_ms = max(0.0, total_cpu_ms - link_cpu_ms)

        # Scheduler jitter for interval mode (exclude frame 1 startup anchor & post-recovery rebased frames)
        jitter_ms: float | None = None
        rebased_now = session_ref[0].scheduler.rebased_count if session_ref else 0
        if (
            mode is SchedulerMode.INTERVAL
            and frame.sequence > 1
            and rebased_now == cursor["rebased_before"]
            and frame.scheduled_at is not None
            and frame.dispatched_at is not None
        ):
            jitter_ms = (frame.dispatched_at - frame.scheduled_at) * 1000.0
            sink.observe("reticle_scheduler_jitter_seconds", jitter_ms / 1000.0, {"scenario": spec.workload_id})

        sink.observe("reticle_engine_frame_compute_seconds", engine_wall_ms / 1000.0, {"scenario": spec.workload_id, "mode": spec.mode})
        sink.observe("reticle_engine_frame_wall_seconds", wall_ms / 1000.0, {"scenario": spec.workload_id, "mode": spec.mode, "outcome": frame.state.value})
        sink.inc("reticle_frames_total", 1.0, {"scenario": spec.workload_id, "outcome": frame.state.value})

        frame_samples.append(
            {
                "seq": frame.sequence,
                "state": frame.state.value,
                "api_requests": frame.api_requests,
                "frame_wall_ms": round(wall_ms, 4),
                "engine_compute_ms": round(engine_wall_ms, 4),
                "engine_cpu_ms": round(engine_cpu_ms, 4),
                "total_proc_cpu_ms": round(total_cpu_ms, 4),
                "network_comm_ms": round(net_ms, 4),
                "camera_processing_ms": round(cam_ms, 4),
                "intentional_wait_ms": round(wait_ms, 4),
                "scheduler_jitter_ms": round(jitter_ms, 4) if jitter_ms is not None else None,
            }
        )

        # Advance cursor for next frame
        cursor["wall_ns"] = time.perf_counter_ns()
        cursor["cpu_ns"] = time.process_time_ns()
        cursor["net_s"] = link.total_network_comm_s
        cursor["cam_s"] = link.total_camera_processing_s
        cursor["sleep_s"] = clock.total_sleep_s
        cursor["link_cpu_s"] = link.total_link_cpu_s
        cursor["rebased_before"] = rebased_now

        if spec.memory_sample_every > 0 and (
            frame.sequence == 1
            or frame.sequence % spec.memory_sample_every == 0
            or frame.sequence == spec.target_frames
        ):
            ps = sample_process()
            cur_heap, peak_heap = tracemalloc.get_traced_memory()
            memory_samples.append(
                {
                    "frame": frame.sequence,
                    "rss_mib": round(ps.rss_bytes / (1024 * 1024), 3),
                    "peak_rss_mib": round(ps.peak_rss_bytes / (1024 * 1024), 3),
                    "py_heap_mib": round(cur_heap / (1024 * 1024), 3),
                    "py_peak_heap_mib": round(peak_heap / (1024 * 1024), 3),
                }
            )

        if spec.cancel_mode == "while_waiting" and frame.sequence == 1:
            _schedule_cancel(spec.cancel_delay_ms)

    session = CaptureSession(
        link,
        target_frames=spec.target_frames,
        mode=mode,
        interval_s=spec.interval_s,
        auto_refill_immediate=True,
        raw_confirmed_on_camera=True,
        policy=policy,
        clock=clock,
        trace=observer,
        intervention_handler=lambda _req: UserDecision.TERMINATE,
        on_frame_completed=_on_frame_completed,
    )
    session_ref.append(session)

    # Record baseline right before session.run()
    t_run_start = time.perf_counter_ns()
    c_run_start = time.process_time_ns()
    cursor["wall_ns"] = t_run_start
    cursor["cpu_ns"] = c_run_start

    summary = session.run()

    t_run_end = time.perf_counter_ns()
    c_run_end = time.process_time_ns()

    if cancel_thread is not None:
        cancel_thread.join(timeout=2.0)

    link.close()
    cancel_latency_ms: float | None = None
    if cancel_requested_ns:
        cancel_latency_ms = max(0.0, (t_run_end - cancel_requested_ns[0]) / 1e6)

    proc_after = sample_process()
    py_cur_bytes, py_peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    total_wall_s = (t_run_end - t_run_start) / 1e9
    total_cpu_s = (c_run_end - c_run_start) / 1e9

    # Exclude frame 1 from per-frame wall/network stats on non-cancel runs because
    # frame 1's cursor started before session._initialize(); keep frame 1 separated!
    steady_samples = frame_samples[1:] if len(frame_samples) > 1 else frame_samples
    jitters = [s["scheduler_jitter_ms"] for s in frame_samples if s["scheduler_jitter_ms"] is not None]

    def _stat_or_none(vals: list[float]) -> dict[str, Any] | None:
        st = compute_stats(vals)
        return st.as_dict(decimals=4) if st is not None else None

    return {
        "workload_id": spec.workload_id,
        "transport": spec.transport,
        "final_state": summary.final_state.value,
        "target_frames": spec.target_frames,
        "finalized_frames": summary.finalized,
        "outcomes": {
            "acknowledged": summary.acknowledged,
            "failed": summary.failed,
            "ambiguous": summary.ambiguous,
        },
        "total_api_requests": summary.total_api_requests,
        "max_api_requests_per_frame": summary.max_api_requests_per_frame,
        "link_rpc_count": link.rpc_count,
        "link_calls_by_op": link.calls_by_op,
        "timing_breakdown_s": {
            "total_wall_s": round(total_wall_s, 6),
            "reticle_proc_cpu_s": round(total_cpu_s, 6),
            "engine_only_cpu_s": round(max(0.0, total_cpu_s - link.total_link_cpu_s), 6),
            "link_client_cpu_s": round(link.total_link_cpu_s, 6),
            "network_comm_s": round(link.total_network_comm_s, 6),
            "camera_processing_s": round(link.total_camera_processing_s, 6),
            "intentional_wait_s": round(clock.total_sleep_s, 6),
            "engine_non_io_wall_s": round(
                max(0.0, total_wall_s - link.total_network_comm_s - link.total_camera_processing_s - clock.total_sleep_s),
                6,
            ),
        },
        "per_frame_ms": {
            "frame_wall_ms": _stat_or_none([s["frame_wall_ms"] for s in steady_samples]),
            "engine_compute_ms": _stat_or_none([s["engine_compute_ms"] for s in steady_samples]),
            "engine_cpu_ms": _stat_or_none([s["engine_cpu_ms"] for s in steady_samples]),
            "total_proc_cpu_ms": _stat_or_none([s["total_proc_cpu_ms"] for s in steady_samples]),
            "network_comm_ms": _stat_or_none([s["network_comm_ms"] for s in steady_samples]),
            "camera_processing_ms": _stat_or_none([s["camera_processing_ms"] for s in steady_samples]),
            "intentional_wait_ms": _stat_or_none([s["intentional_wait_ms"] for s in steady_samples]),
            "scheduler_jitter_ms": _stat_or_none(jitters),
        },
        "recovery": {
            "episodes_summary": summary.recovery_episodes,
            "attempts": summary.recovery_attempts,
            "successful": summary.successful_recoveries,
            "measured_episodes": observer.recovery_episodes,
            "recovery_total_ms": _stat_or_none([e["total_ms"] for e in observer.recovery_episodes]),
            "recovery_probe_ms": _stat_or_none([e["probe_network_ms"] for e in observer.recovery_episodes]),
            "recovery_backoff_wait_ms": _stat_or_none([e["backoff_wait_ms"] for e in observer.recovery_episodes]),
        },
        "cancellation": {
            "cancel_mode": spec.cancel_mode,
            "cancel_latency_ms": round(cancel_latency_ms, 4) if cancel_latency_ms is not None else None,
        },
        "scheduling": {
            "missed_slots": summary.missed_slots,
            "late_dispatches": summary.late_dispatches,
            "rebased_count": summary.rebased_count,
        },
        "reticle_process": {
            "pid": proc_after.pid,
            "rss_before_mib": round(proc_before.rss_bytes / (1024 * 1024), 3),
            "rss_after_mib": round(proc_after.rss_bytes / (1024 * 1024), 3),
            "peak_rss_mib": round(proc_after.peak_rss_bytes / (1024 * 1024), 3),
            "rss_growth_mib": round((proc_after.rss_bytes - proc_before.rss_bytes) / (1024 * 1024), 3),
            "py_heap_after_mib": round(py_cur_bytes / (1024 * 1024), 3),
            "py_heap_peak_mib": round(py_peak_bytes / (1024 * 1024), 3),
            "cpu_time_s": round(total_cpu_s, 6),
        },
        "memory_timeline": memory_samples,
        "frame_samples": frame_samples,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated Reticle Phase 2A benchmark worker")
    parser.add_argument("--startup-probe", action="store_true")
    parser.add_argument("--workload-json", default="")
    parser.add_argument("--endpoint", default="")
    parser.add_argument("--descriptor-url", default="")
    parser.add_argument("--output", default="")
    args = parser.parse_args(argv)

    if args.startup_probe:
        result = _run_startup_probe(args.endpoint, args.descriptor_url)
        print(json.dumps(result), flush=True)
        return 0

    spec_data = json.loads(Path(args.workload_json).read_text(encoding="utf-8"))
    spec = WorkloadSpec.from_dict(spec_data)
    result = execute_workload(spec, endpoint=args.endpoint, descriptor_url=args.descriptor_url)

    if args.output:
        Path(args.output).write_text(json.dumps(result, indent=2), encoding="utf-8")
    else:
        print(json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
