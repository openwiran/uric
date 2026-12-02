import unittest

from uric.codec import e2ap, e2sm, kpm, rc
from uric.codec.asn import CodecError, aper_decode, float_to_real, real_to_float


class TestE2AP(unittest.TestCase):
    def test_setup_roundtrip(self):
        gid = e2ap.gnb_global_node_id("00101", 0xE00, 32, du_id=3)
        data = e2ap.encode("E2setupRequest", {
            "TransactionID": 7, "GlobalE2node-ID": gid,
            "RANfunctionsAdded": [{"ranFunctionID": 2, "ranFunctionDefinition": b"x",
                                   "ranFunctionRevision": 1, "ranFunctionOID": kpm.OID}],
            "E2nodeComponentConfigAddition": [{
                "e2nodeComponentInterfaceType": "f1",
                "e2nodeComponentID": ("e2nodeComponentInterfaceTypeF1", {"gNB-DU-ID": 3}),
                "e2nodeComponentConfiguration": {"e2nodeComponentRequestPart": b"a",
                                                 "e2nodeComponentResponsePart": b"b"}}]})
        msg = e2ap.decode(data)
        self.assertEqual(msg.name, "E2setupRequest")
        self.assertEqual(msg.procedure_code, 1)
        self.assertEqual(msg["TransactionID"], 7)
        self.assertEqual(msg["RANfunctionsAdded"][0]["ranFunctionID"], 2)
        self.assertEqual(e2ap.global_node_key(msg["GlobalE2node-ID"]), "gnb_00101_e00_du3")

    def test_subscription_request(self):
        data = e2ap.encode("RICsubscriptionRequest", {
            "RICrequestID": e2ap.ric_request_id(5, 9), "RANfunctionID": 2,
            "RICsubscriptionDetails": {"ricEventTriggerDefinition": kpm.event_trigger(500),
                                       "ricAction-ToBeSetup-List": [
                                           {"ricActionID": 1, "ricActionType": "report",
                                            "ricActionDefinition": kpm.action_format1(["A"], 500)}]}})
        msg = e2ap.decode(data)
        det = msg["RICsubscriptionDetails"]
        self.assertEqual(msg["RICrequestID"], {"ricRequestorID": 5, "ricInstanceID": 9})
        self.assertEqual(kpm.decode_event_trigger(det["ricEventTriggerDefinition"])["period_ms"], 500)
        self.assertEqual(det["ricAction-ToBeSetup-List"][0]["ricActionID"], 1)

    def test_unknown_ie_rejected(self):
        with self.assertRaises(CodecError):
            e2ap.encode("ResetRequest", {"TransactionID": 1, "RICrequestID": e2ap.ric_request_id(1, 1)})

    def test_plmn(self):
        for p in ("00101", "310410", "99970"):
            self.assertEqual(e2ap.bytes_to_plmn(e2ap.plmn_to_bytes(p)), p)
        self.assertEqual(e2ap.plmn_to_bytes("00101"), b"\x00\xf1\x10")

    def test_every_procedure_known(self):
        for name in ("E2setupRequest", "E2setupResponse", "RICindication", "RICcontrolRequest",
                     "RICserviceQuery", "ResetRequest", "E2RemovalRequest", "ErrorIndication",
                     "RICsubscriptionDeleteRequired", "E2nodeConfigurationUpdate"):
            self.assertIn(name, e2ap.PROCEDURES)


