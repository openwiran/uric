"""Grafana Cloud KPM exporter.

For every E2 node it subscribes to

* E2SM-KPM report style 1: node level measurements,
* E2SM-KPM report style 4: UE level measurements,

and exports the latest value of every measurement as an OpenTelemetry gauge to
an OTLP/HTTP endpoint, typically the Grafana Cloud OTLP gateway. Each KPM
metric becomes a gauge (``DRB.UEThpDl`` is ``kpm.drb.uethpdl``, shown as
``kpm_drb_uethpdl`` in Grafana) whose attributes are ``e2_node_id``, ``ue_id`` (UE level only) and the
KPM labels, if any (``DRB.UEThpDl[sliceID=1]`` gives ``sliceID="1"``).

Besides uric, the only dependency is the OpenTelemetry SDK::

    pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http

Every setting can be given in the configuration file or on the command line
(which wins, with dashes instead of underscores: ``--instance-id``)::

    endpoint            OTLP endpoint, e.g. https://otlp-gateway-prod-eu-west-2.grafana.net/otlp
    instance_id         Grafana Cloud instance ID (Basic auth user name)
    token               Grafana Cloud access token, with the metrics:write scope
    service_name        OpenTelemetry service.name resource attribute (default "uric")
    export_interval_ms  OTLP export period (default: the reporting period)
    export_timeout_ms   OTLP export timeout (default 10000)
    metric_prefix       Prefix of the gauge names (default "kpm")
    period_ms           KPM reporting period (default 1000)
    granul_period_ms    KPM granularity period (default: the reporting period)
    poll_period_s       E2 node / UE discovery period (default 1.0)
    node_metrics        Style 1 metrics, config file only (default: all supported)
    ue_metrics          Style 4 metrics, config file only (default: all supported)

``endpoint`` and the credentials fall back to the standard
``OTEL_EXPORTER_OTLP_*`` environment variables read by the SDK. The xApp runs
inside the RIC or standalone::

    python -m uric.xapps.grafana_otlp_kpm_xapp --ric 127.0.0.1:4560 \\
        --endpoint https://otlp-gateway-prod-eu-west-2.grafana.net/otlp \\
        --instance-id 123456 --token glc_...
"""

import argparse
import base64
import re
import signal
import threading

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, Resource

from uric.xapp import RICError, xAppBase

# KPM report style 4 needs a UE matching condition: this one matches every UE.
MATCH_ALL_UES = [{"testCondInfo": {"testType": ("ul-rSRP", "true"), "testExpr": "lessthan",
                                   "testValue": ("valueInt", 1000)}}]

LABELLED_METRIC = re.compile(r"(?P<name>[^\[]+)\[(?P<labels>.*)\]$")
INVALID_NAME_CHARS = re.compile(r"[^A-Za-z0-9_.\-/]")


def split_metric(metric_name):
    """``"DRB.UEThpDl[sliceID=1]"`` -> ``("DRB.UEThpDl", {"sliceID": "1"})``."""
    match = LABELLED_METRIC.match(metric_name)
    if match is None:
        return metric_name, {}
    labels = (label.partition("=") for label in match["labels"].split(","))
    return match["name"], {key: value for key, _, value in labels}


