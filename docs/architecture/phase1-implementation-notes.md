# Reticle Phase 1 — Implementation & Validation Notes

## Module Responsibilities

Phase 1 is implemented under `phase1/engine/` with strict separation of concerns
(requirement NFR 6) and reuses `phase0/reticle0` for Sony JSON-RPC transport,
SSDP discovery, UPnP descriptor parsing, event flattening, and JSONL recording:

| Module | Responsibility |
| --- | --- |
| `phase1/engine/state.py` | Explicit state enums and transition tables for all five diagrams (`01`–`05`); raises `IllegalTransition` on undeclared transitions. |
| `phase1/engine/policy.py` | Specification hard limits (validated to never loosen) and documented operational tunables. |
| `phase1/engine/clock.py` | Monotonic clock protocol (`MonotonicClock` in production, `FakeClock` in tests). |
| `phase1/engine/camera.py` | Sole Sony protocol boundary (`SonyCameraLink`), error classification, identity matching, contradiction detection. |
| `phase1/engine/frame.py` | Logical frame lifecycle (`PENDING` -> `ACKNOWLEDGED` / `FAILED` / `AMBIGUOUS`) and non-resettable 3-shutter / 20-API budgets. |
| `phase1/engine/engine.py` | Capture engine (`UNKNOWN`, `IDLE`, `CAPTURING`, `WAITING_READY`), single-transaction lock, 40403 exposure-aware await, capped exponential backoff. |
| `phase1/engine/scheduler.py` | Interval (monotonic start-to-start, no catch-up bursts, rebase) and immediate (`<= 5` pending queue) scheduling. |
| `phase1/engine/recovery.py` | Bounded recovery (`<= 3` attempts within 60 s), cached-endpoint-first + SSDP rediscovery, identity + readiness verification, `AWAITING_USER` suspension. |
| `phase1/engine/session.py` | Session orchestration (`INITIALIZING`, `RUNNING`, `SUSPENDED`, `COMPLETED`, `TERMINATED`), safe shutdown, bounded summary. |
| `phase1/run.py` | CLI entrypoint for interval/immediate sessions. |

## Edge-Case & Design Decisions

1. **Error code classification (`camera.py`)**:
   - `40403` -> `STILL_CAPTURING` (normal long-exposure path).
   - `7`, `51` (diagram 06), `40400`, `40401` -> `DEFINITIVE_RETRYABLE` (shutter not released; safe to retry after `UNKNOWN` -> `IDLE`).
   - `3..6`, `8..15`, `401`, `403` -> `DEFINITIVE_NON_RETRYABLE` (finalize `FAILED`).
   - Transport errors, timeouts, HTTP non-200, and generic/unknown codes (`1`, `2`, etc.) -> `AMBIGUOUS` (never retrigger).
