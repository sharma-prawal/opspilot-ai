# Agent Workflows

The investigation is a LangGraph `StateGraph` compiled with `AsyncPostgresSaver`.
Implementation: `packages/agents/opspilot_agents/graph.py`.

## Graph

```mermaid
stateDiagram-v2
  [*] --> intake
  intake --> plan
  plan --> dispatch
  dispatch --> telemetry: next task = telemetry
  dispatch --> dependencies: next task = dependencies
  dispatch --> changes: next task = changes
  dispatch --> knowledge: next task = knowledge
  dispatch --> rca: queue empty or budget exhausted
  telemetry --> dispatch
  dependencies --> dispatch
  changes --> dispatch
  knowledge --> dispatch
  rca --> followup: low confidence and gaps and rounds left
  followup --> dispatch
  rca --> propose: model proposed a plan
  rca --> report: empty plan (no action / escalate)
  rca --> failed: RCA could not be produced
  propose --> await_approval: >=1 step passed validation
  propose --> report: all steps blocked by safety gates
  await_approval --> execute: approved (signed token)
  await_approval --> report: rejected / expired
  execute --> advance: step succeeded and more steps
  advance --> await_approval: next step needs its own approval
  execute --> verify: last step done or a step failed
  verify --> report
  report --> [*]
  failed --> [*]
```

## Agents and responsibilities

| Node | Role | LLM? | Tools |
|---|---|---|---|
| `intake` | Load incident, establish time window | no | `get_incident` |
| `plan` | **Supervisor**: classify incident, choose capabilities and order | yes (1 call) | — |
| `dispatch` | Router: pop next task from queue; enforce budgets | no | — |
| `telemetry` | **Telemetry agent**: discovers the service's metrics, unit-aware bidirectional shift detection (with recovered flag), log clustering, health; records tool outages as evidence gaps | no | `list_service_metrics`, `query_metrics`, `search_logs`, `get_service_health` |
| `changes` | **Change agent**: deployments/config changes, temporal correlation scoring | no | `list_recent_deployments`, `get_config_changes` |
| `dependencies` | Runtime config, downstream health, datastore capacity, queue state | no | `get_service_dependencies`, `get_service_config`, `get_service_health`, `get_datastore_status`, `inspect_queue` |
| `knowledge` | **Knowledge agent**: hybrid retrieval over runbooks and past incidents, cited chunks | no | `search_runbooks`, `get_historical_incidents` |
| `rca` | **RCA agent**: ranked hypotheses, evidence gaps, follow-ups, explicit `decision` (remediate / no_action_needed / escalate), remediation choice. Prompt leads with a deterministic evidence digest (`synthesis.py`); the JSON schema restricts cited evidence IDs and plan identifiers to observed values (v0.4) | yes (1 call per round) | — |
| `followup` | Translate LLM-requested follow-ups into queued tasks (bounded rounds) | no | — |
| `propose` | Validate each plan step against evidence and safety gates; canonical order; derive stable action IDs | no | — |
| `await_approval` | `interrupt()` with the exact action; validate the resume payload | no | — |
| `execute` / `advance` | Execute one approved step; advance to the next step (which needs its own approval) | no | `execute_remediation` (action server) |
| `verify` | Every required recovery condition in the observed scope passes (see "Recovery verification") | no | `query_metrics`, `get_service_health`, postcondition reads |
| `report` | Deterministic outcome + escalation; render RCA markdown from state | no | — |

Deterministic analysis runs as plain code — the LLM is used where judgement is needed
(classification/planning and hypothesis ranking/remediation choice), not to re-describe numbers.

## Evidence-driven routing (not a fixed sequence)

The supervisor's plan seeds a task queue (which capabilities run). Two capabilities are policy-mandated
and recorded in `plan.notes` when the model omits them: `telemetry` on the alerting service, and
`knowledge` (hypotheses must be grounded in retrieved runbooks/incidents — added after the evaluation
showed the model sometimes dropping it). `dispatch` schedules queued tasks by data dependency —
telemetry → dependencies → changes → knowledge — because each consumes what the previous found
(onset time → related services → change correlation → informed retrieval queries).

Nodes may **append** tasks based on what they found:

- `telemetry` on the affected service finds error signatures naming a downstream dependency
  (e.g. `ledger`, `relation`, `connection pool`) → enqueue `dependencies`.
