#!/usr/bin/env python3
"""gNB Manager xApp: read and configure the 5G parameters that E2 nodes expose.

An operator reads and configures, through a JSON API and an offline dashboard
(``gnb_manager_dashboard.html``), the node-level and UE-level parameters that
an E2 node agent exposes over E2SM-KPM v03.00 and E2SM-RC v01.03. Nothing is
hardcoded about the nodes: metrics, report styles, control styles/actions and
RAN parameter trees are taken from the RAN function definitions of each
node's E2 Setup, so the xApp works unchanged with uric-sim, OCUDU, srsRAN or
any other E2 agent.

Where the values come from
==========================

E2 has no "get configuration" procedure. Every value the API returns carries
its source:

* ``capabilities``: E2 Setup RAN function definitions (KPM report styles and
  metrics, RC report/control styles, actions and RAN parameter trees);
* ``kpm``: E2SM-KPM indications. Node level: report style 1 with every
  metric the node advertises for it. UE level: report style 4 with every
  metric advertised for it (style 5, else style 2, when 4 is not advertised);
* ``rc-report``: E2SM-RC report style 4 "UE Information" (serving cell and the
  RAN parameters the node reports), when advertised;
* ``ric``: the RIC UE registry (UE identity, serving node and cell);
* ``ledger``: the RIC Control Requests sent by this xApp and their outcome
  (Acknowledge / Failure, cause, decoded E2SM-RC outcome, round-trip time).
  These are the values *last applied by this xApp*, never values read back
  from the node. When the node also reports the parameter (the serving cell
  after a handover) both are shown and a mismatch is flagged.

Node-level and UE-level controls are told apart with :data:`CONTROL_SCOPE`
(E2SM-RC section 7.6). E2SM-RC control header format 1 always carries a UE
ID: a node-level control is sent with the ID of a UE currently served by the
node, and the ledger says so.

Running it
==========

Standalone (SIGINT / SIGTERM / SIGQUIT delete every subscription)::

    python -m uric.xapps.gnb_manager_xapp --ric 127.0.0.1:4560 [--http-host 127.0.0.1] [--http-port 8090]
                                          [--config FILE] [--period-ms 1000] [--no-allow-control]

Inside the RIC (module name or file path)::

    uric --xapp uric.xapps.gnb_manager_xapp
    uric --xapp uric/xapps/gnb_manager_xapp.py

or from a configuration file entry (``start_args`` take precedence over
``config``)::

    {"spec": "uric/xapps/gnb_manager_xapp.py", "config": {"http_port": 8090, "period_ms": 1000}, "start_args": {}}

Configuration keys (``config``, ``start_args`` or the command line):
``http_host`` (127.0.0.1), ``http_port`` (8090), ``period_ms`` (1000, KPM
reporting period), ``granul_period_ms`` (``period_ms``), ``node_poll_s`` (2),
``history_len`` (300 samples per metric), ``ledger_len`` (1000),
``allow_control`` (true), ``allow_origins`` (``["*"]``),
``ue_match_conditions`` (KPM style 4 matching UE conditions, see
:data:`DEFAULT_CONFIG`).

HTTP API
========

JSON everywhere, CORS enabled. Errors are ``{"error": "...", "path": ...}``.

=======  ===================================  ==================================================
GET      ``/``                                the dashboard, when it sits next to this file
GET      ``/api/health``                      name, version, mode, uptime, RIC connectivity
GET      ``/api/nodes``                       node summaries (latest KPIs and sparkline data)
GET      ``/api/nodes/{id}``                  node detail: capabilities, KPIs, UEs, cells,
                                              subscriptions, errors, node-level controls,
                                              shortcuts, values last applied
GET      ``/api/nodes/{id}/kpis``             node KPI history (``?metric=&since=``)
GET      ``/api/nodes/{id}/controls``         RC control styles/actions, parameter trees, scope
POST     ``/api/nodes/{id}/control/preview``  encode a control without sending it
POST     ``/api/nodes/{id}/control``          send a control: ``{"style", "action", "ue"?,
                                              "params": typed tree, "ack"?, "strict"?}``
POST     ``/api/nodes/{id}/slice-quota``      ``{"plmn"?, "sst", "sd"?, "min", "max",
                                              "dedicated"}`` (also ``/preview``)
GET      ``/api/ues``                         UE list (``?node=``)
GET      ``/api/ues/{key}``                   UE detail, with the UE-level controls of its node
GET      ``/api/ues/{key}/kpis``              UE KPI history (``?metric=&since=``)
POST     ``/api/ues/{key}/handover``          ``{"target_nci", "plmn"?}`` (also ``/preview``)
GET      ``/api/cells``                       cells seen in RC reports and in the RIC registry
GET      ``/api/ledger``                      control history (``?node=&ue=``)
GET      ``/api/events``                      Server-Sent Events: ``hello``, ``node``, ``ue``,
                                              ``control``, ``kpi`` (about 1 Hz), ``warning``
GET      ``/api/events/recent``               the last events (without ``kpi``)
=======  ===================================  ==================================================

``params`` is the typed JSON RAN parameter tree of the uric REST API
(:func:`uric.codec.rc.params_from_json`). It is checked against the action's
advertised tree: unknown IDs and shape mismatches are refused with HTTP 400
and the faulty path, unless ``"strict": false`` (then they are returned as
``warnings``). A delivered control answers HTTP 200 with its ledger record,
whose ``success`` says whether the node acknowledged it. The slice quota and
handover shortcuts exist only on nodes that advertise the matching action
with a parameter tree the codec builders conform to.

Write endpoints answer 403 when ``allow_control`` is false. The API has no
authentication: bind it to a trusted interface. Previews have no side effect and are
always allowed.
"""

from __future__ import annotations

import argparse
import collections
import itertools
import json
import logging
import os
import queue
import re
import signal
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

from uric.codec import kpm as K
from uric.codec import rc as R
from uric.codec.e2sm import cgi_key, describe_cgi, describe_ueid, nr_cgi, ue_key
from uric.xapp import RICError, xAppBase

XAPP_NAME = "gnb-manager"
XAPP_VERSION = "1.0.0"
DASHBOARD_FILE = "gnb_manager_dashboard.html"

DEFAULT_CONFIG: dict[str, Any] = {
    "http_host": "127.0.0.1",
    "http_port": 8090,
    "period_ms": 1000,
    "granul_period_ms": None,       # None: same as period_ms
    "node_poll_s": 2.0,
    "history_len": 300,
    "ledger_len": 1000,
    "allow_control": True,
    "allow_origins": ["*"],
    # E2SM-KPM report style 4 needs at least one matching UE condition. This one is
    # meant to match every UE (the same condition as uric's kpm-monitor xApp).
    "ue_match_conditions": [{"testType": "ul-rSRP", "testExpr": "lessthan", "testValue": 1000}],
}

#: Scope of the E2SM-RC control styles (O-RAN.WG3.E2SM-RC v01.03, section 7.6 "RIC Control
#: Service Styles" and the action tables of section 8.4). ``(default scope, {action: scope})``.
#: E2SM-RC carries a UE ID in every format 1 control header, but some actions configure a cell
#: or a slice rather than the UE:
#:
#: * 7.6.2 style 1 Radio Bearer Control: DRB QoS, bearer split... of one UE;
#: * 7.6.3 style 2 Radio Resource Allocation Control: DRX, SR periodicity, SPS, configured grant
#:   and CQI table are UE configurations; action 6 "Slice-level PRB quota" is an RRM policy of
#:   the cell for a slice;
#: * 7.6.4 style 3 Connected Mode Mobility Control: handover, conditional and DAPS handover of
#:   one UE;
#: * 7.6.5 style 4 Radio Access Control: UE admission control, RRC connection release / reject
#:   target one UE; action 2 "RACH backoff" and action 3 "Access barring" are cell settings;
#: * 7.6.6-7.6.11 styles 5-10 (dual connectivity, carrier aggregation, idle mode mobility, UE
#:   information and assignment, measurement reporting configuration, multiple actions) act on
#:   one UE.
#:
#: Styles that are not listed are treated as UE level and get generic forms.
CONTROL_SCOPE: dict[int, tuple[str, dict[int, str]]] = {
    1: ("ue", {}),
    2: ("ue", {6: "node"}),
    3: ("ue", {}),
    4: ("ue", {2: "node", 3: "node"}),
    5: ("ue", {}),
    6: ("ue", {}),
    7: ("ue", {}),
    8: ("ue", {}),
    9: ("ue", {}),
    10: ("ue", {}),
    255: ("ue", {}),
}

