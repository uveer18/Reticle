package reticlebench;

import java.io.StringReader;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import javax.xml.parsers.DocumentBuilder;
import javax.xml.parsers.DocumentBuilderFactory;
import org.w3c.dom.Document;
import org.w3c.dom.Element;
import org.w3c.dom.Node;
import org.w3c.dom.NodeList;
import org.xml.sax.InputSource;

/**
 * Equivalent Sony ScalarWebAPI protocol codec, UPnP descriptor XML/UDN parser,
 * getEvent normalizer (including real Sony A7 II nested storageInformation),
 * and shutter RPC outcome classifier matching Phase 0 + Phase 1.
 */
public final class SonyProtocol {

    public static final String BENCH_UDN = "uuid:000000001000-1010-8000-9E50D15C5474";

    public static final List<String> A7II_AVAILABLE_APIS = List.of(
            "getApplicationInfo", "getVersions", "getMethodTypes", "getAvailableApiList",
            "getEvent", "startRecMode", "stopRecMode", "setCameraFunction",
            "getCameraFunction", "getSupportedCameraFunction", "getAvailableCameraFunction",
            "getShootMode", "setShootMode", "getSupportedShootMode", "getAvailableShootMode",
            "actTakePicture", "awaitTakePicture", "startLiveview", "stopLiveview",
            "startLiveviewWithSize", "getLiveviewSize", "getSupportedLiveviewSize",
            "getAvailableLiveviewSize", "setLiveviewFrameInfo", "getLiveviewFrameInfo",
            "getShutterSpeed", "setShutterSpeed", "getSupportedShutterSpeed", "getAvailableShutterSpeed",
            "getIsoSpeedRate", "setIsoSpeedRate", "getSupportedIsoSpeedRate", "getAvailableIsoSpeedRate",
            "getFNumber", "setFNumber", "getSupportedFNumber", "getAvailableFNumber",
            "getExposureMode", "setExposureMode", "getSupportedExposureMode", "getAvailableExposureMode",
            "getExposureCompensation", "setExposureCompensation",
            "getSupportedExposureCompensation", "getAvailableExposureCompensation",
            "getWhiteBalance", "setWhiteBalance", "getSupportedWhiteBalance", "getAvailableWhiteBalance",
            "getFocusMode", "setFocusMode", "getSupportedFocusMode", "getAvailableFocusMode",
            "getPostviewImageSize", "setPostviewImageSize",
            "getSupportedPostviewImageSize", "getAvailablePostviewImageSize",
            "getSelfTimer", "setSelfTimer", "getSupportedSelfTimer", "getAvailableSelfTimer",
            "getFlashMode", "setFlashMode", "getSupportedFlashMode", "getAvailableFlashMode",
            "getStorageInformation", "getBatteryInfo", "getTouchAFPosition", "getProgramShift"
    );

    public static final Set<String> A7II_API_SET = Collections.unmodifiableSet(new HashSet<>(A7II_AVAILABLE_APIS));

    private static final Set<Integer> RETRYABLE_ERROR_CODES = Set.of(1, 51, 40400, 40401, 40402);

    private SonyProtocol() {}

    // --------------------------------------------------- realistic A7 II builders (microbench)

