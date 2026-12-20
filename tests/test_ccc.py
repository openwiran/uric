"""E2SM-CCC: codec, RIC support, e2sm_ccc xApp module and the simple CCC xApp."""

import asyncio
import json
import unittest

from uric.codec import ccc, e2ap
from uric.core.model import RANFunction
from uric.core.ric import NearRTRIC, RICConfig
from uric.sim.e2node import CCC_RAN_FUNCTION_ID, SimE2Node, World
from uric.xapp.manager import XAppManager


def srsran_o_rrm_policy_ratio(mcc, mnc, nr_cgi, sst, mn, mx, ded):
    """The documents built by srsRAN oran-sc-ric e2sm_ccc_module.control_o_rrm_policy_ratio."""
    member = lambda: [{"plmnId": {"mcc": mcc, "mnc": mnc}, "snssai": {"sst": sst}}]  # noqa: E731
    hdr = json.dumps({"controlHeaderFormat": {"ricStyleType": 2}}).encode("utf-8")
    msg = json.dumps({"controlMessageFormat": {"listOfCellsControlled": [{
        "cellGlobalId": {"plmnIdentity": {"mcc": mcc, "mnc": mnc}, "nRCellIdentity": nr_cgi},
        "listOfConfigurationStructures": [{
            "ranConfigurationStructureName": "O-RRMPolicyRatio",
            "oldValuesOfAttributes": {"ranConfigurationStructure": {
                "resourceType": "PRB_DL", "rRMPolicyMemberList": member(), "rRMPolicyMaxRatio": mx,
                "rRMPolicyMinRatio": mn, "rRMPolicyDedicatedRatio": ded}},
            "newValuesOfAttributes": {"ranConfigurationStructure": {
                "resourceType": "PRB_DL", "rRMPolicyMemberList": member(), "rRMPolicyMaxRatio": mx,
                "rRMPolicyMinRatio": mn, "rRMPolicyDedicatedRatio": ded}}}]}]}}).encode("utf-8")
    return hdr, msg


class TestCCCCodec(unittest.TestCase):
    def test_o_rrm_policy_ratio_is_byte_identical_to_srsran(self):
        for args in (("001", "01", "00066C000", 1, 10, 25, 100), ("999", "70", "00000E001", 2, 5, 80, 50)):
            self.assertEqual(ccc.o_rrm_policy_ratio_control(*args), srsran_o_rrm_policy_ratio(*args))

    def test_nr_cell_identity(self):
        self.assertEqual(ccc.nr_cell_identity(0x66C000), "00066C000")
        self.assertEqual(ccc.cell_global_id("001", "01", 0xE001)["nRCellIdentity"], "00000E001")

    def test_ran_function_definition(self):
        f = RANFunction.from_item(SimE2Node(0xE00).ran_function_items()[2])
        self.assertEqual((f.id, f.service_model), (CCC_RAN_FUNCTION_ID, "CCC"))
        caps = f.capabilities
        self.assertEqual(caps["name"]["short_name"], ccc.SHORT_NAME)
        self.assertEqual([c["nr_cell_identity"] for c in caps["cells"]], ["00000E000", "00000E001"])
        self.assertEqual(caps["cells"][0]["structures"][0]["name"], ccc.O_RRM_POLICY_RATIO)
        self.assertEqual(caps["control_styles"][0]["type"], 2)

    def test_invalid_payload(self):
        with self.assertRaises(ccc.CCCError):
            ccc.decode(b"\x00\x01 not json")
        with self.assertRaises(ccc.CCCError):
            ccc.decode_ran_function(b'{"something": "else"}')

    def test_control_request_envelope(self):
        hdr, msg = ccc.o_rrm_policy_ratio_control("001", "01", "00066C000", 1, 10, 50, 100)
        pdu = e2ap.decode(e2ap.encode("RICcontrolRequest", {
            "RICrequestID": e2ap.ric_request_id(1, 0), "RANfunctionID": 4, "RICcontrolHeader": hdr,
            "RICcontrolMessage": msg, "RICcontrolAckRequest": "ack"}))
        self.assertEqual(ccc.decode_control_header(pdu["RICcontrolHeader"])["style"], 2)
        self.assertEqual(ccc.decode_control_message(pdu["RICcontrolMessage"])["cells"][0]["cellGlobalId"]
                         ["nRCellIdentity"], "00066C000")


