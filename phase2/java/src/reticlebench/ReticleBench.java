package reticlebench;

import java.lang.management.ManagementFactory;
import java.lang.management.MemoryMXBean;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.function.Supplier;
import reticlebench.CameraLinks.HttpCameraLink;
import reticlebench.CameraLinks.IdentityResult;
import reticlebench.CaptureRunner.WorkloadSpec;
import reticlebench.SonyProtocol.CameraSnapshot;
import reticlebench.SonyProtocol.RpcResult;

/**
 * CLI entrypoint for the Phase 2 Java benchmark harness.
 *
 * Modes:
 *   --microbench [--warmup-iters N] [--measured-iters M]
 *   --startup-probe --endpoint URL --descriptor-url URL [--hold-for-rss]
 *   --workload-json PATH --endpoint URL --descriptor-url URL --output PATH
 *                   [--in-jvm-warmup-frames N] [--sim-base-url URL] [--hold-for-rss]
 */
public final class ReticleBench {

    private static final long T_CLASS_INIT_NS = System.nanoTime();
    private static final MemoryMXBean MEMORY_BEAN = ManagementFactory.getMemoryMXBean();

    public static void main(String[] args) throws Exception {
        long tMainEntryNs = System.nanoTime();
        Map<String, String> opts = parseArgs(args);
        boolean holdForRss = opts.containsKey("hold-for-rss");

        if (opts.containsKey("microbench")) {
            int warmup = Integer.parseInt(opts.getOrDefault("warmup-iters", "5000"));
            int measured = Integer.parseInt(opts.getOrDefault("measured-iters", "5000"));
            Map<String, Object> result = runMicrobench(warmup, measured);
            String outPath = opts.get("output");
            if (outPath != null && !outPath.isBlank()) {
                Files.writeString(Path.of(outPath), JsonCodec.stringify(result), StandardCharsets.UTF_8);
            } else {
                System.out.println(JsonCodec.stringify(result));
                System.out.flush();
            }
            maybeHold(holdForRss);
            return;
        }

        if (opts.containsKey("startup-probe")) {
            String endpoint = opts.getOrDefault("endpoint", "");
            String descriptorUrl = opts.getOrDefault("descriptor-url", "");
            Map<String, Object> result = runStartupProbe(endpoint, descriptorUrl, tMainEntryNs);
            System.out.println(JsonCodec.stringify(result));
            System.out.flush();
            maybeHold(holdForRss);
            return;
        }

        String workloadPath = opts.get("workload-json");
        if (workloadPath == null || workloadPath.isBlank()) {
            System.err.println("Missing --workload-json, --microbench, or --startup-probe");
            System.exit(2);
        }

        String endpoint = opts.getOrDefault("endpoint", "");
        String descriptorUrl = opts.getOrDefault("descriptor-url", "");
        String outputPath = opts.getOrDefault("output", "");
        String simBaseUrl = opts.getOrDefault("sim-base-url", "");
        int warmupFrames = Integer.parseInt(opts.getOrDefault("in-jvm-warmup-frames", "0"));

        String rawSpec = Files.readString(Path.of(workloadPath), StandardCharsets.UTF_8);
        WorkloadSpec spec = WorkloadSpec.fromMap(JsonCodec.parseObject(rawSpec));

        // Optional in-JVM JIT warm-up inside the same process before resetting simulator and running measured workload.
        double inJvmWarmupS = 0.0;
        if (warmupFrames > 0) {
            long wt0 = System.nanoTime();
            WorkloadSpec warmSpec = spec.forWarmup(warmupFrames);
            if ("http".equals(spec.transport()) && !simBaseUrl.isBlank()) {
                postSimControl(simBaseUrl + "/_bench/configure", zeroDelayProfileJson());
            }
            CaptureRunner.executeWorkload(warmSpec, endpoint, descriptorUrl, false);
            inJvmWarmupS = (System.nanoTime() - wt0) / 1e9;
            if ("http".equals(spec.transport()) && !simBaseUrl.isBlank()) {
                Map<String, Object> specObj = JsonCodec.parseObject(rawSpec);
                postSimControl(simBaseUrl + "/_bench/configure", JsonCodec.stringify(specObj.get("sim")));
            }
        }

        // Notify parent right before measured run starts if it wants live pre-run RSS
        if (holdForRss) {
            System.out.println("BEFORE_RUN");
            System.out.flush();
            waitForLine();
        }

        Map<String, Object> result = CaptureRunner.executeWorkload(spec, endpoint, descriptorUrl, true);
        result.put("jvm_warmup_frames", warmupFrames);
        result.put("jvm_warmup_wall_s", CaptureRunner.round(inJvmWarmupS, 6));

        String json = JsonCodec.stringify(result);
        if (!outputPath.isBlank()) {
            Files.writeString(Path.of(outputPath), json, StandardCharsets.UTF_8);
        } else {
            System.out.println(json);
            System.out.flush();
        }

        maybeHold(holdForRss);
    }