- `changes` finds a high-correlation change on a *different* service than the one under
  investigation → enqueue `telemetry` scoped to that service.
- `rca` returns `followups` (enum) with confidence below `RCA_CONFIDENCE_THRESHOLD`
  → `followup` enqueues those capabilities, at most `MAX_INVESTIGATION_ROUNDS` times.

Tasks are de-duplicated by `(capability, service)` so the graph cannot loop on the same work.

## State

`InvestigationState` (`state.py`) is a `TypedDict` of JSON-compatible values so checkpoints
deserialize under `LANGGRAPH_STRICT_MSGPACK=true`. Pydantic models in
`opspilot_shared.domain` validate every value on the way in and out of nodes.

| Key | Reducer | Contents |
|---|---|---|
| `incident` | replace | incident snapshot |
| `window` | replace | analysis window (start/end/onset) |
| `classification`, `plan` | replace | supervisor output |
| `task_queue`, `completed_tasks` | replace | routing state |
| `evidence` | merge by ID | `Evidence` items |
| `observations` | append | agent findings referencing evidence IDs |
| `tool_calls`, `llm_calls` | append | invocation records (latency, status, tokens) |
| `hypotheses`, `rca` | replace | RCA output after validation |
| `proposed_action`, `approval` | replace | remediation lifecycle |
| `remediation_result`, `verification` | replace | outcome |
| `budget` | replace | counters vs limits |
| `status`, `errors` | replace / append | lifecycle + structured errors |

## Bounds and policies

| Policy | Default | Setting |
|---|---|---|
| Max tool calls per investigation | 40 | `AGENT_MAX_TOOL_CALLS` |
| Max LLM calls per investigation | 6 | `AGENT_MAX_LLM_CALLS` |
| Max RCA rounds | 2 | `AGENT_MAX_ROUNDS` |
| Tool timeout | 20 s | `TOOL_TIMEOUT_SECONDS` |
| LLM timeout | 180 s | `LLM_TIMEOUT_SECONDS` |
| Node retry | 2 attempts on transient errors | LangGraph `RetryPolicy` |
| LLM structured-output retries | 2 | `LLM_MAX_RETRIES` |

## Human-in-the-loop

`await_approval` calls `interrupt(payload)` where payload carries the action ID, type,
parameters and parameter hash. LangGraph re-executes the node on resume, so the node is
side-effect free; persistence of the action request happens in the runner (idempotent upsert), which also writes the
partial result (classification, plan, RCA, proposal) so the reviewer sees the hypotheses before deciding.
The resume value must reference the same action ID and parameter hash or the node raises
`ApprovalMismatch`, failing closed.

## Durability

- Thread ID = investigation ID. Checkpoints are written after every super-step.
- Decisions are delivered through a transactional outbox (`ops.workflow_commands`, written in the decision's
  transaction) by a claim-based dispatcher. Delivery is at least once; exactly-once *effects* come from
  idempotency. The approval token is minted at delivery and never stored. Start-up reconciliation and a 15 s
  sweep redeliver, finalise or interrupt runs whose process died (C0 H3).
- Execution ownership is a DB lease (`run_owner`, `run_lease_until`) renewed while a segment runs, so two API
  processes cannot run one workflow. A resume command re-checks the pause after taking the lease (C0 G).
- **Lease fencing (C0-F2).** A renewal that finds another owner (or cannot renew before expiry) cancels the
  segment; every runner write re-checks ownership under a row lock, so a stale owner that resumes after a
  takeover records nothing. The checkpointer's own writes are not fenced; effects stay idempotent per action ID.
- **Atomic admission (C0-F2).** `start` reserves an admission slot synchronously before writing, creates the row
  with this process's lease, and hands the reservation to `submit` (no second capacity check). A refused start
  writes nothing; a failed transaction releases its slot; in-process duplicate starts are single-flighted (409).
  Accepted work whose dispatch failed, or whose process died before running it (`queued`, no checkpoint), is
  re-dispatched by the sweep once its lease has expired or was released (NULL leases are now swept). Runs that had
  started become `interrupted` for an explicit operator resume, as before. No DB transaction spans model inference.
- Restart: any run in a non-terminal state can be continued with `graph.ainvoke(None, config)`
  (exposed as `POST /api/v1/investigations/{id}/resume`).
- `tests/integration/test_checkpoint_resume.py` builds a graph, runs it to the interrupt, discards
  the graph and the connection pool, rebuilds both, and resumes from Postgres.

