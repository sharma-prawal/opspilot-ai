"""Declarative JSON-over-HTTP adapters (v0.15): an internal log or metric API as a connector, without Python.

``JSON_ADAPTERS_FILE`` names a YAML file describing up to eight adapters::

    adapters:
      - kind: orders_api                 # connector id; its secrets are ORDERS_API_* variables
        name: Orders log API
        base_url: https://logs.internal.example/api
        auth: {type: bearer, token_env: ORDERS_API_TOKEN}   # or none, basic (username, password_env), header
        time_format: rfc3339             # how ${start}/${end} are written: rfc3339, epoch_s or epoch_ms
        service_label: service           # shown in the UI; the service always arrives as ${service}
        test: {path: /health, version: $.version}
        services: {path: /services, params: {from: "${start}", to: "${end}"}, items: "$.services[*]"}
        templates:
          - id: errors
            label: Errors and warnings
            signal: log
            path: /logs/search
            params: {service: "${service}", from: "${start}", to: "${end}", level: "error,warn", limit: "${limit}"}
            items: "$.results[*]"
            fields: {time: $.ts, message: $.msg, level: $.level, service: $.svc, trace_id: $.trace_id}
          - id: error_ratio
            label: 5xx ratio
            signal: metric
            metric: http_5xx_ratio
            unit: ratio
            path: /metrics/error-ratio
            params: {service: "${service}", from: "${start}", to: "${end}"}
            items: "$.points[*]"
            fields: {time: $.t, value: $.v}

Rules, enforced when the file is loaded (a broken adapter is reported and skipped, never half-loaded):

- **GET only, fixed paths.** Every path is literal text (no placeholder) below ``base_url``; the read-only HTTP client
  allowlists exactly the declared paths, refuses redirects and caps the response size.
- **Four placeholders.** Query-parameter values may contain ``${service}``, ``${start}``, ``${end}`` and ``${limit}``
  and nothing else; the service is a validated slug and the window is checked before any request.
- **Secrets from the environment only.** ``token_env`` / ``password_env`` must name a variable that starts with the
  adapter's own prefix (``<KIND>_``); the file never holds a credential.
- **Mapping.** ``items`` is a JSONPath (``$.a.b[*]``) to the list of results; ``fields`` are JSONPaths into each item
  (``$.x.y`` or ``$.x[0]``). Logs need ``time`` and ``message``; metrics need ``time`` and ``value``. A record outside
  the window or of another service is rejected (counted), never re-labelled.

Declarative adapters are custom, unverified connectors and run behind the same guard as plugins.
"""

from __future__ import annotations

import math
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from opspilot_shared.connectors.base import HttpConnector
from opspilot_shared.connectors.contract import (
    KIND_PATTERN,
    ConnectionStatus,
    ConnectorError,
    FetchResult,
    FetchWindow,
    QueryProvenance,
    QueryTemplate,
    Signal,
)
from opspilot_shared.connectors.plugins import MAX_CUSTOM, CustomSpec, PluginContext
from opspilot_shared.connectors.templates import _SERVICE
from opspilot_shared.uploads.model import LogRecord, MetricRecord
from opspilot_shared.uploads.parse import infer_level, log_line_fields, map_level, normalize_service

_PATH = re.compile(r"^/[A-Za-z0-9._~\-/]{0,200}$")
_PARAM = re.compile(r"^[A-Za-z0-9_.\[\]\-]{1,60}$")
_PLACEHOLDER = re.compile(r"\$\{([^}]*)\}")
PLACEHOLDERS = ("service", "start", "end", "limit")
_JSONPATH = re.compile(r"^\$((\.[A-Za-z_@][A-Za-z0-9_@\-]{0,62})|(\[(\d{1,4}|\*)\])){0,12}$")
_TOKEN = re.compile(r"\.([A-Za-z_@][A-Za-z0-9_@\-]{0,62})|\[(\d{1,4}|\*)\]")
_METRIC = re.compile(r"^[a-z0-9_]{2,63}$")
_SERIES_SLACK_SECONDS = 60


# -- JSONPath subset ------------------------------------------------------------------------------------------------
def check_path(expr: str, *, wildcard: bool) -> str:
    if not _JSONPATH.match(expr):
        raise ValueError(f"{expr[:60]!r} is not a supported JSONPath ($.a.b, $.a[0], $.a[*])")
    if "[*]" in expr and not wildcard:
        raise ValueError(f"{expr[:60]!r}: [*] is only allowed in items")
    if expr.count("[*]") > 1:
        raise ValueError(f"{expr[:60]!r}: at most one [*]")
    return expr


