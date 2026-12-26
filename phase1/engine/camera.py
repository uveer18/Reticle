"""Sony Camera Remote API boundary for Reticle Phase 1.

This is the ONLY module in ``phase1`` that knows Sony wire method names,
JSON-RPC error codes, SSDP discovery, or UPnP descriptor parsing. It reuses
``phase0.reticle0`` (Phase 0) for transport, discovery, and event flattening,
and exposes an intent-level ``CameraLink`` interface to the Phase 1 state
machines.
"""

from __future__ import annotations

import enum
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

import requests

# Ensure the repository root is importable when invoked from inside phase1/.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from phase0.reticle0 import descriptor as _descriptor  # noqa: E402
from phase0.reticle0 import events as _events  # noqa: E402
from phase0.reticle0 import ssdp as _ssdp  # noqa: E402
from phase0.reticle0.recorder import Recorder  # noqa: E402
from phase0.reticle0.rpc import RpcClient, RpcResult  # noqa: E402
from phase0.reticle0.sony import (  # noqa: E402
    ERR_CAMERA_NOT_READY,
    ERR_STILL_CAPTURING,
    SonyCamera,
    shutter_seconds,
)

# Definitive Sony JSON-RPC rejections where the shutter was NOT released and
# retrying after re-establishing readiness via UNKNOWN is safe.
# Code 51 is explicitly called out in diagram 06 ("Definitive rejection - e.g. retryable 51").
RETRYABLE_REJECTION_CODES: frozenset[int] = frozenset({
    7,                    # Illegal State
    51,                   # Retryable rejection (spec diagram 06)
    40400,                # Shooting fail
    ERR_CAMERA_NOT_READY, # 40401 Camera Not Ready
})

# Definitive rejections that cannot succeed on retry (configuration/protocol errors).
NON_RETRYABLE_REJECTION_CODES: frozenset[int] = frozenset({
    3,    # Illegal Argument
    4,    # Illegal Data Format
    5,    # Illegal Request
    6,    # Illegal Response
    8,    # Illegal Type
    9,    # Index Out Of Bounds
    10,   # No Such Element
    11,   # No Such Field
    12,   # No Such Method
    13,   # Null Pointer
    14,   # Unsupported Version
    15,   # Unsupported Operation
    401,  # Unauthorized
    403,  # Forbidden
})

# Storage statuses indicating physical user intervention is required.
CRITICAL_STORAGE_STATUSES: frozenset[str] = frozenset({
    "No Media",
    "NoMedia",
    "No Recordable Media",
    "Full",
    "Memory Full",
    "Error",
    "Locked",
    "ReadOnly",
})


class ShutterCallOutcome(enum.Enum):
    """Protocol-agnostic classification of an actTakePicture / awaitTakePicture call."""

    ACKNOWLEDGED = "ACKNOWLEDGED"
    STILL_CAPTURING = "STILL_CAPTURING"
    DEFINITIVE_RETRYABLE = "DEFINITIVE_RETRYABLE"
    DEFINITIVE_NON_RETRYABLE = "DEFINITIVE_NON_RETRYABLE"
    AMBIGUOUS = "AMBIGUOUS"


class RawValidationStatus(enum.Enum):
    """Outcome of pre-session RAW capture validation/enforcement (NFR 9)."""

    VERIFIED = "VERIFIED"
    ENFORCED = "ENFORCED"
    OPERATOR_CONFIRMED = "OPERATOR_CONFIRMED"
    NOT_RAW = "NOT_RAW"
    UNSUPPORTED_BY_API = "UNSUPPORTED_BY_API"
    SKIPPED = "SKIPPED"
    ERROR = "ERROR"


def is_raw_quality(value: str | None) -> bool:
    """True when a Sony stillQuality string includes RAW (e.g. 'RAW', 'RAW+JPEG')."""
    return bool(value and "RAW" in value.upper())


def pick_raw_option(candidates: list[str] | tuple[str, ...]) -> str | None:
    """Choose the camera-advertised RAW stillQuality option (preferring RAW, then RAW+JPEG)."""
    for item in candidates:
        if item.strip().upper() == "RAW":
            return item
    for item in candidates:
        if item.strip().upper() == "RAW+JPEG":
            return item
    for item in candidates:
        if is_raw_quality(item):
            return item
    return None