class GrafanaOTLPKPMExporter(xAppBase):
    name = "grafana-otlp-kpm"
    version = "1.0.0"
    description = "Exports node and UE level KPM metrics to Grafana Cloud over OTLP/HTTP"

    def __init__(self, config, ric_address=None, **options):
        super().__init__(config, ric_address)
        self.config.update({k: v for k, v in options.items() if v is not None})
        self.report_period = int(self.config.get("period_ms", 1000))
        self.granul_period = int(self.config.get("granul_period_ms", self.report_period))
        self.node_metrics = self.config.get("node_metrics")      # None = all metrics of style 1
        self.ue_metrics = self.config.get("ue_metrics")          # None = all metrics of style 4
        self.metric_prefix = self.config.get("metric_prefix", "kpm")
        self.nodes = {}       # e2_node_id -> {"subscriptions": [...], "errors": [...]}
        self.gauges = {}      # gauge name -> observable gauge
        self.series = {}      # (gauge name, attributes) -> latest value
        self.lock = threading.Lock()   # self.series is read by the OpenTelemetry export thread
        self.indications = 0
        self.meter_provider = self.create_meter_provider()
        self.meter = self.meter_provider.get_meter(self.xapp_name, self.version)

    # ------------------------------------------------------------------ OpenTelemetry

    def create_meter_provider(self):
        endpoint = self.config.get("endpoint")
        if endpoint and not endpoint.rstrip("/").endswith("/v1/metrics"):
            endpoint = endpoint.rstrip("/") + "/v1/metrics"   # the SDK adds it to env endpoints only
        headers = None
        instance_id, token = self.config.get("instance_id"), self.config.get("token")
        if instance_id and token:
            credentials = base64.b64encode(f"{instance_id}:{token}".encode()).decode()
            headers = {"Authorization": f"Basic {credentials}"}
        elif instance_id or token:
            self.log.warning("Grafana Cloud needs both instance_id and token: ignoring the credentials")
        timeout_ms = int(self.config.get("export_timeout_ms", 10000))
        exporter = OTLPMetricExporter(endpoint=endpoint, headers=headers, timeout=timeout_ms / 1000)
        reader = PeriodicExportingMetricReader(
            exporter, export_interval_millis=int(self.config.get("export_interval_ms", self.report_period)),
            export_timeout_millis=timeout_ms)
        resource = Resource.create({SERVICE_NAME: self.config.get("service_name", "uric")})
        self.log.info("Exporting KPM metrics to %s", endpoint or "the OTEL_EXPORTER_OTLP_* endpoint")
        return MeterProvider(metric_readers=[reader], resource=resource, shutdown_on_exit=False)

    def observer(self, gauge_name):
        """Gauge callback: the latest value of every series of ``gauge_name``."""
        def observe(options):
            with self.lock:
                return [Observation(value, dict(attributes))
                        for (name, attributes), value in self.series.items() if name == gauge_name]
        return observe

    def record(self, metric_name, values, **attributes):
        """Store the latest value of a KPM measurement (one value per granularity period)."""
        value = values[-1] if values else None
        if not isinstance(value, (int, float)):
            return
        base_name, labels = split_metric(metric_name)
        gauge_name = INVALID_NAME_CHARS.sub("_", f"{self.metric_prefix}.{base_name}")
        if gauge_name not in self.gauges:
            self.gauges[gauge_name] = self.meter.create_observable_gauge(
                gauge_name, callbacks=[self.observer(gauge_name)], description=f"KPM {base_name}")
        with self.lock:
            self.series[gauge_name, tuple(sorted({**labels, **attributes}.items()))] = value

    def prune(self, e2_node_ids, ue_ids):
        """Forget the series of the E2 nodes and UEs that are no longer known by the RIC."""
        def alive(attributes):
            return attributes["e2_node_id"] in e2_node_ids and attributes.get("ue_id", "") in ue_ids | {""}
        with self.lock:
            self.series = {key: value for key, value in self.series.items() if alive(dict(key[1]))}

    # ------------------------------------------------------------------ callbacks

    def node_subscription_callback(self, e2_agent_id, subscription_id, indication_hdr, indication_msg):
        """KPM report style 1 (indication message format 1)."""
        self.indications += 1
        meas_data = self.e2sm_kpm.extract_meas_data(indication_msg)
        for metric_name, values in meas_data.get("measData", {}).items():
            self.record(metric_name, values, e2_node_id=e2_agent_id)

    def ue_subscription_callback(self, e2_agent_id, subscription_id, indication_hdr, indication_msg):
        """KPM report style 4 (indication message format 3)."""
        self.indications += 1
        meas_data = self.e2sm_kpm.extract_meas_data(indication_msg)
        for ue_id, ue_meas_data in meas_data.get("ueMeasData", {}).items():
            for metric_name, values in ue_meas_data["measData"].items():
                self.record(metric_name, values, e2_node_id=e2_agent_id, ue_id=ue_id)

    # ------------------------------------------------------------------ subscriptions

    def subscribe_e2_node(self, e2_node):
        e2_node_id = e2_node["id"]
        info = self.nodes[e2_node_id] = {"subscriptions": [], "errors": []}
        if "KPM" not in {f["service_model"] for f in e2_node["ran_functions"]}:
            return
        report_styles = self.e2sm_kpm.get_report_styles(e2_node_id)

        if 1 in report_styles:
            metric_names = self.node_metrics or self.e2sm_kpm.get_supported_metrics(e2_node_id, 1)
            self.log.info("Subscribe to E2 node ID: %s, RAN func: e2sm_kpm, Report Style: 1, metrics: %s",
                          e2_node_id, metric_names)
            try:
                sub_id = self.e2sm_kpm.subscribe_report_service_style_1(
                    e2_node_id, self.report_period, metric_names, self.granul_period,
                    self.node_subscription_callback)
                info["subscriptions"].append({"style": "kpm 1", "id": sub_id})
            except RICError as e:
                info["errors"].append(f"kpm 1: {e}")

        if 4 in report_styles:
            metric_names = self.ue_metrics or self.e2sm_kpm.get_supported_metrics(e2_node_id, 4)
            self.log.info("Subscribe to E2 node ID: %s, RAN func: e2sm_kpm, Report Style: 4, metrics: %s",
                          e2_node_id, metric_names)
            try:
                sub_id = self.e2sm_kpm.subscribe_report_service_style_4(
                    e2_node_id, self.report_period, MATCH_ALL_UES, metric_names, self.granul_period,
                    self.ue_subscription_callback)
                info["subscriptions"].append({"style": "kpm 4", "id": sub_id})
            except RICError as e:
                info["errors"].append(f"kpm 4: {e}")

        for err in info["errors"]:
            self.log.warning("%s: %s", e2_node_id, err)

    # ------------------------------------------------------------------ main loop

    @xAppBase.start_function
    def start(self, poll_period_s=None):
        poll_period = poll_period_s or float(self.config.get("poll_period_s", 1.0))
        while self.running:
            try:
                e2_nodes = {n["id"]: n for n in self.get_e2_nodes()}
                for e2_node_id in set(self.nodes) - set(e2_nodes):   # node gone: forget it
                    self.nodes.pop(e2_node_id)
                for e2_node_id, e2_node in e2_nodes.items():
                    if e2_node_id not in self.nodes:
                        self.subscribe_e2_node(e2_node)
                self.prune(set(e2_nodes), {u["key"] for u in self.get_ues()})
                self.set_status(nodes=self.nodes, indications=self.indications,
                                gauges=len(self.gauges), series=len(self.series))
            except RICError as e:
                self.log.warning("%s", e)
            self.sleep(poll_period)

    def stop(self):
        """Flush the pending metrics, then unsubscribe everything and stop."""
        self.meter_provider.shutdown()
        super().stop()


