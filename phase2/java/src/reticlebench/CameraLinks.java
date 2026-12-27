package reticlebench;

import com.sun.management.OperatingSystemMXBean;
import java.io.IOException;
import java.lang.management.ManagementFactory;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.atomic.AtomicInteger;
import reticlebench.SonyProtocol.CameraIdentity;
import reticlebench.SonyProtocol.CameraSnapshot;
import reticlebench.SonyProtocol.DescriptorInfo;
import reticlebench.SonyProtocol.RpcResult;
import reticlebench.SonyProtocol.ShutterCallOutcome;
import reticlebench.SonyProtocol.ShutterResponse;

/**
 * Real monotonic clock, HTTP/1.1 persistent CameraLink, in-process CameraLink,
 * and external timing wrapper matching phase2/instrumentation.py.
 */
public final class CameraLinks {

    private static final OperatingSystemMXBean OS_BEAN =
            (OperatingSystemMXBean) ManagementFactory.getOperatingSystemMXBean();

    private CameraLinks() {}

    public static long processCpuTimeNs() {
        long t = OS_BEAN.getProcessCpuTime();
        return t >= 0 ? t : 0L;
    }

    // --------------------------------------------------- Signal / Wake event

    public static final class WakeSignal {
        private boolean set = false;

        public synchronized void set() {
            set = true;
            notifyAll();
        }

        public synchronized void clear() {
            set = false;
        }

        public synchronized boolean isSet() {
            return set;
        }

        public synchronized boolean awaitNanos(long nanos) {
            if (set) return true;
            if (nanos <= 0) return set;
            long deadline = System.nanoTime() + nanos;
            while (!set) {
                long rem = deadline - System.nanoTime();
                if (rem <= 0) return set;
                long ms = rem / 1_000_000L;
                int ns = (int) (rem % 1_000_000L);
                try {
                    wait(ms, ns);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    return set;
                }
            }
            return true;
        }
    }

    // --------------------------------------------------- TimedClock

    public static final class TimedClock {
        private final long epochNs = System.nanoTime();
        public long totalSleepNs = 0L;
        public int sleepCalls = 0;

        public double now() {
            return (System.nanoTime() - epochNs) / 1e9;
        }

        public long nowNs() {
            return System.nanoTime();
        }

        public void sleep(double seconds, WakeSignal wake) {
            if (seconds <= 0.0) return;
            long t0 = System.nanoTime();
            long targetNs = (long) (seconds * 1e9);
            if (wake != null) {
                wake.awaitNanos(targetNs);
            } else {
                long deadline = t0 + targetNs;
                while (true) {
                    long rem = deadline - System.nanoTime();
                    if (rem <= 0) break;
                    long ms = rem / 1_000_000L;
                    int ns = (int) (rem % 1_000_000L);
                    try {
                        Thread.sleep(ms, ns);
                    } catch (InterruptedException e) {
                        Thread.currentThread().interrupt();
                        break;
                    }
                }
            }
            totalSleepNs += (System.nanoTime() - t0);
            sleepCalls++;
        }
    }

    // --------------------------------------------------- CameraLink interface

    public record IdentityResult(CameraIdentity identity, String error) {}
    public record RecModeResult(boolean ok, String detail) {}

    public interface CameraLink {
        String endpoint();
        IdentityResult verifyIdentity(double timeoutS);
        RecModeResult ensureRecMode(double timeoutS);
        CameraSnapshot readSnapshot(double timeoutS);
        ShutterResponse takePicture(double timeoutS);
        ShutterResponse awaitPicture(double timeoutS);
        double consumeLastCameraProcessingS();
        void close();
    }

    // --------------------------------------------------- HttpCameraLink (java.net.http.HttpClient)

    public static final class HttpCameraLink implements CameraLink {
        private final String endpoint;
        private final String descriptorUrl;
        private final HttpClient client;
        private final AtomicInteger rpcId = new AtomicInteger(1);
        private double lastCameraProcessingMs = 0.0;

