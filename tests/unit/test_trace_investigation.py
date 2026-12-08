"""v0.14: traces read from Grafana Tempo or Jaeger reach the unchanged investigation graph, read-only.

The real LangGraph workflow with a scripted model, over snapshots collected from the fake Loki/Prometheus APIs and
the synthetic trace fixture (the same 2026-11-12 incident). Spans become evidence through the existing span tools:
failing spans appear in log searches, parent/child spans across services become observed dependencies. Neither
backend is contacted during the investigation.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from opspilot_agents.prompts import connected_note
from opspilot_mcp.file_evidence import LoadedUpload, UploadedEvidenceProvider, _query_view
from opspilot_shared.connectors.contract import FetchWindow
from opspilot_shared.connectors.snapshot import SourceSelection, collect
from tests.fakes import traces as tf
from tests.fakes.models import _evidence_from
from tests.fakes.telemetry import FakeTelemetry, window_dt
from tests.unit.test_connected_investigation import run

SERVICES = ["checkout-api", "payment-service"]
GRAFANA = [
    SourceSelection("loki", ("errors_warnings", "lifecycle")),
    SourceSelection("prometheus", ("http_5xx_ratio", "p95_latency_ms", "db_pool_in_use", "db_pool_max")),
    SourceSelection("tempo", ("error_spans", "slow_spans")),
]
JAEGER = [SourceSelection("jaeger", ("error_spans", "slow_spans"))]
W = FetchWindow(start=window_dt()[0], end=window_dt()[1])  # the fake Loki/Prometheus incident window


@pytest.fixture
def srv() -> Iterator[tf.FixtureServer]:
    with tf.fixture_server() as s:
        yield s


async def incident(
    srv: tf.FixtureServer, fake: FakeTelemetry, sources: list[SourceSelection]
) -> tuple[UploadedEvidenceProvider, uuid.UUID, dict[str, Any]]:
    reg = fake.registry(tempo_url=srv.url, jaeger_url=srv.url)
    # the API passes the operator's incident time with the window (v0.14: trace sampling is anchored at it)
    snap = await collect(
        reg, sources, SERVICES, W.model_copy(update={"incident_time": datetime(2026, 11, 12, 9, 16, tzinfo=UTC)})
    )
    inc_id, ds_id = uuid.uuid4(), uuid.uuid4()
    inc = {
        "id": str(inc_id),
        "reference": "INC-TEST-TRACES",
        "title": "Checkout payments failing",
        "description": "Checkout error-rate alert fired (synthetic telemetry and traces).",
        "severity": "SEV2",
        "status": "open",
        "service": "checkout-api",
        "environment_id": str(ds_id),
        "detected_at": datetime(2026, 11, 12, 9, 16, tzinfo=UTC).isoformat(),
        "evidence_source": "connector",
        "affected_services": SERVICES,
        "telemetry_queries": [_query_view(q.model_dump(mode="json")) for q in snap.queries],
        "snapshot_at": datetime(2026, 11, 18, 12, tzinfo=UTC).isoformat(),
    }
    provider = UploadedEvidenceProvider(None)  # type: ignore[arg-type]  # cache pre-filled: no DB access
    loaded = LoadedUpload(ds_id, inc, snap.dataset, "connector", tuple(s.connector for s in sources))
    provider._cache[str(ds_id)] = loaded
    provider._cache[f"incident:{inc_id}"] = loaded
    return provider, inc_id, inc


def trace_rca(messages: list[Any]) -> dict[str, Any]:
    ev = _evidence_from(messages)
    pay = [e["id"] for e in ev if e["kind"] == "log_pattern" and "payment-service" in e["summary"]][:3]
    deps = [e["id"] for e in ev if e["kind"] == "dependency"][:1]
    metrics = [e["id"] for e in ev if e["kind"] == "metric_anomaly"][:2]
    return {
        "summary": "payment-service waits for payments-db connections; checkout's calls to it time out.",
        "hypotheses": [
            {
                "title": "payment-service database pool exhausted",
                "category": "resource_exhaustion",
                "description": "Failing traces end in a 2 s wait for a payments-db connection inside payment-service.",
                "confidence": 0.75,
                "supporting_evidence_ids": [*pay, *deps, *metrics],
            }
        ],
        "evidence_gaps": ["deployment history for payment-service"],
        "followups": [],
        "impact_ongoing": True,
        "decision": "escalate",
        "remediation_plan": [],
        "escalation": {"required": False},
    }


async def test_tempo_traces_with_loki_and_prometheus_are_cited_and_reported(srv: tf.FixtureServer) -> None:
    fake = FakeTelemetry()
    provider, inc_id, _inc = await incident(srv, fake, GRAFANA)
    before = (len(fake.requests), len(srv.calls()))
    prompts: list[str] = []

    def capture(messages: list[Any]) -> dict[str, Any]:
        prompts.append("\n".join(str(m.get("content", "")) if isinstance(m, dict) else str(m) for m in messages))
        return trace_rca(messages)

    state, tools = await run(provider, inc_id, capture)
    assert (len(fake.requests), len(srv.calls())) == before  # the frozen snapshot is the only evidence
    assert state["status"] == "completed"
    assert state["outcome"]["read_only"] and state["outcome"]["actions_executed"] == 0

    by_tool: dict[str, list[Any]] = {}
    for r in tools.records:
        by_tool.setdefault(r.tool, []).append(r)
    span_entries = [
        e
        for r in by_tool["search_logs"]
        if r.ok
        for e in (r.data or {}).get("entries", [])
        if (e.get("attributes") or {}).get("derived_from") == "trace span"
    ]
    assert span_entries and all(e["attributes"]["source_ref"].startswith("tempo/") for e in span_entries)
    assert any("pool exhausted" in e["message"] for e in span_entries)
    deps = [r for r in by_tool["get_service_dependencies"] if r.ok]
    downstream = {(d["service"], d["depends_on"]) for r in deps for d in (r.data or {}).get("downstream", [])}
    assert ("checkout-api", "payment-service") in downstream  # observed from parent/child spans across services

    prompt = prompts[-1]
    assert "(Loki and Prometheus and Grafana Tempo: logs, metrics, trace spans)" in prompt
    assert "Trace spans were read from Grafana Tempo" in prompt and "parent_missing" in prompt
    assert "a sample of the matching requests, not all of them" in prompt

    md = state["report"]["markdown"]
    assert "snapshot of Loki and Prometheus and Grafana Tempo telemetry (logs, metrics, trace spans)" in md
    assert "No action was executed through Grafana Tempo or anywhere else" in md
    coverage = md.split("## Evidence coverage", 1)[1].split("\n## ", 1)[0]
    assert "| Traces | read from Grafana Tempo for checkout-api, payment-service: " in coverage
    assert "a bounded sample of the matching requests; the traces read start 2026-11-12 09:" in coverage
    assert "half of each query's trace limit was read up to the incident time" in coverage
    assert "; the trace or span limit was reached" in coverage
    assert "`tempo/error_spans/payment-service`" in md
    assert (
        "Grafana Tempo (traces, 20 of 20 matching trace(s) read, ≤ 20 traces and 500 spans per query, traces starting "
        "2026-11-12 09:"
    ) in md
    assert "read up to the incident time)" in md
    timeline = md.split("## Timeline", 1)[1].split("\n## ", 1)[0]
    # v0.14: an error seen only in sampled trace spans is never called the first error
    assert "earliest error in the sampled traces on payment-service (a bounded trace sample" in timeline
    assert "first error on payment-service: trace span" not in timeline
    assert "slow ≥ 1000 ms" in md
    assert 'resource.service.name = "payment-service" && status = error' in md
    assert "Open the cited traces in Grafana Tempo" in md
    assert "Inspect traces for the failing requests in your tracing backend" not in md
    assert "_(source: tempo/" in md


async def test_a_jaeger_only_snapshot_names_what_it_holds_and_what_it_lacks(srv: tf.FixtureServer) -> None:
    fake = FakeTelemetry()
    provider, inc_id, inc = await incident(srv, fake, JAEGER)
    note = connected_note(inc)
    assert "(Jaeger: trace spans)" in note and "logs, metrics, live service health" in note
    state, tools = await run(provider, inc_id, trace_rca)
    assert fake.requests == [] and state["status"] == "completed"
    by_tool = {r.tool: r for r in tools.records}
    assert "Jaeger distributed traces" in (by_tool["list_recent_deployments"].error or "")
    md = state["report"]["markdown"]
    assert "snapshot of Jaeger telemetry (trace spans)" in md
    assert "Add a metric source (for example Prometheus" in md
    assert "Check that Loki holds" not in md
    assert "Open the cited traces in Jaeger" in md
    assert "query.serviceName=payment-service" in md


async def test_without_a_trace_source_the_v06_wording_is_unchanged(srv: tf.FixtureServer) -> None:
    fake = FakeTelemetry()
    provider, inc_id, _inc = await incident(srv, fake, GRAFANA[:2])
    state, _ = await run(provider, inc_id, trace_rca)
    md = state["report"]["markdown"]
    assert "snapshot of Loki logs and Prometheus metrics" in md
    assert "Inspect traces for the failing requests in your tracing backend; dependencies were not observed." in md
    assert "| Traces |" not in md and srv.calls() == []
