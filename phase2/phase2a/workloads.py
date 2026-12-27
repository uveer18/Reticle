"""Language-neutral benchmark workload definitions (Requirement 10).

A future Java implementation of Reticle can load the exported ``workloads.json``
directly, configure the exact same standalone ``sim_server.py`` subprocess via
``POST /_bench/configure``, execute the identical workload sequence, and compare
results apples-to-apples against the Python baseline.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class SimProfile:
    """Configuration applied to the standalone HTTP benchmark simulator."""

    network_latency_ms: float = 0.0        # Simulated Wi-Fi one-way/RTT delay added by simulator
    exposure_ms: float = 0.0               # Simulated camera shutter exposure duration
    processing_ms: float = 0.0             # Simulated camera RAW processing & save duration
    ready_busy_polls: int = 0              # StillSaving getEvent responses after ACK before IDLE
    disconnect_every_n_frames: int = 0     # Drop HTTP connections after every Nth frame (0=off)
    disconnect_duration_ms: float = 0.0    # Duration of each simulated outage window
    use_long_exposure_40403: bool = False  # Return 40403 on actTakePicture -> awaitTakePicture
    shutter_speed: str = "1/100"           # Advertised shutter speed string

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SimProfile:
        return cls(**data)


@dataclass(frozen=True)
class WorkloadSpec:
    """Complete specification for one Phase 2A benchmark scenario."""

    workload_id: str
    title: str
    category: str  # "latency" | "endurance" | "jitter" | "recovery" | "cancellation"
    transport: str  # "http" | "in_process"
    mode: str  # "IMMEDIATE" | "INTERVAL"
    target_frames: int
    interval_s: float | None = None
    sim: SimProfile = field(default_factory=SimProfile)
    warmup_runs: int = 1
    measured_runs: int = 3
    cpu_contention_workers: int = 0
    cancel_mode: str = "none"  # "none" | "while_waiting" | "during_exposure"
    cancel_delay_ms: float = 0.0
    # Tighter benchmark recovery delays only for fast real-clock recovery benchmarking
    # (never loosens spec ceilings; Policy.__post_init__ still enforces <= 3 / <= 60s).
    recovery_attempt_delays_s: tuple[float, float, float] = (0.0, 0.25, 0.5)
    memory_sample_every: int = 100
    notes: str = ""

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["recovery_attempt_delays_s"] = list(self.recovery_attempt_delays_s)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkloadSpec:
        payload = dict(data)
        payload["sim"] = SimProfile.from_dict(payload["sim"])
        payload["recovery_attempt_delays_s"] = tuple(payload["recovery_attempt_delays_s"])
        return cls(**payload)


def default_workloads() -> list[WorkloadSpec]:
    """Canonical Phase 2A workload suite covering all requirements (1–10)."""
    return [
        # 1. Zero-latency in-process engine baseline (isolates pure Python engine overhead)
        WorkloadSpec(
            workload_id="W01-inproc-zero-1000",
            title="Zero-latency in-process engine baseline (1,000 frames)",
            category="endurance",
            transport="in_process",
            mode="IMMEDIATE",
            target_frames=1000,
            sim=SimProfile(network_latency_ms=0.0, exposure_ms=0.0, processing_ms=0.0),
            warmup_runs=1,
            measured_runs=3,
            memory_sample_every=100,
            notes="Isolates pure Python engine/state-machine overhead with zero HTTP/socket cost.",
        ),
        # 2. Zero-latency HTTP loopback endurance (1,000 frames) — isolates HTTP stack overhead
        WorkloadSpec(
            workload_id="W02-http-zero-1000",
            title="Zero-latency HTTP loopback endurance (1,000 frames)",
            category="endurance",
            transport="http",
            mode="IMMEDIATE",
            target_frames=1000,
            sim=SimProfile(network_latency_ms=0.0, exposure_ms=0.0, processing_ms=0.0),
            warmup_runs=1,
            measured_runs=3,
            memory_sample_every=100,
            notes="Full Reticle->requests->HTTP loopback->sim_server path at 1,000 frames; delta vs W01 isolates HTTP overhead.",
        ),
        # 3. 9,999-frame max-session endurance (in-process, pure engine memory/CPU scaling)
        WorkloadSpec(
            workload_id="W03-inproc-zero-9999",
            title="Max-session in-process endurance (9,999 frames)",
            category="endurance",
            transport="in_process",
            mode="IMMEDIATE",
            target_frames=9999,
            sim=SimProfile(network_latency_ms=0.0, exposure_ms=0.0, processing_ms=0.0),
            warmup_runs=1,
            measured_runs=2,
            memory_sample_every=500,
            notes="Exercises the 9,999-frame spec ceiling for Python memory growth and GC behaviour.",
        ),
        # 4. 9,999-frame max-session endurance over real HTTP loopback
        WorkloadSpec(
            workload_id="W04-http-zero-9999",
            title="Max-session HTTP loopback endurance (9,999 frames)",
            category="endurance",
            transport="http",
            mode="IMMEDIATE",
            target_frames=9999,
            sim=SimProfile(network_latency_ms=0.0, exposure_ms=0.0, processing_ms=0.0),
            warmup_runs=1,
            measured_runs=2,
            memory_sample_every=500,
            notes="Full HTTP loopback endurance at the 9,999-frame specification limit (independent simulator process).",
        ),
        # 5. Realistic Wi-Fi latency + camera exposure/saving separation
        WorkloadSpec(
            workload_id="W05-http-realistic-net",
            title="Realistic Wi-Fi latency + camera processing (50 frames, interval 0.35 s)",
            category="latency",
            transport="http",
            mode="INTERVAL",
            target_frames=50,
            interval_s=0.35,
            sim=SimProfile(
                network_latency_ms=45.0,
                exposure_ms=40.0,
                processing_ms=80.0,
                ready_busy_polls=0,
            ),
            warmup_runs=1,
            measured_runs=3,
            memory_sample_every=25,
            notes="Models measured A7 II Wi-Fi RTT (~45–90 ms) and camera processing separately from engine compute.",
        ),
        # 6. Scheduler jitter under clean system vs. realistic cadence
        WorkloadSpec(
            workload_id="W06-jitter-clean",
            title="Interval scheduler jitter — unloaded CPU (100 frames @ 50 ms)",
            category="jitter",
            transport="http",
            mode="INTERVAL",
            target_frames=100,
            interval_s=0.05,
            sim=SimProfile(network_latency_ms=2.0, exposure_ms=5.0, processing_ms=5.0),
            warmup_runs=1,
            measured_runs=3,
            memory_sample_every=50,
            notes="Measures real monotonic start-to-start dispatch jitter without external CPU load.",
        ),
        # 7. Scheduler jitter and frame latency under heavy CPU contention
        WorkloadSpec(
            workload_id="W07-jitter-cpu-contention",
            title="Interval scheduler jitter — CPU contention (100 frames @ 50 ms)",
            category="jitter",
            transport="http",
            mode="INTERVAL",
            target_frames=100,
            interval_s=0.05,
            sim=SimProfile(network_latency_ms=2.0, exposure_ms=5.0, processing_ms=5.0),
            warmup_runs=1,
            measured_runs=3,
            cpu_contention_workers=0,  # 0 => runner sets to logical CPU count at runtime
            memory_sample_every=50,
            notes="Identical workload to W06 while external CPU-burner processes saturate all logical cores.",
        ),
        # 8. Intermittent disconnection & recovery latency
        WorkloadSpec(
            workload_id="W08-http-intermittent-disconnect",
            title="Intermittent Wi-Fi disconnection & recovery (40 frames, drop every 8th)",
            category="recovery",
            transport="http",
            mode="INTERVAL",
            target_frames=40,
            interval_s=0.15,
            sim=SimProfile(
                network_latency_ms=10.0,
                exposure_ms=10.0,
                processing_ms=10.0,
                disconnect_every_n_frames=8,
                disconnect_duration_ms=120.0,
            ),
            warmup_runs=1,
            measured_runs=3,
            recovery_attempt_delays_s=(0.0, 0.15, 0.30),
            memory_sample_every=20,
            notes="Injects deterministic HTTP outage windows to measure real recovery latency and zero duplicate triggers.",
        ),
        # 9. Cancellation responsiveness while waiting for next scheduled slot
        WorkloadSpec(
            workload_id="W09-cancel-waiting",
            title="Cancellation responsiveness while waiting for interval slot",
            category="cancellation",
            transport="http",
            mode="INTERVAL",
            target_frames=10,
            interval_s=5.0,
            sim=SimProfile(network_latency_ms=5.0, exposure_ms=10.0, processing_ms=10.0),
            warmup_runs=1,
            measured_runs=5,
            cancel_mode="while_waiting",
            cancel_delay_ms=150.0,
            notes="Cancels session 150 ms after frame 1 completes during the 5 s interval wait.",
        ),
        # 10. Cancellation responsiveness during active in-flight exposure
        WorkloadSpec(
            workload_id="W10-cancel-during-exposure",
            title="Cancellation responsiveness during active exposure",
            category="cancellation",
            transport="http",
            mode="INTERVAL",
            target_frames=10,
            interval_s=5.0,
            sim=SimProfile(
                network_latency_ms=5.0,
                exposure_ms=400.0,
                processing_ms=50.0,
                use_long_exposure_40403=True,
                shutter_speed='1"',
            ),
            warmup_runs=1,
            measured_runs=5,
            cancel_mode="during_exposure",
            cancel_delay_ms=120.0,
            notes="Cancels during a 40403 long exposure and measures real time until safe TERMINATED exit.",
        ),
    ]
