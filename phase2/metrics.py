"""Prometheus-compatible metric abstractions and statistical summaries.

This module deliberately avoids importing ``prometheus_client`` (zero runtime
dependencies). Every metric name follows Prometheus naming conventions
(``<namespace>_<subsystem>_<name>_<unit>``) and label semantics so a future
Prometheus exporter can implement ``MetricsSink`` as a drop-in adapter without
changing a single benchmark or engine call site.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence


@dataclass(frozen=True)
class MetricSpec:
    """Declarative metadata compatible with Prometheus HELP/TYPE exposition."""

    name: str
    kind: str  # "counter" | "gauge" | "histogram" | "summary"
    unit: str
    help: str
    labels: tuple[str, ...] = ()


# Canonical Phase 2A metric catalog (reusable identically in a future Java port).
METRIC_CATALOG: tuple[MetricSpec, ...] = (
    MetricSpec(
        name="reticle_engine_frame_compute_seconds",
        kind="histogram",
        unit="seconds",
        help="Engine CPU and state-machine execution time per logical frame, excluding network and intentional waits.",
        labels=("scenario", "mode"),
    ),
    MetricSpec(
        name="reticle_engine_frame_wall_seconds",
        kind="histogram",
        unit="seconds",
        help="Total end-to-end wall-clock duration of one logical frame transaction.",
        labels=("scenario", "mode", "outcome"),
    ),
    MetricSpec(
        name="reticle_network_comm_seconds",
        kind="histogram",
        unit="seconds",
        help="Client-observed network/HTTP round-trip time per logical frame (excluding simulated camera exposure/processing).",
        labels=("scenario", "transport"),
    ),
    MetricSpec(
        name="reticle_camera_processing_seconds",
        kind="histogram",
        unit="seconds",
        help="Simulated camera exposure, processing, and image saving time per logical frame.",
        labels=("scenario",),
    ),
    MetricSpec(
        name="reticle_scheduler_intentional_wait_seconds",
        kind="histogram",
        unit="seconds",
        help="Intentional sleep/pacing time (interval waits, WAITING_READY backoff, recovery backoff).",
        labels=("scenario", "reason"),
    ),
    MetricSpec(
        name="reticle_scheduler_jitter_seconds",
        kind="histogram",
        unit="seconds",
        help="Monotonic dispatch jitter (dispatched_at - scheduled_at) for interval frames.",
        labels=("scenario",),
    ),
    MetricSpec(
        name="reticle_protocol_serialization_seconds",
        kind="histogram",
        unit="seconds",
        help="Protocol JSON-RPC / XML encode, decode, and payload normalization duration.",
        labels=("operation",),
    ),
    MetricSpec(
        name="reticle_startup_duration_seconds",
        kind="histogram",
        unit="seconds",
        help="Cold process startup latency from spawn to first verified camera IDLE state.",
        labels=("scenario",),
    ),
    MetricSpec(
        name="reticle_cancel_responsiveness_seconds",
        kind="histogram",
        unit="seconds",
        help="Elapsed real monotonic time from cancel() invocation to session TERMINATED.",
        labels=("scenario", "phase"),
    ),
    MetricSpec(
        name="reticle_recovery_duration_seconds",
        kind="histogram",
        unit="seconds",
        help="Elapsed real monotonic time from fault detection to verified recovery.",
        labels=("scenario",),
    ),
    MetricSpec(
        name="reticle_process_cpu_seconds_total",
        kind="counter",
        unit="seconds",
        help="Total process CPU time (user + kernel) consumed by the measured process.",
        labels=("process", "scenario"),
    ),
    MetricSpec(
        name="reticle_process_resident_memory_bytes",
        kind="gauge",
        unit="bytes",
        help="Resident Set Size (Working Set on Windows) of the measured process.",
        labels=("process", "scenario"),
    ),
    MetricSpec(
        name="reticle_frames_total",
        kind="counter",
        unit="frames",
        help="Total finalized logical frames by outcome.",
        labels=("scenario", "outcome"),
    ),
)


class MetricsSink(Protocol):
    """Minimal sink interface suitable for in-memory benchmarking or Prometheus."""

    def observe(self, name: str, value: float, labels: Mapping[str, str] | None = None) -> None: ...

    def inc(self, name: str, amount: float = 1.0, labels: Mapping[str, str] | None = None) -> None: ...

    def set_gauge(self, name: str, value: float, labels: Mapping[str, str] | None = None) -> None: ...


class NullMetricsSink:
    """Zero-overhead no-op sink."""

    def observe(self, name: str, value: float, labels: Mapping[str, str] | None = None) -> None:
        return None

    def inc(self, name: str, amount: float = 1.0, labels: Mapping[str, str] | None = None) -> None:
        return None

    def set_gauge(self, name: str, value: float, labels: Mapping[str, str] | None = None) -> None:
        return None


def _label_key(name: str, labels: Mapping[str, str] | None) -> tuple[str, tuple[tuple[str, str], ...]]:
    if not labels:
        return name, ()
    return name, tuple(sorted((str(k), str(v)) for k, v in labels.items()))


@dataclass
class InMemoryMetricsSink:
    """In-memory metric collector used by Phase 2A benchmark workers."""

    observations: dict[tuple[str, tuple[tuple[str, str], ...]], list[float]] = field(default_factory=dict)
    counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = field(default_factory=dict)
    gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = field(default_factory=dict)

    def observe(self, name: str, value: float, labels: Mapping[str, str] | None = None) -> None:
        key = _label_key(name, labels)
        self.observations.setdefault(key, []).append(float(value))

    def inc(self, name: str, amount: float = 1.0, labels: Mapping[str, str] | None = None) -> None:
        key = _label_key(name, labels)
        self.counters[key] = self.counters.get(key, 0.0) + float(amount)

    def set_gauge(self, name: str, value: float, labels: Mapping[str, str] | None = None) -> None:
        key = _label_key(name, labels)
        self.gauges[key] = float(value)

    def series(self, name: str, labels: Mapping[str, str] | None = None) -> list[float]:
        return list(self.observations.get(_label_key(name, labels), ()))


# --------------------------------------------------------------- statistics


def percentile(sorted_values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile (NIST / NumPy R-7 method) on pre-sorted data."""
    if not sorted_values:
        raise ValueError("percentile requires at least one sample")
    if not (0.0 <= pct <= 100.0):
        raise ValueError(f"pct must be in [0, 100], got {pct}")
    n = len(sorted_values)
    if n == 1:
        return float(sorted_values[0])
    pos = (pct / 100.0) * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo]))