    public static List<Object> buildA7iiEventResult(
            String cameraStatus,
            boolean actAvailable,
            String storageId,
            int recordableImages,
            String shutterSpeed) {
        List<String> apis = new ArrayList<>(A7II_AVAILABLE_APIS.size());
        for (String api : A7II_AVAILABLE_APIS) {
            if (actAvailable || !"actTakePicture".equals(api)) {
                apis.add(api);
            }
        }
        List<Object> result = new ArrayList<>(Collections.nCopies(35, null));
        Map<String, Object> m0 = new LinkedHashMap<>();
        m0.put("type", "availableApiList");
        m0.put("names", apis);
        result.set(0, m0);

        Map<String, Object> m1 = new LinkedHashMap<>();
        m1.put("type", "cameraStatus");
        m1.put("cameraStatus", cameraStatus);
        result.set(1, m1);

        Map<String, Object> m2 = new LinkedHashMap<>();
        m2.put("type", "zoomInformation");
        m2.put("zoomPosition", 0);
        m2.put("zoomNumberBox", 0);
        m2.put("zoomIndexCurrentBox", 0);
        m2.put("zoomPositionCurrentBox", 0);
        result.set(2, m2);

        Map<String, Object> m3 = new LinkedHashMap<>();
        m3.put("type", "liveviewStatus");
        m3.put("liveviewStatus", Boolean.FALSE);
        result.set(3, m3);

        Map<String, Object> storage = new LinkedHashMap<>();
        storage.put("type", "storageInformation");
        storage.put("storageID", storageId);
        storage.put("recordTarget", Boolean.TRUE);
        storage.put("numberOfRecordableImages", recordableImages);
        storage.put("recordableTime", -1);
        storage.put("storageDescription", "Storage Media");
        result.set(10, List.of(storage));

        Map<String, Object> m12 = new LinkedHashMap<>();
        m12.put("type", "cameraFunction");
        m12.put("currentCameraFunction", "Remote Shooting");
        result.set(12, m12);

        Map<String, Object> m21 = new LinkedHashMap<>();
        m21.put("type", "shootMode");
        m21.put("currentShootMode", "still");
        m21.put("shootModeCandidates", List.of("still", "movie"));
        result.set(21, m21);

        Map<String, Object> m32 = new LinkedHashMap<>();
        m32.put("type", "shutterSpeed");
        m32.put("currentShutterSpeed", shutterSpeed);
        m32.put("shutterSpeedCandidates", List.of("1/100", "1\"", "5\"", "30\""));
        result.set(32, m32);

        return result;
    }

    public static String buildDescriptorXml(int port) {
        return "<?xml version=\"1.0\"?>\n"
                + "<root xmlns=\"urn:schemas-upnp-org:device-1-0\" xmlns:av=\"urn:schemas-sony-com:av\">\n"
                + "  <device>\n"
                + "    <friendlyName>ILCE-7M2</friendlyName>\n"
                + "    <modelName>SonyImagingDevice</modelName>\n"
                + "    <UDN>" + BENCH_UDN + "</UDN>\n"
                + "    <av:X_ScalarWebAPI_DeviceInfo>\n"
                + "      <av:X_ScalarWebAPI_Version>1.0</av:X_ScalarWebAPI_Version>\n"
                + "      <av:X_ScalarWebAPI_ServiceList>\n"
                + "        <av:X_ScalarWebAPI_Service>\n"
                + "          <av:X_ScalarWebAPI_ServiceType>camera</av:X_ScalarWebAPI_ServiceType>\n"
                + "          <av:X_ScalarWebAPI_ActionList_URL>http://127.0.0.1:" + port + "/sony</av:X_ScalarWebAPI_ActionList_URL>\n"
                + "        </av:X_ScalarWebAPI_Service>\n"
                + "      </av:X_ScalarWebAPI_ServiceList>\n"
                + "    </av:X_ScalarWebAPI_DeviceInfo>\n"
                + "  </device>\n"
                + "</root>\n";
    }

    // --------------------------------------------------- UPnP XML descriptor parsing

    public record DescriptorInfo(
            String friendlyName,
            String modelName,
            String udn,
            String serialNumber,
            String cameraEndpoint) {}

    private static final DocumentBuilderFactory XML_FACTORY = createXmlFactory();

    private static DocumentBuilderFactory createXmlFactory() {
        try {
            DocumentBuilderFactory dbf = DocumentBuilderFactory.newInstance();
            dbf.setNamespaceAware(true);
            dbf.setFeature("http://apache.org/xml/features/disallow-doctype-decl", true);
            return dbf;
        } catch (Exception e) {
            throw new ExceptionInInitializerError(e);
        }
    }