if __name__ == "__main__":
    import logging

    parser = argparse.ArgumentParser(description="uric Grafana Cloud KPM exporter xApp")
    parser.add_argument("--config", type=str, default="", help="xApp config file path (JSON)")
    parser.add_argument("--ric", type=str, default=None, help="RIC xApp interface host:port (default 127.0.0.1:4560)")
    parser.add_argument("--endpoint", type=str, default=None, help="OTLP/HTTP endpoint (Grafana Cloud .../otlp)")
    parser.add_argument("--instance-id", type=str, default=None, help="Grafana Cloud instance ID")
    parser.add_argument("--token", type=str, default=None, help="Grafana Cloud access token")
    parser.add_argument("--service-name", type=str, default=None, help="OpenTelemetry service name (default uric)")
    parser.add_argument("--export-interval-ms", type=int, default=None, help="OTLP export period (default --period-ms)")
    parser.add_argument("--export-timeout-ms", type=int, default=None, help="OTLP export timeout (default 10000)")
    parser.add_argument("--metric-prefix", type=str, default=None, help="Gauge name prefix (default kpm)")
    parser.add_argument("--period-ms", type=int, default=None, help="Reporting period (default 1000)")
    parser.add_argument("--granul-period-ms", type=int, default=None, help="Granular period (default --period-ms)")
    parser.add_argument("--poll-period-s", type=float, default=None, help="The polling period (default 1.0)")
    options = vars(parser.parse_args())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    # Create the xApp: command line options override the config file.
    myXapp = GrafanaOTLPKPMExporter(options.pop("config"), options.pop("ric"), **options)

    # Connect exit signals.
    signal.signal(signal.SIGQUIT, myXapp.signal_handler)
    signal.signal(signal.SIGTERM, myXapp.signal_handler)
    signal.signal(signal.SIGINT, myXapp.signal_handler)

    # Start the xApp (flushes the metrics and unsubscribes everything at exit).
    myXapp.start()