#: KPM report styles usable for UE-level measurements, in order of preference
UE_KPM_STYLES = (4, 5, 2)
#: samples sent with node summaries for the sparklines
SPARK_POINTS = 60
#: events kept for ``/api/events/recent``
RECENT_EVENTS = 200

log = logging.getLogger("xapp." + XAPP_NAME)


def control_scope(style: int, action: int) -> tuple[str, bool]:
    """``(scope, known)`` of an E2SM-RC control action (see :data:`CONTROL_SCOPE`)."""
    entry = CONTROL_SCOPE.get(style)
    if entry is None:
        return "ue", False
    default, actions = entry
    return actions.get(action, default), True


class ApiError(Exception):
    """An HTTP error answered as ``{"error": msg, **extra}``."""

    def __init__(self, status: int, msg: str, **extra: Any):
        super().__init__(msg)
        self.status = status
        self.extra = extra


def _jsonable(obj: Any) -> Any:
    """Plain JSON value (string keys, bytes as hex) of a decoded structure."""
    return json.loads(json.dumps(obj, default=lambda o: o.hex() if isinstance(o, (bytes, bytearray)) else str(o)))


def _plmn(value: Any, what: str = "plmn") -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{5,6}", value):
        raise ApiError(400, f"{what} must be a string of 5 or 6 digits (MCC + MNC)", path=what)
    return value


def _int_field(body: dict, name: str, lo: int, hi: int, required: bool = True) -> Optional[int]:
    v = body.get(name)
    if v is None and not required:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise ApiError(400, f"{name} must be an integer", path=name)
    if not lo <= v <= hi:
        raise ApiError(400, f"{name} must be in {lo}..{hi}", path=name)
    return v


# =============================================================================
# In-memory model
# =============================================================================

class Series:
    """Bounded time series of one metric: ``[(ts, value), ...]``."""

    def __init__(self, maxlen: int):
        self.points: collections.deque = collections.deque(maxlen=maxlen)

    def add(self, ts: float, value: Any) -> None:
        self.points.append((ts, value))

    def latest(self) -> Optional[tuple]:
        return self.points[-1] if self.points else None

    def since(self, ts: Optional[float], limit: Optional[int] = None) -> list:
        pts = [[t, v] for t, v in self.points if ts is None or t > ts]
        return pts[-limit:] if limit else pts


class KpiStore:
    """Latest value and history of every metric of one node or UE."""

    def __init__(self, maxlen: int):
        self.maxlen = maxlen
        self.series: dict[str, Series] = {}
        self.ts = 0.0

    def add(self, ts: float, values: dict) -> dict:
        """Record the last value of every metric; return ``{metric: value}``."""
        out = {}
        for m, vals in values.items():
            if not vals:
                continue
            v = vals[-1]
            self.series.setdefault(m, Series(self.maxlen)).add(ts, v)
            out[m] = v
        if out:
            self.ts = ts
        return out

    def latest(self) -> dict:
        out = {}
        for m, s in self.series.items():
            p = s.latest()
            if p is not None:
                out[m] = {"v": p[1], "ts": p[0]}
        return out

    def history(self, metric: Optional[str], since: Optional[float], limit: Optional[int] = None) -> dict:
        if metric is not None:
            if metric not in self.series:
                raise ApiError(404, f"no samples of metric {metric!r}", path="metric")
            return {metric: self.series[metric].since(since, limit)}
        return {m: s.since(since, limit) for m, s in self.series.items()}


class NodeState:
    """One E2 node, as discovered from ``get_e2_nodes()`` and its reports."""

    def __init__(self, node: dict, history_len: int):
        self.id: str = node["id"]
        self.connected_at = node.get("connected_at")
        self.first_seen = time.time()
        self.subscriptions: list[dict] = []
        self.errors: collections.deque = collections.deque(maxlen=50)
        self.kpis = KpiStore(history_len)
        self.cells: dict[str, dict] = {}
        self.ue_style: Optional[int] = None
        self.ue_metrics: list[str] = []
        self.ue_subs: dict[Any, str] = {}   # style 5: {"ues": sub id}; style 2: {ue key: sub id}
        self.ue_sub_set: frozenset = frozenset()
        self.update(node)

    def update(self, node: dict) -> None:
        self.raw = node
        self.info = node.get("info") or {}
        self.kpm_caps = self._caps(node, "KPM")
        self.rc_caps = self._caps(node, "RC")

    @staticmethod
    def _caps(node: dict, sm: str) -> Optional[dict]:
        for f in node.get("ran_functions") or []:
            if f.get("service_model") == sm:
                return f.get("capabilities") or {}
        return None

    @property
    def plmn(self) -> Optional[str]:
        return self.info.get("plmn")

    def error(self, msg: str) -> None:
        self.errors.append({"ts": time.time(), "error": msg})
        log.warning("%s: %s", self.id, msg)

    def controls(self) -> list[dict]:
        """Advertised RC control actions, with their scope and RAN parameter tree."""
        out = []
        for s in (self.rc_caps or {}).get("control_styles") or []:
            for a in s.get("actions") or []:
                scope, known = control_scope(s["type"], a["id"])
                out.append({"style": s["type"], "style_name": s.get("name"),
                            "action": a["id"], "action_name": a.get("name"), "scope": scope,
                            "scope_known": known, "params": a.get("params") or [],
                            "header_format": s.get("header_format"), "message_format": s.get("message_format"),
                            "outcome_params": s.get("outcome_params") or []})
        return out

    def control(self, style: int, action: int) -> Optional[dict]:
        return next((c for c in self.controls() if c["style"] == style and c["action"] == action), None)

    def kpm_styles(self) -> list[int]:
        return [s["type"] for s in (self.kpm_caps or {}).get("report_styles") or []]

    def rc_report_style(self, style: int) -> Optional[dict]:
        return next((s for s in (self.rc_caps or {}).get("report_styles") or [] if s.get("type") == style), None)

    def add_cell(self, cgi: Any, source: str) -> Optional[dict]:
        if cgi is None:
            return None
        try:
            d, key = describe_cgi(cgi), cgi_key(cgi)
        except (TypeError, ValueError, KeyError):
            return None
        d.update(key=key, source=source, ts=time.time())
        self.cells[key] = d
        return d


class UEState:
    """One UE, as reported by KPM / RC indications and the RIC UE registry."""

    def __init__(self, key: str, node: str, history_len: int):
        self.key = key
        self.node = node
        self.previous_node: Optional[str] = None
        self.first_seen = time.time()
        self.last_report = 0.0
        self.kpis = KpiStore(history_len)
        self.ue_id: Optional[dict] = None
        self.ue_id_raw: Any = None
        self.ric_cell: Optional[dict] = None
        self.rc_cell: Optional[dict] = None
        self.rc_cell_ts = 0.0
        self.rc_params: dict = {}
        self.rc_params_ts = 0.0

    def move(self, node: str) -> bool:
        if node == self.node:
            return False
        self.previous_node, self.node = self.node, node
        return True

    @property
    def cell(self) -> Optional[dict]:
        """Serving cell: the latest RC report, else the RIC registry."""
        return self.rc_cell or self.ric_cell


