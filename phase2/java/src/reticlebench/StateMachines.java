package reticlebench;

import java.util.EnumMap;
import java.util.EnumSet;
import java.util.List;
import java.util.Map;

/**
 * Explicit guarded state machines, policy bounds, and logical frame model
 * matching Phase 1 (diagrams 01–05).
 */
public final class StateMachines {

    private StateMachines() {}

    public enum EngineState { UNKNOWN, IDLE, CAPTURING, WAITING_READY }
    public enum SchedulerState { INACTIVE, WAITING_DEADLINE, WAITING_ENGINE, DISPATCH }
    public enum RecoveryState { INACTIVE, RECOVERING, AWAITING_USER, TERMINATED }
    public enum SessionState { INITIALIZING, RUNNING, SUSPENDED, COMPLETED, TERMINATED }
    public enum FrameState { PENDING, ACKNOWLEDGED, FAILED, AMBIGUOUS }
    public enum SchedulerMode { IMMEDIATE, INTERVAL }

    public static final Map<EngineState, EnumSet<EngineState>> ENGINE_TRANSITIONS = new EnumMap<>(EngineState.class);
    public static final Map<SchedulerState, EnumSet<SchedulerState>> SCHEDULER_TRANSITIONS = new EnumMap<>(SchedulerState.class);
    public static final Map<RecoveryState, EnumSet<RecoveryState>> RECOVERY_TRANSITIONS = new EnumMap<>(RecoveryState.class);
    public static final Map<SessionState, EnumSet<SessionState>> SESSION_TRANSITIONS = new EnumMap<>(SessionState.class);
    public static final Map<FrameState, EnumSet<FrameState>> FRAME_TRANSITIONS = new EnumMap<>(FrameState.class);

    static {
        ENGINE_TRANSITIONS.put(EngineState.UNKNOWN, EnumSet.of(EngineState.UNKNOWN, EngineState.IDLE));
        ENGINE_TRANSITIONS.put(EngineState.IDLE, EnumSet.of(EngineState.IDLE, EngineState.CAPTURING, EngineState.UNKNOWN));
        ENGINE_TRANSITIONS.put(EngineState.CAPTURING, EnumSet.of(EngineState.CAPTURING, EngineState.WAITING_READY, EngineState.UNKNOWN));
        ENGINE_TRANSITIONS.put(EngineState.WAITING_READY, EnumSet.of(EngineState.WAITING_READY, EngineState.IDLE, EngineState.UNKNOWN));

        SCHEDULER_TRANSITIONS.put(SchedulerState.INACTIVE, EnumSet.of(SchedulerState.WAITING_DEADLINE, SchedulerState.WAITING_ENGINE, SchedulerState.INACTIVE));
        SCHEDULER_TRANSITIONS.put(SchedulerState.WAITING_DEADLINE, EnumSet.of(SchedulerState.WAITING_DEADLINE, SchedulerState.DISPATCH, SchedulerState.WAITING_ENGINE, SchedulerState.INACTIVE));
        SCHEDULER_TRANSITIONS.put(SchedulerState.WAITING_ENGINE, EnumSet.of(SchedulerState.WAITING_ENGINE, SchedulerState.DISPATCH, SchedulerState.WAITING_DEADLINE, SchedulerState.INACTIVE));
        SCHEDULER_TRANSITIONS.put(SchedulerState.DISPATCH, EnumSet.of(SchedulerState.WAITING_DEADLINE, SchedulerState.WAITING_ENGINE, SchedulerState.INACTIVE));

        RECOVERY_TRANSITIONS.put(RecoveryState.INACTIVE, EnumSet.of(RecoveryState.RECOVERING, RecoveryState.AWAITING_USER, RecoveryState.TERMINATED));
        RECOVERY_TRANSITIONS.put(RecoveryState.RECOVERING, EnumSet.of(RecoveryState.RECOVERING, RecoveryState.INACTIVE, RecoveryState.AWAITING_USER, RecoveryState.TERMINATED));
        RECOVERY_TRANSITIONS.put(RecoveryState.AWAITING_USER, EnumSet.of(RecoveryState.RECOVERING, RecoveryState.INACTIVE, RecoveryState.TERMINATED));
        RECOVERY_TRANSITIONS.put(RecoveryState.TERMINATED, EnumSet.noneOf(RecoveryState.class));

        SESSION_TRANSITIONS.put(SessionState.INITIALIZING, EnumSet.of(SessionState.RUNNING, SessionState.SUSPENDED, SessionState.TERMINATED));
        SESSION_TRANSITIONS.put(SessionState.RUNNING, EnumSet.of(SessionState.RUNNING, SessionState.SUSPENDED, SessionState.COMPLETED, SessionState.TERMINATED));
        SESSION_TRANSITIONS.put(SessionState.SUSPENDED, EnumSet.of(SessionState.INITIALIZING, SessionState.RUNNING, SessionState.TERMINATED));
        SESSION_TRANSITIONS.put(SessionState.COMPLETED, EnumSet.noneOf(SessionState.class));
        SESSION_TRANSITIONS.put(SessionState.TERMINATED, EnumSet.noneOf(SessionState.class));

        FRAME_TRANSITIONS.put(FrameState.PENDING, EnumSet.of(FrameState.ACKNOWLEDGED, FrameState.FAILED, FrameState.AMBIGUOUS));
        FRAME_TRANSITIONS.put(FrameState.ACKNOWLEDGED, EnumSet.noneOf(FrameState.class));
        FRAME_TRANSITIONS.put(FrameState.FAILED, EnumSet.noneOf(FrameState.class));
        FRAME_TRANSITIONS.put(FrameState.AMBIGUOUS, EnumSet.noneOf(FrameState.class));
    }

