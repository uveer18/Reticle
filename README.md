# Reticle

**Fault-tolerant Wi-Fi remote capture and intervalometer engine for the Sony A7 II (`ILCE-7M2`), built around an event-driven architecture of five explicit state machines.**

---

## Overview

Reticle automates unattended remote still photography—such as long-exposure astrophotography and interval time-lapses—over Sony's Wi-Fi Camera Remote API (`ScalarWebAPI`, API `2.1.4`, `Smart Remote Control SR/4.30`).

Unattended wireless camera sessions fail in subtle ways: Wi-Fi links drop mid-exposure, 30-second shots take longer than a single HTTP timeout, SD cards fill or disconnect, and naive retry loops either fire duplicate frames or drain the camera battery with constant polling. Reticle addresses these failure modes with an **event-driven architecture** grounded in camera state snapshots (`getEvent`) and explicit state-machine transitions—separating capture execution, monotonic scheduling, bounded recovery, session control, and per-frame accounting into five independent modules with hard resource limits and a single runtime dependency (`requests`).

---

## Key Capabilities

- **Reliable Wi-Fi camera communication:** Multi-interface SSDP discovery, UPnP descriptor parsing, single-attempt JSON-RPC transport (no hidden transport retries), and structured JSONL session logging.
- **Exposure-aware capture execution:** Handles both fast shutters and long exposures returning Sony status `40403` ("Still Capturing Not Finished") via an exposure-paced `awaitTakePicture` loop.
- **Interval and immediate capture modes:** Strict monotonic start-to-start interval cadence (skipping overrun slots without catch-up bursts) and bounded immediate triggering (queue limit of `5`).
- **Bounded retries and automatic recovery:** At most `3` automatic recovery attempts within a strict `60 s` wall-clock window (covering blocking network I/O), escalating to user suspension on exhausted or critical faults.
- **Non-duplicate shutter safety:** Enforces at most one active capture transaction at a time and never automatically retriggers an `AMBIGUOUS` exposure whose acknowledgement was lost.
- **Logical frame accounting:** Every requested shot receives a unique logical frame ID (`F0001`–`F9999`), a single terminal outcome (`ACKNOWLEDGED`, `FAILED`, or `AMBIGUOUS`), and non-resettable budgets (`3` shutter attempts, `20` API requests).
- **Camera identity verification and RAW validation:** Verifies the same physical camera across reconnects using UPnP `UDN`/`USN` device identifiers, enforces RAW configuration where exposed by firmware, and requires explicit on-camera RAW confirmation on cameras like the A7 II whose API omits `stillQuality`.

---

## Architecture

Reticle isolates all Sony wire-protocol knowledge inside `protocol/` and `engine/camera.py`. Above that boundary, five decoupled, event-driven state machines enforce explicit transition tables (raising `IllegalTransition` on any undeclared state change):

| Subsystem | Module | Statechart | Responsibility |
| --- | --- | --- | --- |
| **Capture Engine** | `engine/engine.py` | [01-Reticle-Capture-Engine.png](docs/architecture/01-Reticle-Capture-Engine.png) | `UNKNOWN` / `IDLE` / `CAPTURING` / `WAITING_READY`; single-transaction lock, `500 ms` readiness freshness refresh, exposure-aware `40403` `awaitTakePicture` loop, capped exponential post-capture readiness polling (`60 s` max). |
| **Capture Scheduler** | `engine/scheduler.py` | [02-Reticle-Scheduler.png](docs/architecture/02-Reticle-Scheduler.png) | `INACTIVE` / `WAITING_DEADLINE` / `WAITING_ENGINE` / `DISPATCH`; monotonic start-to-start interval timing, overrun slot-skipping without bursts, post-recovery rebasing, bounded immediate queue (`<= 5`). |
| **Recovery Manager** | `engine/recovery.py` | [03-Reticle-Recovery-Manager.png](docs/architecture/03-Reticle-Recovery-Manager.png) | `INACTIVE` / `RECOVERING` / `AWAITING_USER` / `TERMINATED`; `<= 3` attempts in `60 s`, cached-endpoint-first + SSDP rediscovery, `UDN` identity check, bounded post-`startRecMode` settling, user suspension on critical faults (such as missing SD media). |
| **Session Lifecycle** | `engine/session.py` | [04-Reticle-Session-Lifecycle.png](docs/architecture/04-Reticle-Session-Lifecycle.png) | `INITIALIZING` / `RUNNING` / `SUSPENDED` / `COMPLETED` / `TERMINATED`; orchestrates 1–9,999 frames, pre-session RAW checks, safe cancellation, and bounded summaries. |
| **Logical Frame** | `engine/frame.py` | [05-Reticle-Frame-Lifecycle.png](docs/architecture/05-Reticle-Frame-Lifecycle.png) | `PENDING` -> `ACKNOWLEDGED` / `FAILED` / `AMBIGUOUS`; preserves unique IDs and non-resettable budgets across retries; post-acknowledgement readiness faults never invalidate `ACKNOWLEDGED`. |

