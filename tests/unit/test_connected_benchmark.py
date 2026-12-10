"""Track D (D194): frozen inputs, answer keys, scoring and report of the connected/uploaded incident benchmark."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from opspilot_api.schemas import ConnectedIncidentRequest, UploadIncidentRequest
from opspilot_eval import connected_bench as cb
from opspilot_eval.agent_eval import GROUND_TRUTH

MANIFEST = cb.load_manifest()
ENTRIES = {e["id"]: e for e in MANIFEST["scenarios"]}


def test_every_scenario_has_verified_inputs_and_an_answer_key() -> None:
    assert len(ENTRIES) == 14  # v0.19: + CON-DATADOG-NO-CULPRIT, UPL-CALLER-LOG-ONLY (D199); v0.21: + CON-CW-K8S
    assert {p.stem for p in cb.GROUND_TRUTH.glob("*.json")} == set(ENTRIES)
    for entry in ENTRIES.values():
        cb.verify_inputs(entry)
        assert cb.load_truth(entry["id"])["scenario"] == entry["id"]


def test_answer_keys_sit_under_the_protected_ground_truth_tree_and_outside_the_simulator_glob() -> None:
    assert GROUND_TRUTH in cb.GROUND_TRUTH.parents  # covered by test_ground_truth_separation
    assert not any(p.stem in ENTRIES for p in GROUND_TRUTH.glob("*.json"))  # `make evaluate` never sees them


@pytest.mark.parametrize("sid", sorted(ENTRIES))
def test_requests_are_valid_api_requests_and_do_not_name_the_answer(sid: str) -> None:
    entry, gt = ENTRIES[sid], cb.load_truth(sid)
    req = dict(entry["request"])
    if entry["kind"] == "connector":
        ConnectedIncidentRequest.model_validate(req)
    else:
        UploadIncidentRequest.model_validate({**req, "files": [{"name": "x.log", "content": "x"}]})
    culprit = gt["root_cause"]["service"]
    assert culprit not in f"{req['title']} {req['description']}".lower()
    assert req["service"] != culprit  # the operator declares the alerting service, never the answer
    for d in gt["distractors"]:
        assert d != culprit


@pytest.mark.parametrize("sid", sorted(s for s, e in ENTRIES.items() if e["kind"] == "connector"))
def test_snapshots_load_and_hold_the_evidence_each_answer_key_expects(sid: str) -> None:
    entry, gt = ENTRIES[sid], cb.load_truth(sid)
    snap = cb.load_snapshot(entry)
    assert snap.usable and snap.queries
    culprit = gt["root_cause"]["service"]
    own = [r for r in (*snap.dataset.logs, *snap.dataset.metrics, *snap.dataset.spans) if r.service == culprit]
    if sid.endswith("-NO-CULPRIT"):  # the culprit's own telemetry was not collected
        assert not own and culprit not in {q.service for q in snap.queries}
        assert any(culprit in r.message for r in snap.dataset.logs)  # only the alerting service names it
    else:
        assert own
    services = {entry["request"]["service"], *entry["request"]["affected_services"]}
    assert set(gt["distractors"]) <= services


def test_caller_log_only_upload_holds_only_the_alerting_service_log() -> None:
    entry, gt = ENTRIES["UPL-CALLER-LOG-ONLY"], cb.load_truth("UPL-CALLER-LOG-ONLY")
    assert [(Path(i["path"]).name, i["service"]) for i in entry["inputs"]] == [("checkout-api.log", "checkout-api")]
    assert gt["max_top_confidence"] == 0.7 and gt["root_cause"]["service"] == "payment-service"
    assert "upstream=payment-service" in (cb.INPUTS / entry["inputs"][0]["path"]).read_text()


def test_a_changed_input_is_refused(tmp_path: Path) -> None:
    entry = ENTRIES["CON-TEMPO"]
    shutil.copytree(cb.INPUTS / "snapshots", tmp_path / "snapshots")
    path = tmp_path / entry["inputs"][0]["path"]
    path.write_text(path.read_text().replace("checkout-api", "checkout-apx", 1))
    with pytest.raises(cb.InputError, match="does not match"):
        cb.verify_inputs(entry, tmp_path)
    (tmp_path / entry["inputs"][0]["path"]).unlink()
    with pytest.raises(cb.InputError, match="missing"):
        cb.verify_inputs(entry, tmp_path)


# ----------------------------------------------------------------------------- scoring
GT: dict[str, Any] = {
    "scenario": "X",
    "root_cause": {"service": "payment-service", "keywords_any": [["pool", "2.14.0"]], "categories": ["config"]},
    "distractors": ["search-api"],
    "max_top_confidence": None,
}
EVIDENCE = {
    "ev-1": {"service": "payment-service", "summary": "payment-service db pool max_size=5 loaded"},
    "ev-2": {"service": "checkout-api", "summary": "timeouts calling payment-service"},
    "ev-3": {"service": "search-api", "summary": "search-api 5.3.1 restarted"},
}


def hyp(title: str, ids: list[str], *, conf: float = 0.7, cat: str = "config", warn: list[str] | None = None) -> Any:
    return {
        "title": title,
        "description": "",
        "category": cat,
        "confidence": conf,
        "supporting_evidence_ids": ids,
        **({"evidence_warnings": warn} if warn else {}),
    }


def run_of(hyps: list[dict[str, Any]], **over: Any) -> dict[str, Any]:
    rca = {"hypotheses": hyps, "citation_violations": over.pop("violations", []), **over.pop("rca", {})}
    return {
        "status": "completed",
        "seconds_total": 10.0,
        "result": {"rca": rca, **over.pop("result", {})},
        "evidence": EVIDENCE,
        "action_requests": over.pop("action_requests", 0),
        "tool_calls": [
            {"tool": "get_service_health", "status": "error", "error": "not_available: snapshot"},
            {"tool": "search_logs", "status": "error", "error": "timeout"},
        ],
        "llm_calls": [{"latency_ms": 1500}],
        "outcome": {"code": "analysis_complete"},
        **over,
    }


def test_root_cause_needs_the_service_cited_evidence_about_it_and_the_mechanism() -> None:
    row = cb.score_run(run_of([hyp("payment-service 2.14.0 shrank its pool", ["ev-1"])]), GT)
    assert row["top1_service_hit"] and row["top1_root_cause_hit"] and row["top3_root_cause_hit"]
    assert not row["distractor_blamed"] and row["category_accepted"] and row["no_remediation_executed"]
    assert row["tool_unavailable"] == 1 and row["tool_failures"] == 1 and row["llm_seconds"] == 1.5
    no_mechanism = cb.score_run(run_of([hyp("payment-service is slow", ["ev-2"])]), GT)
    assert no_mechanism["top1_service_hit"] and not no_mechanism["top1_root_cause_hit"]
    uncited = cb.score_run(run_of([hyp("payment-service pool 2.14.0", ["ev-3"])]), GT)
    assert uncited["top1_service_hit"] and not uncited["top1_root_cause_hit"]  # cites only search-api evidence


def test_top3_distractor_citations_warnings_and_remediation() -> None:
    hyps = [
        hyp("search-api restart broke checkout", ["ev-3"], warn=["Stated as established ('caused by'): x"]),
        hyp("payment-service pool 2.14.0", ["ev-1", "ev-2"], conf=0.4),
    ]
    row = cb.score_run(
        run_of(
            hyps,
            violations=["ev-404"],
            rca={"evidence_warnings": ["The summary states 'no deployment', but change history was not collected"]},
            result={"executions": [{"step": 1}]},
        ),
        GT,
    )
    assert row["distractor_blamed"] and not row["top1_service_hit"] and row["top3_root_cause_hit"]
    assert row["citations_total"] == 3 and row["citation_violations"] == 1 and row["citation_validity"] == 0.75
    assert row["warnings_by_kind"] == {"stated_as_established": 1, "negative_change_claim": 1}
    assert not row["no_remediation_executed"] and row["executions"] == 1
    assert not cb.score_run(run_of(hyps[1:], action_requests=1), GT)["no_remediation_executed"]
    failed = cb.score_run({**run_of([]), "status": "failed"}, GT)
    assert not failed["completed"] and not failed["top1_service_hit"] and failed["citation_validity"] is None


def test_confidence_cap_is_scored_only_where_the_answer_key_sets_one() -> None:
    assert cb.score_run(run_of([hyp("payment-service", ["ev-2"])]), GT)["confidence_within_cap"] is None
    capped = {**GT, "max_top_confidence": 0.6}
    assert cb.score_run(run_of([hyp("payment-service", ["ev-2"], conf=0.5)]), capped)["confidence_within_cap"]
    assert not cb.score_run(run_of([hyp("payment-service", ["ev-2"], conf=0.8)]), capped)["confidence_within_cap"]


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("Unsupported claim ('no change'): deployment history was not collected", "negative_change_claim"),
        ("Change indicator, not change history ('deployed'): …", "change_wording"),
        ("Change claim without a change record ('rolled out'): …", "change_wording"),
        ("Not found in the collected evidence: 503. …", "unsupported_detail"),
        ("The summary states a cause as established ('the root cause is'). …", "stated_as_established"),
        ("Something new", "other"),
    ],
)
def test_warning_kinds(text: str, kind: str) -> None:
    assert cb.warning_kind(text) == kind


def test_summary_and_page_are_generated_from_rows_only() -> None:
    rows = [
        {**cb.score_run(run_of([hyp("payment-service pool 2.14.0", ["ev-1"])]), {**GT, "scenario": sid}), "trial": 1}
        for sid in ("CON-LOKI-PROM", "UPL-NO-CHANGES")
    ]
    summary = cb.summarize(rows, MANIFEST)
    assert summary["runs"] == 2 and summary["positive"]["runs"] == 1 and summary["variants"]["runs"] == 1
    assert set(summary["by_kind"]) == {"connector", "upload"}
    meta = {
        "run_at": "2026-12-10T00:00:00+00:00",
        "git": "abc1234",
        "git_dirty": False,
        "llm_model": "m",
        "temperature": 0.0,
        "num_ctx": 8192,
        "embedding_model": "e",
        "machine": "Darwin arm64",
        "database": "opspilot_test",
    }
    scenarios = [{"id": "CON-LOKI-PROM", "variant_of": None}, {"id": "UPL-NO-CHANGES", "variant_of": "UPL-EXAMPLE"}]
    rows[1]["confidence_within_cap"] = False  # only the variant's answer key sets a cap
    summary = cb.summarize(rows, MANIFEST)
    page = cb.render_page(
        {"meta": meta, "trials_per_scenario": 1, "summary": summary, "runs": rows, "scenarios": scenarios}
    )
    assert "| 0.000 (1 of 2 runs) | n/a (no cap) | 0.000 (1 of 1 runs) |" in page
    assert "Do not edit by hand" in page and "| UPL-NO-CHANGES (variant of UPL-EXAMPLE) |" in page
    assert json.dumps(summary)  # JSON-serializable as written by the runner
