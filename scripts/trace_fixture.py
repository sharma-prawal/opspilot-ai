"""Synthetic Grafana Tempo and Jaeger trace fixture (v0.14): documented wire formats, the local telemetry story.

One loopback HTTP server answers the read-only endpoints the OpsPilot trace connectors call, in the shapes the real
backends return (checked against grafana/tempo:2.10.10 and jaegertracing/jaeger:2.23.0 with ``make telemetry-up``):

- Tempo: ``/ready``, ``/api/status/buildinfo``, ``/api/search/tags``,
  ``/api/v2/search/tag/resource.service.name/values`` and ``/api/search`` (TraceQL of the forms
  ``{ resource.service.name = "<svc>" [&& status = error] [&& duration >= <N>ms] }``; ``traces[].traceID`` hex with
  leading zeros dropped, as Tempo does), and ``/api/v2/traces/<id>`` (OTLP JSON with base64 IDs and enum names).
- Jaeger api_v3: ``/api/v3/services`` and ``/api/v3/traces`` (``query.serviceName``, ``query.startTimeMin``/``Max``,
  ``query.searchDepth``, ``query.attributes={"error":"true"}``, ``query.durationMin``; whole traces as OTLP JSON with
  hex IDs and numeric enums; no match is 404 ``{"error": {"httpCode": 404, "message": "No traces found"}}``).

The traces are the ones ``scripts/generate_telemetry.py`` sends to the real containers: the incident of 2026-11-12
08:00-10:00Z (payment-service 2.14.0 at 09:12:20Z, failing payments from 09:14Z, an unrelated search-api restart at
08:31Z). A request may carry no credentials, or ``Authorization: Bearer tempo-fixture-readonly`` /
``jaeger-fixture-readonly`` (any other is 401). Anything but GET is refused with 405 and recorded, so tests can prove
the connectors only read.

Usage::

    uv run python scripts/trace_fixture.py --port 8139          # ``make trace-fixture``

Then, for the API process only: ``TEMPO_URL=http://127.0.0.1:8139 JAEGER_URL=http://127.0.0.1:8139``.
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import re
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

_GEN = Path(__file__).resolve().parent / "generate_telemetry.py"
_spec = importlib.util.spec_from_file_location("opspilot_generate_telemetry", _GEN)
assert _spec and _spec.loader
gen = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("opspilot_generate_telemetry", gen)
_spec.loader.exec_module(gen)

TOKENS = {"tempo-fixture-readonly", "jaeger-fixture-readonly"}
TRACEQL = re.compile(
    r'^\{ resource\.service\.name = "(?P<svc>[a-z][a-z0-9-]{1,62})"'
    r"(?P<err> && status = error)?(?: && duration >= (?P<ms>\d+)ms)? \}$"
)
_KIND_NAMES = {1: "SPAN_KIND_INTERNAL", 2: "SPAN_KIND_SERVER", 3: "SPAN_KIND_CLIENT"}
_STATUS_NAMES = {0: "STATUS_CODE_UNSET", 1: "STATUS_CODE_OK", 2: "STATUS_CODE_ERROR"}


def _load() -> dict[str, list[dict[str, Any]]]:
    """trace ID -> spans, each with its service, version and start/end in nanoseconds."""
    out: dict[str, list[dict[str, Any]]] = {}
    for tr in gen.traces(gen.loki_streams()):
        for svc, start, span in tr.spans:
            out.setdefault(tr.trace_id, []).append(
                {
                    "service": svc,
                    "version": gen._version(svc, start),
                    "span": span,
                    "start": int(span["startTimeUnixNano"]),
                    "end": int(span["endTimeUnixNano"]),
                }
            )
    return out


TRACES = _load()


class _State:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.lock = threading.Lock()


STATE = _State()


def _b64(hex_id: str) -> str:
    return base64.b64encode(bytes.fromhex(hex_id)).decode()


def _otlp(spans: list[dict[str, Any]], *, tempo: bool) -> dict[str, Any]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for s in spans:
        span = dict(s["span"])
        if tempo:  # Tempo serves protobuf-JSON: base64 IDs and enum names
            span["traceId"] = _b64(span["traceId"])
            span["spanId"] = _b64(span["spanId"])
            if span.get("parentSpanId"):
                span["parentSpanId"] = _b64(span["parentSpanId"])
            span["kind"] = _KIND_NAMES.get(int(span["kind"]), "SPAN_KIND_UNSPECIFIED")
            status = dict(span["status"])
            code = int(status.get("code", 0))
            if code:
                status["code"] = _STATUS_NAMES[code]
            else:
                status.pop("code", None)
            span["status"] = status
        groups.setdefault((s["service"], s["version"]), []).append(span)
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": svc}},
                        {"key": "service.version", "value": {"stringValue": version}},
                        {"key": "deployment.environment.name", "value": {"stringValue": "demo"}},
                    ]
                },
                "scopeSpans": [{"scope": {"name": "opspilot-synthetic"}, "spans": group}],
            }
            for (svc, version), group in sorted(groups.items())
        ]
    }


def _matching(svc: str, start_ns: int, end_ns: int, error: bool, min_ms: float | None) -> list[str]:
    """Trace IDs with a span of ``svc`` that starts in the window and matches, most recent first."""
    hits: list[tuple[int, str]] = []
    for tid, spans in TRACES.items():
        best = None
        for s in spans:
            if s["service"] != svc or not (start_ns <= s["start"] <= end_ns):
                continue
            if error and s["span"]["status"].get("code") != 2:
                continue
            if min_ms is not None and (s["end"] - s["start"]) / 1e6 < min_ms:
                continue
            best = max(best or 0, s["start"])
        if best is not None:
            hits.append((best, tid))
    return [tid for _, tid in sorted(hits, reverse=True)]


def _ns(raw: str, scale: int = 1_000_000_000) -> int | None:
    try:
        return int(float(raw) * scale)
    except ValueError:
        return None


def _rfc3339_ns(raw: str) -> int | None:
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(dt.timestamp() * 1_000_000_000)


def _duration_ms(raw: str) -> float | None:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|us)", raw)
    if not m:
        return None
    return float(m.group(1)) * {"ms": 1, "s": 1000, "us": 0.001}[m.group(2)]


class Handler(BaseHTTPRequestHandler):
    server_version = "trace-fixture/0.14"

    def log_message(self, *args: Any) -> None:  # quiet
        return

    def _send(self, status: int, body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _record(self, method: str) -> tuple[str, dict[str, str]]:
        parts = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        if not parts.path.startswith("/_fixture"):
            with STATE.lock:
                STATE.calls.append({"method": method, "path": parts.path, "query": q})
        return parts.path, q

    def _refuse(self) -> None:
        self._record(self.command)
        self._send(405, {"error": "method not allowed: this fixture is read-only"})

    do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

    def do_GET(self) -> None:
        path, q = self._record("GET")
        if path == "/_fixture/state":
            with STATE.lock:
                self._send(200, {"calls": list(STATE.calls)})
            return
        auth = self.headers.get("Authorization")
        if auth is not None and auth.removeprefix("Bearer ") not in TOKENS:
            self._send(401, {"error": "unauthorized"} if path.startswith("/api/v3") else "invalid token")
            return
        if path == "/ready":
            self._send(200, "ready")
        elif path == "/api/status/buildinfo":
            self._send(200, {"version": "v2.10.10", "revision": "fixture", "branch": "HEAD", "goVersion": "go1.25"})
        elif path == "/api/search/tags":
            self._send(200, {"tagNames": ["service.name", "http.route", "db.system"]})
        elif path == "/api/v2/search/tag/resource.service.name/values":
            svcs = sorted({s["service"] for spans in TRACES.values() for s in spans})
            self._send(200, {"tagValues": [{"type": "string", "value": s} for s in svcs], "metrics": {}})
        elif path == "/api/search":
            self._tempo_search(q)
        elif path.startswith("/api/v2/traces/"):
            tid = path.rsplit("/", 1)[1].lower().rjust(32, "0")
            spans = TRACES.get(tid)
            if spans is None:
                self._send(404, "trace not found")
            else:
                self._send(200, {"trace": _otlp(spans, tempo=True)})
        elif path == "/api/v3/services":
            self._send(200, {"services": sorted({s["service"] for spans in TRACES.values() for s in spans})})
        elif path == "/api/v3/traces":
            self._jaeger_search(q)
        else:
            self._send(404, {"error": {"httpCode": 404, "message": f"404 page not found: {path}"}})

    def _tempo_search(self, q: dict[str, str]) -> None:
        m = TRACEQL.match(q.get("q", ""))
        start, end = _ns(q.get("start", "")), _ns(q.get("end", ""))
        if not m or start is None or end is None:
            self._send(400, "invalid TraceQL query or time range")
            return
        limit = int(q.get("limit") or 20)
        ids = _matching(m["svc"], start, end, bool(m["err"]), float(m["ms"]) if m["ms"] else None)[:limit]
        traces = []
        for tid in ids:
            spans = TRACES[tid]
            root = min(spans, key=lambda s: s["start"])
            traces.append(
                {
                    "traceID": tid.lstrip("0") or "0",  # Tempo drops leading zeros here
                    "rootServiceName": root["service"],
                    "rootTraceName": root["span"]["name"],
                    "startTimeUnixNano": str(root["start"]),
                    "durationMs": round((max(s["end"] for s in spans) - root["start"]) / 1e6),
                }
            )
        self._send(200, {"traces": traces, "metrics": {"inspectedTraces": len(TRACES)}})

    def _jaeger_search(self, q: dict[str, str]) -> None:
        svc = q.get("query.serviceName", "")
        start, end = _rfc3339_ns(q.get("query.startTimeMin", "")), _rfc3339_ns(q.get("query.startTimeMax", ""))
        if not svc or start is None or end is None:
            self._send(
                400,
                {"error": {"httpCode": 400, "message": "query.startTimeMin and query.startTimeMax are required"}},
            )
            return
        error = False
        if q.get("query.attributes"):
            try:
                attrs = json.loads(q["query.attributes"])
            except json.JSONDecodeError:
                self._send(400, {"error": {"httpCode": 400, "message": "malformed query.attributes"}})
                return
            if attrs != {"error": "true"}:
                self._send(404, {"error": {"httpCode": 404, "message": "No traces found"}})
                return
            error = True
        min_ms = _duration_ms(q["query.durationMin"]) if q.get("query.durationMin") else None
        depth = int(q.get("query.searchDepth") or 20)
        ids = _matching(svc, start, end, error, min_ms)[:depth]
        if not ids:
            self._send(404, {"error": {"httpCode": 404, "message": "No traces found"}})
            return
        self._send(200, {"result": _otlp([s for tid in ids for s in TRACES[tid]], tempo=False)})


def serve(port: int) -> ThreadingHTTPServer:
    STATE.__init__()  # type: ignore[misc]  # a fresh call log per server (tests start one per case)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    return httpd


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--port", type=int, default=8139)
    args = ap.parse_args()
    httpd = serve(args.port)
    print(f"synthetic Tempo / Jaeger trace fixture on http://127.0.0.1:{args.port} ({len(TRACES)} traces, 2026-11-12)")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
