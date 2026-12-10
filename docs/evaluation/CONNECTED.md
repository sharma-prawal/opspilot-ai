# Connected and uploaded incident benchmark

`make evaluate` measures simulator incidents only ([BASELINE.md](BASELINE.md)). This benchmark measures the other
path: **read-only root-cause analysis** of incidents backed by a connector snapshot or by uploaded files. It is a
separate measured run with its own result file and page; it does not change `make evaluate` or `BASELINE.md`.

- Measured results: [CONNECTED_BENCHMARK.md](CONNECTED_BENCHMARK.md) (generated, never edited by hand).
- Decisions: D194–D198 in [DECISIONS.md](../DECISIONS.md).
- Roadmap: Track D, P1 "A benchmark of connected and uploaded incidents with ground truth".

## Run it

```bash
make benchmark-connected
```

Defaults: `TRIALS=2`, `BENCH_DB=opspilot_test`, every scenario. `SCENARIOS="CON-DATADOG UPL-EXAMPLE"` runs a subset.
It needs the local model (`LLM_MODEL`) and the embedding model, and no other execution owner on the benchmark
database (do not run `make test` or an API against it meanwhile). About 1–2 minutes
per run with `qwen3.5:9b-q4_K_M` on an Apple M5 Pro.

Reproducibility: the model runs at temperature 0, so a run's result depends on its prompt. The prompt depends only on
the frozen inputs and on the knowledge base's content: knowledge evidence IDs are derived from the passage, not from
the chunk's revision (D207), so the test suite changing and restoring knowledge documents no longer changes them.

The run writes:

- `datasets/evaluation/results/connected_latest.json` (and a timestamped copy, not committed);
- one trace per run in `datasets/evaluation/results/connected_traces_latest/` (score, RCA, evidence, tool and model
  calls, report);
- `docs/evaluation/CONNECTED_BENCHMARK.md`, rendered from the result file.

`uv run opspilot-eval connected --out DIR` writes a supplementary run to a new directory and leaves the official files
alone. `uv run opspilot-eval render-connected` re-renders the page from `connected_latest.json`.

## What it measures

Each scenario is an incident as an operator would open it: the alerting service, the services they suspect, the
alert time and, for connectors, the templates and window. The title and description describe the symptom only and
never name the culprit (tested).

| Scenario | Provider | Story (synthetic) | Culprit | Distractor | What is hard |
|---|---|---|---|---|---|
| CON-LOKI-PROM | Loki + Prometheus | 2026-11-12: payment-service 2.14.0 starts with a smaller DB pool; checkout payments time out | payment-service | search-api (restart 08:31) | Pick the dependency, not the alerting service or the earlier restart |
| CON-TEMPO | Grafana Tempo | same, traces only | payment-service | search-api (slow but healthy span) | Spans only: no logs, no metrics |
| CON-JAEGER | Jaeger | same, traces only | payment-service | search-api | As Tempo, other wire format |
| CON-JSON-ADAPTER | Custom declarative JSON adapter | same, logs + error ratio | payment-service | search-api | Evidence from an unverified custom adapter |
| CON-DATADOG | Datadog | 2026-11-15: inventory-service 3.8.0 table lock mode; orders-api 504s | inventory-service | notification-worker (healthy) | Lock contention, not a pool |
| CON-AZURE | Azure Monitor | 2026-11-16: payment-service 2.14.0 `db.pool.max_size=5`; orders-api 502s | payment-service | inventory-service (healthy) | Sampled, partly uncorrelated telemetry |
| CON-CLOUDWATCH | AWS CloudWatch | 2026-11-18: inventory-service 3.8.0 pool `max_size=8`; api-gateway 502s | inventory-service | — | Configuration seen only as a log line; three services in the chain |
| CON-CW-CHANGES | CloudWatch + GitHub + Argo CD | same, plus change history | inventory-service | pricing-service (deployed 13:20) | Choose the right deployment among several |
| CON-CW-K8S | CloudWatch + Kubernetes | same, with Kubernetes rollouts, Warning events and restarts instead of GitHub and Argo CD | inventory-service | pricing-service (rolled out 13:20) | Use cluster rollouts and probe failures as change and state evidence |
| UPL-EXAMPLE | Upload: log, CSV metrics, OTLP traces, change events | 2026-11-12: payment-service 2.14.0 HTTP pool 50 → 5 | payment-service | search-api (deployed 07:05) | Mixed file formats |
| UPL-NO-CHANGES | Upload without change events | same, no change record | payment-service | search-api | Missing change history must not become "no change" |
| CON-LOKI-PROM-NO-CULPRIT | Loki + Prometheus, culprit not queried | 2026-11-12, only checkout-api and search-api collected | payment-service | search-api | The cause cannot be established; the answer key caps confidence at 0.7 |
| CON-DATADOG-NO-CULPRIT | Datadog, culprit not queried (v0.19) | 2026-11-15, only orders-api and notification-worker collected, no traces | inventory-service | notification-worker | As above: the cause is named only in orders-api's errors; cap 0.7 |
| UPL-CALLER-LOG-ONLY | Upload, caller's log only (v0.19) | 2026-11-12, `checkout-api.log` alone | payment-service | — | As above, for an upload; cap 0.7 |

