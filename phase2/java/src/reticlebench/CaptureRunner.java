package reticlebench;

import java.lang.management.ManagementFactory;
import java.lang.management.MemoryMXBean;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Deque;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.locks.ReentrantLock;
import java.util.function.Consumer;
import reticlebench.CameraLinks.CameraLink;
import reticlebench.CameraLinks.IdentityResult;
import reticlebench.CameraLinks.InProcessCameraLink;
import reticlebench.CameraLinks.RecModeResult;
import reticlebench.CameraLinks.TimedCameraLink;
import reticlebench.CameraLinks.TimedClock;
import reticlebench.CameraLinks.WakeSignal;
import reticlebench.SonyProtocol.CameraIdentity;
import reticlebench.SonyProtocol.CameraSnapshot;
import reticlebench.SonyProtocol.ShutterCallOutcome;
import reticlebench.SonyProtocol.ShutterResponse;
import reticlebench.StateMachines.EngineState;
import reticlebench.StateMachines.FrameState;
import reticlebench.StateMachines.LogicalFrame;
import reticlebench.StateMachines.Policy;
import reticlebench.StateMachines.RecoveryState;
import reticlebench.StateMachines.SchedulerMode;
import reticlebench.StateMachines.SchedulerState;
import reticlebench.StateMachines.SessionState;
import reticlebench.StateMachines.StateMachine;
import reticlebench.StateMachines.TraceObserver;

/**
 * Minimal equivalent Phase 1 capture engine, monotonic scheduler, bounded
 * recovery manager, and session orchestrator for empirical Python-vs-Java
 * performance benchmarking.
 */
public final class CaptureRunner {

    private static final MemoryMXBean MEMORY_BEAN = ManagementFactory.getMemoryMXBean();

    private CaptureRunner() {}

    // --------------------------------------------------- Workload specification

    public record SimSpec(
            double networkLatencyMs,
            double exposureMs,
            double processingMs,
            int readyBusyPolls,
            int disconnectEveryNFrames,
            double disconnectDurationMs,
            boolean useLongExposure40403,
            String shutterSpeed) {

        @SuppressWarnings("unchecked")
        public static SimSpec fromMap(Map<String, Object> m) {
            return new SimSpec(
                    num(m.get("network_latency_ms"), 0.0),
                    num(m.get("exposure_ms"), 0.0),
                    num(m.get("processing_ms"), 0.0),
                    (int) num(m.get("ready_busy_polls"), 0.0),
                    (int) num(m.get("disconnect_every_n_frames"), 0.0),
                    num(m.get("disconnect_duration_ms"), 0.0),
                    Boolean.TRUE.equals(m.get("use_long_exposure_40403")),
                    m.get("shutter_speed") instanceof String s ? s : "1/100");
        }
    }

    public record WorkloadSpec(
            String workloadId,
            String title,
            String category,
            String transport,
            String mode,
            int targetFrames,
            Double intervalS,
            SimSpec sim,
            String cancelMode,
            double cancelDelayMs,
            double[] recoveryAttemptDelaysS,
            int memorySampleEvery) {

        @SuppressWarnings("unchecked")
        public static WorkloadSpec fromMap(Map<String, Object> m) {
            double[] delays = new double[]{0.0, 0.25, 0.5};
            if (m.get("recovery_attempt_delays_s") instanceof List<?> list && !list.isEmpty()) {
                delays = new double[list.size()];
                for (int i = 0; i < list.size(); i++) {
                    delays[i] = num(list.get(i), 0.25);
                }
            }
            Double intervalS = m.get("interval_s") instanceof Number n ? n.doubleValue() : null;
            Map<String, Object> simMap = m.get("sim") instanceof Map<?, ?> sm
                    ? (Map<String, Object>) sm
                    : Collections.emptyMap();
            return new WorkloadSpec(
                    String.valueOf(m.get("workload_id")),
                    String.valueOf(m.getOrDefault("title", "")),
                    String.valueOf(m.getOrDefault("category", "endurance")),
                    String.valueOf(m.getOrDefault("transport", "http")),
                    String.valueOf(m.getOrDefault("mode", "IMMEDIATE")),
                    (int) num(m.get("target_frames"), 1.0),
                    intervalS,
                    SimSpec.fromMap(simMap),
                    String.valueOf(m.getOrDefault("cancel_mode", "none")),
                    num(m.get("cancel_delay_ms"), 0.0),
                    delays,
                    (int) num(m.get("memory_sample_every"), 100.0));
        }

        public WorkloadSpec forWarmup(int frames) {
            return new WorkloadSpec(
                    workloadId + "-warmup",
                    title,
                    category,
                    transport,
                    "IMMEDIATE",
                    frames,
                    null,
                    new SimSpec(0.0, 0.0, 0.0, 0, 0, 0.0, false, "1/100"),
                    "none",
                    0.0,
                    recoveryAttemptDelaysS,
                    0);
        }
    }

    // --------------------------------------------------- CaptureEngine (diagram 01)

    public record CaptureStepResult(
            String frameId,
            FrameState frameState,
            EngineState engineState,
            boolean needsRecovery,
            boolean retryableRejection,
            String criticalIntervention,
            String reason) {}

    public static final class CaptureEngine {
        private final CameraLink camera;
        private final Policy policy;
        private final TimedClock clock;
        private final StateMachine<EngineState> sm;
        private final ReentrantLock txLock = new ReentrantLock();
        private LogicalFrame activeFrame = null;
        private Double readinessVerifiedAtS = null;
        private Double lastExposureS = null;

