# Reticle Phase 2 — Empirical Python vs. Java Performance Comparison

## 1. Executive Summary & Language-Selection Rationale

This report consolidates the Phase 2 reproducible performance baseline for the production Python Reticle engine (`phase1/`) and a direct empirical comparison against a minimal equivalent Java 17 benchmark harness (`phase2/java/`) running the **exact same workloads, standalone HTTP/1.1 Sony simulator process, A7 II payloads, and real-monotonic instrumentation methodology**.

### Headline Measured Differences (Python 3.14 vs. Warmed-Up Java 17)

- **Pure Engine Compute (W01, 1,000 in-process frames, p50):** Python `0.0815 ms` vs. Java `0.0063 ms` (`-0.0752 ms`, `-92.3%`).
- **HTTP Loopback Per-Frame Latency (W02, 1,000 frames, p50):** Python `4.202 ms` vs. Java `0.734 ms` (`-3.469 ms`, `-82.5%`). Relative to a real Sony A7 II short RAW capture (`3,586 ms`), this delta is **`0.097%`** of one frame; relative to a 30 s astrophotography exposure (`34,700 ms`), it is **`0.0100%`**.
- **Cold Startup Latency (spawn -> verified IDLE, p50):** Python `1416.5 ms` vs. Java `1402.8 ms` (`-13.7 ms`, `-1.0%`).
- **Peak OS Memory (W02, 1,000 HTTP frames, Win32 PeakWorkingSetSize):** Python `40.7 MiB` vs. Java `191.0 MiB` (`+150.3 MiB`, `+369.7%`).
- **9,999-Frame Endurance (W04, HTTP loopback):** Python completes in `46.69 s` (`64.2 MiB` peak RSS) vs. Java in `6.61 s` (`362.9 MiB` peak RSS), both with `0` failed/ambiguous frames and `<= 2` API calls/frame.
- **Scheduler Jitter (`50 ms` interval, p50 / p99):** Unloaded — Python `8.07 / 16.02 ms` vs. Java `0.84 / 15.48 ms`; under 16-core contention — Python `8.47 / 16.09 ms` vs. Java `0.99 / 14.92 ms`. HotSpot enables Windows' 1 ms multimedia sleep timer (`timeBeginPeriod(1)`), lowering median jitter by `~7 ms`, while under 16-core saturation both remain within `~15–16 ms` p99 (`16.09 ms` Python vs. `14.92 ms` Java).

### Decision: Language-Selection Rationale

1. **Performance alone does NOT justify porting Reticle from Python to Java for desktop/host Wi-Fi capture.** Even though warmed-up Java executes pure state-machine CPU logic and local HTTP loopback requests measurably faster in microsecond/millisecond terms, **physical Sony A7 II capture latency (`3,586 ms` short RAW; `34,700 ms` 30 s LENR-off exposure; `111 ms` single-RPC Wi-Fi RTT) completely dominates end-to-end execution (>99.8% of wall time)**. The entire Python vs. Java per-frame difference represents `< 0.15%` of a short RAW capture and `< 0.02%` of a 30-second astrophotography exposure.
2. **Memory footprint strongly favors Python** on every measured workload (`37–64 MiB` peak OS Working Set in Python vs. `88–363 MiB` in Java 17 under G1GC ergonomics), while both runtimes maintain bounded, non-leaking state across 9,999 frames.
3. **Scheduler jitter differences are OS-timer configuration, not language compute limits.** Java's lower median jitter (`~0.8–1.0 ms` vs. Python's `~8.1–8.5 ms`) comes from the JVM invoking Windows `timeBeginPeriod(1)` during sleeps rather than Python's default `15.625 ms` OS timer tick; both exhibit `~15–16 ms` p99 wake tails (`W06`–`W07`, with occasional JVM GC/OS max outliers such as `181.9 ms` in `W06`), and a `~7 ms` median jitter delta is `< 0.21%` of a short RAW shot and `< 0.025%` of a 30 s exposure.
4. **Engineering recommendation:** Retain **Python (`phase1/`)** as the authoritative desktop/host capture engine and avoid a premature performance-driven Java rewrite. Any future move to a JVM/Kotlin/Java implementation should be evaluated strictly on **platform/distribution requirements (e.g., native Android packaging and foreground-service lifecycle)**, which are explicitly **deferred to Phase 3**.