2. **Post-40403 `awaitTakePicture` faults**: Once `actTakePicture` returns `40403`, the shutter has already fired; any non-`40403` error, timeout, or budget exhaustion during `awaitTakePicture` finalizes the frame as `AMBIGUOUS` (never retrigger).
3. **Post-ACK readiness faults (req 1.4.6)**: `LogicalFrame.acknowledge()` is called immediately upon capture acknowledgement, before `WAITING_READY` polling begins. A subsequent timeout, disconnect, contradictory status, or 20-call budget exhaustion in `WAITING_READY` records a diagnostic note and triggers recovery via `UNKNOWN` without invalidating `ACKNOWLEDGED`.
4. **Exposure-aware capture deadline & immediate-40403 pacing**: `30.0 s + 2.5 * exposure_s` (defaults to `30.0 s` exposure if unknown), accommodating long-exposure noise reduction (LENR) while keeping a 30 s normal-path exposure under 5 API calls. If `awaitTakePicture` returns `40403` rapidly (`< 0.5 s`, non-blocking), `Policy.await_40403_pace` sleeps with exposure-aware backoff and a budget-preservation floor so the 20-call frame API budget is not prematurely exhausted.
5. **Strict 60 s deadlines across blocking I/O**: Both `WAITING_READY` (`engine.py`) and `RecoveryManager` (`recovery.py`) cap every blocking network operation timeout to `remaining = deadline - clock.now()`, skip subsequent probes/rediscovery once expired, and reject late completions if a blocking call overshoots 60 s.
6. **Critical storage overrides readiness**: `CameraSnapshot.is_ready_for_capture` requires `critical_intervention_reason is None`. Both Phase 0 simulator `storageInformation` (`status`) and real Sony `storageInformation` (`storageID == "No Media"`, `recordTarget == False`, `numberOfRecordableImages == 0`) override `IDLE + actTakePicture` and trigger immediate user suspension.
7. **Post-cancellation shutter guard**: `cancel_event` is checked before transaction entry, after stale readiness refresh, before shutter admission, inside recovery probes, and before frame retry loops so cancellation never admits another shutter.
8. **Device-specific camera identity**: `CameraIdentity` extracts UPnP `<UDN>` / `<serialNumber>` and SSDP `USN` without modifying `phase0/reticle0/descriptor.py`. When stable device IDs are present, they must match across IP changes; downgrading from a stable ID to missing ID is rejected; without a stable ID, a different endpoint with the same model is never silently accepted.
9. **Pre-session RAW capture validation (NFR 9)**: `CaptureSession` validates/enforces RAW (`getAvailableStillQuality` / `setStillQuality` + readback / `getStillQuality` / `getEvent`) before `INITIALIZING -> RUNNING`. Because measured Sony A7 II (`Smart Remote Control SR/4.30`) firmware does not expose `stillQuality` over the API, sessions refuse to start unless RAW is explicitly confirmed on-camera (`raw_confirmed_on_camera=True` / `--raw-confirmed`), or `--allow-non-raw` is passed.
10. **Bounded memory & complete API accounting**: `MemoryTrace(limit=...)` and `CaptureSession` failure records (`max_failure_records=2000`) use bounded `deque`s; `on_frame_completed` and `SessionSummary.max_api_requests_per_frame` capture full per-frame API consumption including post-ACK `WAITING_READY` polling.

## Validation Boundary: Simulated vs. Physical Hardware

### Validated offline (deterministic & HTTP simulator)
- All 5 state machine transition tables and illegal-transition guards.
- Logical frame budgets (3 shutter attempts, 20 API calls, non-resettable across recovery).
- Short and 30 s long-exposure capture paths (`< 5` normal-path API calls for 30 s exposure).
- Stale readiness refresh (> 500 ms), contradictory camera state, capped exponential backoff (0.25 s -> 4.0 s, 60 s timeout).
- Interval monotonic cadence, overrun slot-skipping without bursts, post-recovery rebase, immediate 5-item queue bound.
- Cached-endpoint-first recovery, SSDP rediscovery with camera identity matching, 3-attempt / 60 s exhaustion, critical storage intervention, user reconnect/terminate, and mid-session cancellation.
- 1,000-frame consecutive endurance sessions (interval with injected faults + immediate) and real HTTP integration against `phase0/reticle0/sim.py`.

### Remaining physical Sony A7 II hardware validation (not run; camera disconnected)
1. Real RAW (`ARW` / `ARW+JPG`) capture verification on SD card across short and 30 s exposures.
2. Live measurement of communication overhead (`< 1 s` target excluding exposure/processing/saving) over DIRECT- Wi-Fi.
3. Live 30 s exposure API request count (`< 5` target) and `WAITING_READY` transition timing after `StillCapturing` / `StillSaving`.
4. Physical Wi-Fi drop & reconnect recovery test (cached endpoint and SSDP rediscovery) and SD card removal (`No Media`) critical intervention test.
5. Physical endurance run on battery/AC power with real A7 II firmware.
