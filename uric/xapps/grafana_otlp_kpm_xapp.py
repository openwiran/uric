#!/usr/bin/env python3
"""Export uRIC KPM reports to Grafana Cloud through the OTLP/HTTP SDK.

The xApp subscribes to every supported node-level (report style 1) and
UE-level (report style 4) KPM metric on each connected E2 node. Each latest
reading is exposed as an OpenTelemetry observable gauge. It does not issue
RIC control requests.

Dependencies (in addition to uRIC):
    opentelemetry-api
    opentelemetry-sdk
    opentelemetry-exporter-otlp-proto-http

Example:
    python grafana_otlp_kpm_xapp.py --ric 127.0.0.1:4560 \
        --endpoint https://otlp-gateway-prod-eu-central-0.grafana.net/otlp \
        --instance-id YOUR_GRAFANA_INSTANCE_ID --token YOUR_GRAFANA_TOKEN

The OTLP exporter appends /v1/metrics to a Grafana Cloud /otlp base endpoint.
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import signal
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any, Optional

from opentelemetry.exporter.otlp.proto.http import Compression
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource

from uric.xapp import xAppBase


DEFAULT_ENDPOINT = "https://otlp-gateway-prod-eu-central-0.grafana.net/otlp"
DEFAULT_SERVICE_NAME = "uric-kpm-exporter"
DEFAULTS: dict[str, Any] = {
    "endpoint": DEFAULT_ENDPOINT,
    "protocol": "http/protobuf",
    "instance_id": "",
    "token": "",
    "service_name": DEFAULT_SERVICE_NAME,
    "service_instance_id": "",
    "service_namespace": "uric",
    "deployment_environment": "",
    "export_interval_ms": 1_000,
    "export_timeout_s": 10,
    "period_ms": 1_000,
    "granul_period_ms": 1_000,
    "discovery_interval_s": 5,
    "sample_ttl_s": 120,
    "metric_prefix": "oran_kpm",
    "compression": "gzip",
    "ca_cert": "",
    "client_cert": "",
    "client_key": "",
    "headers": {},
    "resource_attributes": {},
    "metric_names": None,
}

_STYLE_4_MATCH_ALL_CONDITION = [
    {
        "testCondInfo": {
            "testType": ("ul-rSRP", "true"),
            "testExpr": "lessthan",
            "testValue": ("valueInt", 1000),
        }
    }
]


def _read_json_config(config: Any) -> dict[str, Any]:
    """Accept the dict passed by uRIC or a JSON file path for standalone use."""
    if config is None or config == "":
        return {}
    if isinstance(config, Mapping):
        return dict(config)
    if isinstance(config, (str, os.PathLike)):
        with open(config, "r", encoding="utf-8") as config_file:
            value = json.load(config_file)
        if not isinstance(value, dict):
            raise ValueError("The xApp configuration file must contain a JSON object")
        return value
    raise TypeError("xApp configuration must be a mapping or a JSON file path")


def _environment_defaults() -> dict[str, Any]:
    """Read standard OTLP environment variables plus Grafana Cloud credentials."""
    env: dict[str, Any] = {}
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT") or os.getenv(
        "OTEL_EXPORTER_OTLP_ENDPOINT"
    )
    if endpoint:
        env["endpoint"] = endpoint
    if os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL"):
        env["protocol"] = os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"]
    if os.getenv("OTEL_SERVICE_NAME"):
        env["service_name"] = os.environ["OTEL_SERVICE_NAME"]
    interval = os.getenv("OTEL_METRIC_EXPORT_INTERVAL")
    if interval:
        env["export_interval_ms"] = int(interval)
    timeout = os.getenv("OTEL_EXPORTER_OTLP_METRICS_TIMEOUT") or os.getenv(
        "OTEL_EXPORTER_OTLP_TIMEOUT"
    )
    if timeout:
        env["export_timeout_s"] = int(timeout)
    if os.getenv("GRAFANA_CLOUD_INSTANCE_ID"):
        env["instance_id"] = os.environ["GRAFANA_CLOUD_INSTANCE_ID"]
    token = os.getenv("GRAFANA_CLOUD_TOKEN") or os.getenv("OTEL_EXPORTER_OTLP_TOKEN")
    if token:
        env["token"] = token
    header_string = os.getenv("OTEL_EXPORTER_OTLP_METRICS_HEADERS") or os.getenv(
        "OTEL_EXPORTER_OTLP_HEADERS"
    )
    if header_string:
        env["headers"] = _parse_header_string(header_string)
    compression = os.getenv("OTEL_EXPORTER_OTLP_METRICS_COMPRESSION") or os.getenv(
        "OTEL_EXPORTER_OTLP_COMPRESSION"
    )
    if compression:
        env["compression"] = compression
    return env


def _parse_header_string(value: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in value.split(","):
        if not item.strip():
            continue
        key, separator, header_value = item.partition("=")
        if not separator or not key.strip():
            raise ValueError("Headers must use comma-separated KEY=VALUE pairs")
        headers[key.strip()] = header_value.strip()
    return headers


def _merge_settings(config: Any, cli_values: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    settings = dict(DEFAULTS)
    settings.update(_environment_defaults())
    settings.update(_read_json_config(config))
    if cli_values:
        for key, value in cli_values.items():
            if value is None:
                continue
            if key in {"headers", "resource_attributes"}:
                merged = dict(settings.get(key) or {})
                merged.update(value)
                settings[key] = merged
            else:
                settings[key] = value

    settings["headers"] = dict(settings.get("headers") or {})
    settings["resource_attributes"] = dict(settings.get("resource_attributes") or {})
    if settings.get("protocol") != "http/protobuf":
        raise ValueError("Grafana Cloud export currently supports --protocol http/protobuf")
    if settings.get("compression", "none").lower() not in {"none", "gzip", "deflate"}:
        raise ValueError("--compression must be 'none', 'gzip', or 'deflate'")
    if int(settings["period_ms"]) <= 0 or int(settings["granul_period_ms"]) <= 0:
        raise ValueError("KPM reporting and granularity periods must be positive")
    if int(settings["export_interval_ms"]) <= 0 or int(settings["export_timeout_s"]) <= 0:
        raise ValueError("OpenTelemetry export interval and timeout must be positive")
    return settings


def _endpoint_for_metrics(endpoint: str) -> str:
    """Turn an OTLP base URL into the signal-specific metrics URL."""
    endpoint = endpoint.rstrip("/")
    if endpoint.endswith("/v1/metrics"):
        return endpoint
    return f"{endpoint}/v1/metrics"


def _grafana_headers(settings: Mapping[str, Any]) -> dict[str, str]:
    headers = {str(key): str(value) for key, value in settings.get("headers", {}).items()}
    instance_id = str(settings.get("instance_id", "")).strip()
    token = str(settings.get("token", "")).strip()
    if instance_id or token:
        if not instance_id or not token:
            raise ValueError("Set both --instance-id and --token for Grafana Cloud Basic authentication")
        credentials = base64.b64encode(f"{instance_id}:{token}".encode("utf-8")).decode("ascii")
        headers.setdefault("Authorization", f"Basic {credentials}")
    if not headers:
        raise ValueError("Provide Grafana Cloud credentials or OTLP headers")
    return headers


def _metric_name(value: str, prefix: str) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9_]", "_", value)
    if not normalized or not normalized[0].isalpha():
        normalized = f"m_{normalized}"
    prefix = re.sub(r"[^a-zA-Z0-9_]", "_", prefix).strip("_")
    return f"{prefix}_{normalized}" if prefix else normalized


def _style_numbers(styles: Any) -> set[int]:
    if isinstance(styles, Mapping):
        candidates = list(styles.keys()) + list(styles.values())
        styles = candidates
    if isinstance(styles, (str, bytes)) or not isinstance(styles, Sequence):
        styles = [styles]
    numbers: set[int] = set()
    for style in styles:
        if isinstance(style, Mapping):
            style = next(
                (style[key] for key in ("style", "report_style", "ric_Style_Type") if key in style),
                None,
            )
        try:
            numbers.add(int(style))
        except (TypeError, ValueError):
            continue
    return numbers


def _metric_names(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        for key in ("metrics", "metric_names", "measTypes", "supported_metrics"):
            if key in value:
                return _metric_names(value[key])
        value = value.keys()
    if isinstance(value, (str, bytes)):
        return [value.decode() if isinstance(value, bytes) else value]
    names: list[str] = []
    for item in value:
        if isinstance(item, Mapping):
            item = next((item[key] for key in ("name", "metric", "measName") if key in item), None)
        if item is not None:
            names.append(str(item))
    return list(dict.fromkeys(names))


def _numeric_values(value: Any) -> list[float]:
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, (int, float)):
        number = float(value)
        return [number] if math.isfinite(number) else []
    if isinstance(value, Mapping):
        if "value" in value:
            return _numeric_values(value["value"])
        result: list[float] = []
        for nested in value.values():
            result.extend(_numeric_values(nested))
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        result = []
        for nested in value:
            result.extend(_numeric_values(nested))
        return result
    return []


class GrafanaOTLPKPMXapp(xAppBase):
    """uRIC xApp exporting subscribed KPM measurements as OTLP metrics."""

    def __init__(self, config: Any = None, ric_address: Optional[str] = None):
        self.settings = _merge_settings(config)
        if ric_address:
            self.settings["ric"] = ric_address
        super().__init__({}, ric_address=ric_address or self.settings.get("ric"))
        resource_attributes: dict[str, str] = {
            "service.name": str(self.settings["service_name"]),
            "service.namespace": str(self.settings["service_namespace"]),
        }
        if self.settings.get("service_instance_id"):
            resource_attributes["service.instance.id"] = str(self.settings["service_instance_id"])
        if self.settings.get("deployment_environment"):
            resource_attributes["deployment.environment.name"] = str(
                self.settings["deployment_environment"]
            )
        resource_attributes.update(
            {str(key): str(value) for key, value in self.settings["resource_attributes"].items()}
        )

        compression_name = self.settings["compression"].lower()
        compression = {
            "none": Compression.NoCompression,
            "gzip": Compression.Gzip,
            "deflate": Compression.Deflate,
        }[compression_name]
        exporter = OTLPMetricExporter(
            endpoint=_endpoint_for_metrics(str(self.settings["endpoint"])),
            headers=_grafana_headers(self.settings),
            timeout=int(self.settings["export_timeout_s"]),
            compression=compression,
            certificate_file=self.settings.get("ca_cert") or None,
            client_certificate_file=self.settings.get("client_cert") or None,
            client_key_file=self.settings.get("client_key") or None,
        )
        reader = PeriodicExportingMetricReader(
            exporter,
            export_interval_millis=int(self.settings["export_interval_ms"]),
            export_timeout_millis=int(self.settings["export_timeout_s"]) * 1000,
        )
        self._meter_provider = MeterProvider(
            resource=Resource.create(resource_attributes), metric_readers=[reader]
        )
        self._meter = self._meter_provider.get_meter("uric.grafana_kpm_xapp", "1.0.0")
        self._samples: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[float, float]] = {}
        self._instruments: dict[str, Any] = {}
        self._sample_lock = threading.Lock()
        self._subscribed: set[tuple[str, int]] = set()
        self._last_attempt: dict[tuple[str, int], float] = {}
        self._closed = False

    def _ensure_instrument(self, ran_metric_name: str) -> None:
        name = _metric_name(ran_metric_name, str(self.settings["metric_prefix"]))
        with self._sample_lock:
            if name in self._instruments:
                return

            def observe(_options: Any = None, instrument_name: str = name) -> list[Observation]:
                now = time.monotonic()
                ttl = float(self.settings["sample_ttl_s"])
                with self._sample_lock:
                    if ttl > 0:
                        expired = [
                            key
                            for key, (_value, observed_at) in self._samples.items()
                            if now - observed_at > ttl
                        ]
                        for key in expired:
                            del self._samples[key]
                    return [
                        Observation(value, attributes=dict(attributes))
                        for (current_name, attributes), (value, observed_at) in self._samples.items()
                        if current_name == instrument_name and (ttl <= 0 or now - observed_at <= ttl)
                    ]

            self._instruments[name] = self._meter.create_observable_gauge(
                name,
                callbacks=[observe],
                description=f"Latest KPM reading for {ran_metric_name}",
            )

    def _store_value(self, metric: str, value: float, attributes: Mapping[str, Any]) -> None:
        name = _metric_name(metric, str(self.settings["metric_prefix"]))
        normalized_attributes = tuple(
            sorted((str(key), str(item)) for key, item in attributes.items() if item is not None)
        )
        self._ensure_instrument(metric)
        with self._sample_lock:
            self._samples[(name, normalized_attributes)] = (value, time.monotonic())

    def _store_metric_map(self, metric_map: Any, attributes: Mapping[str, Any]) -> None:
        if not isinstance(metric_map, Mapping):
            return
        for metric, raw_value in metric_map.items():
            if metric in {"granulPeriod", "measData", "measInfoList", "measCondUEidList"}:
                continue
            values = _numeric_values(raw_value)
            if values:
                # KPM vectors can contain multiple samples; a gauge represents the latest one.
                self._store_value(str(metric), values[-1], {
                    **attributes,
                    "oran.kpm.metric_name": str(metric),
                })

    def _record_report(
        self, e2_node_id: str, subscription_id: Any, report_style: int, header: Any, message: Any
    ) -> None:
        try:
            measurements = self.e2sm_kpm.extract_meas_data(message)
            base_attributes = {
                "e2.node.id": str(e2_node_id),
                "e2.subscription.id": str(subscription_id),
                "oran.kpm.report_style": str(report_style),
            }
            if not isinstance(measurements, Mapping):
                return
            ue_measurements = measurements.get("ueMeasData", {})
            node_measurements = measurements.get("measData")
            if isinstance(ue_measurements, Mapping):
                for ue_id, ue_data in ue_measurements.items():
                    if isinstance(ue_data, Mapping):
                        self._store_metric_map(ue_data.get("measData", ue_data), {
                            **base_attributes,
                            "oran.kpm.scope": "ue",
                            "oran.kpm.ue_id": str(ue_id),
                        })
            if isinstance(node_measurements, Mapping):
                self._store_metric_map(node_measurements, {
                    **base_attributes,
                    "oran.kpm.scope": "node",
                })
        except Exception:
            self.log.exception("Could not export a KPM indication from E2 node %s", e2_node_id)

    def _supported_metrics(self, node_id: str, style: int) -> list[str]:
        names = _metric_names(self.e2sm_kpm.get_supported_metrics(node_id, style))
        configured_names = self.settings.get("metric_names")
        if configured_names:
            requested = set(_metric_names(configured_names))
            names = [name for name in names if name in requested]
        return names

    def _subscribe(self, node_id: str, style: int) -> None:
        key = (node_id, style)
        if key in self._subscribed:
            return
        now = time.monotonic()
        retry_after = float(self.settings["discovery_interval_s"])
        if now - self._last_attempt.get(key, 0.0) < retry_after:
            return
        self._last_attempt[key] = now

        try:
            metric_names = self._supported_metrics(node_id, style)
            if not metric_names:
                return
            callback = lambda agent, sub, hdr, msg, report_style=style: self._record_report(
                agent, sub, report_style, hdr, msg
            )
            period = int(self.settings["period_ms"])
            granularity = int(self.settings["granul_period_ms"])
            if style == 1:
                self.e2sm_kpm.subscribe_report_service_style_1(
                    node_id, period, metric_names, granularity, callback
                )
            elif style == 4:
                self.e2sm_kpm.subscribe_report_service_style_4(
                    node_id,
                    period,
                    _STYLE_4_MATCH_ALL_CONDITION,
                    metric_names,
                    granularity,
                    callback,
                )
            else:
                return
            self._subscribed.add(key)
            self.log.info(
                "Subscribed to %d KPM metrics on node %s (report style %d)",
                len(metric_names),
                node_id,
                style,
            )
        except Exception:
            self.log.exception("Could not subscribe to KPM on node %s (style %d)", node_id, style)

    def _discover_and_subscribe(self, selected_node: Optional[str] = None) -> None:
        try:
            node_ids = [selected_node] if selected_node else list(self.get_e2_node_ids())
        except Exception:
            self.log.exception("Could not discover connected E2 nodes")
            return
        live_nodes = {str(node_id) for node_id in node_ids}
        if selected_node is None:
            self._subscribed = {
                (node, style) for node, style in self._subscribed if node in live_nodes
            }
            self._last_attempt = {
                key: value for key, value in self._last_attempt.items() if key[0] in live_nodes
            }
        for node_id in node_ids:
            node_id = str(node_id)
            try:
                styles = _style_numbers(self.e2sm_kpm.get_report_styles(node_id))
                for style in (1, 4):
                    if style in styles:
                        self._subscribe(node_id, style)
            except Exception:
                self.log.exception("Could not inspect KPM capabilities for E2 node %s", node_id)

    @xAppBase.start_function
    def start(self, e2_node_id: Optional[str] = None, metric_names: Any = None) -> None:
        """Discover nodes and subscribe to all available node and UE KPM metrics."""
        if metric_names is not None:
            self.settings["metric_names"] = metric_names
        selected_node = str(e2_node_id) if e2_node_id else None
        self.log.info("Starting Grafana Cloud OTLP KPM exporter xApp")
        while self.running:
            self._discover_and_subscribe(selected_node)
            self.sleep(float(self.settings["discovery_interval_s"]))

    def stop(self) -> None:
        try:
            if not self._closed:
                self._closed = True
                self._meter_provider.shutdown()
        finally:
            super().stop()


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="JSON file with xApp and OpenTelemetry settings")
    parser.add_argument("--ric", help="uRIC xApp interface address (default: 127.0.0.1:4560)")
    parser.add_argument("--endpoint", help="OTLP/HTTP endpoint or Grafana Cloud /otlp base URL")
    parser.add_argument("--protocol", choices=("http/protobuf",), help="OTLP protocol")
    parser.add_argument("--instance-id", help="Grafana Cloud stack/instance ID")
    parser.add_argument("--token", help="Grafana Cloud OTLP access token")
    parser.add_argument("--service-name", help="OpenTelemetry service.name resource attribute")
    parser.add_argument("--service-instance-id", help="OpenTelemetry service.instance.id")
    parser.add_argument("--service-namespace", help="OpenTelemetry service.namespace")
    parser.add_argument("--deployment-environment", help="OpenTelemetry deployment environment")
    parser.add_argument("--resource-attribute", action="append", metavar="KEY=VALUE")
    parser.add_argument("--header", action="append", metavar="KEY=VALUE", help="Additional OTLP header")
    parser.add_argument("--export-interval-ms", type=int, help="OTLP metrics export interval")
    parser.add_argument("--export-timeout-s", type=int, help="OTLP export request timeout")
    parser.add_argument(
        "--compression", choices=("none", "gzip", "deflate"), help="OTLP HTTP compression"
    )
    parser.add_argument("--ca-cert", help="CA certificate bundle path for OTLP TLS")
    parser.add_argument("--client-cert", help="Client certificate path for mutual TLS")
    parser.add_argument("--client-key", help="Client private key path for mutual TLS")
    parser.add_argument("--period-ms", type=int, help="KPM subscription reporting period")
    parser.add_argument("--granul-period-ms", type=int, help="KPM granularity period")
    parser.add_argument("--discovery-interval-s", type=float, help="How often to discover new E2 nodes")
    parser.add_argument("--sample-ttl-s", type=float, help="Drop gauge samples older than this; 0 disables expiry")
    parser.add_argument("--metric-prefix", help="Prefix for exported metric names")
    parser.add_argument(
        "--metric-names",
        help="Optional comma-separated metric allow-list; omit to export every supported metric",
    )
    return parser.parse_args()


def _cli_settings(args: argparse.Namespace) -> dict[str, Any]:
    settings = vars(args).copy()
    settings.pop("config", None)
    if settings.get("resource_attribute"):
        attributes: dict[str, str] = {}
        for item in settings.pop("resource_attribute"):
            key, separator, value = item.partition("=")
            if not separator or not key:
                raise ValueError("--resource-attribute must use KEY=VALUE")
            attributes[key] = value
        settings["resource_attributes"] = attributes
    else:
        settings.pop("resource_attribute", None)
    if settings.get("header"):
        headers: dict[str, str] = {}
        for item in settings.pop("header"):
            key, separator, value = item.partition("=")
            if not separator or not key:
                raise ValueError("--header must use KEY=VALUE")
            headers[key] = value
        settings["headers"] = headers
    else:
        settings.pop("header", None)
    if settings.get("metric_names"):
        settings["metric_names"] = [name.strip() for name in settings["metric_names"].split(",") if name.strip()]
    return settings


def main() -> None:
    import logging
    
    args = _arguments()
    settings = _merge_settings(args.config, _cli_settings(args))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    xapp = GrafanaOTLPKPMXapp(settings, ric_address=settings.get("ric", "127.0.0.1:4560"))
    signal.signal(signal.SIGINT, xapp.signal_handler)
    signal.signal(signal.SIGTERM, xapp.signal_handler)
    xapp.start()
    try:
        while xapp.running:
            time.sleep(0.5)
    finally:
        xapp.stop()


if __name__ == "__main__":
    main()