class EventBus:
    """Fan-out of events to the SSE clients (one bounded queue each)."""

    def __init__(self) -> None:
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()
        self.recent: collections.deque = collections.deque(maxlen=RECENT_EVENTS)
        self.closed = False

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=1000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def emit(self, etype: str, data: dict) -> None:
        ev = {"type": etype, "ts": time.time(), **data}
        if etype != "kpi":
            self.recent.append(ev)
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:   # slow client: it misses events, polling resynchronises it
                pass

    def close(self) -> None:
        self.closed = True
        with self._lock:
            subs, self._subs = self._subs, []
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass


# =============================================================================
# HTTP API
# =============================================================================

class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], app: "GnbManager"):
        self.app = app
        super().__init__(addr, ApiHandler)


_ID = r"([^/]+)"
_ROUTES: list[tuple[str, "re.Pattern[str]", str]] = [(m, re.compile("^" + p + "$"), h) for m, p, h in [
    ("GET", r"/(?:index\.html)?", "dashboard"),
    ("GET", r"/api/health", "health"),
    ("GET", r"/api/nodes", "nodes"),
    ("GET", rf"/api/nodes/{_ID}", "node"),
    ("GET", rf"/api/nodes/{_ID}/kpis", "node_kpis"),
    ("GET", rf"/api/nodes/{_ID}/controls", "node_controls"),
    ("POST", rf"/api/nodes/{_ID}/control/preview", "control_preview"),
    ("POST", rf"/api/nodes/{_ID}/control", "control"),
    ("POST", rf"/api/nodes/{_ID}/slice-quota/preview", "slice_quota_preview"),
    ("POST", rf"/api/nodes/{_ID}/slice-quota", "slice_quota"),
    ("GET", r"/api/ues", "ues"),
    ("GET", rf"/api/ues/{_ID}", "ue"),
    ("GET", rf"/api/ues/{_ID}/kpis", "ue_kpis"),
    ("POST", rf"/api/ues/{_ID}/handover/preview", "handover_preview"),
    ("POST", rf"/api/ues/{_ID}/handover", "handover"),
    ("GET", r"/api/cells", "cells"),
    ("GET", r"/api/ledger", "ledger"),
    ("GET", r"/api/events", "events"),
    ("GET", r"/api/events/recent", "events_recent"),
]]
_WRITES = {"control", "slice_quota", "handover"}