def select(doc: Any, expr: str) -> list[Any]:
    """Values at ``expr`` (a checked JSONPath). ``[*]`` expands a list; a missing step yields nothing."""
    current: list[Any] = [doc]
    for name, index in _TOKEN.findall(expr[1:]):
        nxt: list[Any] = []
        for value in current:
            if name:
                if isinstance(value, dict) and name in value:
                    nxt.append(value[name])
            elif index == "*":
                if isinstance(value, list):
                    nxt.extend(value)
            elif isinstance(value, list) and int(index) < len(value):
                nxt.append(value[int(index)])
        current = nxt
    return current


def first(doc: Any, expr: str | None) -> Any:
    if not expr:
        return None
    found = select(doc, expr)
    return found[0] if found else None


# -- file schema ----------------------------------------------------------------------------------------------------
class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _check_params(params: dict[str, str]) -> dict[str, str]:
    if len(params) > 20:
        raise ValueError("at most 20 query parameters")
    for key, value in params.items():
        if not _PARAM.match(key):
            raise ValueError(f"parameter name {key[:40]!r} is not allowed")
        if not isinstance(value, str) or len(value) > 300:
            raise ValueError(f"parameter {key!r} must be a string of at most 300 characters")
        for name in _PLACEHOLDER.findall(value):
            if name not in PLACEHOLDERS:
                raise ValueError(
                    f"parameter {key!r}: only ${{service}}, ${{start}}, ${{end}} and ${{limit}} are allowed"
                )
        if "$" in _PLACEHOLDER.sub("", value) or "{" in _PLACEHOLDER.sub("", value):
            raise ValueError(f"parameter {key!r}: '$' and '{{' may appear only in a placeholder")
    return params


def _check_api_path(path: str) -> str:
    if not _PATH.match(path) or ".." in path or "//" in path:
        raise ValueError(f"path {path[:60]!r} must be a fixed path such as /logs/search (no placeholder, '..' or '//')")
    return path


class Endpoint(_Model):
    path: str
    params: dict[str, str] = Field(default_factory=dict)

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return _check_api_path(v)

    @field_validator("params")
    @classmethod
    def _query(cls, v: dict[str, str]) -> dict[str, str]:
        return _check_params(v)


class TestSpec(Endpoint):
    version: str | None = None

    @field_validator("version")
    @classmethod
    def _v(cls, v: str | None) -> str | None:
        return check_path(v, wildcard=False) if v else v


class ServicesSpec(Endpoint):
    items: str

    @field_validator("items")
    @classmethod
    def _i(cls, v: str) -> str:
        return check_path(v, wildcard=True)


class Fields(_Model):
    time: str
    message: str | None = None
    level: str | None = None
    service: str | None = None
    trace_id: str | None = None
    span_id: str | None = None
    value: str | None = None

    @model_validator(mode="after")
    def _paths(self) -> Fields:
        for expr in self.model_dump().values():
            if expr is not None:
                check_path(expr, wildcard=False)
        return self


class TemplateSpec(Endpoint):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    label: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=300)
    signal: Literal["log", "metric"]
    metric: str | None = None
    unit: str = Field(default="", max_length=20)
    items: str
    fields: Fields
    default: bool = True

    @model_validator(mode="after")
    def _shape(self) -> TemplateSpec:
        check_path(self.items, wildcard=True)
        if "${service}" not in "".join(self.params.values()):
            raise ValueError(f"{self.id}: a template must send ${{service}} so it is scoped to one service")
        if self.signal == "log" and not self.fields.message:
            raise ValueError(f"{self.id}: a log template maps fields.message")
        if self.signal == "metric":
            if not self.fields.value:
                raise ValueError(f"{self.id}: a metric template maps fields.value")
            if not self.metric or not _METRIC.match(self.metric):
                raise ValueError(f"{self.id}: a metric template needs a metric name (lower-case, digits, _)")
        return self


class AuthSpec(_Model):
    type: Literal["none", "bearer", "basic", "header"] = "none"
    token_env: str | None = None  # bearer token or header value
    username: str | None = Field(default=None, max_length=120)
    password_env: str | None = None
    header: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9\-]{1,60}$")


