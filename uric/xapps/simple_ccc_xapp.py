"""Simple CCC xApp (port of srsRAN oran-sc-ric ``simple_ccc_xapp.py``).

Every ``step_period`` seconds (default 5) it sends an E2SM-CCC cell level control
request (style 2) for the ``O-RRMPolicyRatio`` RAN configuration structure,
cycling the max PRB ratio through 25, 50, 75 and 100 % (min 10 %, dedicated
100 %), for slice SST ``sst`` (default 1).

The target is ``e2_node_id`` when given, otherwise every connected E2 node that
supports E2SM-CCC; the controlled cell is the first cell the node advertises for
``O-RRMPolicyRatio``.

It runs inside the RIC (``uric --xapp uric.xapps.simple_ccc_xapp``) or standalone::

    python -m uric.xapps.simple_ccc_xapp --ric 127.0.0.1:4560 [--e2_node_id gnb_00101_e00]
"""

import argparse
import datetime
import signal

from uric.xapp import RICError, xAppBase

# (min_prb_ratio, max_prb_ratio) applied cyclically, as in simple_ccc_xapp.py
PRB_SCHEDULE = [(10, 25), (10, 50), (10, 75), (10, 100)]


class SimpleCCCXapp(xAppBase):
    name = "simple-ccc"
    version = "1.0.0"
    description = "Cycles the O-RRMPolicyRatio max PRB ratio of a cell through 25/50/75/100% (E2SM-CCC)"

    def __init__(self, config, ric_address=None):
        super().__init__(config, ric_address)
        self.step_period = float(self.config.get("step_period", 5.0))
        self.dedicated_prb_ratio = int(self.config.get("dedicated_prb_ratio", 100))
        self.sst = int(self.config.get("sst", 1))
        self.results = {}   # e2_node_id -> last control result

    def ccc_nodes(self, e2_node_id=None):
        if e2_node_id is not None:
            return [e2_node_id]
        return [n["id"] for n in self.get_e2_nodes()
                if any(f["service_model"] == "CCC" for f in n["ran_functions"])]

    @xAppBase.start_function
    def start(self, e2_node_id=None):
        step = 0
        while self.running:
            min_prb_ratio, max_prb_ratio = PRB_SCHEDULE[step % len(PRB_SCHEDULE)]
            try:
                nodes = self.ccc_nodes(e2_node_id)
            except RICError as e:
                self.log.warning("%s", e)
                nodes = []
            if not nodes:
                self.log.info("No E2 node with E2SM-CCC connected, waiting...")
            for node in nodes:
                current_time = datetime.datetime.now()
                self.log.info("%s Send RIC Control Request to E2 node ID: %s E2SM-CCC:O-RRMPolicyRatio, "
                              "PRB_min_ratio: %d, PRB_max_ratio: %d", current_time.strftime("%H:%M:%S"), node,
                              min_prb_ratio, max_prb_ratio)
                try:
                    res = self.e2sm_ccc.control_o_rrm_policy_ratio(node, min_prb_ratio, max_prb_ratio,
                                                                   dedicated_prb_ratio=self.dedicated_prb_ratio,
                                                                   sst=self.sst)
                    ok = bool(res and res["success"])
                    self.results[node] = {"max_prb_ratio": max_prb_ratio,
                                          "result": "ack" if ok else f"failure: {res and res['cause']}"}
                    if not ok:
                        self.log.warning("%s: control refused: %s", node, res and res["cause"])
                except RICError as e:
                    self.results[node] = {"max_prb_ratio": max_prb_ratio, "result": f"error: {e}"}
                    self.log.warning("%s: %s", node, e)
            if nodes:
                step += 1
            self.set_status(nodes=self.results)
            self.sleep(self.step_period)


if __name__ == "__main__":
    import logging

    parser = argparse.ArgumentParser(description="uric simple CCC xApp")
    parser.add_argument("--config", type=str, default="", help="xApp config file path (JSON)")
    parser.add_argument("--ric", type=str, default=None, help="RIC xApp interface host:port (default 127.0.0.1:4560)")
    parser.add_argument("--e2_node_id", type=str, default=None,
                        help="E2 Node ID (default: every connected node supporting E2SM-CCC)")
    parser.add_argument("--ran_func_id", type=int, default=None, help="E2SM-CCC RAN function ID (default: auto)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    # Create the xApp.
    myXapp = SimpleCCCXapp(args.config, ric_address=args.ric)
    if args.ran_func_id is not None:
        myXapp.e2sm_ccc.set_ran_func_id(args.ran_func_id)

    # Connect exit signals.
    signal.signal(signal.SIGQUIT, myXapp.signal_handler)
    signal.signal(signal.SIGTERM, myXapp.signal_handler)
    signal.signal(signal.SIGINT, myXapp.signal_handler)

    # Start the xApp.
    myXapp.start(args.e2_node_id)
