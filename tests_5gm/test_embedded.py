"""Test 2 (embedded mode): ``uric --xapp uric.xapps.gnb_manager_xapp`` (module spec) and a configuration file entry.

    python tests_5gm/test_embedded.py
"""

import json
import os
import signal
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import REPO, XAPP, check, get, port_open, post, ric, sim, stop, subs_of, summary, wait_for  # noqa: E402

RIC = "http://127.0.0.1:8080"


def main_checks(api, label):
    h = wait_for(lambda: (lambda c, d: d if c == 200 and d["nodes"] == 3 else None)(*get(api + "/api/health")), 30)
    check(f"{label}: embedded, 3 nodes", h and h["mode"] == "embedded" and h["nodes"] == 3, str(h and h["mode"]))
    ues = wait_for(lambda: (lambda l: l if len(l) >= 9 and len({u["node"] for u in l}) == 3 else None)(
        [u for u in get(api + "/api/ues")[1] if u["kpis"] and u["cell"] and u["ue_id"]]), 20)
    check(f"{label}: UEs with KPIs and serving cell", ues and len(ues) >= 9, f"{len(ues or [])} UEs")
    nodes = get(api + "/api/nodes")[1]
    check(f"{label}: node KPIs", all(n["kpis"] for n in nodes))
    node = nodes[0]["id"]
    code, rec = post(f"{api}/api/nodes/{node}/slice-quota", {"sst": 1, "min": 0, "max": 30, "dedicated": 0})
    check(f"{label}: slice quota acknowledged", code == 200 and rec["success"], f"rtt {rec.get('rtt_ms')} ms")
    ue = next(u for u in ues if u["node"] == nodes[1]["id"])
    target = sorted({c["nci"] for c in get(api + "/api/cells")[1] if c["node"] == nodes[2]["id"]})[0]
    code, rec = post(f"{api}/api/ues/{ue['key']}/handover", {"target_nci": target})
    check(f"{label}: inter-node handover acknowledged", code == 200 and rec["success"])
    moved = wait_for(lambda: get(f"{api}/api/ues/{ue['key']}")[1]["node"] == nodes[2]["id"], 10)
    check(f"{label}: UE moved to the target node", bool(moved))
    st = wait_for(lambda: [x for x in get(RIC + "/api/xapps")[1] if x["name"] == "gnb-manager" and x["status"].get("nodes")], 10)
    check(f"{label}: status published to the RIC dashboard", bool(st), str(st and st[0]["status"].get("nodes")))


def restart_cycle(api, port, label):
    n = len(subs_of("gnb-manager"))
    code, d = post(RIC + "/api/xapps/gnb-manager/stop", {})
    time.sleep(1)
    left = subs_of("gnb-manager")
    check(f"{label}: stop via REST -> stopped, subscriptions deleted", code == 200 and d["state"] == "stopped" and n == 9
          and not left, f"state {d.get('state')}, {n} before, {len(left)} left")
    check(f"{label}: stop via REST -> HTTP port {port} released", not port_open(port))
    code, d = post(RIC + "/api/xapps/gnb-manager/start", {})
    check(f"{label}: start via REST -> running", code == 200 and d["state"] == "running", str(d.get("state")))
    ok = wait_for(lambda: len(subs_of("gnb-manager")) == 9 and get(api + "/api/health")[1]["nodes"] == 3, 20)
    check(f"{label}: restarted: 9 subscriptions, API back", bool(ok), f"{len(subs_of('gnb-manager'))} subscriptions")


def main():
    procs = []
    try:
        # ---------------------------------------------------------------- uric --xapp uric/xapps/gnb_manager_xapp.py
        r = ric("--xapp", "uric.xapps.gnb_manager_xapp")
        procs.append(r)
        wait_for(lambda: get(RIC + "/api/ric")[0] == 200, 15)
        s = sim()
        procs.append(s)
        api = "http://127.0.0.1:8090"
        main_checks(api, "--xapp")
        for i in range(2):
            restart_cycle(api, 8090, f"--xapp cycle {i + 1}")
        main_checks(api, "--xapp after restarts")
        stop(r, sig=signal.SIGTERM)
        time.sleep(1)
        check("--xapp: RIC shutdown releases the HTTP port", not port_open(8090))
        stop(s, sig=signal.SIGTERM)

        # ---------------------------------------------------------------- configuration file entry
        cfg = json.load(open(os.path.join(REPO, "examples", "uric.json")))
        cfg["ric"]["transport"] = "tcp"
        cfg["http"]["host"] = "127.0.0.1"
        cfg["xapps"] = [{"spec": XAPP, "config": {"http_port": 8095, "period_ms": 500, "history_len": 120},
                         "start_args": {"node_poll_s": 1.0}, "autostart": True}]
        path = os.path.join(tempfile.mkdtemp(), "uric-gnbm.json")
        json.dump(cfg, open(path, "w"))
        r = ric("--config", path)
        procs.append(r)
        wait_for(lambda: get(RIC + "/api/ric")[0] == 200, 15)
        s = sim(name="sim-cfg")
        procs.append(s)
        api = "http://127.0.0.1:8095"
        h = wait_for(lambda: get(api + "/api/health")[1], 20)
        check("config entry: config and start_args applied", h and h["period_ms"] == 500 and h["history_len"] == 120
              and h["node_poll_s"] == 1.0 and h["api"].endswith(":8095"), str(h and {k: h[k] for k in ("period_ms", "node_poll_s", "history_len", "api")}))
        main_checks(api, "config entry")
        nodes = get(api + "/api/nodes")[1]
        k1 = len(get(f"{api}/api/nodes/{nodes[0]['id']}/kpis?metric=DRB.UEThpDl")[1]["metrics"]["DRB.UEThpDl"])
        time.sleep(2.1)
        k2 = len(get(f"{api}/api/nodes/{nodes[0]['id']}/kpis?metric=DRB.UEThpDl")[1]["metrics"]["DRB.UEThpDl"])
        check("config entry: 500 ms KPM period", 3 <= k2 - k1 <= 5, f"{k2 - k1} samples in 2.1 s")
        restart_cycle(api, 8095, "config entry")
    finally:
        for p in procs:
            stop(p, sig=signal.SIGTERM)
    return summary()


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
