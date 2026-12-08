"""Grafana Tempo and Jaeger connectors (v0.14): distributed traces over their official read APIs, read-only.

Both turn one built-in template (error spans, slow spans, recent traces) for one service and window into the spans of
a bounded number of matching traces, so a failing request can be followed across services. Every span becomes a
``SpanRecord`` with the source reference ``tempo|jaeger/<template>/<service>:span N``; spans that matched the template
are marked ``matched``, a span whose parent is not in the snapshot is marked ``parent_missing``.

Grafana Tempo (https://grafana.com/docs/tempo/latest/api_docs/), all GET:

- ``/api/status/buildinfo``: version, for the connection test;
- ``/api/search/tags``: authentication/tenant probe;
- ``/api/v2/search/tag/resource.service.name/values``: services seen in the window;
- ``/api/search`` with a TraceQL ``q``, ``start``/``end`` (Unix seconds), ``limit`` and ``spss``: matching traces
  (``traces[].traceID``, hex, leading zeros dropped);
- ``/api/v2/traces/<32 hex>`` with ``start``/``end``: one trace as OTLP JSON (``{"trace": {"resourceSpans": …}}``,
  base64 IDs, enum names such as ``SPAN_KIND_SERVER`` and ``STATUS_CODE_ERROR``).

Jaeger v2 query service, ``api_v3`` (https://www.jaegertracing.io/docs/latest/architecture/apis/), all GET:

- ``/api/v3/services``: connection test and services;
- ``/api/v3/traces`` with ``query.serviceName``, ``query.startTimeMin``/``Max`` (RFC 3339), ``query.searchDepth``
  and optionally ``query.attributes`` or ``query.durationMin``: the whole matching traces as OTLP JSON
  (``{"result": {"resourceSpans": …}}``, hex IDs, numeric kind and status codes). No match is HTTP 404 "No traces
  found", which is an empty result, not an error.

Verified against grafana/tempo:2.10.10 and jaegertracing/jaeger:2.23.0 (``make telemetry-up``). Templates are built
in: an operator tunes them with ``TRACES_SLOW_SPAN_MS``, ``TRACES_MAX_TRACES`` and ``TRACES_MAX_SPANS`` and never
writes TraceQL or search parameters.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from opspilot_shared.connectors.base import HttpConnector, from_epoch_ns
from opspilot_shared.connectors.contract import (
    ConnectionStatus,
    ConnectorError,
    FetchResult,
    FetchWindow,
    QueryProvenance,
    QueryTemplate,
    Signal,
)
from opspilot_shared.connectors.templates import _SERVICE
from opspilot_shared.uploads.model import SpanRecord
from opspilot_shared.uploads.parse import normalize_service, scrub

TEMPO_SEARCH = "/api/search"
TEMPO_TRACE = r"/api/v2/traces/[0-9a-f]{32}"
TEMPO_SERVICES = "/api/v2/search/tag/resource.service.name/values"
JAEGER_TRACES = "/api/v3/traces"
JAEGER_SERVICES = "/api/v3/services"

_HEX = re.compile(r"^[0-9a-f]+$")
_KIND = {0: "unspecified", 1: "internal", 2: "server", 3: "client", 4: "producer", 5: "consumer"}
_STATUS = {0: "unset", 1: "ok", 2: "error"}
# Span attributes kept as evidence (OpenTelemetry semantic conventions, old and new names). Everything else, such as
# full URLs, statements, headers and user identifiers, stays in the tracing backend.
_KEEP = (
    "http.request.method",
    "http.method",
    "http.route",
    "http.response.status_code",
    "http.status_code",
    "rpc.system",
    "rpc.service",
    "rpc.method",
    "rpc.grpc.status_code",
    "db.system",
    "db.system.name",
    "db.operation",
    "db.operation.name",
    "db.namespace",
    "peer.service",
    "server.address",
    "server.port",
    "net.peer.name",
    "messaging.system",
    "messaging.operation",
    "error.type",
)
_RESOURCE_KEEP = ("service.version", "deployment.environment", "deployment.environment.name", "k8s.namespace.name")
MAX_SPANS_PER_TRACE = 1000  # spans read from one trace; a trace past it is cut and flagged


# Built-in templates (v0.14), the same three for both backends. ``$selector`` scopes to the service (Tempo:
# ``resource.service.name = "<service>"``; Jaeger: ``query.serviceName``) and ``$slow`` is TRACES_SLOW_SPAN_MS. Each
# returns the whole matching traces (up to TRACES_MAX_TRACES) with the matching spans marked. They cannot be overridden
# in TELEMETRY_TEMPLATES_FILE.
_TEMPLATE_SPECS = (
    (
        "error_spans",
        "Error spans and their traces",
        "Traces in which a span of the service has status error, read whole (to see which call failed)",
        {"tempo": "{ $selector && status = error }", "jaeger": '$selector query.attributes={"error":"true"}'},
        True,
    ),
    (
        "slow_spans",
        "Slow spans and their traces",
        "Traces in which a span of the service lasted at least the slow-span threshold (TRACES_SLOW_SPAN_MS)",
        {"tempo": "{ $selector && duration >= $slow }", "jaeger": "$selector query.durationMin=$slow"},
        True,
    ),
    (
        "service_traces",
        "Recent traces",
        "Traces with any span of the service, errors or not (most recent, up to the trace limit)",
        {"tempo": "{ $selector }", "jaeger": "$selector"},
        False,
    ),
)
TRACE_TEMPLATES: tuple[QueryTemplate, ...] = tuple(
    QueryTemplate(id=tid, connector=c, signal="span", label=label, description=desc, query=q[c], default=dflt)  # type: ignore[arg-type]
    for c in ("tempo", "jaeger")
    for tid, label, desc, q, dflt in _TEMPLATE_SPECS
)


def trace_service(service: str) -> str:
    """A service name that can be put inside a TraceQL string or a search parameter: no quote, brace or backslash."""
    if not _SERVICE.match(service):
        raise ConnectorError("invalid_request", f"invalid service name {service!r}")
    return service


def _hex_id(raw: Any, size: int) -> str | None:
    """A trace (16 bytes) or span (8 bytes) ID as lower-case hex: OTLP JSON hex (Jaeger) or protobuf base64 (Tempo)."""
    if not isinstance(raw, str) or not raw:
        return None
    s = raw.strip()
    if len(s) == size * 2 and _HEX.match(s.lower()):
        return s.lower()
    try:
        b = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(b) != size or not any(b):
        return None
    return b.hex()


def _value(v: Any) -> Any:
    """An OTLP ``AnyValue`` as a scalar (arrays and maps are not kept)."""
    if not isinstance(v, dict):
        return None
    if "stringValue" in v:
        return str(v["stringValue"])
    if "intValue" in v:
        try:
            return int(v["intValue"])
        except (TypeError, ValueError):
            return None
    if "doubleValue" in v:
        try:
            return float(v["doubleValue"])
        except (TypeError, ValueError):
            return None
    if "boolValue" in v:
        return bool(v["boolValue"])
    return None


def _attrs(raw: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(raw, list):
        for kv in raw[:128]:
            if isinstance(kv, dict) and isinstance(kv.get("key"), str):
                out[kv["key"]] = _value(kv.get("value"))
    return out


def _enum(raw: Any, table: dict[int, str], prefix: str) -> str | None:
    if isinstance(raw, int) and raw in table:
        return table[raw]
    if isinstance(raw, str):
        s = raw.strip().upper()
        if s.isdigit() and int(s) in table:
            return table[int(s)]
        if s.startswith(prefix):
            name = s[len(prefix) :].lower()
            return name if name in table.values() else None
    return None


@dataclass(slots=True)
class _Span:
    trace_id: str
    span_id: str
    ts: datetime
    start_ns: str
    parent: str | None
    duration_ms: float | None
    name: str
    kind: str | None
    status: str
    message: str | None
    attributes: dict[str, Any]
    service: str | None
    resource: dict[str, Any]


def otlp_spans(resource_spans: Any, prov: QueryProvenance) -> list[_Span]:
    """Flatten OTLP ``resourceSpans`` into spans; malformed ones are counted in ``prov.rejected``."""
    out: list[_Span] = []
    if not isinstance(resource_spans, list):
        raise ConnectorError("invalid_response", "the trace has no resourceSpans list")
    for rs in resource_spans:
        if not isinstance(rs, dict):
            prov.rejected += 1
            continue
        res = _attrs((rs.get("resource") or {}).get("attributes"))
        service = normalize_service(res.get("service.name"))
        scopes = rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []
        for scope in scopes if isinstance(scopes, list) else []:
            for raw in (scope.get("spans") or []) if isinstance(scope, dict) else []:
                sp = _span(raw, service, res)
                if sp is None:
                    prov.rejected += 1
                else:
                    out.append(sp)
    return out


def _span(raw: Any, service: str | None, resource: dict[str, Any]) -> _Span | None:
    if not isinstance(raw, dict):
        return None
    trace_id, span_id = _hex_id(raw.get("traceId"), 16), _hex_id(raw.get("spanId"), 8)
    start_raw = str(raw.get("startTimeUnixNano") or "")
    ts = from_epoch_ns(start_raw) if start_raw.isdigit() else None
    if trace_id is None or span_id is None or ts is None:
        return None
    end_raw = str(raw.get("endTimeUnixNano") or "")
    duration = None
    if end_raw.isdigit() and int(end_raw) >= int(start_raw):
        duration = round((int(end_raw) - int(start_raw)) / 1e6, 3)
    status: dict[str, Any] = raw["status"] if isinstance(raw.get("status"), dict) else {}
    code = _enum(status.get("code"), _STATUS, "STATUS_CODE_") or "unset"
    message = str(status.get("message") or "")[:300] or None
    attributes = _attrs(raw.get("attributes"))
    for ev in raw.get("events") or []:  # the exception event explains an error span that carries no status message
        if isinstance(ev, dict) and ev.get("name") == "exception":
            ea = _attrs(ev.get("attributes"))
            if ea.get("exception.type"):
                attributes.setdefault("exception.type", ea["exception.type"])
            if code == "error" and not message and ea.get("exception.message"):
                message = str(ea["exception.message"])[:300]
            break
    return _Span(
        trace_id=trace_id,
        span_id=span_id,
        ts=ts,
        start_ns=start_raw,
        parent=_hex_id(raw.get("parentSpanId"), 8),
        duration_ms=duration,
        name=str(raw.get("name") or "span")[:200],
        kind=_enum(raw.get("kind"), _KIND, "SPAN_KIND_"),
        status=code,
        message=message,
        attributes=attributes,
        service=service,
        resource=resource,
    )


class TraceConnector(HttpConnector):
    """Shared fetch logic: find matching traces, read them whole (bounded), normalize, cap, mark matches."""

    SIGNAL: Signal = "span"

    def __init__(self, *, max_traces: int = 20, max_spans: int = 500, slow_span_ms: int = 1000, **kw: Any) -> None:
        self.max_traces = max(1, min(int(max_traces), 50))
        self.max_spans = max(10, min(int(max_spans), 2000))
        self.slow_span_ms = max(1, min(int(slow_span_ms), 600_000))
        super().__init__(service_label="service.name", templates=list(TRACE_TEMPLATES), **kw)

    def extra_info(self) -> dict[str, Any]:
        return {
            "slow_span_ms": self.slow_span_ms,
            "limits_extra": {
                "max_traces_per_query": self.max_traces,
                "max_spans_per_query": self.max_spans,
            },
        }

    # -- subclass hooks ------------------------------------------------------------------------------------------
    def query_text(self, t: QueryTemplate, service: str) -> str:
        raise NotImplementedError

    async def _read(
        self, t: QueryTemplate, service: str, part: FetchWindow, limit: int, window: FetchWindow, prov: QueryProvenance
    ) -> tuple[list[_Span], list[str]]:
        """One bounded search over ``part`` of the window: (spans of the traces read, their IDs, at most limit)."""
        raise NotImplementedError

    def reads(self, window: FetchWindow) -> list[tuple[FetchWindow, int]]:
        """The searches of one query and their trace budgets.

        The backend picks which matching traces a bounded search returns (in practice mostly recent ones), and an
        incident usually has far more failing requests than the trace limit, so one search over the window rarely
        reaches the onset. With an incident time inside the window, half of the budget (rounded up) is read up to it,
        which finds the traces nearest the alert, usually the onset, and the rest after it; budget the first search
        does not use carries over.
        """
        when = window.incident_time
        if when is None or self.max_traces < 2 or not window.start < when < window.end:
            return [(window, self.max_traces)]
        early = (self.max_traces + 1) // 2
        return [
            (FetchWindow(start=window.start, end=when), early),
            (FetchWindow(start=when, end=window.end), self.max_traces - early),
        ]

    async def find(
        self, t: QueryTemplate, service: str, window: FetchWindow, prov: QueryProvenance
    ) -> tuple[list[_Span], int, bool]:
        """(spans of the traces read, number of traces read, whether a search reached its trace budget)."""
        plan = self.reads(window)
        spans: list[_Span] = []
        seen: set[str] = set()
        limited = False
        early = 0
        for n, (part, planned) in enumerate(plan):
            limit = planned if n < len(plan) - 1 else self.max_traces - len(seen)  # unused budget carries over
            if limit < 1:
                break
            got, ids = await self._read(t, service, part, limit, window, prov)
            limited = limited or len(ids) >= limit
            new = {i for i in ids if i not in seen}
            seen |= new
            spans += [sp for sp in got if sp.trace_id in new]
            if n == 0:
                early = len(seen)
        if len(plan) > 1 and window.incident_time is not None:
            prov.traces = {"anchored_at": _iso_z(window.incident_time), "read_before_incident": early}
        return spans, len(seen), limited

    # -- fetch ---------------------------------------------------------------------------------------------------
    def matches(self, t: QueryTemplate, service: str, sp: _Span) -> bool:
        if sp.service != service:
            return False
        if t.id == "error_spans":
            return sp.status == "error"
        if t.id == "slow_spans":
            return sp.duration_ms is not None and sp.duration_ms >= self.slow_span_ms
        return True

    async def fetch(self, template: QueryTemplate, service: str, window: FetchWindow) -> FetchResult:
        self.check_window(window)
        trace_service(service)
        t = self.template(template.id)
        query = self.query_text(t, service)
        endpoint = TEMPO_SEARCH if self.KIND == "tempo" else JAEGER_TRACES
        prov = self.provenance(t, service, window, endpoint=endpoint, query=query, limit=self.max_spans)
        t0 = time.perf_counter()
        try:
            spans, found, limited = await self.find(t, service, window, prov)
            records = self._records(t, service, spans, found, limited, prov)
        except ConnectorError as exc:
            prov.status, prov.error = "error", exc.as_dict()
            prov.duration_ms = round((time.perf_counter() - t0) * 1000, 1)
            return FetchResult(provenance=prov)
        prov.duration_ms = round((time.perf_counter() - t0) * 1000, 1)
        prov.returned = len(records)
        prov.status = "ok" if records else "empty"
        return FetchResult(provenance=prov, spans=records)

    def _records(
        self, t: QueryTemplate, service: str, spans: list[_Span], found: int, limited: bool, prov: QueryProvenance
    ) -> list[SpanRecord]:
        seen: set[tuple[str, str]] = set()
        unique: list[_Span] = []
        for sp in spans:
            if (sp.trace_id, sp.span_id) not in seen:
                seen.add((sp.trace_id, sp.span_id))
                unique.append(sp)
        matched = {(sp.trace_id, sp.span_id) for sp in unique if self.matches(t, service, sp)}
        traces = sorted({sp.trace_id for sp in unique})
        starts: dict[str, datetime] = {}
        for sp in unique:
            if sp.trace_id not in starts or sp.ts < starts[sp.trace_id]:
                starts[sp.trace_id] = sp.ts
        prov.traces = {
            **(prov.traces or {}),
            "matching_traces": found,
            "traces_read": len(traces),
            "matched_spans": len(matched),
            "max_traces": self.max_traces,
            "max_spans": self.max_spans,
            **({"slow_span_ms": self.slow_span_ms} if t.id == "slow_spans" else {}),
            **(
                {
                    "sample_from": _iso_z(min(starts.values())),
                    "sample_to": _iso_z(max(starts.values())),
                }
                if starts
                else {}
            ),
        }
        if limited:
            prov.truncated = True
            prov.issues.append(
                f"the {self.max_traces}-trace limit was reached: other matching traces in the window may not "
                "have been read"
                + (
                    " (half of the limit was read up to the incident time, half after it)"
                    if "anchored_at" in prov.traces
                    else ""
                )
            )
        if len(unique) > self.max_spans:  # matched spans first, then the rest of their traces, earliest first
            prov.truncated = True
            unique.sort(key=lambda s: ((s.trace_id, s.span_id) not in matched, s.ts, s.span_id))
            prov.issues.append(
                f"the {self.max_spans}-span limit was reached: {len(unique) - self.max_spans} span(s) of the read "
                "traces were dropped (spans that matched the template were kept first)"
            )
            unique = unique[: self.max_spans]
        unique.sort(key=lambda s: (s.ts, s.trace_id, s.span_id))
        ids = {(s.trace_id, s.span_id) for s in unique}
        out: list[SpanRecord] = []
        partial = 0
        for n, sp in enumerate(unique, start=1):
            attrs: dict[str, Any] = {}
            if (sp.trace_id, sp.span_id) in matched:
                attrs["matched"] = True
            for k in _RESOURCE_KEEP:
                v = sp.resource.get(k)
                if v not in (None, ""):
                    attrs[k] = v
            for k in (*_KEEP, "exception.type"):
                v = sp.attributes.get(k)
                if v is None or len(attrs) >= 24:
                    continue
                if isinstance(v, str):
                    v, hits = scrub(v[:200])
                    prov.redactions += hits
                attrs[k] = v
            if sp.parent and (sp.trace_id, sp.parent) not in ids:
                attrs["parent_missing"] = True
                partial += 1
            name, hits = scrub(sp.name)
            prov.redactions += hits
            message = None
            if sp.message:
                message, hits = scrub(sp.message)
                prov.redactions += hits
            out.append(
                SpanRecord(
                    ts=sp.ts,
                    ts_original=sp.start_ns,
                    tz="epoch",
                    service=sp.service or service,
                    service_source="record" if sp.service else "query",
                    source=f"{prov.id}:span {n}",
                    name=name,
                    trace_id=sp.trace_id,
                    span_id=sp.span_id,
                    parent_span_id=sp.parent,
                    duration_ms=sp.duration_ms,
                    status=sp.status,  # type: ignore[arg-type]
                    status_message=message,
                    kind=sp.kind,
                    attributes=attrs,
                )
            )
        prov.traces["partial_spans"] = partial
        if partial:
            prov.issues.append(
                f"{partial} span(s) reference a parent span that is not in the snapshot: those traces are partial "
                "(sampling, a span limit or late spans); no missing span is reconstructed"
            )
        return out


class TempoConnector(TraceConnector):
    KIND = "tempo"
    NAME = "Grafana Tempo"

    def __init__(self, *, tenant_id: str = "", **kw: Any) -> None:
        self.tenant_id = tenant_id
        headers = {"X-Scope-OrgID": tenant_id} if tenant_id else {}
        super().__init__(headers=headers, **kw)

    def allowed_paths(self) -> list[str]:
        return ["/api/status/buildinfo", "/api/search/tags", TEMPO_SERVICES, TEMPO_SEARCH]

    def allowed_path_patterns(self) -> list[str]:
        return [TEMPO_TRACE]  # the only variable part is a 32-hex trace ID that Tempo itself returned

    def extra_info(self) -> dict[str, Any]:
        return {"tenant": self.tenant_id or None, **super().extra_info()}

    async def test(self) -> ConnectionStatus:
        return await self.test_paths("/api/status/buildinfo", "/api/search/tags", {})

    async def services(self, window: FetchWindow) -> list[str]:
        self.check_window(window)
        doc, _ = await self.http.get_json(
            TEMPO_SERVICES, {"start": str(int(window.start.timestamp())), "end": str(int(window.end.timestamp()))}
        )
        values = doc.get("tagValues") if isinstance(doc, dict) else None
        names = {str(v.get("value")) for v in values or [] if isinstance(v, dict) and isinstance(v.get("value"), str)}
        return sorted(n for n in names if _SERVICE.match(n))[:200]

    def query_text(self, t: QueryTemplate, service: str) -> str:
        return t.query.replace("$selector", f'resource.service.name = "{trace_service(service)}"').replace(
            "$slow", f"{self.slow_span_ms}ms"
        )

    async def _read(
        self, t: QueryTemplate, service: str, part: FetchWindow, limit: int, window: FetchWindow, prov: QueryProvenance
    ) -> tuple[list[_Span], list[str]]:
        start, end = str(int(window.start.timestamp())), str(int(window.end.timestamp()) + 1)
        doc, _ = await self.http.get_json(
            TEMPO_SEARCH,
            {
                "q": prov.query,
                "start": str(int(part.start.timestamp())),
                "end": str(int(part.end.timestamp()) + (1 if part.end == window.end else 0)),
                "limit": str(limit),
                "spss": "3",
            },
        )
        found = doc.get("traces") if isinstance(doc, dict) else None
        if not isinstance(found, list):
            raise ConnectorError("invalid_response", "Tempo search did not answer with a traces list")
        ids: list[str] = []
        for tr in found:
            raw = str(tr.get("traceID") or "").lower() if isinstance(tr, dict) else ""
            if raw and len(raw) <= 32 and _HEX.match(raw):
                tid = raw.rjust(32, "0")  # Tempo search drops leading zeros
                if tid not in ids:
                    ids.append(tid)
            else:
                prov.rejected += 1
        ids = ids[:limit]
        spans: list[_Span] = []
        failed = 0
        for tid in ids:
            try:
                tdoc, _ = await self.http.get_json(f"/api/v2/traces/{tid}", {"start": start, "end": end})
            except ConnectorError as exc:
                if exc.kind in ("auth_error", "unavailable", "timeout", "rate_limited"):
                    raise
                failed += 1
                continue
            trace = tdoc.get("trace") if isinstance(tdoc, dict) else None
            got = otlp_spans((trace or {}).get("resourceSpans") if isinstance(trace, dict) else None, prov)
            if len(got) > MAX_SPANS_PER_TRACE:
                prov.issues.append(f"trace {tid} has {len(got)} spans; only {MAX_SPANS_PER_TRACE} were read")
                got = got[:MAX_SPANS_PER_TRACE]
            spans += got
        prov.pages = (prov.pages or 0) + 1 + len(ids)
        if failed:
            prov.issues.append(f"{failed} of {len(ids)} matching trace(s) could not be read by ID and are missing")
        return spans, ids


class JaegerConnector(TraceConnector):
    KIND = "jaeger"
    NAME = "Jaeger"

    def allowed_paths(self) -> list[str]:
        return [JAEGER_SERVICES, JAEGER_TRACES]

    async def test(self) -> ConnectionStatus:
        now = datetime.now(UTC)
        t0 = time.perf_counter()
        try:
            doc, _ = await self.http.get_json(JAEGER_SERVICES)
            if not isinstance(doc, dict) or not isinstance(doc.get("services"), list):
                raise ConnectorError("invalid_response", "Jaeger did not answer with a services list (api_v3)")
        except ConnectorError as exc:
            status = exc.kind if exc.kind in ("auth_error", "unavailable") else "error"
            if exc.kind == "timeout":
                status = "unavailable"
            return ConnectionStatus(connector=self.id, status=status, message=exc.message, checked_at=now)  # type: ignore[arg-type]
        return ConnectionStatus(
            connector=self.id,
            status="ok",
            message="Jaeger answered (api_v3)",
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            checked_at=now,
        )

    async def services(self, window: FetchWindow) -> list[str]:
        self.check_window(window)
        doc, _ = await self.http.get_json(JAEGER_SERVICES)
        values = doc.get("services") if isinstance(doc, dict) else None
        return sorted({str(v) for v in values or [] if isinstance(v, str) and _SERVICE.match(v)})[:200]

    def _params(
        self, t: QueryTemplate, service: str, window: FetchWindow | None = None, limit: int | None = None
    ) -> dict[str, str]:
        p = {"query.serviceName": trace_service(service)}
        if t.id == "error_spans":
            p["query.attributes"] = json.dumps({"error": "true"}, separators=(",", ":"))
        elif t.id == "slow_spans":
            p["query.durationMin"] = f"{self.slow_span_ms}ms"
        if window is not None:
            p["query.startTimeMin"] = _rfc3339(window.start)
            p["query.startTimeMax"] = _rfc3339(window.end)
            p["query.searchDepth"] = str(limit or self.max_traces)
        return p

    def query_text(self, t: QueryTemplate, service: str) -> str:
        return " ".join(f"{k}={v}" for k, v in self._params(t, service).items())

    async def _read(
        self, t: QueryTemplate, service: str, part: FetchWindow, limit: int, window: FetchWindow, prov: QueryProvenance
    ) -> tuple[list[_Span], list[str]]:
        prov.pages = (prov.pages or 0) + 1
        try:
            doc, _ = await self.http.get_json(JAEGER_TRACES, self._params(t, service, part, limit))
        except ConnectorError as exc:
            if exc.kind == "not_found" and "no traces found" in exc.message.lower():
                return [], []  # api_v3 answers an empty search with 404 "No traces found"
            raise
        result = doc.get("result") if isinstance(doc, dict) else None
        if not isinstance(result, dict):
            raise ConnectorError("invalid_response", "Jaeger did not answer with a result object (api_v3)")
        spans = otlp_spans(result.get("resourceSpans") or [], prov)
        first: dict[str, datetime] = {}
        for sp in spans:
            if sp.trace_id not in first or sp.ts < first[sp.trace_id]:
                first[sp.trace_id] = sp.ts
        order = sorted(first, key=lambda tid: first[tid], reverse=True)[:limit]  # the most recent, as Jaeger ranks
        keep = set(order)
        by_trace: dict[str, int] = {}
        kept: list[_Span] = []
        for sp in spans:
            if sp.trace_id in keep and by_trace.get(sp.trace_id, 0) < MAX_SPANS_PER_TRACE:
                by_trace[sp.trace_id] = by_trace.get(sp.trace_id, 0) + 1
                kept.append(sp)
        return kept, order


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
