"""Deterministic unit and integration tests for the Phase 2 benchmark & comparison suite."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import requests

from phase2.compare import (
    compile_java_harness,
    compute_delta,
    practical_significance_pct,
    run_java_microbench,
    run_java_startup_latency_benchmark,
    run_java_worker_once,
)
from phase2.instrumentation import InProcessBenchmarkCameraLink, TimedCameraLink, TimedClock
from phase2.metrics import METRIC_CATALOG, InMemoryMetricsSink, compute_stats, percentile
from phase2.microbench import run_protocol_serialization_benchmarks
from phase2.runner import SimulatorProcess
from phase2.sysinfo import collect_environment, sample_process
from phase2.worker import execute_workload
from phase2.workloads import SimProfile, WorkloadSpec, default_workloads


class MetricsAndStatsTests(unittest.TestCase):
    def test_percentile_and_summary_stats(self) -> None:
        data = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
        self.assertAlmostEqual(percentile(data, 50.0), 5.5)
        self.assertAlmostEqual(percentile(data, 0.0), 1.0)
        self.assertAlmostEqual(percentile(data, 100.0), 10.0)

        st = compute_stats(data)
        self.assertIsNotNone(st)
        assert st is not None
        self.assertEqual(st.count, 10)
        self.assertEqual(st.min, 1.0)
        self.assertEqual(st.max, 10.0)
        self.assertAlmostEqual(st.mean, 5.5)
        self.assertGreater(st.stdev, 3.0)
        self.assertAlmostEqual(st.p95, 9.55)
        self.assertAlmostEqual(st.p99, 9.91)
        self.assertIsNone(compute_stats([]))

    def test_prometheus_metric_catalog_conventions_and_sink(self) -> None:
        self.assertGreaterEqual(len(METRIC_CATALOG), 10)
        for spec in METRIC_CATALOG:
            self.assertTrue(spec.name.startswith("reticle_"), spec.name)
            self.assertIn(spec.kind, {"counter", "gauge", "histogram", "summary"})
            self.assertTrue(spec.help)

        sink = InMemoryMetricsSink()
        sink.observe("reticle_engine_frame_compute_seconds", 0.001, {"scenario": "S1", "mode": "IMMEDIATE"})
        sink.observe("reticle_engine_frame_compute_seconds", 0.002, {"mode": "IMMEDIATE", "scenario": "S1"})
        sink.inc("reticle_frames_total", 1.0, {"scenario": "S1", "outcome": "ACKNOWLEDGED"})
        sink.set_gauge("reticle_process_resident_memory_bytes", 123456.0, {"process": "reticle"})

        self.assertEqual(
            sink.series("reticle_engine_frame_compute_seconds", {"scenario": "S1", "mode": "IMMEDIATE"}),
            [0.001, 0.002],
        )


class WorkloadsAndEnvironmentTests(unittest.TestCase):
    def test_workload_json_round_trip(self) -> None:
        workloads = default_workloads()
        self.assertGreaterEqual(len(workloads), 8)
        ids = [w.workload_id for w in workloads]
        self.assertEqual(len(ids), len(set(ids)))

        encoded = json.dumps([w.as_dict() for w in workloads])
        decoded = [WorkloadSpec.from_dict(item) for item in json.loads(encoded)]
        self.assertEqual(decoded, workloads)

    def test_environment_and_process_telemetry(self) -> None:
        env = collect_environment()
        self.assertIn("cpu_model", env["hardware"])
        self.assertGreaterEqual(env["hardware"]["logical_cpus"], 1)
        self.assertIn("python_version", env["runtime"])
        self.assertIn("commit", env["git"])

        ps = sample_process()
        self.assertGreater(ps.pid, 0)
        self.assertGreater(ps.rss_bytes, 0)
        self.assertGreaterEqual(ps.peak_rss_bytes, ps.rss_bytes)

    def test_serialization_microbench_smoke(self) -> None:
        res = run_protocol_serialization_benchmarks(warmup_iters=10, measured_iters=50)
        self.assertGreater(res["event_payload_bytes"], 1000)
        self.assertEqual(len(res["operations_ms"]), 5)
        for op_stats in res["operations_ms"].values():
            self.assertEqual(op_stats["count"], 50)
            self.assertGreaterEqual(op_stats["max"], op_stats["p50"])


class SimulatorAndWorkerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sim = SimulatorProcess()
        self.sim.start()

    def tearDown(self) -> None:
        self.sim.stop()

    def test_standalone_simulator_process_isolation_and_headers(self) -> None:
        self.assertNotEqual(self.sim.pid, sample_process().pid)
        self.sim.configure(SimProfile(network_latency_ms=5.0, exposure_ms=10.0, processing_ms=5.0).as_dict())

        resp = requests.post(
            self.sim.endpoint,
            json={"method": "actTakePicture", "params": [], "id": 1, "version": "1.0"},
            timeout=5,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertGreater(float(resp.headers["X-Bench-Camera-Processing-Ms"]), 0.0)
        self.assertGreater(float(resp.headers["X-Bench-Network-Delay-Ms"]), 0.0)

        stats = self.sim.stats()
        self.assertEqual(stats["pid"], self.sim.pid)
        self.assertEqual(stats["shots"], 1)
        self.assertGreater(stats["rss_bytes"], 0)
        self.assertGreater(stats["total_sim_camera_processing_s"], 0.0)

    def test_worker_http_disconnect_recovery_and_time_separation(self) -> None:
        spec = WorkloadSpec(
            workload_id="TEST-disconnect",
            title="Mini disconnect recovery",
            category="recovery",
            transport="http",
            mode="INTERVAL",
            target_frames=6,
            interval_s=0.04,
            sim=SimProfile(
                network_latency_ms=2.0,
                exposure_ms=5.0,
                processing_ms=5.0,
                disconnect_every_n_frames=3,
                disconnect_duration_ms=40.0,
            ),
            warmup_runs=0,
            measured_runs=1,
            recovery_attempt_delays_s=(0.0, 0.06, 0.12),
            memory_sample_every=3,
        )
        self.sim.configure(spec.sim.as_dict())
        out = execute_workload(spec, endpoint=self.sim.endpoint, descriptor_url=self.sim.descriptor_url)

        self.assertEqual(out["final_state"], "COMPLETED")
        self.assertEqual(out["outcomes"]["acknowledged"], 6)
        self.assertGreaterEqual(out["recovery"]["successful"], 1)
        self.assertGreater(out["timing_breakdown_s"]["camera_processing_s"], 0.0)
        self.assertGreater(out["timing_breakdown_s"]["network_comm_s"], 0.0)
        self.assertGreater(out["timing_breakdown_s"]["intentional_wait_s"], 0.0)

    def test_worker_cancellation_responsiveness(self) -> None:
        spec = WorkloadSpec(
            workload_id="TEST-cancel",
            title="Mini cancel while waiting",
            category="cancellation",
            transport="http",
            mode="INTERVAL",
            target_frames=5,
            interval_s=5.0,
            sim=SimProfile(network_latency_ms=1.0, exposure_ms=5.0, processing_ms=5.0),
            warmup_runs=0,
            measured_runs=1,
            cancel_mode="while_waiting",
            cancel_delay_ms=50.0,
        )
        self.sim.configure(spec.sim.as_dict())
        out = execute_workload(spec, endpoint=self.sim.endpoint, descriptor_url=self.sim.descriptor_url)

        self.assertEqual(out["final_state"], "TERMINATED")
        self.assertEqual(out["outcomes"]["acknowledged"], 1)
        self.assertIsNotNone(out["cancellation"]["cancel_latency_ms"])
        self.assertLess(out["cancellation"]["cancel_latency_ms"], 500.0)

    def test_in_process_zero_latency_baseline(self) -> None:
        spec = WorkloadSpec(
            workload_id="TEST-inproc",
            title="Mini in-process",
            category="endurance",
            transport="in_process",
            mode="IMMEDIATE",
            target_frames=20,
            sim=SimProfile(),
            warmup_runs=0,
            measured_runs=1,
            memory_sample_every=10,
        )
        out = execute_workload(spec, endpoint="", descriptor_url="")
        self.assertEqual(out["final_state"], "COMPLETED")
        self.assertEqual(out["outcomes"]["acknowledged"], 20)
        self.assertEqual(out["timing_breakdown_s"]["camera_processing_s"], 0.0)
        self.assertEqual(out["timing_breakdown_s"]["intentional_wait_s"], 0.0)


class JavaHarnessAndComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.build_dir = compile_java_harness()

    def setUp(self) -> None:
        self.sim = SimulatorProcess()
        self.sim.start()

    def tearDown(self) -> None:
        self.sim.stop()

    def test_comparison_delta_and_practical_significance(self) -> None:
        d = compute_delta(4.0, 1.0, decimals=3)
        self.assertEqual(d["abs_diff"], -3.0)
        self.assertEqual(d["pct_diff"], -75.0)
        self.assertEqual(d["speedup_py_over_java"], 4.0)

        d_none = compute_delta(None, 2.0)
        self.assertIsNone(d_none["abs_diff"])

        ps = practical_significance_pct(-3.586)
        self.assertAlmostEqual(ps["pct_of_short_raw_capture"], 0.1, places=3)
        self.assertLess(ps["pct_of_30s_capture"], 0.02)

    def test_java_microbench_payload_parity(self) -> None:
        py_res = run_protocol_serialization_benchmarks(warmup_iters=10, measured_iters=50)
        jv_res = run_java_microbench(build_dir=self.build_dir, warmup_iters=50, measured_iters=50)
        self.assertEqual(py_res["event_payload_bytes"], jv_res["event_payload_bytes"])
        self.assertEqual(py_res["descriptor_xml_bytes"], jv_res["descriptor_xml_bytes"])
        self.assertEqual(set(py_res["operations_ms"].keys()), set(jv_res["operations_ms"].keys()))
        self.assertEqual(set(py_res["operations_ms"].keys()), set(jv_res["cold_operations_ms"].keys()))

    def test_java_startup_probe_and_os_rss(self) -> None:
        self.sim.configure(SimProfile().as_dict())
        res = run_java_startup_latency_benchmark(
            self.sim.endpoint,
            self.sim.descriptor_url,
            build_dir=self.build_dir,
            warmup_runs=0,
            measured_runs=2,
        )
        self.assertEqual(len(res["runs"]), 2)
        self.assertGreater(res["total_cold_startup_ms"]["p50"], 0.0)
        self.assertGreater(res["runs"][0]["worker_peak_rss_mib"], 0.0)

    def test_java_and_python_http_disconnect_recovery_equivalence(self) -> None:
        spec = WorkloadSpec(
            workload_id="TEST-java-disconnect",
            title="Mini disconnect recovery equivalence",
            category="recovery",
            transport="http",
            mode="INTERVAL",
            target_frames=6,
            interval_s=0.04,
            sim=SimProfile(
                network_latency_ms=2.0,
                exposure_ms=5.0,
                processing_ms=5.0,
                disconnect_every_n_frames=3,
                disconnect_duration_ms=40.0,
            ),
            warmup_runs=0,
            measured_runs=1,
            recovery_attempt_delays_s=(0.0, 0.06, 0.12),
            memory_sample_every=3,
        )
        self.sim.configure(spec.sim.as_dict())
        py_out = execute_workload(spec, endpoint=self.sim.endpoint, descriptor_url=self.sim.descriptor_url)

        with tempfile.TemporaryDirectory() as tmp:
            jv_out, sim_stats = run_java_worker_once(
                spec,
                self.sim,
                tmp_dir=Path(tmp),
                build_dir=self.build_dir,
                in_jvm_warmup_frames=10,
            )

        self.assertEqual(py_out["final_state"], "COMPLETED")
        self.assertEqual(jv_out["final_state"], "COMPLETED")
        self.assertEqual(jv_out["outcomes"]["acknowledged"], 6)
        self.assertGreaterEqual(jv_out["recovery"]["successful"], 1)
        self.assertGreater(jv_out["timing_breakdown_s"]["camera_processing_s"], 0.0)
        self.assertGreater(jv_out["timing_breakdown_s"]["network_comm_s"], 0.0)
        self.assertGreater(jv_out["timing_breakdown_s"]["intentional_wait_s"], 0.0)
        self.assertGreater(jv_out["reticle_process"]["peak_rss_mib"], 0.0)
        self.assertIsNotNone(sim_stats)
        assert sim_stats is not None
        self.assertEqual(sim_stats["shots"], 6)

    def test_java_in_process_rpc_count_parity_and_cancellation(self) -> None:
        spec_inproc = WorkloadSpec(
            workload_id="TEST-java-inproc",
            title="Mini Java in-process",
            category="endurance",
            transport="in_process",
            mode="IMMEDIATE",
            target_frames=20,
            sim=SimProfile(),
            warmup_runs=0,
            measured_runs=1,
            memory_sample_every=10,
        )
        py_out = execute_workload(spec_inproc, endpoint="", descriptor_url="")
        with tempfile.TemporaryDirectory() as tmp:
            jv_out, _ = run_java_worker_once(
                spec_inproc,
                self.sim,
                tmp_dir=Path(tmp),
                build_dir=self.build_dir,
                in_jvm_warmup_frames=20,
            )
        self.assertEqual(jv_out["final_state"], "COMPLETED")
        self.assertEqual(jv_out["outcomes"]["acknowledged"], 20)
        self.assertEqual(jv_out["total_api_requests"], py_out["total_api_requests"])
        self.assertEqual(jv_out["timing_breakdown_s"]["camera_processing_s"], 0.0)
        self.assertEqual(jv_out["timing_breakdown_s"]["intentional_wait_s"], 0.0)

        spec_cancel = WorkloadSpec(
            workload_id="TEST-java-cancel-exp",
            title="Mini Java cancel during 40403 exposure",
            category="cancellation",
            transport="http",
            mode="INTERVAL",
            target_frames=5,
            interval_s=5.0,
            sim=SimProfile(
                network_latency_ms=2.0,
                exposure_ms=150.0,
                processing_ms=20.0,
                use_long_exposure_40403=True,
                shutter_speed='1"',
            ),
            warmup_runs=0,
            measured_runs=1,
            cancel_mode="during_exposure",
            cancel_delay_ms=40.0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            jv_cancel, _ = run_java_worker_once(
                spec_cancel,
                self.sim,
                tmp_dir=Path(tmp),
                build_dir=self.build_dir,
                in_jvm_warmup_frames=5,
            )
        self.assertEqual(jv_cancel["final_state"], "TERMINATED")
        self.assertIsNotNone(jv_cancel["cancellation"]["cancel_latency_ms"])
        self.assertLess(jv_cancel["cancellation"]["cancel_latency_ms"], 1000.0)


if __name__ == "__main__":
    unittest.main()
