# Reticle — Implementation & Validation Notes

> **Repository note:** On `main`, the production engine and Sony protocol adapter are consolidated under `engine/`, `protocol/`, `recorder.py`, and `run.py`. The original phase-wise development tree (`phase0/`, `phase1/`, `phase2/`), automated test suites, offline simulators, and hardware validation scripts remain preserved on the `dev` branch.

## Module Responsibilities

The capture engine under `engine/` enforces strict separation of concerns (requirement NFR 6) and delegates Sony JSON-RPC transport, SSDP discovery, UPnP descriptor parsing, and event flattening to `protocol/`, with JSONL session logging in `recorder.py`:

| Module | Responsibility |
| --- | --- |
| `engine/state.py` | Explicit state enums and transition tables for all five diagrams (`01`–`05`); raises `IllegalTransition` on undeclared transitions. |
| `engine/policy.py` | Specification hard limits (validated to never loosen) and documented operational tunables. |
| `engine/clock.py` | Monotonic clock protocol (`MonotonicClock` in production, `FakeClock` in tests on `dev`). |
| `engine/camera.py` | Sole Sony protocol boundary (`SonyCameraLink`), error classification, identity matching, contradiction detection. |
| `engine/frame.py` | Logical frame lifecycle (`PENDING` -> `ACKNOWLEDGED` / `FAILED` / `AMBIGUOUS`) and non-resettable 3-shutter / 20-API budgets. |
| `engine/engine.py` | Capture engine (`UNKNOWN`, `IDLE`, `CAPTURING`, `WAITING_READY`), single-transaction lock, 40403 exposure-aware await, capped exponential backoff. |
| `engine/scheduler.py` | Interval (monotonic start-to-start, no catch-up bursts, rebase) and immediate (`<= 5` pending queue) scheduling. |
| `engine/recovery.py` | Bounded recovery (`<= 3` attempts within 60 s), cached-endpoint-first + SSDP rediscovery, identity + readiness verification, `AWAITING_USER` suspension. |
| `engine/session.py` | Session orchestration (`INITIALIZING`, `RUNNING`, `SUSPENDED`, `COMPLETED`, `TERMINATED`), safe shutdown, bounded summary. |
| `protocol/*.py` | Sony ScalarWebAPI transport (`rpc.py`), method adapter (`sony.py`), event flattening (`events.py`), SSDP discovery (`ssdp.py`, `net.py`), UPnP descriptor parser (`descriptor.py`). |
| `recorder.py` | Append-only JSONL session and RPC evidence logger. |
| `run.py` | CLI entrypoint for interval and immediate capture sessions. |

## Edge-Case & Design Decisions

1. **Error code classification (`camera.py`)**:
   - `40403` -> `STILL_CAPTURING` (normal long-exposure path).
   - `7`, `51` (diagram 06), `40400`, `40401` -> `DEFINITIVE_RETRYABLE` (shutter not released; safe to retry after `UNKNOWN` -> `IDLE`).
   - `3..6`, `8..15`, `401`, `403` -> `DEFINITIVE_NON_RETRYABLE` (finalize `FAILED`).
   - Transport errors, timeouts, HTTP non-200, and generic/unknown codes (`1`, `2`, etc.) -> `AMBIGUOUS` (never retrigger).