class ApiHandler(BaseHTTPRequestHandler):
    server: ApiServer
    protocol_version = "HTTP/1.1"
    server_version = f"{XAPP_NAME}/{XAPP_VERSION}"

    @property
    def app(self) -> "GnbManager":
        return self.server.app

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401 - BaseHTTPRequestHandler API
        self.app.log.debug("http %s - %s", self.address_string(), fmt % args)

    # -- plumbing ---------------------------------------------------------------

    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        allowed = self.app.cfg["allow_origins"]
        if origin and ("*" in allowed or origin in allowed):
            self.send_header("Access-Control-Allow-Origin", "*" if "*" in allowed else origin)
            self.send_header("Vary", "Origin")

    def _send(self, code: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj: Any, extra: Optional[dict] = None) -> None:
        self._send(code, json.dumps(_jsonable(obj), separators=(",", ":")).encode(), "application/json", extra)

    def _route(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        for m, rx, name in _ROUTES:
            mt = rx.match(parsed.path)
            if not mt or m != method:
                continue
            args = [urllib.parse.unquote(a) for a in mt.groups()]
            try:
                if name in _WRITES:
                    self._check_write()
                getattr(self, "h_" + name)(query, *args)
            except ApiError as e:
                self._json(e.status, {"error": str(e), **e.extra})
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:  # noqa: BLE001 - answer 500 and keep serving
                self.app.log.exception("HTTP %s %s failed", method, parsed.path)
                self._json(500, {"error": f"internal error: {e}"})
            return
        if any(rx.match(parsed.path) for _, rx, _ in _ROUTES):
            self._json(405, {"error": f"method {method} not allowed on {parsed.path}"})
        else:
            self._json(404, {"error": f"not found: {parsed.path}"})

    def _check_write(self) -> None:
        if not self.app.cfg["allow_control"]:
            self._drain()
            raise ApiError(403, "control is disabled on this xApp (allow_control = false)")

    def _drain(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if 0 < length <= 1 << 20:
            self.rfile.read(length)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1 << 20:
            raise ApiError(413, "request body too large")
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError as e:
            raise ApiError(400, f"invalid JSON body: {e}") from None
        if not isinstance(body, dict):
            raise ApiError(400, "the JSON body must be an object")
        return body

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._route("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._route("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._route("POST")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    @staticmethod
    def _since(q: dict) -> Optional[float]:
        if q.get("since") in (None, ""):
            return None
        try:
            return float(q["since"])
        except ValueError:
            raise ApiError(400, "since must be a UNIX timestamp in seconds", path="since") from None

    # -- handlers ---------------------------------------------------------------

    def h_dashboard(self, q: dict) -> None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), DASHBOARD_FILE)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            raise ApiError(404, f"{DASHBOARD_FILE} is not next to the xApp; open it from disk instead") from None
        self._send(200, body, "text/html; charset=utf-8")

    def h_health(self, q: dict) -> None:
        self._json(200, self.app.health())

    def h_nodes(self, q: dict) -> None:
        self._json(200, self.app.nodes_view())

    def h_node(self, q: dict, node: str) -> None:
        self._json(200, self.app.node_view(node))

    def h_node_kpis(self, q: dict, node: str) -> None:
        self._json(200, self.app.node_kpis(node, q.get("metric") or None, self._since(q)))

    def h_node_controls(self, q: dict, node: str) -> None:
        self._json(200, self.app.controls_view(node))

    def h_control_preview(self, q: dict, node: str) -> None:
        self._json(200, self.app.control_request(node, self._body(), preview=True))

    def h_control(self, q: dict, node: str) -> None:
        self._json(200, self.app.control_request(node, self._body(), preview=False))

    def h_slice_quota_preview(self, q: dict, node: str) -> None:
        self._json(200, self.app.slice_quota(node, self._body(), preview=True))

    def h_slice_quota(self, q: dict, node: str) -> None:
        self._json(200, self.app.slice_quota(node, self._body(), preview=False))

    def h_ues(self, q: dict) -> None:
        self._json(200, self.app.ues_view(q.get("node") or None))

    def h_ue(self, q: dict, key: str) -> None:
        self._json(200, self.app.ue_view(key))

    def h_ue_kpis(self, q: dict, key: str) -> None:
        self._json(200, self.app.ue_kpis(key, q.get("metric") or None, self._since(q)))

    def h_handover_preview(self, q: dict, key: str) -> None:
        self._json(200, self.app.handover(key, self._body(), preview=True))

    def h_handover(self, q: dict, key: str) -> None:
        self._json(200, self.app.handover(key, self._body(), preview=False))

    def h_cells(self, q: dict) -> None:
        self._json(200, self.app.cells_view())

    def h_ledger(self, q: dict) -> None:
        self._json(200, self.app.ledger_view(q.get("node") or None, q.get("ue") or None))

    def h_events_recent(self, q: dict) -> None:
        self._json(200, list(self.app.events.recent))

    def h_events(self, q: dict) -> None:
        bus = self.app.events
        sub = bus.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self._cors()
            self.end_headers()
            self.close_connection = True
            hello = {"type": "hello", "ts": time.time(), "server_time": time.time(),
                     "period_ms": self.app.cfg["period_ms"], "allow_control": self.app.cfg["allow_control"]}
            self.wfile.write(f"retry: 3000\nevent: hello\ndata: {json.dumps(hello)}\n\n".encode())
            self.wfile.flush()
            while not bus.closed:
                try:
                    ev = sub.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    continue
                if ev is None:
                    break
                data = json.dumps(_jsonable(ev), separators=(",", ":"))
                self.wfile.write(f"event: {ev['type']}\ndata: {data}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
            pass
        finally:
            bus.unsubscribe(sub)


# =============================================================================
# The xApp
# =============================================================================

class GnbManager(xAppBase):
    """gNB Manager xApp (see the module documentation)."""

    name = XAPP_NAME
    version = XAPP_VERSION
    description = "Read and configure node-level and UE-level 5G parameters over E2SM-KPM and E2SM-RC"

    def __init__(self, config: Any, ric_address: Optional[str] = None):
        super().__init__(config, ric_address)
        self.cfg: dict[str, Any] = dict(DEFAULT_CONFIG)
        self._apply_config(self.config)
        self.lock = threading.RLock()
        self.nodes: dict[str, NodeState] = {}
        self.ues: dict[str, UEState] = {}
        self.ledger: collections.deque = collections.deque(maxlen=self.cfg["ledger_len"])
        self.events = EventBus()
        self._ids = itertools.count(1)
        self._kpi_pending: dict[str, dict] = {"nodes": {}, "ues": {}}
        self._started = time.time()
        self._ric_ok: Optional[bool] = None
        self._ric_error: Optional[str] = None
        self._ric_ok_ts = 0.0
        self._httpd: Optional[ApiServer] = None
        self._http_thread: Optional[threading.Thread] = None
        self._ticker: Optional[threading.Thread] = None
        self._stopping = False
        self._stop_lock = threading.Lock()
        self.http_error: Optional[str] = None
        self.http_url: Optional[str] = None

    # ------------------------------------------------------------------ configuration

    def _apply_config(self, overrides: Optional[dict]) -> None:
        for k, v in (overrides or {}).items():
            if k in ("start_args", "name", "ric_address"):
                continue
            if k not in DEFAULT_CONFIG:
                self.log.warning("unknown configuration key %r ignored", k)
                continue
            if v is not None:
                self.cfg[k] = v
        c = self.cfg
        c["http_port"] = int(c["http_port"])
        c["period_ms"] = max(10, int(c["period_ms"]))
        c["granul_period_ms"] = int(c["granul_period_ms"] or c["period_ms"])
        c["node_poll_s"] = max(0.2, float(c["node_poll_s"]))
        c["history_len"] = max(10, int(c["history_len"]))
        c["ledger_len"] = max(10, int(c["ledger_len"]))
        if isinstance(c["allow_control"], str):
            c["allow_control"] = c["allow_control"].strip().lower() in ("1", "true", "yes", "on")
        c["allow_control"] = bool(c["allow_control"])
        if isinstance(c["allow_origins"], str):
            c["allow_origins"] = [o.strip() for o in c["allow_origins"].split(",") if o.strip()]

    # ------------------------------------------------------------------ lifecycle

    @xAppBase.start_function
    def start(self, **overrides: Any) -> None:
        """Entry point. ``overrides`` (``start_args`` when embedded) take precedence over ``config``."""
        if overrides:
            self._apply_config(overrides)
        try:
            self._start_http()
        except OSError as e:
            self.http_error = f"cannot start the HTTP API on {self.cfg['http_host']}:{self.cfg['http_port']}: {e}"
            self.log.error("%s", self.http_error)
            self._publish_status(error=self.http_error)
            self.stop()
            return
        self.log.info("gNB Manager running, API at %s", self.http_url)
        self._ticker = threading.Thread(target=self._tick_loop, name="gnb-manager-ticker", daemon=True)
        self._ticker.start()
        while self.running and not self._stopping:
            t0 = time.monotonic()
            self._poll()
            self.sleep(max(0.0, self.cfg["node_poll_s"] - (time.monotonic() - t0)))

    def stop(self) -> None:
        """Close SSE streams and the HTTP API, then delete every subscription and stop."""
        with self._stop_lock:
            if self._stopping:
                return
            self._stopping = True
        self.log.info("stopping")
        self.events.close()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        for t in (self._http_thread, self._ticker):
            if t is not None and t is not threading.current_thread():
                t.join(timeout=5)
        super().stop()   # unsubscribe_all(), join start(), close the link; exits when standalone

    def _start_http(self) -> None:
        self._httpd = ApiServer((self.cfg["http_host"], self.cfg["http_port"]), self)
        host, port = self._httpd.server_address[:2]
        self.http_url = f"http://{host}:{port}"
        self._http_thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.25},
                                             name="gnb-manager-http", daemon=True)
        self._http_thread.start()

    def _tick_loop(self) -> None:
        """Flush KPI updates to the SSE clients about once per second (no RIC calls)."""
        while self.running and not self._stopping:
            with self.lock:
                pending, self._kpi_pending = self._kpi_pending, {"nodes": {}, "ues": {}}
            if pending["nodes"] or pending["ues"]:
                self.events.emit("kpi", pending)
            self.sleep(1.0)

    def _publish_status(self, **extra: Any) -> None:
        with self.lock:
            ok = sum(1 for r in self.ledger if r["success"])
            status = {
                "api": self.http_url, "allow_control": self.cfg["allow_control"],
                "nodes": len(self.nodes), "ues": len(self.ues),
                "subscriptions": sum(len(n.subscriptions) for n in self.nodes.values()),
                "controls_ok": ok, "controls_failed": len(self.ledger) - ok,
                "node_errors": {n.id: n.errors[-1]["error"] for n in self.nodes.values() if n.errors},
                **extra}
        try:
            self.set_status(**status)
        except RICError as e:
            self.log.debug("set_status: %s", e)

    # ------------------------------------------------------------------ discovery

    def _poll(self) -> None:
        """Discover nodes and UEs, (re)subscribe, expire what the RIC no longer lists."""
        try:
            nodes = {n["id"]: n for n in self.get_e2_nodes()}
            ric_ues = self.get_ues()
        except RICError as e:
            if self._ric_ok is not False:
                self.log.error("RIC unreachable: %s", e)
                self.events.emit("warning", {"error": f"RIC unreachable: {e}"})
            self._ric_ok, self._ric_error = False, str(e)
            for nid in list(self.nodes):   # its subscriptions are gone with the RIC
                self._drop_node(nid, "RIC unreachable")
            return
        self._ric_ok, self._ric_error, self._ric_ok_ts = True, None, time.time()
        for nid in [n for n in list(self.nodes) if n not in nodes]:
            self._drop_node(nid, "disconnected")
        for nid, n in nodes.items():
            st = self.nodes.get(nid)
            if st is not None and st.connected_at != n.get("connected_at"):
                self._drop_node(nid, "reconnected")
                st = None
            if st is None:
                self._add_node(n)
            else:
                with self.lock:
                    st.update(n)
        self._sync_ues(ric_ues)
        for nid in list(self.nodes):
            self._reconcile_ue_subscriptions(nid)
        self._publish_status()

    def _add_node(self, n: dict) -> None:
        st = NodeState(n, self.cfg["history_len"])
        with self.lock:
            self.nodes[st.id] = st
        self.log.info("E2 node %s connected (%s)", st.id, st.info)
        self.events.emit("node", {"event": "up", "node": st.id})
        self._subscribe_node(st)

    def _drop_node(self, nid: str, reason: str) -> None:
        with self.lock:
            st = self.nodes.pop(nid, None)
            gone = [k for k, u in self.ues.items() if u.node == nid]
            for k in gone:
                del self.ues[k]
        if st is None:
            return
        for sub in st.subscriptions:
            self._unsubscribe(sub["id"])
        self.log.info("E2 node %s %s: state cleared", nid, reason)
        self.events.emit("node", {"event": "down", "node": nid, "reason": reason})
        for k in gone:
            self.events.emit("ue", {"event": "detach", "ue": k, "node": nid, "reason": f"node {reason}"})

    def _unsubscribe(self, sub_id: str) -> None:
        try:
            self.unsubscribe(sub_id)
        except RICError as e:   # the RIC deletes the subscriptions of a node that disconnects
            self.log.debug("unsubscribe %s: %s", sub_id, e)
            self.my_subscriptions.pop(sub_id, None)

    def _subscribe(self, st: NodeState, label: dict, fn: Callable[[], str]) -> Optional[str]:
        try:
            sub_id = fn()
        except (RICError, ValueError) as e:
            st.error(f"{label['sm']} report style {label['style']}: subscription failed: {e}")
            return None
        with self.lock:
            st.subscriptions.append({"id": sub_id, "ts": time.time(), **label})
        return sub_id

    def _subscribe_node(self, st: NodeState) -> None:
        period, granul = self.cfg["period_ms"], self.cfg["granul_period_ms"]
        if st.kpm_caps is None:
            st.error("no E2SM-KPM RAN function: no measurement")
        else:
            styles = st.kpm_styles()
            if 1 in styles:
                metrics = self.e2sm_kpm.get_supported_metrics(st.id, 1)
                if metrics:
                    self._subscribe(st, {"sm": "KPM", "style": 1, "scope": "node", "metrics": metrics},
                                    lambda: self.e2sm_kpm.subscribe_report_service_style_1(
                                        st.id, period, metrics, granul, self._on_node_kpm))
                else:
                    st.error("KPM report style 1 advertises no metric")
            else:
                st.error("KPM report style 1 (node measurements) not advertised")
            ue_style = next((s for s in UE_KPM_STYLES if s in styles), None)
            if ue_style is None:
                st.error("no UE-level KPM report style (4, 5 or 2) advertised")
            else:
                st.ue_style = ue_style
                st.ue_metrics = self.e2sm_kpm.get_supported_metrics(st.id, ue_style)
                if not st.ue_metrics:
                    st.error(f"KPM report style {ue_style} advertises no metric")
                elif ue_style == 4:
                    conds = [K.test_condition(c["testType"], c.get("testExpr"), c.get("testValue"))
                             for c in self.cfg["ue_match_conditions"]]
                    self._subscribe(st, {"sm": "KPM", "style": 4, "scope": "ue", "metrics": st.ue_metrics},
                                    lambda: self.e2sm_kpm.subscribe_report_service_style_4(
                                        st.id, period, conds, st.ue_metrics, granul, self._on_ue_kpm))
                # styles 5 and 2 name the UEs: subscribed by _reconcile_ue_subscriptions()
        if st.rc_caps is None:
            st.error("no E2SM-RC RAN function: no control, no UE information report")
        else:
            rs = st.rc_report_style(4)
            if rs is None:
                st.error("RC report style 4 (UE information) not advertised")
            else:
                ids = [p["id"] for p in rs.get("params") or []]
                label = {"sm": "RC", "style": 4, "scope": "ue", "params": ids}
                if ids:
                    self._subscribe(st, label, lambda: self.e2sm_rc.subscribe_report_service_style_4(
                        st.id, self._on_rc_report, ran_param_ids=ids))
                else:
                    self._subscribe(st, label, lambda: self.e2sm_rc.subscribe_report_service_style_4(
                        st.id, self._on_rc_report))

    def _reconcile_ue_subscriptions(self, nid: str) -> None:
        """KPM styles 5 and 2 name their UEs: follow the UEs the node serves."""
        with self.lock:
            st = self.nodes.get(nid)
            if st is None or st.ue_style not in (5, 2) or not st.ue_metrics:
                return
            served = frozenset(k for k, u in self.ues.items() if u.node == nid and u.ue_id_raw is not None)
            raw = {k: self.ues[k].ue_id_raw for k in served}
        if served == st.ue_sub_set:
            return
        period, granul, metrics = self.cfg["period_ms"], self.cfg["granul_period_ms"], st.ue_metrics
        label = {"sm": "KPM", "style": st.ue_style, "scope": "ue", "metrics": metrics}

        def forget(sub_id: str) -> None:
            self._unsubscribe(sub_id)
            with self.lock:
                st.subscriptions = [s for s in st.subscriptions if s["id"] != sub_id]

        if st.ue_style == 5:
            if "ues" in st.ue_subs:
                forget(st.ue_subs.pop("ues"))
            if served:
                ues = [raw[k] for k in sorted(served)]
                sid = self._subscribe(st, {**label, "ues": sorted(served)},
                                      lambda: self.e2sm_kpm.subscribe_report_service_style_5(
                                          nid, period, ues, metrics, granul, self._on_ue_kpm))
                if sid:
                    st.ue_subs["ues"] = sid
        else:
            for k in st.ue_sub_set - served:
                if k in st.ue_subs:
                    forget(st.ue_subs.pop(k))
            for k in served - st.ue_sub_set:
                sid = self._subscribe(st, {**label, "ues": [k]},
                                      lambda k=k: self.e2sm_kpm.subscribe_report_service_style_2(
                                          nid, period, raw[k], metrics, granul, self._on_ue_kpm))
                if sid:
                    st.ue_subs[k] = sid
        st.ue_sub_set = served

    def _sync_ues(self, ric_ues: list[dict]) -> None:
        """Merge the RIC UE registry; expire the UEs it no longer lists."""
        listed = {u["key"]: u for u in ric_ues}
        events = []
        with self.lock:
            for key in [k for k in self.ues if k not in listed]:
                ue = self.ues.pop(key)
                events.append(("ue", {"event": "detach", "ue": key, "node": ue.node}))
            for key, u in listed.items():
                if u.get("node_id") not in self.nodes:
                    continue
                ue = self.ues.get(key)
                if ue is None:
                    ue = self.ues[key] = UEState(key, u["node_id"], self.cfg["history_len"])
                    events.append(("ue", {"event": "attach", "ue": key, "node": u["node_id"], "source": "ric"}))
                elif ue.move(u["node_id"]):
                    events.append(("ue", {"event": "move", "ue": key, "node": ue.node, "from": ue.previous_node}))
                ue.ue_id, ue.ue_id_raw = u.get("ue_id"), u.get("ue_id_raw")
                cell = u.get("cell")
                if cell:
                    ckey = f"{cell['type']}:{cell['plmn']}:{cell.get('nci', cell.get('eci')):x}"
                    ue.ric_cell = {**cell, "key": ckey}
                    st = self.nodes[u["node_id"]]
                    if ckey not in st.cells:
                        st.cells[ckey] = {**ue.ric_cell, "source": "ric", "ts": time.time()}
        for etype, data in events:
            self.log.info("UE %s %s on %s", data["ue"], data["event"], data["node"])
            self.events.emit(etype, data)

    # ------------------------------------------------------------------ indication callbacks

    def _touch_ue(self, key: str, node: str, source: str) -> tuple[UEState, Optional[dict]]:
        """Get or create a UE (lock held by the caller); return the event to emit, if any."""
        ue = self.ues.get(key)
        if ue is None:
            ue = self.ues[key] = UEState(key, node, self.cfg["history_len"])
            return ue, {"event": "attach", "ue": key, "node": node, "source": source}
        if ue.move(node):
            return ue, {"event": "move", "ue": key, "node": node, "from": ue.previous_node}
        return ue, None

    def _on_node_kpm(self, e2_agent_id: str, subscription_id: str, indication_hdr: dict,
                     indication_msg: dict) -> None:
        """KPM report style 1 (indication message format 1)."""
        meas = self.e2sm_kpm.extract_meas_data(indication_msg)
        now = time.time()
        with self.lock:
            st = self.nodes.get(e2_agent_id)
            if st is None:
                return
            vals = st.kpis.add(now, meas.get("measData") or {})
            if vals:
                self._kpi_pending["nodes"].setdefault(e2_agent_id, {}).update(vals)

    def _on_ue_kpm(self, e2_agent_id: str, subscription_id: str, indication_hdr: dict,
                   indication_msg: dict) -> None:
        """UE-level KPM reports (indication message format 3, or 1 for style 2)."""
        meas = self.e2sm_kpm.extract_meas_data(indication_msg)
        ue_meas = meas.get("ueMeasData") or {}
        fmt, body = indication_msg["indicationMessage-formats"]
        ue_ids = {ue_key(it["ueID"]): it["ueID"] for it in body.get("ueMeasReportList") or []} \
            if fmt == "indicationMessage-Format3" else {}
        if not ue_meas and "measData" in meas:   # style 2: format 1, the UE of the subscription
            with self.lock:
                st = self.nodes.get(e2_agent_id)
                key = next((k for k, s in (st.ue_subs if st else {}).items() if s == subscription_id), None)
            if key is not None:
                ue_meas = {key: {"measData": meas["measData"]}}
        now = time.time()
        events = []
        with self.lock:
            if e2_agent_id not in self.nodes:
                return
            for key, data in ue_meas.items():
                ue, ev = self._touch_ue(key, e2_agent_id, "kpm")
                if ev:
                    events.append(ev)
                ue.last_report = now
                if ue.ue_id_raw is None and key in ue_ids:
                    ue.ue_id_raw, ue.ue_id = ue_ids[key], describe_ueid(ue_ids[key])
                vals = ue.kpis.add(now, data.get("measData") or {})
                if vals:
                    self._kpi_pending["ues"].setdefault(key, {"node": e2_agent_id, "kpis": {}})["kpis"].update(vals)
        for ev in events:
            self.log.info("UE %s %s on %s (KPM report)", ev["ue"], ev["event"], ev["node"])
            self.events.emit("ue", ev)

    def _on_rc_report(self, e2_agent_id: str, subscription_id: str, indication_hdr: dict,
                      indication_msg: dict) -> None:
        """RC report style 4 (UE information: serving cell, reported RAN parameters)."""
        now = time.time()
        events = []
        with self.lock:
            st = self.nodes.get(e2_agent_id)
            if st is None:
                return
            for cgi in indication_msg.get("cells") or []:
                st.add_cell(cgi, "rc-report")
            for key, u in (indication_msg.get("ues") or {}).items():
                ue, ev = self._touch_ue(key, e2_agent_id, "rc-report")
                if ev:
                    events.append(ev)
                if ue.ue_id_raw is None and u.get("ue_id") is not None:
                    ue.ue_id_raw, ue.ue_id = u["ue_id"], describe_ueid(u["ue_id"])
                cell = st.add_cell(u.get("cell"), "rc-report")
                if cell is not None:
                    ue.rc_cell = {k: cell[k] for k in cell if k not in ("source", "ts")}
                    ue.rc_cell_ts = now
                if u.get("params"):
                    ue.rc_params.update(R.params_to_json(u["params"]))
                    ue.rc_params_ts = now
                events.append({"event": "rc-report", "ue": key, "node": e2_agent_id, "cell": ue.rc_cell})
        for ev in events:
            if ev["event"] != "rc-report":
                self.log.info("UE %s %s on %s (RC report)", ev["ue"], ev["event"], ev["node"])
            self.events.emit("ue", ev)

    # ------------------------------------------------------------------ views

    def health(self) -> dict:
        with self.lock:
            nodes, ues = len(self.nodes), len(self.ues)
        return {"name": XAPP_NAME, "version": XAPP_VERSION, "mode": "embedded" if self.embedded else "standalone",
                "uptime_s": round(time.time() - self._started, 1), "server_time": time.time(),
                "ric": {"connected": self._ric_ok, "error": self._ric_error, "last_ok": self._ric_ok_ts or None},
                "api": self.http_url, "allow_control": self.cfg["allow_control"],
                "period_ms": self.cfg["period_ms"],
                "node_poll_s": self.cfg["node_poll_s"], "history_len": self.cfg["history_len"],
                "nodes": nodes, "ues": ues}

    def _node(self, nid: str) -> NodeState:
        st = self.nodes.get(nid)
        if st is None:
            raise ApiError(404, f"unknown E2 node {nid!r}", path="node")
        return st

    def _ue(self, key: str) -> UEState:
        ue = self.ues.get(key)
        if ue is None:
            raise ApiError(404, f"unknown UE {key!r}", path="ue")
        return ue

    def _node_summary(self, st: NodeState) -> dict:
        ues = [k for k, u in self.ues.items() if u.node == st.id]
        ok = [r for r in self.ledger if r["node"] == st.id]
        return {"id": st.id, "info": st.info, "plmn": st.plmn, "connected_at": st.connected_at,
                "peer": st.raw.get("peer"), "transport": st.raw.get("transport"),
                "kpis": st.kpis.latest(), "kpis_ts": st.kpis.ts or None,
                "spark": st.kpis.history(None, None, SPARK_POINTS),
                "ue_count": len(ues), "ues": sorted(ues),
                "subscriptions": [{k: s[k] for k in ("id", "sm", "style", "scope")} for s in st.subscriptions],
                "errors": list(st.errors)[-5:], "ue_kpm_style": st.ue_style,
                "service_models": [f.get("service_model") for f in st.raw.get("ran_functions") or []],
                "controls_ok": sum(1 for r in ok if r["success"]),
                "controls_failed": sum(1 for r in ok if not r["success"])}

    def nodes_view(self) -> list[dict]:
        with self.lock:
            return [self._node_summary(st) for st in sorted(self.nodes.values(), key=lambda n: n.id)]

    def node_view(self, nid: str) -> dict:
        with self.lock:
            st = self._node(nid)
            out = self._node_summary(st)
            out.update({
                "first_seen": st.first_seen, "errors": list(st.errors), "raw_subscriptions": st.subscriptions,
                "ran_functions": [{k: f.get(k) for k in ("id", "oid", "revision", "service_model", "error")}
                                  for f in st.raw.get("ran_functions") or []],
                "components": st.raw.get("components") or [],
                "capabilities": {"kpm": st.kpm_caps, "rc": st.rc_caps},
                "cells": sorted(st.cells.values(), key=lambda c: c["key"]),
                "ue_list": [self._ue_summary(self.ues[k]) for k in out["ues"]],
                "controls": [c for c in st.controls() if c["scope"] == "node"],
                "scopes": [{k: c[k] for k in ("style", "action", "scope", "scope_known")} for c in st.controls()],
                "shortcuts": {"slice_quota": self._shortcut(st, R.STYLE_RADIO_RESOURCE_ALLOCATION,
                                                            R.ACTION_SLICE_PRB_QUOTA)},
                "applied": self._applied(lambda r: r["node"] == nid and r["scope"] == "node"),
                "slice_quotas": self._slice_quotas(nid)})
            return out

    def controls_view(self, nid: str) -> list[dict]:
        with self.lock:
            return self._node(nid).controls()

    def node_kpis(self, nid: str, metric: Optional[str], since: Optional[float]) -> dict:
        with self.lock:
            st = self._node(nid)
            return {"node": nid, "source": "kpm", "metrics": st.kpis.history(metric, since)}

    def _ue_summary(self, ue: UEState) -> dict:
        now = time.time()
        period = self.cfg["period_ms"] / 1000
        return {"key": ue.key, "node": ue.node, "previous_node": ue.previous_node, "ue_id": ue.ue_id,
                "cell": ue.cell, "cell_source": "rc-report" if ue.rc_cell else ("ric" if ue.ric_cell else None),
                "first_seen": ue.first_seen, "last_report": ue.last_report or None,
                "stale": not ue.last_report or now - ue.last_report > 3 * period + 1,
                "kpis": ue.kpis.latest(), "kpis_ts": ue.kpis.ts or None}

    def ues_view(self, node: Optional[str]) -> list[dict]:
        with self.lock:
            if node is not None:
                self._node(node)
            return [self._ue_summary(u) for k, u in sorted(self.ues.items()) if node is None or u.node == node]

    def ue_view(self, key: str) -> dict:
        with self.lock:
            ue = self._ue(key)
            out = self._ue_summary(ue)
            st = self.nodes.get(ue.node)
            applied = self._applied(lambda r: r["ue"] == key and r["scope"] == "ue")
            out.update({
                "ric_cell": ue.ric_cell, "rc_cell": ue.rc_cell, "rc_cell_ts": ue.rc_cell_ts or None,
                "rc_params": ue.rc_params, "rc_params_ts": ue.rc_params_ts or None,
                "rc_report_params": [{"id": p["id"], "name": p.get("name")}
                                     for p in ((st.rc_report_style(4) or {}).get("params") or [])] if st else [],
                "controls": [c for c in st.controls() if c["scope"] == "ue"] if st else [],
                "shortcuts": {"handover": self._shortcut(st, R.STYLE_CONNECTED_MODE_MOBILITY, R.ACTION_HANDOVER)
                              if st else {"available": False, "reason": "serving node unknown"}},
                "applied": applied, "checks": self._checks(ue, applied)})
            return out

    def ue_kpis(self, key: str, metric: Optional[str], since: Optional[float]) -> dict:
        with self.lock:
            ue = self._ue(key)
            return {"ue": key, "node": ue.node, "source": "kpm", "metrics": ue.kpis.history(metric, since)}

    def cells_view(self) -> list[dict]:
        with self.lock:
            return [{**c, "node": st.id} for st in sorted(self.nodes.values(), key=lambda n: n.id)
                    for c in sorted(st.cells.values(), key=lambda c: c["key"])]

    def ledger_view(self, node: Optional[str], ue: Optional[str]) -> list[dict]:
        with self.lock:
            return [r for r in reversed(self.ledger)
                    if (node is None or r["node"] == node) and (ue is None or ue in (r["ue"], r["header_ue"]))]

    def _applied(self, pred: Callable[[dict], bool]) -> list[dict]:
        """Last acknowledged control per (style, action) among the ledger records matching ``pred``."""
        last: dict[tuple, dict] = {}
        for r in self.ledger:
            if r["success"] and pred(r):
                last[(r["style"], r["action"])] = r
        return [{"source": "ledger", "label": "last applied by this xApp", **r} for r in last.values()]

    def _slice_quotas(self, nid: str) -> list[dict]:
        """Last acknowledged slice quota per slice, from the slice-quota shortcut."""
        out: dict[tuple, dict] = {}
        for r in self.ledger:
            s = r.get("inputs")
            if r["node"] == nid and r["success"] and r["via"] == "slice-quota" and s:
                out[(s["plmn"], s["sst"], s["sd"])] = {**s, "ts": r["ts"], "ledger_id": r["id"]}
        return list(out.values())

    @staticmethod
    def _checks(ue: UEState, applied: list[dict]) -> list[dict]:
        """Compare what this xApp applied with what the node reports afterwards."""
        out = []
        for r in applied:
            exp = r.get("expected") or {}
            if "cell" not in exp:
                continue
            want = exp["cell"]
            rep, rep_ts = ue.rc_cell, ue.rc_cell_ts
            if rep is None or rep_ts < r["ts"]:
                state = "awaiting report"
            else:
                same = rep.get("plmn") == want.get("plmn") and rep.get("nci") == want.get("nci")
                state = "match" if same else "mismatch"
            out.append({"what": "serving cell", "applied": want, "reported": rep, "reported_ts": rep_ts or None,
                        "applied_ts": r["ts"], "ledger_id": r["id"], "state": state})
        return out

    # ------------------------------------------------------------------ controls

    @staticmethod
    def _shortcut(st: NodeState, style: int, action: int) -> dict:
        ctl = st.control(style, action)
        if ctl is None:
            return {"available": False, "style": style, "action": action,
                    "reason": f"RC control style {style} / action {action} not advertised by {st.id}"}
        # the codec builders must fit the advertised tree (dummy values: only the shape matters)
        sample = (R.slice_prb_quota_params([{"sst": 1, "sd": 1, "min": 0, "max": 100, "dedicated": 0}], "00101")
                  if (style, action) == (R.STYLE_RADIO_RESOURCE_ALLOCATION, R.ACTION_SLICE_PRB_QUOTA)
                  else R.handover_params(nr_cgi("00101", 1)))
        problems = R.check_params(sample, ctl["params"])
        if problems:
            return {"available": False, "style": style, "action": action,
                    "reason": f"the advertised parameter tree differs from the E2SM-RC one: {problems[0]}"}
        return {"available": True, "style": style, "action": action, "action_name": ctl["action_name"]}

    def control_request(self, nid: str, body: dict, preview: bool) -> dict:
        """Generic RC control (``POST /api/nodes/{id}/control[/preview]``)."""
        style = _int_field(body, "style", 0, 255)
        action = _int_field(body, "action", 1, 65535)
        for flag in ("ack", "strict"):
            if not isinstance(body.get(flag, True), bool):
                raise ApiError(400, f"{flag} must be true or false", path=flag)
        unknown = set(body) - {"style", "action", "ue", "params", "ack", "strict"}
        if unknown:
            raise ApiError(400, f"unknown field(s): {', '.join(sorted(unknown))}", path=sorted(unknown)[0])
        try:
            params = R.params_from_json(body.get("params"))
        except R.ParamError as e:
            raise ApiError(400, f"invalid params: {e}", path=e.path or "params") from None
        if not params:
            raise ApiError(400, "params needs at least one RAN parameter", path="params")
        ue = body.get("ue")
        if ue is not None and not isinstance(ue, str):
            raise ApiError(400, "ue must be a UE key such as \"gNB-UEID:7\"", path="ue")
        return self._control(nid, style, action, params, ue=ue, ack=body.get("ack", True),
                             strict=body.get("strict", True), preview=preview, via="control")

    def slice_quota(self, nid: str, body: dict, preview: bool) -> dict:
        """Slice-level PRB quota shortcut (RC style 2 / action 6, when advertised)."""
        with self.lock:
            st = self._node(nid)
            sc = self._shortcut(st, R.STYLE_RADIO_RESOURCE_ALLOCATION, R.ACTION_SLICE_PRB_QUOTA)
            node_plmn = st.plmn
        if not sc["available"]:
            raise ApiError(409, sc["reason"])
        unknown = set(body) - {"plmn", "sst", "sd", "min", "max", "dedicated", "ack"}
        if unknown:
            raise ApiError(400, f"unknown field(s): {', '.join(sorted(unknown))}", path=sorted(unknown)[0])
        plmn = _plmn(body["plmn"]) if body.get("plmn") is not None else node_plmn
        if not plmn:
            raise ApiError(400, "plmn is required (the node's PLMN is unknown)", path="plmn")
        sst = _int_field(body, "sst", 0, 255)
        sd = _int_field(body, "sd", 0, 0xFFFFFF, required=False)
        mn, mx, ded = (_int_field(body, k, 0, 100) for k in ("min", "max", "dedicated"))
        if mn > mx:
            raise ApiError(400, f"min ({mn}) must be <= max ({mx})", path="min")
        if not isinstance(body.get("ack", True), bool):
            raise ApiError(400, "ack must be true or false", path="ack")
        inputs = {"plmn": plmn, "sst": sst, "sd": sd, "min": mn, "max": mx, "dedicated": ded}
        params = R.slice_prb_quota_params([inputs], plmn)
        summary = f"PLMN {plmn} SST {sst}" + (f" SD {sd:06x}" if sd is not None else "") + \
            f": min {mn} %, max {mx} %, dedicated {ded} %"
        return self._control(nid, sc["style"], sc["action"], params, ue=None, ack=body.get("ack", True),
                             strict=True, preview=preview, via="slice-quota", inputs=inputs, summary=summary)

    def handover(self, key: str, body: dict, preview: bool) -> dict:
        """Handover shortcut (RC style 3 / action 1, when the serving node advertises it)."""
        with self.lock:
            ue = self._ue(key)
            st = self._node(ue.node)
            sc = self._shortcut(st, R.STYLE_CONNECTED_MODE_MOBILITY, R.ACTION_HANDOVER)
            nid, node_plmn = st.id, st.plmn
            known = {c.get("nci"): c for n in self.nodes.values() for c in n.cells.values() if c["type"] == "nr"}
        if not sc["available"]:
            raise ApiError(409, sc["reason"])
        unknown = set(body) - {"target_nci", "plmn", "ack"}
        if unknown:
            raise ApiError(400, f"unknown field(s): {', '.join(sorted(unknown))}", path=sorted(unknown)[0])
        nci = _int_field(body, "target_nci", 0, (1 << 36) - 1)
        cell = known.get(nci)
        plmn = _plmn(body["plmn"]) if body.get("plmn") is not None else (cell or {}).get("plmn") or node_plmn
        if not plmn:
            raise ApiError(400, "plmn is required (the target cell's PLMN is unknown)", path="plmn")
        if not isinstance(body.get("ack", True), bool):
            raise ApiError(400, "ack must be true or false", path="ack")
        params = R.handover_params(nr_cgi(plmn, nci))
        warnings = [] if cell else [f"NR cell {nci:#x} has not been seen in any report: the node decides"]
        return self._control(nid, sc["style"], sc["action"], params, ue=key, ack=body.get("ack", True),
                             strict=True, preview=preview, via="handover",
                             inputs={"target_nci": nci, "plmn": plmn},
                             summary=f"handover to NR cell {nci:#x} (PLMN {plmn})",
                             expected={"cell": {"type": "nr", "plmn": plmn, "nci": nci}}, warnings=warnings)

    def _control(self, nid: str, style: int, action: int, params: dict, *, ue: Optional[str], ack: bool,
                 strict: bool, preview: bool, via: str, inputs: Optional[dict] = None,
                 summary: Optional[str] = None, expected: Optional[dict] = None,
                 warnings: Optional[list] = None) -> dict:
        """Validate, then preview or send a control and record it in the ledger."""
        with self.lock:
            st = self._node(nid)
            ctl = st.control(style, action)
            if ctl is None:
                raise ApiError(400, f"RC control style {style} / action {action} is not advertised by {nid}",
                               path="action")
            problems = R.check_params(params, ctl["params"])
            if problems and strict:
                raise ApiError(400, f"params do not match the advertised tree: {problems[0]}",
                               path=problems[0].split(":", 1)[0], warnings=problems)
            note = None
            if ue is not None:
                u = self._ue(ue)
                if u.node != nid:
                    raise ApiError(400, f"UE {ue} is served by {u.node}, not by {nid}", path="ue")
                header_ue = ue
            elif ctl["scope"] == "ue":
                raise ApiError(400, f"control {style}/{action} ({ctl['action_name']}) is UE level: give ue",
                               path="ue")
            else:
                served = sorted((u for u in self.ues.values() if u.node == nid and u.ue_id_raw is not None),
                                key=lambda u: -u.last_report)
                if not served:
                    raise ApiError(409, f"{nid} serves no known UE: E2SM-RC control header format 1 needs a UE ID, "
                                        "even for a node-level action", path="ue")
                header_ue = served[0].key
                note = (f"node-level action: header carries {header_ue}, a UE currently served by {nid} "
                        "(E2SM-RC control header format 1 always has a UE ID)")
            ueid = self.ues[header_ue].ue_id_raw
            if ueid is None:
                raise ApiError(409, f"the identity of UE {header_ue} is not known yet (wait for the RIC registry)",
                               path="ue")
        header, message = R.control_header(ueid, style, action), R.control_message(params)
        rec: dict[str, Any] = {
            "node": nid, "ue": ue, "header_ue": header_ue, "header_ue_note": note, "scope": ctl["scope"],
            "style": style, "style_name": ctl["style_name"], "action": action, "action_name": ctl["action_name"],
            "via": via, "ack_requested": ack, "params": R.params_to_json(params), "inputs": inputs,
            "summary": summary, "expected": expected, "warnings": (warnings or []) + problems}
        if preview:
            hdr, msg = R.decode_control_header(header), R.decode_control_message(message)
            return {**rec, "sent": False, "header_hex": header.hex(), "message_hex": message.hex(),
                    "header": {**hdr, "ue_id": describe_ueid(hdr["ue_id"])},
                    "message": {"format": msg["format"], "params": R.params_to_json(msg["params"])}}
        sent_at, t0 = time.time(), time.perf_counter()
        try:
            res = self.e2sm_rc.send_control_request(nid, ueid, style, action, params, ack_request=int(ack))
            error = None
        except Exception as e:  # noqa: BLE001 - RIC/E2 errors end up in the ledger and the answer
            res, error = {"success": False, "cause": None, "outcome": None}, str(e) or type(e).__name__
        rtt = round((time.perf_counter() - t0) * 1000, 3)
        outcome = _jsonable(res.get("outcome"))
        if isinstance(outcome, dict) and isinstance(outcome.get("params"), dict):
            outcome["params_typed"] = R.params_to_json({int(k): v for k, v in outcome["params"].items()})
        rec.update({"id": next(self._ids), "ts": sent_at, "answer_ts": time.time(), "sent": True, "success": bool(res.get("success")),
                    "cause": res.get("cause"), "outcome": outcome, "error": error, "rtt_ms": rtt})
        with self.lock:
            self.ledger.append(rec)
        self.log.info("control #%d %s/%s (%s) on %s, UE %s: %s%s%s, %.1f ms", rec["id"], style, action,
                      summary or ctl["action_name"], nid, header_ue, "ack" if rec["success"] else "FAILED",
                      f", cause {rec['cause']}" if rec["cause"] else "", f", error {error}" if error else "", rtt)
        self.events.emit("control", {"record": rec})
        if error is not None:
            raise ApiError(502, f"control not delivered: {error}", record=rec)
        return rec


