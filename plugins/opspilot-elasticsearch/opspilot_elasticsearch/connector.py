"""Read-only Elasticsearch / OpenSearch log connector (an OpsPilot custom adapter, v0.15).

Endpoints used (both engines serve the same request and answer shapes; checked against elasticsearch:9.5.7 and
opensearchproject/opensearch:3.10.1 with ``make search-up``):

- ``GET /``: version and distribution (OpenSearch answers ``version.distribution: "opensearch"``), for the test;
- ``POST /<index>/_search``: a read-only query with a JSON body (the documented search API; the body is built here
  from a fixed shape, never taken from a request);
- ``POST /_security/user/_has_privileges`` (Elasticsearch only): whether the credentials could also write, so the
  connection test can warn. It is a read of the caller's own privileges.

The service is never written into query text: it goes into a ``term`` filter on the configured service field, and the
window into a ``range`` filter. A template's ``query`` is operator-approved ``query_string`` text whose only
placeholders are ``$level`` and ``$message`` (the configured field names); leading wildcards are refused.

Logs come from ``hits``; a metric template counts the matching documents per time bucket (``date_histogram`` with
``min_doc_count: 0``, so an empty bucket is a real zero).
"""

from __future__ import annotations

import math
import re
import time
from datetime import UTC, datetime
from typing import Any

from opspilot_shared.connectors.base import HttpConnector, step_for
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
from opspilot_shared.uploads.model import LogRecord, MetricRecord
from opspilot_shared.uploads.parse import infer_level, log_line_fields, map_level, normalize_service

INDEX = re.compile(r"^(?!-|_|\.\.)[a-z0-9*][a-z0-9._*\-]{0,99}(,[a-z0-9*][a-z0-9._*\-]{0,99}){0,4}$")
FIELD = re.compile(r"^[A-Za-z_@][A-Za-z0-9_.@\-]{0,99}$")
PLACEHOLDER = re.compile(r"\$[a-z_]+")
PRIVILEGES = "/_security/user/_has_privileges"
WRITE_INDEX = ("write", "index", "create", "delete", "create_index", "delete_index", "manage", "all")
WRITE_CLUSTER = ("all", "manage", "manage_security", "manage_api_key", "manage_index_templates")
# ECS fields kept as record attributes when present (besides time, message, level, service, trace and span)
ATTRIBUTES = (
    "error.type",
    "error.message",
    "http.response.status_code",
    "http.request.method",
    "url.path",
    "event.dataset",
    "host.name",
    "container.name",
    "kubernetes.pod.name",
)


def field(source: Any, name: str) -> Any:
    """``name`` from a document ``_source``: nested objects (``{"service": {"name": …}}``) or dotted keys."""
    if not isinstance(source, dict):
        return None
    if name in source:
        return source[name]
    head, _, rest = name.partition(".")
    return field(source.get(head), rest) if rest else None


def parse_time(raw: Any) -> datetime | None:
    if isinstance(raw, list) and raw:
        raw = raw[0]
    if isinstance(raw, int | float) and not isinstance(raw, bool) and math.isfinite(raw):
        try:
            return datetime.fromtimestamp(raw / 1000, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str) and 10 <= len(raw) <= 40:
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)  # Elasticsearch stores UTC
    return None


def check_template(t: QueryTemplate) -> None:
    """Rules for templates an operator adds for elasticsearch/opensearch in TELEMETRY_TEMPLATES_FILE."""
    if t.signal not in ("log", "metric"):
        raise ValueError(f"{t.id}: an Elasticsearch template returns log or metric records")
    unknown = set(PLACEHOLDER.findall(t.query)) - {"$level", "$message"}
    if unknown:
        raise ValueError(f"{t.id}: only $level and $message may be used (the service is filtered separately)")
    if re.search(r"(^|[\s(:])[*?]", t.query.strip()) and t.query.strip() not in ("*", "*:*"):
        raise ValueError(f"{t.id}: leading wildcards are not allowed")
    if t.signal == "metric" and not t.metric:
        raise ValueError(f"{t.id}: a metric template needs a metric name for its records")
    if t.expand_traces:
        raise ValueError(f"{t.id}: expand_traces is only for span templates")


