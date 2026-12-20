"""KPM dashboard: collects every KPM of every E2 node and UE, and serves them over HTTP.

For each E2 node the xApp subscribes to all the measurements the node advertises in its
E2SM-KPM RAN function:

* report style 1: every node level measurement;
* report style 4: every UE level measurement, for all the UEs;
* report style 5, then 2: UE level measurements (if any) that style 4 does not offer. These
  styles need explicit UE identities, so the subscriptions follow the UEs known by the RIC.

The samples are kept in memory for ``history_s`` seconds, and are available from a web
dashboard (``kpm_dashboard.html``, next to this file) and from a read-only REST interface::

    GET /                         the dashboard
    GET /api/info                 xApp configuration, counters and subscriptions
    GET /api/metrics              catalogue of the collected metrics (name, unit, scope, nodes)
    GET /api/nodes                E2 nodes, with their latest KPMs
    GET /api/nodes/{id}           one E2 node
    GET /api/nodes/{id}/kpms      time series of an E2 node (JSON)
    GET /api/nodes/{id}/kpms.csv  the same, as CSV
    GET /api/nodes.csv            time series of all the E2 nodes (CSV)
    GET /api/ues                  UEs, with their latest KPMs
    GET /api/ues/{id}             one UE
    GET /api/ues/{id}/kpms        time series of a UE (JSON)
    GET /api/ues/{id}/kpms.csv    the same, as CSV
    GET /api/ues.csv              time series of all the UEs (CSV)

Query parameters of the time series:

* ``metric=NAME``  only this metric (repeatable);
* ``window=S``     only the last S seconds;
* ``cursor=N``     (JSON only) only the samples added after a previous answer, whose ``cursor`` is N.

``/api/ues`` and ``/api/ues.csv`` also accept ``node=ID``. Errors are ``{"error": message}``.

It runs inside the RIC or standalone; the dashboard is at http://localhost:8081 by default::

    uric --xapp uric.xapps.kpm_dashboard_xapp
    python -m uric.xapps.kpm_dashboard_xapp --ric 127.0.0.1:4560

Configuration keys (all optional): ``http_host``, ``http_port``, ``period_ms``,
``granul_period_ms``, ``history_s``.
"""

import argparse
import csv
import io
import itertools
import json
import logging
import math
import os
import re
import signal
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple, Optional
from urllib.parse import parse_qs, unquote, urlsplit

from uric.xapp import RICError, xAppBase

HTML_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kpm_dashboard.html")

#: Units of well-known measurements. A metric is missing here when its unit depends on the vendor.
UNITS = {
    "DRB.UEThpDl": "kbit/s", "DRB.UEThpUl": "kbit/s",
    "RRU.PrbTotDl": "%", "RRU.PrbTotUl": "%",
    "RRU.PrbAvailDl": "PRB", "RRU.PrbAvailUl": "PRB",
    "RRU.PrbUsedDl": "PRB", "RRU.PrbUsedUl": "PRB",
    "RRC.ConnMean": "UEs", "RRC.ConnMax": "UEs",
    "RSRP": "dBm", "RSRQ": "dB", "RS-SINR": "dB",
}

#: UE identifiers holding a core network identity: they survive a handover to another E2 node.
#: The other ones (e.g. gNB-DU-UEID) are only unique within an E2 node.
GLOBAL_UE_IDS = ("gNB-UEID:", "ng-eNB-UEID:", "eNB-UEID:")


def metric_unit(name: str) -> Optional[str]:
    return UNITS.get(name.split("[", 1)[0])   # "name[label=value]" -> "name"


class Row(NamedTuple):
    """The values of one granularity period of a KPM report."""
    seq: int
    ts: float                     # reception time, on the clock of the xApp
    collected_at: Optional[float]  # start of the collection, on the clock of the E2 node
    node_id: str
    values: dict