        public HttpCameraLink(String endpoint, String descriptorUrl) {
            this.endpoint = endpoint;
            this.descriptorUrl = descriptorUrl;
            this.client = HttpClient.newBuilder()
                    .version(HttpClient.Version.HTTP_1_1)
                    .connectTimeout(Duration.ofSeconds(5))
                    .build();
        }

        @Override
        public String endpoint() {
            return endpoint;
        }

        @Override
        public double consumeLastCameraProcessingS() {
            double s = lastCameraProcessingMs / 1000.0;
            lastCameraProcessingMs = 0.0;
            return s;
        }

        @Override
        public void close() {
            // JDK 17 HttpClient does not implement AutoCloseable; GC reclaims pool cleanly.
        }

        private RpcResult postRpc(String method, List<Object> params, String version, double timeoutS) {
            lastCameraProcessingMs = 0.0;
            Map<String, Object> body = new LinkedHashMap<>(4);
            body.put("method", method);
            body.put("params", params);
            body.put("id", rpcId.getAndIncrement());
            body.put("version", version);
            String jsonBody = JsonCodec.stringify(body);

            long t0 = System.nanoTime();
            try {
                HttpRequest req = HttpRequest.newBuilder()
                        .uri(URI.create(endpoint))
                        .timeout(Duration.ofMillis(Math.max(100L, (long) (timeoutS * 1000.0))))
                        .header("Content-Type", "application/json")
                        .POST(HttpRequest.BodyPublishers.ofString(jsonBody))
                        .build();
                HttpResponse<String> resp = client.send(req, HttpResponse.BodyHandlers.ofString());
                double latMs = (System.nanoTime() - t0) / 1e6;

                resp.headers().firstValue("X-Bench-Camera-Processing-Ms").ifPresent(val -> {
                    try {
                        lastCameraProcessingMs = Double.parseDouble(val);
                    } catch (NumberFormatException ignored) {}
                });

                Map<String, Object> parsed = JsonCodec.parseObject(resp.body());
                return new RpcResult(method, endpoint, resp.statusCode(), latMs, parsed, null);
            } catch (IOException | InterruptedException | RuntimeException e) {
                if (e instanceof InterruptedException) {
                    Thread.currentThread().interrupt();
                }
                double latMs = (System.nanoTime() - t0) / 1e6;
                return new RpcResult(method, endpoint, null, latMs, null, e.getClass().getSimpleName() + ": " + e.getMessage());
            }
        }

        private DescriptorInfo fetchDescriptor(double timeoutS) {
            if (descriptorUrl == null || descriptorUrl.isBlank()) {
                return null;
            }
            try {
                HttpRequest req = HttpRequest.newBuilder()
                        .uri(URI.create(descriptorUrl))
                        .timeout(Duration.ofMillis(Math.max(100L, (long) (timeoutS * 1000.0))))
                        .GET()
                        .build();
                HttpResponse<String> resp = client.send(req, HttpResponse.BodyHandlers.ofString());
                if (resp.statusCode() != 200) {
                    return null;
                }
                return SonyProtocol.parseDescriptorXml(resp.body());
            } catch (Exception e) {
                return null;
            }
        }

        @Override
        public IdentityResult verifyIdentity(double timeoutS) {
            RpcResult app = postRpc("getApplicationInfo", List.of(), "1.0", timeoutS);
            if (!app.ok()) {
                return new IdentityResult(null, app.transportError() != null ? app.transportError() : "getApplicationInfo failed");
            }
            String appName = null;
            String apiVersion = null;
            if (app.payload().get("result") instanceof List<?> res) {
                if (!res.isEmpty() && res.get(0) instanceof String s) appName = s;
                if (res.size() > 1 && res.get(1) instanceof String s) apiVersion = s;
            }
            DescriptorInfo desc = fetchDescriptor(timeoutS);
            CameraIdentity ident = new CameraIdentity(
                    endpoint,
                    appName,
                    apiVersion,
                    desc != null ? desc.modelName() : "SonyImagingDevice",
                    desc != null ? desc.friendlyName() : "ILCE-7M2",
                    desc != null ? desc.udn() : null,
                    desc != null ? desc.serialNumber() : null,
                    null);
            return new IdentityResult(ident, null);
        }