        public CaptureEngine(CameraLink camera, Policy policy, TimedClock clock, TraceObserver observer) {
            this.camera = camera;
            this.policy = policy;
            this.clock = clock;
            this.sm = new StateMachine<>("engine", EngineState.UNKNOWN, StateMachines.ENGINE_TRANSITIONS, observer);
        }

        public EngineState state() {
            return sm.state();
        }

        public boolean isReadinessFresh() {
            if (sm.state() != EngineState.IDLE || readinessVerifiedAtS == null) {
                return false;
            }
            double age = clock.now() - readinessVerifiedAtS;
            return age >= 0.0 && age <= policy.readinessFreshnessS;
        }

        public boolean confirmReadiness(CameraSnapshot snap, String reason) {
            if (snap.isReadyForCapture()) {
                if (snap.exposureS != null) {
                    lastExposureS = snap.exposureS;
                }
                readinessVerifiedAtS = clock.now();
                sm.transition(EngineState.IDLE, reason);
                return true;
            }
            readinessVerifiedAtS = null;
            if (sm.state() == EngineState.IDLE || sm.state() == EngineState.UNKNOWN) {
                sm.transition(EngineState.UNKNOWN, "readiness lost");
            }
            return false;
        }

        public CameraSnapshot verifyReadiness(String reason, double timeoutS) {
            CameraSnapshot snap = camera.readSnapshot(timeoutS);
            confirmReadiness(snap, reason);
            return snap;
        }

        public void markUnknown(String reason) {
            readinessVerifiedAtS = null;
            if (sm.state() == EngineState.UNKNOWN || sm.state() == EngineState.IDLE) {
                sm.transition(EngineState.UNKNOWN, reason);
            }
        }

        public CaptureStepResult executeCapture(
                LogicalFrame frame,
                Consumer<LogicalFrame> onAcknowledged,
                WakeSignal cancelSignal) {
            if (!txLock.tryLock()) {
                throw new IllegalStateException("capture transaction already active");
            }
            try {
                activeFrame = frame;
                return runTransaction(frame, onAcknowledged, cancelSignal);
            } finally {
                activeFrame = null;
                txLock.unlock();
            }
        }

