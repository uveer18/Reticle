"""Tests for the Sony camera link boundary and RPC outcome classification."""

from __future__ import annotations

import unittest

from phase0.reticle0.rpc import RpcResult
from phase1.engine.camera import (
    CameraIdentity,
    CameraSnapshot,
    ShutterCallOutcome,
    SonyCameraLink,
    classify_shutter_rpc,
)
from phase1.tests.support import FakeClock, SimulatedCameraLink


def _rpc(
    method: str = "actTakePicture",
    *,
    payload: dict | None = None,
    http_status: int | None = 200,
    transport_error: str | None = None,
    timed_out: bool = False,
) -> RpcResult:
    return RpcResult(
        method=method,
        endpoint="http://127.0.0.1:10000/sony/camera",
        http_status=http_status,
        latency_ms=5.0,
        payload=payload,
        transport_error=transport_error,
        timed_out=timed_out,
    )


class CameraClassificationTests(unittest.TestCase):
    def test_shutter_classification_covers_all_outcomes(self) -> None:
        # Success
        res = classify_shutter_rpc(_rpc(payload={"result": [["http://cam/1.jpg"]]}), postview_urls=["http://cam/1.jpg"])
        self.assertEqual(res.outcome, ShutterCallOutcome.ACKNOWLEDGED)
        self.assertEqual(res.postview_urls, ("http://cam/1.jpg",))

        # Long exposure 40403
        res = classify_shutter_rpc(_rpc(payload={"error": [40403, "Still Capturing Not Finished"]}))
        self.assertEqual(res.outcome, ShutterCallOutcome.STILL_CAPTURING)

        # Definitive retryable rejections (51, 40401, 7, 40400)
        for code in (7, 51, 40400, 40401):
            res = classify_shutter_rpc(_rpc(payload={"error": [code, "retryable"]}))
            self.assertEqual(res.outcome, ShutterCallOutcome.DEFINITIVE_RETRYABLE, f"code={code}")

        # Definitive non-retryable rejections
        for code in (3, 5, 12, 14, 15, 403):
            res = classify_shutter_rpc(_rpc(payload={"error": [code, "non-retryable"]}))
            self.assertEqual(res.outcome, ShutterCallOutcome.DEFINITIVE_NON_RETRYABLE, f"code={code}")

        # Transport ambiguity and unclassified errors (1, 2)
        self.assertEqual(
            classify_shutter_rpc(_rpc(transport_error="timeout", timed_out=True)).outcome,
            ShutterCallOutcome.AMBIGUOUS,
        )
        for code in (1, 2, 99999):
            self.assertEqual(
                classify_shutter_rpc(_rpc(payload={"error": [code, "unknown"]})).outcome,
                ShutterCallOutcome.AMBIGUOUS,
                f"code={code}",
            )

    def test_snapshot_readiness_and_contradiction_detection(self) -> None:
        good = CameraSnapshot(camera_status="IDLE", available_apis=frozenset({"actTakePicture"}))
        self.assertTrue(good.is_ready_for_capture)
        self.assertFalse(good.is_contradictory)

        # IDLE but actTakePicture not available -> not ready
        no_api = CameraSnapshot(camera_status="IDLE", available_apis=frozenset({"getEvent"}))
        self.assertFalse(no_api.is_ready_for_capture)

        # StillCapturing AND actTakePicture available -> contradictory
        contradictory = CameraSnapshot(camera_status="StillCapturing", available_apis=frozenset({"actTakePicture"}))
        self.assertTrue(contradictory.is_contradictory)
        self.assertFalse(contradictory.is_ready_for_capture)

        # Missing camera status -> contradictory
        missing = CameraSnapshot(camera_status=None, available_apis=frozenset({"actTakePicture"}))
        self.assertTrue(missing.is_contradictory)

        # Critical storage status must override IDLE + actTakePicture readiness
        no_card = CameraSnapshot(
            camera_status="IDLE",
            available_apis=frozenset({"actTakePicture"}),
            storage_status="No Media",
        )
        self.assertIsNotNone(no_card.critical_intervention_reason)
        self.assertFalse(no_card.is_ready_for_capture)

    def test_sony_event_storage_information_detects_no_media_and_full_card(self) -> None:
        """Audit finding 3: real Sony getEvent storageInformation shapes must trigger critical storage."""
        for storage_obj in (
            {"type": "storageInformation", "storageID": "No Media", "recordTarget": False, "numberOfRecordableImages": 0},
            {"type": "storageInformation", "storageID": "Memory Card 1", "recordTarget": True, "numberOfRecordableImages": 0},
        ):
            responses = [
                _rpc(
                    "getEvent",
                    payload={
                        "result": [
                            {"type": "cameraStatus", "cameraStatus": "IDLE"},
                            {"type": "availableApiList", "names": ["actTakePicture", "getEvent"]},
                            storage_obj,
                        ]
                    },
                )
            ]

            class _StubRpc:
                is_simulated = True

                def call(self, method, params=None, *, version="1.0", timeout=10.0):
                    return responses.pop(0)

            link = SonyCameraLink("http://127.0.0.1:10000/sony/camera", client_factory=lambda _ep: _StubRpc())
            snap = link.read_snapshot()
            self.assertIsNotNone(snap.critical_intervention_reason, f"storage_obj={storage_obj}")
            self.assertFalse(snap.is_ready_for_capture, f"storage_obj={storage_obj}")

    def test_a7ii_nested_storage_information_array_no_media_overrides_readiness(self) -> None:
        """Recorded A7 II payload (11-remove-sd-card): result[10] is a nested array containing storageInformation."""
        # Verbatim recorded Sony A7 II getEvent structure (null slots omitted except index alignment)
        no_media_event = [
            {"type": "availableApiList", "names": ["actTakePicture", "awaitTakePicture", "getEvent"]},
            {"type": "cameraStatus", "cameraStatus": "IDLE"},
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            [
                {
                    "type": "storageInformation",
                    "storageID": "No Media",
                    "recordTarget": True,
                    "numberOfRecordableImages": -1,
                    "recordableTime": -1,
                    "storageDescription": "Storage Media",
                }
            ],
        ]
        healthy_card_event = list(no_media_event)
        healthy_card_event[10] = [
            {
                "type": "storageInformation",
                "storageID": "Memory Card 1",
                "recordTarget": True,
                "numberOfRecordableImages": 1247,
                "recordableTime": -1,
                "storageDescription": "Storage Media",
            }
        ]
        responses = [
            _rpc("getEvent", payload={"result": no_media_event}),
            _rpc("getEvent", payload={"result": healthy_card_event}),
        ]

        class _StubRpc:
            is_simulated = True

            def call(self, method, params=None, *, version="1.0", timeout=10.0):
                return responses.pop(0)

        link = SonyCameraLink("http://127.0.0.1:10000/sony/camera", client_factory=lambda _ep: _StubRpc())

        snap_no_media = link.read_snapshot()
        self.assertEqual(snap_no_media.storage_status, "No Media")
        self.assertIsNotNone(snap_no_media.critical_intervention_reason)
        self.assertFalse(snap_no_media.is_ready_for_capture)

        snap_ok = link.read_snapshot()
        self.assertEqual(snap_ok.storage_status, "Normal")
        self.assertIsNone(snap_ok.critical_intervention_reason)
        self.assertTrue(snap_ok.is_ready_for_capture)

    def test_identity_matching(self) -> None:
        # With matching stable UDN, IP change after rediscovery is accepted
        a = CameraIdentity(
            endpoint="http://192.168.122.1:8080/sony/camera",
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
            udn="uuid:00000000-0000-1000-8000-a408ea000001",
        )
        same_new_ip = CameraIdentity(
            endpoint="http://192.168.122.2:8080/sony/camera",
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
            udn="uuid:00000000-0000-1000-8000-a408ea000001",
        )
        # Different physical camera of the SAME model must be rejected!
        other_same_model = CameraIdentity(
            endpoint="http://192.168.122.2:8080/sony/camera",
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
            udn="uuid:00000000-0000-1000-8000-a408ea999999",
        )
        # Without stable device IDs, another endpoint with the same model must NOT be silently accepted
        weak_a = CameraIdentity(
            endpoint="http://192.168.122.1:8080/sony/camera",
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
        )
        weak_other_ip = CameraIdentity(
            endpoint="http://192.168.122.2:8080/sony/camera",
            application_name="Smart Remote Control",
            model_name="ILCE-7M2",
        )
        # Downgrade from known UDN to missing UDN must be rejected
        self.assertTrue(a.matches(same_new_ip))
        self.assertFalse(a.matches(other_same_model))
        self.assertFalse(a.matches(weak_other_ip))
        self.assertFalse(weak_a.matches(weak_other_ip))
        self.assertTrue(weak_a.matches(weak_a))

    def test_descriptor_udn_and_serial_extracted_for_identity(self) -> None:
        """Audit finding 5: UPnP UDN and serialNumber are extracted for stable identity."""
        from phase1.engine.camera import parse_descriptor_device_ids

        xml = (
            '<?xml version="1.0"?>'
            '<root xmlns="urn:schemas-upnp-org:device-1-0">'
            "  <device>"
            "    <modelName>ILCE-7M2</modelName>"
            "    <UDN>uuid:00000000-0000-1000-8000-a408ea112233</UDN>"
            "    <serialNumber>SN-998877</serialNumber>"
            "  </device>"
            "</root>"
        )
        udn, serial = parse_descriptor_device_ids(xml)
        self.assertEqual(udn, "uuid:00000000-0000-1000-8000-a408ea112233")
        self.assertEqual(serial, "SN-998877")

    def test_sony_camera_link_with_scripted_rpc(self) -> None:
        responses = [
            _rpc("getApplicationInfo", payload={"result": ["Smart Remote Control", "2.1.4"]}),
            _rpc("getVersions", payload={"result": [["1.0"]]}),
            _rpc("getMethodTypes", payload={"results": [["actTakePicture", [], ["string*"], "1.0"]]}),
            _rpc("getAvailableApiList", payload={"result": [["actTakePicture", "getEvent"]]}),
            _rpc(
                "getEvent",
                payload={
                    "result": [
                        {"type": "cameraStatus", "cameraStatus": "IDLE"},
                        {"type": "availableApiList", "names": ["actTakePicture", "getEvent"]},
                        {"type": "shutterSpeed", "currentShutterSpeed": '30"'},
                        {"type": "storageInformation", "storageInformation": [{"slotNumber": 1, "status": "Normal"}]},
                    ]
                },
            ),
            _rpc("actTakePicture", payload={"result": [["http://cam/IMG0001.JPG"]]}),
        ]

        class _StubRpc:
            is_simulated = True

            def call(self, method, params=None, *, version="1.0", timeout=10.0):
                return responses.pop(0)

        link = SonyCameraLink("http://127.0.0.1:10000/sony/camera", client_factory=lambda _ep: _StubRpc())
        ident, err = link.verify_identity()
        self.assertIsNone(err)
        self.assertEqual(ident.application_name, "Smart Remote Control")
        snap = link.read_snapshot()
        self.assertTrue(snap.is_ready_for_capture)
        self.assertEqual(snap.exposure_s, 30.0)
        shot = link.take_picture()
        self.assertEqual(shot.outcome, ShutterCallOutcome.ACKNOWLEDGED)

    def test_sony_camera_link_ensure_raw_enforces_still_quality_and_verifies_readback(self) -> None:
        """Audit finding 7: SonyCameraLink enforces RAW via setStillQuality + readback when supported."""
        from phase1.engine.camera import RawValidationStatus

        responses = [
            _rpc("getApplicationInfo", payload={"result": ["Smart Remote Control", "2.1.4"]}),
            _rpc("getVersions", payload={"result": [["1.0"]]}),
            _rpc(
                "getMethodTypes",
                payload={
                    "results": [
                        ["getAvailableStillQuality", [], ["{...}"], "1.0"],
                        ["getStillQuality", [], ["{...}"], "1.0"],
                        ["setStillQuality", ["{...}"], [], "1.0"],
                    ]
                },
            ),
            _rpc(
                "getAvailableApiList",
                payload={"result": [["getAvailableStillQuality", "getStillQuality", "setStillQuality"]]},
            ),
            _rpc(
                "getAvailableStillQuality",
                payload={"result": [{"stillQuality": "Fine", "candidate": ["RAW+JPEG", "Fine", "Standard"]}]},
            ),
            _rpc("setStillQuality", payload={"result": []}),
            _rpc("getStillQuality", payload={"result": [{"stillQuality": "RAW+JPEG"}]}),
        ]

        class _StubRpc:
            is_simulated = True

            def call(self, method, params=None, *, version="1.0", timeout=10.0):
                return responses.pop(0)

        link = SonyCameraLink("http://127.0.0.1:10000/sony/camera", client_factory=lambda _ep: _StubRpc())
        link.verify_identity()
        raw_res = link.ensure_raw_capture(enforce=True)
        self.assertEqual(raw_res.status, RawValidationStatus.ENFORCED)
        self.assertEqual(raw_res.current_quality, "RAW+JPEG")

    def test_simulated_camera_link_smoke(self) -> None:
        clock = FakeClock(0.0)
        sim = SimulatedCameraLink(clock)
        ident, err = sim.verify_identity()
        self.assertIsNone(err)
        self.assertIsNotNone(ident)
        self.assertTrue(sim.read_snapshot().is_ready_for_capture)
        self.assertEqual(sim.take_picture().outcome, ShutterCallOutcome.ACKNOWLEDGED)


if __name__ == "__main__":
    unittest.main()