@dataclass
class KpmSource:
    """An E2 node or a UE, with its samples."""
    id: str
    node_id: str
    key: Optional[str] = None      # UE key used by the RIC (None for an E2 node)
    first_ts: float = field(default_factory=time.time)
    last_ts: Optional[float] = None
    latest: dict = field(default_factory=dict)
    rows: deque = field(default_factory=deque)
    cell: Optional[dict] = None    # serving cell of a UE, when the RIC knows it
    info: dict = field(default_factory=dict)
    connected: bool = True


@dataclass
class KpmSubscription:
    style: Any                     # KPM report style, or "rc" (UE discovery)
    metrics: tuple
    ue_keys: tuple
    sub_id: Optional[str] = None
    error: Optional[str] = None
    failures: int = 0
    retry_at: float = 0.0
    active_since: float = 0.0
    last_report: float = 0.0
    reports: int = 0


class KPMDashboard(xAppBase):
    name = "kpm-dashboard"
    version = "1.0.0"
    description = "Web dashboard and REST interface for all the KPMs of every E2 node and UE"

    def __init__(self, config, ric_address=None, http_host=None, http_port=None, period_ms=None,
                 granul_period_ms=None, history_s=None):
        super().__init__(config, ric_address)

        def option(value, key, default):
            return value if value is not None else self.config.get(key, default)

        self.report_period = int(option(period_ms, "period_ms", 1000))
        self.granul_period = int(option(granul_period_ms, "granul_period_ms", self.report_period))
        self.history_s = float(option(history_s, "history_s", 900))
        if self.report_period <= 0 or self.granul_period <= 0 or self.history_s <= 0:
            raise ValueError("period_ms, granul_period_ms and history_s must be positive")

        self.started_at = time.time()
        self.ric_connected = True
        self.reports = 0
        self._lock = threading.Lock()   # protects everything below
        self._nodes: dict[str, KpmSource] = {}
        self._ues: dict[str, KpmSource] = {}
        self._subs: dict[str, dict[tuple, KpmSubscription]] = {}   # node id -> plan key -> subscription
        self._uncollected: dict[str, list] = {}
        # Starting from the clock keeps the cursors of the REST clients valid when the xApp restarts.
        self._seq = itertools.count(int(time.time() * 1e6))
        self._cursor = next(self._seq)

        # Started here so that a busy port makes the xApp fail at once.
        self._http = KpmHttpServer((str(option(http_host, "http_host", "0.0.0.0")),
                                    int(option(http_port, "http_port", 8081))), self)
        threading.Thread(target=self._http.serve_forever, name="kpm-dashboard-http", daemon=True).start()
        self.http_port = self._http.server_address[1]
        self.log.info("KPM dashboard and REST interface on http://localhost:%d/", self.http_port)

    # ------------------------------------------------------------------ indications

    def _on_report(self, node_id, sub, indication_hdr, indication_msg):
        """Store a KPM report (any indication message format used by styles 1, 2, 4 and 5)."""
        now = time.time()
        try:
            start = self.e2sm_kpm.extract_hdr_info(indication_hdr)["colletStartTime"]
            start = start.replace(tzinfo=timezone.utc).timestamp()
        except (KeyError, AttributeError, ValueError, OverflowError, OSError):
            start = None                # missing or meaningless in the report
        data = self.e2sm_kpm.extract_meas_data(indication_msg)
        fmt, body = indication_msg["indicationMessage-formats"]
        with self._lock:
            self.reports += 1
            sub.reports += 1
            sub.last_report = time.monotonic()
            if "ueMeasData" in data:
                bodies = [item["measReport"] for item in body.get("ueMeasReportList", [])]
                unnamed = any(not b.get("measInfoList") for b in bodies)
                for ue_key, ue_data in data["ueMeasData"].items():
                    self._store(self._ue(node_id, ue_key), node_id, sub, ue_data, unnamed, start, now)
            else:
                source = self._ue(node_id, sub.ue_keys[0]) if sub.ue_keys else self._nodes[node_id]
                self._store(source, node_id, sub, data, not body.get("measInfoList"), start, now)

    def _ue(self, node_id, ue_key) -> KpmSource:
        ue_id = ue_key if ue_key.startswith(GLOBAL_UE_IDS) else f"{ue_key}@{node_id}"
        ue = self._ues.get(ue_id)
        if ue is None:
            ue = self._ues[ue_id] = KpmSource(id=ue_id, node_id=node_id, key=ue_key)
        if ue.node_id != node_id:       # handover
            ue.node_id, ue.cell = node_id, None
        return ue

    def _store(self, source, node_id, sub, data, unnamed, start, now):
        series = {}
        for name, values in data["measData"].items():
            # A node may omit the (optional) measurement names: the values then follow the order of
            # the subscription, and the decoder calls them "#0", "#1"...
            if unnamed and name[1:].isdigit() and int(name[1:]) < len(sub.metrics):
                name = sub.metrics[int(name[1:])]
            series[name] = [v if v is None or math.isfinite(v) else None for v in values]
        step = (data.get("granulPeriod") or self.granul_period) / 1000
        n = max((len(v) for v in series.values()), default=0)
        for i in range(n):              # several values when the granularity is finer than the period
            values = {name: v[i] for name, v in series.items() if i < len(v)}
            self._cursor = next(self._seq)
            source.rows.append(Row(self._cursor, round(now - (n - 1 - i) * step, 3),
                                   None if start is None else round(start + i * step, 3), node_id, values))
            source.latest.update(values)
        if n:
            source.last_ts = now
        self._prune(source, now)

    def _prune(self, source, now):
        while source.rows and source.rows[0].ts < now - self.history_s:
            source.rows.popleft()

    # ------------------------------------------------------------------ subscriptions

    def _plan(self, e2_node, ue_keys):
        """The subscriptions an E2 node needs, as a list of (style, metrics, UE keys), and the metrics
        that cannot be collected."""
        functions = {f["service_model"]: f.get("capabilities") or {} for f in reversed(e2_node["ran_functions"])}
        styles = {s["type"]: tuple(dict.fromkeys(m["name"] for m in s["metrics"]))
                  for s in functions.get("KPM", {}).get("report_styles", [])}
        plan = []
        if styles.get(1):
            plan.append((1, styles[1], ()))
        covered = set(styles.get(4, ()))
        if covered:
            plan.append((4, styles[4], ()))
        need_ues = False
        for style in (5, 2):
            metrics = tuple(m for m in styles.get(style, ()) if m not in covered)
            if not metrics:
                continue
            need_ues = True
            covered.update(metrics)
            if style == 5 and ue_keys:
                plan.append((5, metrics, ue_keys))
            elif style == 2:
                plan += [(2, metrics, (k,)) for k in ue_keys]
        if need_ues and not styles.get(4):
            # No KPM report tells which UEs exist: learn them from the E2SM-RC UE information reports.
            if any(s["type"] == 4 for s in functions.get("RC", {}).get("report_styles", [])):
                plan.append(("rc", (), ()))
        # Style 3 reports one value for all the UEs that match a condition, not a value per UE.
        return plan, [m for m in styles.get(3, ()) if m not in covered]

    def _subscribe_kpm(self, node_id, sub, raw_ues):
        period, granul, metrics = self.report_period, self.granul_period, list(sub.metrics)
        ues = [raw_ues[k] for k in sub.ue_keys]

        def callback(e2_agent_id, subscription_id, indication_hdr, indication_msg):
            self._on_report(node_id, sub, indication_hdr, indication_msg)

        if sub.style == 1:
            return self.e2sm_kpm.subscribe_report_service_style_1(node_id, period, metrics, granul, callback)
        if sub.style == 2:
            return self.e2sm_kpm.subscribe_report_service_style_2(node_id, period, ues[0], metrics, granul, callback)
        if sub.style == 4:
            # A condition is mandatory: this one is true for every UE (same as in kpm_monitor_xapp).
            conds = [{"testCondInfo": {"testType": ("ul-rSRP", "true"), "testExpr": "lessthan",
                                       "testValue": ("valueInt", 1000)}}]
            return self.e2sm_kpm.subscribe_report_service_style_4(node_id, period, conds, metrics, granul, callback)
        if sub.style == 5:
            return self.e2sm_kpm.subscribe_report_service_style_5(node_id, period, ues, metrics, granul, callback)
        return self.e2sm_rc.subscribe_report_service_style_4(node_id, lambda *args: None)

    def _unsubscribe(self, node_id, key):
        with self._lock:
            sub = self._subs[node_id].pop(key)
        if sub.sub_id is not None:
            try:
                self.unsubscribe(sub.sub_id)
            except RICError as e:
                self.log.warning("%s: unsubscribe %s: %s", node_id, sub.sub_id, e)
                self.my_subscriptions.pop(sub.sub_id, None)

    def _drop_silent(self, node_id):
        """Forget the subscriptions the node no longer serves (e.g. after an E2 Reset), so that they
        are made again. UE level styles may be silent just because there are no UEs."""
        now = time.monotonic()
        period = self.report_period / 1000
        silent = []
        for key, sub in self._subs[node_id].items():
            if sub.sub_id is None or sub.style == "rc":
                continue
            timeout = max(10 if sub.style == 1 else 60, 5 * period)
            if now - max(sub.active_since, sub.last_report) > timeout:
                silent.append(key)
        if any(key[0] == 1 for key in silent):
            silent = list(self._subs[node_id])
        for key in silent:
            self.log.info("%s: no report for style %s, subscribing again", node_id, key[0])
            self._unsubscribe(node_id, key)

    def _sync_subscriptions(self, e2_node, raw_ues):
        """Make the subscriptions of an E2 node match its plan."""
        node_id = e2_node["id"]
        plan, uncollected = self._plan(e2_node, tuple(sorted(raw_ues)))
        if uncollected and uncollected != self._uncollected.get(node_id):
            self.log.warning("%s: only offered by report style 3, not collected: %s", node_id, uncollected)
        with self._lock:
            subs = self._subs.setdefault(node_id, {})
            self._uncollected[node_id] = uncollected
        self._drop_silent(node_id)
        for key in plan:
            sub = subs.get(key)
            if sub is None:
                sub = KpmSubscription(*key)
                with self._lock:
                    subs[key] = sub
            if sub.sub_id is not None or time.monotonic() < sub.retry_at or not self.running:
                continue
            try:
                sub.sub_id = self._subscribe_kpm(node_id, sub, raw_ues)
                sub.error, sub.failures, sub.active_since = None, 0, time.monotonic()
                self.log.info("%s: subscribed to style %s, metrics: %s", node_id, sub.style, list(sub.metrics))
            except Exception as e:
                sub.error = str(e) or type(e).__name__
                sub.failures += 1
                sub.retry_at = time.monotonic() + min(60, 5 * 2 ** (sub.failures - 1))
                self.log.warning("%s: style %s: %s", node_id, sub.style, sub.error)
        for key in set(subs) - set(plan):     # after the new ones, so that no report is lost
            self._unsubscribe(node_id, key)

    def _poll_ric(self):
        e2_nodes = {n["id"]: n for n in self.get_e2_nodes()}
        ues = self.get_ues()
        now = time.time()
        for node_id, n in e2_nodes.items():
            with self._lock:
                node = self._nodes.get(node_id)
                if node is None:
                    node = self._nodes[node_id] = KpmSource(id=node_id, node_id=node_id)
                new_association = node.info.get("connected_at") != n["connected_at"]
                node.connected = True
                node.info = {**(n.get("info") or {}), "peer": n.get("peer"), "transport": n.get("transport"),
                             "connected_at": n["connected_at"]}
            if new_association:               # the subscriptions died with the old association
                self._forget_subscriptions(node_id)
            self._sync_subscriptions(n, {u["key"]: u["ue_id_raw"] for u in ues if u["node_id"] == node_id})
        with self._lock:
            for node in list(self._nodes.values()):
                node.connected = node.id in e2_nodes
                self._prune(node, now)
                if not node.connected and not node.rows:
                    del self._nodes[node.id]
            cells = {(u["node_id"], u["key"]): u.get("cell") for u in ues}
            for ue in list(self._ues.values()):
                ue.cell = cells.get((ue.node_id, ue.key)) or ue.cell
                self._prune(ue, now)
                if not ue.rows:
                    del self._ues[ue.id]
        for node_id in set(self._subs) - set(e2_nodes):
            self._forget_subscriptions(node_id)

    def _forget_subscriptions(self, node_id):
        with self._lock:
            subs = self._subs.pop(node_id, {})
            self._uncollected.pop(node_id, None)
        for sub in subs.values():
            self.my_subscriptions.pop(sub.sub_id, None)

    # ------------------------------------------------------------------ lifecycle

    @xAppBase.start_function
    def start(self):
        while self.running:
            try:
                self._poll_ric()
                self.ric_connected = True
                info = self.get_info()
                self.set_status(http_port=self.http_port, **{k: info[k] for k in (
                    "nodes", "ues", "reports", "subscriptions")})
            except Exception as e:
                if not self.running:
                    break
                if self.ric_connected:
                    self.log.warning("RIC not available: %s", e, exc_info=not isinstance(e, RICError))
                self.ric_connected = False
                with self._lock:
                    for node in self._nodes.values():
                        node.connected = False
            self.sleep(1.0)

    def stop(self):
        # End the main loop first, or it could subscribe again while the base class unsubscribes.
        self.running = False
        self._stopped.set()
        if self.xapp_thread is not None:
            self.xapp_thread.join(timeout=5)
        self._http.shutdown()
        self._http.server_close()
        super().stop()

    # ------------------------------------------------------------------ data access (REST interface)

    def _node_dict(self, n):
        return {"id": n.id, "connected": n.connected, "info": n.info, "first_ts": n.first_ts, "last_ts": n.last_ts,
                "ue_count": sum(u.node_id == n.id and self._ue_active(u) for u in self._ues.values()),
                "metrics": dict(n.latest)}

    def _ue_active(self, u):
        node = self._nodes.get(u.node_id)
        return bool(node and node.connected and u.last_ts
                    and time.time() - u.last_ts < max(10, 5 * self.report_period / 1000))

    def _ue_dict(self, u):
        return {"id": u.id, "key": u.key, "node_id": u.node_id, "cell": u.cell, "active": self._ue_active(u),
                "first_ts": u.first_ts, "last_ts": u.last_ts, "metrics": dict(u.latest)}

    def get_info(self):
        with self._lock:
            subs = [{"node_id": node_id, "id": s.sub_id, "service_model": "RC" if s.style == "rc" else "KPM",
                     "style": 4 if s.style == "rc" else s.style, "metrics": list(s.metrics),
                     "ues": list(s.ue_keys), "state": "active" if s.sub_id else "failed" if s.error else "pending",
                     "error": s.error, "reports": s.reports}
                    for node_id, d in self._subs.items() for s in d.values()]
            return {"name": self.xapp_name, "version": self.version, "time": time.time(),
                    "started_at": self.started_at, "ric_connected": self.ric_connected,
                    "period_ms": self.report_period, "granul_period_ms": self.granul_period,
                    "history_s": self.history_s, "reports": self.reports,
                    "nodes": sum(n.connected for n in self._nodes.values()),
                    "ues": sum(map(self._ue_active, self._ues.values())),
                    "subscriptions": subs, "uncollected": {k: v for k, v in self._uncollected.items() if v}}

    def get_metrics(self):
        out = {}
        with self._lock:
            for node_id, subs in self._subs.items():
                for s in subs.values():
                    for name in s.metrics:
                        scope = "node" if s.style == 1 else "ue"
                        m = out.setdefault((scope, name), {"name": name, "unit": metric_unit(name), "scope": scope,
                                                           "nodes": []})
                        if node_id not in m["nodes"]:
                            m["nodes"].append(node_id)
        return list(out.values())

    def get_sources(self, kind, node_id=None):
        with self._lock:
            if kind == "nodes":
                return [self._node_dict(n) for n in self._nodes.values()]
            return [self._ue_dict(u) for u in self._ues.values() if node_id in (None, u.node_id)]

    def get_source(self, kind, source_id):
        with self._lock:
            src = (self._nodes if kind == "nodes" else self._ues).get(source_id)
            if src is None:
                return None
            return self._node_dict(src) if kind == "nodes" else self._ue_dict(src)

    def get_rows(self, kind, source_id=None, window=None, cursor=None):
        """``([(source id, row), ...], cursor)``, by time, for one source or for all of them."""
        since = time.time() - window if window is not None else 0
        with self._lock:
            sources = self._nodes if kind == "nodes" else self._ues
            rows = [(s.id, r) for s in sources.values() if source_id in (None, s.id)
                    for r in s.rows if r.ts >= since and (cursor is None or r.seq > cursor)]
            cursor = self._cursor
        rows.sort(key=lambda x: (x[1].ts, x[0]))
        return rows, cursor


