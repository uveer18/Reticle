# Reticle

Fault-tolerant wireless remote capture and intervalometer for the Sony A7 II (`ILCE-7M2`), designed for astrophotography and built around five explicit state machines.

## Repository overview

Reticle spans two repositories that share a single capture engine.

| Repository | Purpose |
| --- | --- |
| **[Reticle](https://github.com/uveer18/Reticle)** (this repository) | Core Python engine, Sony camera protocol, state-machine architecture, hardware validation, desktop CLI, and performance benchmarks. |
| **[reticle-app](https://github.com/uveer18/reticle-app)** | Kotlin and Jetpack Compose Android application embedding this Python engine via Chaquopy with native lifecycle, networking, and notification integration. |

The Android app pins this engine as a Git submodule; capture orchestration, scheduling, and recovery remain in the shared Python implementation. The first public Android release candidate, [v0.9.0-rc.1](https://github.com/uveer18/reticle-app/releases/tag/v0.9.0-rc.1), is available as a signed APK.

## Motivation

Reticle grew out of my interest in astrophotography. After photographing the Andromeda Galaxy, I wanted to automate repeated long exposures on my Sony A7 II from my Samsung Galaxy S24 Ultra while keeping physical interaction with the camera to a minimum.

The workflow is to configure and frame the camera once, then manage RAW capture sessions over Wi-Fi using equipment I already own—without an external microcontroller or wired shutter release. The design prioritizes predictable capture behavior, minimal polling, and careful recovery when the camera is busy or the link drops.

## From hardware exploration to architecture

Initial experiments with Sony's Camera Remote API (`ScalarWebAPI`) on a physical A7 II revealed several constraints:

- The camera does not expose `startIntervalStillRec` for native interval capture.
- `getMethodTypes` lists supported methods, while `getAvailableApiList` reflects current availability.
- Exposure duration alone cannot establish when image saving has finished or the next shot is ready.
- Long exposures may return error `40403`, requiring `awaitTakePicture` to track the original capture.
- Camera status and available methods must be verified before issuing a new shutter request.
- A Wi-Fi interruption after a shutter request can leave its physical outcome unknown.

Reticle observes these conditions through request-response `getEvent` snapshots and drives transitions from actual readiness, RPC outcomes, monotonic deadlines, and bounded recovery. Sony does not push unsolicited events, and there is no event bus.

## Key capabilities

- Multi-interface SSDP discovery, UPnP descriptor parsing, and single-attempt JSON-RPC transport.
- Exposure-aware capture for short and `40403` long RAW exposures.
- Monotonic interval scheduling without catch-up bursts, plus bounded immediate capture.
- Bounded reconnection with camera identity verification across reconnects.
- Conservative handling of uncertain shutter outcomes and per-frame accounting.
- Pre-session RAW checks and structured JSONL diagnostics.

## Architecture

Camera-specific protocol behavior is isolated in `protocol/` and `engine/camera.py`. Five cooperating state machines define the capture lifecycle.

| State machine | Module | Diagram | Responsibility |
| --- | --- | --- | --- |
| Capture engine | `engine/engine.py` | [01](docs/architecture/01-Reticle-Capture-Engine.png) | Serializes capture requests, handles long exposures, and verifies readiness. |
| Scheduler | `engine/scheduler.py` | [02](docs/architecture/02-Reticle-Scheduler.png) | Maintains monotonic deadlines, skips overruns, and manages immediate requests. |
| Recovery manager | `engine/recovery.py` | [03](docs/architecture/03-Reticle-Recovery-Manager.png) | Reconnects via cached endpoints or SSDP, verifies camera identity, and bounds recovery. |
| Session lifecycle | `engine/session.py` | [04](docs/architecture/04-Reticle-Session-Lifecycle.png) | Coordinates initialization, RAW checks, safe cancellation, and session summaries. |
| Logical frame | `engine/frame.py` | [05](docs/architecture/05-Reticle-Frame-Lifecycle.png) | Tracks frame identity, terminal outcomes, and non-resettable request budgets. |

[Integrated sequence diagram](docs/architecture/06-Reticle-Integrated-Sequence.png) · [Architecture requirements](docs/architecture/requirements.md)

The engine enforces hard limits of 9,999 frames per finite session, 3 shutter attempts and 20 API requests per logical frame, 3 recovery attempts within 60 seconds, 5 pending immediate requests, 500 ms readiness freshness, and a 60-second readiness timeout. Attempt budgets never authorize retriggering an ambiguous shutter request, and logical frame totals (`ACKNOWLEDGED`, `FAILED`, `AMBIGUOUS`) do not guarantee verified image-file counts.

## Engineering challenges

- **Ambiguous shutter execution.** If communication drops after `actTakePicture`, Reticle marks the unresolved frame `AMBIGUOUS` and never automatically retriggers that logical frame.
- **Long exposures.** Adaptive `awaitTakePicture` polling tracks the original operation while preserving the per-frame API budget.
- **Scheduling during disruption.** Missed slots are skipped monotonically and recovery rebases schedules without catch-up bursts or budget resets.
- **Cross-device atomicity.** A local database transaction cannot atomically include the physical camera shutter. Reticle does not claim exactly-once capture across process death or network failures; the Android repository documents its conservative recovery design.

### Academic foundations

The design applies concepts from my B.Tech Information Technology coursework, including object-oriented analysis and UML statecharts, network discovery and RPC failure handling, monotonic clocks, synchronization, timeout-bounded I/O, and deterministic testing. Hardware experiments guided the state-machine boundaries before implementation.

## Validation and performance

### Physical camera validation

The desktop engine passed 16 of 16 physical checks on my Sony A7 II (`Smart Remote Control SR/4.30`, API `2.1.4`).

| Measurement | Result |
| --- | --- |
| Camera snapshot round-trip time | 111.1 ms |
| Per-frame communication overhead | 198.9 ms |
| Short RAW capture (1/100 s) | 3.586 s |
| 30-second RAW exposure, LENR off | 34.7 s (5 normal-path API calls) |
| Duplicate shutters in mid-exposure Wi-Fi-drop test | 0 |

### Simulated endurance and latency

The historical [development branch](https://github.com/uveer18/Reticle/tree/dev) contains 230 automated tests and simulated runs of 1,000 and 9,999 frames (`0` failed or ambiguous; peak OS RSS `40.7 MiB` and `64.2 MiB`).

| Metric (real monotonic clock, simulator) | p50 | p95 | p99 | Max |
| --- | ---: | ---: | ---: | ---: |
| Engine compute (W01, 1k in-process) | 0.082 ms | 0.098 ms | 0.141 ms | 0.257 ms |
| HTTP loopback frame (W02, 1k HTTP) | 4.20 ms | 4.85 ms | 5.75 ms | 7.82 ms |
| Loopback HTTP network (W02, 2 RPCs) | 4.04 ms | 4.65 ms | 5.55 ms | 7.46 ms |
| Interval jitter (W06, 50 ms) | 8.07 ms | 14.90 ms | 16.02 ms | 16.65 ms |
| Cancellation while waiting (W09, 5 s interval) | 0.49 ms | 0.56 ms | 0.56 ms | 0.56 ms |

### Python vs. Java

An equivalent Java 17 harness reduced median engine compute from `0.0815 ms` to `0.0063 ms` and loopback HTTP latency by `~3.5 ms`/frame, at higher peak OS RSS (`191.0–362.9 MiB` vs. `40.7–64.2 MiB`). Against the camera's `3.586 s` short-RAW capture cycle, that difference is negligible, so Python was retained for both desktop and Android (via Chaquopy).

[Comparison report](docs/benchmarks/phase2-python-vs-java.md) · [CSV](docs/benchmarks/phase2-comparison-summary.csv) · [JSON](docs/benchmarks/phase2-results-summary.json)

### Android release candidate

[v0.9.0-rc.1](https://github.com/uveer18/reticle-app/releases/tag/v0.9.0-rc.1) ships as a `24.16 MiB` signed ARM64 APK (Android 13+), with `169 ms` median steady-state cold launch on the S24 Ultra and `47` Android + `16` Python regression tests passing against the Sony A7 II (`Smart Remote Control SR/4.30`).

## Development status

| Phase | Scope | Status | Code |
| --- | --- | --- | --- |
| 0 | Camera API exploration, protocol layer, simulator | Complete | [dev/phase0](https://github.com/uveer18/Reticle/tree/dev/phase0) |
| 1 | Capture engine, scheduler, recovery, hardware testing | Complete | [dev/phase1](https://github.com/uveer18/Reticle/tree/dev/phase1) |
| 2 | Profiling, simulated endurance, Python vs. Java benchmarks | Complete | [dev/phase2](https://github.com/uveer18/Reticle/tree/dev/phase2) |
| 3 | Android integration, persistence design, native UI, signed release packaging | Release candidate ([v0.9.0-rc.1](https://github.com/uveer18/reticle-app/releases/tag/v0.9.0-rc.1)) | [reticle-app](https://github.com/uveer18/reticle-app) |
| Pending | Multi-hour unplugged astrophotography endurance and physical Android process-death verification | Pending | [reticle-app](https://github.com/uveer18/reticle-app) |

## Desktop quickstart

Requires Python 3.11+ and `requests` (`python -m pip install -r requirements.txt`). Set the Sony A7 II to manual exposure (M) and RAW, open Smart Remote Control, and join the camera's `DIRECT-` Wi-Fi network:

```bash
# Interval session (supply --raw-confirmed only after verifying RAW on-camera)
python run.py --mode interval --count 10 --interval 35 --raw-confirmed

# Immediate session against a known camera endpoint
python run.py --mode immediate --count 5 --endpoint http://192.168.122.1:8080/sony/camera --raw-confirmed
```

## Documentation and branches

- **`main`:** Consolidated Python engine and technical documentation.
- **[`dev`](https://github.com/uveer18/Reticle/tree/dev):** Phase-wise workspace, tests, simulators, hardware-validation tooling, benchmarks, and Java harness.

| Document | Contents |
| --- | --- |
| [Requirements](docs/architecture/requirements.md) | State-machine requirements and system constraints |
| [Architecture diagrams](docs/architecture/) | Statecharts and integrated capture sequence |
| [Capability matrix](docs/validation/capability-matrix.md) | Sony A7 II protocol support and API behavior |
| [Validation notes](docs/validation/implementation-notes.md) | Implementation observations and hardware validation |
| [Python vs. Java report](docs/benchmarks/phase2-python-vs-java.md) | Performance and memory trade-offs |
| [Android repository](https://github.com/uveer18/reticle-app) | App architecture, screenshots, installation, and platform validation |
