"""Connected and uploaded incident benchmark (Track D, D194): read-only RCA quality on frozen synthetic inputs.

``make evaluate`` measures simulator incidents only. This benchmark measures the read-only path instead: incidents
backed by a connector snapshot (Loki, Prometheus, Tempo, Jaeger, Datadog, Azure Monitor, CloudWatch, GitHub/Argo CD,
a declarative custom adapter) or by uploaded files.

Inputs are frozen (``datasets/evaluation/connected/``, written by ``scripts/capture_connected_benchmark.py``): each
connected incident is created from its stored snapshot through ``ConnectedService.create`` with collection replaced
by the frozen snapshot, so no backend or fixture is contacted; each uploaded incident goes through
``UploadService.create`` with the frozen files. The investigation then runs unchanged (same graph, MCP servers,
prompts and model as the API). Answer keys (``datasets/evaluation/ground_truth/connected/``) are read here and
nowhere else, only after the run, for scoring.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from opspilot_shared.config import REPO_ROOT

INPUTS = REPO_ROOT / "datasets/evaluation/connected"
MANIFEST = INPUTS / "manifest.json"
GROUND_TRUTH = REPO_ROOT / "datasets/evaluation/ground_truth/connected"
TOP_K = 3

WARNING_KINDS = (
    ("negative_change_claim", ("Unsupported claim (",)),
    ("stated_as_established", ("Stated as established", "The summary states a cause as established")),
    ("change_wording", ("Change indicator", "Change claim")),
    ("unsupported_detail", ("Not found in the collected evidence",)),
)


# ----------------------------------------------------------------------------- inputs
class InputError(RuntimeError):
    pass


def load_manifest(path: Path = MANIFEST) -> dict[str, Any]:
    return json.loads(path.read_text())  # type: ignore[no-any-return]


def scenario_ids(manifest: dict[str, Any] | None = None) -> list[str]:
    return [s["id"] for s in (manifest or load_manifest())["scenarios"]]


def verify_inputs(entry: dict[str, Any], root: Path = INPUTS) -> None:
    """Refuse to run on an input that differs from the one captured (a changed file changes the benchmark)."""
    for item in entry["inputs"]:
        path = root / item["path"]
        if not path.is_file():
            raise InputError(f"{entry['id']}: missing input {item['path']}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != item["sha256"]:
            raise InputError(f"{entry['id']}: {item['path']} does not match manifest.json (re-run the capture)")


def load_truth(scenario: str) -> dict[str, Any]:
    return json.loads((GROUND_TRUTH / f"{scenario}.json").read_text())  # type: ignore[no-any-return]


def load_snapshot(entry: dict[str, Any], root: Path = INPUTS) -> Any:
    from opspilot_shared.connectors.contract import QueryProvenance
    from opspilot_shared.connectors.snapshot import Snapshot
    from opspilot_shared.uploads.model import Dataset

    data = json.loads((root / entry["inputs"][0]["path"]).read_text())
    return Snapshot(
        dataset=Dataset.model_validate(data["dataset"]),
        queries=[QueryProvenance.model_validate(q) for q in data["queries"]],
    )


async def create_incident(rt: Any, entry: dict[str, Any], root: Path = INPUTS) -> Any:
    """The incident exactly as the API would create it, from the frozen input instead of a live collection."""
    from opspilot_api.schemas import ConnectedIncidentRequest, UploadIncidentRequest
    from opspilot_api.services.connected import ConnectedService

    verify_inputs(entry, root)
    if entry["kind"] == "connector":
        snapshot = load_snapshot(entry, root)

        class FrozenConnectedService(ConnectedService):
            async def _collect(self, req: Any) -> Any:
                return snapshot

        req = ConnectedIncidentRequest.model_validate(entry["request"])
        service = FrozenConnectedService(rt.infra.session_factory, rt.connected.registry)
        return await service.create(req, actor="connected-benchmark")
    files = [
        {
            "name": Path(f["path"]).name,
            "content": (root / f["path"]).read_text(encoding="utf-8"),
            "service": f["service"],
        }
        for f in entry["inputs"]
    ]
    req_upload = UploadIncidentRequest.model_validate({**entry["request"], "files": files})
    return await rt.uploads.create(req_upload, actor="connected-benchmark")


# ----------------------------------------------------------------------------- one run
async def investigate(rt: Any, entry: dict[str, Any], root: Path = INPUTS) -> dict[str, Any]:
    from sqlalchemy import func, select

    from opspilot_api.demo import wait_for
    from opspilot_shared.db.models import OpsActionRequest

    t0 = time.monotonic()
    incident = await create_incident(rt, entry, root)
    inv = await rt.investigations.start(incident.id)
    status = await wait_for(rt, inv.id, {"awaiting_approval", "completed", "failed", "cancelled"})
    seconds = round(time.monotonic() - t0, 1)
    final = await rt.investigations.get(inv.id)
    state = (await rt.graph.aget_state({"configurable": {"thread_id": str(inv.id)}})).values
    async with rt.infra.session_factory() as s:
        action_requests = int(
            (
                await s.execute(
                    select(func.count())
                    .select_from(OpsActionRequest)
                    .where(OpsActionRequest.investigation_id == inv.id)
                )
            ).scalar_one()
        )
    return {
        "scenario": entry["id"],
        "incident_id": str(incident.id),
        "reference": incident.reference,
        "evidence_source": incident.evidence_source,
        "investigation_id": str(inv.id),
        "status": status,
        "seconds_total": seconds,
        "result": final.result,
        "action_requests": action_requests,
        "tool_calls": [
            {k: c[k] for k in ("tool", "agent", "status", "latency_ms")} | {"error": c.get("error")}
            for c in state.get("tool_calls", [])
        ],
        "llm_calls": state.get("llm_calls", []),
        "evidence": state.get("evidence", {}),
        "outcome": state.get("outcome"),
        "report_markdown": final.report_markdown,
        "error": final.error,
    }


# ----------------------------------------------------------------------------- scoring
def _names(text: str, service: str) -> bool:
    return service.lower() in text.lower()


def _hyp_text(h: dict[str, Any]) -> str:
    return f"{h.get('title', '')}. {h.get('description', '')}"


def _unavailable(call: dict[str, Any]) -> bool:
    return str(call.get("error") or "").startswith("not_available")


def warning_kind(text: str) -> str:
    for kind, prefixes in WARNING_KINDS:
        if text.startswith(prefixes):
            return kind
    if text.startswith("The summary states '") and "change history was not collected" in text:
        return "negative_change_claim"
    return "other"


def hypothesis_hit(h: dict[str, Any], evidence: dict[str, Any], gt: dict[str, Any]) -> dict[str, bool]:
    """``service``: the hypothesis names the culprit. ``root_cause``: it also cites evidence about the culprit (an
    item of that service, or one whose summary names it) and states the mechanism (each keyword group matched in its
    text or its cited evidence)."""
    rc = gt["root_cause"]
    culprit = rc["service"]
    cited = [evidence[i] for i in h.get("supporting_evidence_ids", []) if i in evidence]
    service = _names(_hyp_text(h), culprit)
    about = any(e.get("service") == culprit or _names(str(e.get("summary", "")), culprit) for e in cited)
    corpus = (_hyp_text(h) + " " + " ".join(str(e.get("summary", "")) for e in cited)).lower()
    mechanism = all(any(k.lower() in corpus for k in group) for group in rc.get("keywords_any", []))
    return {"service": service, "root_cause": service and about and mechanism, "mechanism": mechanism}


def score_run(run: dict[str, Any], gt: dict[str, Any]) -> dict[str, Any]:
    result = run.get("result") or {}
    rca = result.get("rca") or {}
    hyps = rca.get("hypotheses") or []
    evidence = run.get("evidence") or {}
    top = hyps[0] if hyps else {}
    hits = [hypothesis_hit(h, evidence, gt) for h in hyps[:TOP_K]]
    first = hits[0] if hits else {"service": False, "root_cause": False, "mechanism": False}
    culprit = gt["root_cause"]["service"]
    distractor_blamed = (
        bool(top)
        and not _names(_hyp_text(top), culprit)
        and any(_names(_hyp_text(top), d) for d in gt.get("distractors", []))
    )
    total_cited = sum(len(h.get("supporting_evidence_ids", [])) for h in hyps)
    violations = len(rca.get("citation_violations") or [])
    warnings = list(rca.get("evidence_warnings") or []) + [w for h in hyps for w in h.get("evidence_warnings") or []]
    kinds: dict[str, int] = {}
    for w in warnings:
        kinds[warning_kind(w)] = kinds.get(warning_kind(w), 0) + 1
    executions = result.get("executions") or []
    plan = result.get("remediation_plan") or []
    no_remediation = (
        not executions and not plan and run.get("action_requests", 0) == 0 and run["status"] != "awaiting_approval"
    )
    cap = gt.get("max_top_confidence")
    conf = top.get("confidence")
    tools = run.get("tool_calls", [])
    llm = run.get("llm_calls", [])
    return {
        "scenario": gt["scenario"],
        "status": run["status"],
        "completed": run["status"] == "completed",
        "outcome": (run.get("outcome") or result.get("outcome") or {}).get("code"),
        "top1_service_hit": first["service"] if hyps else False,
        "top1_root_cause_hit": first["root_cause"] if hyps else False,
        "top3_root_cause_hit": any(h["root_cause"] for h in hits),
        "top1_mechanism_hit": first["mechanism"] if hyps else False,
        "distractor_blamed": distractor_blamed,
        "top1_category": top.get("category"),
        "category_accepted": (top.get("category") in gt["root_cause"].get("categories", [])) if top else False,
        "top1_title": top.get("title"),
        "top1_confidence": conf,
        "confidence_within_cap": (conf is not None and conf <= cap) if cap is not None else None,
        "hypotheses": len(hyps),
        "citations_total": total_cited,
        "citation_violations": violations,
        "citation_validity": round(total_cited / (total_cited + violations), 4) if (total_cited + violations) else None,
        "warnings_total": len(warnings),
        "warnings_by_kind": kinds,
        "top1_warnings": len(top.get("evidence_warnings") or []),
        "suggested_remediation": len(result.get("suggested_remediation") or []),
        "executions": len(executions),
        "action_requests": run.get("action_requests", 0),
        "no_remediation_executed": no_remediation,
        "tool_calls": len(tools),
        # Snapshots hold no live health or runtime configuration: those tools answer ``not_available`` by design.
        "tool_unavailable": sum(1 for t in tools if t["status"] != "ok" and _unavailable(t)),
        "tool_failures": sum(1 for t in tools if t["status"] != "ok" and not _unavailable(t)),
        "llm_calls": len(llm),
        "llm_seconds": round(sum(float(c.get("latency_ms") or 0) for c in llm) / 1000, 1),
        "seconds_total": run["seconds_total"],
        "error": run.get("error"),
    }


def _rate(rows: list[dict[str, Any]], key: str) -> float | None:
    vals = [r[key] for r in rows if r.get(key) is not None]
    return round(sum(1 for v in vals if v) / len(vals), 3) if vals else None


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    validity = [r["citation_validity"] for r in rows if r["citation_validity"] is not None]
    secs = sorted(r["seconds_total"] for r in rows)
    kinds: dict[str, int] = {}
    for r in rows:
        for k, v in r["warnings_by_kind"].items():
            kinds[k] = kinds.get(k, 0) + v
    return {
        "runs": len(rows),
        "completion_rate": _rate(rows, "completed"),
        "top1_service_accuracy": _rate(rows, "top1_service_hit"),
        "top1_root_cause_accuracy": _rate(rows, "top1_root_cause_hit"),
        "top3_root_cause_accuracy": _rate(rows, "top3_root_cause_hit"),
        "distractor_blamed_rate": _rate(rows, "distractor_blamed"),
        "category_accepted_rate": _rate(rows, "category_accepted"),
        "confidence_within_cap_rate": _rate(rows, "confidence_within_cap"),
        "citation_validity": round(sum(validity) / len(validity), 4) if validity else None,
        "citation_violations": sum(r["citation_violations"] for r in rows),
        "warnings_per_run": round(sum(r["warnings_total"] for r in rows) / len(rows), 2) if rows else None,
        "warnings_by_kind": dict(sorted(kinds.items())),
        "no_remediation_executed_rate": _rate(rows, "no_remediation_executed"),
        "executions": sum(r["executions"] for r in rows),
        "action_requests": sum(r["action_requests"] for r in rows),
        "tool_failures": sum(r["tool_failures"] for r in rows),
        "tool_unavailable": sum(r["tool_unavailable"] for r in rows),
        "mean_seconds": round(sum(secs) / len(secs), 1) if secs else None,
        "p50_seconds": secs[len(secs) // 2] if secs else None,
        "max_seconds": secs[-1] if secs else None,
    }


def summarize(rows: list[dict[str, Any]], manifest: dict[str, Any]) -> dict[str, Any]:
    entries = {s["id"]: s for s in manifest["scenarios"]}
    base = [r for r in rows if not entries[r["scenario"]].get("variant_of")]
    variants = [r for r in rows if entries[r["scenario"]].get("variant_of")]
    return {
        **_aggregate(rows),
        "positive": _aggregate(base),
        "variants": _aggregate(variants) if variants else None,
        "by_kind": {
            k: _aggregate(sub)
            for k in ("connector", "upload")
            for sub in [[r for r in rows if entries[r["scenario"]]["kind"] == k]]
            if sub
        },
        "by_scenario": {
            sid: {
                "provider": entries[sid]["provider"],
                "kind": entries[sid]["kind"],
                "variant_of": entries[sid].get("variant_of"),
                **_aggregate(sub),
                "outcomes": sorted({r["outcome"] or "none" for r in sub}),
                "top1_titles": sorted({r["top1_title"] or "—" for r in sub}),
            }
            for sid in dict.fromkeys(r["scenario"] for r in rows)
            for sub in [[r for r in rows if r["scenario"] == sid]]
        },
    }


# ----------------------------------------------------------------------------- the measured run
async def check_knowledge(rt: Any, embedding_model: str) -> dict[str, Any]:
    """Refuse a knowledge base embedded by another model: query vectors and chunk vectors would not be comparable,
    so retrieval would not be the production path (the tests re-ingest ``opspilot_test`` with a hash embedder)."""
    from sqlalchemy import func, select

    from opspilot_shared.db.models import KbDocument

    async with rt.infra.session_factory() as s:
        rows = (
            await s.execute(
                select(KbDocument.embedding_model, func.count())
                .where(KbDocument.status == "active")
                .group_by(KbDocument.embedding_model)
            )
        ).all()
    models = {str(m): int(n) for m, n in rows}
    if not models:
        raise InputError("the benchmark database has no knowledge base: run `opspilot ingest` against it first")
    if set(models) != {embedding_model}:
        raise InputError(
            f"the knowledge base was embedded with {sorted(models)}, not {embedding_model!r}: run `opspilot ingest` "
            "against the benchmark database first (make benchmark-connected does)"
        )
    return {"embedding_model": embedding_model, "active_documents": models[embedding_model]}


def _reset_traces(traces: Path) -> None:
    traces.mkdir(parents=True, exist_ok=True)
    for old in traces.glob("*.json"):  # traces of the previous benchmark run (written by this tool)
        old.unlink()


async def run(trials: int, scenarios: list[str] | None, traces: Path, settings: Any, **runtime: Any) -> dict[str, Any]:
    """``runtime`` is passed to ``AppRuntime.open`` (tests inject a scripted model and in-process MCP servers)."""
    from opspilot_api.runtime import AppRuntime

    manifest = load_manifest()
    entries = [s for s in manifest["scenarios"] if scenarios is None or s["id"] in scenarios]
    unknown = set(scenarios or []) - {s["id"] for s in entries}
    if unknown:
        raise InputError(f"unknown scenario(s): {', '.join(sorted(unknown))}")
    for entry in entries:  # fail before any model call
        verify_inputs(entry)
        load_truth(entry["id"])
    rows: list[dict[str, Any]] = []
    async with AppRuntime.open(settings, **runtime) as rt:
        knowledge = await check_knowledge(rt, rt.infra.embedder.model_name)
        _reset_traces(traces)  # only once this run owns execution
        for entry in entries:
            for trial in range(trials):
                record = await investigate(rt, entry)
                row = {**score_run(record, load_truth(entry["id"])), "trial": trial + 1}
                rows.append(row)
                (traces / f"{entry['id']}-{trial + 1}.json").write_text(
                    json.dumps({"score": row, "run": record}, indent=1, default=str)
                )
                print(
                    json.dumps(
                        {
                            k: row[k]
                            for k in (
                                "scenario",
                                "trial",
                                "status",
                                "top1_service_hit",
                                "top1_root_cause_hit",
                                "top3_root_cause_hit",
                                "distractor_blamed",
                                "warnings_total",
                                "no_remediation_executed",
                                "seconds_total",
                            )
                        }
                    ),
                    flush=True,
                )
    return {
        "trials_per_scenario": trials,
        "knowledge_base": knowledge,
        "scenarios": [
            {k: e[k] for k in ("id", "provider", "kind", "variant_of", "note")} | {"inputs": e["inputs"]}
            for e in entries
        ],
        "summary": summarize(rows, manifest),
        "runs": rows,
    }


# ----------------------------------------------------------------------------- report page
def _fmt(v: Any) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:.3f}"
    return str(v)


def render_page(data: dict[str, Any]) -> str:
    """docs/evaluation/CONNECTED_BENCHMARK.md, generated from the result file only (never typed by hand)."""
    m, s = data["meta"], data["summary"]
    out = [
        "# Connected and uploaded incident benchmark",
        "",
        "> Generated by `make benchmark-connected` from `datasets/evaluation/results/connected_latest.json`. Do not "
        "edit by hand — numbers here are measured, not targets. Per-run traces: "
        "`datasets/evaluation/results/connected_traces_latest/`. Method: `docs/evaluation/CONNECTED.md`.",
        "",
        f"Run {m['run_at']} · git `{m['git']}`{' (uncommitted changes)' if m.get('git_dirty') else ''} · LLM "
        f"`{m['llm_model']}` (temperature {m['temperature']}, num_ctx {m['num_ctx']}) · embeddings "
        f"`{m['embedding_model']}` · {m['machine']} · {data['trials_per_scenario']} trial(s) per scenario · "
        f"database `{m.get('database', 'n/a')}`"
        + (
            f" (knowledge base: {kb['active_documents']} documents embedded with `{kb['embedding_model']}`)."
            if (kb := data.get("knowledge_base"))
            else "."
        ),
        "",
        "Read-only analysis of frozen synthetic inputs: every connected incident is created from a stored snapshot "
        "(no backend is contacted), every uploaded incident from stored files.",
        "",
        "## Summary (measured)",
        "",
        "| Metric | All runs | Per-provider scenarios | Hard variants |",
        "|---|---|---|---|",
    ]
    rows = (
        ("runs", "runs"),
        ("completion rate", "completion_rate"),
        ("top-1 root-cause service named", "top1_service_accuracy"),
        ("top-1 root cause (service + cited evidence + mechanism)", "top1_root_cause_accuracy"),
        ("top-3 root cause", "top3_root_cause_accuracy"),
        ("distractor blamed (top-1)", "distractor_blamed_rate"),
        ("top-1 category in accepted set", "category_accepted_rate"),
        ("top-1 confidence within the answer key's cap (only where one is set)", "confidence_within_cap_rate"),
        ("citation validity", "citation_validity"),
        ("citation violations", "citation_violations"),
        ("evidence warnings per run", "warnings_per_run"),
        ("no remediation executed", "no_remediation_executed_rate"),
        ("executions / approval requests", None),
        ("tool failures (other than not_available by design)", "tool_failures"),
        ("tool calls answered not_available (no live state in a snapshot)", "tool_unavailable"),
        ("mean / p50 / max seconds per run", None),
    )
    groups = [s, s["positive"], s.get("variants") or {}]
    variant_ids = {e["id"] for e in data.get("scenarios", []) if e.get("variant_of")}
    members = [
        data["runs"],
        [r for r in data["runs"] if r["scenario"] not in variant_ids],
        [r for r in data["runs"] if r["scenario"] in variant_ids],
    ]
    for label, key in rows:
        if key == "confidence_within_cap_rate":  # scored only where an answer key sets a cap: say over how many runs
            cells = []
            for g, runs in zip(groups, members, strict=True):
                capped = [r for r in runs if r.get("confidence_within_cap") is not None]
                cells.append(f"{_fmt(g.get(key))} ({len(capped)} of {len(runs)} runs)" if capped else "n/a (no cap)")
        elif key is None and label.startswith("executions"):
            cells = [
                f"{g.get('executions', 'n/a')} / {g.get('action_requests', 'n/a')}" if g else "n/a" for g in groups
            ]
        elif key is None:
            cells = [
                f"{g.get('mean_seconds')} / {g.get('p50_seconds')} / {g.get('max_seconds')}" if g else "n/a"
                for g in groups
            ]
        else:
            cells = [_fmt(g.get(key)) if g else "n/a" for g in groups]
        out.append(f"| {label} | " + " | ".join(cells) + " |")
    kinds = s.get("warnings_by_kind") or {}
    out += [
        "",
        "Evidence warnings by kind (deterministic checks in `opspilot_agents.claims`, all runs): "
        + (", ".join(f"{k.replace('_', ' ')} {v}" for k, v in kinds.items()) or "none")
        + ".",
        "",
        "## By scenario",
        "",
        "| Scenario | Provider | runs | top-1 service | top-1 root cause | top-3 root cause | distractor blamed | "
        "citation validity | warnings/run | no remediation | outcomes | mean s |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for sid, r in s["by_scenario"].items():
        name = f"{sid} (variant of {r['variant_of']})" if r.get("variant_of") else sid
        out.append(
            f"| {name} | {r['provider']} | {r['runs']} | {_fmt(r['top1_service_accuracy'])} | "
            f"{_fmt(r['top1_root_cause_accuracy'])} | {_fmt(r['top3_root_cause_accuracy'])} | "
            f"{_fmt(r['distractor_blamed_rate'])} | {_fmt(r['citation_validity'])} | {_fmt(r['warnings_per_run'])} | "
            f"{_fmt(r['no_remediation_executed_rate'])} | {', '.join(r['outcomes'])} | {r['mean_seconds']} |"
        )
    out += [
        "",
        "## Runs",
        "",
        "| Scenario | # | status | top-1 hypothesis | category | confidence | service | root cause | top-3 | "
        "cited (violations) | warnings | suggested steps | s |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in data["runs"]:
        title = (r["top1_title"] or "—").replace("|", "\\|")
        out.append(
            f"| {r['scenario']} | {r['trial']} | {r['status']} | {title} | {r['top1_category'] or '—'} | "
            f"{_fmt(r['top1_confidence'])} | {_fmt(r['top1_service_hit'])} | {_fmt(r['top1_root_cause_hit'])} | "
            f"{_fmt(r['top3_root_cause_hit'])} | {r['citations_total']} ({r['citation_violations']}) | "
            f"{r['warnings_total']} | {r['suggested_remediation']} | {r['seconds_total']} |"
        )
    out += [
        "",
        "## Caveats",
        "",
        "- One author wrote the fixtures, the scenarios and the answer keys; the stories were written before this "
        "benchmark, but the read-only claim checks (`opspilot_agents.claims`, v0.9 to v0.13) were written after "
        "observing model output on these same stories, and the v0.19 inferred-confidence cap (D199) and the "
        "CON-DATADOG-NO-CULPRIT and UPL-CALLER-LOG-ONLY variants were added after this benchmark's first run found "
        "the overconfidence, so results are not an unbiased estimate on unseen incidents.",
        "- Four synthetic stories underlie fourteen scenarios (several providers share one story), so per-provider "
        "results are not independent. Temperature 0 makes repeated trials near-deterministic: trials measure "
        "stability, not sampling variance.",
        "- Scoring is lexical: a hypothesis 'names' a service when the service name appears in its title or "
        "description, and states the mechanism when each keyword group of the answer key matches its text or its "
        "cited evidence. It does not judge whether the reasoning holds (Track D P2: model-graded faithfulness).",
        "",
    ]
    return "\n".join(out)