async def wait_for(cond, timeout=8.0):
    for _ in range(int(timeout / 0.05)):
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


def ccc_max_ratios(node):
    out = []
    for c in node.controls:
        if c.get("sm") == "CCC":
            structs = c["params"]["controlMessageFormat"]["listOfCellsControlled"][0]["listOfConfigurationStructures"]
            out.append(structs[0]["newValuesOfAttributes"]["ranConfigurationStructure"]["rRMPolicyMaxRatio"])
    return out


class TestCCCEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ric = NearRTRIC(RICConfig(e2_port=0, e2_transports=("tcp",), e2_host="127.0.0.1"))
        await self.ric.start()
        self.mgr = XAppManager(self.ric)
        world = World()
        self.nodes = [SimE2Node(0xF00 + i, n_ues=2, world=world) for i in range(2)]
        port = self.ric.listeners[0]["port"]
        self.tasks = [asyncio.create_task(n.run("127.0.0.1", port, "tcp", reconnect=False)) for n in self.nodes]
        self.assertTrue(await wait_for(lambda: len(self.ric.connected_nodes()) == 2))

    async def asyncTearDown(self):
        await self.mgr.stop_all()
        for n in self.nodes:
            await n.stop()
        for t in self.tasks:
            t.cancel()
        await self.ric.stop()

    async def test_simple_ccc_xapp_cycles_every_node(self):
        rec = await self.mgr.start(self.mgr.load("uric.xapps.simple_ccc_xapp", config={"step_period": 0.2}).name)
        self.assertEqual(rec.state, "running", rec.error)
        self.assertTrue(await wait_for(lambda: all(len(ccc_max_ratios(n)) >= 5 for n in self.nodes)))
        for n in self.nodes:
            self.assertEqual(ccc_max_ratios(n)[:5], [25, 50, 75, 100, 25])
            # the controlled cell is the node's first advertised cell
            cell = n.controls[0]["params"]["controlMessageFormat"]["listOfCellsControlled"][0]["cellGlobalId"]
            self.assertEqual(cell["nRCellIdentity"], ccc.nr_cell_identity(n.cells[0].nci))
        status = rec.session.status["nodes"]
        self.assertEqual(set(status), {"gnb_00101_f00", "gnb_00101_f01"})
        self.assertTrue(all(v["result"] == "ack" for v in status.values()), status)

    async def test_e2sm_ccc_module_outcome_and_failure(self):
        rec = await self.mgr.start(self.mgr.load("uric.xapps.simple_ccc_xapp",
                                                 config={"step_period": 3600}, start_args={"e2_node_id": "nope"}).name)
        x = rec.instance
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(None, lambda: x.e2sm_ccc.control_o_rrm_policy_ratio(
            "gnb_00101_f00", 10, 40, dedicated_prb_ratio=100, sst=2))
        self.assertTrue(res["success"])
        self.assertEqual(self.nodes[0].slice_quota[2], {"min": 10, "max": 40, "dedicated": 100})
        accepted = res["outcome"]["controlOutcomeFormat"]["listOfCellsControlled"][0]["listOfConfigurationStructuresAccepted"]
        self.assertEqual(accepted[0]["ranConfigurationStructureName"], "O-RRMPolicyRatio")
        # unknown cell: the node refuses and explains why in the outcome
        res = await loop.run_in_executor(None, lambda: x.e2sm_ccc.control_o_rrm_policy_ratio(
            "gnb_00101_f00", 10, 40, dedicated_prb_ratio=100, nr_cell_id="00066C000"))
        self.assertFalse(res["success"])
        failed = res["outcome"]["controlOutcomeFormat"]["listOfCellsControlled"][0]["listOfConfigurationStructuresFailed"]
        self.assertEqual(failed[0]["cause"], "unknown cell")
        # max < min is rejected locally, as in the srsRAN framework
        res = await loop.run_in_executor(None, lambda: x.e2sm_ccc.control_o_rrm_policy_ratio(
            "gnb_00101_f00", 50, 40, dedicated_prb_ratio=100))
        self.assertIsNone(res)
        self.assertEqual([c["nr_cell_identity"] for c in
                          await loop.run_in_executor(None, x.e2sm_ccc.get_cells, "gnb_00101_f01")],
                         ["00000F010", "00000F011"])


if __name__ == "__main__":
    unittest.main()
