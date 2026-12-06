"""Test 1 (standalone mode) and test 3 (E2 node restart, RIC restart) against uric + uric-sim.

    python tests_5gm/test_standalone.py
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import (check, get, mean, port_open, post, ric, sim, stop, subs_of, summary,  # noqa: E402
                    wait_for, xapp)

API = "http://127.0.0.1:8090"
RIC = "http://127.0.0.1:8080"


def ue_series(key, metric, t_from, t_to):
    code, d = get(f"{API}/api/ues/{key}/kpis?metric={metric}&since={t_from}")
    if code != 200:
        return []
    return [v for t, v in d["metrics"].get(metric, []) if t <= t_to]


def node_series(node, metric, t_from, t_to):
    code, d = get(f"{API}/api/nodes/{node}/kpis?metric={metric}&since={t_from}")
    return [v for t, v in d["metrics"].get(metric, []) if t <= t_to]


def sst_of(key):
    """Test-only knowledge of uric-sim (uric/sim/e2node.py add_ue): SST 1 unless the AMF UE ID is a multiple of 3."""
    return 1 if int(key.rsplit(":", 1)[1]) % 3 else 2


def slice_quota_effect(node, sst, max_ratio, settle=3.5, window=6):
    t0 = time.time() - window
    time.sleep(0.1)
    t_change = time.time()
    code, rec = post(f"{API}/api/nodes/{node}/slice-quota", {"sst": sst, "min": 0, "max": max_ratio, "dedicated": 0})
    time.sleep(settle + window)
    t_end = time.time()
    ues = [u["key"] for u in get(f"{API}/api/ues?node={node}")[1]]
    per_ue = {}
    for k in ues:
        before = mean(ue_series(k, "RRU.PrbUsedDl", t0, t_change))
        after = mean(ue_series(k, "RRU.PrbUsedDl", t_change + settle, t_end))
        thb = mean(ue_series(k, "DRB.UEThpDl", t0, t_change))
        tha = mean(ue_series(k, "DRB.UEThpDl", t_change + settle, t_end))
        if before is not None and after is not None:
            per_ue[k] = (before, after, thb, tha)
    nodek = {m: (mean(node_series(node, m, t0, t_change)), mean(node_series(node, m, t_change + settle, t_end)))
             for m in ("RRU.PrbTotDl", "DRB.UEThpDl")}
    return code, rec, per_ue, nodek


def main():
    procs = []
    try:
        r = ric()
        procs.append(r)
        wait_for(lambda: get(RIC + "/api/ric")[0] == 200, 15)
        s = sim()
        procs.append(s)
        wait_for(lambda: len(get(RIC + "/api/nodes")[1]) == 3, 20)
        x = xapp()
        procs.append(x)

        # ---------------------------------------------------------------- discovery
        h = wait_for(lambda: (lambda c, d: d if c == 200 and d["nodes"] == 3 else None)(*get(API + "/api/health")), 30)
        check("health: standalone, RIC connected, 3 nodes", h and h["mode"] == "standalone" and h["ric"]["connected"]
              and h["nodes"] == 3, str(h and {k: h[k] for k in ("mode", "nodes", "ric")}))
        time.sleep(3)
        code, nodes = get(API + "/api/nodes")
        check("3 nodes listed", code == 200 and len(nodes) == 3, str([n["id"] for n in nodes]))
        for n in nodes:
            code, d = get(f"{API}/api/nodes/{n['id']}")
            kpm, rc = d["capabilities"]["kpm"], d["capabilities"]["rc"]
            check(f"{n['id']}: capabilities from E2 Setup", kpm and kpm["report_styles"] and rc and rc["control_styles"],
                  f"KPM styles {[s['type'] for s in kpm['report_styles']]}, RC control "
                  f"{[(s['type'], [a['id'] for a in s['actions']]) for s in rc['control_styles']]}")
            check(f"{n['id']}: KPM 1 + KPM 4 + RC 4 subscribed, no error",
                  sorted((s["sm"], s["style"]) for s in d["subscriptions"]) == [("KPM", 1), ("KPM", 4), ("RC", 4)]
                  and not d["errors"], str(d["subscriptions"]) + str(d["errors"]))
            check(f"{n['id']}: node-level controls and slice quota shortcut",
                  [(c["style"], c["action"]) for c in d["controls"]] == [(2, 6)] and d["shortcuts"]["slice_quota"]["available"])
            check(f"{n['id']}: node KPIs = every advertised style 1 metric",
                  set(d["kpis"]) == {m["name"] for s in kpm["report_styles"] if s["type"] == 1 for m in s["metrics"]},
                  ", ".join(sorted(d["kpis"])))
        node0 = nodes[0]["id"]
        k1 = get(f"{API}/api/nodes/{node0}/kpis?metric=DRB.UEThpDl")[1]["metrics"]["DRB.UEThpDl"]
        time.sleep(3.2)
        k2 = get(f"{API}/api/nodes/{node0}/kpis?metric=DRB.UEThpDl")[1]["metrics"]["DRB.UEThpDl"]
        check("node KPIs update every period (1 s)", 2 <= len(k2) - len(k1) <= 4, f"{len(k2) - len(k1)} new samples in 3.2 s")
        code, ues = get(API + "/api/ues")
        with_kpi = [u for u in ues if u["kpis"]]
        with_cell = [u for u in ues if u["cell"]]
        check("UEs listed with KPIs", len(ues) >= 9 and len(with_kpi) == len(ues), f"{len(ues)} UEs, {len(with_kpi)} with KPIs")
        check("UEs have a serving cell", len(with_cell) >= len(ues) - 1, f"{len(with_cell)}/{len(ues)}")
        u0 = get(f"{API}/api/ues/{ues[0]['key']}")[1]
        check("UE detail: UE-level controls + handover shortcut",
              [(c["style"], c["action"]) for c in u0["controls"]] == [(3, 1)] and u0["shortcuts"]["handover"]["available"])

        # ---------------------------------------------------------------- slice PRB quota
        node = nodes[0]["id"]
        code, rec, per_ue, nodek = slice_quota_effect(node, 1, 20)
        check("slice quota max=20 SST 1 acknowledged", code == 200 and rec.get("success") is True,
              f"cause={rec.get('cause')} outcome={rec.get('outcome')} rtt={rec.get('rtt_ms')} ms")
        led = get(f"{API}/api/ledger?node={node}")[1]
        check("slice quota recorded in the ledger", led and led[0]["id"] == rec["id"] and led[0]["inputs"]["max"] == 20)
        detail = get(f"{API}/api/nodes/{node}")[1]
        check("node shows the slice quota as last applied", any(q["sst"] == 1 and q["max"] == 20 for q in detail["slice_quotas"]))
        print("  per-UE RRU.PrbUsedDl / DRB.UEThpDl before -> after (max 20 % on SST 1):")
        for k, (b, a, tb, ta) in sorted(per_ue.items()):
            print(f"    {k:14s} SST {sst_of(k)}  PRB {b:6.1f} -> {a:6.1f}   thp {tb:9.1f} -> {ta:9.1f} kbit/s")
        print(f"  node {node}: " + ", ".join(f"{m} {b:.1f} -> {a:.1f}" for m, (b, a) in nodek.items()))
        sst1 = [v for k, v in per_ue.items() if sst_of(k) == 1 and v[0] > 0]
        check("SST 1 UEs: PRB usage dropped", sst1 and all(a <= 0.6 * b for b, a, _, _ in sst1),
              f"{len(sst1)} SST 1 UEs")
        check("SST 1 UEs: throughput dropped", sst1 and mean([ta for _, _, _, ta in sst1]) < 0.6 * mean([tb for _, _, tb, _ in sst1]))
        check("node PRB usage dropped", nodek["RRU.PrbTotDl"][1] < 0.8 * nodek["RRU.PrbTotDl"][0], str(nodek["RRU.PrbTotDl"]))
        code, rec2, per_ue2, nodek2 = slice_quota_effect(node, 1, 100)
        check("slice quota max=100 SST 1 acknowledged", code == 200 and rec2.get("success") is True)
        sst1b = [v for k, v in per_ue2.items() if sst_of(k) == 1 and v[0] > 0]
        print("  restored to max 100 %: " + ", ".join(f"{k} PRB {b:.1f} -> {a:.1f}" for k, (b, a, _, _) in sorted(per_ue2.items())))
        print(f"  node {node}: " + ", ".join(f"{m} {b:.1f} -> {a:.1f}" for m, (b, a) in nodek2.items()))
        check("SST 1 UEs: PRB usage restored", sst1b and all(a >= 1.5 * b for b, a, _, _ in sst1b))

        # ---------------------------------------------------------------- handover
        cells = get(API + "/api/cells")[1]
        by_node = {}
        for c in cells:
            by_node.setdefault(c["node"], set()).add(c["nci"])
        print("  cells known:", {n: sorted(hex(x) for x in v) for n, v in by_node.items()})
        src, dst = nodes[1]["id"], nodes[2]["id"]
        cand = [u for u in get(f"{API}/api/ues?node={src}")[1] if u["cell"]]
        ue = cand[0]
        others = sorted(by_node.get(src, set()) - {ue["cell"]["nci"]})
        if not others:   # cell not seen in any report yet: uric-sim numbering (gnb_id << 4 | i), test only
            others = [ue["cell"]["nci"] ^ 1]
        target = others[0]
        code, rec = post(f"{API}/api/ues/{ue['key']}/handover", {"target_nci": target})
        check("intra-node handover acknowledged", code == 200 and rec.get("success"),
              f"{ue['key']} cell {ue['cell']['nci']:#x} -> {target:#x}, outcome {rec.get('outcome')}, rtt {rec.get('rtt_ms')} ms")
        u = wait_for(lambda: (lambda d: d if d["rc_cell"] and d["rc_cell"]["nci"] == target else None)(
            get(f"{API}/api/ues/{ue['key']}")[1]), 10)
        check("intra-node: RC report shows the new serving cell", u and u["node"] == src,
              str(u and (u["node"], u["rc_cell"], u["checks"])))
        check("intra-node: applied vs reported = match", u and u["checks"] and u["checks"][-1]["state"] == "match")
        dst_cells = sorted(by_node.get(dst, set())) or [int(dst.rsplit("_e", 1)[1], 16) << 4]
        target2 = dst_cells[0]
        code, rec = post(f"{API}/api/ues/{ue['key']}/handover", {"target_nci": target2})
        check("inter-node handover acknowledged", code == 200 and rec.get("success"),
              f"{ue['key']} {src} -> {dst} cell {target2:#x}, outcome {rec.get('outcome')}")
        u = wait_for(lambda: (lambda d: d if d["node"] == dst and d["rc_cell"] and d["rc_cell"]["nci"] == target2
                              else None)(get(f"{API}/api/ues/{ue['key']}")[1]), 10)
        check("inter-node: UE now served by the target node and cell (KPM + RC reports)", bool(u),
              str(u and (u["node"], u["previous_node"], u["rc_cell"])))
        time.sleep(2.5)
        u = get(f"{API}/api/ues/{ue['key']}")[1]
        check("inter-node: KPM reports now come from the target node", u["node"] == dst and not u["stale"])
        code, rec = post(f"{API}/api/ues/{u['key']}/handover", {"target_nci": 0xFFFFF})
        check("handover to a non-existent cell: node failure cause returned",
              code == 200 and rec.get("success") is False and rec.get("cause"), f"cause={rec.get('cause')}")
        led = get(f"{API}/api/ledger?ue={u['key']}")[1]
        check("handovers recorded in the ledger", len(led) == 3 and [r["success"] for r in led] == [False, True, True])

        # ---------------------------------------------------------------- malformed requests
        key = u["key"]
        cases = [
            ("unknown RAN parameter ID", f"/api/nodes/{node}/control",
             {"style": 2, "action": 6, "params": {"77": {"type": "int", "value": 1}}}, 400, "77"),
            ("wrong value type", f"/api/nodes/{node}/control",
             {"style": 2, "action": 6, "params": {"1": {"list": [{"2": {"structure": {"11": {"type": "int", "value": "x"}}}}]}}},
             400, "1[0].2.11"),
            ("shape mismatch (element instead of list)", f"/api/nodes/{node}/control",
             {"style": 2, "action": 6, "params": {"1": {"type": "int", "value": 1}}}, 400, "1"),
            ("action not advertised", f"/api/nodes/{node}/control",
             {"style": 9, "action": 9, "params": {"1": {"type": "int", "value": 1}}}, 400, "action"),
            ("UE-level control without UE", f"/api/nodes/{dst}/control",
             {"style": 3, "action": 1, "params": {"1": {"structure": {"2": {"structure": {"3": {"structure": {"4": {"type": "octets", "value": "00f1100000e02000"}}}}}}}}},
             400, "ue"),
            ("ratio out of range", f"/api/nodes/{node}/slice-quota", {"sst": 1, "min": 0, "max": 101, "dedicated": 0}, 400, "max"),
            ("min > max", f"/api/nodes/{node}/slice-quota", {"sst": 1, "min": 60, "max": 50, "dedicated": 0}, 400, "min"),
            ("negative ratio", f"/api/nodes/{node}/slice-quota", {"sst": 1, "min": -1, "max": 50, "dedicated": 0}, 400, "min"),
            ("bad PLMN", f"/api/nodes/{node}/slice-quota", {"plmn": "1", "sst": 1, "min": 0, "max": 50, "dedicated": 0}, 400, "plmn"),
            ("unknown node", "/api/nodes/gnb_nope/slice-quota", {"sst": 1, "min": 0, "max": 50, "dedicated": 0}, 404, None),
            ("unknown UE (handover)", "/api/ues/gNB-UEID:999999/handover", {"target_nci": 1}, 404, None),
            ("NCI out of range", f"/api/ues/{key}/handover", {"target_nci": 1 << 36}, 400, "target_nci"),
            ("UE served by another node", f"/api/nodes/{node}/control",
             {"style": 2, "action": 6, "ue": key, "params": {"1": {"list": [{"2": {"structure": {"12": {"type": "int", "value": 5}}}}]}}}, 400, "ue"),
        ]
        for name, path, body, want, wpath in cases:
            code, d = post(API + path, body)
            check(f"malformed: {name} -> {want}", code == want and isinstance(d, dict) and d.get("error")
                  and (wpath is None or d.get("path") == wpath), f"{code} {d}")
        code, d = post(f"{API}/api/nodes/{node}/control", b"{not json")
        check("malformed: invalid JSON -> 400", code == 400, str(d))
        check("unknown UE detail -> 404", get(API + "/api/ues/gNB-UEID:999999")[0] == 404)
        check("unknown node detail -> 404", get(API + "/api/nodes/x")[0] == 404)
        check("unknown metric -> 404", get(f"{API}/api/nodes/{node}/kpis?metric=NOPE")[0] == 404)

        # ---------------------------------------------------------------- allow_control=false
        x2 = xapp("--http-port", "8091", "--no-allow-control", name="xapp-nocontrol")
        procs.append(x2)
        wait_for(lambda: get("http://127.0.0.1:8091/api/health")[1]["nodes"] == 3 and
                 get("http://127.0.0.1:8091/api/ues")[1], 20)
        time.sleep(2.5)
        h2 = get("http://127.0.0.1:8091/api/health")[1]
        code, d = post(f"http://127.0.0.1:8091/api/nodes/{node}/slice-quota", {"sst": 1, "min": 0, "max": 50, "dedicated": 0})
        check("allow_control=false -> 403 on writes", code == 403 and not h2["allow_control"], f"{code} {d}")
        code, d = post(f"http://127.0.0.1:8091/api/nodes/{node}/slice-quota/preview", {"sst": 1, "min": 0, "max": 50, "dedicated": 0})
        check("allow_control=false: preview still allowed", code == 200 and d["sent"] is False)
        stop(x2)

        # ---------------------------------------------------------------- SSE
        import urllib.request
        evs = []
        with urllib.request.urlopen(API + "/api/events", timeout=10) as resp:
            t0 = time.time()
            while time.time() - t0 < 3.5:
                line = resp.readline().decode()
                if line.startswith("event:"):
                    evs.append(line.split(":", 1)[1].strip())
        check("SSE stream: hello + kpi events at ~1 Hz", evs[:1] == ["hello"] and 2 <= evs.count("kpi") <= 5, str(evs))

        # ---------------------------------------------------------------- churn
        seen0 = {u["key"] for u in get(API + "/api/ues")[1]}
        attached, detached = set(), set()
        t0 = time.time()
        while time.time() - t0 < 120 and not (attached and detached):
            cur = {u["key"] for u in get(API + "/api/ues")[1]}
            attached |= cur - seen0
            detached |= seen0 - cur
            time.sleep(2)
        rec_ev = get(API + "/api/events/recent")[1]
        kinds = {(e.get("event")) for e in rec_ev if e["type"] == "ue"}
        check("churn: attach appears", attached, f"{sorted(attached)} after {time.time() - t0:.0f} s")
        check("churn: detach expires (RIC UE timeout)", detached, f"{sorted(detached)}")
        check("churn: attach/detach events", {"attach", "detach"} <= kinds, str(kinds))

        # ---------------------------------------------------------------- test 3: E2 node restart
        n_subs = len(subs_of("gnb-manager"))
        stop(s, sig=__import__("signal").SIGTERM)
        gone = wait_for(lambda: get(API + "/api/health")[1]["nodes"] == 0, 15)
        check("sim killed: nodes and UEs cleared", gone and get(API + "/api/health")[1]["ues"] == 0)
        s = sim(name="sim2")
        procs.append(s)
        back = wait_for(lambda: (lambda d: d if len(d) == 3 and all(len(n["subscriptions"]) == 3 and n["kpis"] for n in d)
                                 else None)(get(API + "/api/nodes")[1]), 30)
        check("sim restarted: 3 nodes resubscribed, KPIs flowing", bool(back),
              str(back and [(n["id"], len(n["subscriptions"])) for n in back]))
        time.sleep(3)
        check("sim restarted: RIC holds the same number of subscriptions", len(subs_of("gnb-manager")) == n_subs,
              f"{len(subs_of('gnb-manager'))} vs {n_subs}")
        check("sim restarted: UEs back", len(get(API + "/api/ues")[1]) >= 9)

        # ---------------------------------------------------------------- Ctrl-C
        n_before = len(subs_of("gnb-manager"))
        rc = stop(x)
        time.sleep(1)
        left = [s_ for s_ in get(RIC + "/api/subscriptions")[1] if str(s_.get("owner", "")).startswith("gnb-manager")]
        check("Ctrl-C: xApp exits, every subscription deleted", n_before == 9 and not left and rc == 0,
              f"{n_before} before, {len(left)} left, exit code {rc}")
        check("Ctrl-C: HTTP port released", not port_open(8090))

        # ---------------------------------------------------------------- RIC restart (standalone)
        x = xapp(name="xapp-ricrestart")
        procs.append(x)
        wait_for(lambda: get(API + "/api/health")[1]["nodes"] == 3, 20)
        stop(r, sig=__import__("signal").SIGTERM)
        h = wait_for(lambda: (lambda d: d if d["ric"]["connected"] is False else None)(get(API + "/api/health")[1]), 15)
        check("RIC killed: standalone xApp reports the RIC as unreachable", bool(h), str(h and h["ric"]))
        stop(x)
    finally:
        for p in procs:
            stop(p, sig=__import__("signal").SIGTERM)
    return summary()


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
