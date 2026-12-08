# Alert intake: Prometheus Alertmanager (v0.16)

OpsPilot can receive alerts from Prometheus Alertmanager through its webhook receiver. Each alert is stored in an
**alert inbox**. Depending on the mode you choose, OpsPilot also collects a read-only telemetry snapshot and opens an
incident, and can start the read-only investigation as well.

An alert is a starting point, not evidence. Its text is stored as Alertmanager reported it, marked unverified, and
treated by the model as data inside the evidence block. A *resolved* notification is recorded, never reported as
verified recovery.

PagerDuty and Opsgenie are not implemented. They need an API that hosted services can reach, which comes after the
sign-in and deployment work of Track C ([ROADMAP](../ROADMAP.md#track-c--platform)).

## How it works

```
Alertmanager ──POST /api/v1/alerts/alertmanager (Bearer ALERTMANAGER_WEBHOOK_TOKEN)──▶ OpsPilot API
                                                                                     │ authenticate, size, rate,
                                                                                     │ schema v4, age, de-duplicate
                                                                                     ▼
                                                                                 ops.alerts  (the inbox)
                                     ALERT_INTAKE_MODE=inbox ─────────────────────── stop here
                                     ALERT_INTAKE_MODE=snapshot / investigate
                                                                                     ▼
                            mapped service? ── no ──▶ state "unmapped" (a person decides)
                                   │ yes, firing
                                   ▼
            same service, started within merge_minutes of an alert that already has an incident?
                   │ yes: link to that incident           │ no
                   ▼                                      ▼
                 done                 read-only snapshot with the sources and window of ALERT_SOURCES_FILE
                                       → connected-telemetry incident (as if created from the form)
                                                          │ investigate mode
                                                          ▼
                                       read-only investigation through the normal admission queue
                                       (queue full → "waiting", retried by the API's maintenance sweep)
```

The webhook call does no backend or model work. It stores the alerts and returns. Snapshots and investigations run
afterwards in the API process: started by the webhook, and retried every 15 s by the maintenance sweep while this
process owns execution. There is no separate worker. Each pass handles at most five alerts.

## Modes

| `ALERT_INTAKE_MODE` | What happens to a mapped, firing alert |
|---|---|
| `inbox` (default) | Stored only. The Alerts page offers **Investigate**, which opens the connected-telemetry form pre-filled from the alert. |
| `snapshot` | Also collects a read-only snapshot and opens a connected-telemetry incident. Nobody starts an investigation. |
| `investigate` | Also starts the read-only investigation through the same queue and admission limits as the **Start analysis** button. |

Unmapped alerts and resolved notifications never create anything in any mode.

## Setup

1. **Token.** Generate a separate token (at least 32 characters, different from `OPERATOR_TOKEN`):

   ```bash
   python3 -c 'import secrets; print(secrets.token_urlsafe(36))'
   ```

   Put it in the API's environment as `ALERTMANAGER_WEBHOOK_TOKEN`, and in a file that Alertmanager can read.

2. **Routing file.** Copy [`infra/alerts/sources.example.yaml`](../../infra/alerts/sources.example.yaml) and set
   `ALERT_SOURCES_FILE` to it. The file is described below. Nothing in it is a credential.

3. **API settings** (`.env`):

   ```bash
   ALERTS_ENABLED=true
   ALERTMANAGER_WEBHOOK_TOKEN=<the token>
   ALERT_SOURCES_FILE=infra/alerts/sources.yaml
   ALERT_INTAKE_MODE=inbox            # or snapshot / investigate
   ALERT_MAX_AGE_HOURS=24             # older alerts (replays, backfills) are counted and ignored
   ALERT_RATE_LIMIT_PER_MINUTE=60     # webhook calls per minute; more get HTTP 429 and Alertmanager retries
   ```

   Restart the API. The **Alerts** page shows the mode, the routing summary and any configuration problem (for
   example, a snapshot source that is not a configured connector).

4. **Alertmanager receiver:**

   ```yaml
   route:
     receiver: opspilot
     group_by: [alertname, service]
   receivers:
     - name: opspilot
       webhook_configs:
         - url: http://<opspilot-api-host>:8000/api/v1/alerts/alertmanager
           send_resolved: true
           max_alerts: 100
           http_config:
             authorization:
               type: Bearer
               credentials_file: /etc/alertmanager/secrets/opspilot-token
   ```

   The API listens on 127.0.0.1 by default. Alertmanager must run on the same machine, or reach the API over a
   network you control. Do not expose the API to the internet: it has no TLS and no sign-in of its own (see
   [SECURITY](../architecture/SECURITY.md)).

## Routing file (`ALERT_SOURCES_FILE`)

```yaml
service_label: service                 # read the OpsPilot service from this label…
services: [checkout-api, payments]     # …only when the value is in this allowlist
rules:                                 # explicit rules win; every listed label must match exactly
  - match: {job: payments-gateway, namespace: prod}
    service: payments
merge_minutes: 30                      # join an alert-started incident of the same service (0 = off)
snapshot:                              # what to collect in snapshot / investigate mode
  before_minutes: 180                  # window = [startsAt − before, min(startsAt + after, now)], ≤ 6 h
  after_minutes: 30
  sources:
    - connector: loki
      templates: [errors_warnings, lifecycle]
    - connector: prometheus
      templates: [http_5xx_ratio, p95_latency_ms]
```

- An alert never chooses a query, URL or connector. The file does, with template IDs from the connector catalogue.
  Sources whose connector is not configured are skipped; if none is left, the alert is marked `failed`.
- Unknown keys are refused, so a typo cannot be ignored silently. If the file cannot be used, every alert is
  `unmapped` and the Alerts page shows why.

## What is checked on every webhook call

| Check | Result when it fails |
|---|---|
| Intake enabled | 404 (the endpoint does not exist) |
| `Authorization: Bearer <ALERTMANAGER_WEBHOOK_TOKEN>` (constant-time compare; the operator token is refused) | 401, before the body is read |
| Body ≤ 256 KiB | 413 |
| At most `ALERT_RATE_LIMIT_PER_MINUTE` calls per minute | 429 |
| Payload version `"4"`, 1–100 alerts, timezone-aware times | 422 |
| Fingerprint is 8–64 hex characters | that alert is counted as `invalid` |
| `startsAt` within `ALERT_MAX_AGE_HOURS`, at most 5 minutes in the future | counted as `too_old` / `in_future` |

The response counts what happened: `received`, `new`, `repeated`, `resolved`, `too_old`, `in_future`, `invalid`.

Alerts are de-duplicated by (source, fingerprint, `startsAt`). A repeat updates the annotations, the notification
count and the last-seen time. Labels and annotations are bounded (40 labels of 300 characters, 20 annotations of 2,000)
and cleaned: control characters are removed and credential-looking values are redacted before anything is stored.
`generatorURL` is kept only if it is http(s), and it is never fetched.

## Alert states

| State | Meaning |
|---|---|
| `inbox` | Stored; a person decides |
| `unmapped` | No service from the routing file; a person decides |
| `pending` / `processing` | A snapshot is queued / being collected |
| `incident` | Linked to an incident (opened automatically, merged, or opened by a person from the inbox) |
| `investigating` | An investigation was started for it |
| `waiting` | The incident exists; the investigation waits for a free slot |
| `failed` | The snapshot could not be taken (the reason is shown); no incident |
| `dismissed` | Dismissed by an operator (audited) |

**Investigate** (operators only) opens `/incidents/new?source=connected&alert=<id>`. Only the alert's ID is in the
URL. The form loads the alert and fills in the title, description, service (if mapped), severity, incident time and a
window that never ends in the future. The new incident is linked to the alert (audit `alert.opened`). An alert that
the intake is handling, or that already has an incident, cannot be opened a second time.

Severity comes from the `severity` label: `critical`/`page`/`p1`/`sev1` → SEV1; `error`/`high`/`major`/`p2` → SEV2;
`warning`/`warn`/`medium`/`p3` → SEV3; `info`/`low`/`p4` → SEV4; anything else → SEV2.

## Try it locally

With the local synthetic telemetry (`make telemetry-up`) and a real Alertmanager container:

```bash
make alerts-up            # prom/alertmanager:v0.35.1 on 127.0.0.1:9093; writes var/alerts/alerts.env (fresh token)
```

Restart the API with `var/alerts/alerts.env` sourced (and `ALERT_INTAKE_MODE=snapshot` to see automatic incidents),
then:

```bash
make alerts-send SCENARIOS="checkout latency unmapped"
```

```bash
make alerts-send SCENARIOS=checkout RESOLVE=1
```

```bash
make alerts-down
```

The local file sets `ALERT_MAX_AGE_HOURS=2160` because the synthetic incident is historical (2026-11-12). Alertmanager
reaches the API through `host.docker.internal`, which Docker Desktop forwards to the host's loopback interface.

The browser test `e2e/alerts.spec.ts` runs this journey against the isolated E2E stack:

```bash
make alerts-up API_PORT=8100
```

```bash
set -a; source .env; set +a; cd apps/web && E2E_ALERTS=1 E2E_TELEMETRY=1 pnpm e2e e2e/alerts.spec.ts
```

## Limits

- Alertmanager only. PagerDuty and Opsgenie come after OIDC sign-in and an API that hosted services can reach.
- One API process. The rate limit and the processing lock are per process (as is the investigation runner).
- No outbound notification (Slack or Teams). Sending messages changes things outside OpsPilot; it would be opt-in.
- Resolved notifications never close or resolve an OpsPilot incident.