    public static DescriptorInfo parseDescriptorXml(String xml) {
        try {
            DocumentBuilder db = XML_FACTORY.newDocumentBuilder();
            Document doc = db.parse(new InputSource(new StringReader(xml)));

            String friendlyName = firstTagText(doc, "friendlyName");
            String modelName = firstTagText(doc, "modelName");
            String udn = firstTagText(doc, "UDN");
            String serial = firstTagText(doc, "serialNumber");
            String cameraEndpoint = null;

            NodeList services = doc.getElementsByTagNameNS("*", "X_ScalarWebAPI_Service");
            for (int i = 0; i < services.getLength(); i++) {
                Node node = services.item(i);
                if (node instanceof Element el) {
                    String svcType = firstChildText(el, "X_ScalarWebAPI_ServiceType");
                    String actionUrl = firstChildText(el, "X_ScalarWebAPI_ActionList_URL");
                    if ("camera".equals(svcType) && actionUrl != null) {
                        cameraEndpoint = actionUrl.endsWith("/")
                                ? actionUrl + "camera"
                                : actionUrl + "/camera";
                        break;
                    }
                }
            }
            return new DescriptorInfo(friendlyName, modelName, udn, serial, cameraEndpoint);
        } catch (Exception e) {
            throw new IllegalArgumentException("Failed to parse UPnP descriptor XML: " + e.getMessage(), e);
        }
    }

    private static String firstTagText(Document doc, String localName) {
        NodeList list = doc.getElementsByTagNameNS("*", localName);
        if (list.getLength() == 0) {
            return null;
        }
        String text = list.item(0).getTextContent();
        return text == null ? null : text.trim();
    }

    private static String firstChildText(Element parent, String localName) {
        NodeList list = parent.getElementsByTagNameNS("*", localName);
        if (list.getLength() == 0) {
            return null;
        }
        String text = list.item(0).getTextContent();
        return text == null ? null : text.trim();
    }

    // --------------------------------------------------- CameraIdentity

    public record CameraIdentity(
            String endpoint,
            String applicationName,
            String apiVersion,
            String modelName,
            String friendlyName,
            String udn,
            String serialNumber,
            String usn) {

        public boolean matches(CameraIdentity other) {
            if (other == null) return false;
            boolean strongCompared = false;
            if (udn != null && other.udn != null) {
                strongCompared = true;
                if (!udn.equalsIgnoreCase(other.udn)) return false;
            }
            if (serialNumber != null && other.serialNumber != null) {
                strongCompared = true;
                if (!serialNumber.equalsIgnoreCase(other.serialNumber)) return false;
            }
            if (usn != null && other.usn != null) {
                strongCompared = true;
                if (!usn.equalsIgnoreCase(other.usn)) return false;
            }
            if ((udn != null) != (other.udn != null)
                    || (serialNumber != null) != (other.serialNumber != null)) {
                return false;
            }
            if (applicationName != null && other.applicationName != null
                    && !applicationName.equals(other.applicationName)) {
                return false;
            }
            if (modelName != null && other.modelName != null
                    && !modelName.equals(other.modelName)) {
                return false;
            }
            if (friendlyName != null && other.friendlyName != null
                    && !friendlyName.equals(other.friendlyName)) {
                return false;
            }
            return strongCompared || (applicationName != null && other.applicationName != null);
        }
    }

    // --------------------------------------------------- getEvent flattening & storage

    @SuppressWarnings("unchecked")
    public static Map<String, Map<String, Object>> flattenEventResult(List<?> rawResult) {
        Map<String, Map<String, Object>> flat = new HashMap<>(16);
        if (rawResult == null) return flat;
        for (Object item : rawResult) {
            if (item instanceof Map<?, ?> m) {
                Object typeObj = m.get("type");
                if (typeObj instanceof String typeName && !typeName.isEmpty()) {
                    flat.put(typeName, (Map<String, Object>) m);
                }
            }
        }
        return flat;
    }