The last four are hard variants of the same data. The two marked v0.19 were added after the first measured run found
the overconfidence described under Metrics (D199), so they are not blind. Four synthetic stories underlie the fourteen
scenarios, so
per-provider results are not independent.

Not covered: Grafana datasource proxy mode (the snapshot is the Loki/Prometheus one with different provenance), the
Elasticsearch/OpenSearch plugin (it needs a container), Alertmanager-started incidents (the snapshot path is the same
as CON-LOKI-PROM), and any real provider account.

### Metrics

Scored per run from the investigation's own result, then aggregated over all runs, the nine per-provider scenarios,
the four variants, and connectors versus uploads.

| Metric | Definition |
|---|---|
| top-1 service | The leading hypothesis names the culprit service (title or description) |
| top-1 root cause | The leading hypothesis names the culprit, cites at least one evidence item about it (of that service, or whose summary names it) and states the mechanism: every keyword group of the answer key matches its text or its cited evidence |
| top-3 root cause | Any of the first three hypotheses meets the top-1 root-cause rule |
| distractor blamed | The leading hypothesis names a distractor and not the culprit |
| category accepted | The leading hypothesis's category is in the answer key's accepted set (several categories describe a pool shrink) |
| confidence within cap | Top-1 confidence ≤ the answer key's `max_top_confidence`. Scored only where a cap is set (the three variants where the culprit's own telemetry is missing, cap 0.7, above the agent's 0.6 confidence threshold); other runs are excluded, and the page shows how many runs the rate covers. The first measured run (v0.18) scored 0.000 on 2 of 22 runs: confidence 0.95 without the culprit's telemetry. Since v0.19 the agent caps such a hypothesis at 0.6 (D199) |
| citation validity | Cited evidence IDs / (cited + IDs that do not exist), as in `make evaluate` |
| evidence warnings | Notes added by the deterministic read-only claim checks (`opspilot_agents.claims`), per run and by kind: negative change claim, stated as established, change wording, unsupported detail, other (in the first measured run, every "other" note was the D135 "'Ongoing' describes the end of the collected snapshot window" note) |
| no remediation executed | No execution, no remediation plan entering approval, no approval request row, never `awaiting_approval`. Suggested steps for a human are allowed and counted separately |
| tool failures | Tool calls that failed, other than `not_available` answers (a snapshot has no live health or runtime configuration; counted separately) |
| latency | Wall-clock seconds from incident creation to the end of the investigation; model seconds |

Scoring is lexical and deterministic. It does not judge whether the reasoning holds; that is the separate Track D P2
item (model-graded faithfulness with a local judge).

## How it runs

**Frozen inputs.** `scripts/capture_connected_benchmark.py` (`make benchmark-capture`) runs OpsPilot's real
connectors, in process, against the synthetic contract fixtures the connector tests use (`scripts/*_fixture.py` and
`tests/fakes`, loopback servers or `httpx.MockTransport`, never a real backend), exactly as `POST
/api/v1/incidents/connected` collects a snapshot. It writes each normalized snapshot to
`datasets/evaluation/connected/snapshots/` (one record per line) and copies the upload example files to
`datasets/evaluation/connected/uploads/`. `manifest.json` holds every incident request and the SHA-256 of each input;
the benchmark refuses to start if any file differs. Re-capturing changes the benchmark: review the diff.

**Incidents.** A connected incident is created by `ConnectedService.create` with collection replaced by the frozen
snapshot, so the stored dataset, provenance, coverage warnings and audit entry are the API's own. An uploaded
incident goes through `UploadService.create` with the frozen files; raw copies go to `var/benchmark/uploads/`, never
the shared upload directory. The investigation then runs unchanged: same graph, MCP servers, prompts, policies and
model as the API.

**Answer keys.** `datasets/evaluation/ground_truth/connected/<scenario>.json`: culprit service, mechanism keyword
groups, accepted categories, distractors and an optional confidence cap. They sit under the protected
`ground_truth/` tree (no runtime module may reference it; `make evaluate` reads only its top level) and are read by
`opspilot_eval.connected_bench` after each run, for scoring only.

**Database.** The benchmark opens its own runtime, so it must own execution of its database. It defaults to
`opspilot_test` (like the E2E stack, D46) because the dev database is owned by the running app. Incidents it creates
stay there, like those of E2E runs. The test suite re-ingests `opspilot_test`'s knowledge base with a hash embedder,
so the benchmark refuses to start unless every active document was embedded with the configured embedding model;
`make benchmark-connected` runs `opspilot ingest` on that database first, which re-embeds only what another model
embedded. Do not run `make test` while the benchmark runs.

## Caveats

- One author wrote the fixtures, scenarios and answer keys. The stories predate this benchmark, but the read-only claim
  checks were written after observing model output on these same stories, and the v0.19 inferred-confidence cap and
  its two extra variants after this benchmark's first run.
- Temperature 0 makes repeated trials near-deterministic: trials measure stability, not sampling variance.
- A snapshot freezes what the connector returned at capture time. A connector change after capture is not exercised
  until `make benchmark-capture` is re-run (connector behaviour has its own tests).