class TestKPM(unittest.TestCase):
    def test_ran_function(self):
        name = {"ranFunction-ShortName": kpm.SHORT_NAME, "ranFunction-E2SM-OID": kpm.OID,
                "ranFunction-Description": "KPM"}
        caps = kpm.decode_ran_function(kpm.ran_function_description(
            name, [{"type": 1, "name": "node", "metrics": ["A", "B"]}]))
        self.assertEqual(caps["service_model"], "KPM")
        self.assertEqual([m["name"] for m in caps["report_styles"][0]["metrics"]], ["A", "B"])

    def test_action_definitions(self):
        ue = e2sm.gnb_ueid(4)
        self.assertEqual(kpm.decode_action_definition(kpm.action_format1(["A"], 100))["format"], 1)
        self.assertEqual(kpm.decode_action_definition(kpm.action_format2(ue, ["A"]))["ue_id"], ue)
        d = kpm.decode_action_definition(kpm.action_format4([kpm.test_condition("sNSSAI", "equal", 1)], ["A"]))
        self.assertEqual(d["style"], 4)
        self.assertEqual(d["ue_conditions"][0]["testValue"], ("valueInt", 1))
        d = kpm.decode_action_definition(kpm.action_format5([ue, e2sm.gnb_ueid(5)], ["A"]))
        self.assertEqual(len(d["ue_ids"]), 2)

    def test_indications(self):
        hdr = kpm.indication_header(1_700_000_000.5)
        rep = kpm.decode_indication(hdr, kpm.indication_message_format1(["A", "B", "C"], [3, 2.5, None]))
        self.assertAlmostEqual(rep.timestamp, 1_700_000_000.5, places=3)
        self.assertEqual(rep.measurements, {"A": [3], "B": [2.5], "C": [None]})
        ue = e2sm.gnb_ueid(9)
        rep = kpm.decode_indication(hdr, kpm.indication_message_format3([(ue, ["X"], [-101.5])]))
        self.assertEqual(rep.latest("X", "gNB-UEID:9"), -101.5)
        rep = kpm.decode_indication(hdr, kpm.indication_message_format2(
            [("X", [{"matchingCondChoice": ("testCondInfo", kpm.test_condition("rSRP", "present"))}], [ue], 7)]))
        self.assertEqual(rep.measurements["X"], [7])
        self.assertIn("gNB-UEID:9", rep.ues)

    def test_real(self):
        for v in (0.0, 1.0, -2.75, 1e-6, 123456.789):
            self.assertAlmostEqual(real_to_float(float_to_real(v)), v)


