Reticle — Phase 1 Requirements Specification
Version: 1.0
Status: Behavioural design complete; implementation and validation pending
Scope: Reliable Wi-Fi-based remote capture and interval photography for the Sony A7 II.
1. Functional requirements
1.1 Capture engine
1. Reticle shall maintain four capture states: UNKNOWN, IDLE, CAPTURING and WAITING_READY.
2. The system shall initialize in the UNKNOWN state.
3. A capture shall be initiated only when the camera is idle and actTakePicture is available.
4. Only one capture transaction shall be active at any given time.
5. The CAPTURING state shall encompass exposure, processing and image saving.
6. Following successful capture acknowledgement, the engine shall wait for camera readiness before accepting another capture.
7. Readiness verification shall use adaptive, bounded polling and a maximum waiting period of 60 seconds.
8. Stale or contradictory camera-state information shall trigger readiness revalidation.
1.2 Capture scheduling
1. Reticle shall support interval-based and immediate capture modes.
2. Interval scheduling shall use a monotonic clock to prevent timing drift.
3. Immediate mode shall maintain an internal queue of at most five pending capture requests, excluding the active capture.
4. Interval mode shall permit at most one pending capture request.
5. Missed intervals shall not generate accumulated bursts of captures.
6. Following recovery, the schedule shall be rebased while preserving the remaining logical capture count, rather than attempting to reproduce missed timestamps.
7. Scheduling shall be suspended during recovery, user intervention and termination.
1.3 Failure handling and recovery
1. Reticle shall attempt automatic recovery from recoverable camera and communication failures.
2. Automatic recovery shall be limited to three attempts within 60 seconds.
3. A logical frame shall have a maximum of three shutter attempts and a cumulative budget of 20 API requests.
4. Exhausted frame budgets shall never be reset during recovery.
5. Definitively rejected captures may be retried after readiness has been re-established through UNKNOWN.
6. Captures with ambiguous outcomes shall not be automatically retriggered.
7. Endpoint recovery shall prioritize the previously known endpoint, followed by camera rediscovery if required.
8. Reticle shall notify the user when all applicable recovery mechanisms have failed.
9. Failures requiring physical intervention shall suspend execution until the user authorizes reconnection or termination.
10. Recovery shall verify camera identity and readiness before resuming capture.
1.4 Session and frame management
1. Reticle shall support sessions of up to 9,999 logical frames.
2. Every logical frame shall have a unique identifier.
3. Each finalized frame shall have exactly one outcome: ACKNOWLEDGED, FAILED or AMBIGUOUS.
4. All finalized outcomes shall contribute to the requested session count, regardless of success.
5. Retries shall retain the original logical frame identifier.
6. A successfully acknowledged capture shall not be invalidated by a subsequent readiness failure.
7. Session termination shall prevent further captures and safely resolve any active transaction.
8. Reticle shall provide a final session summary containing capture outcomes, retries and encountered failures.
2. Non-functional requirements
1. Reliability: Support endurance testing across at least 1,000 consecutive logical capture requests.
2. Performance: Target communication overhead below one second, excluding camera exposure, processing and saving.
3. Efficiency: Handle a 30-second exposure (with in-camera long-exposure noise reduction disabled) within at most five normal-path API requests.
4. Correctness: Prevent unintended duplicate captures and overlapping capture transactions.
5. Resource management: Bound request queues, retry budgets and automatic recovery durations.
6. Maintainability: Separate capture execution, scheduling, recovery and session management responsibilities.
7. Observability: Record frame identifiers, state transitions, request timings, retries and failure outcomes.
8. Testability: Support deterministic testing of normal operation, timeouts, disconnections and recovery scenarios.
9. Compatibility: Support RAW capture on the Sony A7 II as the initial reference hardware.
The numerical performance and endurance targets are acceptance criteria, not yet claims of measured performance.