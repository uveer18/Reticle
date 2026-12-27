"""Protocol serialization and cold startup latency micro-benchmarks.

All timings use real monotonic clocks (``time.perf_counter_ns``) and realistic
Sony A7 II payloads (the 68-API ``getEvent`` response and UPnP descriptor XML).
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from phase0.reticle0 import descriptor as _descriptor
from phase0.reticle0 import events as _events
from phase0.reticle0.rpc import RpcResult
from phase1.engine.camera import (
    _extract_storage_status,
    classify_shutter_rpc,
    parse_descriptor_device_ids,
)
from phase2.phase2a.metrics import compute_stats
from phase2.phase2a.sim_server import build_a7ii_event_result, build_descriptor_xml

REPO_ROOT = Path(__file__).resolve().parents[2]


def run_protocol_serialization_benchmarks(
    *,
    warmup_iters: int = 500,
    measured_iters: int = 5000,
) -> dict[str, Any]:
    """Measure JSON-RPC encode/decode, event flattening, storage extraction, classification, and XML parsing."""
    event_payload = {
        "id": 42,
        "result": build_a7ii_event_result(
            camera_status="IDLE",
            act_available=True,
            storage_id="Memory Card 1",
            recordable_images=1228,
            shutter_speed="1/100",
        ),
    }
    event_json_str = json.dumps(event_payload)
    event_result_list = event_payload["result"]
    rpc_req_body = {"method": "getEvent", "params": [False], "id": 42, "version": "1.3"}
    descriptor_xml = build_descriptor_xml(8080)
    shutter_rpc = RpcResult(
        method="actTakePicture",
        endpoint="http://127.0.0.1:8080/sony/camera",
        http_status=200,
        latency_ms=10.0,
        payload={"result": [["http://127.0.0.1:8080/postview/IMG0001.JPG"]]},
    )

    ops = {
        "json_rpc_encode": lambda: json.dumps(rpc_req_body),
        "json_rpc_decode_get_event": lambda: json.loads(event_json_str),
        "event_flatten_and_storage_extract": lambda: _extract_storage_status(
            _events.flatten(event_result_list), raw_result=event_result_list
        ),
        "shutter_rpc_classify": lambda: classify_shutter_rpc(
            shutter_rpc, postview_urls=["http://127.0.0.1:8080/postview/IMG0001.JPG"]
        ),
        "descriptor_xml_and_udn_parse": lambda: (
            _descriptor.parse_device_description(descriptor_xml, location="http://127.0.0.1:8080/scalarwebapi_dd.xml"),
            parse_descriptor_device_ids(descriptor_xml),
        ),
    }

    results: dict[str, Any] = {
        "warmup_iters": warmup_iters,
        "measured_iters": measured_iters,
        "event_payload_bytes": len(event_json_str.encode("utf-8")),
        "descriptor_xml_bytes": len(descriptor_xml.encode("utf-8")),
        "operations_ms": {},
    }

    for name, fn in ops.items():
        for _ in range(warmup_iters):
            fn()
        samples_ms: list[float] = []
        cpu_start = time.process_time_ns()
        for _ in range(measured_iters):
            t0 = time.perf_counter_ns()
            fn()
            samples_ms.append((time.perf_counter_ns() - t0) / 1e6)
        cpu_ms = (time.process_time_ns() - cpu_start) / 1e6
        stats = compute_stats(samples_ms)
        assert stats is not None
        results["operations_ms"][name] = {
            **stats.as_dict(decimals=6),
            "total_cpu_ms": round(cpu_ms, 3),
        }

    return results


def run_startup_latency_benchmark(
    endpoint: str,
    descriptor_url: str,
    *,
    warmup_runs: int = 1,
    measured_runs: int = 5,
) -> dict[str, Any]:
    """Measure cold subprocess startup: spawn -> Python import -> session init -> verified IDLE."""
    warmup_records: list[dict[str, Any]] = []
    measured_records: list[dict[str, Any]] = []

    total_runs = warmup_runs + measured_runs
    for idx in range(total_runs):
        t_spawn = time.perf_counter_ns()
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "phase2.phase2a.worker",
                "--startup-probe",
                "--endpoint",
                endpoint,
                "--descriptor-url",
                descriptor_url,
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        total_wall_ms = (time.perf_counter_ns() - t_spawn) / 1e6
        if proc.returncode != 0:
            raise RuntimeError(f"startup probe failed (rc={proc.returncode}): {proc.stderr}")
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        record = {
            "run_index": idx,
            "is_warmup": idx < warmup_runs,
            "total_cold_startup_ms": round(total_wall_ms, 3),
            "import_ms": payload["import_ms"],
            "init_verify_ms": payload["init_verify_ms"],
            "worker_cpu_ms": payload["worker_cpu_ms"],
            "worker_rss_mib": payload["worker_rss_mib"],
            "worker_peak_rss_mib": payload["worker_peak_rss_mib"],
        }
        if idx < warmup_runs:
            warmup_records.append(record)
        else:
            measured_records.append(record)

    return {
        "warmup_runs": warmup_runs,
        "measured_runs": measured_runs,
        "warmup": warmup_records,
        "runs": measured_records,
        "total_cold_startup_ms": compute_stats([r["total_cold_startup_ms"] for r in measured_records]).as_dict(decimals=3),  # type: ignore[union-attr]
        "import_ms": compute_stats([r["import_ms"] for r in measured_records]).as_dict(decimals=3),  # type: ignore[union-attr]
        "init_verify_ms": compute_stats([r["init_verify_ms"] for r in measured_records]).as_dict(decimals=3),  # type: ignore[union-attr]
    }
