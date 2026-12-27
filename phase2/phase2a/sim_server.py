"""Standalone HTTP/1.1 Sony ScalarWebAPI benchmark simulator process.

Runs as an independent OS process (``python -m phase2a.sim_server --port 0``)
so that:
* Simulator CPU time and RSS/PeakRSS are measured completely independently from
  the Reticle process (Requirement 7).
* A future Java implementation of Reticle can benchmark against the exact same
  HTTP server, payloads, latency profiles, and fault-injection schedules
  (Requirement 10).
* HTTP/1.1 keep-alive avoids Windows TCP ephemeral port exhaustion across 9,999
  logical frames (~20,000 requests).
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from phase2.phase2a.sysinfo import sample_process  # noqa: E402
from phase2.phase2a.workloads import SimProfile  # noqa: E402

# Realistic 68-API Sony A7 II availableApiList matching measured hardware traces.
A7II_AVAILABLE_APIS: list[str] = [
    "getApplicationInfo", "getVersions", "getMethodTypes", "getAvailableApiList",
    "getEvent", "startRecMode", "stopRecMode", "setCameraFunction",
    "getCameraFunction", "getSupportedCameraFunction", "getAvailableCameraFunction",
    "getShootMode", "setShootMode", "getSupportedShootMode", "getAvailableShootMode",
    "actTakePicture", "awaitTakePicture", "startLiveview", "stopLiveview",
    "startLiveviewWithSize", "getLiveviewSize", "getSupportedLiveviewSize",
    "getAvailableLiveviewSize", "setLiveviewFrameInfo", "getLiveviewFrameInfo",
    "getShutterSpeed", "setShutterSpeed", "getSupportedShutterSpeed", "getAvailableShutterSpeed",
    "getIsoSpeedRate", "setIsoSpeedRate", "getSupportedIsoSpeedRate", "getAvailableIsoSpeedRate",
    "getFNumber", "setFNumber", "getSupportedFNumber", "getAvailableFNumber",
    "getExposureMode", "setExposureMode", "getSupportedExposureMode", "getAvailableExposureMode",
    "getExposureCompensation", "setExposureCompensation",
    "getSupportedExposureCompensation", "getAvailableExposureCompensation",
    "getWhiteBalance", "setWhiteBalance", "getSupportedWhiteBalance", "getAvailableWhiteBalance",
    "getFocusMode", "setFocusMode", "getSupportedFocusMode", "getAvailableFocusMode",
    "getPostviewImageSize", "setPostviewImageSize",
    "getSupportedPostviewImageSize", "getAvailablePostviewImageSize",
    "getSelfTimer", "setSelfTimer", "getSupportedSelfTimer", "getAvailableSelfTimer",
    "getFlashMode", "setFlashMode", "getSupportedFlashMode", "getAvailableFlashMode",
    "getStorageInformation", "getBatteryInfo", "getTouchAFPosition", "getProgramShift",
]

A7II_METHOD_TYPES: list[list[Any]] = [
    [name, [], ["string*"], "1.0"] for name in A7II_AVAILABLE_APIS
] + [
    ["getEvent", ["bool"], ["{...}*"], "1.1"],
    ["getEvent", ["bool"], ["{...}*"], "1.3"],
]

BENCH_UDN = "uuid:000000001000-1010-8000-9E50D15C5474"


def build_a7ii_event_result(
    *,
    camera_status: str = "IDLE",
    act_available: bool = True,
    storage_id: str = "Memory Card 1",
    recordable_images: int = 1200,
    shutter_speed: str = "1/100",
) -> list[Any]:
    """Build a realistic Sony A7 II 35-slot ``getEvent`` response including nested ``storageInformation``."""
    apis = A7II_AVAILABLE_APIS if act_available else [a for a in A7II_AVAILABLE_APIS if a != "actTakePicture"]
    result: list[Any] = [None] * 35
    result[0] = {"type": "availableApiList", "names": apis}
    result[1] = {"type": "cameraStatus", "cameraStatus": camera_status}
    result[2] = {"type": "zoomInformation", "zoomPosition": 0, "zoomNumberBox": 0, "zoomIndexCurrentBox": 0, "zoomPositionCurrentBox": 0}
    result[3] = {"type": "liveviewStatus", "liveviewStatus": False}
    result[10] = [
        {
            "type": "storageInformation",
            "storageID": storage_id,
            "recordTarget": True,
            "numberOfRecordableImages": recordable_images,
            "recordableTime": -1,
            "storageDescription": "Storage Media",
        }
    ]
    result[12] = {"type": "cameraFunction", "currentCameraFunction": "Remote Shooting"}
    result[21] = {"type": "shootMode", "currentShootMode": "still", "shootModeCandidates": ["still", "movie"]}
    result[32] = {"type": "shutterSpeed", "currentShutterSpeed": shutter_speed, "shutterSpeedCandidates": ["1/100", '1"', '5"', '30"']}
    return result


def build_descriptor_xml(port: int) -> str:
    return (
        '<?xml version="1.0"?>\n'
        '<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:av="urn:schemas-sony-com:av">\n'
        "  <device>\n"
        "    <friendlyName>ILCE-7M2</friendlyName>\n"
        "    <modelName>SonyImagingDevice</modelName>\n"
        f"    <UDN>{BENCH_UDN}</UDN>\n"
        "    <av:X_ScalarWebAPI_DeviceInfo>\n"
        "      <av:X_ScalarWebAPI_Version>1.0</av:X_ScalarWebAPI_Version>\n"
        "      <av:X_ScalarWebAPI_ServiceList>\n"
        "        <av:X_ScalarWebAPI_Service>\n"
        "          <av:X_ScalarWebAPI_ServiceType>camera</av:X_ScalarWebAPI_ServiceType>\n"
        f"          <av:X_ScalarWebAPI_ActionList_URL>http://127.0.0.1:{port}/sony</av:X_ScalarWebAPI_ActionList_URL>\n"
        "        </av:X_ScalarWebAPI_Service>\n"
        "      </av:X_ScalarWebAPI_ServiceList>\n"
        "    </av:X_ScalarWebAPI_DeviceInfo>\n"
        "  </device>\n"
        "</root>\n"
    )


class BenchmarkSimState:
    """Thread-safe mutable state and independent telemetry for the simulator process."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.profile = SimProfile()
        self.reset_counters()

    def configure(self, profile: SimProfile) -> None:
        with self.lock:
            self.profile = profile
            self._reset_locked()

    def reset_counters(self) -> None:
        with self.lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        self.shots = 0
        self.busy_polls_left = 0
        self.pending_await_exposure = False
        self.disconnect_until: float = 0.0
        self.disconnected_requests = 0
        self.disconnect_events = 0
        self.requests_by_method: dict[str, int] = {}
        self.total_sim_network_delay_s = 0.0
        self.total_sim_camera_processing_s = 0.0
        self._proc_start = sample_process()

    def is_disconnected(self) -> bool:
        with self.lock:
            if self.disconnect_until > 0.0 and time.perf_counter() < self.disconnect_until:
                self.disconnected_requests += 1
                return True
            return False

    def stats_snapshot(self) -> dict[str, Any]:
        with self.lock:
            now_sample = sample_process()
            return {
                "pid": now_sample.pid,
                "cpu_time_delta_s": round(now_sample.cpu_time_s - self._proc_start.cpu_time_s, 6),
                "wall_elapsed_s": round(now_sample.monotonic_s - self._proc_start.monotonic_s, 6),
                "rss_bytes": now_sample.rss_bytes,
                "rss_mib": round(now_sample.rss_bytes / (1024 * 1024), 3),
                "peak_rss_bytes": now_sample.peak_rss_bytes,
                "peak_rss_mib": round(now_sample.peak_rss_bytes / (1024 * 1024), 3),
                "shots": self.shots,
                "total_requests": sum(self.requests_by_method.values()),
                "requests_by_method": dict(self.requests_by_method),
                "disconnect_events": self.disconnect_events,
                "disconnected_requests": self.disconnected_requests,
                "total_sim_network_delay_s": round(self.total_sim_network_delay_s, 6),
                "total_sim_camera_processing_s": round(self.total_sim_camera_processing_s, 6),
            }


