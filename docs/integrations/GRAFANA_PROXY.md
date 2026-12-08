# Grafana datasource proxy mode (v0.14)

Many teams reach Loki, Prometheus, Tempo and Jaeger only through Grafana: the backends sit on a private network, and
Grafana holds their URLs, tenants and credentials. Proxy mode lets OpsPilot use that path. One Grafana URL and one
**Viewer** service-account token reach each configured datasource through Grafana's datasource proxy:

```
<GRAFANA_URL>/api/datasources/proxy/uid/<datasource UID>/<the backend's own API path>
```

Everything else is unchanged: the same connectors, built-in and file templates, limits, records, citations and
snapshots as a direct connection. Only the base URL and the credential differ. It stays **read-only**: GET requests to
the backend's allowlisted read paths, nothing else.

> **Status.** Verified against `grafana/grafana:13.3.2` with a Viewer service-account token, proxying to the local
> Loki 3.5, Prometheus 3.5, Tempo 2.10 and Jaeger 2.23 of `make telemetry-up`. Not tested against Grafana Cloud,
> Grafana Enterprise data source permissions, or a Grafana behind an authenticating proxy.

## What you need

1. **A service account with the Viewer role**, and a token for it: *Administration → Users and access → Service
   accounts → Add service account* (role *Viewer*) *→ Add service account token*. A Viewer can query datasources and
   read their settings, and cannot change anything. OpsPilot flags a token with any write permission (see
   [Connection test](#connection-test)).
2. **The UID of each datasource** to use: *Connections → Data sources →* the datasource; the UID is the last part of
   its URL (`/connections/datasources/edit/<uid>`). UIDs are configured, never discovered: OpsPilot never lists your
   datasources.
3. **Grafana reachable from the OpsPilot API over https.** Plain http is accepted only for a loopback address (the
   local test setup).

The datasource's own settings decide how Grafana reaches the backend: its URL, a Loki or Tempo tenant
(`X-Scope-OrgID` as a custom header) and its credentials. OpsPilot never sees them.

## Configuration

In the API environment (backend only: the `GRAFANA_` prefix is on the web-process denylist), then restart the API:

```bash
GRAFANA_URL=https://grafana.example.com
GRAFANA_TOKEN=glsa_...                      # Viewer service-account token
GRAFANA_LOKI_UID=<uid of your Loki datasource>
GRAFANA_PROMETHEUS_UID=<uid of your Prometheus datasource>
GRAFANA_TEMPO_UID=<uid of your Tempo datasource>
GRAFANA_JAEGER_UID=<uid of your Jaeger datasource>
```

Set only the UIDs you want. Per backend, the rules are:

- **Directly or through Grafana, never both.** With `GRAFANA_LOKI_UID` set, `LOKI_URL`, `LOKI_TENANT_ID` and the Loki
  credentials must be unset (likewise for Prometheus, Tempo and Jaeger). Otherwise the connector is not configured
  and says why. OpsPilot does not guess which one you meant.
- A UID needs both `GRAFANA_URL` and `GRAFANA_TOKEN`.
- The service settings stay the backend's: `LOKI_SERVICE_LABEL`, `PROMETHEUS_SERVICE_LABEL`, `TELEMETRY_*` and
  `TRACES_*` apply as for a direct connection.

Backends of different kinds can be mixed: for example Loki and Tempo through Grafana, Prometheus directly.

## Requests

For a Loki query through Grafana, OpsPilot sends:

```
GET <GRAFANA_URL>/api/datasources/proxy/uid/<GRAFANA_LOKI_UID>/loki/api/v1/query_range?query=...&start=...&end=...
Authorization: Bearer <GRAFANA_TOKEN>
```

The HTTP client allows exactly the direct connector's paths below that prefix (for Loki: build info, labels, label
values and `query_range`). So the token can only reach the read endpoints of the datasources you configured, never
another datasource, a dashboard or Grafana's admin API. The connection test adds three Grafana endpoints: `/api/health`,
`/api/datasources/uid/<configured uid>` and `/api/access-control/user/permissions`.

## Connection test

**Test connection** checks, in order:

1. Grafana answers (`/api/health`, which gives its version).
2. The UID names a datasource of the expected type: a Loki UID that points at a Prometheus datasource fails with
   "datasource '…' is a prometheus datasource, not loki". An unknown UID fails with "no datasource with UID '…' is
   visible to this token". If the token may query but not read datasource settings (403), the type is not checked.
3. The token's permissions. Any `…:write`, `…:create` or `…:delete` action is reported as "The token can change
   Grafana (N write permission(s), e.g. …): OpsPilot only reads, but prefer a Viewer service account". The connector
   still works, as with classic GitHub tokens; OpsPilot cannot make a token read-only, only use it for reads.
4. The backend's own test, through the proxy: for example "through Grafana 13.3.2, datasource opspilot-loki: Grafana
   Loki answered (version 3.5.0)".

## How it shows up

- **Integrations and connector cards:** the endpoint is the proxy URL, auth is "Grafana service-account token", and a
  *Through* line names the Grafana and the datasource UID and type.
- **Preview and incident view:** each query row says "through Grafana · datasource <uid>".
- **Report:** the header adds "… were queried through Grafana's datasource proxy with a service-account token", and
  the provenance table names the datasource of each query. The token is never stored in a snapshot or a report.

## Try it locally

`make telemetry-up` also starts Grafana 13.3.2 on `127.0.0.1:3330`, with the four synthetic backends provisioned as
datasources (`opspilot-loki`, `opspilot-prometheus`, `opspilot-tempo`, `opspilot-jaeger`; Loki's demo tenant is set
in its datasource). The admin password is generated for each run and never stored. The setup creates the Viewer
service account `opspilot-readonly` and writes its settings to `var/telemetry/grafana.env` (mode 0600, git-ignored).
It does not print the token.

```bash
make telemetry-up
```

Then copy the `GRAFANA_*` lines of `var/telemetry/grafana.env` into `.env`, and remove (or empty) `LOKI_URL`,
`LOKI_TENANT_ID`, `PROMETHEUS_URL`, `TEMPO_URL` and `JAEGER_URL`. Restart the API. On *Analyze data → Connected
telemetry*, each card says "through Grafana · datasource …", and **Use the local demo incident** works as with the
direct setup.

`make telemetry-down` removes the containers and `var/telemetry/grafana.env`.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| "set together with LOKI_URL" (or another direct setting) | a backend is configured both ways; unset its direct settings |
| "needs GRAFANA_URL and GRAFANA_TOKEN" | a `GRAFANA_*_UID` is set without the Grafana URL or token |
| "Grafana: HTTP 401" | the token is wrong, expired or revoked |
| "no datasource with UID … is visible to this token" | a typo in the UID, or the datasource belongs to another organization than the service account |
| "is a … datasource, not …" | the UID belongs to a datasource of another type |
| Backend errors through the proxy (for example 502) | Grafana cannot reach the backend: check the datasource with *Save & test* in Grafana |
| A Loki query answers 401 "no org id" | the Loki datasource in Grafana has no `X-Scope-OrgID` header for a multi-tenant Loki |