        @Override
        public RecModeResult ensureRecMode(double timeoutS) {
            CameraSnapshot snap = readSnapshot(timeoutS);
            if (snap.isReadyForCapture()) {
                return new RecModeResult(true, "camera already IDLE");
            }
            RpcResult res = postRpc("startRecMode", List.of(), "1.0", timeoutS);
            if (!res.ok()) {
                return new RecModeResult(false, res.transportError() != null ? res.transportError() : "startRecMode failed");
            }
            return new RecModeResult(true, "startRecMode succeeded");
        }

        @Override
        public CameraSnapshot readSnapshot(double timeoutS) {
            RpcResult rpc = postRpc("getEvent", List.of(Boolean.FALSE), "1.3", timeoutS);
            if (rpc.transportError() != null) {
                return CameraSnapshot.transportFailure(rpc.transportError());
            }
            if (!rpc.ok()) {
                return new CameraSnapshot(null, Set.of(), null, null, null, null, null,
                        "getEvent error " + rpc.errorCode() + ": " + rpc.errorMessage());
            }
            if (rpc.payload().get("result") instanceof List<?> rawResult) {
                return CameraSnapshot.fromEventResult(rawResult);
            }
            return new CameraSnapshot(null, Set.of(), null, null, null, null, null, "malformed getEvent payload");
        }

        @Override
        public ShutterResponse takePicture(double timeoutS) {
            RpcResult rpc = postRpc("actTakePicture", List.of(), "1.0", timeoutS);
            return SonyProtocol.classifyShutterRpc(rpc, null);
        }

        @Override
        public ShutterResponse awaitPicture(double timeoutS) {
            RpcResult rpc = postRpc("awaitTakePicture", List.of(), "1.0", timeoutS);
            return SonyProtocol.classifyShutterRpc(rpc, null);
        }
    }

    // --------------------------------------------------- InProcessCameraLink

    public static final class InProcessCameraLink implements CameraLink {
        private final double exposureMs;
        private final double processingMs;
        private final int readyBusyPolls;
        private final String shutterSpeed;
        private final Set<String> apisWithoutAct;
        private int shots = 0;
        private int busyPollsLeft = 0;
        private double lastCameraProcessingS = 0.0;

        public InProcessCameraLink(double exposureMs, double processingMs, int readyBusyPolls, String shutterSpeed) {
            this.exposureMs = exposureMs;
            this.processingMs = processingMs;
            this.readyBusyPolls = readyBusyPolls;
            this.shutterSpeed = shutterSpeed != null ? shutterSpeed : "1/100";
            Set<String> s = new HashSet<>(SonyProtocol.A7II_API_SET);
            s.remove("actTakePicture");
            this.apisWithoutAct = Set.copyOf(s);
        }

        @Override
        public String endpoint() {
            return "http://127.0.0.1:0/sony/camera";
        }

        @Override
        public double consumeLastCameraProcessingS() {
            double v = lastCameraProcessingS;
            lastCameraProcessingS = 0.0;
            return v;
        }

        @Override
        public void close() {}

        @Override
        public IdentityResult verifyIdentity(double timeoutS) {
            return new IdentityResult(
                    new CameraIdentity(
                            endpoint(),
                            "Smart Remote Control SR/4.30 __SAK__",
                            "2.1.4",
                            "SonyImagingDevice",
                            "ILCE-7M2",
                            SonyProtocol.BENCH_UDN,
                            null,
                            null),
                    null);
        }

        @Override
        public RecModeResult ensureRecMode(double timeoutS) {
            return new RecModeResult(true, "camera already IDLE");
        }

        @Override
        public CameraSnapshot readSnapshot(double timeoutS) {
            if (busyPollsLeft > 0) {
                busyPollsLeft--;
                return new CameraSnapshot("StillSaving", apisWithoutAct, "still", "Normal", shutterSpeed, 0.01, null, null);
            }
            return new CameraSnapshot("IDLE", SonyProtocol.A7II_API_SET, "still", "Normal", shutterSpeed, 0.01, null, null);
        }

