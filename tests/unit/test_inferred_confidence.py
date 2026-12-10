"""v0.19 (D199): read-only RCAs cap the confidence of a cause that was never observed directly.

Found by the v0.18 connected benchmark: with payment-service's telemetry missing from the snapshot, the model blamed it
from checkout-api's errors alone, with confidence 0.95, in both runs (`CON-LOKI-PROM-NO-CULPRIT`).
"""

from __future__ import annotations

from typing import Any

import pytest

from opspilot_agents.claims import INFERRED_CONFIDENCE_CAP, cap_inferred_confidence, cause_part, named_services


def _ev(eid: str, service: str, kind: str = "log_pattern", summary: str = "") -> dict[str, Any]:
    return {"id": eid, "kind": kind, "service": service, "summary": summary or f"{service} {kind}", "data": {}}


def _state(source: str | None = "connector", *evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "incident": {"evidence_source": source, "service": "checkout-api"},
        "evidence": {e["id"]: e for e in evidence},
    }


CALLER_ONLY = (
    _ev("e1", "checkout-api", summary="checkout-api ERROR upstream payment-service returned 504 (12x)"),
    _ev("e2", "checkout-api", kind="metric_anomaly"),
    _ev("e3", "search-api"),
)


def _hyp(title: str, confidence: float, description: str = "", ids: tuple[str, ...] = ("e1",)) -> dict[str, Any]:
    return {
        "title": title,
        "description": description,
        "confidence": confidence,
        "rank": 1,
        "supporting_evidence_ids": list(ids),
    }


def test_cause_seen_only_through_callers_is_capped_and_explained() -> None:
    h = _hyp(
        "External payment-service degraded",
        0.95,
        description="checkout-api errors name payment-service as the upstream that returned 504s",
    )
    cap_inferred_confidence([h], _state("connector", *CALLER_ONLY))
    assert h["confidence"] == INFERRED_CONFIDENCE_CAP == 0.6
    assert h["model_confidence"] == 0.95 and h["confidence_capped"] == "inferred"
    [warning] = h["evidence_warnings"]
    assert "95% to 60%" in warning and "payment-service itself" in warning


def test_cause_with_its_own_telemetry_is_not_capped() -> None:
    state = _state("connector", *CALLER_ONLY, _ev("e4", "payment-service", summary="pool exhausted: 10 of 10"))
    h = _hyp("payment-service deployment reduced db_pool_max from 50 to 10", 0.95)
    cap_inferred_confidence([h], state)
    assert h["confidence"] == 0.95 and "model_confidence" not in h and "evidence_warnings" not in h


def test_title_naming_an_observed_service_is_not_capped() -> None:
    """A datastore named together with the observed client service (Datadog: inventory-db and inventory-service)."""
    state = _state("connector", _ev("e1", "inventory-service", summary="inventory-db lock wait timeout"))
    h = _hyp("inventory-db lock contention caused timeouts in inventory-service", 0.95)
    cap_inferred_confidence([h], state)
    assert h["confidence"] == 0.95


def test_victims_named_only_in_the_description_do_not_count() -> None:
    h = _hyp("External payment-service degraded", 0.9, description="checkout-api and search-api saw errors")
    cap_inferred_confidence([h], _state("upload", *CALLER_ONLY))
    assert h["confidence"] == INFERRED_CONFIDENCE_CAP


@pytest.mark.parametrize(
    "title",
    [
        "payment-service is degraded or unavailable, causing checkout-api timeouts",  # v0.19 run, verbatim
        "checkout-api timeouts caused by payment-service degradation",
        "payment-service and checkout-api timeouts",  # the alerting service is a victim when another is named
    ],
)
def test_effects_and_the_alerting_service_do_not_hide_an_unobserved_cause(title: str) -> None:
    h = _hyp(title, 0.95)
    cap_inferred_confidence([h], _state("connector", *CALLER_ONLY))
    assert h["confidence"] == INFERRED_CONFIDENCE_CAP


def test_cause_part_drops_the_effect_clause() -> None:
    assert cause_part("payment-service degraded causing timeouts from checkout-api") == "payment-service degraded "
    assert cause_part("checkout-api timeouts caused by payment-service") == " payment-service"
    assert (
        cause_part("Lock contention after inventory-service 3.8.0") == "Lock contention after inventory-service 3.8.0"
    )


def test_a_datastore_seen_through_its_clients_is_not_capped() -> None:
    """Jaeger/Tempo v0.19 runs: the pool of payments-db is observed in payment-service's own spans and logs."""
    state = _state("connector", *CALLER_ONLY, _ev("e4", "payment-service", summary="pool exhausted: 10 of 10"))
    h = _hyp("Database connection pool exhaustion on payments-db caused timeouts in payment-service", 0.85)
    state["evidence"]["e1"]["summary"] += " payments-db"
    cap_inferred_confidence([h], state)
    assert h["confidence"] == 0.85


@pytest.mark.parametrize("source", [None, "simulator"])
def test_simulator_incidents_are_untouched(source: str | None) -> None:
    h = _hyp("External payment-service degraded", 0.95)
    cap_inferred_confidence([h], _state(source, *CALLER_ONLY))
    assert h["confidence"] == 0.95 and "evidence_warnings" not in h