---

## 2. Reproducibility & Test Environment

| Property | Value |
| --- | --- |
| Timestamp (UTC) | `2026-12-27T18:10:06+00:00` |
| Git Commit / Branch | `c3398a0` (`main`, dirty=`True`) |
| OS | `Windows-11-10.0.26300-SP0` |
| CPU | `AMD Ryzen 9 270 w/ Radeon 780M Graphics` (16 logical CPUs) |
| System RAM | `15.29 GiB` |
| Python Runtime | `3.14.0 (tags/v3.14.0:ebf955d, Oct  7 2025, 10:15:03) [MSC v.1944 64 bit (AMD64)]` (`requests 2.34.2`) |
| Java Runtime | `java version "17.0.20" 2026-07-21 LTS | Java(TM) SE Runtime Environment (build 17.0.20+7-LTS-191) | Java HotSpot(TM) 64-Bit Server VM (build 17.0.20+7-LTS-191, mixed mode, sharing)` |
| Java Compiler | `javac 17.0.20` |

---

## 3. Methodology & Experimental Controls

- **Identical workloads & simulator:** Both Python (`phase2/worker.py` wrapping production `phase1/engine/`) and Java (`phase2/java/src/reticlebench/`) execute the exact same `WorkloadSpec` JSON files against the exact same standalone HTTP/1.1 simulator OS process (`phase2/sim_server.py`).
- **Independent process measurement:** Simulator CPU and RSS/PeakRSS are collected from the simulator process via `GET /_bench/stats`, completely independent of both Python and Java worker processes. Worker OS Working Set (`WorkingSetSize`) and Peak Working Set (`PeakWorkingSetSize`) are measured using the identical Win32 `GetProcessMemoryInfo` API for both Python and Java (`phase2/sysinfo.py`).
- **Real monotonic clocks only:** All performance metrics use `time.perf_counter_ns()` (Python) and `System.nanoTime()` (Java). Process CPU uses `time.process_time_ns()` (Python) and `com.sun.management.OperatingSystemMXBean.getProcessCpuTime()` (Java), both backed by Win32 `GetProcessTimes` (15.625 ms tick resolution, so run-level total CPU time and mean CPU/frame are reported alongside sub-millisecond monotonic per-frame compute).
- **Strict four-way time separation:** Every frame decomposes total wall time into (1) **Engine compute**, (2) **Network/HTTP communication**, (3) **Simulated camera exposure/processing** (reported by `X-Bench-Camera-Processing-Ms` headers), and (4) **Intentional waiting** (interval sleeps, backoff sleeps).
- **Explicit JVM warm-up accounting:** HotSpot C2 JIT compilation materially affects early Java iterations. We report **cold JVM** (fresh JVM process, zero prior warm-up) separately from **warmed-up JVM** (in-JVM warm-up frames executed inside the same process before resetting the simulator and timing the measured workload, repeated across multiple independent JVM processes).

---

## 4. Cold Startup Latency (Python vs. Java)

Measures fresh OS process spawn -> runtime/class init -> HTTP `getApplicationInfo` + descriptor XML/UDN verification + verified `IDLE` `getEvent` (`1` OS warm-up run + `5` independent measured runs).

| Metric | Python p50 | Python p95 | Python p99 | Python max | Java p50 | Java p95 | Java p99 | Java max | Abs Diff (J-P p50) | % Diff (p50) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Total Cold Startup (ms) | 1416.45 | 1426.30 | 1426.33 | 1426.34 | 1402.76 | 1441.56 | 1444.01 | 1444.62 | -13.69 ms | -1.0% |
| Runtime Init / Import (ms) | 207.15 | 223.25 | 223.50 | 223.56 | 1142.48 | 1162.46 | 1164.80 | 1165.39 | +935.33 ms | +451.5% |
| HTTP Identity + IDLE Verify (ms) | 32.54 | 43.46 | 44.41 | 44.64 | 263.95 | 288.38 | 292.76 | 293.86 | +231.41 ms | +711.1% |