        @Override
        public ShutterResponse takePicture(double timeoutS) {
            double delayMs = exposureMs + processingMs;
            if (delayMs > 0.0) {
                long t0 = System.nanoTime();
                try {
                    Thread.sleep((long) delayMs, (int) ((delayMs - (long) delayMs) * 1_000_000));
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                }
                lastCameraProcessingS = (System.nanoTime() - t0) / 1e9;
            } else {
                lastCameraProcessingS = 0.0;
            }
            shots++;
            busyPollsLeft = readyBusyPolls;
            return new ShutterResponse(
                    ShutterCallOutcome.ACKNOWLEDGED,
                    List.of(String.format("http://127.0.0.1:0/postview/IMG%04d.JPG", shots)),
                    null,
                    null,
                    null);
        }

        @Override
        public ShutterResponse awaitPicture(double timeoutS) {
            lastCameraProcessingS = 0.0;
            return new ShutterResponse(
                    ShutterCallOutcome.ACKNOWLEDGED,
                    List.of(String.format("http://127.0.0.1:0/postview/IMG%04d.JPG", shots)),
                    null,
                    null,
                    null);
        }
    }

    // --------------------------------------------------- TimedCameraLink

    public static final class TimedCameraLink implements CameraLink {
        private final CameraLink inner;
        public long totalIoWallNs = 0L;
        public long totalCameraProcessingNs = 0L;
        public long totalNetworkCommNs = 0L;
        public long totalLinkCpuNs = 0L;
        public int rpcCount = 0;
        public final Map<String, Integer> callsByOp = new HashMap<>();

        public TimedCameraLink(CameraLink inner) {
            this.inner = inner;
        }

        @Override
        public String endpoint() {
            return inner.endpoint();
        }

        @Override
        public double consumeLastCameraProcessingS() {
            return 0.0;
        }

        @Override
        public void close() {
            inner.close();
        }

        private void record(String op, long wallNs, long cpuNs, double camS) {
            long camNs = (long) (camS * 1e9);
            long netNs = Math.max(0L, wallNs - camNs);
            totalIoWallNs += wallNs;
            totalCameraProcessingNs += camNs;
            totalNetworkCommNs += netNs;
            totalLinkCpuNs += Math.max(0L, cpuNs);
            rpcCount++;
            callsByOp.merge(op, 1, Integer::sum);
        }

        @Override
        public IdentityResult verifyIdentity(double timeoutS) {
            long t0 = System.nanoTime();
            long c0 = processCpuTimeNs();
            IdentityResult r = inner.verifyIdentity(timeoutS);
            record("verify_identity", System.nanoTime() - t0, processCpuTimeNs() - c0, 0.0);
            return r;
        }

        @Override
        public RecModeResult ensureRecMode(double timeoutS) {
            long t0 = System.nanoTime();
            long c0 = processCpuTimeNs();
            RecModeResult r = inner.ensureRecMode(timeoutS);
            record("ensure_rec_mode", System.nanoTime() - t0, processCpuTimeNs() - c0, 0.0);
            return r;
        }

        @Override
        public CameraSnapshot readSnapshot(double timeoutS) {
            long t0 = System.nanoTime();
            long c0 = processCpuTimeNs();
            CameraSnapshot r = inner.readSnapshot(timeoutS);
            record("read_snapshot", System.nanoTime() - t0, processCpuTimeNs() - c0, 0.0);
            return r;
        }

        @Override
        public ShutterResponse takePicture(double timeoutS) {
            long t0 = System.nanoTime();
            long c0 = processCpuTimeNs();
            ShutterResponse r = inner.takePicture(timeoutS);
            double camS = inner.consumeLastCameraProcessingS();
            record("take_picture", System.nanoTime() - t0, processCpuTimeNs() - c0, camS);
            return r;
        }

        @Override
        public ShutterResponse awaitPicture(double timeoutS) {
            long t0 = System.nanoTime();
            long c0 = processCpuTimeNs();
            ShutterResponse r = inner.awaitPicture(timeoutS);
            double camS = inner.consumeLastCameraProcessingS();
            record("await_picture", System.nanoTime() - t0, processCpuTimeNs() - c0, camS);
            return r;
        }
    }
}