class SearchConnector(HttpConnector):
    """Elasticsearch or OpenSearch, chosen by ``engine``. Logs and per-bucket document counts."""

    SIGNAL: Signal = "log"

    def __init__(
        self,
        *,
        engine: str,
        index: str,
        time_field: str = "@timestamp",
        message_field: str = "message",
        level_field: str = "log.level",
        trace_field: str = "trace.id",
        span_field: str = "span.id",
        api_key: str = "",
        **kw: Any,
    ) -> None:
        self.KIND = engine
        self.NAME = "Elasticsearch" if engine == "elasticsearch" else "OpenSearch"
        if not INDEX.match(index) or ".." in index:
            raise ConnectorError("not_configured", f"invalid index pattern {index[:60]!r} (e.g. logs-* or app-logs)")
        names = {
            "time": time_field,
            "message": message_field,
            "level": level_field,
            "trace": trace_field,
            "span": span_field,
            "service": kw.get("service_label", ""),
        }
        for what, name in names.items():
            if not FIELD.match(name):
                raise ConnectorError("not_configured", f"invalid {what} field name {name[:60]!r}")
        self.index = index
        self.fields = names
        self.search_path = f"/{index}/_search"
        headers = {"Authorization": f"ApiKey {api_key}"} if api_key else None
        super().__init__(headers=headers, header_credentials=bool(api_key), **kw)
        if api_key:
            self._auth_mode = "API key"
            self.http.add_secret(api_key)  # the header holds "ApiKey <key>"; a backend may echo the bare key

    @property
    def signals(self) -> tuple[Signal, ...]:
        return ("log", "metric")

    def allowed_paths(self) -> list[str]:
        return ["/"]

    def allowed_post_paths(self) -> list[str]:
        paths = [self.search_path]
        if self.KIND == "elasticsearch":
            paths.append(PRIVILEGES)
        return paths

    def extra_info(self) -> dict[str, Any]:
        return {"index": self.index, "fields": dict(self.fields)}

    # -- connection test ----------------------------------------------------------------------------------------
    async def test(self) -> ConnectionStatus:
        now = datetime.now(UTC)
        t0 = time.perf_counter()
        try:
            root, _ = await self.http.get_json("/")
            version = root.get("version") if isinstance(root, dict) else None
            if not isinstance(version, dict) or not isinstance(version.get("number"), str):
                raise ConnectorError("invalid_response", f"the answer to GET / is not {self.NAME}'s cluster info")
            number = version["number"][:20]
            is_opensearch = version.get("distribution") == "opensearch"
            if is_opensearch != (self.KIND == "opensearch"):
                other = "OpenSearch" if is_opensearch else "Elasticsearch"
                env = "OPENSEARCH_URL" if is_opensearch else "ELASTICSEARCH_URL"
                raise ConnectorError("not_configured", f"this is {other} {number}: configure it with {env}")
            doc, _ = await self.http.post_json(self.search_path, {"size": 0, "track_total_hits": False})
            shards = (doc.get("_shards") or {}).get("total") if isinstance(doc, dict) else None
            note = f"; no index matches {self.index!r} yet" if shards == 0 else ""
            note += await self._write_note()
        except ConnectorError as exc:
            status = {
                "auth_error": "auth_error",
                "permission_denied": "permission_denied",
                "timeout": "unavailable",
                "unavailable": "unavailable",
                "rate_limited": "rate_limited",
            }.get(exc.kind, "error")
            return ConnectionStatus(connector=self.id, status=status, message=exc.message, checked_at=now)  # type: ignore[arg-type]
        return ConnectionStatus(
            connector=self.id,
            status="ok",
            message=f"{self.NAME} answered (version {number}); index {self.index!r} is readable{note}",
            version=number,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            checked_at=now,
        )

    async def _write_note(self) -> str:
        if self.KIND != "elasticsearch":
            return ""
        body = {
            "cluster": list(WRITE_CLUSTER),
            "index": [{"names": self.index.split(","), "privileges": list(WRITE_INDEX)}],
        }
        try:
            doc, _ = await self.http.post_json(PRIVILEGES, body)
        except ConnectorError as exc:
            if exc.kind in ("unavailable", "timeout"):
                raise
            return ". Its privileges could not be read; use an API key limited to read"
        held = [k for k, v in (doc.get("cluster") or {}).items() if v is True and k in WRITE_CLUSTER]
        for name, privs in (doc.get("index") or {}).items():
            held += [f"{p} on {name}" for p, v in (privs or {}).items() if v is True and p in WRITE_INDEX]
        if not held:
            return ""
        return (
            f". These credentials can change the cluster ({len(held)} privilege(s), e.g. {held[0]}): OpsPilot only "
            "reads, but prefer an API key limited to read"
        )

    # -- reads --------------------------------------------------------------------------------------------------
    def _query(self, t: QueryTemplate, service: str, window: FetchWindow) -> dict[str, Any]:
        text = t.query.replace("$level", self.fields["level"]).replace("$message", self.fields["message"])
        return {
            "bool": {
                "filter": [
                    {"term": {self.fields["service"]: service}},
                    {
                        "range": {
                            self.fields["time"]: {
                                "gte": _iso(window.start),
                                "lte": _iso(window.end),
                                "format": "strict_date_optional_time",
                            }
                        }
                    },
                ],
                "must": [
                    {
                        "query_string": {
                            "query": text,
                            "default_field": self.fields["message"],
                            "allow_leading_wildcard": False,
                            "analyze_wildcard": False,
                        }
                    }
                ],
            }
        }

    async def services(self, window: FetchWindow) -> list[str]:
        self.check_window(window)
        body = {
            "size": 0,
            "query": {"range": {self.fields["time"]: {"gte": _iso(window.start), "lte": _iso(window.end)}}},
            "aggs": {"services": {"terms": {"field": self.fields["service"], "size": 200}}},
        }
        doc, _ = await self.http.post_json(self.search_path, body)
        buckets = (((doc or {}).get("aggregations") or {}).get("services") or {}).get("buckets") or []
        return sorted(
            {
                b["key"]
                for b in buckets
                if isinstance(b, dict) and isinstance(b.get("key"), str) and _SERVICE.match(b["key"])
            }
        )[:200]

    async def fetch(self, template: QueryTemplate, service: str, window: FetchWindow) -> FetchResult:
        self.check_window(window)
        if not _SERVICE.match(service):
            raise ConnectorError("invalid_request", "service must be a lower-case slug such as checkout-api")
        if template.connector != self.KIND or template not in self._templates:
            raise ConnectorError("invalid_request", f"unknown {self.NAME} template {template.id!r}")
        query = self._query(template, service, window)
        shown = query["bool"]["must"][0]["query_string"]["query"]
        limit = self.limits.max_log_lines
        step = step_for(window) if template.returns == "metric" else None
        prov = self.provenance(
            template,
            service,
            window,
            endpoint=f"POST {self.search_path}",
            query=f"{self.fields['service']}:{service} AND ({shown})",
            step=step,
            limit=limit if step is None else None,
        )
        t0 = time.perf_counter()
        try:
            if template.returns == "metric":
                metrics = await self._metric(template, query, window, service, prov, step or 60)
                logs: list[LogRecord] = []
            else:
                logs = await self._logs(query, limit, service, prov)
                metrics = []
        except ConnectorError as exc:
            prov.status, prov.error = "error", exc.as_dict()
            prov.duration_ms = round((time.perf_counter() - t0) * 1000, 1)
            return FetchResult(provenance=prov)
        prov.duration_ms = round((time.perf_counter() - t0) * 1000, 1)
        prov.returned = len(logs) + len(metrics)
        prov.status = "ok" if prov.returned else "empty"
        return FetchResult(provenance=prov, logs=logs, metrics=metrics)

    def _hits(self, doc: Any, prov: QueryProvenance) -> dict[str, Any]:
        if not isinstance(doc, dict) or not isinstance(doc.get("hits"), dict):
            raise ConnectorError("invalid_response", f"{self.NAME} did not answer with a search result")
        shards = doc.get("_shards") or {}
        if isinstance(shards, dict) and shards.get("failed"):
            prov.issues.append(f"{shards['failed']} of {shards.get('total')} shard(s) failed: the result is partial")
        if doc.get("timed_out"):
            prov.issues.append(f"{self.NAME} timed out: the result is partial")
        return doc

    async def _logs(self, query: dict[str, Any], limit: int, service: str, prov: QueryProvenance) -> list[LogRecord]:
        f = self.fields
        body = {
            "size": limit + 1,
            "track_total_hits": 100_000,
            "sort": [{f["time"]: {"order": "desc", "unmapped_type": "date"}}],
            "_source": {
                "includes": [f["time"], f["message"], f["level"], f["service"], f["trace"], f["span"], *ATTRIBUTES]
            },
            "query": query,
        }
        doc = self._hits((await self.http.post_json(self.search_path, body))[0], prov)
        hits = doc["hits"].get("hits")
        if not isinstance(hits, list):
            raise ConnectorError("invalid_response", f"{self.NAME} returned no hits list")
        total = (doc["hits"].get("total") or {}).get("value") if isinstance(doc["hits"].get("total"), dict) else None
        prov.truncated = len(hits) > limit
        if prov.truncated:
            more = f" of {total}{'+' if total == 100_000 else ''}" if isinstance(total, int) else ""
            prov.issues.append(f"the {limit}-line limit was reached{more}: only the most recent lines are included")
        rows: list[tuple[datetime, str, dict[str, Any]]] = []
        for hit in hits[:limit]:
            src = hit.get("_source") if isinstance(hit, dict) else None
            raw_ts = field(src, f["time"])
            ts = parse_time(raw_ts)
            message = field(src, f["message"])
            if ts is None or not isinstance(message, str | int | float) or isinstance(message, bool):
                prov.rejected += 1
                continue
            svc = normalize_service(field(src, f["service"]))
            if svc is not None and svc != service:
                prov.rejected += 1
                continue
            rows.append((ts, str(raw_ts)[:40], src))  # type: ignore[arg-type]
        rows.sort(key=lambda r: r[0])
        records: list[LogRecord] = []
        for ts, raw_ts, src in rows:
            text, secrets = self.http.redact_secrets(str(field(src, f["message"])))
            parsed = log_line_fields(text)
            prov.redactions += parsed["redactions"] + secrets
            level = map_level(field(src, f["level"])) or parsed["level"]
            attrs = dict(parsed["attributes"])
            for name in ATTRIBUTES:
                value = field(src, name)
                if isinstance(value, str | int | float) and not isinstance(value, bool) and len(attrs) < 24:
                    clean, n = self.http.redact_secrets(str(value)[:120])
                    prov.redactions += n
                    attrs[name] = clean
            trace, span = field(src, f["trace"]), field(src, f["span"])
            records.append(
                LogRecord(
                    ts=ts,
                    ts_original=raw_ts,
                    tz="UTC",
                    service=service,
                    service_source="record" if field(src, f["service"]) is not None else "query",
                    source=f"{prov.id}:entry {len(records) + 1}",
                    level=level or infer_level(parsed["message"]),  # type: ignore[arg-type]
                    level_inferred=level is None,
                    message=parsed["message"],
                    trace_id=str(trace)[:64] if isinstance(trace, str) and trace else parsed["trace_id"],
                    span_id=str(span)[:32] if isinstance(span, str) and span else parsed["span_id"],
                    attributes=attrs,
                )
            )
        return records

    async def _metric(
        self,
        t: QueryTemplate,
        query: dict[str, Any],
        window: FetchWindow,
        service: str,
        prov: QueryProvenance,
        step: int,
    ) -> list[MetricRecord]:
        body = {
            "size": 0,
            "track_total_hits": False,
            "query": query,
            "aggs": {
                "t": {
                    "date_histogram": {
                        "field": self.fields["time"],
                        "fixed_interval": f"{step}s",
                        "min_doc_count": 0,
                        "extended_bounds": {"min": _ms(window.start), "max": _ms(window.end)},
                    }
                }
            },
        }
        doc = self._hits((await self.http.post_json(self.search_path, body))[0], prov)
        buckets = ((doc.get("aggregations") or {}).get("t") or {}).get("buckets")
        if not isinstance(buckets, list):
            raise ConnectorError("invalid_response", f"{self.NAME} returned no date_histogram buckets")
        records: list[MetricRecord] = []
        for b in buckets[:5000]:
            ts = parse_time(b.get("key")) if isinstance(b, dict) else None
            count = b.get("doc_count") if isinstance(b, dict) else None
            if ts is None or not isinstance(count, int) or isinstance(count, bool):
                prov.rejected += 1
                continue
            records.append(
                MetricRecord(
                    ts=ts,
                    ts_original=str(b.get("key_as_string") or b.get("key"))[:40],
                    tz="UTC",
                    service=service,
                    service_source="query",
                    source=f"{prov.id}:point {len(records) + 1}",
                    metric=t.metric or "log_count",
                    metric_original=t.metric or "log_count",
                    value=float(count),
                    unit=t.unit or "count",
                )
            )
        prov.series = 1 if records else 0
        if records and not any(r.value for r in records):
            return []  # no matching document in the whole window: empty, not a flat line of zeros
        return records


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)
