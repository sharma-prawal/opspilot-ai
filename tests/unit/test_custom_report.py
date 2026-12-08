"""v0.15: evidence read through a custom adapter is named as such in the prompt note and the report, never as
a verified built-in source."""

from __future__ import annotations

from typing import Any

from opspilot_agents.prompts import connected_note, custom_kinds, provider_names
from opspilot_agents.report import render_report


def _query(connector: str, name: str, signal: str, qid: str) -> dict[str, Any]:
    return {
        "id": qid,
        "connector": connector,
        "connector_name": name,
        "template_label": "Errors and warnings",
        "service": "checkout-api",
        "signal": signal,
        "query": "log.level:(error OR warn*)",
        "start": "2026-11-12T08:00:00Z",
        "end": "2026-11-12T10:00:00Z",
        "status": "ok",
        "returned": 12,
    }


def _incident(*queries: dict[str, Any]) -> dict[str, Any]:
    return {
        "reference": "INC-2026-0042",
        "title": "Checkout errors",
        "evidence_source": "connector",
        "snapshot_at": "2026-11-12T10:05:00Z",
        "telemetry_queries": list(queries),
    }


def test_custom_kinds_are_the_ones_that_are_not_built_in() -> None:
    assert custom_kinds(["loki", "elasticsearch", "orders_api", "tempo"]) == ["elasticsearch", "orders_api"]
    names = provider_names(_incident(_query("elasticsearch", "Elasticsearch", "log", "q1")))
    assert names["elasticsearch"] == "Elasticsearch" and names["loki"] == "Loki"


def test_connected_note_says_a_custom_adapter_is_unverified() -> None:
    inc = _incident(
        _query("elasticsearch", "Elasticsearch", "log", "q1"), _query("prometheus", "Prometheus", "metric", "q2")
    )
    note = connected_note(inc)
    assert "Elasticsearch was read through custom adapters that OpsPilot has not verified" in note
    assert "Elasticsearch and Prometheus" in note
    two = connected_note(
        _incident(_query("elasticsearch", "Elasticsearch", "log", "q1"), _query("orders_api", "Orders", "log", "q2"))
    )
    assert "Elasticsearch and Orders were read through custom adapters" in two


def test_built_in_only_note_has_no_custom_wording() -> None:
    inc = _incident(_query("datadog", "Datadog", "log", "q1"))
    assert "custom adapter" not in connected_note(inc)


def test_report_marks_custom_adapter_in_header_and_provenance() -> None:
    inc = _incident(_query("elasticsearch", "Elasticsearch", "log", "q1"), _query("loki", "Grafana Loki", "log", "q2"))
    md = render_report({"incident": inc, "rca": {"hypotheses": []}, "evidence": {}})
    assert "snapshot of Elasticsearch and Loki telemetry" in md
    assert "Elasticsearch was read through a custom adapter that OpsPilot has not verified." in md
    assert "| `q1` | Elasticsearch (custom adapter) |" in md
    assert "| `q2` | Grafana Loki |" in md
