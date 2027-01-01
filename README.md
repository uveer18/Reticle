# Reticle

Fault-tolerant wireless remote capture and intervalometer for the Sony A7 II (`ILCE-7M2`), designed for astrophotography and built around five explicit state machines.

> [!TIP]
> **Reticle is now available on Android.** The first public release candidate, [v0.9.0-rc.1](https://github.com/uveer18/reticle-app/releases/tag/v0.9.0-rc.1), includes a native Android interface powered by the Python engine in this repository.
>
> [Download the Android APK](https://github.com/uveer18/reticle-app/releases/tag/v0.9.0-rc.1) · [Android app source and documentation](https://github.com/uveer18/reticle-app)

## Repository overview

Reticle spans two repositories that share a single capture engine.

| Repository | Purpose |
| --- | --- |
| **[Reticle](https://github.com/uveer18/Reticle)** (this repository) | Core Python engine, Sony camera protocol, state-machine architecture, hardware validation, desktop CLI, and performance benchmarks. |
| **[reticle-app](https://github.com/uveer18/reticle-app)** | Kotlin and Jetpack Compose Android application, embedding the Python engine through Chaquopy with native lifecycle, networking, and notification integration. |

The Android application pins this engine as a Git submodule. Capture orchestration, scheduling, and recovery remain in the shared Python implementation.

## Motivation

Reticle grew out of my interest in astrophotography. After photographing the Andromeda Galaxy, I wanted to automate repeated long exposures on my Sony A7 II from my Samsung Galaxy S24 Ultra while keeping physical interaction with the camera to a minimum.

The intended workflow is to configure and frame the camera once, then manage RAW capture sessions over Wi-Fi. The project uses the equipment I already own and requires no external microcontroller or wired shutter release. Its design prioritizes predictable capture behavior, limited polling, and careful recovery when the camera is busy or its connection fails.

## From hardware exploration to architecture

Initial experiments with Sony's Camera Remote API (`ScalarWebAPI`) on a physical A7 II revealed several constraints.

- The camera does not expose `startIntervalStillRec` for native interval capture.
- `getMethodTypes` describes supported methods, while `getAvailableApiList` reflects current availability.
- Exposure duration alone cannot establish when image saving has finished or the next shot is possible.
- Long exposures may return error `40403`, which calls for `awaitTakePicture` to track the original capture.
- Camera status and currently available methods must be checked before a new capture.
- A Wi-Fi interruption after a shutter request may leave its physical outcome unknown.

The engine observes these conditions through request-response snapshots from `getEvent`. Capture transitions depend on camera readiness, RPC results, monotonic scheduling deadlines, and bounded recovery. Sony does not send unsolicited events, and there is no event bus.

## Key capabilities

- SSDP discovery across network interfaces, UPnP device-description parsing, and single-attempt JSON-RPC transport.
- Exposure-aware capture for short and long RAW exposures.
- Monotonic interval scheduling that skips missed slots and supports bounded immediate capture requests.
- Bounded reconnection with camera identity verification.
- Conservative handling of uncertain shutter outcomes and per-frame accounting.
- RAW preflight checks and structured JSONL diagnostics.
- Desktop command-line capture and a shared engine embedded in the Android application.

## Architecture

Camera-specific protocol behavior is contained in `protocol/` and `engine/camera.py`. Five cooperating state machines define the capture lifecycle.

| State machine | Module | Diagram | Responsibility |
| --- | --- | --- | --- |
| Capture engine | `engine/engine.py` | [01](docs/architecture/01-Reticle-Capture-Engine.png) | Serializes capture requests, handles long exposures, and verifies readiness. |
| Scheduler | `engine/scheduler.py` | [02](docs/architecture/02-Reticle-Scheduler.png) | Maintains monotonic deadlines, skips overruns, and manages immediate requests. |
| Recovery manager | `engine/recovery.py` | [03](docs/architecture/03-Reticle-Recovery-Manager.png) | Reconnects through cached endpoints or SSDP, verifies camera identity, and bounds recovery. |
| Session lifecycle | `engine/session.py` | [04](docs/architecture/04-Reticle-Session-Lifecycle.png) | Coordinates initialization, RAW checks, safe cancellation, and session summaries. |
| Logical frame | `engine/frame.py` | [05](docs/architecture/05-Reticle-Frame-Lifecycle.png) | Tracks frame identity, terminal outcomes, and request budgets. |

[Integrated sequence diagram](docs/architecture/06-Reticle-Integrated-Sequence.png) · [Architecture requirements](docs/architecture/requirements.md)

The engine enforces explicit limits of 9,999 frames per finite session, 3 shutter attempts and 20 API requests per logical frame, 3 recovery attempts within 60 seconds, 5 pending immediate requests, 500 ms readiness freshness, and a 60-second readiness timeout. Attempt budgets do not authorize retransmission of an ambiguous shutter request.

Logical frame totals include `ACKNOWLEDGED`, `FAILED`, and `AMBIGUOUS` outcomes. They should not be interpreted as verified image-file totals.

## Engineering challenges

- **Ambiguous shutter execution.** If communication is lost after `actTakePicture` is transmitted, Reticle treats an unresolved outcome as `AMBIGUOUS` and does not automatically trigger another shutter for that logical frame.
- **Long exposures.** Adaptive `awaitTakePicture` polling tracks the original operation while preserving the per-frame API budget.
- **Scheduling during disruption.** Missed slots are skipped, and recovery preserves scheduling and request-budget invariants to avoid catch-up bursts.
- **Cross-device atomicity.** A local database transaction cannot atomically include the physical camera shutter. Reticle does not claim exactly-once physical capture across process death or network failures. The Android repository documents its conservative recovery design. Physical Android process-death validation remains outstanding.

### Academic foundations

The design applies concepts from my B.Tech Information Technology coursework, including object-oriented analysis and UML statecharts, network discovery and RPC failure handling, monotonic clocks, synchronization, timeout-bounded I/O, and deterministic testing. Hardware experiments guided the boundaries of the five state machines before their implementation.

## Validation and performance

### Physical camera validation

The desktop engine passed 16 of 16 physical checks on my Sony A7 II using Smart Remote Control SR/4.30 (API 2.1.4).

| Measurement | Result |
| --- | --- |
| Camera snapshot round-trip time | 111.1 ms |
| Per-frame communication overhead | 198.9 ms |
| Short RAW capture (1/100 s) | 3.586 s |
| 30-second RAW exposure, long-exposure noise reduction off | 34.7 s |
| Normal-path API calls for the 30-second exposure | 5 |
| Duplicate shutters observed in the mid-exposure Wi-Fi-drop test | 0 |

### Simulated endurance and latency

The historical [development branch](https://github.com/uveer18/Reticle/tree/dev) contains 230 tests and simulated runs of 1,000 and 9,999 frames, with zero failed or ambiguous frames in those runs. Peak process RSS was 40.7 MiB and 64.2 MiB, respectively.

| Metric (real monotonic clock, simulator) | p50 | p95 | p99 | Max |
| --- | ---: | ---: | ---: | ---: |
| Engine compute (W01, 1k in-process) | 0.082 ms | 0.098 ms | 0.141 ms | 0.257 ms |
| HTTP loopback frame (W02, 1k HTTP) | 4.20 ms | 4.85 ms | 5.75 ms | 7.82 ms |
| Loopback HTTP network (W02, 2 RPCs) | 4.04 ms | 4.65 ms | 5.55 ms | 7.46 ms |
| Interval jitter (W06, 50 ms) | 8.07 ms | 14.90 ms | 16.02 ms | 16.65 ms |
| Cancellation while waiting (W09, 5 s interval) | 0.49 ms | 0.56 ms | 0.56 ms | 0.56 ms |

### Python vs. Java

An equivalent Java 17 benchmark harness reduced median engine compute time from 0.0815 ms to 0.0063 ms and loopback HTTP latency by approximately 3.5 ms per frame. Its peak OS RSS was higher (191.0–362.9 MiB versus 40.7–64.2 MiB).

Given the physical camera's approximately 3.586-second short-RAW capture cycle, the absolute latency improvement was small relative to the capture workload. The Python engine was retained for both the desktop implementation and the Android app, where it runs through Chaquopy.

[Comparison report](docs/benchmarks/phase2-python-vs-java.md) · [CSV results](docs/benchmarks/phase2-comparison-summary.csv) · [JSON results](docs/benchmarks/phase2-results-summary.json)

### Android release candidate

The [v0.9.0-rc.1 release](https://github.com/uveer18/reticle-app/releases/tag/v0.9.0-rc.1) is signed, optimized for ARM64 Android devices (Android 13+), and has been tested with the S24 Ultra and Sony A7 II.

| Release metric | Result |
| --- | --- |
| Android release APK | 24.16 MiB |
| Median steady-state cold launch on S24 Ultra | 169 ms |
| Release regression suite | 47 Android tests + 16 Python tests passed |
| Physical compatibility | Sony A7 II, Smart Remote Control SR/4.30 |

These results represent distinct engine and Android validation workloads. Multi-hour, unplugged astrophotography endurance and physical process-death testing remain outstanding. See the [release notes](https://github.com/uveer18/reticle-app/releases/tag/v0.9.0-rc.1) for the full validation scope and known limitations.

## Development status

| Phase | Scope | Status | Code |
| --- | --- | --- | --- |
| 0 | Camera API exploration, protocol layer, simulator | Complete | [dev/phase0](https://github.com/uveer18/Reticle/tree/dev/phase0) |
| 1 | Capture engine, scheduler, recovery, hardware testing | Complete | [dev/phase1](https://github.com/uveer18/Reticle/tree/dev/phase1) |
| 2 | Profiling, simulated endurance, Python vs. Java benchmarks | Complete | [dev/phase2](https://github.com/uveer18/Reticle/tree/dev/phase2) |
| 3A | Android integration and hardware feasibility | Complete | [reticle-app](https://github.com/uveer18/reticle-app) |
| 3B | Persistence and process-death recovery design | Accepted; physical verification outstanding | [reticle-app](https://github.com/uveer18/reticle-app) |
| 3C | Native Android UI and interaction tests | Complete | [reticle-app](https://github.com/uveer18/reticle-app) |
| 3D | Real-world astrophotography endurance validation | Deferred to field session | [reticle-app](https://github.com/uveer18/reticle-app) |
| 3E | Release engineering, packaging, documentation | Complete; RC published | [v0.9.0-rc.1](https://github.com/uveer18/reticle-app/releases/tag/v0.9.0-rc.1) |

## Desktop quickstart

Requires Python 3.11+ and the dependencies in `requirements.txt`.

```bash
git clone https://github.com/uveer18/Reticle.git
cd Reticle
python -m pip install -r requirements.txt
```

Set the Sony A7 II to manual exposure (M) and RAW, open Smart Remote Control, then connect your computer to the camera's `DIRECT-` Wi-Fi network.

```bash
python run.py --mode interval --count 10 --interval 35 --raw-confirmed
```

For immediate capture using a known camera endpoint:

```bash
python run.py --mode immediate --count 5 --endpoint http://192.168.122.1:8080/sony/camera --raw-confirmed
```

Only supply `--raw-confirmed` after verifying the camera's RAW setting.

For Android installation and usage, see [reticle-app](https://github.com/uveer18/reticle-app) and its [published release](https://github.com/uveer18/reticle-app/releases/tag/v0.9.0-rc.1).

## Repository organization and documentation

- `main` contains the consolidated Python engine and technical documentation.
- [`dev`](https://github.com/uveer18/Reticle/tree/dev) preserves the phase-wise workspace, tests, simulators, hardware-validation tooling, benchmarks, and Java harness.
- [`reticle-app`](https://github.com/uveer18/reticle-app) contains the Android implementation and platform-specific documentation.

| Document | Contents |
| --- | --- |
| [Requirements](docs/architecture/requirements.md) | State-machine requirements and system constraints |
| [Architecture diagrams](docs/architecture/) | Statecharts and integrated capture sequence |
| [Capability matrix](docs/validation/capability-matrix.md) | Sony A7 II protocol support and API behavior |
| [Validation notes](docs/validation/implementation-notes.md) | Implementation observations and hardware validation |
| [Python vs. Java report](docs/benchmarks/phase2-python-vs-java.md) | Performance and memory trade-offs |
| [Android repository](https://github.com/uveer18/reticle-app) | App architecture, screenshots, installation, and platform validation |