@dataclass(frozen=True)
class SummaryStats:
    """Standard Phase 2A distribution summary (Requirement 4)."""

    count: int
    min: float
    p50: float
    p95: float
    p99: float
    max: float
    mean: float
    stdev: float

    def as_dict(self, *, decimals: int = 4) -> dict[str, Any]:
        return {
            "count": self.count,
            "min": round(self.min, decimals),
            "p50": round(self.p50, decimals),
            "p95": round(self.p95, decimals),
            "p99": round(self.p99, decimals),
            "max": round(self.max, decimals),
            "mean": round(self.mean, decimals),
            "stdev": round(self.stdev, decimals),
        }


def compute_stats(values: Sequence[float]) -> SummaryStats | None:
    """Compute count, min, p50, p95, p99, max, mean, and sample stdev."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    n = len(ordered)
    mean = sum(ordered) / n
    if n > 1:
        var = sum((x - mean) ** 2 for x in ordered) / (n - 1)
        stdev = math.sqrt(max(0.0, var))
    else:
        stdev = 0.0
    return SummaryStats(
        count=n,
        min=ordered[0],
        p50=percentile(ordered, 50.0),
        p95=percentile(ordered, 95.0),
        p99=percentile(ordered, 99.0),
        max=ordered[-1],
        mean=mean,
        stdev=stdev,
    )