2. **Post-40403 `awaitTakePicture` faults**: Once `actTakePicture` returns `40403`, the shutter has already fired; any non-`40403` error, timeout, or budget exhaustion during `awaitTakePicture` finalizes the frame as `AMBIGUOUS` (never retrigger).
3. **Post-ACK readiness faults (req 1.4.6)**: `LogicalFrame.acknowledge()` is called immediately upon capture acknowledgement, before `WAITING_READY` polling begins. A subsequent timeout, disconnect, contradictory status, or 20-call budget exhaustion in `WAITING_READY` records a diagnostic note and triggers recovery via `UNKNOWN` without invalidating `ACKNOWLEDGED`.
4. **Exposure-aware capture deadline & immediate-40403 pacing**: `30.0 s + 2.5 * exposure_s` (defaults to `30.0 s` exposure if unknown), accommodating long-exposure noise reduction (LENR) while handling a normal 30 s exposure (LENR disabled) within at most 5 normal-path API requests (NFR 3). If `awaitTakePicture` returns `40403` rapidly (`< 0.5 s`, non-blocking), `Policy.await_40403_pace` sleeps with exposure-aware backoff and a budget-preservation floor so the 20-call frame API budget is not prematurely exhausted.
5. **Strict 60 s deadlines across blocking I/O**: Both `WAITING_READY` (`engine.py`) and `RecoveryManager` (`recovery.py`) cap every blocking network operation timeout to `remaining = deadline - clock.now()`, skip subsequent probes/rediscovery once expired, and reject late completions if a blocking call overshoots 60 s.
6. **Critical storage overrides readiness**: `CameraSnapshot.is_ready_for_capture` requires `critical_intervention_reason is None`. Both Phase 0 simulator `storageInformation` (`status`) and real Sony `getEvent` `storageInformation` payloads — including the A7 II nested array at `result[10]` (`[{"type": "storageInformation", "storageID": "No Media", "recordTarget": true, "numberOfRecordableImages": -1}]`) — override `IDLE + actTakePicture` and trigger immediate user suspension without triggering the shutter.
7. **Post-cancellation shutter guard**: `cancel_event` is checked before transaction entry, after stale readiness refresh, before shutter admission, inside recovery probes, and before frame retry loops so cancellation never admits another shutter.
8. **Device-specific camera identity**: `CameraIdentity` extracts UPnP `<UDN>` / `<serialNumber>` and SSDP `USN` alongside `protocol/descriptor.py`. On the reference A7 II (`ILCE-7M2`), `UDN` (`uuid:000000001000-1010-8000-9E50D15C5474`) matches across Wi-Fi reconnections. When stable device IDs are present, they must match across IP changes; downgrading from a stable ID to missing ID is rejected; without a stable ID, a different endpoint with the same model is never silently accepted.
9. **Pre-session RAW capture validation (NFR 9)**: `CaptureSession` validates/enforces RAW (`getAvailableStillQuality` / `setStillQuality` + readback / `getStillQuality` / `getEvent`) before `INITIALIZING -> RUNNING`. Because measured Sony A7 II (`Smart Remote Control SR/4.30`) firmware does not expose `stillQuality` over the API, sessions refuse to start unless RAW is explicitly confirmed on-camera (`raw_confirmed_on_camera=True` / `--raw-confirmed`), or `--allow-non-raw` is passed.
10. **Post-`startRecMode` readiness settling**: Real A7 II hardware takes ~1–2 s after `startRecMode` returns `ok` to transition from `NotReady` through intermediate `IDLE (nApi=29, actTakePicture=False)` to full `IDLE (nApi=68, actTakePicture=True)`. Both session initialization and `RecoveryManager` run a bounded settle poll (`rec_mode_settle_timeout_s = 4.0 s`, `interval = 0.4 s`) strictly inside the existing attempt and 60 s recovery deadline, without starting a new recovery attempt or resetting frame budgets.
11. **Bounded memory & complete API accounting**: `MemoryTrace(limit=...)` and `CaptureSession` failure records (`max_failure_records=2000`) use bounded `deque`s; `on_frame_completed` and `SessionSummary.max_api_requests_per_frame` capture full per-frame API consumption including post-ACK `WAITING_READY` polling.

## Validation Boundary: Simulated vs. Physical Hardware

### Validated offline (deterministic & HTTP simulator)
- All 5 state machine transition tables and illegal-transition guards.
- Logical frame budgets (3 shutter attempts, 20 API calls, non-resettable across recovery).
- Short and 30 s long-exposure capture paths (`<= 5` normal-path API requests for 30 s exposure with LENR disabled), plus exposure-aware pacing on repeated immediate `40403` responses.
- Stale readiness refresh (> 500 ms), contradictory camera state, capped exponential backoff (0.25 s -> 4.0 s, strict 60 s deadline including blocking I/O).
- Interval monotonic cadence, overrun slot-skipping without bursts, post-recovery rebase, immediate 5-item queue bound.
- Cached-endpoint-first recovery, SSDP rediscovery with device-specific `UDN`/`USN`/`serialNumber` matching, 3-attempt / strict 60 s window, bounded post-`startRecMode` settling, recorded A7 II nested `No Media` critical storage intervention, user reconnect/terminate, and mid-session / mid-refresh / mid-recovery cancellation.
- 1,000-frame consecutive endurance sessions (interval with injected faults + immediate, measuring full post-ACK per-frame API calls) and real HTTP integration against `phase0/reticle0/sim.py`.

### Physical Sony A7 II Hardware Validation (`artifacts/phase1-hw-20261226-180805/` & `artifacts/phase1-hw-20261226-223634/`)

Validated on physical **Sony ILCE-7M2** (`Smart Remote Control SR/4.30 __SAK__`, API `2.1.4`, UDN `uuid:000000001000-1010-8000-9E50D15C5474`) — **16/16 Phase 1 hardware checklist items verified**:

- **Initial run (`artifacts/phase1-hw-20261226-180805/`)**:
  - `01-raw-gate`: blocked start with 0 shutters without explicit on-camera RAW confirmation (`UNSUPPORTED_BY_API`).
  - `02-short-exposure` (`1/100 s`): `ACKNOWLEDGED` in 2 API calls; post-save `IDLE + actTakePicture=True`.
    - **Snapshot RTT**: `111.1 ms` (`112.0 ms` wall-clock).
    - **Per-frame communication overhead** (excluding `actTakePicture` exposure/processing/saving): `198.9 ms` (`< 1 s` target).
    - **One-time session init communication overhead**: `683.8 ms` (`< 1 s`).
    - **Total communication overhead** (session init + frame): `882.7 ms` (`< 1 s`).
  - `04-immediate-5`: 5/5 `ACKNOWLEDGED` (`_DSC2232`–`_DSC2236`), max 3 API calls/frame.
  - `05-interval-longer` (`3 x 8 s @ 1/100 s`): 3/3 `ACKNOWLEDGED`, dispatch gaps `8.008 s` and `8.001 s` (`missed=0`, `late=0`).
  - `06-interval-shorter` (`3 x 3 s @ 5 s`): 3/3 `ACKNOWLEDGED`, 7 missed slots skipped with zero catch-up bursts (`13.954 s`, `14.051 s`).
  - `07-cancel-waiting` & `08-cancel-during-exposure`: clean `TERMINATED`, zero extra shutter admitted (`take_calls=1`).
  - `09-wifi-drop-idle`: detected `WinError 10065`, recovered across reconnect, verified matching `UDN`, F0002 `ACKNOWLEDGED`.
  - `10-wifi-drop-exposure`: Wi-Fi dropped mid-15 s exposure -> F0001 finalized `AMBIGUOUS` (`shutter_attempts=1`, never retriggered) -> auto-recovered, verified matching `UDN`, rebased schedule, F0002 `ACKNOWLEDGED`.
  - `12-manual-operation`: camera MENU temporarily hid `actTakePicture` (`nApi: 68 -> 53`) while `IDLE`; Reticle paused, recovered automatically upon exiting MENU, rebased, and completed remaining frames.
  - `13-sd-card-arw-check`: confirmed actual `.ARW` files on SD card and zero duplicate capture from Test 10 (2 × 15 s files, 2 min apart).
- **Targeted retest after Bug #1 & Bug #2 fixes (`artifacts/phase1-hw-20261226-223634/`)**:
  - `00-ssdp-pair` (**PASS**): post-`startRecMode` settling observed the A7 II transition (`NotReady (10)` -> `IDLE (28)` ×3 -> `IDLE (35)` -> `IDLE (66, actTakePicture=True)` in `2.34 s`), verifying `storage_status="Normal"` and matching `UDN`.
  - `03-long-exposure-30s` with **LENR disabled** (**PASS** under revised NFR 3 `<= 5`): `34.7 s` total (`_DSC2253`), `IDLE + actTakePicture=True` after saving, **5 normal-path API requests** (3 capture calls: `actTakePicture` 15.1 s -> `40403`, `awaitTakePicture` 15.0 s -> `40403`, `awaitTakePicture` 4.6 s -> `ACK`; plus 2 `WAITING_READY` `getEvent` calls because the immediate post-ACK poll at `+0.8 ms` observed a transient `StillCapturing` before settling to `IDLE` 250 ms later). With the current immediate-first-poll `WAITING_READY` strategy, normal 30 s LENR-off exposures observe **4–5 API requests** depending on post-ACK state transition timing (5 is the observed count with immediate polling, not claimed as an unavoidable firmware minimum; immediate polling is retained to keep short-exposure overhead low). With LENR enabled (`67.8 s`), the capture completed cleanly in 6 API requests within the exposure-aware deadline.
  - `11-remove-sd-card` (**PASS**): nested `result[10]` `storageInformation` (`storageID: "No Media"`) overrode `IDLE + actTakePicture=True`, transitioned `INITIALIZING -> SUSPENDED` / `AWAITING_USER` (`critical=True`) with **`0` shutter calls** before card reinsertion, then verified `Memory Card 1` after reinsertion and completed `1/1 ACKNOWLEDGED`.
- **Deferred (intentionally not run on hardware)**: 1,000-frame physical astro endurance, 9,999-frame limit, SD card full condition, other Sony bodies, multi-hour battery/thermal behavior.