class AdapterSpec(_Model):
    kind: str = Field(pattern=KIND_PATTERN)
    name: str = Field(min_length=1, max_length=60)
    base_url: str = Field(min_length=8, max_length=300)
    auth: AuthSpec = AuthSpec()
    time_format: Literal["rfc3339", "epoch_s", "epoch_ms"] = "rfc3339"
    service_label: str = Field(default="service", pattern=r"^[A-Za-z_][A-Za-z0-9_.]{0,62}$")
    test: TestSpec
    services: ServicesSpec | None = None
    templates: list[TemplateSpec] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def _consistent(self) -> AdapterSpec:
        ids = [t.id for t in self.templates]
        if len(set(ids)) != len(ids):
            raise ValueError("template ids must be unique")
        prefix = f"{self.kind.upper()}_"
        a = self.auth
        for env in (a.token_env, a.password_env):
            if env is not None and not re.fullmatch(re.escape(prefix) + r"[A-Z0-9_]{1,60}", env):
                raise ValueError(f"secret variables must start with {prefix} (got {env[:40]!r})")
        need = {"bearer": a.token_env, "header": a.token_env and a.header, "basic": a.username and a.password_env}
        if a.type in need and not need[a.type]:
            raise ValueError(f"auth type {a.type!r} is missing its settings")
        return self


class AdaptersFile(_Model):
    adapters: list[AdapterSpec] = Field(max_length=MAX_CUSTOM)


def load_declarative(path: Path | None) -> tuple[list[CustomSpec], list[str]]:
    """Specs for the adapters in ``JSON_ADAPTERS_FILE`` and problems with the file."""
    if path is None:
        return [], []
    try:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return [], [f"JSON_ADAPTERS_FILE not used: {str(exc).splitlines()[0][:160]}"]
    raw = doc.get("adapters") if isinstance(doc, dict) else None
    if not isinstance(raw, list):
        return [], ['JSON_ADAPTERS_FILE not used: expected "adapters:" with a list']
    specs: list[CustomSpec] = []
    problems: list[str] = []
    for i, item in enumerate(raw[:MAX_CUSTOM]):
        try:
            spec = AdapterSpec.model_validate(item)
        except ValidationError as exc:
            err = exc.errors()[0]
            where = ".".join(str(p) for p in err["loc"])
            problems.append(f"adapter {i + 1} in JSON_ADAPTERS_FILE skipped: {where}: {err['msg'][:160]}")
            continue
        specs.append(_custom_spec(spec, Path(path).name))
    if len(raw) > MAX_CUSTOM:
        problems.append(f"JSON_ADAPTERS_FILE: only the first {MAX_CUSTOM} adapters are read")
    return specs, problems


def _custom_spec(spec: AdapterSpec, filename: str) -> CustomSpec:
    templates = tuple(
        QueryTemplate(
            id=t.id,
            connector=spec.kind,
            label=t.label,
            description=t.description,
            query=describe_request(t),
            metric=t.metric,
            unit=t.unit,
            signal=t.signal,
            default=t.default,
            source="plugin",
        )
        for t in spec.templates
    )
    hints = [e for e in (spec.auth.token_env, spec.auth.password_env) if e]

    def build(ctx: PluginContext) -> DeclarativeConnector:
        return DeclarativeConnector(spec, ctx)

    def no_file_templates(t: QueryTemplate) -> None:
        raise ValueError(f"{t.id}: {spec.name} templates are defined in JSON_ADAPTERS_FILE")

    return CustomSpec(
        kind=spec.kind,
        name=spec.name,
        signals=tuple(dict.fromkeys(t.signal for t in spec.templates)),  # type: ignore[arg-type]
        env_hint=" and ".join(hints) or "nothing (no credentials)",
        origin={"source": "declarative", "file": filename},
        templates=templates,
        check_template=no_file_templates,
        build=build,
    )


def describe_request(t: TemplateSpec) -> str:
    """The request a template sends, with its placeholders, as shown in previews and reports."""
    query = "&".join(f"{k}={v}" for k, v in t.params.items())
    return f"GET {t.path}" + (f"?{query}" if query else "")


# -- connector ------------------------------------------------------------------------------------------------------
def _parse_time(raw: Any) -> datetime | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        if not math.isfinite(raw):
            return None
        seconds = raw / 1000 if abs(raw) > 1e11 else raw
        try:
            return datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str) and 10 <= len(raw) <= 40:
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return dt.astimezone(UTC) if dt.tzinfo else None
    return None