# =============================================================================
# main()
# =============================================================================

def main() -> None:
    parser = argparse.ArgumentParser(description="uric gNB Manager xApp")
    parser.add_argument("--ric", type=str, default=None, help="RIC xApp interface host:port (default 127.0.0.1:4560)")
    parser.add_argument("--config", type=str, default="", help="xApp config file path (JSON)")
    parser.add_argument("--http-host", dest="http_host", help="HTTP API address (default 127.0.0.1)")
    parser.add_argument("--http-port", dest="http_port", type=int, help="HTTP API port (default 8090)")
    parser.add_argument("--period-ms", dest="period_ms", type=int, help="KPM reporting period (default 1000)")
    parser.add_argument("--allow-control", dest="allow_control", action=argparse.BooleanOptionalAction,
                        default=None, help="allow RIC Control Requests (default: allowed)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    config: dict[str, Any] = {}
    if args.config:
        with open(args.config) as f:
            config = json.load(f)
    config.update({k: v for k, v in vars(args).items()
                   if k in DEFAULT_CONFIG and v is not None})

    # Create the xApp.
    xapp = GnbManager(config, ric_address=args.ric)

    # Connect exit signals.
    signal.signal(signal.SIGQUIT, xapp.signal_handler)
    signal.signal(signal.SIGTERM, xapp.signal_handler)
    signal.signal(signal.SIGINT, xapp.signal_handler)

    # Start the xApp (unsubscribes everything at exit).
    xapp.start()
    if xapp.http_error:
        sys.exit(1)


if __name__ == "__main__":
    main()
