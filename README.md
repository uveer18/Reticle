# Reticle

**Fault-tolerant Wi-Fi remote capture and intervalometer engine for the Sony A7 II (`ILCE-7M2`), built around five explicit state machines.**

## Motivation

Reticle began with my interest in astrophotography. After photographing the Andromeda Galaxy, I wanted to manage repeated long exposures on my Sony A7 II without touching the camera between shots.

My intended workflow is to frame and configure the camera once, then run sessions wirelessly from my Samsung Galaxy S24 Ultra. The goal is to reduce physical contact, keep the LCD and live view off where possible, avoid unnecessary polling, and let the camera focus on capturing and saving RAW photos. I wanted a software-only solution using equipment I already own, with no microcontroller or wired trigger. Reliability and minimal interference matter more than throughput. *(The Android app and camera power-management objectives are planned for Phase 3.)*

## From Hardware Exploration to Architecture

Before designing the engine, I probed Sony's Camera Remote API (`ScalarWebAPI`) directly on a physical Sony A7 II:

- No native interval-capture API is exposed (`startIntervalStillRec` is unsupported).
- Protocol support does not guarantee current availability (`getMethodTypes` vs. `getAvailableApiList`).
- Exposure, saving, and next-shot readiness cannot be inferred from shutter duration alone.
- Long exposures can return `40403`, requiring `awaitTakePicture` instead of another shutter call.
- Readiness must be verified from `cameraStatus` and live API availability.
- Direct Wi-Fi drops and endpoint changes can leave shutter execution ambiguous.

Fixed-sleep intervalometers sending unconditional shutter commands break under these constraints. Reticle instead observes camera state through request-response snapshots (`getEvent`) and reacts to actual readiness, RPC outcomes, scheduler deadlines, and recovery conditions. *(Sony does not push unsolicited events, and Reticle does not use an event bus.)* Separating capture, scheduling, recovery, session control, and frame accounting into five state machines followed directly from these findings.

## Key Capabilities

- Multi-interface SSDP discovery, UPnP descriptor parsing, and single-attempt JSON-RPC transport.
- Exposure-aware capture for both short shutters and `40403` long exposures.
- Monotonic interval scheduling without catch-up bursts, plus bounded immediate capture.
- Bounded automatic recovery with camera identity checks across reconnects.
- Non-duplicate shutter safety and logical frame accounting.
- Pre-session RAW validation (or explicit on-camera confirmation) and JSONL logging.

## Architecture

Sony wire details stay isolated in `protocol/` and `engine/camera.py`. Five state machines enforce explicit transition tables ([sequence](docs/architecture/06-Reticle-Integrated-Sequence.png), [requirements](docs/architecture/requirements.md)):

| Subsystem | Module | Diagram | Responsibility |
| --- | --- | --- | --- |
| **Capture Engine** | `engine/engine.py` | [01](docs/architecture/01-Reticle-Capture-Engine.png) | Runs one capture at a time, handles `40403` waits, and checks readiness. |
| **Capture Scheduler** | `engine/scheduler.py` | [02](docs/architecture/02-Reticle-Scheduler.png) | Drives monotonic deadlines, overrun skipping, and immediate queues. |
| **Recovery Manager** | `engine/recovery.py` | [03](docs/architecture/03-Reticle-Recovery-Manager.png) | Reconnects via cache or SSDP, checks identity, and suspends on faults. |
| **Session Lifecycle** | `engine/session.py` | [04](docs/architecture/04-Reticle-Session-Lifecycle.png) | Coordinates init, RAW checks, safe cancellation, and summaries. |
| **Logical Frame** | `engine/frame.py` | [05](docs/architecture/05-Reticle-Frame-Lifecycle.png) | Tracks frame IDs, single terminal outcomes, and non-resettable budgets. |

**Limits:** `9,999` frames/session; `3` shutter attempts and `20` API requests/frame; `3` recovery attempts in `60 s`; `5` pending immediate requests; `500 ms` readiness freshness; `60 s` readiness timeout. Logical frame counts total `ACKNOWLEDGED`, `FAILED`, and `AMBIGUOUS` outcomes rather than guaranteeing successful captures.

## Applied Computer Science

| Area | Application |
| --- | --- |
| **OOAD & UML** | Requirements, statecharts, sequence diagrams, and behavioral modeling before coding. |
| **Computer Networks** | SSDP multicast, HTTP/JSON-RPC, link drops, rediscovery, and ambiguous remote calls. |
| **Operating Systems** | Monotonic clocks, scheduling, thread locks, cancellation, and timeout-bounded blocking I/O. |
| **OOP** | Encapsulation, composition, protocol-agnostic interfaces, and dependency injection. |
| **Software Engineering** | Phased delivery, deterministic testing, fault injection, hardware validation, and benchmarking. |
| **Data Structures & Algorithms** | Bounded queues, capped exponential backoff, and overrun slot-skipping. |

Planned Phase 3 Android work will apply **DBMS** crash-consistency concepts for durable session state and release signing for application authenticity; neither is implemented yet.

