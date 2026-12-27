"""External zero-engine-modification timing wrappers for Phase 2A.

All timing is measured with real monotonic clocks (``time.perf_counter_ns`` /
``time.process_time_ns``) strictly outside ``phase1/engine/`` so production
state machines remain untouched and unburdened by benchmark instrumentation.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import requests

from phase0.reticle0.rpc import RpcClient, RpcResult
from phase1.engine.camera import (
    CameraIdentity,
    CameraLink,
    CameraSnapshot,
    EndpointCandidate,
    RawConfigResult,
    RawValidationStatus,
    ShutterCallOutcome,
    ShutterResponse,
    SonyCameraLink,
)
from phase1.engine.clock import MonotonicClock
from phase2.phase2a.metrics import MetricsSink, NullMetricsSink
from phase2.phase2a.sim_server import A7II_AVAILABLE_APIS, BENCH_UDN
from phase2.phase2a.workloads import SimProfile


class HeaderCapturingSession(requests.Session):
    """Thin ``requests.Session`` subclass that records benchmark timing headers from ``sim_server``."""

    def __init__(self) -> None:
        super().__init__()
        self.last_camera_processing_ms: float = 0.0
        self.last_sim_network_delay_ms: float = 0.0

    def post(self, *args: Any, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        self.last_camera_processing_ms = 0.0
        self.last_sim_network_delay_ms = 0.0
        resp = super().post(*args, **kwargs)
        cam_hdr = resp.headers.get("X-Bench-Camera-Processing-Ms")
        net_hdr = resp.headers.get("X-Bench-Network-Delay-Ms")
        if cam_hdr is not None:
            try:
                self.last_camera_processing_ms = float(cam_hdr)
            except ValueError:
                pass
        if net_hdr is not None:
            try:
                self.last_sim_network_delay_ms = float(net_hdr)
            except ValueError:
                pass
        return resp


class TimedClock(MonotonicClock):
    """Real monotonic clock wrapper that isolates intentional sleep/waiting time (Req 5 & 6)."""

    def __init__(self, sink: MetricsSink | None = None, *, scenario: str = "") -> None:
        self._sink = sink or NullMetricsSink()
        self._scenario = scenario
        self.total_sleep_s: float = 0.0
        self.sleep_calls: int = 0

    def sleep(self, seconds: float, wake: threading.Event | None = None) -> None:
        if seconds <= 0:
            return
        t0 = time.perf_counter_ns()
        super().sleep(seconds, wake=wake)
        elapsed_s = (time.perf_counter_ns() - t0) / 1e9
        self.total_sleep_s += elapsed_s
        self.sleep_calls += 1
        self._sink.observe(
            "reticle_scheduler_intentional_wait_seconds",
            elapsed_s,
            {"scenario": self._scenario, "reason": "sleep"},
        )


class TimedCameraLink:
    """Wraps any ``CameraLink`` to separate network I/O, camera processing, and client CPU time."""

    def __init__(
        self,
        inner: CameraLink,
        *,
        transport_label: str,
        scenario: str = "",
        sink: MetricsSink | None = None,
        header_session: HeaderCapturingSession | None = None,
    ) -> None:
        self._inner = inner
        self._transport_label = transport_label
        self._scenario = scenario
        self._sink = sink or NullMetricsSink()
        self._header_session = header_session

        # Cumulative counters (monotonically increasing; workers take deltas per frame)
        self.total_io_wall_s: float = 0.0
        self.total_camera_processing_s: float = 0.0
        self.total_network_comm_s: float = 0.0
        self.total_link_cpu_s: float = 0.0
        self.rpc_count: int = 0
        self.calls_by_op: dict[str, int] = {}

    @property
    def endpoint(self) -> str:
        return self._inner.endpoint

    @property
    def is_simulated(self) -> bool:
        return self._inner.is_simulated

    def _record(self, op: str, wall_s: float, cpu_s: float, cam_s: float) -> None:
        net_s = max(0.0, wall_s - cam_s)
        self.total_io_wall_s += wall_s
        self.total_camera_processing_s += cam_s
        self.total_network_comm_s += net_s
        self.total_link_cpu_s += cpu_s
        self.rpc_count += 1
        self.calls_by_op[op] = self.calls_by_op.get(op, 0) + 1
        self._sink.observe(
            "reticle_network_comm_seconds",
            net_s,
            {"scenario": self._scenario, "transport": self._transport_label},
        )
        if cam_s > 0.0:
            self._sink.observe(
                "reticle_camera_processing_seconds",
                cam_s,
                {"scenario": self._scenario},
            )

    def _consume_camera_ms(self) -> float:
        if self._header_session is not None:
            ms = self._header_session.last_camera_processing_ms
            self._header_session.last_camera_processing_ms = 0.0
            return ms / 1000.0
        getter = getattr(self._inner, "consume_last_camera_processing_s", None)
        if callable(getter):
            return float(getter())
        return 0.0

    def close(self) -> None:
        if self._header_session is not None:
            self._header_session.close()

    def connect(self, endpoint: str) -> None:
        self._inner.connect(endpoint)

    def discover(self, *, timeout: float | None = None) -> list[EndpointCandidate]:
        t0 = time.perf_counter_ns()
        c0 = time.process_time_ns()
        res = self._inner.discover(timeout=timeout)
        self._record(
            "discover",
            (time.perf_counter_ns() - t0) / 1e9,
            (time.process_time_ns() - c0) / 1e9,
            0.0,
        )
        return res

    def verify_identity(self, *, timeout: float | None = None) -> tuple[CameraIdentity | None, str | None]:
        t0 = time.perf_counter_ns()
        c0 = time.process_time_ns()
        res = self._inner.verify_identity(timeout=timeout)
        self._record(
            "verify_identity",
            (time.perf_counter_ns() - t0) / 1e9,
            (time.process_time_ns() - c0) / 1e9,
            0.0,
        )
        return res

    def ensure_rec_mode(self, *, timeout: float | None = None) -> tuple[bool, str]:
        t0 = time.perf_counter_ns()
        c0 = time.process_time_ns()
        res = self._inner.ensure_rec_mode(timeout=timeout)
        self._record(
            "ensure_rec_mode",
            (time.perf_counter_ns() - t0) / 1e9,
            (time.process_time_ns() - c0) / 1e9,
            0.0,
        )
        return res

    def ensure_raw_capture(
        self,
        *,
        enforce: bool = True,
        timeout: float | None = None,
    ) -> RawConfigResult:
        t0 = time.perf_counter_ns()
        c0 = time.process_time_ns()
        res = self._inner.ensure_raw_capture(enforce=enforce, timeout=timeout)
        self._record(
            "ensure_raw_capture",
            (time.perf_counter_ns() - t0) / 1e9,
            (time.process_time_ns() - c0) / 1e9,
            0.0,
        )
        return res

    def read_snapshot(self, *, timeout: float = 10.0) -> CameraSnapshot:
        t0 = time.perf_counter_ns()
        c0 = time.process_time_ns()
        res = self._inner.read_snapshot(timeout=timeout)
        self._record(
            "read_snapshot",
            (time.perf_counter_ns() - t0) / 1e9,
            (time.process_time_ns() - c0) / 1e9,
            0.0,
        )
        return res

    def read_shutter_speed(self) -> tuple[str | None, float | None]:
        t0 = time.perf_counter_ns()
        c0 = time.process_time_ns()
        res = self._inner.read_shutter_speed()
        self._record(
            "read_shutter_speed",
            (time.perf_counter_ns() - t0) / 1e9,
            (time.process_time_ns() - c0) / 1e9,
            0.0,
        )
        return res

    def take_picture(self, *, timeout: float = 40.0) -> ShutterResponse:
        t0 = time.perf_counter_ns()
        c0 = time.process_time_ns()
        res = self._inner.take_picture(timeout=timeout)
        cam_s = self._consume_camera_ms()
        self._record(
            "take_picture",
            (time.perf_counter_ns() - t0) / 1e9,
            (time.process_time_ns() - c0) / 1e9,
            cam_s,
        )
        return res

    def await_picture(self, *, timeout: float = 60.0) -> ShutterResponse:
        t0 = time.perf_counter_ns()
        c0 = time.process_time_ns()
        res = self._inner.await_picture(timeout=timeout)
        cam_s = self._consume_camera_ms()
        self._record(
            "await_picture",
            (time.perf_counter_ns() - t0) / 1e9,
            (time.process_time_ns() - c0) / 1e9,
            cam_s,
        )
        return res


class InProcessBenchmarkCameraLink:
    """Zero-HTTP ``CameraLink`` for isolating pure Python engine overhead on a real clock."""

    _APIS = frozenset(A7II_AVAILABLE_APIS)

    def __init__(self, profile: SimProfile) -> None:
        self._profile = profile
        self._endpoint = "http://127.0.0.1:0/sony/camera"
        self._shots = 0
        self._busy_polls_left = 0
        self._last_cam_s = 0.0

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def is_simulated(self) -> bool:
        return True

    def consume_last_camera_processing_s(self) -> float:
        val = self._last_cam_s
        self._last_cam_s = 0.0
        return val

    def connect(self, endpoint: str) -> None:
        self._endpoint = endpoint

    def discover(self, *, timeout: float | None = None) -> list[EndpointCandidate]:
        return [
            EndpointCandidate(
                endpoint=self._endpoint,
                model_name="SonyImagingDevice",
                friendly_name="ILCE-7M2",
                udn=BENCH_UDN,
            )
        ]

    def verify_identity(self, *, timeout: float | None = None) -> tuple[CameraIdentity | None, str | None]:
        return (
            CameraIdentity(
                endpoint=self._endpoint,
                application_name="Smart Remote Control SR/4.30 __SAK__",
                api_version="2.1.4",
                model_name="SonyImagingDevice",
                friendly_name="ILCE-7M2",
                udn=BENCH_UDN,
            ),
            None,
        )

    def ensure_rec_mode(self, *, timeout: float | None = None) -> tuple[bool, str]:
        return True, "camera already IDLE"

    def ensure_raw_capture(
        self,
        *,
        enforce: bool = True,
        timeout: float | None = None,
    ) -> RawConfigResult:
        return RawConfigResult(
            status=RawValidationStatus.UNSUPPORTED_BY_API,
            detail="benchmark in-process camera mirrors A7 II (no stillQuality API)",
        )

    def read_shutter_speed(self) -> tuple[str | None, float | None]:
        return self._profile.shutter_speed, 0.01

    def read_snapshot(self, *, timeout: float = 10.0) -> CameraSnapshot:
        if self._busy_polls_left > 0:
            self._busy_polls_left -= 1
            return CameraSnapshot(
                camera_status="StillSaving",
                available_apis=self._APIS - {"actTakePicture"},
                shoot_mode="still",
                storage_status="Normal",
                shutter_speed=self._profile.shutter_speed,
                exposure_s=0.01,
            )
        return CameraSnapshot(
            camera_status="IDLE",
            available_apis=self._APIS,
            shoot_mode="still",
            storage_status="Normal",
            shutter_speed=self._profile.shutter_speed,
            exposure_s=0.01,
        )

    def take_picture(self, *, timeout: float = 40.0) -> ShutterResponse:
        delay_ms = self._profile.exposure_ms + self._profile.processing_ms
        if delay_ms > 0:
            t0 = time.perf_counter()
            time.sleep(delay_ms / 1000.0)
            self._last_cam_s = time.perf_counter() - t0
        else:
            self._last_cam_s = 0.0
        self._shots += 1
        self._busy_polls_left = self._profile.ready_busy_polls
        return ShutterResponse(
            outcome=ShutterCallOutcome.ACKNOWLEDGED,
            postview_urls=(f"http://127.0.0.1:0/postview/IMG{self._shots:04d}.JPG",),
        )

    def await_picture(self, *, timeout: float = 60.0) -> ShutterResponse:
        self._last_cam_s = 0.0
        return ShutterResponse(
            outcome=ShutterCallOutcome.ACKNOWLEDGED,
            postview_urls=(f"http://127.0.0.1:0/postview/IMG{self._shots:04d}.JPG",),
        )


def make_http_camera_link(
    endpoint: str,
    descriptor_url: str,
    *,
    scenario: str,
    sink: MetricsSink | None = None,
) -> TimedCameraLink:
    """Create a production ``SonyCameraLink`` wrapped with external HTTP/camera timing."""
    session = HeaderCapturingSession()
    cand = EndpointCandidate(
        endpoint=endpoint,
        model_name="SonyImagingDevice",
        friendly_name="ILCE-7M2",
        location=descriptor_url,
        udn=BENCH_UDN,
    )
    sony_link = SonyCameraLink(
        endpoint,
        client_factory=lambda ep: RpcClient(ep, session=session),
        discover_fn=lambda: [cand],
        descriptor_info=cand,
    )
    return TimedCameraLink(
        sony_link,
        transport_label="http",
        scenario=scenario,
        sink=sink,
        header_session=session,
    )