class DeclarativeConnector(HttpConnector):
    """One adapter from ``JSON_ADAPTERS_FILE`` (see the module docstring)."""

    def __init__(self, spec: AdapterSpec, ctx: PluginContext) -> None:
        self.spec = spec
        self.KIND = spec.kind
        self.NAME = spec.name
        self.SIGNAL: Signal = spec.templates[0].signal
        self._by_id = {t.id: t for t in spec.templates}
        a = spec.auth
        token = ctx.secret(a.token_env.removeprefix(f"{spec.kind.upper()}_")) if a.token_env else ""
        password = ctx.secret(a.password_env.removeprefix(f"{spec.kind.upper()}_")) if a.password_env else ""
        if a.type in ("bearer", "header") and not token:
            raise ConnectorError("not_configured", f"{spec.name}: set {a.token_env}")
        if a.type == "basic" and not password:
            raise ConnectorError("not_configured", f"{spec.name}: set {a.password_env}")
        headers = {a.header: token} if a.type == "header" and a.header else None
        super().__init__(
            url=spec.base_url,
            service_label=spec.service_label,
            templates=list(ctx.templates),
            limits=ctx.limits,
            headers=headers,
            bearer_token=token if a.type == "bearer" else "",
            username=a.username or "" if a.type == "basic" else "",
            password=password if a.type == "basic" else "",
            transport=ctx.transport,
            header_credentials=a.type == "header",
        )
        if a.type == "header":
            self._auth_mode = f"{a.header} header"

    @property
    def signals(self) -> tuple[Signal, ...]:
        return tuple(dict.fromkeys(t.signal for t in self.spec.templates))  # type: ignore[arg-type]

    def allowed_paths(self) -> list[str]:
        paths = [self.spec.test.path, *(t.path for t in self.spec.templates)]
        if self.spec.services:
            paths.append(self.spec.services.path)
        return list(dict.fromkeys(paths))

    def extra_info(self) -> dict[str, Any]:
        return {"time_format": self.spec.time_format}

    def _time(self, dt: datetime) -> str:
        if self.spec.time_format == "epoch_s":
            return str(int(dt.timestamp()))
        if self.spec.time_format == "epoch_ms":
            return str(int(dt.timestamp() * 1000))
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")

    def _params(self, params: dict[str, str], service: str, window: FetchWindow | None, limit: int) -> dict[str, str]:
        values = {
            "service": service,
            "start": self._time(window.start) if window else "",
            "end": self._time(window.end) if window else "",
            "limit": str(limit),
        }
        return {k: _PLACEHOLDER.sub(lambda m: values[m.group(1)], v) for k, v in params.items()}

    async def test(self) -> ConnectionStatus:
        now = datetime.now(UTC)
        t0 = time.perf_counter()
        try:
            doc, _ = await self.http.get_json(self.spec.test.path, self._params(self.spec.test.params, "", None, 1))
        except ConnectorError as exc:
            status = exc.kind if exc.kind in ("auth_error", "unavailable") else "error"
            return ConnectionStatus(
                connector=self.id,
                status="unavailable" if exc.kind == "timeout" else status,  # type: ignore[arg-type]
                message=exc.message,
                checked_at=now,
            )
        raw = first(doc, self.spec.test.version)
        version = str(raw)[:40] if isinstance(raw, str | int | float) and not isinstance(raw, bool) else None
        return ConnectionStatus(
            connector=self.id,
            status="ok",
            message=f"{self.NAME} answered" + (f" (version {version})" if version else ""),
            version=version,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            checked_at=now,
        )

    async def services(self, window: FetchWindow) -> list[str]:
        self.check_window(window)
        if self.spec.services is None:
            return []
        s = self.spec.services
        doc, _ = await self.http.get_json(s.path, self._params(s.params, "", window, 200))
        return sorted({v for v in select(doc, s.items) if isinstance(v, str) and _SERVICE.match(v)})[:200]

    async def fetch(self, template: QueryTemplate, service: str, window: FetchWindow) -> FetchResult:
        self.check_window(window)
        if not _SERVICE.match(service):
            raise ConnectorError("invalid_request", "service must be a lower-case slug such as checkout-api")
        spec = self._by_id.get(template.id)
        if spec is None or template.connector != self.KIND:
            raise ConnectorError("invalid_request", f"unknown {self.NAME} template {template.id!r}")
        limit = self.limits.max_log_lines
        params = self._params(spec.params, service, window, limit + 1)
        # Provenance records the request as sent (parameters only: credentials always travel in headers).
        sent = "&".join(f"{k}={v}" for k, v in params.items())
        query = f"GET {spec.path}" + (f"?{sent}" if sent else "")
        prov = self.provenance(template, service, window, endpoint=spec.path, query=query, limit=limit)
        t0 = time.perf_counter()
        try:
            doc, _ = await self.http.get_json(spec.path, params)
            items = select(doc, spec.items)
            if not items and first(doc, spec.items.rsplit("[*]", 1)[0]) is None:
                raise ConnectorError("invalid_response", f"the answer has no {spec.items.rsplit('[*]', 1)[0]}")
            logs, metrics = self._records(spec, items[: limit + 1], service, window, prov)
        except ConnectorError as exc:
            prov.status, prov.error = "error", exc.as_dict()
            prov.duration_ms = round((time.perf_counter() - t0) * 1000, 1)
            return FetchResult(provenance=prov)
        prov.duration_ms = round((time.perf_counter() - t0) * 1000, 1)
        prov.truncated = len(items) > limit
        if prov.truncated:
            prov.issues.append(f"the {limit}-item limit was reached: the API returned more results than were read")
        if prov.rejected:
            prov.issues.append(
                f"{prov.rejected} item(s) rejected (no usable time or value, outside the window or another service)"
            )
        prov.returned = len(logs) + len(metrics)
        prov.status = "ok" if prov.returned else "empty"
        prov.series = 1 if metrics else None
        return FetchResult(provenance=prov, logs=logs, metrics=metrics)

    def _records(
        self, spec: TemplateSpec, items: list[Any], service: str, window: FetchWindow, prov: QueryProvenance
    ) -> tuple[list[LogRecord], list[MetricRecord]]:
        f = spec.fields
        lo = window.start.timestamp() - _SERIES_SLACK_SECONDS
        hi = window.end.timestamp() + _SERIES_SLACK_SECONDS
        rows: list[tuple[datetime, str, Any]] = []
        for item in items[: self.limits.max_log_lines]:
            raw_ts = first(item, f.time)
            ts = _parse_time(raw_ts)
            svc_raw = first(item, f.service)
            if ts is None or not lo <= ts.timestamp() <= hi:
                prov.rejected += 1
                continue
            if f.service and normalize_service(svc_raw) != service:
                prov.rejected += 1
                continue
            rows.append((ts, str(raw_ts)[:40], item))
        rows.sort(key=lambda r: r[0])
        logs: list[LogRecord] = []
        metrics: list[MetricRecord] = []
        for ts, ts_raw, item in rows:
            if spec.signal == "metric":
                value = first(item, f.value)
                if isinstance(value, bool) or not isinstance(value, int | float | str):
                    prov.rejected += 1
                    continue
                try:
                    number = float(value)
                except ValueError:
                    prov.rejected += 1
                    continue
                if not math.isfinite(number):
                    prov.rejected += 1
                    continue
                metrics.append(
                    MetricRecord(
                        ts=ts,
                        ts_original=ts_raw,
                        tz="UTC",
                        service=service,
                        service_source="query",
                        source=f"{prov.id}:point {len(metrics) + 1}",
                        metric=spec.metric or "value",
                        metric_original=spec.metric or "value",
                        value=number,
                        unit=spec.unit,
                    )
                )
                continue
            message = first(item, f.message)
            if not isinstance(message, str | int | float) or isinstance(message, bool):
                prov.rejected += 1
                continue
            text, secrets = self.http.redact_secrets(str(message))
            parsed = log_line_fields(text)
            prov.redactions += parsed["redactions"] + secrets
            level = map_level(first(item, f.level)) or parsed["level"]
            trace = first(item, f.trace_id)
            span = first(item, f.span_id)
            logs.append(
                LogRecord(
                    ts=ts,
                    ts_original=ts_raw,
                    tz="UTC",
                    service=service,
                    service_source="record" if f.service else "query",
                    source=f"{prov.id}:entry {len(logs) + 1}",
                    level=level or infer_level(parsed["message"]),  # type: ignore[arg-type]
                    level_inferred=level is None,
                    message=parsed["message"],
                    trace_id=str(trace)[:64] if isinstance(trace, str) and trace else parsed["trace_id"],
                    span_id=str(span)[:32] if isinstance(span, str) and span else parsed["span_id"],
                    attributes=dict(parsed["attributes"]),
                )
            )
        return logs, metrics