@dataclass(frozen=True)
class RawConfigResult:
    """Result of checking or enforcing RAW capture configuration before session start."""

    status: RawValidationStatus
    current_quality: str | None = None
    available_qualities: tuple[str, ...] = ()
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status in (
            RawValidationStatus.VERIFIED,
            RawValidationStatus.ENFORCED,
            RawValidationStatus.OPERATOR_CONFIRMED,
            RawValidationStatus.SKIPPED,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "current_quality": self.current_quality,
            "available_qualities": list(self.available_qualities),
            "detail": self.detail,
        }


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_descriptor_device_ids(xml_text: str) -> tuple[str | None, str | None]:
    """Extract stable device-specific UPnP identifiers (``UDN``, ``serialNumber``)."""
    cleaned = xml_text.lstrip("\ufeff \t\r\n")
    root = ET.fromstring(cleaned)
    udn: str | None = None
    serial: str | None = None
    for elem in root.iter():
        local = _xml_local_name(elem.tag)
        if local == "UDN" and elem.text and udn is None:
            udn = elem.text.strip()
        elif local == "serialNumber" and elem.text and serial is None:
            serial = elem.text.strip()
    return udn, serial


def _normalize_uuid(value: str | None) -> str | None:
    if not value:
        return None
    text = value.strip()
    # SSDP USN format: "uuid:<id>::urn:schemas-sony-com:service:ScalarWebAPI:1"
    if "::" in text:
        text = text.split("::", 1)[0].strip()
    return text.lower() if text else None


@dataclass(frozen=True)
class CameraIdentity:
    """Identity attributes verified at session init and after recovery (req 1.3.10)."""

    endpoint: str
    application_name: str | None = None
    api_version: str | None = None
    model_name: str | None = None
    friendly_name: str | None = None
    descriptor_location: str | None = None
    udn: str | None = None
    serial_number: str | None = None
    usn: str | None = None

    @property
    def stable_device_id(self) -> str | None:
        """Normalized device-specific identifier (UDN, USN UUID, or serial number)."""
        return (
            _normalize_uuid(self.udn)
            or _normalize_uuid(self.usn)
            or (self.serial_number.strip().lower() if self.serial_number and self.serial_number.strip() else None)
        )

    def matches(self, other: CameraIdentity) -> bool:
        """True only if ``other`` is verified to be the same physical camera.

        * Any disagreeing metadata (application, model, friendly name, serial
          number) immediately rejects the match.
        * When stable device-specific identifiers (UDN / USN UUID / serial) are
          present, they must match (allowing IP/port changes on rediscovery).
        * Downgrading from a known stable device ID to a missing one is rejected.
        * When neither side has a stable device-specific ID, another endpoint is
          NEVER silently accepted merely because its model/application matches:
          the endpoint itself must match.
        """
        for attr in ("application_name", "model_name", "friendly_name", "serial_number"):
            a = getattr(self, attr)
            b = getattr(other, attr)
            if a is not None and b is not None and a != b:
                return False

        a_id = self.stable_device_id
        b_id = other.stable_device_id
        if a_id is not None or b_id is not None:
            return a_id is not None and b_id is not None and a_id == b_id

        # No stable device-specific identifier available: require same endpoint.
        return self.endpoint == other.endpoint

    def as_dict(self) -> dict[str, Any]:
        return {
            "endpoint": self.endpoint,
            "application_name": self.application_name,
            "api_version": self.api_version,
            "model_name": self.model_name,
            "friendly_name": self.friendly_name,
            "descriptor_location": self.descriptor_location,
            "udn": self.udn,
            "serial_number": self.serial_number,
            "usn": self.usn,
            "stable_device_id": self.stable_device_id,
        }


@dataclass(frozen=True)
class EndpointCandidate:
    """One camera endpoint discovered via SSDP + UPnP descriptor."""

    endpoint: str
    model_name: str | None = None
    friendly_name: str | None = None
    location: str | None = None
    udn: str | None = None
    serial_number: str | None = None
    usn: str | None = None