## Remediation plans and safety gates

The RCA model returns an explicit `decision` and an ordered plan of 0–4 catalogue steps. Since v0.4 the RCA
prompt starts with `investigation_facts` — impact state, changes ranked by correlation, error attribution to
dependencies, queue state and missing evidence, computed in code by `synthesis.py` from the same evidence and
thresholds the gates use — and the per-investigation JSON schema (`prompts.rca_schema`) only admits evidence IDs,
deployment ids, services, queues and error codes that were actually observed. These shape what the model can
propose; they do not replace any gate below. `propose` admits a step only if it passes
generic, evidence-based rules (`packages/agents/opspilot_agents/remediation.py`); none of them names a
scenario:

| Gate | Rule |
|---|---|
| Impact | Tri-state and computed, not model-reported (C0 H2). `ongoing` needs affirmative evidence (an unrecovered anomaly, or unhealthy status). `recovered` needs complete core metrics with ≥ 20 points and healthy status. Anything missing, failed, insufficient or conflicting is `unknown`, which blocks proposals (`insufficient_evidence`) |
| Evidence | Deployment IDs, services, queues and error codes must appear in collected evidence |
| Correlation | A rollback target must correlate with the onset (≥ 0.3) |
| Ambiguity | Refuse a rollback when another change is within 0.15 correlation (≥ 0.5): a human must discriminate |
| Causal consistency | Refuse reverting X when ≥ 80% of X's errors blame a different, unhealthy, unchanged dependency |
| Capacity | Pool changes must keep replicas × pool + other clients ≤ 90% of usable datastore connections, ≤ 2× per step, and capacity evidence must exist |
| Abnormality | Restart / pause targets must themselves show abnormal evidence |
| Shape | Canonical containment → resolution → recovery; restart/pool-scale dropped when the plan reverts the cause; a paused consumer is always resumed (policy-added step, separately approved) |

Rejected steps are recorded with a category (`invalid`, `unsafe`, `insufficient_evidence`, `unwarranted`,
`withheld_uncertain`).

### Uncertainty policy (C0 F)

After the gates, a valid plan is **withheld** (`withheld_uncertain`) when:
- no hypothesis exists;
- the top confidence is below `confidence_threshold` (0.6);
- the RCA requests escalation;
- the top two hypotheses are within `ambiguity_margin` (0.1) and share no supporting evidence;
- a tool or model budget was exhausted.

An explicit escalation yields `escalated`; any other withheld plan yields `inconclusive`. There is no operator
override in this phase.

## Recovery verification (C0 H4, C0-F1, C0-G1)

Invariant: an incident is never `mitigated` unless every required recovery condition has affirmative, sufficient,
fresh supporting evidence. Missing, unknown, unsupported, stale or failed telemetry is never treated as healthy.
`verify` enumerates *every* required condition first (`verification.required_conditions`, a pure function of the
recorded state), then checks them or reports `not_checked` against an explicit budget (`max_verification_checks`,
default 16, and the remaining tool budget). The result is `recovered` / `not_recovered` / `incomplete` with
`verdict` VERIFIED / FAILED / INCOMPLETE. For C0-G records `determine_outcome` **re-derives** the required
conditions from the state and reports `mitigated` only if each one has a passed check, so incomplete condition
generation also fails closed.

- **Initial health (C0-G1)** of each observed service is HEALTHY / UNHEALTHY / UNKNOWN, resolved across *all*
  observations: health reads, health snapshots embedded in dependency edges, and failing unrecovered anomalies
  (persistent-failure evidence). Unhealthy wins over a conflicting healthy read (the conflict is recorded). The
  record's `services` map gives each in-scope service's reasons, initial and current health.
- **Scope** is derived from the observed incident, recorded per service with its reasons: the alerting service;
  every executed step's target (and the consumer of a quarantined queue); every dependency whose *resolved*
  initial state is unhealthy on a call path from a service in scope (transitively; a missing or stale edge snapshot
  cannot hide independent evidence, C0-G1); every other service known to be unhealthy (`known_unhealthy`: no
  known failure disappears because ranking, top-k or citations left it out); and services the top hypothesis
  cites. Citations can only add services. Anomalies that are not failures (healthy direction, informational) are
  listed in `excluded`/`informational` with a reason.
