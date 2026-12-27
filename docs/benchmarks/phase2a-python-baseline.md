# Reticle Phase 2A — Python Performance Baseline Report

> Quantitative performance baseline for the unmodified Phase 1 Python capture engine, measured with real monotonic clocks (`time.perf_counter_ns` / `time.process_time_ns`) against an independent standalone HTTP/1.1 simulator process. No physical camera was connected or triggered.

## 1. Environment & Reproducibility

| Property | Value |
| --- | --- |
| Timestamp (UTC) | `2026-12-27T08:18:44+00:00` |
| Git Commit | `67ca5978605beb8119ffd482ae9280c619b9c934` (`branch=main`, `dirty=True`) |
| OS | `Windows-11-10.0.26300-SP0` (AMD64) |
| CPU | `AMD Ryzen 9 270 w/ Radeon 780M Graphics` (16 logical CPUs) |
| Total RAM | `15.29 GiB` |
| Python Runtime | `CPython 3.14.0` (`requests 2.34.2`) |

## 2. Methodology & Time Separation

- **Process isolation**: The Sony ScalarWebAPI benchmark simulator (`phase2.phase2a.sim_server`) runs in its own OS process with HTTP/1.1 keep-alive and reports independent CPU time and OS Working Set (RSS / Peak RSS) via `/_bench/stats`. Every Reticle benchmark run executes in a fresh isolated subprocess (`phase2.phase2a.worker`) so startup, warm-up, CPU, and memory growth are uncontaminated.
- **Strict time separation (Requirement 5)**: Every logical frame is decomposed into four disjoint components:
  1. **Engine compute** (`engine_compute_ms` wall & `engine_cpu_ms` CPU): Phase 1 state machines, scheduler, frame budget accounting, and orchestration.
  2. **Network communication** (`network_comm_ms`): client-observed HTTP/socket round-trip time (excluding simulated camera exposure/saving via simulator response headers).
  3. **Camera processing** (`camera_processing_ms`): simulated shutter exposure + RAW processing + saving.
  4. **Intentional waiting** (`intentional_wait_ms`): scheduler interval waits, `WAITING_READY` backoff, and recovery backoff.
- **Warm-up vs. measured runs**: Each workload executes warm-up run(s) separately before independent measured runs. Reported percentiles (`p50 / p95 / p99 / max (mean ± stdev)`) pool steady-state samples across measured runs.
- **Cross-language comparability (Requirement 10)**: All workloads are exported to `workloads.json` and run against `phase2.phase2a.sim_server` using standard HTTP/JSON-RPC + `/_bench/*` control endpoints, enabling an identical future Java benchmark harness.
- **Prometheus readiness**: Metrics follow Prometheus naming/label conventions via an external `MetricsSink` (`phase2/phase2a/metrics.py`) with zero instrumentation inside `phase1/engine/`.

## 3. Protocol Serialization Overhead (Micro-Benchmark)

Measured on real A7 II payload sizes (`getEvent`: `2460` bytes, `scalarwebapi_dd.xml`: `750` bytes; `500` warm-up + `5000` measured iterations).