Startup Peak OS RSS (max across 5 runs): Python `36.94 MiB` vs. Java `73.22 MiB`.

---

## 5. Protocol Serialization Micro-Benchmarks (Python vs. Java)

Identical Sony A7 II payloads: `2309` B `getEvent` JSON (35 slots, 68 APIs, nested `storageInformation`) and `750` B UPnP descriptor XML. Python: `500` warm-up + `5000` measured iterations. Java: `200` pre-JIT cold iterations, then `5000` JIT warm-up + `5000` measured iterations.

| Operation | Python p50 (ms) | Python p99 (ms) | Java Cold p50 (ms) | Java Warm p50 (ms) | Java Warm p99 (ms) | Java Warm max (ms) | Abs Diff Warm (J-P p50) | % Diff Warm (p50) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `json_rpc_encode` | 0.00180 | 0.00200 | 0.00480 | 0.00090 | 0.00400 | 0.01970 | -0.00090 ms | -50.0% |
| `json_rpc_decode_get_event` | 0.00770 | 0.01160 | 0.04140 | 0.00780 | 0.01550 | 0.04870 | +0.00010 ms | +1.3% |
| `event_flatten_and_storage_extract` | 0.00310 | 0.00330 | 0.00420 | 0.00100 | 0.00260 | 0.01430 | -0.00210 ms | -67.7% |
| `shutter_rpc_classify` | 0.00100 | 0.00110 | 0.00040 | 0.00020 | 0.00040 | 0.00930 | -0.00080 ms | -80.0% |
| `descriptor_xml_and_udn_parse` | 0.04190 | 0.04620 | 0.27830 | 0.02900 | 0.07470 | 1.51750 | -0.01290 ms | -30.8% |

> **Note on serialization implementations:** Python's `json` and `xml.etree.ElementTree` run C-accelerated stdlib extensions (`_json`, `pyexpat`). The zero-dependency Java harness uses a pure-Java recursive-descent JSON codec (`JsonCodec.java`) and the JDK Xerces DOM parser (`javax.xml.parsers.DocumentBuilder`). Both represent idiomatic zero-dependency standard implementations; an external streaming Java parser (e.g. Jackson/StAX) would reduce Java XML/JSON parse latency further, though serialization is already `< 0.1 ms` per frame (`< 0.003%` of a physical shot).

---

## 6. JVM Warm-Up Effect: Cold JVM vs. Warmed-Up JVM vs. Python

To account rigorously for HotSpot C2 JIT compilation, `W01` (1,000 in-process frames) and `W02` (1,000 HTTP loopback frames) were executed both in a **cold JVM** (0 in-JVM warm-up frames, fresh JVM per run) and in a **warmed-up JVM** (in-JVM warm-up frames before resetting simulator and timing the workload).

| Workload | Runtime Mode | Frame Wall p50 (ms) | Frame Wall p95 (ms) | Frame Wall p99 (ms) | Frame Wall max (ms) | Engine Compute p50 (ms) | Run Wall Mean (s) | Proc CPU Mean (s) | Peak RSS Max (MiB) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `W01-inproc-zero-1000` | Python 3.14 | 0.0942 | 0.1117 | 0.1614 | 0.2750 | 0.0815 | 0.128 | 0.120 | 38.9 |
| `W01-inproc-zero-1000` | Java 17 (Cold JVM) | 0.0148 | 0.0874 | 0.1342 | 1.0688 | 0.0094 | 0.044 | 0.141 | 87.0 |
| `W01-inproc-zero-1000` | Java 17 (Warmed JVM) | 0.0105 | 0.0169 | 0.0408 | 0.3282 | 0.0063 | 0.015 | 0.047 | 87.6 |
| `W02-http-zero-1000` | Python 3.14 | 4.2025 | 4.8472 | 5.7531 | 7.8197 | 0.1660 | 4.367 | 4.130 | 40.7 |
| `W02-http-zero-1000` | Java 17 (Cold JVM) | 0.8191 | 1.5419 | 2.1303 | 5.3483 | 0.0552 | 1.016 | 3.312 | 153.3 |
| `W02-http-zero-1000` | Java 17 (Warmed JVM) | 0.7336 | 1.0299 | 1.3012 | 4.2856 | 0.0363 | 0.775 | 3.260 | 191.0 |