class TestRC(unittest.TestCase):
    def test_nested_ran_parameters(self):
        params = rc.slice_prb_quota_params([{"sst": 1, "min": 5, "max": 50}, {"sst": 2, "sd": 7, "max": 60}])
        back = rc.decode_control_message(rc.control_message(params))["params"]
        self.assertEqual(back, params)

    def test_key_and_types(self):
        params = {1: rc.Key(5), 2: True, 3: 1.5, 4: b"\x01", 5: "x", 6: (5, 4), 7: [{8: 1}, {8: 2}]}
        back = rc.decode_control_message(rc.control_message(params))["params"]
        self.assertEqual(back[1], 5)
        self.assertEqual(back[6], (5, 4))
        self.assertEqual(back[7], [{8: 1}, {8: 2}])

    def test_handover(self):
        cgi = e2sm.nr_cgi("00101", 0xE001)
        p = rc.decode_control_message(rc.control_message(rc.handover_params(cgi)))["params"]
        self.assertEqual(rc.parse_handover_target(p), ("nr", "00101", 0xE001))
        h = rc.decode_control_header(rc.control_header(e2sm.gnb_ueid(1), 3, 1))
        self.assertEqual((h["style"], h["action"]), (3, 1))

    def test_ran_function_definition(self):
        name = {"ranFunction-ShortName": rc.SHORT_NAME, "ranFunction-E2SM-OID": rc.OID,
                "ranFunction-Description": "RC"}
        d = rc.ran_function_definition(name, control_styles=[{"type": 3, "name": "mob", "actions": [
            {"id": 1, "name": "HO", "params": [{"id": 1, "name": "a", "definition": {
                "kind": "structure", "params": [{"id": 2, "name": "b"}]}}]}]}])
        caps = rc.decode_ran_function(d)
        self.assertEqual(caps["control_styles"][0]["actions"][0]["params"][0]["definition"]["params"][0]["name"], "b")

    TYPED = {
        "1": {"list": [
            {"2": {"structure": {
                "3": {"structure": {"5": {"list": [{"6": {"structure": {
                    "7": {"type": "octets", "value": "00f110", "key": True},
                    "8": {"structure": {"9": {"type": "octets", "value": "01"}}}}}}]}}},
                "11": {"type": "int", "value": 10},
                "12": {"type": "int", "value": "50"}}}},
            {"2": {"structure": {"11": {"type": "int", "value": -3}}}}]},
        "20": {"type": "real", "value": 2.5},
        "21": {"type": "real", "value": 3},
        "22": {"type": "bool", "value": False},
        "23": {"type": "string", "value": "Cell (A) 1"},
        "24": {"type": "bits", "value": 5, "nbits": 4, "key": True},
        "25": {"type": "octets", "value": "0x DE:AD be ef"},
        "26": {"type": "int", "value": 2 ** 40},
    }

    def test_params_from_json(self):
        p = rc.params_from_json(self.TYPED)
        member = p[1][0][2][3][5][0][6]
        self.assertEqual(member[7], rc.Key(b"\x00\xf1\x10"))
        self.assertEqual(p[1][0][2][12], 50)
        self.assertEqual(p[20], 2.5)
        self.assertIsInstance(p[21], float)
        self.assertEqual(p[24], rc.Key((5, 4)))
        self.assertEqual(p[25], b"\xde\xad\xbe\xef")
        # the codec builder and the typed form produce the same bytes (key flags aside)
        built = rc.slice_prb_quota_params([{"sst": 1, "sd": None, "min": 3, "max": 40, "dedicated": 2}])
        self.assertEqual(rc.params_from_json(rc.params_to_json(built)), built)
        self.assertEqual(rc.control_message(rc.params_from_json(rc.params_to_json(built))), rc.control_message(built))

    def test_typed_json_roundtrip(self):
        msg = rc.control_message(rc.params_from_json(self.TYPED))
        back = rc.params_to_json(rc.decode_control_message(msg)["params"])

        def strip_keys(t):  # decoding drops key flags; values are normalised
            out = {}
            for k, n in t.items():
                if "structure" in n:
                    out[k] = {"structure": strip_keys(n["structure"])}
                elif "list" in n:
                    out[k] = {"list": [strip_keys(i) for i in n["list"]]}
                else:
                    out[k] = {kk: vv for kk, vv in n.items() if kk != "key"}
            return out
        exp = strip_keys(self.TYPED)
        exp["1"]["list"][0]["2"]["structure"]["12"]["value"] = 50
        exp["21"]["value"] = 3.0
        exp["25"]["value"] = "deadbeef"
        self.assertEqual(back, exp)
        self.assertNotIn("key", back["1"]["list"][0]["2"]["structure"]["3"]["structure"]["5"]["list"][0]["6"]
                         ["structure"]["7"])
        # key flags are on the wire
        raw = aper_decode(rc.ControlMessage, msg)["ric-controlMessage-formats"][1]["ranP-List"]
        kinds = {i["ranParameter-ID"]: i["ranParameter-valueType"][0] for i in raw}
        self.assertEqual(kinds[24], "ranP-Choice-ElementTrue")
        self.assertEqual(kinds[22], "ranP-Choice-ElementFalse")
        # params_to_json keeps Key flags of a python tree
        self.assertEqual(rc.params_to_json({1: rc.Key(7)}), {"1": {"type": "int", "value": 7, "key": True}})

    def test_typed_json_errors(self):
        def err(tree):
            with self.assertRaises(rc.ParamError) as cm:
                rc.params_from_json(tree)
            return str(cm.exception)
        good = self.TYPED["1"]["list"][0]["2"]["structure"]
        bad = {"1": {"list": [{"2": {"structure": dict(good, **{"11": {"type": "int", "value": 1.5}})}}]}}
        self.assertEqual(err(bad), "1[0].2.11: expected int")
        self.assertEqual(err({"1": {"list": [{"2": {"structure": {"3": {"type": "octets", "value": "abc"}}}}]}}),
                         "1[0].2.3: expected hex string (even number of hex digits)")
        self.assertTrue(err({"1": {"structure": {"x": {"type": "int", "value": 1}}}}).startswith("1.x: "))
        self.assertTrue(err({"0": {"type": "int", "value": 1}}).startswith("0: RAN parameter ID out of range"))
        self.assertTrue(err({"4294967296": {"type": "int", "value": 1}}).startswith("4294967296: "))
        self.assertTrue(err({"1": {"type": "float", "value": 1}}).startswith("1: type must be one of"))
        self.assertEqual(err({"1": {"type": "bool", "value": 1}}), "1: expected bool")
        self.assertEqual(err({"1": {"type": "real", "value": True}}), "1: expected real")
        self.assertEqual(err({"1": {"type": "bits", "value": 16, "nbits": 4}}), "1: value does not fit in 4 bits")
        self.assertIn("not allowed", err({"1": {"type": "string", "value": "a_b"}}))
        self.assertEqual(err({"1": {"list": []}}), "1: expected a non-empty list of structures")
        self.assertEqual(err({"1": {"list": [{"2": {"type": "int", "value": 1}}, {}]}}),
                         "1[1]: a structure needs at least one RAN parameter")
        self.assertEqual(err({"1": {"type": "int", "value": 1, "key": "yes"}}), "1: key must be true or false")
        self.assertEqual(err({"1": 5}), "1: expected an object (structure, list or element)")
        self.assertEqual(err([1]), "params must be an object {id: node}")
        self.assertEqual(rc.ParamError("1.2", "x").path, "1.2")

    def test_check_params(self):
        defs = [{"id": 1, "name": "L", "definition": {"kind": "list", "params": [
            {"id": 2, "name": "S", "definition": {"kind": "structure", "params": [{"id": 11, "name": "E"}]}}]}}]
        self.assertEqual(rc.check_params({1: [{2: {11: 5}}]}, defs), [])
        self.assertEqual(rc.check_params({1: [{2: {11: 5, 99: 1}}], 7: 1}, defs),
                         ["1[0].2.99: RAN parameter 99 is not in the action definition",
                          "7: RAN parameter 7 is not in the action definition"])
        self.assertEqual(rc.check_params({1: {2: {11: 5}}}, defs), ["1: expected LIST (L), got STRUCTURE"])
        self.assertEqual(rc.check_params({1: [{2: {11: {3: 1}}}]}, defs), ["1[0].2.11: expected ELEMENT (E), got STRUCTURE"])

    def test_templates(self):
        t = rc.control_templates("00101", target_nci=0xE001)
        p = rc.params_from_json(t["3/1"]["params"])
        self.assertEqual(rc.parse_handover_target(p), ("nr", "00101", 0xE001))
        self.assertEqual(rc.params_from_json(t["2/6"]["params"]),
                         rc.slice_prb_quota_params([{"sst": 1, "sd": 1, "min": 10, "max": 100, "dedicated": 5}]))

    def test_resolve_ueid(self):
        ues = [("gNB-UEID:7", "a", e2sm.gnb_ueid(7)), ("gNB-UEID:8", "b", e2sm.gnb_ueid(8)),
               ("gNB-UEID:9", "a", e2sm.gnb_ueid(9, ran_ueid=1)), ("gNB-UEID:9", "b", e2sm.gnb_ueid(9))]
        reg = lambda: ues  # noqa: E731
        self.assertEqual(e2sm.resolve_ueid("gNB-UEID:8", "a", reg), e2sm.gnb_ueid(8))
        self.assertEqual(e2sm.resolve_ueid(8, "a", reg), e2sm.gnb_ueid(8))         # global fallback
        self.assertEqual(e2sm.resolve_ueid(9, "b", reg), e2sm.gnb_ueid(9))         # node first
        self.assertEqual(e2sm.resolve_ueid(42, "a", reg), e2sm.gnb_du_ueid(42))    # OSC fallback
        self.assertEqual(e2sm.resolve_ueid(("x", {}), "a", None), ("x", {}))
        with self.assertRaises(ValueError):
            e2sm.resolve_ueid("gNB-UEID:1", "a", reg)
        with self.assertRaises(ValueError):
            e2sm.resolve_ueid(1.5, "a", reg)

    def test_ue_info_indication(self):
        ue, cgi = e2sm.gnb_ueid(3), e2sm.nr_cgi("00101", 1)
        d = rc.decode_indication(rc.indication_header_format1(1), rc.indication_message_format4([(ue, cgi, None)]))
        self.assertEqual(d["ues"]["gNB-UEID:3"]["cell"], cgi)


if __name__ == "__main__":
    unittest.main()