**How they interact:** `CaptureSession` drives an event loop that checks cancellation and camera readiness, asks `CaptureScheduler` when the next slot is due, allocates a `LogicalFrame`, and hands it to `CaptureEngine`. Upon capture acknowledgement, the frame finalizes immediately while the engine waits for `IDLE` + `actTakePicture` availability via `getEvent` snapshots. Any transport loss, contradictory camera status, or critical storage condition transitions the engine to `UNKNOWN` and delegates reconnection to `RecoveryManager`, after which the scheduler rebases its monotonic clock.

See [06-Reticle-Integrated-Sequence.png](docs/architecture/06-Reticle-Integrated-Sequence.png) for the end-to-end sequence, [requirements.md](docs/architecture/requirements.md) for the specification, and [implementation-notes.md](docs/validation/implementation-notes.md) for edge-case design decisions.

---

## Engineering Challenges

- **Ambiguous shutter outcomes (Resolved):** When Wi-Fi drops after `actTakePicture`, the camera may still expose the frame without returning an acknowledgement. Reticle classifies these frames as `AMBIGUOUS` and never automatically retriggers them, preventing duplicate captures.
- **Exposure-aware polling (Resolved):** Long exposures return Sony code `40403` while in progress; naive polling exhausts request budgets and battery. Reticle paces `awaitTakePicture` by exposure duration, finishing normal 30-second exposures (LENR off) in 4–5 API calls under a 20-call cap.
- **Scheduling under failures (Resolved):** Outages and long exposures can trigger catch-up bursts or reset retry counts. Reticle skips missed slots monotonically, rebases after recovery, and preserves logical frame counts and non-resettable retry budgets.
- **Atomicity across device boundaries (Unresolved):** Local state persistence and a remote shutter cannot be made atomic without camera-side transactions. Durable process-death recovery remains an open design problem deferred to Phase 3.

---

## Development Phases

Reticle was built and validated incrementally. The consolidated production code lives on `main`; each phase's full implementation, test suite, simulator, and tooling remain preserved on [`dev`](https://github.com/uveer18/Reticle/tree/dev):