        private CaptureStepResult runTransaction(
                LogicalFrame frame,
                Consumer<LogicalFrame> onAcknowledged,
                WakeSignal cancelSignal) {
            if (cancelSignal != null && cancelSignal.isSet()) {
                return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), false, false, null, "cancelled");
            }
            if (sm.state() != EngineState.IDLE) {
                return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), true, false, null, "engine not IDLE");
            }
            if (!frame.canAttemptShutter()) {
                if (frame.state() == FrameState.PENDING) {
                    frame.fail("frame budget exhausted before shutter");
                }
                return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), false, false, null, "budget exhausted");
            }

            if (!isReadinessFresh()) {
                if (frame.remainingApiRequests() < 2) {
                    frame.fail("insufficient API budget for refresh + shutter");
                    return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), false, false, null, "budget insufficient");
                }
                frame.consumeApiRequest();
                CameraSnapshot snap = camera.readSnapshot(policy.statusTimeoutS);
                if (!confirmReadiness(snap, "refresh stale readiness")) {
                    return new CaptureStepResult(
                            frame.frameId, frame.state(), sm.state(), true, false,
                            snap.criticalInterventionReason(),
                            snap.transportError != null ? snap.transportError : "readiness lost");
                }
                if (cancelSignal != null && cancelSignal.isSet()) {
                    return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), false, false, null, "cancelled during refresh");
                }
            }

            if (cancelSignal != null && cancelSignal.isSet()) {
                return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), false, false, null, "cancelled before shutter");
            }

            readinessVerifiedAtS = null;
            frame.consumeShutterAttempt();
            sm.transition(EngineState.CAPTURING, "valid trigger + fresh readiness");

            double started = clock.now();
            double captureDeadline = started + policy.captureDeadlineS(lastExposureS);
            double actTimeout = Math.min(40.0, Math.max(1.0, captureDeadline - clock.now()));
            ShutterResponse act = camera.takePicture(actTimeout);

            return switch (act.outcome()) {
                case ACKNOWLEDGED -> handleAcknowledged(frame, act.postviewUrls(), onAcknowledged, cancelSignal);
                case LONG_EXPOSURE -> handleLongExposure(frame, captureDeadline, onAcknowledged, cancelSignal);
                case DEFINITIVE_RETRYABLE -> {
                    sm.transition(EngineState.UNKNOWN, "retryable rejection");
                    if (!frame.canAttemptShutter()) {
                        frame.fail("retryable rejection exhausted");
                        yield new CaptureStepResult(frame.frameId, frame.state(), sm.state(), true, false, null, "retryable exhausted");
                    }
                    yield new CaptureStepResult(frame.frameId, frame.state(), sm.state(), true, true, null, "retryable rejection");
                }
                case NON_RETRYABLE -> {
                    frame.fail("non-retryable error " + act.errorCode());
                    sm.transition(EngineState.UNKNOWN, "non-retryable error");
                    yield new CaptureStepResult(frame.frameId, frame.state(), sm.state(), true, false, null, "non-retryable");
                }
                case AMBIGUOUS -> {
                    frame.markAmbiguous(act.transportError() != null ? act.transportError() : "ambiguous shutter response");
                    sm.transition(EngineState.UNKNOWN, "ambiguous outcome");
                    yield new CaptureStepResult(frame.frameId, frame.state(), sm.state(), true, false, null, "ambiguous");
                }
            };
        }

        private CaptureStepResult handleLongExposure(
                LogicalFrame frame,
                double captureDeadline,
                Consumer<LogicalFrame> onAcknowledged,
                WakeSignal cancelSignal) {
            int immediate40403Count = 0;
            while (true) {
                double remaining = captureDeadline - clock.now();
                if (remaining <= 0.0) {
                    frame.markAmbiguous("capture deadline expired during 40403");
                    sm.transition(EngineState.UNKNOWN, "capture deadline expired");
                    return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), true, false, null, "deadline expired");
                }
                if (frame.remainingApiRequests() < 1) {
                    frame.markAmbiguous("API budget exhausted during long exposure");
                    sm.transition(EngineState.UNKNOWN, "API budget exhausted");
                    return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), true, false, null, "budget exhausted");
                }
                frame.consumeApiRequest();
                double tBefore = clock.now();
                ShutterResponse resp = camera.awaitPicture(Math.min(60.0, Math.max(1.0, remaining)));
                double callElapsed = clock.now() - tBefore;

                if (resp.outcome() == ShutterCallOutcome.ACKNOWLEDGED) {
                    return handleAcknowledged(frame, resp.postviewUrls(), onAcknowledged, cancelSignal);
                }
                if (resp.outcome() == ShutterCallOutcome.LONG_EXPOSURE) {
                    if (cancelSignal != null && cancelSignal.isSet()) {
                        frame.markAmbiguous("cancelled while exposure still running");
                        sm.transition(EngineState.UNKNOWN, "cancelled during 40403");
                        return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), false, false, null, "cancelled during long exposure");
                    }
                    sm.transition(EngineState.CAPTURING, "40403 exposure ongoing");
                    if (callElapsed < 0.25) {
                        immediate40403Count++;
                        double pace = Math.min(policy.await40403PaceS(lastExposureS, immediate40403Count), Math.max(0.0, captureDeadline - clock.now()));
                        if (pace > 0.0) {
                            clock.sleep(pace, cancelSignal);
                            if (cancelSignal != null && cancelSignal.isSet()) {
                                frame.markAmbiguous("cancelled while exposure still running");
                                sm.transition(EngineState.UNKNOWN, "cancelled during 40403");
                                return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), false, false, null, "cancelled during long exposure");
                            }
                        }
                    } else {
                        immediate40403Count = 0;
                    }
                    continue;
                }
                frame.markAmbiguous(resp.transportError() != null ? resp.transportError() : "ambiguous awaitTakePicture");
                sm.transition(EngineState.UNKNOWN, "awaitTakePicture fault");
                return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), true, false, null, "awaitTakePicture fault");
            }
        }

        private CaptureStepResult handleAcknowledged(
                LogicalFrame frame,
                List<String> postviewUrls,
                Consumer<LogicalFrame> onAcknowledged,
                WakeSignal cancelSignal) {
            frame.acknowledge(postviewUrls);
            if (onAcknowledged != null) {
                onAcknowledged.accept(frame);
            }
            sm.transition(EngineState.WAITING_READY, "capture acknowledged");

            if (cancelSignal != null && cancelSignal.isSet()) {
                sm.transition(EngineState.UNKNOWN, "cancelled after ACK");
                return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), false, false, null, "cancelled after ACK");
            }

            double waitDeadline = clock.now() + policy.waitingReadyMaxS;
            int backoffIdx = 0;
            while (true) {
                if (cancelSignal != null && cancelSignal.isSet()) {
                    sm.transition(EngineState.UNKNOWN, "cancelled in WAITING_READY");
                    return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), false, false, null, "cancelled in WAITING_READY");
                }
                double rem = waitDeadline - clock.now();
                if (rem <= 0.0 || frame.remainingApiRequests() < 1) {
                    frame.recordPostAckReadinessFault();
                    sm.transition(EngineState.UNKNOWN, "WAITING_READY deadline/budget reached");
                    return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), true, false, null, "WAITING_READY exhausted");
                }

                frame.consumeApiRequest();
                CameraSnapshot snap = camera.readSnapshot(Math.min(policy.statusTimeoutS, Math.max(0.1, rem)));
                if (snap.isReadyForCapture()) {
                    if (snap.exposureS != null) lastExposureS = snap.exposureS;
                    readinessVerifiedAtS = clock.now();
                    sm.transition(EngineState.IDLE, "camera ready after save");
                    return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), false, false, null, "acknowledged and ready");
                }
                if (snap.transportError != null || snap.criticalInterventionReason() != null) {
                    frame.recordPostAckReadinessFault();
                    sm.transition(EngineState.UNKNOWN, "post-ACK readiness fault");
                    return new CaptureStepResult(
                            frame.frameId, frame.state(), sm.state(), true, false,
                            snap.criticalInterventionReason(),
                            snap.transportError != null ? snap.transportError : "post-ACK fault");
                }

                sm.transition(EngineState.WAITING_READY, "camera still saving");
                double delay = policy.waitingReadyBackoffS[Math.min(backoffIdx, policy.waitingReadyBackoffS.length - 1)];
                backoffIdx++;
                double remAfter = waitDeadline - clock.now();
                if (remAfter <= 0.0) {
                    frame.recordPostAckReadinessFault();
                    sm.transition(EngineState.UNKNOWN, "WAITING_READY deadline expired");
                    return new CaptureStepResult(frame.frameId, frame.state(), sm.state(), true, false, null, "WAITING_READY timeout");
                }
                clock.sleep(Math.min(delay, remAfter), cancelSignal);
            }
        }
    }

    // --------------------------------------------------- CaptureScheduler (diagram 02)

    public record DispatchSlot(double scheduledAtS, double dispatchedAtS, boolean late) {}

    public static final class CaptureScheduler {
        private final SchedulerMode mode;
        private final int targetCount;
        private final Double intervalS;
        private final Policy policy;
        private final TimedClock clock;
        private final StateMachine<SchedulerState> sm;
        private int dispatchedCount = 0;
        private int immediateQueue = 0;
        private Double nextDeadlineS = null;
        public int missedSlots = 0;
        public int lateDispatches = 0;
        public int rebasedCount = 0;

        public CaptureScheduler(
                SchedulerMode mode,
                int targetCount,
                Double intervalS,
                Policy policy,
                TimedClock clock,
                TraceObserver observer) {
            this.mode = mode;
            this.targetCount = targetCount;
            this.intervalS = intervalS;
            this.policy = policy;
            this.clock = clock;
            this.sm = new StateMachine<>("scheduler", SchedulerState.INACTIVE, StateMachines.SCHEDULER_TRANSITIONS, observer);
        }

        public void start() {
            double now = clock.now();
            if (mode == SchedulerMode.INTERVAL) {
                nextDeadlineS = now;
                sm.transition(SchedulerState.WAITING_DEADLINE, "session started (INTERVAL)");
            } else {
                sm.transition(SchedulerState.WAITING_ENGINE, "session started (IMMEDIATE)");
            }
        }

        public void stop() {
            if (sm.state() != SchedulerState.INACTIVE) {
                sm.transition(SchedulerState.INACTIVE, "session stopped");
            }
            immediateQueue = 0;
            nextDeadlineS = null;
        }

        public boolean enqueueImmediate() {
            if (mode != SchedulerMode.IMMEDIATE || immediateQueue >= policy.maxImmediateQueue) {
                return false;
            }
            immediateQueue++;
            return true;
        }

        public void onRecoveryCompleted() {
            if (mode == SchedulerMode.INTERVAL && sm.state() != SchedulerState.INACTIVE) {
                nextDeadlineS = clock.now();
                rebasedCount++;
                if (sm.state() != SchedulerState.WAITING_DEADLINE) {
                    sm.transition(SchedulerState.WAITING_DEADLINE, "rebased after recovery");
                }
            }
        }

        public double timeUntilDeadlineS() {
            if (mode != SchedulerMode.INTERVAL || nextDeadlineS == null) {
                return 0.0;
            }
            return Math.max(0.0, nextDeadlineS - clock.now());
        }

        public DispatchSlot tryDispatch(boolean engineIdle) {
            if (dispatchedCount >= targetCount) {
                stop();
                return null;
            }
            double now = clock.now();
            if (mode == SchedulerMode.IMMEDIATE) {
                if (immediateQueue <= 0 || !engineIdle) {
                    return null;
                }
                immediateQueue--;
                sm.transition(SchedulerState.DISPATCH, "immediate dispatch");
                dispatchedCount++;
                if (dispatchedCount >= targetCount) {
                    sm.transition(SchedulerState.INACTIVE, "target count reached");
                } else {
                    sm.transition(SchedulerState.WAITING_ENGINE, "await next immediate");
                }
                return new DispatchSlot(now, now, false);
            }

            // INTERVAL mode
            if (nextDeadlineS == null) {
                nextDeadlineS = now;
            }
            if (now < nextDeadlineS) {
                if (sm.state() != SchedulerState.WAITING_DEADLINE) {
                    sm.transition(SchedulerState.WAITING_DEADLINE, "waiting for interval deadline");
                }
                return null;
            }
            if (!engineIdle) {
                if (sm.state() != SchedulerState.WAITING_ENGINE) {
                    sm.transition(SchedulerState.WAITING_ENGINE, "deadline reached, engine busy");
                }
                return null;
            }

            double scheduledAt = nextDeadlineS;
            double lateness = now - scheduledAt;
            boolean late = lateness > 0.001;
            if (late) lateDispatches++;

            // Advance monotonic start-to-start deadline strictly past now (no catch-up bursts)
            double step = intervalS != null ? intervalS : 1.0;
            double candidate = scheduledAt + step;
            while (candidate <= now) {
                missedSlots++;
                candidate += step;
            }
            nextDeadlineS = candidate;

            sm.transition(SchedulerState.DISPATCH, "interval deadline reached");
            dispatchedCount++;
            if (dispatchedCount >= targetCount) {
                sm.transition(SchedulerState.INACTIVE, "target count reached");
            } else {
                sm.transition(SchedulerState.WAITING_DEADLINE, "next slot scheduled");
            }
            return new DispatchSlot(scheduledAt, now, late);
        }
    }

    // --------------------------------------------------- RecoveryManager (diagram 03)

    public static final class RecoveryManager {
        private final CameraLink camera;
        private final CaptureEngine engine;
        private final Policy policy;
        private final TimedClock clock;
        private final StateMachine<RecoveryState> sm;
        public int episodes = 0;
        public int attempts = 0;
        public int successful = 0;

        public RecoveryManager(
                CameraLink camera,
                CaptureEngine engine,
                Policy policy,
                TimedClock clock,
                TraceObserver observer) {
            this.camera = camera;
            this.engine = engine;
            this.policy = policy;
            this.clock = clock;
            this.sm = new StateMachine<>("recovery", RecoveryState.INACTIVE, StateMachines.RECOVERY_TRANSITIONS, observer);
        }

        public boolean recover(CameraIdentity expectedIdentity, WakeSignal cancelSignal) {
            episodes++;
            engine.markUnknown("entering recovery");
            sm.transition(RecoveryState.RECOVERING, "fault detected");
            double deadline = clock.now() + policy.maxRecoveryWindowS;

            for (int attemptIdx = 0; attemptIdx < policy.maxRecoveryAttempts; attemptIdx++) {
                if (cancelSignal != null && cancelSignal.isSet()) {
                    sm.transition(RecoveryState.TERMINATED, "cancelled during recovery");
                    return false;
                }
                double delay = policy.recoveryAttemptDelaysS[Math.min(attemptIdx, policy.recoveryAttemptDelaysS.length - 1)];
                double rem = deadline - clock.now();
                if (rem <= 0.0) break;
                if (delay > 0.0) {
                    clock.sleep(Math.min(delay, rem), cancelSignal);
                }
                if (cancelSignal != null && cancelSignal.isSet()) {
                    sm.transition(RecoveryState.TERMINATED, "cancelled after recovery backoff");
                    return false;
                }
                rem = deadline - clock.now();
                if (rem <= 0.0) break;

                attempts++;
                double stepTimeout = Math.min(policy.statusTimeoutS, Math.max(0.2, rem));
                IdentityResult idRes = camera.verifyIdentity(stepTimeout);
                if (idRes.identity() != null && (expectedIdentity == null || expectedIdentity.matches(idRes.identity()))) {
                    RecModeResult recRes = camera.ensureRecMode(stepTimeout);
                    if (recRes.ok()) {
                        CameraSnapshot snap = engine.verifyReadiness("recovery verified IDLE", stepTimeout);
                        if (snap.isReadyForCapture()) {
                            successful++;
                            sm.transition(RecoveryState.INACTIVE, "recovery succeeded");
                            return true;
                        }
                    }
                }
                if (attemptIdx + 1 < policy.maxRecoveryAttempts) {
                    sm.transition(RecoveryState.RECOVERING, "retry recovery attempt");
                }
            }

            sm.transition(RecoveryState.AWAITING_USER, "recovery budget exhausted");
            sm.transition(RecoveryState.TERMINATED, "benchmark terminates on user intervention");
            return false;
        }
    }

    // --------------------------------------------------- Session execution & telemetry

    public static Map<String, Object> executeWorkload(
            WorkloadSpec spec,
            String endpoint,
            String descriptorUrl,
            boolean collectSamples) {
        long heapBefore = MEMORY_BEAN.getHeapMemoryUsage().getUsed();
        long nonHeapBefore = MEMORY_BEAN.getNonHeapMemoryUsage().getUsed();

        TimedClock clock = new TimedClock();
        CameraLink rawLink = "in_process".equals(spec.transport())
                ? new InProcessCameraLink(
                        spec.sim().exposureMs(),
                        spec.sim().processingMs(),
                        spec.sim().readyBusyPolls(),
                        spec.sim().shutterSpeed())
                : new CameraLinks.HttpCameraLink(endpoint, descriptorUrl);

        WakeSignal cancelSignal = new WakeSignal();
        List<Long> cancelRequestedNs = Collections.synchronizedList(new ArrayList<>(1));
        List<Thread> cancelThreads = Collections.synchronizedList(new ArrayList<>(1));

        Runnable[] scheduleCancelRef = new Runnable[1];
        scheduleCancelRef[0] = () -> {
            Thread t = new Thread(() -> {
                if (spec.cancelDelayMs() > 0.0) {
                    try {
                        long ms = (long) spec.cancelDelayMs();
                        int ns = (int) ((spec.cancelDelayMs() - ms) * 1_000_000);
                        Thread.sleep(ms, ns);
                    } catch (InterruptedException ignored) {
                        Thread.currentThread().interrupt();
                    }
                }
                cancelRequestedNs.add(System.nanoTime());
                cancelSignal.set();
            }, "bench-cancel");
            t.setDaemon(true);
            cancelThreads.add(t);
            t.start();
        };

        CameraLink wrappedRaw = rawLink;
        if ("during_exposure".equals(spec.cancelMode())) {
            AtomicBoolean fired = new AtomicBoolean(false);
            wrappedRaw = new CameraLink() {
                @Override public String endpoint() { return rawLink.endpoint(); }
                @Override public IdentityResult verifyIdentity(double t) { return rawLink.verifyIdentity(t); }
                @Override public RecModeResult ensureRecMode(double t) { return rawLink.ensureRecMode(t); }
                @Override public CameraSnapshot readSnapshot(double t) { return rawLink.readSnapshot(t); }
                @Override public ShutterResponse awaitPicture(double t) { return rawLink.awaitPicture(t); }
                @Override public double consumeLastCameraProcessingS() { return rawLink.consumeLastCameraProcessingS(); }
                @Override public void close() { rawLink.close(); }
                @Override
                public ShutterResponse takePicture(double t) {
                    if (fired.compareAndSet(false, true)) {
                        scheduleCancelRef[0].run();
                    }
                    return rawLink.takePicture(t);
                }
            };
        }

        TimedCameraLink link = new TimedCameraLink(wrappedRaw);

        // Recovery episode tracer (matches Python _BenchmarkTraceObserver)
        List<Map<String, Object>> recoveryEpisodes = new ArrayList<>();
        long[] recStart = new long[3]; // wallNs, sleepNs, netNs
        boolean[] recActive = new boolean[]{false};

        TraceObserver observer = (machine, src, dst, reason) -> {
            if ("recovery".equals(machine)) {
                if ("INACTIVE".equals(src) && "RECOVERING".equals(dst)) {
                    recActive[0] = true;
                    recStart[0] = System.nanoTime();
                    recStart[1] = clock.totalSleepNs;
                    recStart[2] = link.totalNetworkCommNs;
                } else if ("RECOVERING".equals(src) && "INACTIVE".equals(dst) && recActive[0]) {
                    recActive[0] = false;
                    double totalMs = (System.nanoTime() - recStart[0]) / 1e6;
                    double waitMs = (clock.totalSleepNs - recStart[1]) / 1e6;
                    double netMs = (link.totalNetworkCommNs - recStart[2]) / 1e6;
                    Map<String, Object> ep = new LinkedHashMap<>();
                    ep.put("total_ms", round(totalMs, 4));
                    ep.put("backoff_wait_ms", round(waitMs, 4));
                    ep.put("probe_network_ms", round(netMs, 4));
                    ep.put("engine_overhead_ms", round(Math.max(0.0, totalMs - waitMs - netMs), 4));
                    recoveryEpisodes.add(ep);
                }
            }
        };

        Policy policy = new Policy(spec.recoveryAttemptDelaysS());
        SchedulerMode mode = "INTERVAL".equals(spec.mode()) ? SchedulerMode.INTERVAL : SchedulerMode.IMMEDIATE;

        StateMachine<SessionState> sessionSm =
                new StateMachine<>("session", SessionState.INITIALIZING, StateMachines.SESSION_TRANSITIONS, observer);
        CaptureEngine engine = new CaptureEngine(link, policy, clock, observer);
        CaptureScheduler scheduler = new CaptureScheduler(mode, spec.targetFrames(), spec.intervalS(), policy, clock, observer);
        RecoveryManager recovery = new RecoveryManager(link, engine, policy, clock, observer);

        List<Map<String, Object>> frameSamples = collectSamples ? new ArrayList<>(spec.targetFrames()) : null;
        List<Map<String, Object>> memorySamples = collectSamples ? new ArrayList<>() : null;

        long tRunStart = System.nanoTime();
        long cRunStart = CameraLinks.processCpuTimeNs();

        long[] cursor = new long[]{tRunStart, cRunStart, 0L, 0L, 0L, 0L, 0L}; // wall, cpu, net, cam, sleep, linkCpu, rebased
        int acknowledged = 0;
        int failed = 0;
        int ambiguous = 0;
        int totalApiRequests = 0;
        int maxApiPerFrame = 0;
        long peakHeapBytes = heapBefore;

        // Initialization
        IdentityResult initId = link.verifyIdentity(policy.statusTimeoutS);
        CameraIdentity sessionIdentity = initId.identity();
        if (sessionIdentity == null) {
            sessionSm.transition(SessionState.TERMINATED, "init identity failed");
        } else {
            RecModeResult recMode = link.ensureRecMode(policy.statusTimeoutS);
            CameraSnapshot snap = engine.verifyReadiness("initial readiness", policy.statusTimeoutS);
            if (!recMode.ok() || !snap.isReadyForCapture()) {
                sessionSm.transition(SessionState.TERMINATED, "init readiness failed");
            } else {
                sessionSm.transition(SessionState.RUNNING, "camera verified IDLE");
                scheduler.start();
            }
        }

        int nextSeq = 1;
        LogicalFrame pendingRetryFrame = null;

        while (sessionSm.state() == SessionState.RUNNING) {
            if (cancelSignal.isSet()) {
                scheduler.stop();
                sessionSm.transition(SessionState.TERMINATED, "cancelled");
                break;
            }
            if (acknowledged + failed + ambiguous >= spec.targetFrames()) {
                scheduler.stop();
                sessionSm.transition(SessionState.COMPLETED, "target frames finalized");
                break;
            }

            if (engine.state() != EngineState.IDLE) {
                boolean ok = recovery.recover(sessionIdentity, cancelSignal);
                if (!ok) {
                    scheduler.stop();
                    sessionSm.transition(SessionState.TERMINATED, "recovery failed");
                    break;
                }
                scheduler.onRecoveryCompleted();
                continue;
            }

            LogicalFrame frameToRun;
            if (pendingRetryFrame != null) {
                frameToRun = pendingRetryFrame;
                pendingRetryFrame = null;
            } else {
                if (mode == SchedulerMode.IMMEDIATE) {
                    scheduler.enqueueImmediate();
                }
                DispatchSlot slot = scheduler.tryDispatch(engine.state() == EngineState.IDLE);
                if (slot == null) {
                    double waitS = scheduler.timeUntilDeadlineS();
                    if (waitS > 0.0) {
                        clock.sleep(waitS, cancelSignal);
                    }
                    continue;
                }
                frameToRun = new LogicalFrame(nextSeq++, policy, observer);
                frameToRun.scheduledAtS = slot.scheduledAtS();
                frameToRun.dispatchedAtS = slot.dispatchedAtS();
            }

            CaptureStepResult res = engine.executeCapture(frameToRun, null, cancelSignal);

            if (frameToRun.isFinalized()) {
                totalApiRequests += frameToRun.apiRequests;
                if (frameToRun.apiRequests > maxApiPerFrame) {
                    maxApiPerFrame = frameToRun.apiRequests;
                }
                switch (frameToRun.state()) {
                    case ACKNOWLEDGED -> acknowledged++;
                    case FAILED -> failed++;
                    case AMBIGUOUS -> ambiguous++;
                    default -> {}
                }

                if (collectSamples) {
                    long nowNs = System.nanoTime();
                    long cpuNs = CameraLinks.processCpuTimeNs();
                    double wallMs = (nowNs - cursor[0]) / 1e6;
                    double totalCpuMs = (cpuNs - cursor[1]) / 1e6;
                    double netMs = (link.totalNetworkCommNs - cursor[2]) / 1e6;
                    double camMs = (link.totalCameraProcessingNs - cursor[3]) / 1e6;
                    double waitMs = (clock.totalSleepNs - cursor[4]) / 1e6;
                    double linkCpuMs = (link.totalLinkCpuNs - cursor[5]) / 1e6;
                    double engineWallMs = Math.max(0.0, wallMs - netMs - camMs - waitMs);
                    double engineCpuMs = Math.max(0.0, totalCpuMs - linkCpuMs);

                    Double jitterMs = null;
                    if (mode == SchedulerMode.INTERVAL
                            && frameToRun.sequence > 1
                            && scheduler.rebasedCount == cursor[6]
                            && frameToRun.scheduledAtS != null
                            && frameToRun.dispatchedAtS != null) {
                        jitterMs = (frameToRun.dispatchedAtS - frameToRun.scheduledAtS) * 1000.0;
                    }

                    Map<String, Object> fs = new LinkedHashMap<>();
                    fs.put("seq", frameToRun.sequence);
                    fs.put("state", frameToRun.state().name());
                    fs.put("api_requests", frameToRun.apiRequests);
                    fs.put("frame_wall_ms", round(wallMs, 4));
                    fs.put("engine_compute_ms", round(engineWallMs, 4));
                    fs.put("engine_cpu_ms", round(engineCpuMs, 4));
                    fs.put("total_proc_cpu_ms", round(totalCpuMs, 4));
                    fs.put("network_comm_ms", round(netMs, 4));
                    fs.put("camera_processing_ms", round(camMs, 4));
                    fs.put("intentional_wait_ms", round(waitMs, 4));
                    fs.put("scheduler_jitter_ms", jitterMs != null ? round(jitterMs, 4) : null);
                    frameSamples.add(fs);

                    cursor[0] = System.nanoTime();
                    cursor[1] = CameraLinks.processCpuTimeNs();
                    cursor[2] = link.totalNetworkCommNs;
                    cursor[3] = link.totalCameraProcessingNs;
                    cursor[4] = clock.totalSleepNs;
                    cursor[5] = link.totalLinkCpuNs;
                    cursor[6] = scheduler.rebasedCount;

                    int sampleEvery = spec.memorySampleEvery();
                    if (sampleEvery > 0 && (frameToRun.sequence == 1
                            || frameToRun.sequence % sampleEvery == 0
                            || frameToRun.sequence == spec.targetFrames())) {
                        long curHeap = MEMORY_BEAN.getHeapMemoryUsage().getUsed();
                        long curNonHeap = MEMORY_BEAN.getNonHeapMemoryUsage().getUsed();
                        if (curHeap > peakHeapBytes) peakHeapBytes = curHeap;
                        Map<String, Object> ms = new LinkedHashMap<>();
                        ms.put("frame", frameToRun.sequence);
                        ms.put("jvm_heap_mib", round(curHeap / (1024.0 * 1024.0), 3));
                        ms.put("jvm_non_heap_mib", round(curNonHeap / (1024.0 * 1024.0), 3));
                        memorySamples.add(ms);
                    }
                }

                if ("while_waiting".equals(spec.cancelMode()) && frameToRun.sequence == 1) {
                    scheduleCancelRef[0].run();
                }

                if (res.needsRecovery() && !cancelSignal.isSet()
                        && (acknowledged + failed + ambiguous) < spec.targetFrames()) {
                    boolean ok = recovery.recover(sessionIdentity, cancelSignal);
                    if (!ok) {
                        scheduler.stop();
                        sessionSm.transition(SessionState.TERMINATED, "post-frame recovery failed");
                        break;
                    }
                    scheduler.onRecoveryCompleted();
                }
            } else if (res.retryableRejection() && !cancelSignal.isSet()) {
                pendingRetryFrame = frameToRun;
            }
        }

        long tRunEnd = System.nanoTime();
        long cRunEnd = CameraLinks.processCpuTimeNs();

        for (Thread t : cancelThreads) {
            try {
                t.join(2000L);
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
        }
        link.close();

        Double cancelLatencyMs = null;
        if (!cancelRequestedNs.isEmpty()) {
            cancelLatencyMs = Math.max(0.0, (tRunEnd - cancelRequestedNs.get(0)) / 1e6);
        }

        long heapAfter = MEMORY_BEAN.getHeapMemoryUsage().getUsed();
        long nonHeapAfter = MEMORY_BEAN.getNonHeapMemoryUsage().getUsed();
        if (heapAfter > peakHeapBytes) peakHeapBytes = heapAfter;

        double totalWallS = (tRunEnd - tRunStart) / 1e9;
        double totalCpuS = Math.max(0.0, (cRunEnd - cRunStart) / 1e9);
        double linkCpuS = link.totalLinkCpuNs / 1e9;
        double netS = link.totalNetworkCommNs / 1e9;
        double camS = link.totalCameraProcessingNs / 1e9;
        double sleepS = clock.totalSleepNs / 1e9;

        Map<String, Object> out = new LinkedHashMap<>();
        out.put("workload_id", spec.workloadId());
        out.put("transport", spec.transport());
        out.put("final_state", sessionSm.state().name());
        out.put("target_frames", spec.targetFrames());
        out.put("finalized_frames", acknowledged + failed + ambiguous);

        Map<String, Object> outcomes = new LinkedHashMap<>();
        outcomes.put("acknowledged", acknowledged);
        outcomes.put("failed", failed);
        outcomes.put("ambiguous", ambiguous);
        out.put("outcomes", outcomes);

        out.put("total_api_requests", totalApiRequests);
        out.put("max_api_requests_per_frame", maxApiPerFrame);
        out.put("link_rpc_count", link.rpcCount);
        out.put("link_calls_by_op", link.callsByOp);

        Map<String, Object> timing = new LinkedHashMap<>();
        timing.put("total_wall_s", round(totalWallS, 6));
        timing.put("reticle_proc_cpu_s", round(totalCpuS, 6));
        timing.put("engine_only_cpu_s", round(Math.max(0.0, totalCpuS - linkCpuS), 6));
        timing.put("link_client_cpu_s", round(linkCpuS, 6));
        timing.put("network_comm_s", round(netS, 6));
        timing.put("camera_processing_s", round(camS, 6));
        timing.put("intentional_wait_s", round(sleepS, 6));
        timing.put("engine_non_io_wall_s", round(Math.max(0.0, totalWallS - netS - camS - sleepS), 6));
        out.put("timing_breakdown_s", timing);

        if (collectSamples && frameSamples != null) {
            List<Map<String, Object>> steady = frameSamples.size() > 1
                    ? frameSamples.subList(1, frameSamples.size())
                    : frameSamples;
            Map<String, Object> perFrame = new LinkedHashMap<>();
            perFrame.put("frame_wall_ms", statsForField(steady, "frame_wall_ms"));
            perFrame.put("engine_compute_ms", statsForField(steady, "engine_compute_ms"));
            perFrame.put("engine_cpu_ms", statsForField(steady, "engine_cpu_ms"));
            perFrame.put("total_proc_cpu_ms", statsForField(steady, "total_proc_cpu_ms"));
            perFrame.put("network_comm_ms", statsForField(steady, "network_comm_ms"));
            perFrame.put("camera_processing_ms", statsForField(steady, "camera_processing_ms"));
            perFrame.put("intentional_wait_ms", statsForField(steady, "intentional_wait_ms"));
            perFrame.put("scheduler_jitter_ms", statsForField(frameSamples, "scheduler_jitter_ms"));
            out.put("per_frame_ms", perFrame);
        }

        Map<String, Object> recMap = new LinkedHashMap<>();
        recMap.put("episodes_summary", recovery.episodes);
        recMap.put("attempts", recovery.attempts);
        recMap.put("successful", recovery.successful);
        recMap.put("measured_episodes", recoveryEpisodes);
        recMap.put("recovery_total_ms", statsForField(recoveryEpisodes, "total_ms"));
        recMap.put("recovery_probe_ms", statsForField(recoveryEpisodes, "probe_network_ms"));
        recMap.put("recovery_backoff_wait_ms", statsForField(recoveryEpisodes, "backoff_wait_ms"));
        out.put("recovery", recMap);

        Map<String, Object> cancelMap = new LinkedHashMap<>();
        cancelMap.put("cancel_mode", spec.cancelMode());
        cancelMap.put("cancel_latency_ms", cancelLatencyMs != null ? round(cancelLatencyMs, 4) : null);
        out.put("cancellation", cancelMap);

        Map<String, Object> schedMap = new LinkedHashMap<>();
        schedMap.put("missed_slots", scheduler.missedSlots);
        schedMap.put("late_dispatches", scheduler.lateDispatches);
        schedMap.put("rebased_count", scheduler.rebasedCount);
        out.put("scheduling", schedMap);

        Map<String, Object> procMap = new LinkedHashMap<>();
        procMap.put("pid", ProcessHandle.current().pid());
        procMap.put("jvm_heap_before_mib", round(heapBefore / (1024.0 * 1024.0), 3));
        procMap.put("jvm_heap_after_mib", round(heapAfter / (1024.0 * 1024.0), 3));
        procMap.put("jvm_heap_peak_mib", round(peakHeapBytes / (1024.0 * 1024.0), 3));
        procMap.put("jvm_non_heap_before_mib", round(nonHeapBefore / (1024.0 * 1024.0), 3));
        procMap.put("jvm_non_heap_after_mib", round(nonHeapAfter / (1024.0 * 1024.0), 3));
        procMap.put("cpu_time_s", round(totalCpuS, 6));
        out.put("reticle_process", procMap);

        out.put("memory_timeline", memorySamples != null ? memorySamples : List.of());
        out.put("frame_samples", frameSamples != null ? frameSamples : List.of());
        return out;
    }

    // --------------------------------------------------- stats helpers

    public static Map<String, Object> computeStats(List<Double> values, int decimals) {
        if (values == null || values.isEmpty()) return null;
        double[] sorted = new double[values.size()];
        double sum = 0.0;
        for (int i = 0; i < values.size(); i++) {
            double v = values.get(i);
            sorted[i] = v;
            sum += v;
        }
        java.util.Arrays.sort(sorted);
        int n = sorted.length;
        double mean = sum / n;
        double stdev = 0.0;
        if (n > 1) {
            double var = 0.0;
            for (double x : sorted) {
                double d = x - mean;
                var += d * d;
            }
            stdev = Math.sqrt(Math.max(0.0, var / (n - 1)));
        }
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("count", n);
        m.put("min", round(sorted[0], decimals));
        m.put("p50", round(percentile(sorted, 50.0), decimals));
        m.put("p95", round(percentile(sorted, 95.0), decimals));
        m.put("p99", round(percentile(sorted, 99.0), decimals));
        m.put("max", round(sorted[n - 1], decimals));
        m.put("mean", round(mean, decimals));
        m.put("stdev", round(stdev, decimals));
        return m;
    }

    private static double percentile(double[] sorted, double pct) {
        int n = sorted.length;
        if (n == 1) return sorted[0];
        double pos = (pct / 100.0) * (n - 1);
        int lo = (int) Math.floor(pos);
        int hi = (int) Math.ceil(pos);
        if (lo == hi) return sorted[lo];
        return sorted[lo] + (pos - lo) * (sorted[hi] - sorted[lo]);
    }

    private static Map<String, Object> statsForField(List<Map<String, Object>> rows, String key) {
        List<Double> vals = new ArrayList<>();
        for (Map<String, Object> row : rows) {
            Object v = row.get(key);
            if (v instanceof Number n) {
                vals.add(n.doubleValue());
            }
        }
        return computeStats(vals, 4);
    }

    public static double round(double v, int decimals) {
        double scale = Math.pow(10.0, decimals);
        return Math.rint(v * scale) / scale;
    }

    private static double num(Object o, double def) {
        return o instanceof Number n ? n.doubleValue() : def;
    }
}
