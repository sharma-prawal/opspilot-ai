"""Deterministic outcome classification and RCA report rendering from structured state.

The narrative summary comes from the RCA model output; everything else (outcome, timeline, evidence,
citations, actions, verification) is derived from recorded data, so the report cannot cite evidence
that was never collected or claim an action that did not happen.
"""

from __future__ import annotations

import re
from typing import Any

from opspilot_agents.claims import change_history_sources, change_history_unread, change_observations, snapshot_end
from opspilot_agents.prompts import (
    CHANGE_KINDS,
    PROVIDER_NAMES,
    TRACE_KINDS,
    connected_sources,
    custom_kinds,
    is_connected,
    is_read_only,
    is_v06_only,
    provider_names,
    span_label,
)
from opspilot_agents.verification import CONTRACT as VERIFICATION_CONTRACT
from opspilot_agents.verification import condition_key, required_conditions

OUTCOMES = {
    "mitigated": "Remediation executed and recovery verified.",
    "not_recovered": "Remediation executed but recovery was NOT verified.",
    "remediation_failed": "A remediation step failed to execute.",
    "remediation_rejected": "The operator rejected the proposed remediation.",
    "approval_expired": "The approval request expired before a decision.",
    "proposal_blocked": "Every proposed action was blocked by safety validation.",
    "escalated": "No automated action; escalated to a human owner.",
    "inconclusive": "Evidence was insufficient to determine the cause; escalated.",
    "no_action_required": "Impact has ended and no action is required.",
    "no_action_proposed": "Impact is ongoing but no catalogue action applies; escalated.",
    "impact_unknown": "Impact could not be established from the available evidence; escalated.",
    "verification_incomplete": "Remediation executed but not every recovery condition could be checked; escalated.",
    "failed": "The investigation did not complete.",
    # v0.5 read-only analysis of uploaded files: findings and suggestions only, never execution or verified recovery
    "analysis_complete": "Read-only analysis of uploaded evidence: nothing was executed and recovery was not verified.",
    "analysis_inconclusive": "Read-only analysis of uploaded evidence was inconclusive; more evidence is needed.",
}
# v0.6: the same read-only outcomes for an incident built from a Loki/Prometheus snapshot
CONNECTED_OUTCOMES = {
    "analysis_complete": "Read-only analysis of a connected-telemetry snapshot: nothing was executed and recovery "
    "was not verified.",
    "analysis_inconclusive": "Read-only analysis of a connected-telemetry snapshot was inconclusive; more evidence "
    "is needed.",
}
ESCALATE = {
    "not_recovered",
    "remediation_failed",
    "remediation_rejected",
    "approval_expired",
    "proposal_blocked",
    "escalated",
    "inconclusive",
    "no_action_proposed",
    "impact_unknown",
    "verification_incomplete",
    "failed",
    "analysis_inconclusive",
}


def impact_state(rca: dict[str, Any]) -> str:
    """Impact state recorded by the RCA node. Legacy records without it are treated conservatively."""
    impact = rca.get("impact")
    if isinstance(impact, dict) and impact.get("state"):
        return str(impact["state"])
    return "ongoing" if rca.get("impact_ongoing") else "unknown"


def verified_recovered(verification: dict[str, Any], state: dict[str, Any] | None = None) -> bool:
    """C0-F1/C0-G1 invariant, enforced again at outcome time: "recovered" needs every required condition to have
    passed. A record claiming recovery with a failed, unknown or unchecked condition is not trusted.

    For records written under the C0-G contract the required conditions are *re-derived* from the recorded state
    (``verification.required_conditions``), so recovery also fails closed if condition generation was ever
    incomplete: every re-derived condition must have a passed check. Without the state to re-derive from, a C0-G
    record is not trusted."""
    if "status" not in verification:  # legacy (pre-C0) record: only the boolean exists
        return bool(verification.get("recovered"))
    if verification.get("status") != "recovered":
        return False
    checks = verification.get("checks") or []
    if not checks or any(c.get("status") != "passed" for c in checks):
        return False
    required = verification.get("required")
    if isinstance(required, int) and len(checks) < required:
        return False
    if verification.get("contract") != VERIFICATION_CONTRACT:
        return True  # C0-F record: count/status invariant above (documented legacy path)
    if not state or not state.get("incident"):
        return False
    passed = {condition_key(c.get("kind"), c.get("service"), c.get("name"), c.get("evidence_id")) for c in checks}
    req = required_conditions(state)
    return all(condition_key(c.kind, c.service, c.name, c.evidence_id) in passed for c in req.conditions)


