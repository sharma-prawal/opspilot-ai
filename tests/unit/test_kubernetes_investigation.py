"""v0.21: Kubernetes rollouts and state reach the unchanged investigation graph, read-only.

The real LangGraph workflow with a scripted model, over one snapshot collected from the synthetic CloudWatch fixture
(logs, metrics) and the synthetic Kubernetes fixture (rollout history, Warning events, container restarts). Rollouts
are scored like any deployment record; Warning events and restarts are log records. Neither fixture is contacted
during the investigation.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from opspilot_agents.claims import change_history_sources
from opspilot_agents.prompts import KUBERNETES_NOTE, read_only_note
from opspilot_mcp.file_evidence import LoadedUpload, UploadedEvidenceProvider, _query_view
from opspilot_shared.connectors.registry import ConnectorRegistry
from opspilot_shared.connectors.snapshot import SourceSelection, collect
from tests.fakes import cloudwatch as cw
from tests.fakes.changes import STORY
from tests.fakes.kubernetes import K8S_TOKEN, K8sServer, k8s_registry, k8s_server
from tests.fakes.models import _evidence_from
from tests.unit.test_connected_investigation import run

SERVICES = ["inventory-service", "checkout-service", "api-gateway", "pricing-service"]
CW_TEMPLATES = ("cw_errors", "cw_timeouts", "cw_lifecycle", "alb_target_5xx", "custom_metrics")
K8S_TEMPLATES = ("k8s_rollouts", "k8s_warnings", "k8s_pod_restarts")
SOURCES = [SourceSelection("cloudwatch", CW_TEMPLATES), SourceSelection("kubernetes", K8S_TEMPLATES)]


@pytest.fixture
def servers() -> Iterator[tuple[cw.FixtureServer, K8sServer]]:
    with cw.fixture_server() as aws, k8s_server() as k8s:
        yield aws, k8s


async def incident(
    aws: cw.FixtureServer, k8s: K8sServer, sources: list[SourceSelection] = SOURCES
) -> tuple[UploadedEvidenceProvider, uuid.UUID, dict[str, Any]]:
    reg = ConnectorRegistry(
        {
            "cloudwatch": cw.registry(aws.url).get("cloudwatch"),
            "kubernetes": k8s_registry(k8s.url, STORY).get("kubernetes"),
        }
    )
    snap = await collect(reg, sources, SERVICES, cw.W)
    inc_id, ds_id = uuid.uuid4(), uuid.uuid4()
    inc = {
        "id": str(inc_id),
        "reference": "INC-TEST-K8S",
        "title": "Checkout failing: inventory timeouts",
        "description": "api-gateway 5xx alarm at 14:12 UTC (synthetic fixtures).",
        "severity": "SEV2",
        "status": "open",
        "service": "inventory-service",
        "environment_id": str(ds_id),
        "detected_at": datetime(2026, 11, 18, 14, 12, tzinfo=UTC).isoformat(),
        "evidence_source": "connector",
        "affected_services": SERVICES,
        "telemetry_queries": [_query_view(q.model_dump(mode="json")) for q in snap.queries],
        "snapshot_at": datetime(2026, 11, 23, 12, tzinfo=UTC).isoformat(),
    }
    provider = UploadedEvidenceProvider(None)  # type: ignore[arg-type]  # cache pre-filled: no DB access
    loaded = LoadedUpload(ds_id, inc, snap.dataset, "connector", tuple(s.connector for s in sources))
    provider._cache[str(ds_id)] = loaded
    provider._cache[f"incident:{inc_id}"] = loaded
    return provider, inc_id, inc


def rollout_rca(messages: list[Any]) -> dict[str, Any]:
    ev = _evidence_from(messages)
    logs = [e["id"] for e in ev if e["kind"] == "log_pattern" and "inventory-service" in e["summary"]][:3]
    metrics = [e["id"] for e in ev if e["kind"] == "metric_anomaly"][:2]
    rollout = [e["id"] for e in ev if e["kind"] == "deployment" and "revision 8" in e["summary"]]
    return {
        "summary": "The inventory-service 3.8.0 rollout likely reduced its database pool; its pods then failed probes.",
        "hypotheses": [
            {
                "title": "The inventory-service 3.8.0 rollout reduced the database pool from 40 to 8",
                "category": "configuration_error",
                "description": "Requests time out acquiring connections; readiness probes fail with 503.",
                "confidence": 0.8,
                "supporting_evidence_ids": [*rollout, *logs, *metrics],
            }
        ],
        "evidence_gaps": ["configuration history of the SSM parameter"],
        "followups": [],
        "impact_ongoing": True,
        "decision": "escalate",
        "remediation_plan": [],
        "escalation": {"required": False},
    }


async def test_rollouts_and_cluster_state_are_scored_cited_and_reported(
    servers: tuple[cw.FixtureServer, K8sServer],
) -> None:
    aws, k8s = servers
    provider, inc_id, inc = await incident(aws, k8s)
    before = (len(aws.state()["calls"]), len(k8s.calls()))
    prompts: list[str] = []

    def capture(messages: list[Any]) -> dict[str, Any]:
        prompts.append("\n".join(str(m.get("content", "")) if isinstance(m, dict) else str(m) for m in messages))
        return rollout_rca(messages)

    state, tools = await run(provider, inc_id, capture)
    assert (len(aws.state()["calls"]), len(k8s.calls())) == before  # the snapshot is the only evidence
    assert state["status"] == "completed" and state["outcome"]["actions_executed"] == 0

    ev = state["evidence"]
    rollouts = [e for e in ev.values() if e["kind"] == "deployment" and e["service"] == "inventory-service"]
    new = next(e for e in rollouts if e["data"]["version"] == "3.8.0")
    assert new["source_tool"] == "list_recent_deployments"
    assert new["data"]["metadata"]["source_ref"].startswith("kubernetes/k8s_rollouts/inventory-service:event ")
    assert new["data"]["previous_version"] == "3.7.2"

    by_tool = {r.tool: r for r in tools.records}
    coverage = by_tool["list_recent_deployments"].data["coverage"]
    assert coverage["sources"] == "Kubernetes"
    assert change_history_sources(state) == ["Kubernetes"]

    prompt = prompts[-1]
    assert "Deployment history WAS collected from Kubernetes for the mapped services only" in prompt
    assert KUBERNETES_NOTE in prompt and KUBERNETES_NOTE in read_only_note(inc)

    md = state["report"]["markdown"]
    coverage_md = md.split("## Evidence coverage", 1)[1].split("\n## ", 1)[0]
    assert "| Change history | collected from Kubernetes for checkout-service, inventory-service, pricing-service" in (
        coverage_md
    )
    assert "change history of api-gateway is **unknown**" in coverage_md
    assert K8S_TOKEN not in md


async def test_state_without_rollouts_is_telemetry_not_change_history(
    servers: tuple[cw.FixtureServer, K8sServer],
) -> None:
    aws, k8s = servers
    sources = [SourceSelection("cloudwatch", CW_TEMPLATES), SourceSelection("kubernetes", ("k8s_warnings",))]
    _, _, inc = await incident(aws, k8s, sources)
    note = read_only_note(inc)
    assert KUBERNETES_NOTE in note and "WAS collected" not in note
    assert change_history_sources({"incident": inc}) == []