# ---------------------------------------------------------------------- HTTP


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class KpmHttpServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, xapp):
        super().__init__(address, KpmRequestHandler)
        self.xapp = xapp


def number(query, name):
    """The value of a non negative numeric query parameter, or None."""
    if name not in query:
        return None
    try:
        value = float(query[name][-1])
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and value >= 0):
        raise ApiError(400, f"{name} must be a non negative number")
    return value


def iso_time(ts):
    if ts is None:
        return ""
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class KpmRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60     # idle keep-alive connections

    def log_message(self, fmt, *args):
        self.server.xapp.log.debug("%s %s", self.address_string(), fmt % args)

    def do_GET(self):
        try:
            status, ctype, body, headers = 200, *self._route()
        except ApiError as e:
            status, ctype, body, headers = e.status, "application/json", self._json({"error": str(e)}), {}
        except Exception as e:
            self.server.xapp.log.exception("error on %s", self.path)
            status, ctype, body, headers = 500, "application/json", self._json({"error": str(e)}), {}
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except ConnectionError:
            self.close_connection = True

    do_HEAD = do_GET

    @staticmethod
    def _json(obj):
        return json.dumps(obj).encode()

    def _route(self):
        """Returns (content type, body, extra headers)."""
        url = urlsplit(self.path)
        path = [unquote(p) for p in url.path.split("/") if p]
        query = parse_qs(url.query)
        xapp = self.server.xapp
        if path in ([], ["index.html"]):
            return self._dashboard()
        if path[0] == "api":
            path = path[1:]
            result = None
            if path == ["info"]:
                result = xapp.get_info()
            elif path == ["metrics"]:
                result = xapp.get_metrics()
            elif path in (["nodes"], ["ues"]):
                result = xapp.get_sources(path[0], query.get("node", [None])[-1])
            elif path in (["nodes.csv"], ["ues.csv"]):
                return self._csv(path[0][:-4], None, query)
            elif path and path[0] in ("nodes", "ues"):
                kind = path[0]
                source = xapp.get_source(kind, path[1])
                if source is None:
                    raise ApiError(404, f"unknown {'E2 node' if kind == 'nodes' else 'UE'} {path[1]}")
                if len(path) == 2:
                    result = source
                elif path[2:] == ["kpms"]:
                    result = self._series(kind, source, query)
                elif path[2:] == ["kpms.csv"]:
                    return self._csv(kind, path[1], query)
            if result is not None:
                return "application/json", self._json(result), {}
        raise ApiError(404, "not found")

    def _dashboard(self):
        try:
            with open(HTML_FILE, "rb") as f:
                body = f.read()
        except OSError:
            raise ApiError(500, f"{HTML_FILE} is missing: the dashboard is not available") from None
        # The page is self-contained: let the browser enforce it.
        return "text/html; charset=utf-8", body, {"Content-Security-Policy": (
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; "
            "connect-src 'self'")}

    def _series(self, kind, source, query):
        wanted = query.get("metric")
        rows, cursor = self.server.xapp.get_rows(kind, source["id"], number(query, "window"), number(query, "cursor"))
        metrics = {name: {"unit": metric_unit(name), "samples": []}
                   for name in source["metrics"] if not wanted or name in wanted}
        for _, row in rows:
            for name, value in row.values.items():
                if name in metrics:
                    metrics[name]["samples"].append([row.ts, value])
        return {"id": source["id"], "cursor": cursor, "metrics": metrics}

    def _csv(self, kind, source_id, query):
        """One row per granularity period, one column per metric."""
        wanted = query.get("metric")
        node_id = query.get("node", [None])[-1]
        rows, _ = self.server.xapp.get_rows(kind, source_id, number(query, "window"))
        rows = [(sid, r) for sid, r in rows if node_id in (None, r.node_id)]
        names = dict.fromkeys(name for _, r in rows for name in r.values)
        names = [n for n in names if not wanted or n in wanted]
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["timestamp", "unix_time", "collection_start_time", "node_id"]
                        + (["ue_id"] if kind == "ues" else []) + names)
        for sid, r in rows:
            if any(n in r.values for n in names):
                writer.writerow([iso_time(r.ts), f"{r.ts:.3f}", iso_time(r.collected_at), r.node_id]
                                + ([sid] if kind == "ues" else []) + [r.values.get(n) for n in names])
        parts = [source_id or kind] + (wanted if wanted and len(wanted) == 1 else []) + ["kpms"]
        fname = re.sub(r"[^A-Za-z0-9._-]+", "_", "-".join(parts)) + time.strftime("-%Y%m%d-%H%M%S", time.gmtime())
        return "text/csv; charset=utf-8", out.getvalue().encode(), {
            "Content-Disposition": f'attachment; filename="{fname}.csv"'}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="uric KPM dashboard xApp")
    parser.add_argument("--config", type=str, default="", help="xApp config file path (JSON)")
    parser.add_argument("--ric", type=str, default=None, help="RIC xApp interface host:port (default 127.0.0.1:4560)")
    parser.add_argument("--http_host", type=str, default=None, help="Dashboard bind address (default 0.0.0.0)")
    parser.add_argument("--http_port", type=int, default=None, help="Dashboard port (default 8081)")
    parser.add_argument("--period_ms", type=int, default=None, help="Reporting period (default 1000)")
    parser.add_argument("--granul_period_ms", type=int, default=None, help="Granularity period (default: period_ms)")
    parser.add_argument("--history_s", type=float, default=None, help="Seconds of samples to keep (default 900)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    # Create the xApp.
    myXapp = KPMDashboard(config=args.config, ric_address=args.ric, http_host=args.http_host,
                          http_port=args.http_port, period_ms=args.period_ms,
                          granul_period_ms=args.granul_period_ms, history_s=args.history_s)

    # Connect exit signals.
    signal.signal(signal.SIGQUIT, myXapp.signal_handler)
    signal.signal(signal.SIGTERM, myXapp.signal_handler)
    signal.signal(signal.SIGINT, myXapp.signal_handler)

    # Start the xApp (unsubscribes everything at exit).
    myXapp.start()