def determine_outcome(state: dict[str, Any], confidence_threshold: float = 0.6) -> dict[str, Any]:
    rca = state.get("rca") or {}
    approval = state.get("approval") or {}
    executions = state.get("executions") or []
    plan = state.get("remediation_plan") or []
    esc = rca.get("escalation") or {}
    hyps = rca.get("hypotheses") or []
    top = hyps[0]["confidence"] if hyps else 0.0
    impact = impact_state(rca)
    verification = state.get("verification") or {}
    withheld = [r for r in state.get("rejected_proposals") or [] if r.get("category") == "withheld_uncertain"]
    uploaded = is_read_only(state.get("incident"))
    if state.get("status") == "failed":
        code = "failed"
    elif uploaded:  # no environment: never an executed, verified, resolved or "no action required" outcome
        confident = hyps and top >= confidence_threshold and not withheld
        code = "analysis_complete" if confident else "analysis_inconclusive"
    elif approval.get("decision") == "expired":
        code = "approval_expired"
    elif approval.get("decision") == "reject":
        code = "remediation_rejected"
    elif executions:
        if executions[-1].get("status") != "succeeded":
            code = "remediation_failed"
        elif verified_recovered(verification, state):
            code = "mitigated"
        elif verification.get("status") == "incomplete":
            code = "verification_incomplete"
        else:
            code = "not_recovered"
    elif esc.get("required"):  # an explicit escalation request is never overridden
        code = "escalated"
    elif impact == "recovered":  # requires affirmative, sufficient recovery evidence
        code = "no_action_required"
    elif impact == "unknown":
        code = "impact_unknown"
    elif withheld:  # a valid plan existed but the diagnosis was too uncertain to propose it
        code = "inconclusive"
    elif rca.get("remediation_plan") and not plan:
        code = "proposal_blocked"
    elif top < confidence_threshold:
        code = "inconclusive"
    else:
        code = "no_action_proposed"
    reason = esc.get("reason") or OUTCOMES[code]
    if code == "inconclusive" and withheld:
        reason = withheld[0]["reason"]
    if code == "impact_unknown":
        reason = "; ".join((rca.get("impact") or {}).get("reasons") or [OUTCOMES[code]])
    if code == "analysis_inconclusive" and not withheld and not esc.get("reason"):
        reason = (
            f"top hypothesis confidence {top:.0%} is below {confidence_threshold:.0%}"
            if hyps
            else f"no hypothesis could be supported by the {_evidence_words(state.get('incident'))}"
        )
    if code == "analysis_complete" and not esc.get("reason"):
        reason = (
            f"Most likely cause (model-estimated {top:.0%}, uncalibrated): {hyps[0]['title']}. Verify it in your "
            "environment; any remediation is for a human to carry out outside OpsPilot."
        )
    extra: dict[str, Any] = {}
    if uploaded:
        extra = {"read_only": True, "suggested_steps": len(state.get("suggested_remediation") or [])}
    summary = OUTCOMES[code]
    if is_connected(state.get("incident")):
        summary = CONNECTED_OUTCOMES.get(code, summary)
    return {
        **extra,
        "code": code,
        "summary": summary,
        "escalate": code in ESCALATE or (uploaded and bool(esc.get("required"))),
        "escalate_to": esc.get("to") or None,
        "reason": reason,
        "actions_executed": len(executions),
        "steps_planned": len(plan),
        "impact": impact,
    }


def _evidence_words(incident: dict[str, Any] | None) -> str:
    return "connected telemetry" if is_connected(incident) else "uploaded evidence"


