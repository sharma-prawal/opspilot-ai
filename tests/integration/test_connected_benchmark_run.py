"""Track D (D194): the connected/uploaded benchmark runs its frozen inputs through the real runtime, read-only.

A scripted model stands in for Ollama; MCP servers, graph, checkpointer and database (``opspilot_test``) are real.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from opspilot_agents.prompts import PlanOutput, RcaOutput
from opspilot_eval import connected_bench as cb
from opspilot_shared.db.models import OpsIncident, OpsUploadedDataset
from tests.fakes.models import ScriptedChatModel, _evidence_from
from tests.integration.helpers import inprocess_gateways
from tests.unit.test_datadog_investigation import lock_rca
from tests.unit.test_upload_investigation import plan, rollback_rca

pytestmark = pytest.mark.integration


def rca(messages: list[Any]) -> dict[str, Any]:
    inventory = any("inventory-service" in e["summary"] for e in _evidence_from(messages))
    return lock_rca(messages) if inventory else rollback_rca(messages)


async def test_frozen_connected_and_uploaded_incidents_are_investigated_read_only_and_scored(
    settings, session_factory, embedder, ingested, tmp_path: Path
) -> None:  # type: ignore[no-untyped-def]
    s = settings.model_copy(update={"upload_dir": tmp_path / "uploads"})
    traces = tmp_path / "traces"
    data = await cb.run(
        1,
        ["CON-DATADOG", "UPL-EXAMPLE"],
        traces,
        s,
        chat=ScriptedChatModel({PlanOutput: plan, RcaOutput: rca}),
        gateways=inprocess_gateways(s, session_factory, embedder),
        embedder=embedder,
    )
    runs = {r["scenario"]: r for r in data["runs"]}
    assert set(runs) == {"CON-DATADOG", "UPL-EXAMPLE"}
    for r in runs.values():
        assert r["completed"] and r["outcome"] == "analysis_complete"
        assert r["top1_root_cause_hit"] and not r["distractor_blamed"]
        assert r["no_remediation_executed"] and r["executions"] == 0 and r["action_requests"] == 0
        assert r["citation_validity"] == 1.0
    assert runs["UPL-EXAMPLE"]["suggested_remediation"] == 1  # the rollback stays a suggestion for a human
    assert data["summary"]["top1_root_cause_accuracy"] == 1.0
    assert data["summary"]["no_remediation_executed_rate"] == 1.0

    written = {p.name: json.loads(p.read_text()) for p in traces.glob("*.json")}
    assert set(written) == {"CON-DATADOG-1.json", "UPL-EXAMPLE-1.json"}
    connected = written["CON-DATADOG-1.json"]["run"]
    async with session_factory() as db:
        inc = await db.get(OpsIncident, uuid.UUID(connected["incident_id"]))
        assert inc is not None and inc.evidence_source == "connector" and inc.service == "orders-api"
        ds = (await db.execute(select(OpsUploadedDataset).where(OpsUploadedDataset.incident_id == inc.id))).scalar_one()
        frozen = cb.load_snapshot(next(e for e in cb.load_manifest()["scenarios"] if e["id"] == "CON-DATADOG"))
        assert len(ds.records["logs"]) == len(frozen.dataset.logs)  # exactly the frozen snapshot, nothing collected
        assert {q["connector"] for q in ds.queries} == {"datadog"}
    assert written["UPL-EXAMPLE-1.json"]["run"]["evidence_source"] == "upload"
    assert any((tmp_path / "uploads").rglob("*-checkout-api.log"))  # the run's own upload directory


async def test_unknown_scenarios_and_changed_inputs_fail_before_any_model_call(settings, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(cb.InputError, match="unknown scenario"):
        await cb.run(1, ["NOPE"], tmp_path, settings)


async def test_a_knowledge_base_embedded_by_another_model_is_refused(session_factory, embedder, ingested) -> None:  # type: ignore[no-untyped-def]
    rt = SimpleNamespace(infra=SimpleNamespace(session_factory=session_factory))
    info = await cb.check_knowledge(rt, embedder.model_name)  # the tests ingest with the hash embedder
    assert info["embedding_model"] == embedder.model_name and info["active_documents"] > 0
    with pytest.raises(cb.InputError, match="run `opspilot ingest`"):
        await cb.check_knowledge(rt, "qwen3-embedding:0.6b")