    @FunctionalInterface
    public interface TraceObserver {
        void onTransition(String machine, String src, String dst, String reason);
    }

    public static final class StateMachine<S extends Enum<S>> {
        private final String name;
        private final Map<S, EnumSet<S>> transitions;
        private final TraceObserver observer;
        private S state;

        public StateMachine(String name, S initial, Map<S, EnumSet<S>> transitions, TraceObserver observer) {
            this.name = name;
            this.state = initial;
            this.transitions = transitions;
            this.observer = observer;
        }

        public S state() {
            return state;
        }

        public S transition(S target, String reason) {
            EnumSet<S> allowed = transitions.get(state);
            if (allowed == null || !allowed.contains(target)) {
                throw new IllegalStateException(
                        name + ": illegal transition " + state.name() + " -> " + target.name() + " (" + reason + ")");
            }
            S src = state;
            state = target;
            if (observer != null) {
                observer.onTransition(name, src.name(), target.name(), reason);
            }
            return target;
        }
    }

    public static final class Policy {
        public static final int MAX_SESSION_FRAMES = 9999;

        public final double readinessFreshnessS = 0.5;
        public final double statusTimeoutS = 10.0;
        public final double waitingReadyMaxS = 60.0;
        public final double[] waitingReadyBackoffS = {0.25, 0.5, 1.0, 2.0, 4.0};
        public final int maxShutterAttempts = 3;
        public final int maxApiRequestsPerFrame = 20;
        public final int maxImmediateQueue = 5;
        public final int maxRecoveryAttempts = 3;
        public final double maxRecoveryWindowS = 60.0;
        public final double[] recoveryAttemptDelaysS;
        public final double postRecModeSettleTimeoutS = 5.0;
        public final double postRecModeSettlePollS = 0.25;

        public Policy(double[] recoveryAttemptDelaysS) {
            this.recoveryAttemptDelaysS = recoveryAttemptDelaysS != null && recoveryAttemptDelaysS.length > 0
                    ? recoveryAttemptDelaysS.clone()
                    : new double[]{0.0, 0.25, 0.5};
        }

        public double captureDeadlineS(Double exposureS) {
            double exp = (exposureS != null && exposureS > 0.0) ? exposureS : 0.0;
            return Math.max(40.0, exp + 30.0);
        }

        public double await40403PaceS(Double exposureS, int count) {
            if (exposureS != null && exposureS >= 1.0) {
                return Math.min(2.0, Math.max(0.25, exposureS * 0.25));
            }
            return Math.min(2.0, 0.25 * Math.pow(2.0, Math.min(count, 3)));
        }
    }

    public static final class LogicalFrame {
        public final int sequence;
        public final String frameId;
        private final Policy policy;
        private final StateMachine<FrameState> sm;
        public int shutterAttempts = 0;
        public int apiRequests = 0;
        public int postAckReadinessFaults = 0;
        public Double scheduledAtS = null;
        public Double dispatchedAtS = null;
        public List<String> postviewUrls = List.of();
        public String failureReason = null;

        public LogicalFrame(int sequence, Policy policy, TraceObserver observer) {
            this.sequence = sequence;
            this.frameId = String.format("F%04d", sequence);
            this.policy = policy;
            this.sm = new StateMachine<>("frame:" + frameId, FrameState.PENDING, FRAME_TRANSITIONS, observer);
        }

        public FrameState state() {
            return sm.state();
        }

        public boolean isFinalized() {
            return sm.state() != FrameState.PENDING;
        }

        public int remainingApiRequests() {
            return Math.max(0, policy.maxApiRequestsPerFrame - apiRequests);
        }

        public boolean canAttemptShutter() {
            return sm.state() == FrameState.PENDING
                    && shutterAttempts < policy.maxShutterAttempts
                    && apiRequests < policy.maxApiRequestsPerFrame;
        }

        public void consumeApiRequest() {
            if (apiRequests >= policy.maxApiRequestsPerFrame) {
                throw new IllegalStateException(frameId + ": API budget exhausted");
            }
            apiRequests++;
        }

        public void consumeShutterAttempt() {
            if (!canAttemptShutter()) {
                throw new IllegalStateException(frameId + ": shutter budget exhausted");
            }
            shutterAttempts++;
            apiRequests++;
        }

        public void acknowledge(List<String> urls) {
            this.postviewUrls = urls != null ? urls : List.of();
            sm.transition(FrameState.ACKNOWLEDGED, "camera acknowledged");
        }

        public void fail(String reason) {
            this.failureReason = reason;
            sm.transition(FrameState.FAILED, reason);
        }

        public void markAmbiguous(String reason) {
            this.failureReason = reason;
            sm.transition(FrameState.AMBIGUOUS, reason);
        }

        public void recordPostAckReadinessFault() {
            if (sm.state() != FrameState.ACKNOWLEDGED) {
                throw new IllegalStateException("post-ack fault requires ACKNOWLEDGED");
            }
            postAckReadinessFaults++;
        }
    }
}
