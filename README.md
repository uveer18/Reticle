# Reticle

**Reliable Wi-Fi remote capture and interval photography engine for the Sony A7 II (`ILCE-7M2`), built on five explicit state machines with bounded recovery, strict non-duplicate shutter safety, and hardware-verified protocol behaviour.**

Reticle is designed for unattended long-exposure and astrophotography sessions over Sony's Camera Remote API (`ScalarWebAPI`), where flaky Wi-Fi links, 30-second exposures, missing storage media, and mid-session interruptions must never cause duplicate captures, runaway retry storms, or silent data loss.

---

## Architecture

Phase 1 is structured around five independent, strictly guarded state machines ([requirements](docs/architecture/requirements.md) · [implementation notes](docs/architecture/phase1-implementation-notes.md)):

| Subsystem | Statechart | Responsibility |
| --- | --- | --- |
| **Capture Engine** | [01-Reticle-Capture-Engine.png](docs/architecture/01-Reticle-Capture-Engine.png) | `UNKNOWN` / `IDLE` / `CAPTURING` / `WAITING_READY`; single active transaction, stale-readiness refresh (`500 ms`), exposure-aware `40403` `awaitTakePicture` loop, capped exponential backoff (`60 s` max). |
| **Capture Scheduler** | [02-Reticle-Scheduler.png](docs/architecture/02-Reticle-Scheduler.png) | `INACTIVE` / `WAITING_DEADLINE` / `WAITING_ENGINE` / `DISPATCH`; monotonic start-to-start interval cadence, overrun slot-skipping without catch-up bursts, post-recovery rebasing, bounded immediate queue (`<= 5`). |
| **Recovery Manager** | [03-Reticle-Recovery-Manager.png](docs/architecture/03-Reticle-Recovery-Manager.png) | `INACTIVE` / `RECOVERING` / `AWAITING_USER` / `TERMINATED`; `<= 3` attempts within a strict `60 s` window, cached-endpoint-first + SSDP rediscovery, UPnP `UDN`/`USN` camera identity verification, bounded post-`startRecMode` settling, user suspension on critical/exhausted faults. |
| **Session Lifecycle** | [04-Reticle-Session-Lifecycle.png](docs/architecture/04-Reticle-Session-Lifecycle.png) | `INITIALIZING` / `RUNNING` / `SUSPENDED` / `COMPLETED` / `TERMINATED`; 1–9,999 logical frames, pre-session RAW validation/confirmation, safe cancellation, bounded summaries. |
| **Logical Frame** | [05-Reticle-Frame-Lifecycle.png](docs/architecture/05-Reticle-Frame-Lifecycle.png) | `PENDING` -> `ACKNOWLEDGED` / `FAILED` / `AMBIGUOUS`; unique frame IDs preserved across retries, non-resettable `3`-shutter / `20`-API budgets, post-ACK readiness faults never invalidate `ACKNOWLEDGED`, ambiguous captures are never retriggered. |

See [06-Reticle-Integrated-Sequence.png](docs/architecture/06-Reticle-Integrated-Sequence.png) for the end-to-end interaction sequence.

---

## Repository Layout

```text
Reticle/
├── phase0/                  # Phase 0: Sony A7 II protocol investigation harness & offline simulator (reticle0)
├── phase1/
│   ├── engine/              # Phase 1: five state machines, Sony CameraLink boundary, policy, monotonic clock
│   ├── tests/               # Deterministic unit, integration, HTTP simulator & 1,000-frame endurance tests
│   ├── run.py               # Phase 1 CLI (interval / immediate sessions)
│   └── hardware_validation.py  # Offline 16-check Sony A7 II physical validation runner
├── phase2/
│   └── phase2a/             # Phase 2A: reproducible Python performance benchmark suite & standalone HTTP sim
└── docs/
    ├── architecture/        # Requirements spec, 6 behavioural diagrams, Phase 1 implementation & hardware notes
    ├── benchmarks/          # Phase 2A Python performance baseline report
    ├── phase0/              # Measured A7 II capability matrix
    └── reference/           # Sony Camera Remote API documentation
```

---

## Quickstart

**Requirements:** Python 3.11+ and `requests` (`pip install -r phase0/requirements.txt`). No other runtime dependencies.

### Run a Phase 1 Capture Session

Connect to the Sony A7 II's `DIRECT-` Wi-Fi (camera in **M** mode, **RAW** quality, **Smart Remote Control** open):

```powershell
# Interval session (10 frames, 35 s interval; --raw-confirmed attests RAW on A7 II where API lacks stillQuality)
python phase1/run.py --mode interval --count 10 --interval 35 --raw-confirmed

# Immediate session (5 back-to-back frames against a known endpoint or local simulator)
python phase1/run.py --mode immediate --count 5 --endpoint http://127.0.0.1:10000/sony/camera --raw-confirmed
```

### Run Offline Simulator & Hardware Validation

```powershell
# Start Phase 0 offline Sony test double on localhost:10000
python phase0/run.py sim

# Run the interactive offline Sony A7 II physical validation checklist (all 16 checks or a subset)
python phase1/hardware_validation.py --list
python phase1/hardware_validation.py --only 00,03,11
```

### Run the Phase 2A Benchmark Suite

```powershell
# Full real-clock benchmark suite (independent HTTP/1.1 simulator + isolated worker processes, CSV/JSON/MD output)
python -m phase2.phase2a.runner --publish-doc
```

### Run All Automated Test Suites

```powershell
# Phase 0 (132 tests)
python -m unittest discover -s phase0/tests -t phase0 -v

# Phase 1 (84 tests: state machines, recovery, cancellation, RAW, A7 II fixtures, 1,000-frame endurance)
python -m unittest discover -s phase1/tests -t . -v

# Phase 2A (9 tests: metrics, stats, workload schema, standalone simulator & worker isolation)
python -m unittest discover -s phase2/phase2a/tests -t . -v
```

---

## Validation Status

- **Automated tests:** `225` passing (`132` Phase 0 + `84` Phase 1 + `9` Phase 2A), including 1,000-frame and 9,999-frame virtual-clock endurance checks.
- **Physical Sony A7 II hardware validation:** **16/16 checks verified** on `ILCE-7M2` (`Smart Remote Control SR/4.30 __SAK__`, API `2.1.4`) — including 1/100 s (`111 ms` snapshot RTT, `199 ms` per-frame comm overhead), 30 s LENR-off (`5` normal-path API requests, `IDLE + actTakePicture` post-save), Wi-Fi disconnect during exposure (`AMBIGUOUS`, `0` duplicates on SD card), missing SD card (`0` shutter calls, immediate user notification), UDN identity match across reconnects, and manual camera menu interruption. See [phase1-implementation-notes.md](docs/architecture/phase1-implementation-notes.md).
- **Phase 2A Python performance baseline:** Pure engine compute is **`0.082 ms` p50/frame** (`0.13 s` CPU / 1,000 frames; `1.30 s` CPU / 9,999 frames), loopback HTTP adds **`+4.34 ms`/frame** across 2 RPCs, and 9,999-frame peak RSS is **`64.3 MiB`**. See [phase2a-python-baseline.md](docs/benchmarks/phase2a-python-baseline.md).
