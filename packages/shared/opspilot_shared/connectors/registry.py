"""Configured connectors, built from settings (v0.6). A connector exists only when its URL is configured."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

import httpx

from opspilot_shared.config import REPO_ROOT, Settings
from opspilot_shared.connectors.azure_monitor import AzureMonitorConnector
from opspilot_shared.connectors.base import Limits
from opspilot_shared.connectors.change_sources import ChangeSources, load_change_sources
from opspilot_shared.connectors.changes import ArgoCDConnector, GitHubConnector
from opspilot_shared.connectors.cloudwatch_resources import load_resources
from opspilot_shared.connectors.contract import ConnectorError, TelemetryConnector
from opspilot_shared.connectors.datadog import DatadogConnector
from opspilot_shared.connectors.declarative import load_declarative
from opspilot_shared.connectors.grafana import GrafanaProxied, GrafanaVia, grafana_via
from opspilot_shared.connectors.kubernetes import KubernetesConnector
from opspilot_shared.connectors.loki import LokiConnector
from opspilot_shared.connectors.plugins import CustomSpec, admit, build_custom, installed_plugins, load_plugins
from opspilot_shared.connectors.prometheus import PrometheusConnector
from opspilot_shared.connectors.templates import load_templates
from opspilot_shared.connectors.traces import JaegerConnector, TempoConnector

KNOWN = {
    "loki": {"name": "Grafana Loki", "signal": "log", "signals": ["log"], "env": "LOKI_URL or GRAFANA_LOKI_UID"},
    "prometheus": {
        "name": "Prometheus",
        "signal": "metric",
        "signals": ["metric"],
        "env": "PROMETHEUS_URL or GRAFANA_PROMETHEUS_UID",
    },
    "datadog": {
        "name": "Datadog",
        "signal": "log",
        "signals": ["log", "metric", "span"],
        "env": "DATADOG_ENABLED=true, DATADOG_SITE, DATADOG_API_KEY and DATADOG_APP_KEY",
    },
    "azure_monitor": {
        "name": "Azure Monitor",
        "signal": "log",
        "signals": ["log", "metric", "span"],
        "env": "AZURE_MONITOR_ENABLED=true, AZURE_MONITOR_WORKSPACE_ID and an AZURE_MONITOR_AUTH_MODE with its "
        "credentials",
    },
    "cloudwatch": {
        "name": "AWS CloudWatch",
        "signal": "log",
        "signals": ["log", "metric"],
        "env": "CLOUDWATCH_ENABLED=true, CLOUDWATCH_REGION, CLOUDWATCH_RESOURCES_FILE and a CLOUDWATCH_AUTH_MODE with "
        "its credentials",
    },
    "github": {
        "name": "GitHub",
        "signal": "event",
        "signals": ["event"],
        "env": "GITHUB_CHANGES_ENABLED=true, GITHUB_CHANGES_TOKEN and CHANGE_SOURCES_FILE",
    },
    "argocd": {
        "name": "Argo CD",
        "signal": "event",
        "signals": ["event"],
        "env": "ARGOCD_URL, ARGOCD_TOKEN and CHANGE_SOURCES_FILE",
    },
    "kubernetes": {
        "name": "Kubernetes",
        "signal": "event",
        "signals": ["event", "log"],
        "env": "KUBERNETES_URL, KUBERNETES_TOKEN (optional KUBERNETES_CA_FILE) and CHANGE_SOURCES_FILE",
    },
    "tempo": {"name": "Grafana Tempo", "signal": "span", "signals": ["span"], "env": "TEMPO_URL or GRAFANA_TEMPO_UID"},
    "jaeger": {"name": "Jaeger", "signal": "span", "signals": ["span"], "env": "JAEGER_URL or GRAFANA_JAEGER_UID"},
}
# Shown in the UI and docs so planned work is never mistaken for an implemented connector.
PLANNED: tuple[str, ...] = ()


def plugin_environment() -> dict[str, str]:
    """Variables a custom adapter may read: the repository .env overlaid by the process environment (v0.15). Each
    adapter is handed only the variables with its own prefix (``plugins.build_custom``)."""
    env: dict[str, str] = {}
    path = REPO_ROOT / ".env"
    if path.is_file():
        from dotenv import dotenv_values  # a pydantic-settings dependency

        env.update({k: v for k, v in dotenv_values(path).items() if v is not None})
    env.update(os.environ)
    return env


class ConnectorRegistry:
    def __init__(
        self,
        connectors: dict[str, TelemetryConnector],
        problems: dict[str, str] | None = None,
        template_problems: list[str] | None = None,
        custom: list[CustomSpec] | None = None,
        custom_problems: list[str] | None = None,
    ) -> None:
        self._connectors = connectors
        self._problems = problems or {}
        self.template_problems = template_problems or []
        self._custom = {s.kind: s for s in custom or []}  # v0.15: enabled custom adapters, configured or not
        self.custom_problems = custom_problems or []

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transports: dict[str, httpx.AsyncBaseTransport] | None = None,
        cloudwatch_clients: dict[str, Any] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> ConnectorRegistry:
        # v0.15 custom adapters: plugins named in CONNECTOR_PLUGINS and declarative adapters from JSON_ADAPTERS_FILE.
        plugin_specs, plugin_problems = load_plugins(settings.connector_plugins)
        decl_specs, decl_problems = load_declarative(settings.json_adapters_file)
        specs, admit_problems = admit([*plugin_specs, *decl_specs])
        custom_problems = [*plugin_problems.values(), *decl_problems, *admit_problems.values()]
        templates, template_problems = load_templates(
            settings.telemetry_templates_file,
            custom=[t for s in specs for t in s.templates],
            validators={s.kind: s.check_template for s in specs},
        )
        limits = Limits(
            timeout=settings.telemetry_timeout_seconds,
            max_window_hours=settings.telemetry_max_window_hours,
            max_log_lines=settings.telemetry_max_log_lines,
            max_series=settings.telemetry_max_series,
            max_response_bytes=settings.telemetry_max_response_bytes,
        )
        transports = transports or {}
        connectors: dict[str, TelemetryConnector] = {}
        problems: dict[str, str] = {}
        # v0.14: Loki, Prometheus, Tempo and Jaeger are reached directly (<X>_URL and its credentials) or through a
        # Grafana datasource proxy (GRAFANA_<X>_UID with GRAFANA_URL and GRAFANA_TOKEN), never both.
        vias: dict[str, GrafanaVia | None] = {}
        for kind in ("loki", "prometheus", "tempo", "jaeger"):
            try:
                vias[kind] = grafana_via(settings, kind)
            except ConnectorError as exc:
                problems[kind] = exc.message

        def direct(kind: str, url: str, **creds: Any) -> dict[str, Any] | None:
            """Connection keyword arguments for ``kind``: through Grafana, directly, or ``None`` (not configured)."""
            if kind in problems:
                return None
            via = vias.get(kind)
            if via is not None:
                return {"url": via.proxy_url, "bearer_token": via.token, "transport": transports.get(kind)}
            if not url.strip():
                return None
            return {"url": url, **creds, "transport": transports.get(kind)}

        def proxied(kind: str, connector: TelemetryConnector) -> TelemetryConnector:
            via = vias.get(kind)
            if via is None:
                return connector
            return GrafanaProxied(
                connector,
                via,
                timeout=limits.timeout,
                transport=transports.get("grafana", transports.get(kind)),
            )

        if (
            kw := direct(
                "loki",
                settings.loki_url,
                tenant_id=settings.loki_tenant_id.strip(),
                bearer_token=settings.loki_bearer_token.get_secret_value(),
                username=settings.loki_username,
                password=settings.loki_password.get_secret_value(),
            )
        ) is not None:
            try:
                connectors["loki"] = proxied(
                    "loki",
                    LokiConnector(service_label=settings.loki_service_label, templates=templates, limits=limits, **kw),
                )
            except ConnectorError as exc:
                problems["loki"] = exc.message
        if (
            kw := direct(
                "prometheus",
                settings.prometheus_url,
                bearer_token=settings.prometheus_bearer_token.get_secret_value(),
                username=settings.prometheus_username,
                password=settings.prometheus_password.get_secret_value(),
            )
        ) is not None:
            try:
                connectors["prometheus"] = proxied(
                    "prometheus",
                    PrometheusConnector(
                        service_label=settings.prometheus_service_label, templates=templates, limits=limits, **kw
                    ),
                )
            except ConnectorError as exc:
                problems["prometheus"] = exc.message
        if settings.datadog_enabled:
            try:
                connectors["datadog"] = DatadogConnector(
                    site=settings.datadog_site,
                    api_key=settings.datadog_api_key.get_secret_value(),
                    app_key=settings.datadog_app_key.get_secret_value(),
                    env=settings.datadog_env,
                    log_indexes=settings.datadog_log_indexes.split(","),
                    max_spans=settings.datadog_max_spans,
                    local_api_url=settings.datadog_local_api_url,
                    templates=templates,
                    limits=limits,
                    transport=transports.get("datadog"),
                )
            except ConnectorError as exc:
                problems["datadog"] = exc.message
        if settings.azure_monitor_enabled:
            try:
                connectors["azure_monitor"] = AzureMonitorConnector(
                    workspace_id=settings.azure_monitor_workspace_id,
                    auth_mode=settings.azure_monitor_auth_mode,
                    tenant_id=settings.azure_tenant_id,
                    client_id=settings.azure_client_id,
                    client_secret=settings.azure_client_secret.get_secret_value(),
                    max_records=settings.azure_monitor_max_records,
                    local_api_url=settings.azure_monitor_local_api_url,
                    templates=templates,
                    limits=limits,
                    transport=transports.get("azure_monitor"),
                )
            except ConnectorError as exc:
                problems["azure_monitor"] = exc.message
        if settings.cloudwatch_enabled:
            try:
                from opspilot_shared.connectors.cloudwatch import CloudWatchConnector  # loads botocore only when on

                connectors["cloudwatch"] = CloudWatchConnector(
                    region=settings.cloudwatch_region,
                    resources=load_resources(settings.cloudwatch_resources_file),
                    limits=limits,
                    auth_mode=settings.cloudwatch_auth_mode,
                    profile=settings.cloudwatch_aws_profile,
                    access_key_id=settings.cloudwatch_access_key_id.get_secret_value(),
                    secret_access_key=settings.cloudwatch_secret_access_key.get_secret_value(),
                    session_token=settings.cloudwatch_session_token.get_secret_value(),
                    role_arn=settings.cloudwatch_role_arn,
                    account_id=settings.cloudwatch_account_id,
                    max_records=settings.cloudwatch_max_records,
                    query_timeout=settings.cloudwatch_query_timeout_seconds,
                    local_endpoint_url=settings.cloudwatch_local_endpoint_url,
                    clients=(cloudwatch_clients or None),
                )  # type: ignore[assignment]
            except ConnectorError as exc:
                problems["cloudwatch"] = exc.message
        traces = {
            "limits": limits,
            "max_traces": settings.traces_max_traces,
            "max_spans": settings.traces_max_spans,
            "slow_span_ms": settings.traces_slow_span_ms,
        }
        if (
            kw := direct(  # v0.14 distributed traces
                "tempo",
                settings.tempo_url,
                tenant_id=settings.tempo_tenant_id.strip(),
                bearer_token=settings.tempo_bearer_token.get_secret_value(),
                username=settings.tempo_username,
                password=settings.tempo_password.get_secret_value(),
            )
        ) is not None:
            try:
                connectors["tempo"] = proxied("tempo", TempoConnector(**kw, **traces))  # type: ignore[arg-type]
            except ConnectorError as exc:
                problems["tempo"] = exc.message
        if (
            kw := direct(
                "jaeger",
                settings.jaeger_url,
                bearer_token=settings.jaeger_bearer_token.get_secret_value(),
                username=settings.jaeger_username,
                password=settings.jaeger_password.get_secret_value(),
            )
        ) is not None:
            try:
                connectors["jaeger"] = proxied("jaeger", JaegerConnector(**kw, **traces))  # type: ignore[arg-type]
            except ConnectorError as exc:
                problems["jaeger"] = exc.message
        k8s_on = bool(settings.kubernetes_url.strip())  # v0.21
        if settings.github_changes_enabled or settings.argocd_url.strip() or k8s_on:  # v0.13 change history
            sources: ChangeSources | None = None
            try:
                sources = load_change_sources(settings.change_sources_file)
            except ConnectorError as exc:
                for cid, on in (
                    ("github", settings.github_changes_enabled),
                    ("argocd", settings.argocd_url.strip()),
                    ("kubernetes", k8s_on),
                ):
                    if on:
                        problems[cid] = exc.message
            if sources is not None and settings.github_changes_enabled:
                try:
                    connectors["github"] = GitHubConnector(
                        token=settings.github_changes_token.get_secret_value(),
                        sources=sources,
                        limits=limits,
                        api_url=settings.github_changes_api_url,
                        lookback_hours=settings.change_lookback_hours,
                        transport=transports.get("github"),
                    )
                except ConnectorError as exc:
                    problems["github"] = exc.message
            if sources is not None and settings.argocd_url.strip():
                try:
                    connectors["argocd"] = ArgoCDConnector(
                        url=settings.argocd_url,
                        token=settings.argocd_token.get_secret_value(),
                        sources=sources,
                        limits=limits,
                        lookback_hours=settings.change_lookback_hours,
                        transport=transports.get("argocd"),
                    )
                except ConnectorError as exc:
                    problems["argocd"] = exc.message
            if sources is not None and k8s_on:
                try:
                    connectors["kubernetes"] = KubernetesConnector(
                        url=settings.kubernetes_url,
                        token=settings.kubernetes_token.get_secret_value(),
                        sources=sources,
                        limits=limits,
                        ca_file=str(settings.kubernetes_ca_file) if settings.kubernetes_ca_file else None,
                        lookback_hours=settings.change_lookback_hours,
                        transport=transports.get("kubernetes"),
                    )
                except ConnectorError as exc:
                    problems["kubernetes"] = exc.message
        env = (plugin_environment() if environ is None else dict(environ)) if specs else {}
        for spec in specs:
            try:
                built = build_custom(
                    spec, env=env, limits=limits, templates=templates, transport=transports.get(spec.kind)
                )
            except ConnectorError as exc:
                problems[spec.kind] = exc.message
                continue
            if built is not None:
                connectors[spec.kind] = built
        return cls(connectors, problems, template_problems, specs, custom_problems)

    def get(self, connector_id: str) -> TelemetryConnector:
        c = self._connectors.get(connector_id)
        if c is None:
            if connector_id in KNOWN:
                why = self._problems.get(connector_id) or f"set {KNOWN[connector_id]['env']} to enable it"
                raise ConnectorError("not_configured", f"{KNOWN[connector_id]['name']} is not configured: {why}")
            if (spec := self._custom.get(connector_id)) is not None:
                why = self._problems.get(connector_id) or f"set {spec.env_hint} to enable it"
                raise ConnectorError("not_configured", f"{spec.name} is not configured: {why}")
            raise ConnectorError("invalid_request", f"unknown connector {connector_id!r}")
        return c

    @property
    def configured(self) -> list[str]:
        return list(self._connectors)

    def describe(self) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for cid, meta in KNOWN.items():
            if cid in self._connectors:
                items.append(self._connectors[cid].info())
            else:
                items.append(
                    {
                        "id": cid,
                        "kind": cid,
                        "name": meta["name"],
                        "signal": meta["signal"],
                        "signals": meta["signals"],
                        "configured": False,
                        "problem": self._problems.get(cid),
                        "hint": f"set {meta['env']} (see .env.example)",
                    }
                )
        for kind, spec in self._custom.items():  # v0.15: custom adapters, after the built-in connectors
            if kind in self._connectors:
                items.append(self._connectors[kind].info())
            else:
                items.append(
                    {
                        "id": kind,
                        "kind": kind,
                        "name": spec.name,
                        "signal": spec.signals[0],
                        "signals": list(spec.signals),
                        "configured": False,
                        "problem": self._problems.get(kind),
                        "hint": f"set {spec.env_hint}",
                        "custom": {**spec.origin, "verified": False},
                    }
                )
        enabled = {s.origin.get("entry_point") for s in self._custom.values()}
        return {
            "connectors": items,
            "template_problems": self.template_problems,
            "planned": list(PLANNED),
            "custom_problems": self.custom_problems,
            # installed but not named in CONNECTOR_PLUGINS: listed so an operator can enable them; never imported
            "available_plugins": sorted(n for n in installed_plugins() if n not in enabled),
        }