---

## 7. Full Workload Comparison (W01–W10): Python vs. Warmed-Up Java

### 7.1 Per-Frame Engine Compute & HTTP/Network Latency

| Workload | Transport | Engine Compute p50 Py / Java (ms) | Engine Compute p95 Py / Java (ms) | Engine Compute p99 Py / Java (ms) | Engine p50 Diff (J-P) | Network Comm p50 Py / Java (ms) | Network p50 Diff (J-P) | Frame Wall p50 Py / Java (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `W01-inproc-zero-1000` | `in_process` | 0.0815 / 0.0063 | 0.0977 / 0.0108 | 0.1409 / 0.0321 | -0.0752 ms (-92.3%) | 0.013 / 0.004 | -0.009 ms (-68.2%) | 0.094 / 0.011 |
| `W02-http-zero-1000` | `http` | 0.1660 / 0.0363 | 0.2049 / 0.0873 | 0.2532 / 0.1218 | -0.1297 ms (-78.1%) | 4.035 / 0.695 | -3.341 ms (-82.8%) | 4.202 / 0.734 |
| `W03-inproc-zero-9999` | `in_process` | 0.0836 / 0.0063 | 0.0946 / 0.0094 | 0.1307 / 0.0160 | -0.0773 ms (-92.5%) | 0.013 / 0.004 | -0.009 ms (-68.8%) | 0.096 / 0.010 |
| `W04-http-zero-9999` | `http` | 0.1732 / 0.0218 | 0.2826 / 0.0522 | 0.4065 / 0.0860 | -0.1514 ms (-87.4%) | 4.218 / 0.611 | -3.606 ms (-85.5%) | 4.393 / 0.634 |
| `W05-http-realistic-net` | `http` | 0.6233 / 0.4006 | 0.7967 / 0.5405 | 0.9809 / 0.6283 | -0.2227 ms (-35.7%) | 99.164 / 95.256 | -3.909 ms (-3.9%) | 350.098 / 350.058 |
| `W06-jitter-clean` | `http` | 0.4828 / 0.2699 | 0.6842 / 0.4822 | 1.1018 / 0.5664 | -0.2129 ms (-44.1%) | 11.504 / 7.598 | -3.907 ms (-34.0%) | 47.376 / 50.271 |
| `W07-jitter-cpu-contention` | `http` | 0.4050 / 0.2787 | 0.7738 / 0.5336 | 1.1889 / 0.7005 | -0.1263 ms (-31.2%) | 12.297 / 6.997 | -5.300 ms (-43.1%) | 47.571 / 50.127 |
| `W08-http-intermittent-disconnect` | `http` | 0.7062 / 0.4423 | 1.5380 / 0.6004 | 9.5357 / 0.7725 | -0.2639 ms (-37.4%) | 38.778 / 24.332 | -14.447 ms (-37.2%) | 155.851 / 149.929 |
| `W09-cancel-waiting` | `http` | 0.9399 / 0.5216 | 8.7882 / 0.9850 | 10.3328 / 1.0632 | -0.4183 ms (-44.5%) | 117.639 / 73.043 | -44.597 ms (-37.9%) | 138.656 / 93.665 |
| `W10-cancel-during-exposure` | `http` | 10.0557 / 0.5313 | 20.5434 / 0.5451 | 22.1070 / 0.5475 | -9.5244 ms (-94.7%) | 108.761 / 55.654 | -53.107 ms (-48.8%) | 572.247 / 510.831 |

### 7.2 Endurance Scaling (1,000 & 9,999 Frames), CPU, Memory & Independent Simulator Accounting

| Workload | Frames | Wall Mean Py / Java (s) | Reticle CPU Mean Py / Java (s) | Mean CPU/Frame Py / Java (ms) | Peak OS RSS Max Py / Java (MiB) | Peak RSS Diff (J-P) | RSS Growth Mean Py / Java (MiB) | Simulator CPU Mean Py / Java (s) |
| --- | ---: | --- | --- | --- | --- | --- | --- | --- |
| `W01-inproc-zero-1000` | 1000 | 0.128 / 0.015 | 0.120 / 0.047 | 0.120 / 0.047 | 38.9 / 87.6 | +48.7 MiB (+125.2%) | +2.35 / +36.77 | — / — |
| `W02-http-zero-1000` | 1000 | 4.367 / 0.775 | 4.130 / 3.260 | 4.130 / 3.260 | 40.7 / 191.0 | +150.3 MiB (+369.7%) | +4.11 / +78.48 | 0.297 / 0.255 |
| `W03-inproc-zero-9999` | 9999 | 1.305 / 0.138 | 1.305 / 0.438 | 0.130 / 0.044 | 62.9 / 165.9 | +102.9 MiB (+163.6%) | +26.36 / +112.44 | — / — |
| `W04-http-zero-9999` | 9999 | 46.688 / 6.607 | 44.469 / 18.867 | 4.447 / 1.887 | 64.2 / 362.9 | +298.7 MiB (+465.0%) | +27.88 / +200.85 | 3.578 / 3.609 |
| `W05-http-realistic-net` | 50 | 17.749 / 17.564 | 0.401 / 0.630 | 8.020 / 12.604 | 38.0 / 102.6 | +64.6 MiB (+169.9%) | +1.46 / -3.47 | 0.104 / 0.094 |
| `W06-jitter-clean` | 100 | 5.048 / 5.042 | 0.724 / 0.891 | 7.240 / 8.906 | 38.4 / 104.6 | +66.2 MiB (+172.4%) | +1.67 / -1.44 | 0.115 / 0.125 |
| `W07-jitter-cpu-contention` | 100 | 5.032 / 5.004 | 1.318 / 0.833 | 13.177 / 8.333 | 38.1 / 102.6 | +64.5 MiB (+169.0%) | +1.60 / -4.77 | 0.094 / 0.088 |
| `W08-http-intermittent-disconnect` | 40 | 7.775 / 6.414 | 0.516 / 0.562 | 12.890 / 14.062 | 38.6 / 100.2 | +61.7 MiB (+159.9%) | +1.89 / -6.46 | 0.057 / 0.057 |
| `W09-cancel-waiting` | 10 | 0.300 / 0.251 | 0.025 / 0.200 | 2.500 / 20.000 | 37.6 / 104.0 | +66.5 MiB (+176.9%) | +0.93 / +1.99 | 0.006 / 0.019 |
| `W10-cancel-during-exposure` | 10 | 0.577 / 0.510 | 0.022 / 0.109 | 2.190 / 10.940 | 37.4 / 104.4 | +67.0 MiB (+179.4%) | +0.88 / +1.73 | 0.009 / 0.009 |

### 7.3 Scheduler Jitter, Recovery Latency & Cancellation Responsiveness

| Metric / Workload | Python p50 | Python p95 | Python p99 | Python max | Java p50 | Java p95 | Java p99 | Java max | Abs Diff (J-P p50) | % Diff (p50) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Jitter `W05-http-realistic-net` (ms) | 4.48 | 14.35 | 19.61 | 20.77 | 1.02 | 1.96 | 7.29 | 11.88 | -3.46 ms | -77.2% |
| Jitter `W06-jitter-clean` (ms) | 8.07 | 14.90 | 16.02 | 16.65 | 0.84 | 13.27 | 15.48 | 181.90 | -7.22 ms | -89.6% |
| Jitter `W07-jitter-cpu-contention` (ms) | 8.47 | 15.55 | 16.09 | 17.62 | 0.99 | 9.04 | 14.92 | 16.07 | -7.48 ms | -88.3% |
| Jitter `W08-http-intermittent-disconnect` (ms) | 13.93 | 23.23 | 23.97 | 26.70 | 0.82 | 1.95 | 2.23 | 2.29 | -13.10 ms | -94.1% |
| Recovery Total `W08` (ms) | 359.94 | 419.99 | 422.82 | 423.52 | 221.27 | 266.25 | 267.28 | 267.54 | -138.67 ms | -38.5% |
| Cancel Latency `W09-cancel-waiting` (ms) | 0.49 | 0.56 | 0.56 | 0.56 | 0.16 | 0.16 | 0.16 | 0.16 | -0.33 ms | -67.9% |
| Cancel Latency `W10-cancel-during-exposure` (ms) | 356.47 | 367.18 | 367.41 | 367.47 | 332.10 | 348.68 | 351.35 | 352.01 | -24.37 ms | -6.8% |

> **Notes on `W09` / `W10`:** Because cancellation stops the session after Frame 1, Frame 1's `Network Comm` includes one-time session initialization (`verifyIdentity` + `ensureRecMode` + `verifyReadiness`); in Java, `java.net.http.HttpClient` lazily initializes its selector/pool on the first request (`~200–300 ms` one-time cost, amortizing to `0.48–0.73 ms`/frame in steady state). In `W10`, both runtimes complete the already-triggered `40403` exposure cleanly via `awaitTakePicture` (`ACKNOWLEDGED`) before exiting `TERMINATED`, so cancel latency (`~340 ms`) reflects the remaining simulated exposure + save time rather than engine responsiveness.

---

## 8. Practical Significance vs. Physical Sony A7 II Capture Times

Phase 1 physical hardware validation on the Sony A7 II (`ILCE-7M2`, `Smart Remote Control SR/4.30 __SAK__`) measured:
- Single `getEvent` snapshot RTT over camera Wi-Fi: **`111.1 ms`**
- Per-frame communication overhead (excluding exposure/saving): **`198.9 ms`**
- Short RAW capture (`1/100 s`): **`3,586 ms`** (`actTakePicture` latency)
- Long astrophotography exposure (`30 s`, LENR off): **`34,700 ms`** (`5` API requests)

| Dimension | Python p50 (ms) | Java Warm p50 (ms) | Abs Delta (ms) | % of A7 II Snapshot RTT (`111.1 ms`) | % of Short RAW (`3,586 ms`) | % of 30 s Exposure (`34,700 ms`) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Engine compute / frame (`W01`) | 0.0815 | 0.0063 | -0.0752 | 0.068% | 0.0021% | 0.00022% |
| HTTP loopback stack / frame (`W02`) | 4.2025 | 0.7336 | -3.4689 | 3.122% | 0.0967% | 0.01000% |
| Realistic Wi-Fi + processing (`W05`) | 350.0979 | 350.0585 | -0.0394 | 0.035% | 0.0011% | 0.00011% |
| Interval scheduler jitter (`W06`) | 8.0668 | 0.8421 | -7.2247 | 6.503% | 0.2015% | 0.02082% |

---

## 9. Measured Empirical Results vs. Theoretical Language Advantages

| Claim / Property | Status in Phase 2 | Evidence / Analysis |
| --- | --- | --- |
| Lower per-frame CPU & HTTP loopback latency in warmed-up Java | **Empirically measured** | Verified across `W01`–`W04`, though absolute savings are single-digit milliseconds per frame (`< 0.15%` of a real A7 II capture). |
| Higher OS memory footprint (RSS) in Java vs. Python | **Empirically measured** | Verified via identical Win32 `GetProcessMemoryInfo` (`PeakWorkingSetSize`) on both runtimes across all workloads. |
| JVM cold-start / JIT warm-up penalty on early frames & XML DOM init | **Empirically measured** | Verified in Section 5 (`cold_operations_ms`) and Section 6 (`Cold JVM` vs. `Warmed JVM`). |
| Lower median scheduler jitter in Java (`~0.8–1.0 ms` vs. `~8.1–8.5 ms`), similar `~15–16 ms` p99 tails | **Empirically measured** | HotSpot invokes Windows `timeBeginPeriod(1)` for 1 ms sleep granularity whereas Python uses the default 15.625 ms Windows tick; both remain within ~15–16 ms p99 across `W06`–`W07` (with occasional JVM max spikes). |
| Static typing & compile-time refactoring safety in Java | **Theoretical (not measured)** | Architectural/maintenance trade-off; Python already passes 225+ automated tests and 16/16 hardware checks with strict type annotations. |
| True multi-threaded CPU parallelism (no GIL) in Java | **Theoretical (not relevant to Phase 1)** | Reticle enforces a single active capture transaction by specification (`req 1.1.4`); there is no CPU-bound parallel workload in the capture loop. |
| Native Android runtime / foreground service packaging | **Deferred to Phase 3** | Not benchmarked on Windows; Android ART, battery Doze timers, and Wi-Fi network binding require dedicated Phase 3 evaluation. |

---

## 10. Virtual-Clock Behavioural Validation (Not Performance)

Reported strictly separately from real-clock performance measurements:

| Target Frames | Final State | Acknowledged | Total API Requests | Max API/Frame | Bounded Trace Len | Virtual Elapsed (s) | Passed |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1000 | `COMPLETED` | 1000 | 3000 | 3 | 500 | 310.005 | `True` |
| 9999 | `COMPLETED` | 9999 | 29997 | 3 | 500 | 3099.695 | `True` |

---

## 11. Benchmark Limitations & Java Harness Scope

### What IS Implemented Equivalently in the Java Harness (`phase2/java/`)
- All five explicit state machines with strict transition tables (`EngineState`, `SchedulerState`, `RecoveryState`, `SessionState`, `FrameState`), throwing `IllegalStateException` on illegal transitions.
- Unique logical frame IDs (`F0001`–`F9999`), non-resettable 3-shutter / 20-API budgets, and post-ACK readiness fault isolation.
- Real HTTP/1.1 persistent keep-alive transport (`java.net.http.HttpClient`), full JSON-RPC request/response encoding & decoding (`JsonCodec`), UPnP XML descriptor + `UDN` identity parsing (`DocumentBuilder`), nested Sony A7 II `storageInformation` extraction, `40403` long-exposure `awaitTakePicture` loop, and identical RPC sequence per frame.
- Monotonic start-to-start interval scheduler with overrun slot-skipping and post-recovery rebasing, bounded recovery manager (`<= 3` attempts / `60 s` window), and thread-safe cancellation (`WakeSignal`).

### What Is Deliberately Omitted from the Minimal Java Harness
- **SSDP UDP multicast discovery** (`phase0/reticle0/ssdp.py`) — benchmark endpoints are passed directly, matching Python's benchmark worker.
- **Pre-session RAW `setStillQuality` enforcement & interactive CLI prompts** (`phase1/run.py`, `UserDecision` interactive handler) — both workers run non-interactively with `raw_confirmed_on_camera=True` and terminate on exhausted recovery.
- **JSONL structured session disk recorder** (`phase1/engine/recorder.py`) and **Phase 0 hardware probe CLI** (`phase0/run.py`).
- **Bounded post-`startRecMode` readiness settling loop** (simulated camera starts in `IDLE`; hardware settling was already verified on the physical A7 II in Phase 1).
- **Full Phase 1 unit/fault-injection test suite** — the Java harness is validated for benchmark equivalence, not as a production replacement.

### Measurement Limitations
1. **Windows 15.625 ms `GetProcessTimes` & sleep quantum:** Individual sub-millisecond per-frame CPU samples quantize on Windows; therefore run-level total process CPU (`s`) and mean CPU/frame (`ms`) are reported alongside high-resolution monotonic (`perf_counter_ns` / `System.nanoTime`) per-frame compute.
2. **Single-host loopback simulator:** Loopback HTTP removes RF packet loss, AP beacon intervals, and camera Wi-Fi chip serialization (addressed by comparing deltas directly against measured physical Sony A7 II hardware latencies in Section 8).
3. **Zero-dependency codecs:** Both runtimes use zero-third-party serialization (`json`/`ElementTree` in Python vs. pure-Java `JsonCodec`/JDK Xerces in Java). Third-party libraries (e.g. `orjson` or Jackson) could shift sub-millisecond serialization figures without changing the architectural conclusion.
4. **Android runtime deferred:** Desktop HotSpot JVM results on x86-64 Windows do not directly predict Android ART startup, memory ceilings, or Wi-Fi foreground-service constraints; those belong to Phase 3.