- **Metric conditions:** every in-scope unrecovered anomaly that moved in its metric's unhealthy direction.
  - The acceptable range is a quarter of the excursion, capped by a metric-specific residual limit (e.g. 5xx
    ratio ≤ baseline + 1 point; p95 ≤ baseline + max(100 ms, 50%)), so "improved" is not "recovered".
  - Higher-is-bad metrics pass below baseline; lower-is-bad metrics may overshoot (a backlog drain is healthy).
  - Unknown metrics use a two-sided band and fail on opposite-direction excursions.
  - Load and config metrics are informational only.
- **Health conditions (C0-G1):** the alerting service, every action target, every affected dependency and every
  known-unhealthy service must be observed `healthy` *after* the action, whatever its initial state (an initially
  unknown service needs positive health exactly like an unhealthy one). A cited service with only healthy/unknown
  observations is not required. Unhealthy afterwards fails (also when its metrics look quiet); missing, untimestamped
  or stale (older than the action) health is `unknown`.
- **Postconditions:** rollback applied, pool size applied, no unquarantined failing messages, consumer running.
- **Baseline sufficiency (C0-G1):** a required metric whose *initial* read failed or had too few points, or a missing
  metric catalogue, is an unverifiable signal (`unknown`); if no in-scope service had any observed failure before the
  action, a healthy-looking snapshot cannot confirm recovery (`unknown`). Both make verification INCOMPLETE.
- Each check links to its anomaly/health evidence and its tool call; missing telemetry is `unknown`, never passed.

## Uploaded-evidence investigations (v0.5)

The same graph runs for incidents created from uploaded files. `get_incident` returns `evidence_source: "upload"`,
the declared `affected_services` and the dataset ID as `environment_id`; `EvidenceRouter` answers operational
tools from the stored records (server `opspilot-uploaded-evidence`) and sends knowledge tools to the MCP read
server. Differences, all gated on `evidence_source` (D103–D107):

- `plan` adds telemetry tasks for declared affected services; `telemetry` also examines metric names outside the
  built-in priority list; evidence keeps `source_ref` / `sources` (file and line/row).
- Health, configuration, datastore and queue tools report "not available"; impact is therefore `ongoing` only when
  an uploaded metric shows an unrecovered anomaly, otherwise `unknown`.
- The RCA prompt adds a note that live state is unavailable and any plan is advisory.
- `propose` validates the model's plan with the usual gates and stores it as `suggested_remediation`;
  `proposed_action` stays empty, so the graph goes straight to `report`. `await_approval` and `execute` refuse.
- Outcomes: `analysis_complete` (top hypothesis at or above the confidence threshold, nothing withheld) or
  `analysis_inconclusive`. The report adds "Suggested remediation (not executed)" and "Recommended next
  investigation steps" (model evidence gaps plus deterministic gaps: missing metrics, logs, change history, traces).

## Connected-telemetry investigations (v0.6)

Incidents created from a Loki/Prometheus snapshot (`evidence_source: "connector"`) take the same read-only path as
uploads (`is_read_only`, D113):

- The same provider answers from the stored snapshot, under the server name `opspilot-connected-telemetry`. It never
  calls the backend.
- `list_recent_deployments` and `get_config_changes` report "not available": change history is not part of
  Loki/Prometheus.
- `search_logs`, `query_metrics` and `list_service_metrics` report "not available" for a service whose queries
  failed (D112).
- Health, configuration, datastore and queue tools say the data is a historical snapshot.
- The RCA prompt adds the connected-telemetry note.
- The report adds a connected banner, a "Telemetry queries (provenance)" table and connector-specific next steps.
  Outcomes are `analysis_complete` / `analysis_inconclusive`.

**Datadog snapshots (v0.9, D119–D124)** take the same path, with these differences:

- `get_service_dependencies` answers from the returned APM span parent/child pairs (`observed_call`). It reports
  "not available" for a service whose span queries failed, and "not observed" when they returned nothing.
- `search_logs` also returns error spans as derived entries, as it does for uploaded traces.
- The prompt note names the signals actually collected and warns that indexed traces may be partial.
- The report banner, provenance table (site, signal, Log Explorer link) and next steps name Datadog.
- Loki/Prometheus prompt notes and report banners are unchanged.

**Azure Monitor snapshots (v0.10, D128–D136)** take the same path as Datadog snapshots:

- Application Insights requests and dependencies are spans: `OperationId` is the trace, `Id` the span, `ParentId` the
  parent. `get_service_dependencies` reports an edge only when a dependency's child request belongs to another
  `AppRoleName`; a dependency `Target` without its own telemetry (a database, an external API) is never an observed
  service.
- The prompt note names the signals collected and adds the Azure limits: sampling (`ItemCount`), partial correlation
  (`parent_missing`), absent dependency records or exceptions are not evidence of absence, KQL metric bins without
  records are absent rather than zero.
- The report banner, provenance table (workspace, signal, source tables), *Evidence coverage* (partial, truncated and
  sampled queries) and next steps name Azure Monitor. Change history stays unknown (D125).
- For every uploaded or connected incident, a truncated WARN+ log search (300 entries, newest first) marks its log
  patterns `search_truncated` and words their times as "earliest returned"; the report timeline does not call them
  the first error (D134). Simulator incidents are unchanged.
- Read-only RCAs are annotated, never edited (D135): the report separates observed facts, evidence-supported
  hypotheses, verified conclusions (none) and unknowns; `claims.py` notes certainty claims, deployment or
  configuration-change wording that rests on log observations, "ongoing" (end of the evidence window, not live state)
  and restart suggestions under a configuration hypothesis. Empty Azure queries are *no accessible matching records*
  (D136).
- One exception edits a value (D199, v0.19): a hypothesis whose title's cause part (effects, datastores and the
  alerting service set aside) names only services with none of their own telemetry in the evidence is capped at
  confidence 0.6. The model's value is kept as `model_confidence`, a claim
  limitation explains it, the report heading shows both, and hypotheses are re-ranked.

**AWS CloudWatch snapshots (v0.11, D137–D143)** take the same path; there is no CloudWatch-specific graph or agent:

- Logs Insights events are log records attributed to a service by the operator's log-group mapping (or a recorded
  `service_field`); metric records carry the AWS statistic, period and dimensions. There are no spans, so
  `get_service_dependencies` reports dependencies as not available.
- The prompt note names the signals collected and adds the CloudWatch limits: mapping-based attribution, approved log
  groups only (an empty template is not evidence of absence elsewhere), partial/truncated queries are incomplete,
  periods without datapoints are absent rather than zero, unmapped resources were not observed.
- The report banner, provenance table (region, signal, log groups, Logs Insights query ID), *Evidence coverage* (with
  "not queried (no mapped CloudWatch resource)") and next steps name CloudWatch, CloudTrail and AWS Config. Change
  history stays unknown (D125); start-up/version/configuration lines are change indicators, not history (D135).
- AWS is never contacted during the investigation; no AWS action tool exists.
- Log patterns group repeated lines whose only difference is a request/trace/correlation ID value or an X-Ray trace ID
  (all connected and uploaded evidence; simulator log messages carry no such fields and cluster identically). Observed
  start-up/configuration lines are shown by their recorded message with their source reference (D144).

**Evidence states (all connected snapshots, D125).**

- The telemetry agent also reads INFO lifecycle lines (version, start-up, configuration) as change observations
  (`ev-chg-…`).
- When change history is unknown, the digest lists them as possible change events.
- `claims.check_hypotheses` flags any hypothesis or summary claiming that no change occurred
  (`evidence_warnings`).
- The report adds an *Evidence coverage* table: observed, contradicting, searched-none-found, not collected.

## Outcomes

`report` classifies every run deterministically: `mitigated`, `not_recovered`, `verification_incomplete`,
`remediation_failed`, `remediation_rejected`, `approval_expired`, `no_action_required`, `impact_unknown`,
`proposal_blocked`, `escalated`, `inconclusive`, `no_action_proposed`, `failed`. An explicit escalation request
always takes precedence over `no_action_required`. All except `mitigated` and `no_action_required` set
`escalate=true` and render an Escalation section. The incident becomes `mitigated` / `resolved` /
stays `open` accordingly.

## Resilience

- MCP sessions are owned by a supervisor task (`SupervisedMcpGateway`): transport failures trigger bounded
  reconnection with backoff and one retry of the call (safe: reads are idempotent, execution is idempotent per
  action ID); exhaustion fails fast and readiness turns red.
- Approval requests expire (`APPROVAL_REQUEST_TTL_SECONDS`): refused at decision time and swept every 60 s;
  the run resumes into the report with outcome `approval_expired`.
