"""Shared deterministic test doubles for Phase 1."""

from __future__ import annotations

import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from phase1.engine.camera import (  # noqa: E402
    CameraIdentity,
    CameraSnapshot,
    EndpointCandidate,
    RawConfigResult,
    RawValidationStatus,
    ShutterCallOutcome,
    ShutterResponse,
    is_raw_quality,
    pick_raw_option,
)


DEFAULT_AVAILABLE_APIS = frozenset({
    "getApplicationInfo",
    "getVersions",
    "getMethodTypes",
    "getAvailableApiList",
    "getEvent",
    "actTakePicture",
    "awaitTakePicture",
    "getShutterSpeed",
    "startRecMode",
})


class FakeClock:
    """Deterministic manual/auto-advancing monotonic clock for tests.

    ``sleep(seconds, wake)`` advances time by ``seconds`` immediately (unless
    ``wake`` is already set), optionally invoking ``on_sleep`` hooks so tests
    can inject asynchronous events (such as cancellation or queued frames)
    at exact virtual timestamps.
    """

    def __init__(
        self,
        start: float = 100.0,
        *,
        on_sleep: Callable[[float, float], None] | None = None,
    ) -> None:
        self._now = float(start)
        self.sleeps: list[float] = []
        self.on_sleep = on_sleep

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        if seconds < 0:
            raise ValueError("monotonic clock cannot move backwards")
        self._now += seconds
        return self._now

    def sleep(self, seconds: float, wake: threading.Event | None = None) -> None:
        if seconds <= 0:
            return
        if wake is not None and wake.is_set():
            return
        self.sleeps.append(seconds)
        self._now += seconds
        if self.on_sleep is not None:
            self.on_sleep(seconds, self._now)


def ready_snapshot(
    *,
    shutter_speed: str = "1/125",
    exposure_s: float = 1.0 / 125.0,
    storage_status: str = "Normal",
) -> CameraSnapshot:
    return CameraSnapshot(
        camera_status="IDLE",
        available_apis=DEFAULT_AVAILABLE_APIS,
        shoot_mode="still",
        storage_status=storage_status,
        shutter_speed=shutter_speed,
        exposure_s=exposure_s,
        latency_ms=5.0,
    )


def busy_snapshot(status: str = "StillSaving") -> CameraSnapshot:
    return CameraSnapshot(
        camera_status=status,
        available_apis=DEFAULT_AVAILABLE_APIS - {"actTakePicture"},
        shoot_mode="still",
        storage_status="Normal",
        latency_ms=5.0,
    )


def disconnected_snapshot(msg: str = "ConnectionError: camera unreachable") -> CameraSnapshot:
    return CameraSnapshot(
        camera_status=None,
        transport_error=msg,
        latency_ms=10.0,
    )