## Engineering Challenges

- **Ambiguous shutter outcomes:** When Wi-Fi drops after `actTakePicture`, execution cannot be verified. Reticle marks frames `AMBIGUOUS` and never automatically retriggers them.
- **Exposure-aware polling:** Long exposures return `40403` while open. Adaptive `awaitTakePicture` pacing preserves the 20-request per-frame budget.
- **Scheduling under failures:** Recovery and overruns skip missed slots monotonically and rebase without catch-up bursts or budget resets.
- **Cross-device atomicity (Unresolved):** Local state persistence and a remote shutter cannot share one atomic transaction. Durable recovery after Android process death remains an open Phase 3 problem; Reticle does not claim exactly-once capture.

## Development Phases

| .    Phase    . | Scope | Status | Code |
| --- | --- | --- | --- |
| **Phase 0** | A7 II API exploration, capability discovery, protocol layer, simulator | Completed | [`dev/phase0`](https://github.com/uveer18/Reticle/tree/dev/phase0) |
| **Phase 1** | State-machine engine, scheduling, recovery, hardware validation | Completed | [`dev/phase1`](https://github.com/uveer18/Reticle/tree/dev/phase1) |
| **Phase 2** | Profiling, 1k/9,999 endurance, Python vs. Java benchmarks, language decision | Completed | [`dev/phase2`](https://github.com/uveer18/Reticle/tree/dev/phase2) |
| **Phase 3** | Android integration, lifecycle handling, packaging | Planned | — |

## Validation and Performance

*Historical results from Phases 0–2 (not rerun after consolidation). Hardware and simulator data are separated.*

**Physical Sony A7 II:** **16/16** checks passed (`Smart Remote Control SR/4.30`, API `2.1.4`): **`111.1 ms`** snapshot RTT, **`198.9 ms`** per-frame comm overhead, **`3.586 s`** short RAW (`1/100 s`), **`34.7 s`** for a 30 s shot (LENR off) in **`5`** normal-path API calls, and **`0`** duplicates on a mid-exposure Wi-Fi drop. Multi-hour hardware endurance remains deferred.

**Python benchmarks (simulated):** `dev` contains **230 tests** and **1,000 / 9,999-frame** endurance runs (`0` failed/ambiguous; peak RSS `40.7 / 64.2 MiB`):

| Metric (Real Monotonic Clock) | p50 | p95 | p99 | Max |
| --- | ---: | ---: | ---: | ---: |
| Engine compute (`W01`, 1k in-proc) | `0.082 ms` | `0.098 ms` | `0.141 ms` | `0.257 ms` |
| HTTP loopback frame (`W02`, 1k HTTP) | `4.20 ms` | `4.85 ms` | `5.75 ms` | `7.82 ms` |
| Loopback HTTP network (`W02`, 2 RPCs) | `4.04 ms` | `4.65 ms` | `5.55 ms` | `7.46 ms` |
| Interval jitter (`W06`, 50 ms) | `8.07 ms` | `14.90 ms` | `16.02 ms` | `16.65 ms` |
| Cancel waiting (`W09`, 5 s interval) | `0.49 ms` | `0.56 ms` | `0.56 ms` | `0.56 ms` |

**Python vs. Java:** An equivalent Java 17 harness (`dev/phase2/java/`) cut engine compute (`0.0063 ms` vs. `0.0815 ms` p50) and loopback HTTP latency by **`~3.5 ms`/frame**, but raised peak OS RSS (`191.0–362.9 MiB` vs. `40.7–64.2 MiB`). Because a real A7 II RAW shot takes `3,586 ms` (`> 1,000x` the delta), **Python was retained** for desktop use; Android language choice remains a Phase 3 platform decision. See the [comparison report](docs/benchmarks/phase2-python-vs-java.md) ([CSV](docs/benchmarks/phase2-comparison-summary.csv), [JSON](docs/benchmarks/phase2-results-summary.json)).

## Quickstart

Requires Python `3.11+` and `requests>=2.31` (`pip install -r requirements.txt`). Set the A7 II to **M** and **RAW**, open **Smart Remote Control**, and join its `DIRECT-` Wi-Fi:

```bash
python run.py --mode interval --count 10 --interval 35 --raw-confirmed
python run.py --mode immediate --count 5 --endpoint http://192.168.122.1:8080/sony/camera --raw-confirmed
```

## Repository Organization and Documentation

- **`main`:** Consolidated production Python engine and technical documentation.
- **[`dev`](https://github.com/uveer18/Reticle/tree/dev):** Complete phase-wise workspace, tests, simulators, hardware validation runner, benchmarks, and Java harness.

**Docs:** [Requirements](docs/architecture/requirements.md) · [Diagrams](docs/architecture/) · [Capability Matrix](docs/validation/capability-matrix.md) · [Validation Notes](docs/validation/implementation-notes.md) · [Python vs. Java Report](docs/benchmarks/phase2-python-vs-java.md)