def test_no_named_service_or_low_confidence_is_left_alone() -> None:
    vague = _hyp("Database connection saturation under load", 0.9)
    low = _hyp("External payment-service degraded", 0.55)
    cap_inferred_confidence([vague, low], _state("connector", *CALLER_ONLY))
    assert vague["confidence"] == 0.9 and low["confidence"] == 0.55
    assert "model_confidence" not in vague and "model_confidence" not in low


def test_capped_hypotheses_are_re_ranked_stably() -> None:
    state = _state("connector", *CALLER_ONLY, _ev("e4", "search-api", kind="metric_anomaly"))
    inferred = _hyp("External payment-service degraded", 0.95)
    observed = _hyp("search-api deployment regression", 0.7, ids=("e3",))
    tie = _hyp("checkout-api retry storm", 0.6)
    hyps = [inferred, observed, tie]
    cap_inferred_confidence(hyps, state)
    assert [h["title"] for h in hyps] == [
        "search-api deployment regression",
        "External payment-service degraded",
        "checkout-api retry storm",
    ]
    assert [h["rank"] for h in hyps] == [1, 2, 3]


def test_named_services_needs_a_known_or_service_like_name_in_the_evidence() -> None:
    state = _state("connector", *CALLER_ONLY)
    assert named_services("External payment-service degraded", state) == ["payment-service"]
    assert named_services("checkout-api saw long-running, high-load requests", state) == ["checkout-api"]
    assert named_services("ledger-service outage", state) == []  # not in the evidence at all


# ------------------------------------------------------------- through the real graph, over a Datadog snapshot
def _inferred_rca(messages: list[Any]) -> dict[str, Any]:
    from tests.fakes.models import _evidence_from

    ev = _evidence_from(messages)
    logs = [e["id"] for e in ev if e["kind"] == "log_pattern" and "inventory-service" in e["summary"]][:2]
    logs = logs or [e["id"] for e in ev if e["kind"] == "log_pattern"][:2]
    metrics = [e["id"] for e in ev if e["kind"] == "metric_anomaly"][:1]
    return {
        "summary": "orders-api times out against inventory-service.",
        "hypotheses": [
            {
                "title": "Lock contention on stock_levels after inventory-service 3.8.0",
                "category": "dependency_degradation",
                "description": "orders-api answers 504 after inventory-service timeouts.",
                "confidence": 0.95,
                "supporting_evidence_ids": [*logs, *metrics],
            }
        ],
        "evidence_gaps": [],
        "followups": [],
        "impact_ongoing": True,
        "decision": "escalate",
        "remediation_plan": [],
        "escalation": {"required": False},
    }


async def _datadog_state(services: list[str], templates: tuple[str, ...]) -> dict[str, Any]:
    import uuid
    from datetime import UTC, datetime

    from opspilot_mcp.file_evidence import LoadedUpload, UploadedEvidenceProvider, _query_view
    from opspilot_shared.connectors.snapshot import SourceSelection, collect
    from tests.fakes.datadog import FakeDatadog
    from tests.unit.test_connected_investigation import run
    from tests.unit.test_datadog_investigation import W

    snap = await collect(FakeDatadog().registry(), [SourceSelection("datadog", templates)], services, W)
    inc_id, ds_id = uuid.uuid4(), uuid.uuid4()
    incident = {
        "id": str(inc_id),
        "reference": "INC-TEST-INFERRED",
        "title": "Orders failing with 504s",
        "description": "orders-api 5xx alert fired (synthetic Datadog fixture).",
        "severity": "SEV2",
        "status": "open",
        "service": "orders-api",
        "environment_id": str(ds_id),
        "detected_at": datetime(2026, 11, 15, 14, 5, tzinfo=UTC).isoformat(),
        "evidence_source": "connector",
        "affected_services": services,
        "telemetry_queries": [_query_view(q.model_dump(mode="json")) for q in snap.queries],
        "snapshot_at": datetime(2026, 11, 19, 12, tzinfo=UTC).isoformat(),
    }
    provider = UploadedEvidenceProvider(None)  # type: ignore[arg-type]  # cache pre-filled: no DB access
    loaded = LoadedUpload(ds_id, incident, snap.dataset, "connector", ("datadog",))
    provider._cache[str(ds_id)] = loaded
    provider._cache[f"incident:{inc_id}"] = loaded
    state, _ = await run(provider, inc_id, _inferred_rca)
    return state


async def test_graph_caps_a_cause_inferred_only_from_the_callers_telemetry() -> None:
    state = await _datadog_state(["orders-api"], ("errors_warnings", "lifecycle", "http_5xx_ratio"))
    assert not any(e.get("service") == "inventory-service" for e in state["evidence"].values())
    top = state["rca"]["hypotheses"][0]
    assert top["confidence"] == INFERRED_CONFIDENCE_CAP and top["model_confidence"] == 0.95
    assert state["status"] == "completed" and state["outcome"]["read_only"]
    md = state["report"]["markdown"]
    assert "Confidence lowered from 95% to 60%" in md
    assert "— confidence 60% (capped; model estimate 95%)" in md


async def test_graph_leaves_confidence_alone_when_the_cause_was_observed() -> None:
    state = await _datadog_state(
        ["orders-api", "inventory-service"], ("errors_warnings", "lifecycle", "http_5xx_ratio", "error_spans")
    )
    top = state["rca"]["hypotheses"][0]
    assert top["confidence"] == 0.95 and "model_confidence" not in top
    assert "Confidence lowered" not in state["report"]["markdown"]
