"""v0.13: collected change history reaches the unchanged investigation graph, read-only.

The real LangGraph workflow with a scripted model, over one snapshot collected from the synthetic CloudWatch fixture
(logs, metrics) and the synthetic GitHub / Argo CD fixture (change history). The changes agent scores the collected
deployments exactly as it scores uploaded change events; neither fixture is contacted during the investigation.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from opspilot_agents.prompts import read_only_note
from opspilot_mcp.file_evidence import LoadedUpload, UploadedEvidenceProvider, _query_view
from opspilot_shared.connectors.registry import ConnectorRegistry
from opspilot_shared.connectors.snapshot import SourceSelection, collect
from tests.fakes import changes as ch
from tests.fakes import cloudwatch as cw
from tests.fakes.models import _evidence_from
from tests.unit.test_connected_investigation import run

SERVICES = ["inventory-service", "checkout-service", "api-gateway", "pricing-service"]
CW_TEMPLATES = ("cw_errors", "cw_timeouts", "cw_lifecycle", "alb_target_5xx", "custom_metrics")
SOURCES = [
    SourceSelection("cloudwatch", CW_TEMPLATES),
    SourceSelection("github", ("gh_deployments", "gh_workflow_runs")),
    SourceSelection("argocd", ("argocd_history",)),
]


@pytest.fixture
def servers() -> Iterator[tuple[cw.FixtureServer, ch.FixtureServer]]:
    with cw.fixture_server() as aws, ch.fixture_server() as changes:
        yield aws, changes


async def incident(
    aws: cw.FixtureServer, changes: ch.FixtureServer, sources: list[SourceSelection] = SOURCES
) -> tuple[UploadedEvidenceProvider, uuid.UUID, dict[str, Any]]:
    a, c = cw.registry(aws.url), ch.registry(changes.url)
    reg = ConnectorRegistry({"cloudwatch": a.get("cloudwatch"), "github": c.get("github"), "argocd": c.get("argocd")})
    snap = await collect(reg, sources, SERVICES, cw.W)
    inc_id, ds_id = uuid.uuid4(), uuid.uuid4()
    inc = {
        "id": str(inc_id),
        "reference": "INC-TEST-CHANGES",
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


def release_rca(messages: list[Any]) -> dict[str, Any]:
    ev = _evidence_from(messages)
    logs = [e["id"] for e in ev if e["kind"] == "log_pattern" and "inventory-service" in e["summary"]][:2]
    metrics = [e["id"] for e in ev if e["kind"] == "metric_anomaly"][:2]
    release = [e["id"] for e in ev if e["kind"] == "deployment" and "v3.8.0" in e["summary"]]
    return {
        "summary": "inventory-service 3.8.0 likely reduced its database pool, starving checkout of inventory calls.",
        "hypotheses": [
            {
                "title": "The inventory-service 3.8.0 deployment reduced the database pool from 40 to 8",
                "category": "configuration_error",
                "description": "The release moved pool settings to SSM; requests then time out acquiring connections.",
                "confidence": 0.8,
                "supporting_evidence_ids": [*release, *logs, *metrics],
            },
            {
                "title": "A checkout-service deployment broke its inventory client",
                "category": "deployment_regression",
                "description": "A deployment of checkout-service changed how it calls inventory.",
                "confidence": 0.2,
                "supporting_evidence_ids": logs[:1],
            },
        ],
        "evidence_gaps": ["configuration history of the SSM parameter"],
        "followups": [],
        "impact_ongoing": True,
        "decision": "escalate",
        "remediation_plan": [],
        "escalation": {"required": False},
    }


async def test_collected_deployments_are_scored_cited_and_reported(
    servers: tuple[cw.FixtureServer, ch.FixtureServer],
) -> None:
    aws, changes = servers
    provider, inc_id, _ = await incident(aws, changes)
    before = (len(aws.state()["calls"]), len(changes.calls()))
    prompts: list[str] = []

    def capture(messages: list[Any]) -> dict[str, Any]:
        prompts.append("\n".join(str(m.get("content", "")) if isinstance(m, dict) else str(m) for m in messages))
        return release_rca(messages)

    state, tools = await run(provider, inc_id, capture)
    assert (len(aws.state()["calls"]), len(changes.calls())) == before  # the snapshot is the only evidence
    assert (
        state["status"] == "completed" and state["outcome"]["read_only"] and state["outcome"]["actions_executed"] == 0
    )

    ev = state["evidence"]
    deploys = {e["data"]["version"]: e for e in ev.values() if e["kind"] == "deployment"}
    assert {"v3.8.0", "v2.14.0", "b22d4f6a8c0e"} <= set(deploys)
    release = deploys["v3.8.0"]
    assert release["service"] == "inventory-service" and release["source_tool"] == "list_recent_deployments"
    assert release["data"]["metadata"]["source_ref"] == "github/gh_deployments/inventory-service:event 2"
    assert release["data"]["finished_at"].startswith("2026-11-18T14:02:20")  # when it took effect, not when requested
    assert release["data"]["previous_version"] == "v3.7.2"
    # the failing service's release ranks above an unrelated deployment 50 minutes earlier
    assert release["data"]["correlation"] > deploys["v2.14.0"]["data"]["correlation"]

    by_tool = {r.tool: r for r in tools.records}
    deployments = by_tool["list_recent_deployments"]
    assert deployments.ok and deployments.data
    coverage = deployments.data["coverage"]
    assert coverage["sources"] == "GitHub and Argo CD"
    assert coverage["services_with_change_history"] == [
        "api-gateway",
        "checkout-service",
        "inventory-service",
        "pricing-service",
    ]
    assert "configuration-change records are not collected" in (by_tool["get_config_changes"].error or "")

    prompt = prompts[-1]
    assert "Deployment history WAS collected from GitHub and Argo CD for the mapped services only" in prompt
    assert "a suspect to examine, not a proven cause" in prompt
    assert "Deployment and configuration change history, " not in prompt  # no longer listed as unavailable

    h1, h2 = state["rca"]["hypotheses"]
    assert not any("Change claim" in w for w in h1.get("evidence_warnings") or [])  # cites the deployment record
    assert any("Change claim without a change record" in w for w in h2["evidence_warnings"])
    assert any("change history was collected from GitHub and Argo CD" in w for w in h2["evidence_warnings"])

    md = state["report"]["markdown"]
    assert (
        "snapshot of AWS CloudWatch telemetry (logs, metrics) queried for the incident window, with GitHub and "
        "Argo CD change history over a look-back before it (taken" in md
    )
    assert "No action was executed through AWS CloudWatch or GitHub or Argo CD or anywhere else" in md
    coverage_md = md.split("## Evidence coverage", 1)[1].split("\n## ", 1)[0]
    assert "| Change history | collected from GitHub and Argo CD for api-gateway, checkout-service" in coverage_md
    assert "recorded changes, not proof of cause" in coverage_md
    assert "configuration-change records (only deployments" in coverage_md
    assert "deployment and configuration-change history (not part of the snapshot)" not in coverage_md
    assert "not sent (no mapping in CHANGE_SOURCES_FILE)" in coverage_md
    assert "`github/gh_deployments/inventory-service`" in md
    assert "(change history, acme-shop/inventory-service, production, look-back 24 h)" in md
    assert "not queried (no mapping)" in md
    assert "_(source: github/gh_deployments/inventory-service:event 2)_" in md
    assert "deployment record(s) collected from GitHub and Argo CD against the anomaly onset" in md
    assert "change correlation was not possible" not in md
    assert ch.GITHUB_TOKEN not in md and ch.ARGOCD_TOKEN not in md


async def test_without_a_change_source_the_v011_wording_is_unchanged(
    servers: tuple[cw.FixtureServer, ch.FixtureServer],
) -> None:
    aws, changes = servers
    provider, inc_id, inc = await incident(aws, changes, SOURCES[:1])
    note = read_only_note(inc)
    assert "Deployment and configuration change history, " in note and "WAS collected" not in note
    state, tools = await run(provider, inc_id, release_rca)
    by_tool = {r.tool: r for r in tools.records}
    assert "CloudTrail" in (by_tool["list_recent_deployments"].error or "")
    assert not any(e["kind"] == "deployment" for e in state["evidence"].values())
    assert "change correlation was not possible" in state["report"]["markdown"]
    assert "change history over a look-back" not in state["report"]["markdown"]
    assert changes.calls() == []