@dataclass(frozen=True)
class CameraSnapshot:
    """Point-in-time camera readiness snapshot from ``getEvent(polling=False)``."""

    camera_status: str | None
    available_apis: frozenset[str] = field(default_factory=frozenset)
    shoot_mode: str | None = None
    storage_status: str | None = None
    shutter_speed: str | None = None
    exposure_s: float | None = None
    still_quality: str | None = None
    transport_error: str | None = None
    error_code: int | None = None
    error_message: str | None = None
    latency_ms: float = 0.0

    @property
    def ok(self) -> bool:
        return self.transport_error is None and self.error_code is None

    @property
    def is_ambiguous(self) -> bool:
        return self.transport_error is not None

    @property
    def is_contradictory(self) -> bool:
        """Detect contradictory or incomplete camera-state reports (req 1.1.8)."""
        if not self.ok:
            return False
        if not self.camera_status:
            return True
        if self.camera_status in ("StillCapturing", "StillSaving") and "actTakePicture" in self.available_apis:
            return True
        return False

    @property
    def is_ready_for_capture(self) -> bool:
        """Req 1.1.3 & 1.3.9: camera IDLE, actTakePicture available, and no critical fault."""
        return (
            self.ok
            and not self.is_contradictory
            and self.critical_intervention_reason is None
            and self.camera_status == "IDLE"
            and "actTakePicture" in self.available_apis
        )

    @property
    def critical_intervention_reason(self) -> str | None:
        """Return a reason string if physical user intervention is required."""
        if not self.ok:
            return None
        if self.storage_status and self.storage_status in CRITICAL_STORAGE_STATUSES:
            return f"storage requires intervention: {self.storage_status}"
        return None


@dataclass(frozen=True)
class ShutterResponse:
    """Normalized outcome of ``actTakePicture`` or ``awaitTakePicture``."""

    outcome: ShutterCallOutcome
    postview_urls: tuple[str, ...] = ()
    error_code: int | None = None
    error_message: str | None = None
    transport_error: str | None = None
    timed_out: bool = False
    latency_ms: float = 0.0


def classify_shutter_rpc(result: RpcResult, *, postview_urls: list[str] | None = None) -> ShutterResponse:
    """Map a raw Sony ``RpcResult`` to a ``ShutterResponse``."""
    urls = tuple(postview_urls or ())
    if result.ok:
        return ShutterResponse(
            outcome=ShutterCallOutcome.ACKNOWLEDGED,
            postview_urls=urls,
            latency_ms=result.latency_ms,
        )
    if result.is_ambiguous:
        return ShutterResponse(
            outcome=ShutterCallOutcome.AMBIGUOUS,
            transport_error=result.transport_error,
            timed_out=result.timed_out,
            error_message=result.error_message,
            latency_ms=result.latency_ms,
        )
    code = result.error_code
    if code == ERR_STILL_CAPTURING:
        return ShutterResponse(
            outcome=ShutterCallOutcome.STILL_CAPTURING,
            error_code=code,
            error_message=result.error_message,
            latency_ms=result.latency_ms,
        )
    if code in RETRYABLE_REJECTION_CODES:
        return ShutterResponse(
            outcome=ShutterCallOutcome.DEFINITIVE_RETRYABLE,
            error_code=code,
            error_message=result.error_message,
            latency_ms=result.latency_ms,
        )
    if code in NON_RETRYABLE_REJECTION_CODES:
        return ShutterResponse(
            outcome=ShutterCallOutcome.DEFINITIVE_NON_RETRYABLE,
            error_code=code,
            error_message=result.error_message,
            latency_ms=result.latency_ms,
        )
    # Unknown/generic error codes (e.g. 1 Any, 2 Timeout, HTTP 5xx without JSON-RPC
    # error) cannot prove the shutter did not fire -> conservative AMBIGUOUS.
    return ShutterResponse(
        outcome=ShutterCallOutcome.AMBIGUOUS,
        error_code=code,
        error_message=result.error_message or f"unclassified error (http={result.http_status})",
        latency_ms=result.latency_ms,
    )


class CameraLink(Protocol):
    """Protocol consumed by Phase 1 engine, recovery manager, and session."""

    @property
    def endpoint(self) -> str: ...

    @property
    def is_simulated(self) -> bool: ...

    def connect(self, endpoint: str) -> None: ...

    def discover(self, *, timeout: float | None = None) -> list[EndpointCandidate]: ...

    def verify_identity(self, *, timeout: float | None = None) -> tuple[CameraIdentity | None, str | None]: ...

    def ensure_rec_mode(self, *, timeout: float | None = None) -> tuple[bool, str]: ...

    def ensure_raw_capture(
        self,
        *,
        enforce: bool = True,
        timeout: float | None = None,
    ) -> RawConfigResult: ...

    def read_snapshot(self, *, timeout: float = 10.0) -> CameraSnapshot: ...

    def read_shutter_speed(self) -> tuple[str | None, float | None]: ...

    def take_picture(self, *, timeout: float = 40.0) -> ShutterResponse: ...

    def await_picture(self, *, timeout: float = 60.0) -> ShutterResponse: ...