| Phase | Scope | Status | Source on `dev` |
| --- | --- | --- | --- |
| **Phase 0** | Sony Camera Remote API investigation, live A7 II capability discovery, protocol layer, and offline HTTP simulator | Completed | [`dev/phase0`](https://github.com/uveer18/Reticle/tree/dev/phase0) |
| **Phase 1** | Five-state-machine capture engine, monotonic scheduling, bounded recovery, session management, and physical A7 II hardware validation | Completed | [`dev/phase1`](https://github.com/uveer18/Reticle/tree/dev/phase1) |
| **Phase 2** | Real-clock performance profiling, 1,000 & 9,999-frame endurance benchmarks, empirical Python vs. Java 17 comparison, and language decision | Completed | [`dev/phase2`](https://github.com/uveer18/Reticle/tree/dev/phase2) |
| **Phase 3** | Android platform integration, foreground-service lifecycle, and packaging evaluation | Planned | — |

---

## Validation and Performance

Physical hardware validation and offline simulation/benchmark results are strictly separated.

### Physical Sony A7 II Hardware Validation (16/16 Checks Verified)

Measured on a physical **Sony ILCE-7M2** (`Smart Remote Control SR/4.30`, API `2.1.4`, `UDN` `uuid:000000001000-1010-8000-9E50D15C5474`). Full evidence is documented in [implementation-notes.md](docs/validation/implementation-notes.md) and [capability-matrix.md](docs/validation/capability-matrix.md).

| Hardware Check | Measured Result |
| --- | --- |
| `getEvent` snapshot RTT over camera Wi-Fi | `111.1 ms` |
| Per-frame communication overhead (excluding exposure/saving) | `198.9 ms` (`< 1 s` target); one-time session init `683.8 ms` |
| Short RAW capture (`1/100 s`) | `3,586 ms` `actTakePicture` latency; `2` API requests; post-save `IDLE` + `actTakePicture` |
| Long exposure (`30 s`, LENR disabled) | `34.7 s` total; `4–5` normal-path API requests (`5` observed, meeting NFR 3 `<= 5`); `6` calls with LENR enabled (`67.8 s`) |
| Wi-Fi drop during `15 s` exposure | Frame finalized `AMBIGUOUS` (`1` shutter attempt, `0` duplicate `.ARW` files on SD card); auto-recovered with `UDN` match |
| SD card removed while idle | Nested `storageInformation` (`No Media`) suspended session with `0` shutter calls; resumed cleanly after reinsertion |
| Interval overrun (`3 s` interval, `5 s` exposure) | `3/3` frames captured, `7` missed slots skipped, `0` catch-up bursts |
| Post-`startRecMode` settling & manual camera menu | Bounded settling handled `2.34 s` A7 II transition to `actTakePicture`; manual menu interruption paused and auto-recovered |

### Simulated Endurance & Empirical Python vs. Java 17 Comparison

Offline testing on `dev` covers `230` automated tests (`132` Phase 0 + `84` Phase 1 + `14` Phase 2), including virtual-clock and real-clock HTTP loopback endurance runs at **1,000 and 9,999 frames** (`0` failed/ambiguous frames, bounded memory, `<= 2` API calls/frame under zero-fault conditions).

Before deciding whether to port Reticle to Java, an equivalent zero-dependency Java 17 harness (`dev/phase2/java/`) was benchmarked against the production Python 3.14 engine using the identical standalone HTTP/1.1 Sony simulator and workloads (Windows 11, AMD Ryzen 9 270, 16 logical CPUs; full data in [phase2-python-vs-java.md](docs/benchmarks/phase2-python-vs-java.md), [CSV](docs/benchmarks/phase2-comparison-summary.csv), [JSON](docs/benchmarks/phase2-results-summary.json)):

| Workload / Metric | Python 3.14 | Java 17 (Warmed) | Delta (Java − Python) | Share of Physical A7 II Short RAW (`3,586 ms`) |
| --- | ---: | ---: | ---: | ---: |
| Engine compute / frame (`W01`, 1k in-proc, p50) | `0.0815 ms` | `0.0063 ms` | `-0.0752 ms` (`-92.3%`) | `0.0021%` |
| HTTP loopback / frame (`W02`, 1k HTTP, p50) | `4.202 ms` | `0.734 ms` | `-3.469 ms` (`-82.5%`) | `0.097%` (`0.010%` of 30 s shot) |
| Realistic Wi-Fi + camera delay (`W05`, p50) | `350.10 ms` | `350.06 ms` | `-0.039 ms` (`-0.01%`) | `0.0011%` |
| Cold startup -> verified `IDLE` (p50) | `1,416.5 ms` | `1,402.8 ms` | `-13.7 ms` (`-1.0%`) | One-time session init |
| Interval jitter unloaded (`W06`, 50 ms, p50 / p99) | `8.07 / 16.02 ms` | `0.84 / 15.48 ms` | `-7.22 ms` (p50) | `0.20%` (HotSpot enables Windows `1 ms` timer) |
| Interval jitter 16-core load (`W07`, p50 / p99) | `8.47 / 16.09 ms` | `0.99 / 14.92 ms` | `-7.48 ms` (p50) | Both within `~15–16 ms` p99 |
| 9,999-frame HTTP endurance wall (`W04`, mean) | `46.69 s` | `6.61 s` | `-40.08 s` (`-85.8%`) | Simulator loopback ceiling |
| Peak OS memory (`W02` / `W04`, Win32 PeakRSS) | `40.7 / 64.2 MiB` | `191.0 / 362.9 MiB` | `+150.3 / +298.7 MiB` | Python uses `4.7–5.7x` less peak OS RAM |

**Language-selection decision:** **Retain Python as the production desktop/host engine.** Warmed-up Java lowers local CPU and loopback HTTP overhead by `~3.5 ms`/frame, but physical Sony A7 II capture latency (`3,586 ms` short RAW; `34,700 ms` 30 s exposure) exceeds that difference by more than `1,000x`, while Python uses `4.7–5.7x` less peak OS memory. Any future JVM/Kotlin work will be driven by Android platform requirements in Phase 3, not desktop CPU performance.

**Qualifications:** Loopback benchmarks exclude RF Wi-Fi jitter and camera firmware processing; desktop HotSpot results do not predict Android ART behavior; physical 1,000-frame multi-hour endurance and SD-card-full hardware tests remain deferred to field astrophotography sessions.

---

## Quickstart

### Requirements

- Python `3.11+`
- `requests>=2.31` (single runtime dependency for offline camera Wi-Fi operation)

### Installation

```bash
pip install -r requirements.txt
```

### Running a Capture Session

1. On the Sony A7 II, select **M** (Manual) mode, configure **RAW** image quality, and open the **Smart Remote Control** app.
2. Connect your host computer to the camera's `DIRECT-` Wi-Fi network.
3. Run `run.py`:

```bash
# Interval session: 10 frames, 35-second start-to-start cadence
# (--raw-confirmed attests RAW is set on-camera, required on A7 II where API omits stillQuality)
python run.py --mode interval --count 10 --interval 35 --raw-confirmed

# Immediate session: 5 consecutive frames against a known endpoint
python run.py --mode immediate --count 5 --endpoint http://192.168.122.1:8080/sony/camera --raw-confirmed

# Non-interactive mode (terminates automatically if user intervention is required)
python run.py --mode interval --count 20 --interval 40 --raw-confirmed --non-interactive
```

Each session writes a structured JSONL event/RPC log (`trace.jsonl`) and a final `summary.json` under `artifacts/`. Press `Ctrl+C` (`SIGINT`) at any time for safe cancellation: active captures resolve cleanly and no new shutter is admitted.

---

## Repository Organization

This repository uses two long-lived branches:

- **`main` (default):** Consolidated production Python engine (`engine/`, `protocol/`, `recorder.py`, `run.py`) and complete architecture, validation, benchmark, and API reference documentation (`docs/`).
- **[`dev`](https://github.com/uveer18/Reticle/tree/dev):** Complete phase-wise development workspace (`phase0/`, `phase1/`, `phase2/`), all 230 automated tests, offline HTTP simulators, interactive hardware validation runner, benchmark framework, and the Java 17 comparison harness (also tagged at [`phase2-complete`](https://github.com/uveer18/Reticle/releases/tag/phase2-complete)).

```text
Reticle/ (main)
├── engine/              # Five capture state machines, policy, clock, and Sony CameraLink boundary
├── protocol/            # Sony ScalarWebAPI JSON-RPC client, adapter, event flattener, SSDP & UPnP parser
├── docs/
│   ├── architecture/    # Requirements specification and six statechart/sequence diagrams
│   ├── validation/      # Measured A7 II capability matrix and hardware/offline validation notes
│   ├── benchmarks/      # Phase 2 Python vs. Java benchmark report, CSV, and JSON summary
│   └── reference/       # Sony Camera Remote API documentation
├── recorder.py          # JSONL session and RPC evidence recorder
├── run.py               # CLI entrypoint for interval and immediate capture sessions
├── requirements.txt     # Single runtime dependency (requests)
└── README.md
```

### Key Documentation

- [Requirements Specification](docs/architecture/requirements.md) and [Architecture Diagrams](docs/architecture/)
- [Sony A7 II Measured Capability Matrix](docs/validation/capability-matrix.md)
- [Implementation & Hardware Validation Notes](docs/validation/implementation-notes.md)
- [Phase 2 Empirical Python vs. Java Benchmark Report](docs/benchmarks/phase2-python-vs-java.md)
- [Development Workspace (`dev` branch)](https://github.com/uveer18/Reticle/tree/dev)