    @SuppressWarnings("unchecked")
    public static String extractStorageStatus(Map<String, Map<String, Object>> flat, List<?> rawResult) {
        Map<String, Object> storageEntry = flat.get("storageInformation");
        if (storageEntry == null && rawResult != null) {
            // Real Sony A7 II returns result[10] as a nested JSON array of storageInformation objects.
            for (Object slot : rawResult) {
                if (slot instanceof List<?> list) {
                    for (Object candidate : list) {
                        if (candidate instanceof Map<?, ?> m && "storageInformation".equals(m.get("type"))) {
                            Map<String, Object> casted = (Map<String, Object>) m;
                            if (Boolean.TRUE.equals(casted.get("recordTarget"))) {
                                storageEntry = casted;
                                break;
                            }
                            if (storageEntry == null) {
                                storageEntry = casted;
                            }
                        }
                    }
                    if (storageEntry != null) break;
                }
            }
        }
        if (storageEntry == null) {
            return null;
        }
        String storageId = stringOrNull(storageEntry.get("storageID"));
        if (storageId != null && "No Media".equalsIgnoreCase(storageId.trim())) {
            return "No Media";
        }
        Object recObj = storageEntry.get("numberOfRecordableImages");
        if (recObj instanceof Number n) {
            if (n.intValue() == 0) {
                return "Full";
            }
            if (n.intValue() > 0) {
                return "Normal";
            }
        }
        return storageId != null ? "Normal" : null;
    }

    public static Double parseShutterSpeedSeconds(String value) {
        if (value == null || value.isBlank()) return null;
        String s = value.trim();
        try {
            if (s.contains("/")) {
                String[] parts = s.split("/", 2);
                double num = Double.parseDouble(parts[0].trim());
                double den = Double.parseDouble(parts[1].trim());
                return den > 0 ? num / den : null;
            }
            if (s.endsWith("\"")) {
                return Double.parseDouble(s.substring(0, s.length() - 1).trim());
            }
            return Double.parseDouble(s);
        } catch (NumberFormatException e) {
            return null;
        }
    }

    // --------------------------------------------------- CameraSnapshot

    public static final class CameraSnapshot {
        public final String cameraStatus;
        public final Set<String> availableApis;
        public final String shootMode;
        public final String storageStatus;
        public final String shutterSpeed;
        public final Double exposureS;
        public final String transportError;
        public final String errorMessage;

        public CameraSnapshot(
                String cameraStatus,
                Set<String> availableApis,
                String shootMode,
                String storageStatus,
                String shutterSpeed,
                Double exposureS,
                String transportError,
                String errorMessage) {
            this.cameraStatus = cameraStatus;
            this.availableApis = availableApis != null ? availableApis : Collections.emptySet();
            this.shootMode = shootMode;
            this.storageStatus = storageStatus;
            this.shutterSpeed = shutterSpeed;
            this.exposureS = exposureS;
            this.transportError = transportError;
            this.errorMessage = errorMessage;
        }

        public String criticalInterventionReason() {
            if (storageStatus != null) {
                String low = storageStatus.toLowerCase(Locale.ROOT);
                if (low.contains("no media") || low.contains("no card") || low.contains("unmounted")) {
                    return "storage media missing: " + storageStatus;
                }
                if (low.contains("full") || low.contains("readonly") || low.contains("protected")) {
                    return "storage critical: " + storageStatus;
                }
            }
            return null;
        }

        public boolean isContradictory() {
            if ("IDLE".equals(cameraStatus) && !availableApis.contains("actTakePicture")) {
                return true;
            }
            return false;
        }

        public boolean isReadyForCapture() {
            if (transportError != null || errorMessage != null) return false;
            if (criticalInterventionReason() != null) return false;
            if (!"IDLE".equals(cameraStatus)) return false;
            if (!availableApis.contains("actTakePicture")) return false;
            return shootMode == null || "still".equalsIgnoreCase(shootMode);
        }

        public static CameraSnapshot fromEventResult(List<?> rawResult) {
            Map<String, Map<String, Object>> flat = flattenEventResult(rawResult);
            String status = null;
            Map<String, Object> cs = flat.get("cameraStatus");
            if (cs != null) {
                status = stringOrNull(cs.get("cameraStatus"));
            }
            Set<String> apis = new HashSet<>();
            Map<String, Object> apiMap = flat.get("availableApiList");
            if (apiMap != null && apiMap.get("names") instanceof List<?> names) {
                for (Object n : names) {
                    if (n instanceof String s) apis.add(s);
                }
            }
            String shootMode = null;
            Map<String, Object> sm = flat.get("shootMode");
            if (sm != null) {
                shootMode = stringOrNull(sm.get("currentShootMode"));
            }
            String shutter = null;
            Map<String, Object> ss = flat.get("shutterSpeed");
            if (ss != null) {
                shutter = stringOrNull(ss.get("currentShutterSpeed"));
            }
            String storage = extractStorageStatus(flat, rawResult);
            return new CameraSnapshot(
                    status,
                    apis,
                    shootMode,
                    storage,
                    shutter,
                    parseShutterSpeedSeconds(shutter),
                    null,
                    null);
        }