def _classify_storage_slot(slot: dict[str, Any]) -> str | None:
    status = slot.get("status")
    if status is not None:
        return str(status)
    storage_id = slot.get("storageID")
    if isinstance(storage_id, str) and storage_id.strip().lower() in ("no media", "nomedia"):
        return "No Media"
    record_target = slot.get("recordTarget")
    if record_target is False:
        return "No Recordable Media"
    rec_images = slot.get("numberOfRecordableImages")
    if isinstance(rec_images, int) and rec_images == 0:
        return "Full"
    if storage_id is not None:
        return "Normal"
    return None


def _extract_storage_slots(
    result_payload: Any,
    events_map: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collect storageInformation slot dicts from both flat and nested Sony getEvent shapes.

    Real Sony cameras (e.g. A7 II getEvent v1.x) place ``storageInformation`` as
    a nested array element (``result[10] = [{"type": "storageInformation", ...}]``),
    which ``phase0.reticle0.events.flatten`` intentionally skips because it only
    indexes top-level dicts. Phase 0's simulator uses a top-level dict wrapping a
    ``storageInformation`` list. Both shapes are handled here without altering Phase 0.
    """
    slots: list[dict[str, Any]] = []
    if isinstance(result_payload, list):
        for entry in result_payload:
            if isinstance(entry, list):
                for item in entry:
                    if isinstance(item, dict) and item.get("type") == "storageInformation":
                        slots.append(item)
    if slots:
        return slots

    storage_obj = events_map.get("storageInformation")
    if not isinstance(storage_obj, dict):
        return []
    nested = storage_obj.get("storageInformation")
    if isinstance(nested, list) and nested:
        return [slot for slot in nested if isinstance(slot, dict)]
    return [storage_obj]


def _extract_storage_status(
    events_map: dict[str, dict[str, Any]],
    *,
    raw_result: Any = None,
) -> str | None:
    slots = _extract_storage_slots(raw_result, events_map)
    if not slots:
        return None
    slot_statuses = [_classify_storage_slot(slot) for slot in slots]
    # Prefer any healthy recordable slot when multiple slots exist; otherwise report critical.
    for s in slot_statuses:
        if s is not None and s not in CRITICAL_STORAGE_STATUSES:
            return s
    for s in slot_statuses:
        if s is not None:
            return s
    return None


def _extract_shutter_speed(events_map: dict[str, dict[str, Any]]) -> str | None:
    obj = events_map.get("shutterSpeed")
    if isinstance(obj, dict):
        val = obj.get("currentShutterSpeed")
        if val is not None:
            return str(val)
    return None


def _extract_still_quality(events_map: dict[str, dict[str, Any]]) -> str | None:
    obj = events_map.get("stillQuality")
    if isinstance(obj, dict):
        val = obj.get("stillQuality")
        if val is not None:
            return str(val)
    return None


def _parse_still_quality_payload(payload: Any) -> tuple[str | None, list[str]]:
    """Parse Sony getStillQuality / getAvailableStillQuality result payloads."""
    if not isinstance(payload, list) or not payload:
        return None, []
    head = payload[0]
    if isinstance(head, dict):
        cur = head.get("stillQuality")
        cands = head.get("candidate")
        return (
            str(cur) if cur is not None else None,
            [str(x) for x in cands] if isinstance(cands, list) else [],
        )
    return None, []


class SonyCameraLink:
    """Production ``CameraLink`` backed by ``phase0.reticle0``."""

    def __init__(
        self,
        endpoint: str = "",
        *,
        recorder: Recorder | None = None,
        client_factory: Callable[[str], RpcClient] | None = None,
        discover_fn: Callable[[], list[EndpointCandidate]] | None = None,
        descriptor_info: EndpointCandidate | None = None,
    ) -> None:
        self._recorder = recorder
        self._client_factory = client_factory
        self._discover_fn = discover_fn
        self._descriptor_info = descriptor_info
        self._known_candidates: dict[str, EndpointCandidate] = {}
        if descriptor_info is not None:
            self._known_candidates[descriptor_info.endpoint] = descriptor_info
        self._endpoint = endpoint
        self._camera: SonyCamera | None = None
        if endpoint:
            self.connect(endpoint)

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def is_simulated(self) -> bool:
        if self._camera is not None:
            return self._camera.is_simulated
        ep = self._endpoint.lower()
        return "127.0.0.1" in ep or "localhost" in ep or "::1" in ep

    def _require_camera(self) -> SonyCamera:
        if self._camera is None:
            raise RuntimeError("CameraLink is not connected to an endpoint")
        return self._camera

    def connect(self, endpoint: str) -> None:
        if not endpoint:
            raise ValueError("endpoint must be non-empty")
        self._endpoint = endpoint
        client = self._client_factory(endpoint) if self._client_factory else None
        self._camera = SonyCamera(endpoint, recorder=self._recorder, client=client)

    def discover(self, *, timeout: float | None = None) -> list[EndpointCandidate]:
        if self._discover_fn is not None:
            candidates = list(self._discover_fn())
            for cand in candidates:
                self._known_candidates[cand.endpoint] = cand
            return candidates
        ssdp_kwargs: dict[str, Any] = {}
        desc_timeout = _descriptor.DESCRIPTOR_TIMEOUT
        if timeout is not None:
            if timeout <= 0:
                return []
            # Keep SSDP M-SEARCH + descriptor fetch bounded within timeout.
            mx = max(1, min(2, int(timeout // 2)))
            settle = max(0.1, min(1.0, timeout - mx - 0.5))
            ssdp_kwargs = {"mx": mx, "attempts": 1 if timeout < 3.0 else 3, "settle_seconds": settle}
            desc_timeout = max(0.1, min(desc_timeout, timeout))
        candidates: list[EndpointCandidate] = []
        seen: set[str] = set()
        for item in _ssdp.discover_all_interfaces(**ssdp_kwargs):
            try:
                response = requests.get(item.location, timeout=desc_timeout)
                response.raise_for_status()
                xml_text = response.text
                desc = _descriptor.parse_device_description(xml_text, location=item.location)
                udn, serial = parse_descriptor_device_ids(xml_text)
            except Exception:  # noqa: BLE001
                continue
            ep = desc.camera_endpoint
            if ep and ep not in seen:
                seen.add(ep)
                cand = EndpointCandidate(
                    endpoint=ep,
                    model_name=desc.model_name,
                    friendly_name=desc.friendly_name,
                    location=desc.location,
                    udn=udn,
                    serial_number=serial,
                    usn=item.headers.get("usn"),
                )
                self._known_candidates[ep] = cand
                candidates.append(cand)
        return candidates

    def verify_identity(self, *, timeout: float | None = None) -> tuple[CameraIdentity | None, str | None]:
        camera = self._require_camera()
        call_timeout = timeout if timeout is not None else 10.0
        if call_timeout <= 0:
            return None, "identity verification deadline exceeded"
        app = camera.rpc.call("getApplicationInfo", timeout=call_timeout)
        if not app.ok:
            return None, f"getApplicationInfo failed: {app.error_message}"
        values = app.result if isinstance(app.result, list) else []
        app_name = str(values[0]) if len(values) > 0 else None
        api_ver = str(values[1]) if len(values) > 1 else None
        # Load capabilities bounded by timeout
        versions = camera.rpc.call("getVersions", timeout=call_timeout)
        if versions.ok:
            value = camera.flat_list(versions)
            if isinstance(value, list):
                camera.capabilities.versions = [str(item) for item in value]
        methods = camera.rpc.call("getMethodTypes", [""], timeout=call_timeout)
        rows = methods.results
        if isinstance(rows, list):
            supported: dict[str, list[str]] = {}
            for row in rows:
                if not isinstance(row, list) or not row:
                    continue
                name = str(row[0])
                row_version = str(row[3]) if len(row) > 3 else "1.0"
                supported.setdefault(name, []).append(row_version)
            camera.capabilities.supported = supported
        available = camera.rpc.call("getAvailableApiList", timeout=call_timeout)
        if available.ok:
            camera.capabilities.available = camera.available_list(available)

        info = self._known_candidates.get(self._endpoint) or (
            self._descriptor_info if self._descriptor_info and self._descriptor_info.endpoint == self._endpoint else None
        )
        udn = info.udn if info else None
        serial = info.serial_number if info else None
        model_name = info.model_name if info else None
        friendly_name = info.friendly_name if info else None
        location = info.location if info else None
        usn = info.usn if info else None

        # Re-read descriptor XML when location is known to verify live device UDN/serial.
        if location:
            try:
                resp = requests.get(location, timeout=min(_descriptor.DESCRIPTOR_TIMEOUT, call_timeout))
                resp.raise_for_status()
                live_desc = _descriptor.parse_device_description(resp.text, location=location)
                live_udn, live_serial = parse_descriptor_device_ids(resp.text)
                model_name = live_desc.model_name or model_name
                friendly_name = live_desc.friendly_name or friendly_name
                udn = live_udn or udn
                serial = live_serial or serial
            except Exception:  # noqa: BLE001
                pass

        identity = CameraIdentity(
            endpoint=self._endpoint,
            application_name=app_name,
            api_version=api_ver,
            model_name=model_name,
            friendly_name=friendly_name,
            descriptor_location=location,
            udn=udn,
            serial_number=serial,
            usn=usn,
        )
        return identity, None

    def ensure_rec_mode(self, *, timeout: float | None = None) -> tuple[bool, str]:
        camera = self._require_camera()
        call_timeout = timeout if timeout is not None else 10.0
        if call_timeout <= 0:
            return False, "rec-mode deadline exceeded"
        snap = self.read_snapshot(timeout=call_timeout)
        if not snap.ok:
            return False, f"snapshot failed before rec-mode check: {snap.error_message or snap.transport_error}"
        if snap.camera_status == "IDLE":
            return True, "camera already IDLE"
        if snap.camera_status != "NotReady":
            return False, f"unexpected camera status {snap.camera_status!r} before rec-mode"
        if "startRecMode" not in snap.available_apis and not camera.capabilities.is_available("startRecMode"):
            return False, "camera is NotReady and startRecMode is not available"
        res = camera.rpc.call("startRecMode", timeout=call_timeout)
        if not res.ok:
            return False, f"startRecMode failed: {res.error_message}"
        return True, "startRecMode issued"

    def ensure_raw_capture(
        self,
        *,
        enforce: bool = True,
        timeout: float | None = None,
    ) -> RawConfigResult:
        """Validate or enforce RAW still quality over the Sony API (NFR 9).

        When the camera firmware does not expose ``stillQuality`` (as measured on
        Sony A7 II Smart Remote Control SR/4.30), returns ``UNSUPPORTED_BY_API``
        so the session can require explicit operator confirmation rather than
        silently assuming RAW.
        """
        camera = self._require_camera()
        call_timeout = timeout if timeout is not None else 10.0
        if call_timeout <= 0:
            return RawConfigResult(status=RawValidationStatus.ERROR, detail="RAW validation deadline exceeded")

        caps = camera.capabilities
        current: str | None = None
        candidates: list[str] = []

        if caps.supports("getAvailableStillQuality") and caps.is_available("getAvailableStillQuality"):
            res = camera.rpc.call("getAvailableStillQuality", timeout=call_timeout)
            if not res.ok:
                return RawConfigResult(
                    status=RawValidationStatus.ERROR,
                    detail=f"getAvailableStillQuality failed: {res.error_message}",
                )
            current, candidates = _parse_still_quality_payload(res.result)
        elif caps.supports("getStillQuality") and caps.is_available("getStillQuality"):
            res = camera.rpc.call("getStillQuality", timeout=call_timeout)
            if not res.ok:
                return RawConfigResult(
                    status=RawValidationStatus.ERROR,
                    detail=f"getStillQuality failed: {res.error_message}",
                )
            current, candidates = _parse_still_quality_payload(res.result)
        else:
            snap = self.read_snapshot(timeout=call_timeout)
            if snap.ok and snap.still_quality is not None:
                current = snap.still_quality

        if current is None:
            return RawConfigResult(
                status=RawValidationStatus.UNSUPPORTED_BY_API,
                detail="camera firmware does not expose stillQuality over the API; verify RAW on-camera",
            )

        if is_raw_quality(current):
            return RawConfigResult(
                status=RawValidationStatus.VERIFIED,
                current_quality=current,
                available_qualities=tuple(candidates),
                detail=f"camera reports RAW stillQuality={current!r}",
            )

        if enforce and caps.supports("setStillQuality") and caps.is_available("setStillQuality"):
            chosen = pick_raw_option(candidates)
            if chosen is not None:
                set_res = camera.rpc.call("setStillQuality", [{"stillQuality": chosen}], timeout=call_timeout)
                if not set_res.ok:
                    return RawConfigResult(
                        status=RawValidationStatus.NOT_RAW,
                        current_quality=current,
                        available_qualities=tuple(candidates),
                        detail=f"setStillQuality({chosen!r}) rejected: {set_res.error_message}",
                    )
                # Read back once to verify RAW took effect
                observed: str | None = None
                if caps.supports("getStillQuality") and caps.is_available("getStillQuality"):
                    rb = camera.rpc.call("getStillQuality", timeout=call_timeout)
                    if rb.ok:
                        observed, _ = _parse_still_quality_payload(rb.result)
                else:
                    snap_after = self.read_snapshot(timeout=call_timeout)
                    observed = snap_after.still_quality
                if is_raw_quality(observed):
                    return RawConfigResult(
                        status=RawValidationStatus.ENFORCED,
                        current_quality=observed,
                        available_qualities=tuple(candidates),
                        detail=f"enforced RAW stillQuality={observed!r}",
                    )
                return RawConfigResult(
                    status=RawValidationStatus.NOT_RAW,
                    current_quality=observed or current,
                    available_qualities=tuple(candidates),
                    detail=f"setStillQuality({chosen!r}) readback did not confirm RAW (observed={observed!r})",
                )

        return RawConfigResult(
            status=RawValidationStatus.NOT_RAW,
            current_quality=current,
            available_qualities=tuple(candidates),
            detail=f"camera stillQuality is {current!r} (not RAW) and cannot be switched to RAW via API",
        )

    def read_snapshot(self, *, timeout: float = 10.0) -> CameraSnapshot:
        camera = self._require_camera()
        res = camera.get_event(polling=False, timeout=timeout)
        if not res.ok:
            return CameraSnapshot(
                camera_status=None,
                transport_error=res.transport_error,
                error_code=res.error_code,
                error_message=res.error_message,
                latency_ms=res.latency_ms,
            )
        events_map = _events.flatten(res.result)
        status_val = (events_map.get("cameraStatus") or {}).get("cameraStatus")
        camera_status = str(status_val) if status_val is not None else None

        api_names = (events_map.get("availableApiList") or {}).get("names")
        if isinstance(api_names, list):
            available = frozenset(str(name) for name in api_names)
        else:
            available = frozenset(camera.capabilities.available)

        shoot_mode_val = (events_map.get("shootMode") or {}).get("currentShootMode")
        shoot_mode = str(shoot_mode_val) if shoot_mode_val is not None else None
        storage_status = _extract_storage_status(events_map, raw_result=res.result)
        shutter_str = _extract_shutter_speed(events_map)
        exp_s = shutter_seconds(shutter_str) if shutter_str is not None else None
        still_quality = _extract_still_quality(events_map)

        return CameraSnapshot(
            camera_status=camera_status,
            available_apis=available,
            shoot_mode=shoot_mode,
            storage_status=storage_status,
            shutter_speed=shutter_str,
            exposure_s=exp_s,
            still_quality=still_quality,
            latency_ms=res.latency_ms,
        )

    def read_shutter_speed(self) -> tuple[str | None, float | None]:
        camera = self._require_camera()
        res = camera.get_shutter_speed()
        if not res.ok:
            return None, None
        values = camera.flat_list(res)
        if not values:
            return None, None
        shutter_str = str(values[0])
        return shutter_str, shutter_seconds(shutter_str)

    def take_picture(self, *, timeout: float = 40.0) -> ShutterResponse:
        camera = self._require_camera()
        res = camera.take_picture(timeout=timeout)
        urls = camera.postview_urls(res) if res.ok else []
        return classify_shutter_rpc(res, postview_urls=urls)

    def await_picture(self, *, timeout: float = 60.0) -> ShutterResponse:
        camera = self._require_camera()
        res = camera.await_picture(timeout=timeout)
        urls = camera.postview_urls(res) if res.ok else []
        return classify_shutter_rpc(res, postview_urls=urls)