def _sleep_ms(ms: float) -> float:
    if ms <= 0.0:
        return 0.0
    t0 = time.perf_counter()
    time.sleep(ms / 1000.0)
    return time.perf_counter() - t0


class BenchmarkSimServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int]) -> None:
        self.sim_state = BenchmarkSimState()
        super().__init__(server_address, BenchmarkSimHandler)


class BenchmarkSimHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ReticleBenchSim/2.0"

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
        close: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close" if close else "keep-alive")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)
        if close:
            self.close_connection = True

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, raw, "application/json", extra_headers=extra_headers)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def _drop_connection(self) -> None:
        # Simulate a hard Wi-Fi link loss by abruptly closing the TCP socket.
        self.close_connection = True
        try:
            self.connection.close()
        except OSError:
            pass

    def do_GET(self) -> None:  # noqa: N802
        state: BenchmarkSimState = self.server.sim_state  # type: ignore[attr-defined]
        path = self.path.rstrip("/")

        if path == "/_bench/stats":
            self._send_json(200, state.stats_snapshot())
            return

        if path in ("/scalarwebapi_dd.xml", "/dd.xml"):
            if state.is_disconnected():
                self._drop_connection()
                return
            net_s = _sleep_ms(state.profile.network_latency_ms)
            with state.lock:
                state.total_sim_network_delay_s += net_s
            xml = build_descriptor_xml(self.server.server_address[1]).encode("utf-8")
            self._send_bytes(200, xml, "text/xml; charset=utf-8")
            return

        self._send_bytes(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        state: BenchmarkSimState = self.server.sim_state  # type: ignore[attr-defined]
        path = self.path.rstrip("/")

        if path == "/_bench/configure":
            data = self._read_json()
            state.configure(SimProfile.from_dict(data))
            self._send_json(200, {"ok": True})
            return

        if path == "/_bench/reset":
            state.reset_counters()
            self._send_json(200, {"ok": True})
            return

        if path == "/_bench/shutdown":
            self._send_json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if path != "/sony/camera":
            self._send_bytes(404, b"not found", "text/plain")
            return

        req = self._read_json()

        # Check simulated outage window before handling RPC
        if state.is_disconnected():
            self._drop_connection()
            return

        method = str(req.get("method", ""))
        req_id = req.get("id", 1)
        profile = state.profile

        net_s = _sleep_ms(profile.network_latency_ms)
        cam_s = 0.0

        with state.lock:
            state.requests_by_method[method] = state.requests_by_method.get(method, 0) + 1
            state.total_sim_network_delay_s += net_s

        payload: dict[str, Any]
        if method == "getApplicationInfo":
            payload = {"result": ["Smart Remote Control SR/4.30 __SAK__", "2.1.4"]}
        elif method == "getVersions":
            payload = {"result": [["1.0", "1.1", "1.2", "1.3"]]}
        elif method == "getMethodTypes":
            payload = {"results": A7II_METHOD_TYPES}
        elif method == "getAvailableApiList":
            payload = {"result": [A7II_AVAILABLE_APIS]}
        elif method == "getShutterSpeed":
            payload = {"result": [profile.shutter_speed]}
        elif method == "startRecMode":
            payload = {"result": [0]}
        elif method == "getEvent":
            with state.lock:
                if state.busy_polls_left > 0:
                    state.busy_polls_left -= 1
                    status = "StillSaving"
                    act_avail = False
                else:
                    status = "IDLE"
                    act_avail = True
                remaining_imgs = max(1, 1200 - state.shots)
            payload = {
                "result": build_a7ii_event_result(
                    camera_status=status,
                    act_available=act_avail,
                    recordable_images=remaining_imgs,
                    shutter_speed=profile.shutter_speed,
                )
            }
        elif method == "actTakePicture":
            if profile.use_long_exposure_40403:
                # Split exposure into act (40403) + await (ACK)
                cam_s = _sleep_ms(profile.exposure_ms * 0.5)
                with state.lock:
                    state.shots += 1
                    state.pending_await_exposure = True
                    state.total_sim_camera_processing_s += cam_s
                payload = {"error": [40403, "Long shooting"]}
            else:
                cam_s = _sleep_ms(profile.exposure_ms + profile.processing_ms)
                with state.lock:
                    state.shots += 1
                    shot_num = state.shots
                    state.busy_polls_left = profile.ready_busy_polls
                    state.total_sim_camera_processing_s += cam_s
                    if (
                        profile.disconnect_every_n_frames > 0
                        and shot_num % profile.disconnect_every_n_frames == 0
                        and profile.disconnect_duration_ms > 0
                    ):
                        state.disconnect_until = time.perf_counter() + (profile.disconnect_duration_ms / 1000.0)
                        state.disconnect_events += 1
                port = self.server.server_address[1]
                payload = {"result": [[f"http://127.0.0.1:{port}/postview/IMG{shot_num:04d}.JPG"]]}
        elif method == "awaitTakePicture":
            cam_s = _sleep_ms(profile.exposure_ms * 0.5 + profile.processing_ms)
            with state.lock:
                shot_num = state.shots
                state.pending_await_exposure = False
                state.busy_polls_left = profile.ready_busy_polls
                state.total_sim_camera_processing_s += cam_s
            port = self.server.server_address[1]
            payload = {"result": [[f"http://127.0.0.1:{port}/postview/IMG{shot_num:04d}.JPG"]]}
        else:
            payload = {"error": [12, "No Such Method"]}

        payload["id"] = req_id
        self._send_json(
            200,
            payload,
            extra_headers={
                "X-Bench-Network-Delay-Ms": f"{net_s * 1000.0:.4f}",
                "X-Bench-Camera-Processing-Ms": f"{cam_s * 1000.0:.4f}",
            },
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Standalone HTTP/1.1 Sony benchmark simulator")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)

    server = BenchmarkSimServer((args.host, args.port))
    port = server.server_address[1]
    ready_msg = {
        "ready": True,
        "pid": sample_process().pid,
        "host": args.host,
        "port": port,
        "base_url": f"http://{args.host}:{port}",
        "endpoint": f"http://{args.host}:{port}/sony/camera",
        "descriptor_url": f"http://{args.host}:{port}/scalarwebapi_dd.xml",
    }
    print(json.dumps(ready_msg), flush=True)
    try:
        server.serve_forever(poll_interval=0.05)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