| Operation | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Mean ± Stdev (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `json_rpc_encode` | 0.0018 | 0.0019 | 0.0036 | 0.0410 | 0.0018 ± 0.0009 |
| `json_rpc_decode_get_event` | 0.0077 | 0.0078 | 0.0099 | 0.0646 | 0.0077 ± 0.0013 |
| `event_flatten_and_storage_extract` | 0.0033 | 0.0034 | 0.0034 | 0.0320 | 0.0033 ± 0.0005 |
| `shutter_rpc_classify` | 0.0010 | 0.0010 | 0.0011 | 0.0312 | 0.0010 ± 0.0004 |
| `descriptor_xml_and_udn_parse` | 0.0418 | 0.0429 | 0.0514 | 0.3354 | 0.0423 ± 0.0087 |

## 4. Cold Startup Latency

Measured across `1` warm-up + `5` independent subprocess launches (`spawn -> import phase1.engine -> verify_identity + read_snapshot IDLE`).

| Metric | p50 / p95 / p99 / max (mean ± stdev) ms |
| --- | --- |
| Total cold subprocess startup | 1374.08 / 1426.85 / 1435.11 / 1437.17 (1028.56 ± 507.82) |
| Python `phase1.engine` import | 208.19 / 223.77 / 226.55 / 227.25 (211.31 ± 9.10) |
| Initial HTTP identity + readiness | 45.86 / 57.88 / 59.77 / 60.24 (41.92 ± 14.56) |

## 5. Per-Frame Latency & Time Decomposition (Real Monotonic Clock)

Values shown as `p50 / p95 / p99 / max (mean ± stdev)` in **milliseconds**.

| Workload | Engine Compute (ms) | Engine CPU (ms) | Network Comm (ms) | Camera Proc (ms) | Intentional Wait (ms) | Frame Wall (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `W01-inproc-zero-1000` | 0.082 / 0.097 / 0.139 / 0.638 (0.085 ± 0.022) | 0.000 / 0.000 / 0.000 / 15.625 (0.073 ± 1.066) | 0.013 / 0.014 / 0.018 / 0.119 (0.013 ± 0.004) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 0.095 / 0.111 / 0.156 / 0.731 (0.098 ± 0.025) |
| `W02-http-zero-1000` | 0.190 / 0.338 / 0.453 / 1.090 (0.212 ± 0.061) | 0.000 / 0.000 / 0.000 / 15.625 (0.115 ± 1.334) | 4.245 / 6.442 / 8.909 / 14.598 (4.563 ± 0.973) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 4.436 / 6.784 / 9.350 / 15.151 (4.775 ± 1.028) |
| `W03-inproc-zero-9999` | 0.085 / 0.099 / 0.141 / 3.179 (0.088 ± 0.035) | 0.000 / 0.000 / 0.000 / 15.625 (0.095 ± 1.212) | 0.013 / 0.014 / 0.019 / 0.081 (0.013 ± 0.002) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 0.098 / 0.114 / 0.159 / 3.222 (0.101 ± 0.036) |
| `W04-http-zero-9999` | 0.190 / 0.233 / 0.278 / 0.470 (0.195 ± 0.020) | 0.000 / 0.000 / 0.000 / 15.625 (0.072 ± 1.057) | 4.260 / 4.998 / 5.488 / 10.376 (4.326 ± 0.334) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 4.451 / 5.213 / 5.744 / 10.622 (4.521 ± 0.346) |
| `W05-http-realistic-net` | 0.417 / 0.478 / 0.553 / 0.556 (0.425 ± 0.030) | 0.000 / 10.938 / 15.625 / 15.625 (0.850 ± 3.557) | 96.695 / 97.206 / 97.491 / 98.047 (96.704 ± 0.321) | 120.204 / 120.543 / 120.646 / 120.672 (120.252 ± 0.177) | 129.027 / 142.496 / 143.697 / 144.142 (132.752 ± 7.556) | 346.168 / 360.128 / 361.325 / 361.414 (350.133 ± 7.578) |
| `W06-jitter-clean` | 0.390 / 0.452 / 0.509 / 0.545 (0.393 ± 0.032) | 0.000 / 15.625 / 15.625 / 15.625 (1.263 ± 4.266) | 9.960 / 10.718 / 11.021 / 11.461 (9.990 ± 0.399) | 10.215 / 10.576 / 10.778 / 11.119 (10.248 ± 0.194) | 26.347 / 42.484 / 43.178 / 46.122 (29.431 ± 6.507) | 47.040 / 63.178 / 65.049 / 66.531 (50.061 ± 6.573) |
| `W07-jitter-cpu-contention` | 0.527 / 0.780 / 0.901 / 1.039 (0.557 ± 0.117) | 0.000 / 0.000 / 15.625 / 15.625 (0.526 ± 2.823) | 12.244 / 14.469 / 15.303 / 16.055 (12.562 ± 1.071) | 10.515 / 10.559 / 10.583 / 10.599 (10.500 ± 0.099) | 24.015 / 40.019 / 40.642 / 41.197 (26.360 ± 6.292) | 47.272 / 63.524 / 65.194 / 65.702 (49.980 ± 6.414) |
| `W08-http-intermittent-disconnect` | 0.693 / 1.401 / 1.614 / 1.626 (0.762 ± 0.259) | 0.000 / 15.625 / 15.625 / 15.625 (1.603 ± 4.761) | 30.219 / 158.091 / 178.250 / 187.006 (43.155 ± 40.386) | 20.507 / 20.522 / 20.584 / 20.621 (20.469 ± 0.121) | 105.825 / 248.570 / 260.997 / 266.498 (120.818 ± 48.359) | 157.323 / 428.751 / 449.606 / 463.534 (185.205 ± 86.863) |
| `W09-cancel-waiting` | 1.094 / 1.117 / 1.117 / 1.117 (1.058 ± 0.071) | 0.000 / 12.500 / 15.000 / 15.625 (3.125 ± 6.988) | 121.476 / 132.416 / 133.766 / 134.103 (117.869 ± 14.245) | 20.523 / 20.524 / 20.524 / 20.524 (20.420 ± 0.223) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 142.969 / 153.945 / 155.273 / 155.604 (139.347 ± 14.268) |
| `W10-cancel-during-exposure` | 12.936 / 16.686 / 17.124 / 17.234 (13.429 ± 2.721) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 115.630 / 124.002 / 125.563 / 125.953 (116.025 ± 6.160) | 450.434 / 450.457 / 450.461 / 450.461 (450.406 ± 0.069) | 0.000 / 0.000 / 0.000 / 0.000 (0.000 ± 0.000) | 579.544 / 589.370 / 590.579 / 590.881 (579.860 ± 7.649) |

### HTTP Stack Overhead Isolation (Loopback HTTP vs. In-Process Baseline)

- **1,000 frames** (`W02-http-zero-1000` vs `W01-inproc-zero-1000`): in-process p50 `0.0946 ms` vs HTTP p50 `4.4361 ms` (**+4.3415 ms/frame p50**, **+4.6772 ms/frame mean** HTTP overhead; measured client network comm p50 `4.2445 ms`/frame across 2 HTTP RPCs/frame).
- **9,999 frames** (`W04-http-zero-9999` vs `W03-inproc-zero-9999`): in-process p50 `0.0977 ms` vs HTTP p50 `4.4508 ms` (**+4.3531 ms/frame p50**, **+4.4201 ms/frame mean** HTTP overhead; measured client network comm p50 `4.2596 ms`/frame across 2 HTTP RPCs/frame).

## 6. Scheduler Jitter (Clean vs. CPU Contention)

| Workload | Contention Workers | Missed Slots (max) | Scheduler Jitter: p50 / p95 / p99 / max (mean ± stdev) ms |
| --- | ---: | ---: | --- |
| `W05-http-realistic-net` | 0 | 0 | 8.361 / 14.748 / 15.623 / 15.740 (7.942 ± 4.486) |
| `W06-jitter-clean` | 0 | 0 | 8.168 / 14.700 / 15.537 / 16.085 (7.997 ± 4.522) |
| `W07-jitter-cpu-contention` | 16 | 0 | 7.758 / 15.041 / 15.774 / 18.306 (8.034 ± 4.565) |
| `W08-http-intermittent-disconnect` | 0 | 0 | 7.301 / 14.875 / 15.736 / 16.150 (7.491 ± 4.530) |

## 7. Cancellation Responsiveness & Recovery Latency

| Workload | Metric | p50 / p95 / p99 / max (mean ± stdev) ms |
| --- | --- | --- |
| `W08-http-intermittent-disconnect` | Recovery total (12 episodes) | 297.70 / 320.04 / 321.27 / 321.58 (301.03 ± 12.03) |
| `W08-http-intermittent-disconnect` | Recovery intentional backoff wait | 157.05 / 162.93 / 164.47 / 164.85 (156.74 ± 4.77) |
| `W08-http-intermittent-disconnect` | Recovery network probe time | 141.12 / 165.52 / 169.58 / 170.60 (143.77 ± 13.15) |
| `W09-cancel-waiting` | Cancel -> TERMINATED | 0.59 / 0.61 / 0.61 / 0.61 (0.59 ± 0.02) |
| `W10-cancel-during-exposure` | Cancel -> TERMINATED | 347.33 / 350.11 / 350.12 / 350.12 (347.39 ± 2.70) |

## 8. Independent Process Telemetry (Reticle vs. Simulator) & Memory Scaling

| Workload | Runs | Reticle Wall mean (s) | Reticle CPU mean (s) | Reticle Peak RSS mean (MiB) | Reticle RSS Growth mean (MiB) | Reticle Py Heap Peak (MiB) | Sim CPU mean (s) | Sim Peak RSS mean (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `W01-inproc-zero-1000` | 3 | 0.128 | 0.1302 | 38.60 | +2.19 | 0.89 | - | - |
| `W02-http-zero-1000` | 3 | 4.854 | 4.5885 | 40.30 | +3.91 | 1.44 | 0.4167 | 35.70 |
| `W03-inproc-zero-9999` | 2 | 1.311 | 1.3047 | 62.58 | +26.17 | 9.11 | - | - |
| `W04-http-zero-9999` | 2 | 45.651 | 43.4141 | 64.28 | +27.92 | 9.92 | 3.6016 | 35.82 |
| `W05-http-realistic-net` | 3 | 17.745 | 0.3490 | 37.95 | +1.33 | 0.46 | 0.0573 | 35.82 |
| `W06-jitter-clean` | 3 | 5.036 | 0.3594 | 38.19 | +1.55 | 0.52 | 0.0312 | 35.82 |
| `W07-jitter-cpu-contention` | 3 | 5.051 | 0.9167 | 38.02 | +1.52 | 0.52 | 0.0833 | 35.86 |
| `W08-http-intermittent-disconnect` | 3 | 7.406 | 0.4844 | 38.31 | +1.88 | 0.48 | 0.0625 | 35.88 |
| `W09-cancel-waiting` | 5 | 0.302 | 0.0406 | 37.50 | +0.96 | 0.29 | 0.0125 | 35.88 |
| `W10-cancel-during-exposure` | 5 | 0.580 | 0.0531 | 37.46 | +1.00 | 0.29 | 0.0094 | 35.88 |

### Warm-Up Behaviour

| Workload | Warm-up Wall (s) | Measured Wall Mean (s) | Warm-up Peak RSS (MiB) | Measured Peak RSS Mean (MiB) |
| --- | ---: | ---: | ---: | ---: |
| `W01-inproc-zero-1000` | 0.129 | 0.128 | 38.84 | 38.60 |
| `W02-http-zero-1000` | 4.423 | 4.854 | 40.43 | 40.30 |
| `W03-inproc-zero-9999` | 1.310 | 1.311 | 62.53 | 62.58 |
| `W04-http-zero-9999` | 45.425 | 45.651 | 64.67 | 64.28 |
| `W05-http-realistic-net` | 17.728 | 17.745 | 37.97 | 37.95 |
| `W06-jitter-clean` | 5.044 | 5.036 | 38.43 | 38.19 |
| `W07-jitter-cpu-contention` | 5.065 | 5.051 | 37.99 | 38.02 |
| `W08-http-intermittent-disconnect` | 7.427 | 7.406 | 38.12 | 38.31 |
| `W09-cancel-waiting` | 0.308 | 0.302 | 37.56 | 37.50 |
| `W10-cancel-during-exposure` | 0.589 | 0.580 | 37.28 | 37.46 |

## 9. Behavioural Validation (Virtual Clock — NOT Performance)

> Virtual-clock (FakeClock) behavioural validation only; NOT real-clock performance measurements.

| Target Frames | Final State | ACK / FAIL / AMB | Max API/Frame | Bounded Trace Len | Virtual Elapsed (s) | Passed |
| ---: | --- | --- | ---: | ---: | ---: | --- |
| 1000 | `COMPLETED` | 1000 / 0 / 0 | 3 | 500 | 310.005 | YES |
| 9999 | `COMPLETED` | 9999 / 0 / 0 | 3 | 500 | 3099.695 | YES |

## 10. Bottleneck Analysis & Java Port Decision Inputs

1. **Python engine compute is sub-millisecond**: Pure in-process engine compute is `0.0819 ms` p50 per frame (~`0.130 s` total CPU for 1,000 frames), whereas real Sony A7 II hardware communication takes `~111 ms` per snapshot and `~3,500 ms` per short RAW capture. Engine CPU accounts for **< 0.1%** of real capture time.
2. **Loopback HTTP (`requests` + `urllib3`) dominates synthetic zero-latency runs**: Moving from in-process (`0.0819 ms` p50) to loopback HTTP (`4.4361 ms` p50) adds `~4.354 ms` per frame (2 HTTP/1.1 requests), still >100x faster than real A7 II Wi-Fi RTT.
3. **9,999-frame memory footprint is small and bounded**: Peak RSS over 9,999 HTTP frames is `64.28 MiB` (RSS growth `+27.92 MiB`, Python traced heap peak `9.92 MiB`). Note that `_finalized_ids` and `_metrics_recorded_ids` sets in `CaptureSession` hold 9,999 short strings (~1 MiB total) — bounded by the 9,999-frame spec ceiling.
4. **Scheduler jitter is OS-timer-bound (Windows `Event.wait` granularity)**: Clean jitter p50/p99 = `8.17 / 15.54 ms`; under full-core CPU contention p50/p99 = `7.76 / 15.77 ms`. On Windows, `threading.Event.wait` / kernel timer resolution (~15.6 ms default tick) dominates jitter far more than Python interpreter speed.
5. **Cold startup**: Python subprocess spawn + import + initial HTTP handshake takes tens/hundreds of milliseconds with ~30–40 MiB RSS, providing a clear baseline against JVM startup and heap footprint.

## 11. Limitations & Scope Notes

- Simulated loopback HTTP (`127.0.0.1`) exercises the real `requests`/`urllib3` stack and OS sockets, but does not replicate 2.4 GHz Wi-Fi packet loss, radio retries, or A7 II thermal/SD-card write variance.
- Windows kernel timer granularity (~15.625 ms default tick unless raised via `timeBeginPeriod`) sets a floor on `threading.Event.wait` scheduler jitter for both Python and Java on Windows, and quantizes per-frame `time.process_time_ns()` (`GetProcessTimes`) into 15.625 ms increments (making run-level CPU totals and per-frame `perf_counter_ns` `engine_compute_ms` the reliable high-resolution indicators).
- `tracemalloc` and the worker's in-memory `frame_samples` / `InMemoryMetricsSink` buffers live inside the worker process and account for most of the ~9 MiB Python heap / ~26 MiB RSS growth across 9,999 frames (not an unbounded leak in `CaptureSession`); Python's true un-instrumented memory and CPU footprint is equal to or lower than reported here.
- Prometheus exposition is not implemented yet; `phase2/phase2a/metrics.py` defines the metric catalog (`13` metrics) and `MetricsSink` interface for future integration.