    private static void maybeHold(boolean hold) throws Exception {
        if (!hold) return;
        System.out.println("DONE");
        System.out.flush();
        waitForLine();
    }

    private static void waitForLine() throws Exception {
        int b;
        while ((b = System.in.read()) != -1) {
            if (b == '\n') break;
        }
    }

    private static String zeroDelayProfileJson() {
        Map<String, Object> p = new LinkedHashMap<>();
        p.put("network_latency_ms", 0.0);
        p.put("exposure_ms", 0.0);
        p.put("processing_ms", 0.0);
        p.put("ready_busy_polls", 0);
        p.put("disconnect_every_n_frames", 0);
        p.put("disconnect_duration_ms", 0.0);
        p.put("use_long_exposure_40403", false);
        p.put("shutter_speed", "1/100");
        return JsonCodec.stringify(p);
    }

    private static void postSimControl(String url, String jsonBody) throws Exception {
        HttpClient client = HttpClient.newBuilder()
                .version(HttpClient.Version.HTTP_1_1)
                .connectTimeout(Duration.ofSeconds(5))
                .build();
        HttpRequest req = HttpRequest.newBuilder()
                .uri(URI.create(url))
                .timeout(Duration.ofSeconds(10))
                .header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(jsonBody))
                .build();
        HttpResponse<String> resp = client.send(req, HttpResponse.BodyHandlers.ofString());
        if (resp.statusCode() != 200) {
            throw new RuntimeException("Simulator control POST " + url + " returned " + resp.statusCode());
        }
    }

    // --------------------------------------------------- startup probe

    private static Map<String, Object> runStartupProbe(String endpoint, String descriptorUrl, long tMainEntryNs) {
        long c0 = CameraLinks.processCpuTimeNs();
        long t0 = System.nanoTime();

        HttpCameraLink link = new HttpCameraLink(endpoint, descriptorUrl);
        try {
            IdentityResult id = link.verifyIdentity(10.0);
            if (id.identity() == null) {
                throw new RuntimeException("startup identity check failed: " + id.error());
            }
            CameraSnapshot snap = link.readSnapshot(10.0);
            if (!snap.isReadyForCapture()) {
                throw new RuntimeException("startup camera not ready: " + snap.cameraStatus);
            }
        } finally {
            link.close();
        }

        double initVerifyMs = (System.nanoTime() - t0) / 1e6;
        double classInitMs = Math.max(0.0, (tMainEntryNs - T_CLASS_INIT_NS) / 1e6);
        double cpuMs = Math.max(0.0, (CameraLinks.processCpuTimeNs() - c0) / 1e6);
        double heapMib = MEMORY_BEAN.getHeapMemoryUsage().getUsed() / (1024.0 * 1024.0);
        double nonHeapMib = MEMORY_BEAN.getNonHeapMemoryUsage().getUsed() / (1024.0 * 1024.0);

        Map<String, Object> res = new LinkedHashMap<>();
        res.put("class_init_ms", CaptureRunner.round(classInitMs, 3));
        res.put("init_verify_ms", CaptureRunner.round(initVerifyMs, 3));
        res.put("worker_cpu_ms", CaptureRunner.round(cpuMs, 3));
        res.put("jvm_heap_mib", CaptureRunner.round(heapMib, 3));
        res.put("jvm_non_heap_mib", CaptureRunner.round(nonHeapMib, 3));
        return res;
    }

    // --------------------------------------------------- protocol microbench

    private static volatile Object blackhole;

    private static Map<String, Object> runMicrobench(int warmupIters, int measuredIters) {
        List<Object> eventResult = SonyProtocol.buildA7iiEventResult(
                "IDLE", true, "Memory Card 1", 1228, "1/100");
        Map<String, Object> eventPayload = new LinkedHashMap<>();
        eventPayload.put("id", 42);
        eventPayload.put("result", eventResult);
        String eventJsonStr = JsonCodec.stringify(eventPayload);

        Map<String, Object> rpcReqBody = new LinkedHashMap<>();
        rpcReqBody.put("method", "getEvent");
        rpcReqBody.put("params", List.of(Boolean.FALSE));
        rpcReqBody.put("id", 42);
        rpcReqBody.put("version", "1.3");

        String descriptorXml = SonyProtocol.buildDescriptorXml(8080);

        Map<String, Object> shutterPayload = new LinkedHashMap<>();
        shutterPayload.put("result", List.of(List.of("http://127.0.0.1:8080/postview/IMG0001.JPG")));
        RpcResult shutterRpc = new RpcResult(
                "actTakePicture", "http://127.0.0.1:8080/sony/camera", 200, 10.0, shutterPayload, null);
        List<String> postviews = List.of("http://127.0.0.1:8080/postview/IMG0001.JPG");

        Map<String, Supplier<Object>> ops = new LinkedHashMap<>();
        ops.put("json_rpc_encode", () -> JsonCodec.stringify(rpcReqBody));
        ops.put("json_rpc_decode_get_event", () -> JsonCodec.parseObject(eventJsonStr));
        ops.put("event_flatten_and_storage_extract", () -> {
            var flat = SonyProtocol.flattenEventResult(eventResult);
            return SonyProtocol.extractStorageStatus(flat, eventResult);
        });
        ops.put("shutter_rpc_classify", () -> SonyProtocol.classifyShutterRpc(shutterRpc, postviews));
        ops.put("descriptor_xml_and_udn_parse", () -> SonyProtocol.parseDescriptorXml(descriptorXml));

        Map<String, Object> coldOps = new LinkedHashMap<>();
        Map<String, Object> warmedOps = new LinkedHashMap<>();
        int coldSampleCount = Math.min(200, Math.max(20, measuredIters / 10));

        for (Map.Entry<String, Supplier<Object>> entry : ops.entrySet()) {
            String name = entry.getKey();
            Supplier<Object> fn = entry.getValue();

            // 1. Cold (pre-JIT warm-up) batch
            List<Double> coldSamples = new ArrayList<>(coldSampleCount);
            long coldCpu0 = CameraLinks.processCpuTimeNs();
            for (int i = 0; i < coldSampleCount; i++) {
                long t0 = System.nanoTime();
                blackhole = fn.get();
                coldSamples.add((System.nanoTime() - t0) / 1e6);
            }
            double coldCpuMs = Math.max(0.0, (CameraLinks.processCpuTimeNs() - coldCpu0) / 1e6);
            Map<String, Object> coldStat = CaptureRunner.computeStats(coldSamples, 6);
            coldStat.put("total_cpu_ms", CaptureRunner.round(coldCpuMs, 3));
            coldOps.put(name, coldStat);

            // 2. Explicit JVM JIT warm-up
            for (int i = 0; i < warmupIters; i++) {
                blackhole = fn.get();
            }

            // 3. Warmed-up measured iterations
            List<Double> samples = new ArrayList<>(measuredIters);
            long cpu0 = CameraLinks.processCpuTimeNs();
            for (int i = 0; i < measuredIters; i++) {
                long t0 = System.nanoTime();
                blackhole = fn.get();
                samples.add((System.nanoTime() - t0) / 1e6);
            }
            double cpuMs = Math.max(0.0, (CameraLinks.processCpuTimeNs() - cpu0) / 1e6);
            Map<String, Object> stat = CaptureRunner.computeStats(samples, 6);
            stat.put("total_cpu_ms", CaptureRunner.round(cpuMs, 3));
            warmedOps.put(name, stat);
        }

        Map<String, Object> res = new LinkedHashMap<>();
        res.put("warmup_iters", warmupIters);
        res.put("measured_iters", measuredIters);
        res.put("cold_sample_iters", coldSampleCount);
        res.put("event_payload_bytes", eventJsonStr.getBytes(StandardCharsets.UTF_8).length);
        res.put("descriptor_xml_bytes", descriptorXml.getBytes(StandardCharsets.UTF_8).length);
        res.put("cold_operations_ms", coldOps);
        res.put("operations_ms", warmedOps);
        res.put("blackhole_non_null", blackhole != null);
        return res;
    }

    private static Map<String, String> parseArgs(String[] args) {
        Map<String, String> map = new LinkedHashMap<>();
        for (int i = 0; i < args.length; i++) {
            String a = args[i];
            if (a.startsWith("--")) {
                String key = a.substring(2);
                if (i + 1 < args.length && !args[i + 1].startsWith("--")) {
                    map.put(key, args[++i]);
                } else {
                    map.put(key, "true");
                }
            }
        }
        return map;
    }
}