def _one_line(text: str, limit: int = 220) -> str:
    flat = " ".join(text.replace("|", "/").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _ts(value: str | None) -> str:
    if not value:
        return "—"
    return re.sub(r"\.\d+", "", value).replace("T", " ").replace("+00:00", "Z")[:20]


def render_report(state: dict[str, Any]) -> str:
    inc = state.get("incident") or {}
    rca = state.get("rca") or {}
    ev = state.get("evidence") or {}
    w = state.get("window") or {}
    outcome = state.get("outcome") or determine_outcome(state)
    hyps = rca.get("hypotheses") or []
    lines = [f"# RCA: {inc.get('reference', '')} — {inc.get('title', 'Incident')}", ""]
    uploaded = is_read_only(inc)
    all_kinds, signals = connected_sources(inc) if is_connected(inc) else ([], set())
    tele_kinds = [k for k in all_kinds if k not in CHANGE_KINDS]  # v0.13: change history is not telemetry
    if is_connected(inc) and not (is_v06_only(tele_kinds) and len(tele_kinds) == len(all_kinds)):  # v0.9+
        kinds = tele_kinds
        labels = {"log": "logs", "metric": "metrics", "span": span_label(kinds)}
        held = ", ".join(labels[s] for s in ("log", "metric", "span") if s in signals) or "no data"
        pn = provider_names(inc)  # v0.15: custom adapters are named as their provenance records them
        names = " and ".join(pn.get(k, k) for k in kinds)
        change = [pn.get(k, k) for k in all_kinds if k in CHANGE_KINDS]
        with_changes = f", with {' and '.join(change)} change history over a look-back before it" if change else ""
        through = " or ".join(pn.get(k, k) for k in all_kinds if k not in ("loki", "prometheus"))
        custom = custom_kinds(all_kinds)
        custom_note = (
            f" {' and '.join(pn[k] for k in custom)} {'were' if len(custom) > 1 else 'was'} read through a custom "
            "adapter that OpsPilot has not verified."
            if custom
            else ""
        )
        lines += [
            f"> **Connected telemetry — read-only analysis.** Findings come only from a snapshot of {names} telemetry "
            f"({held}) queried for the incident window{with_changes} (taken {_ts(inc.get('snapshot_at'))}). "
            "No action was executed "
            f"through {through} or anywhere else and recovery was not verified; the historical data does not show the "
            f"current state.{_via_note(inc)}{custom_note}",
            "",
        ]
    elif is_connected(inc):
        lines += [
            "> **Connected telemetry — read-only analysis.** Findings come only from a snapshot of Loki logs and "
            f"Prometheus metrics queried for the incident window (taken {_ts(inc.get('snapshot_at'))}). No action "
            f"was executed and recovery was not verified; the historical data does not show the current state."
            f"{_via_note(inc)}",
            "",
        ]
    elif uploaded:
        lines += [
            "> **Uploaded evidence — read-only analysis.** Findings come only from the files the user uploaded. "
            "No action was executed and recovery was not verified; live state was not observed.",
            "",
        ]
    lines += [
        f"- **Outcome:** `{outcome['code']}` — {outcome['summary']}  ",
        f"- **Service:** {inc.get('service')}  ",
        f"- **Severity:** {inc.get('severity')}  ",
        f"- **Detected:** {_ts(inc.get('detected_at'))}  ",
        f"- **Anomaly onset:** {_ts(w.get('onset'))}  ",
        f"- **Investigation status:** {state.get('status')}  ",
    ]
    if uploaded and inc.get("affected_services"):
        lines.append(f"- **Affected services (declared):** {', '.join(inc['affected_services'])}  ")
    if hyps:
        lines.append(f"- **Root-cause category (RCA):** {hyps[0]['category']}  ")
    cls = state.get("classification") or {}
    lines += [f"- **Initial triage (alert only):** {cls.get('category')} ({cls.get('source')})", ""]

    if outcome.get("escalate"):
        lines += [
            "## Escalation",
            "",
            "**Human follow-up required**"
            + (f" — owner: {outcome['escalate_to']}" if outcome.get("escalate_to") else "")
            + ".",
            "",
            outcome["reason"],
            "",
        ]
    if uploaded and (rca.get("summary") or hyps):  # v0.10: what kind of statement each part of the report makes
        lines += _reading_guide(inc)
    if rca.get("summary"):
        lines += ["## Summary", ""]
        if uploaded:
            lines += ["_Written by the model; the notes below it are deterministic checks of its wording._", ""]
        lines += [rca["summary"], ""]
        lines += [f"> ⚠ {w}" for w in rca.get("evidence_warnings") or []] + (
            [""] if rca.get("evidence_warnings") else []
        )
        if rca.get("impact"):
            imp = rca["impact"]
            reasons = "; ".join(imp.get("reasons") or [])
            if uploaded:  # v0.10: the impact describes the collected evidence, not the live system
                where = "collected snapshot window" if is_connected(inc) else "uploaded evidence"
                lines += [
                    f"Impact at the end of the {where} ({_ts(snapshot_end(state))}): **{imp['state']}** — {reasons}. "
                    "This is not the current live state, which this analysis did not observe.",
                    "",
                ]
            else:
                lines += [f"Impact at analysis time: **{imp['state']}** — {reasons}.", ""]
    if hyps:
        lines += [
            "## Ranked hypotheses",
            "",
            "_Confidence values are the model's own estimates, not calibrated probabilities: even 100% means the model "
            "found no competing explanation in the evidence, not that the cause is statistically established._",
            "",
        ]
        for h in hyps:
            conf = f"model-estimated confidence {h['confidence']:.0%}"
            if h.get("model_confidence") is not None:  # v0.19 (D199): capped, cause inferred from other services only
                conf = f"confidence {h['confidence']:.0%} (capped; model estimate {float(h['model_confidence']):.0%})"
            lines.append(f"### {h['rank']}. {h['title']} — {conf}")
            lines += ["", f"*Category:* `{h['category']}`", "", h["description"], "", "Supporting evidence:"]
            lines += [
                f"- `{i}` — {_one_line(ev[i]['summary'])}{_cite(ev[i])}"
                for i in h["supporting_evidence_ids"]
                if i in ev
            ]
            if h.get("contradicting_evidence_ids"):
                lines.append("Contradicting evidence:")
                lines += [
                    f"- `{i}` — {_one_line(ev[i]['summary'])}{_cite(ev[i])}"
                    for i in h["contradicting_evidence_ids"]
                    if i in ev
                ]
            for w in h.get("evidence_warnings") or []:  # v0.9: deterministic evidence-state check (claims.py)
                lines += ["", f"> ⚠ {w}"]
            lines.append("")
    if rca.get("citation_violations"):
        lines += [
            f"> Note: the model cited {len(rca['citation_violations'])} evidence ID(s) that do not exist; "
            "they were discarded: " + ", ".join(f"`{v}`" for v in rca["citation_violations"]),
            "",
        ]

    timeline: list[tuple[str, str]] = []
    for e in ev.values():
        if e["kind"] in ("deployment", "config_change") and e["relevance"] >= 0.2:
            timeline.append((e.get("observed_at") or "", e["summary"][:160]))
        if e["kind"] == "metric_anomaly" and e["data"].get("onset"):
            timeline.append((e["data"]["onset"], e["summary"][:160]))
        if e["kind"] == "log_pattern" and e["data"]["level"] == "ERROR":
            first = (
                f"earliest error in the sampled traces on {e['service']} (a bounded trace sample; earlier errors may "
                "exist)"
                if e["data"].get("sampled_traces")
                else f"earliest returned error on {e['service']} (log search capped; earlier errors may exist)"
                if e["data"].get("search_truncated")
                else f"first error on {e['service']}"
            )
            timeline.append((e["data"]["first_seen"], f"{first}: {e['data']['sample'][:120]}"))
    if inc.get("detected_at"):
        timeline.append((inc["detected_at"], "alert fired / incident detected"))
    if timeline:
        lines += ["## Timeline", "", "| Time (UTC) | Event |", "|---|---|"]
        lines += [f"| {_ts(t)} | {_one_line(d, 200)} |" for t, d in sorted(timeline)]
        lines.append("")

    if uploaded:
        lines += _uploaded_sections(state, rca, ev)
        if is_connected(inc):
            lines += _coverage_section(state) + _query_section(inc)
        return "\n".join(lines + _trailer(state, rca, ev)) + "\n"

    lines += ["## Remediation", ""]
    plan = state.get("remediation_plan") or []
    executions = {x.get("step"): x for x in state.get("executions") or []}
    approval = state.get("approval") or {}
    if plan:
        lines += ["| Step | Action | Role | Parameters | Result |", "|---|---|---|---|---|"]
        for p in plan:
            x = executions.get(p["step"])
            result = (
                f"{x.get('status')}: {_one_line(str(x.get('message', '')), 90)}"
                if x
                else (
                    f"not executed ({approval.get('decision')})"
                    if approval.get("decision") in ("reject", "expired")
                    and p["step"] >= (state.get("plan_index", 0) + 1)
                    else "not executed"
                )
            )
            lines.append(
                f"| {p['step']} | `{p['action_type']}` | {p.get('role', '')} | "
                f"{_one_line(str(p['parameters']), 80)} | {result} |"
            )
        lines.append("")
        if approval:
            lines.append(
                f"- **Last decision:** {approval.get('decision')} by {approval.get('decided_by')} at "
                f"{_ts(approval.get('decided_at'))}"
                + (f" — “{approval['comment']}”" if approval.get("comment") else "")
            )
        ver = state.get("verification")
        if ver:
            lines.append(
                f"- **Verification:** {'recovered' if ver.get('recovered') else 'NOT recovered'}"
                f"{' (' + ver['verdict'] + ')' if ver.get('verdict') else ''} — {ver.get('notes')}"
            )
            for svc, x in (ver.get("services") or {}).items():
                lines.append(
                    f"  - {svc} ({', '.join(x['reasons'])}): initial {x['initial']}"
                    f"{' (conflicting observations)' if x.get('initial_conflict') else ''}, now {x['current']}"
                )
            for x in ver.get("excluded") or []:
                lines.append(f"  - Not a recovery condition: {x['service']} {x['metric']} ({x['reason']})")
    else:
        lines.append("- No remediation executed or proposed for approval.")
    for r in state.get("rejected_proposals") or []:
        lines.append(
            f"- Blocked model proposal `{r['proposal'].get('action_type')}` "
            f"({r.get('category') or 'invalid'}): {r['reason']}"
        )
    lines.append("")

    return "\n".join(lines + _trailer(state, rca, ev)) + "\n"


def _source(e: dict[str, Any]) -> str | None:
    """Where uploaded evidence came from (file and line/row), when known."""
    d = e.get("data") or {}
    return (
        (d.get("attributes") or {}).get("source_ref")
        or d.get("sources")
        or (d.get("metadata") or {}).get("source_ref")
        or None
    )


def _cite(e: dict[str, Any]) -> str:
    src = _source(e)
    return f" _(source: {_one_line(str(src), 120)})_" if src else ""


AZURE_EMPTY_LABEL = "No accessible matching records — access/coverage not independently verified"


def _reading_guide(inc: dict[str, Any]) -> list[str]:
    """v0.10: read-only reports keep observed facts, hypotheses, verified conclusions and unknowns apart."""
    source = "collected telemetry snapshot" if is_connected(inc) else "uploaded files"
    return [
        "## How to read this report",
        "",
        f"- **Observed facts:** the timeline and the evidence lines, each with its source reference in the {source}.",
        "- **Evidence-supported hypotheses:** the summary and the ranked hypotheses are the model's explanations of "
        "those facts; confidence is the model's own, uncalibrated estimate.",
        "- **Verified causal conclusions:** none. A read-only analysis cannot verify a cause or a recovery; nothing "
        "was executed.",
        "- **Unknown or unavailable:** listed under "
        + ("*Evidence coverage* and " if is_connected(inc) else "")
        + "the next investigation steps; missing evidence is never treated as evidence of absence.",
        "",
    ]


def _coverage_section(state: dict[str, Any]) -> list[str]:
    """v0.9: what the evidence shows, contradicts, did not find, and could not see (connected snapshots)."""
    inc = state.get("incident") or {}
    ev = state.get("evidence") or {}
    hyps = (state.get("rca") or {}).get("hypotheses") or []
    observed = change_observations(ev)
    contra = sorted({i for h in hyps for i in h.get("contradicting_evidence_ids") or [] if i in ev})
    queries = inc.get("telemetry_queries") or []
    empty = [q["id"] for q in queries if q.get("status") == "empty" and q.get("connector") != "azure_monitor"]
    # v0.10: Azure answers protected or restricted tables with zero rows when the caller lacks data access, so an empty
    # Azure query does not show that no such records exist.
    az_empty = [q["id"] for q in queries if q.get("status") == "empty" and q.get("connector") == "azure_monitor"]
    failed = [
        q["id"]
        for q in inc.get("telemetry_queries") or []
        if q.get("status") == "error"
        and not (q.get("aws") or {}).get("not_queried")
        and not (q.get("changes") or {}).get("not_queried")
    ]
    # v0.11: CloudWatch templates selected for a service without the mapped resource were never sent.
    not_queried = [q["id"] for q in inc.get("telemetry_queries") or [] if (q.get("aws") or {}).get("not_queried")]
    # v0.13: change templates for a service (or resource) not mapped in CHANGE_SOURCES_FILE were never sent.
    no_mapping = [q["id"] for q in queries if (q.get("changes") or {}).get("not_queried")]
    unread = change_history_unread(state)
    gaps = [_one_line(e["summary"], 140) for e in ev.values() if e["kind"] == "tool_error"]
    not_collected = []
    if unread:
        not_collected.append(
            "deployment and configuration-change history (not part of the snapshot): whether anything changed is "
            "**unknown**; its absence is not evidence that nothing changed"
        )
    elif change_history_sources(state):  # v0.13: deployments were collected; configuration records were not
        not_collected.append(
            "configuration-change records (only deployments, deployment workflow runs and syncs were collected): "
            "configuration changed without a deployment is **unknown**"
        )
    not_collected += [f"query `{q}` failed" for q in failed]
    not_collected += [f"`{q}` was not queried (no mapped CloudWatch resource)" for q in not_queried]
    if no_mapping:
        not_collected.append(
            f"{len(no_mapping)} change-history quer{'y' if len(no_mapping) == 1 else 'ies'} not sent (no mapping in "
            f"CHANGE_SOURCES_FILE): {', '.join(f'`{q}`' for q in no_mapping[:6])}{' …' if len(no_mapping) > 6 else ''}"
        )
    incomplete = [
        q["id"] for q in inc.get("telemetry_queries") or [] if q.get("truncated") and q.get("status") != "error"
    ]
    sampled = [q for q in inc.get("telemetry_queries") or [] if q.get("sampled")]
    not_collected += [g for g in gaps if "change" not in g.lower() and "deploy" not in g.lower()][:6]
    rows = [
        (
            "Observed events",
            (
                "; ".join(
                    f"`{o['evidence_id']}` {o['service']} {str(o['first_seen'])[11:16]}Z: {_one_line(o['line'], 90)}"
                    + (f" _(source: {o['source']})_" if o.get("source") else "")
                    for o in observed[:4]
                )
                + " (log indicators of a possible change: not a verified deployment history and not proof of cause)"
            )
            if observed
            else "no change event (version, start-up, configuration line) in the collected logs",
        ),
        *_change_history_row(state),
        *_trace_row(state),
        ("Contradicting evidence", ", ".join(f"`{i}`" for i in contra) or "none cited by the model"),
        (
            "Searched, nothing found",
            (
                ", ".join(f"`{q}`" for q in empty)
                + (
                    " (CloudWatch: only the approved log groups and mapped resources were searched)"
                    if any(q.get("connector") == "cloudwatch" and q.get("status") == "empty" for q in queries)
                    else ""
                )
                + (
                    " (change history: only the mapped repositories, environments, applications and Kubernetes "
                    "Deployments were searched)"
                    if any(q.get("connector") in CHANGE_KINDS and q.get("status") == "empty" for q in queries)
                    else ""
                )
            )
            or ("none" if az_empty else "every query returned records"),
        ),
        ("Not collected / unavailable", "; ".join(not_collected) or "none"),
    ]
    if az_empty:
        rows.insert(
            3,
            (
                AZURE_EMPTY_LABEL,
                ", ".join(f"`{q}`" for q in az_empty)
                + " (Azure Monitor returns zero rows for restricted tables when data access is missing; this does not "
                "show that no such records exist)",
            ),
        )
    if incomplete or sampled:  # v0.10: partial, truncated or sampled results are evidence, but not complete evidence
        parts = [f"`{q}` returned partial or truncated results" for q in incomplete]
        parts += [
            f"`{q['id']}` is sampled (ItemCount-weighted estimates)"
            if q.get("signal") == "metric"
            else f"`{q['id']}` holds sampled records (ItemCount > 1: record counts understate event counts)"
            for q in sampled
        ]
        rows.append(("Incomplete or sampled", "; ".join(parts)))
    lines = ["## Evidence coverage", "", "| State | Evidence |", "|---|---|"]
    lines += [f"| {k} | {v.replace('|', '/')} |" for k, v in rows]
    return [*lines, ""]


def _change_history_row(state: dict[str, Any]) -> list[tuple[str, str]]:
    """v0.13: what the collected change history recorded, and for which services it is unknown."""
    sources = change_history_sources(state)
    if not sources:
        return []
    inc = state.get("incident") or {}
    queries = [
        q
        for q in inc.get("telemetry_queries") or []
        if q.get("connector") in CHANGE_KINDS and q.get("signal", "event") == "event"
    ]
    read = {q.get("service") for q in queries if q.get("status") != "error"}
    affected = list(dict.fromkeys([inc.get("service"), *(inc.get("affected_services") or [])]))
    unknown = [s for s in affected if s and s not in read]
    records = sorted(
        (e for e in (state.get("evidence") or {}).values() if e["kind"] in ("deployment", "config_change")),
        key=lambda e: str(e.get("observed_at") or ""),
    )
    shown = "; ".join(f"`{e['id']}` {_one_line(e['summary'], 110)}" for e in records[:4])
    text = (
        f"collected from {' and '.join(sources)} for {', '.join(sorted(s for s in read if s)) or 'no service'}: "
        + (f"{len(records)} change record(s): {shown}" if records else "no deployment recorded in the look-back")
        + " (recorded changes, not proof of cause"
        + (f"; change history of {', '.join(unknown)} is **unknown**" if unknown else "")
        + "; changes made outside these sources are not covered)"
    )
    return [("Change history", text)]


def _trace_row(state: dict[str, Any]) -> list[tuple[str, str]]:
    """v0.14: what the traces read from Tempo or Jaeger cover, and for which services they are unknown."""
    inc = state.get("incident") or {}
    queries = [q for q in inc.get("telemetry_queries") or [] if q.get("connector") in TRACE_KINDS]
    if not queries:
        return []
    sources = list(dict.fromkeys(PROVIDER_NAMES[str(q["connector"])] for q in queries))
    read = sorted({str(q.get("service")) for q in queries if q.get("status") != "error"})
    with_spans = sorted({str(q.get("service")) for q in queries if q.get("status") == "ok"})
    affected = list(dict.fromkeys([inc.get("service"), *(inc.get("affected_services") or [])]))
    unknown = [s for s in affected if s and s not in read]
    reads = sum(int((q.get("traces") or {}).get("traces_read") or 0) for q in queries)
    partial = any((q.get("traces") or {}).get("partial_spans") for q in queries)
    limited = any(q.get("truncated") for q in queries)
    ran = [q for q in queries if q.get("status") != "error"]
    froms = [str(q["traces"]["sample_from"]) for q in queries if (q.get("traces") or {}).get("sample_from")]
    tos = [str(q["traces"]["sample_to"]) for q in queries if (q.get("traces") or {}).get("sample_to")]
    anchored = any((q.get("traces") or {}).get("anchored_at") for q in queries)
    text = (
        f"read from {' and '.join(sources)} for {', '.join(read) or 'no service'}: "
        + (
            f"{reads} trace read(s) across {len(ran)} quer{'y' if len(ran) == 1 else 'ies'}, with spans of "
            f"{', '.join(with_spans)}"
            if with_spans
            else "no trace matched the templates in the window"
        )
        + " (a bounded sample of the matching requests"
        + (f"; the traces read start {_ts(min(froms))} to {_ts(max(tos))}" if froms and tos else "")
        + ("; half of each query's trace limit was read up to the incident time" if anchored else "")
        + ("; the trace or span limit was reached" if limited else "")
        + ("; some traces are partial" if partial else "")
        + (f"; traces of {', '.join(unknown)} are **unknown**" if unknown else "")
        + ")"
    )
    return [("Traces", text)]


def _via_note(inc: dict[str, Any]) -> str:
    """v0.14: one sentence when queries went through a Grafana datasource proxy (empty otherwise)."""
    queries = inc.get("telemetry_queries") or []
    proxied = [q for q in queries if (q.get("via") or {}).get("kind") == "grafana"]
    if not proxied:
        return ""
    names = list(dict.fromkeys(PROVIDER_NAMES.get(str(q.get("connector")), str(q.get("connector"))) for q in proxied))
    return (
        f" {' and '.join(names)} {'was' if len(names) == 1 else 'were'} queried through Grafana's datasource proxy "
        "with a service-account token."
    )


def _query_section(inc: dict[str, Any]) -> list[str]:
    """v0.6 provenance: every connector query behind the snapshot, as run."""
    queries = inc.get("telemetry_queries") or []
    if not queries:
        return []
    lines = [
        "## Telemetry queries (provenance)",
        "",
        "Evidence citations of the form `<connector>/<template>/<service>:entry|point|span|event N` refer to these "
        "queries.",
        "",
        "| Query | Source | Window (UTC) | Result | Query text |",
        "|---|---|---|---|---|",
    ]
    for q in queries:
        status = q.get("status")
        if status == "empty" and q.get("connector") == "azure_monitor":
            status = "no accessible matching records (access not independently verified)"
        if (q.get("aws") or {}).get("not_queried"):  # v0.11: never sent to AWS (no mapped resource)
            status = "not queried (no mapped resource)"
        if (q.get("changes") or {}).get("not_queried"):  # v0.13: nothing sent (no mapping in CHANGE_SOURCES_FILE)
            status = "not queried (no mapping)"
        res = f"{status}, {q.get('returned', 0)} record(s)" + (" (truncated)" if q.get("truncated") else "")
        step = f", step {q['step_seconds']} s" if q.get("step_seconds") else ""
        source = str(q.get("connector_name"))
        if str(q.get("connector")) not in PROVIDER_NAMES:  # v0.15 custom adapter
            source += " (custom adapter)"
        via = q.get("via") or {}
        if via.get("kind") == "grafana":  # v0.14 Grafana datasource proxy
            source += f" through Grafana (datasource `{via.get('datasource_uid')}`)"
        if q.get("site"):  # v0.9 Datadog: site and signal; a Log Explorer link when one was built
            source += f" ({q['site']}, {q.get('signal')})"
        elif q.get("workspace"):  # v0.10 Azure Monitor: workspace, signal and source tables
            source += f" (workspace {q['workspace']}, {q.get('signal')}, {', '.join(q.get('tables') or [])})"
        elif q.get("aws"):  # v0.11 AWS CloudWatch: region, signal, log groups and Logs Insights query ID
            aws = q["aws"]
            where = ", ".join(aws.get("log_groups") or []) or "GetMetricData"
            qid = f", query {aws['query_id']}" if aws.get("query_id") else ""
            source += f" ({aws.get('region')}, {q.get('signal')}, {where}{qid})"
        elif q.get("changes"):  # v0.13 change history: repository / environments / workflows or applications
            ch = q["changes"]
            scope = ch.get("repository") or ""
            for key in ("environments", "workflows", "applications"):
                if ch.get(key):
                    scope += (", " if scope else "") + ", ".join(ch[key])
            hours = ch.get("lookback_hours")
            back = f", look-back {hours:g} h" if isinstance(hours, int | float) else ""
            source += f" (change history, {scope or 'not mapped'}{back})"
        elif q.get("traces"):  # v0.14 Tempo / Jaeger: traces matched and read, the limits applied
            tr = q["traces"]
            slow = f", slow ≥ {tr['slow_span_ms']} ms" if tr.get("slow_span_ms") else ""
            span = (
                f", traces starting {_ts(tr['sample_from'])} to {_ts(tr['sample_to'])}"
                if tr.get("sample_from") and tr.get("sample_to")
                else ""
            )
            anchor = (
                f", {tr.get('read_before_incident', 0)} read up to the incident time" if tr.get("anchored_at") else ""
            )
            source += (
                f" (traces, {tr.get('traces_read', 0)} of {tr.get('matching_traces', 0)} matching trace(s) read, "
                f"≤ {tr.get('max_traces')} traces and {tr.get('max_spans')} spans per query{slow}{span}{anchor})"
            )
        link = f" [open]({q['link']})" if str(q.get("link") or "").startswith("https://") else ""
        lines.append(
            f"| `{q.get('id')}` | {source} | {_ts(q.get('start'))} to {_ts(q.get('end'))}{step} | "
            f"{res} | `{_one_line(str(q.get('query')), 160).replace('`', chr(39))}`{link} |"
        )
    lines.append("")
    return lines


def _datadog_next_steps(state: dict[str, Any], signals: list[str]) -> list[str]:
    """v0.9: follow-ups for a snapshot that includes Datadog, phrased for what it did and did not hold."""
    inc = state.get("incident") or {}
    svc = inc.get("service") or "the affected service"
    ev = list((state.get("evidence") or {}).values())
    kinds = {e["kind"] for e in ev}
    steps: list[str] = []
    services_with_metrics = {e.get("service") for e in ev if e["kind"] == "metric_anomaly"}
    coverage = (state.get("telemetry_coverage") or {}).get(svc) or {}
    if svc not in services_with_metrics and not coverage.get("metrics_ok"):
        steps.append(
            f"Add or select Datadog metric templates that measure errors and latency for {svc} (APM trace metrics "
            "use the span name of its integration); without them impact cannot be established."
        )
    if "log_pattern" not in kinds:
        steps.append(f"Check that Datadog indexes {svc} logs under the service tag for this window.")
    steps.append(
        "Review deployment and configuration-change history in your CD and config systems (or Datadog events and "
        "change tracking, which this snapshot does not collect): change correlation was not possible."
    )
    if "span" in signals:
        steps.append(
            "Open the failing traces in Datadog APM: the snapshot holds only indexed spans, so traces may be partial."
        )
    else:
        steps.append("Inspect traces for the failing requests in Datadog APM; no spans were collected.")
    steps.append(
        f"Check the current health of {svc} in Datadog: this analysis used a historical snapshot, not live state."
    )
    return steps


def _azure_next_steps(state: dict[str, Any], signals: list[str]) -> list[str]:
    """v0.10: follow-ups for an Azure Monitor snapshot, phrased for what it did and did not hold."""
    inc = state.get("incident") or {}
    svc = inc.get("service") or "the affected service"
    ev = list((state.get("evidence") or {}).values())
    kinds = {e["kind"] for e in ev}
    steps: list[str] = []
    services_with_metrics = {e.get("service") for e in ev if e["kind"] == "metric_anomaly"}
    coverage = (state.get("telemetry_coverage") or {}).get(svc) or {}
    if svc not in services_with_metrics and not coverage.get("metrics_ok"):
        steps.append(
            f"Select the request-rate, failure-ratio and p95-duration templates for {svc}, or check that its "
            "Application Insights role name (AppRoleName) matches; without them impact cannot be established."
        )
    if "log_pattern" not in kinds:
        steps.append(f"Check that {svc} sends traces and exceptions to this Log Analytics workspace for this window.")
    steps.append(
        "Review deployment and configuration-change history in your CD and config systems (or the Azure activity log "
        "and release annotations, which this snapshot does not collect): change correlation was not possible."
    )
    if "span" in signals:
        steps.append(
            "Open the failing operations in Application Insights (transaction search by OperationId): the snapshot "
            "holds a bounded, possibly sampled set of requests and dependencies, so operations may be partial."
        )
    else:
        steps.append("Inspect the failing requests and dependencies in Application Insights; none were collected.")
    steps.append(
        f"Check the current health of {svc} in Azure Monitor: this analysis used a historical snapshot, not live state."
    )
    return steps


def _cloudwatch_next_steps(state: dict[str, Any], signals: list[str]) -> list[str]:
    """v0.11: follow-ups for an AWS CloudWatch snapshot, phrased for what it did and did not hold."""
    inc = state.get("incident") or {}
    svc = inc.get("service") or "the affected service"
    ev = list((state.get("evidence") or {}).values())
    kinds = {e["kind"] for e in ev}
    steps: list[str] = []
    services_with_metrics = {e.get("service") for e in ev if e["kind"] == "metric_anomaly"}
    coverage = (state.get("telemetry_coverage") or {}).get(svc) or {}
    if svc not in services_with_metrics and not coverage.get("metrics_ok"):
        steps.append(
            f"Map the load balancer target group, ECS service, Lambda function or custom metrics of {svc} in "
            "CLOUDWATCH_RESOURCES_FILE and select their templates; without metrics impact cannot be established."
        )
    if "log_pattern" not in kinds:
        steps.append(f"Check that {svc} writes to the approved CloudWatch log groups in this region for this window.")
    steps.append(
        "Review deployment and configuration-change history in your CD and config systems (or AWS CloudTrail and "
        "AWS Config, which this snapshot does not collect): change correlation was not possible."
    )
    steps.append(
        "Open the cited log events in CloudWatch Logs Insights (the report lists each query's log groups and query "
        "ID; events carry their @ptr): the snapshot holds a bounded set of matching events."
    )
    steps.append(
        f"Check the current health of {svc} in CloudWatch: this analysis used a historical snapshot, not live state."
    )
    return steps


def _with_change_history(state: dict[str, Any], steps: list[str]) -> list[str]:
    """v0.13: when change history was collected, the 'review change history' step names what was and was not read."""
    sources = change_history_sources(state)
    if not sources:
        return steps
    n = sum(1 for e in (state.get("evidence") or {}).values() if e["kind"] == "deployment")
    step = (
        f"Review the {n} deployment record(s) collected from {' and '.join(sources)} against the anomaly onset: a "
        "change close to it is a suspect, not a proven cause. Configuration changed without a deployment, and services "
        "without readable change history, were not covered; check those in your configuration systems."
    )
    return [step if "change correlation was not possible" in s else s for s in steps]


def _connected_next_steps(state: dict[str, Any]) -> list[str]:
    return _with_change_history(state, _connected_steps(state))


def _connected_steps(state: dict[str, Any]) -> list[str]:
    inc = state.get("incident") or {}
    kinds_, signals_ = connected_sources(inc)
    if "datadog" in kinds_:
        return _datadog_next_steps(state, signals_)
    if "azure_monitor" in kinds_:
        return _azure_next_steps(state, signals_)
    if "cloudwatch" in kinds_:
        return _cloudwatch_next_steps(state, signals_)
    svc = inc.get("service") or "the affected service"
    ev = list((state.get("evidence") or {}).values())
    kinds = {e["kind"] for e in ev}
    steps: list[str] = []
    services_with_metrics = {e.get("service") for e in ev if e["kind"] == "metric_anomaly"}
    coverage = (state.get("telemetry_coverage") or {}).get(svc) or {}
    traces = [PROVIDER_NAMES[k] for k in kinds_ if k in TRACE_KINDS]  # v0.14: Tempo / Jaeger
    if svc not in services_with_metrics and not coverage.get("metrics_ok"):
        if traces and "prometheus" not in kinds_:
            steps.append(
                f"Add a metric source (for example Prometheus with error-ratio and p95-latency templates) for {svc}: "
                "the snapshot holds no metrics, so impact rests on the sampled traces alone."
            )
        else:
            steps.append(
                f"Add or select Prometheus templates that measure errors and latency for {svc} (error ratio, p95 "
                "latency); without them impact cannot be established."
            )
    if "log_pattern" not in kinds and (not traces or "loki" in kinds_):
        steps.append(f"Check that Loki holds {svc} logs under the configured service label for this window.")
    if traces:
        steps.append(
            "Review deployment and configuration-change history in your CD and config systems: change events are not "
            "part of the collected telemetry, so change correlation was not possible."
        )
        steps.append(
            f"Open the cited traces in {' or '.join(traces)} (the report lists each query's TraceQL or search): the "
            "snapshot holds a bounded sample of the matching requests, so other failing requests may look different."
        )
    else:
        steps.append(
            "Review deployment and configuration-change history in your CD and config systems: change events are not "
            "part of Loki/Prometheus telemetry, so change correlation was not possible."
        )
        steps.append("Inspect traces for the failing requests in your tracing backend; dependencies were not observed.")
    steps.append(
        f"Check the current health of {svc} in your own monitoring: this analysis used a historical snapshot, not "
        "live state."
    )
    return steps


def next_steps(state: dict[str, Any]) -> list[str]:
    """Deterministic follow-up investigation steps for a read-only analysis: what is missing and why."""
    inc = state.get("incident") or {}
    if is_connected(inc):
        return _connected_next_steps(state)
    svc = inc.get("service") or "the affected service"
    ev = list((state.get("evidence") or {}).values())
    kinds = {e["kind"] for e in ev}
    services_with_metrics = {e.get("service") for e in ev if e["kind"] == "metric_anomaly"}
    steps: list[str] = []
    coverage = (state.get("telemetry_coverage") or {}).get(svc) or {}
    if svc not in services_with_metrics and not coverage.get("metrics_ok"):
        steps.append(
            f"Export error-rate and latency metrics for {svc} covering at least an hour before and after the incident "
            "(CSV with timestamp, service and one column per metric); without them impact cannot be established."
        )
    if "log_pattern" not in kinds:
        steps.append(f"Upload WARN/ERROR application logs for {svc} from the incident window.")
    if not kinds & {"deployment", "config_change"}:
        steps.append(
            "Upload the deployment and configuration-change history for the window (JSON or CSV events with timestamp, "
            "service and type); change correlation was not possible without it."
        )
    calls = state.get("tool_calls") or []
    if any(c.get("tool") == "get_service_dependencies" and c.get("status") != "ok" for c in calls) or not any(
        c.get("tool") == "get_service_dependencies" for c in calls
    ):
        steps.append("Upload traces (OTLP/JSON) to show which downstream calls fail; dependencies were not observed.")
    rca = state.get("rca") or {}
    hyps = rca.get("hypotheses") or []
    if hyps:
        cited = [e for e in ev if e["id"] in set(hyps[0].get("supporting_evidence_ids") or [])]
        changes = [e for e in cited if e["kind"] in ("deployment", "config_change")]
        for c in changes[:1]:
            steps.append(
                f"Confirm or rule out the change behind the top hypothesis ({_one_line(c['summary'], 140)}): compare "
                "error rates before and after it, or check whether a rollback is possible in your environment."
            )
    steps.append(
        f"Check the current health of {svc} in your own monitoring: this analysis saw only the uploaded files, "
        "not live state."
    )
    return steps


def _uploaded_sections(state: dict[str, Any], rca: dict[str, Any], ev: dict[str, Any]) -> list[str]:
    lines = ["## Suggested remediation (not executed)", ""]
    suggested = state.get("suggested_remediation") or []
    if suggested:
        lines += [
            "These steps passed the same evidence checks used for sandbox plans. They are suggestions for a human "
            "to review and carry out in the real environment; OpsPilot did not and cannot execute them.",
            "",
            "| Step | Action | Parameters | Rationale |",
            "|---|---|---|---|",
        ]
        lines += [
            f"| {p.get('step')} | `{p['action_type']}` | {_one_line(str(p['parameters']), 80)} | "
            f"{_one_line(str(p.get('rationale') or ''), 140)} |"
            for p in suggested
        ]
        lines.append("")
        for p in suggested:  # v0.10: what the step would not address under the leading hypothesis
            lines += [f"> ⚠ Step {p.get('step')} (`{p['action_type']}`): {w}" for w in p.get("limitations") or []]
        if any(p.get("limitations") for p in suggested):
            lines.append("")
    else:
        lines.append(
            f"- No remediation step was supported well enough by the {_evidence_words(state.get('incident'))} "
            "to suggest."
        )
    for r in state.get("rejected_proposals") or []:
        lines.append(
            f"- Not suggested: model proposal `{r['proposal'].get('action_type')}` "
            f"({r.get('category') or 'invalid'}): {r['reason']}"
        )
    lines += ["", "## Recommended next investigation steps", ""]
    lines += [f"- {g}" for g in rca.get("evidence_gaps") or []]
    lines += [f"- {s}" for s in next_steps(state)]
    lines.append("")
    return lines


def _trailer(state: dict[str, Any], rca: dict[str, Any], ev: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if rca.get("evidence_gaps") and not is_read_only(state.get("incident")):
        lines += ["## Evidence gaps", ""] + [f"- {g}" for g in rca["evidence_gaps"]] + [""]
    tool_errors = [e for e in ev.values() if e["kind"] == "tool_error"]
    if tool_errors:
        lines += ["## Tool failures during the investigation", ""] + [f"- {e['summary']}" for e in tool_errors] + [""]

    cited = [e for e in ev.values() if e.get("citation")]
    if cited:
        lines += ["## Knowledge sources", ""]
        seen: set[str] = set()
        for e in sorted(cited, key=lambda e: -e["relevance"]):
            c = e["citation"]
            if c["chunk_id"] in seen:
                continue
            seen.add(c["chunk_id"])
            status = e["data"].get("doc_status")
            snapshot = (
                f", v{c['document_version']}, sha256 `{c['passage_sha256'][:12]}`" if c.get("passage_sha256") else ""
            )
            lines.append(
                f"- `{e['id']}` {c['title']} > {c['heading_path']} (`{c['source_uri']}`, chunk "
                f"`{c['chunk_id'][:8]}`{snapshot})" + (f" — **{status}**" if status and status != "current" else "")
            )
        lines.append("")

    tc, lc = state.get("tool_calls") or [], state.get("llm_calls") or []
    lines += [
        "## Investigation trace",
        "",
        f"- Tool calls: {len(tc)} ({sum(1 for t in tc if t['status'] != 'ok')} non-ok), "
        f"total tool latency {sum(t['latency_ms'] for t in tc) / 1000:.1f}s",
        f"- LLM calls: {len(lc)}, total {sum(c['latency_ms'] for c in lc) / 1000:.1f}s, "
        f"tokens in/out {sum(c.get('prompt_tokens') or 0 for c in lc)}/"
        f"{sum(c.get('completion_tokens') or 0 for c in lc)}",
        f"- Evidence items: {len(ev)}; rounds: {state.get('rounds', 0) + (1 if rca else 0)}",
    ]
    for err in state.get("errors") or []:
        lines.append(f"- Error [{err['error_class']}] in {err['node']}: {err['message'][:200]}")
    return lines