        public static CameraSnapshot transportFailure(String err) {
            return new CameraSnapshot(null, Collections.emptySet(), null, null, null, null, err, null);
        }
    }

    // --------------------------------------------------- Shutter RPC classification

    public enum ShutterCallOutcome {
        ACKNOWLEDGED,
        LONG_EXPOSURE,
        DEFINITIVE_RETRYABLE,
        NON_RETRYABLE,
        AMBIGUOUS
    }

    public record RpcResult(
            String method,
            String endpoint,
            Integer httpStatus,
            double latencyMs,
            Map<String, Object> payload,
            String transportError) {

        public boolean ok() {
            return transportError == null
                    && httpStatus != null && httpStatus == 200
                    && payload != null
                    && !payload.containsKey("error");
        }

        public Integer errorCode() {
            if (payload != null && payload.get("error") instanceof List<?> err && !err.isEmpty()) {
                if (err.get(0) instanceof Number n) return n.intValue();
            }
            return null;
        }

        public String errorMessage() {
            if (payload != null && payload.get("error") instanceof List<?> err && err.size() > 1) {
                return String.valueOf(err.get(1));
            }
            return null;
        }
    }

    public record ShutterResponse(
            ShutterCallOutcome outcome,
            List<String> postviewUrls,
            Integer errorCode,
            String errorMessage,
            String transportError) {}

    public static List<String> extractPostviewUrls(Map<String, Object> payload) {
        if (payload == null) return Collections.emptyList();
        Object res = payload.get("result");
        if (res instanceof List<?> outer && !outer.isEmpty() && outer.get(0) instanceof List<?> inner) {
            List<String> urls = new ArrayList<>(inner.size());
            for (Object u : inner) {
                if (u instanceof String s && !s.isEmpty()) urls.add(s);
            }
            return urls;
        }
        return Collections.emptyList();
    }

    public static ShutterResponse classifyShutterRpc(RpcResult rpc, List<String> postviewUrls) {
        if (rpc.transportError() != null) {
            return new ShutterResponse(
                    ShutterCallOutcome.AMBIGUOUS, Collections.emptyList(), null, null, rpc.transportError());
        }
        if (rpc.httpStatus() == null || rpc.httpStatus() != 200 || rpc.payload() == null) {
            return new ShutterResponse(
                    ShutterCallOutcome.AMBIGUOUS,
                    Collections.emptyList(),
                    null,
                    "unexpected HTTP status " + rpc.httpStatus(),
                    null);
        }
        Integer code = rpc.errorCode();
        String msg = rpc.errorMessage();
        if (code != null) {
            if (code == 40403) {
                return new ShutterResponse(
                        ShutterCallOutcome.LONG_EXPOSURE, Collections.emptyList(), code, msg, null);
            }
            if (RETRYABLE_ERROR_CODES.contains(code)) {
                return new ShutterResponse(
                        ShutterCallOutcome.DEFINITIVE_RETRYABLE, Collections.emptyList(), code, msg, null);
            }
            return new ShutterResponse(
                    ShutterCallOutcome.NON_RETRYABLE, Collections.emptyList(), code, msg, null);
        }
        List<String> urls = postviewUrls != null ? postviewUrls : extractPostviewUrls(rpc.payload());
        if (!urls.isEmpty()) {
            return new ShutterResponse(ShutterCallOutcome.ACKNOWLEDGED, urls, null, null, null);
        }
        return new ShutterResponse(
                ShutterCallOutcome.AMBIGUOUS,
                Collections.emptyList(),
                null,
                "malformed shutter acknowledgement",
                null);
    }

    private static String stringOrNull(Object o) {
        return o instanceof String s ? s : null;
    }
}