class SimulatedCameraLink:
    """Deterministic in-memory ``CameraLink`` for unit, integration, and endurance tests.

    Supports scripted responses per method, simulated virtual latencies on the
    injected ``FakeClock``, disconnections, endpoint changes, identity checks,
    and long-exposure 40403 -> awaitTakePicture sequences.
    """

    def __init__(
        self,
        clock: FakeClock,
        *,
        endpoint: str = "http://127.0.0.1:10000/sony/camera",
        model_name: str = "ILCE-7M2 (simulated)",
        application_name: str = "Smart Remote Control",
        shutter_speed: str = "1/125",
        exposure_s: float = 1.0 / 125.0,
        act_duration_s: float = 0.05,
        await_duration_s: float = 0.05,
        snapshot_duration_s: float = 0.01,
        ready_polls_after_ack: int = 0,
    ) -> None:
        self.clock = clock
        self._endpoint = endpoint
        self.model_name = model_name
        self.application_name = application_name
        self.shutter_speed = shutter_speed
        self.exposure_s = exposure_s
        self.act_duration_s = act_duration_s
        self.await_duration_s = await_duration_s
        self.snapshot_duration_s = snapshot_duration_s
        self.ready_polls_after_ack = ready_polls_after_ack

        self.disconnected = False
        self.storage_status = "Normal"
        self.camera_status = "IDLE"
        self.available_apis = set(DEFAULT_AVAILABLE_APIS)
        self.still_quality: str | None = "RAW+JPEG"
        self.available_still_qualities: tuple[str, ...] = ("RAW+JPEG", "Fine", "Standard")
        self.can_set_still_quality = True
        self._busy_polls_left = 0
        self.shots_taken = 0

        # Optional scripted queues; when non-empty they take precedence over default behaviour.
        self.snapshot_script: deque[CameraSnapshot | Callable[[], CameraSnapshot]] = deque()
        self.take_script: deque[ShutterResponse | Callable[[], ShutterResponse]] = deque()
        self.await_script: deque[ShutterResponse | Callable[[], ShutterResponse]] = deque()
        self.identity_script: deque[tuple[CameraIdentity | None, str | None]] = deque()
        self.discover_script: deque[list[EndpointCandidate]] = deque()
        self.discovered_candidates: list[EndpointCandidate] = [
            EndpointCandidate(endpoint=endpoint, model_name=model_name, friendly_name=model_name)
        ]
        # Optional per-endpoint identities for rediscovery tests.
        self.endpoint_identities: dict[str, CameraIdentity] = {}
        self.unreachable_endpoints: set[str] = set()

        self.calls: list[dict[str, Any]] = []

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def is_simulated(self) -> bool:
        return True

    def connect(self, endpoint: str) -> None:
        self._endpoint = endpoint
        self.calls.append({"op": "connect", "endpoint": endpoint, "t": self.clock.now()})

    def discover(self, *, timeout: float | None = None) -> list[EndpointCandidate]:
        self.calls.append({"op": "discover", "timeout": timeout, "t": self.clock.now()})
        if self.discover_script:
            return list(self.discover_script.popleft())
        return list(self.discovered_candidates)

    def verify_identity(self, *, timeout: float | None = None) -> tuple[CameraIdentity | None, str | None]:
        self.calls.append({"op": "verify_identity", "endpoint": self._endpoint, "timeout": timeout, "t": self.clock.now()})
        if self.identity_script:
            return self.identity_script.popleft()
        if self.disconnected or self._endpoint in self.unreachable_endpoints:
            return None, "ConnectionError: camera unreachable"
        if self._endpoint in self.endpoint_identities:
            return self.endpoint_identities[self._endpoint], None
        return (
            CameraIdentity(
                endpoint=self._endpoint,
                application_name=self.application_name,
                api_version="2.1.4",
                model_name=self.model_name,
                friendly_name=self.model_name,
            ),
            None,
        )

    def ensure_rec_mode(self, *, timeout: float | None = None) -> tuple[bool, str]:
        self.calls.append({"op": "ensure_rec_mode", "timeout": timeout, "t": self.clock.now()})
        if self.disconnected or self._endpoint in self.unreachable_endpoints:
            return False, "camera unreachable"
        return True, "camera already IDLE"

    def ensure_raw_capture(
        self,
        *,
        enforce: bool = True,
        timeout: float | None = None,
    ) -> RawConfigResult:
        self.calls.append({"op": "ensure_raw_capture", "enforce": enforce, "timeout": timeout, "t": self.clock.now()})
        if self.disconnected or self._endpoint in self.unreachable_endpoints:
            return RawConfigResult(status=RawValidationStatus.ERROR, detail="camera unreachable")
        if self.still_quality is None:
            return RawConfigResult(
                status=RawValidationStatus.UNSUPPORTED_BY_API,
                detail="camera firmware does not expose stillQuality over the API",
            )
        if is_raw_quality(self.still_quality):
            return RawConfigResult(
                status=RawValidationStatus.VERIFIED,
                current_quality=self.still_quality,
                available_qualities=self.available_still_qualities,
                detail=f"camera reports RAW stillQuality={self.still_quality!r}",
            )
        if enforce and self.can_set_still_quality:
            chosen = pick_raw_option(self.available_still_qualities)
            if chosen is not None:
                self.still_quality = chosen
                return RawConfigResult(
                    status=RawValidationStatus.ENFORCED,
                    current_quality=chosen,
                    available_qualities=self.available_still_qualities,
                    detail=f"enforced RAW stillQuality={chosen!r}",
                )
        return RawConfigResult(
            status=RawValidationStatus.NOT_RAW,
            current_quality=self.still_quality,
            available_qualities=self.available_still_qualities,
            detail=f"camera stillQuality is {self.still_quality!r} (not RAW)",
        )

    def read_shutter_speed(self) -> tuple[str | None, float | None]:
        self.calls.append({"op": "read_shutter_speed", "t": self.clock.now()})
        if self.disconnected or self._endpoint in self.unreachable_endpoints:
            return None, None
        return self.shutter_speed, self.exposure_s

    def read_snapshot(self, *, timeout: float = 10.0) -> CameraSnapshot:
        self.calls.append({"op": "read_snapshot", "timeout": timeout, "t": self.clock.now()})
        if self.snapshot_duration_s > 0:
            self.clock.advance(self.snapshot_duration_s)
        if self.snapshot_script:
            item = self.snapshot_script.popleft()
            return item() if callable(item) else item
        if self.disconnected or self._endpoint in self.unreachable_endpoints:
            return disconnected_snapshot()
        if self._busy_polls_left > 0:
            self._busy_polls_left -= 1
            return busy_snapshot("StillSaving")
        return CameraSnapshot(
            camera_status=self.camera_status,
            available_apis=frozenset(self.available_apis),
            shoot_mode="still",
            storage_status=self.storage_status,
            shutter_speed=self.shutter_speed,
            exposure_s=self.exposure_s,
            latency_ms=self.snapshot_duration_s * 1000.0,
        )

    def take_picture(self, *, timeout: float = 40.0) -> ShutterResponse:
        self.calls.append({"op": "take_picture", "timeout": timeout, "t": self.clock.now()})
        if self.act_duration_s > 0:
            self.clock.advance(self.act_duration_s)
        if self.take_script:
            item = self.take_script.popleft()
            return item() if callable(item) else item
        if self.disconnected or self._endpoint in self.unreachable_endpoints:
            return ShutterResponse(
                outcome=ShutterCallOutcome.AMBIGUOUS,
                transport_error="ConnectionError: dropped during actTakePicture",
                latency_ms=self.act_duration_s * 1000.0,
            )
        self.shots_taken += 1
        self._busy_polls_left = self.ready_polls_after_ack
        return ShutterResponse(
            outcome=ShutterCallOutcome.ACKNOWLEDGED,
            postview_urls=(f"http://127.0.0.1:10000/postview/IMG{self.shots_taken:04d}.JPG",),
            latency_ms=self.act_duration_s * 1000.0,
        )

    def await_picture(self, *, timeout: float = 60.0) -> ShutterResponse:
        self.calls.append({"op": "await_picture", "timeout": timeout, "t": self.clock.now()})
        if self.await_duration_s > 0:
            self.clock.advance(self.await_duration_s)
        if self.await_script:
            item = self.await_script.popleft()
            return item() if callable(item) else item
        if self.disconnected or self._endpoint in self.unreachable_endpoints:
            return ShutterResponse(
                outcome=ShutterCallOutcome.AMBIGUOUS,
                transport_error="ConnectionError: dropped during awaitTakePicture",
                latency_ms=self.await_duration_s * 1000.0,
            )
        self.shots_taken += 1
        self._busy_polls_left = self.ready_polls_after_ack
        return ShutterResponse(
            outcome=ShutterCallOutcome.ACKNOWLEDGED,
            postview_urls=(f"http://127.0.0.1:10000/postview/IMG{self.shots_taken:04d}.JPG",),
            latency_ms=self.await_duration_s * 1000.0,
        )
