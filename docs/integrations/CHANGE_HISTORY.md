# Change history: GitHub and Argo CD (v0.13)

Optional, backend-configured and strictly read-only. OpsPilot reads the deployments and deployment workflow runs of
mapped GitHub repositories and the sync history of mapped Argo CD applications, over a look-back before the incident
window, and stores them in the incident's snapshot next to the logs, metrics or traces of another connector. The
investigation then cites real deployment records instead of inferring changes from start-up log lines.

> **Verification status.** Implemented and tested against a synthetic fixture (`scripts/change_history_fixture.py`)
> that follows the documented GitHub REST API (version 2022-11-28) and Argo CD `Application` wire formats. **No real
> GitHub organization, token, repository or Argo CD has been used.** Permissions, pagination on busy repositories,
> GitHub Enterprise Server and Argo CD projects with application namespaces are not live-verified.

Decisions: D148–D154 in [DECISIONS.md](../DECISIONS.md). Contract: [CONNECTORS.md](CONNECTORS.md). Kubernetes rollouts
(v0.21) use the same `CHANGE_SOURCES_FILE` and the same deployment records: [KUBERNETES.md](KUBERNETES.md).

## What it collects, and what it does not

| Source | Template | What becomes evidence |
|---|---|---|
| GitHub | `gh_deployments` | deployments of each mapped **environment**: ref (version), previous version in that environment, creator, task, the latest deployment status, and when it first succeeded (`finished_at`) |
| GitHub | `gh_workflow_runs` (off by default; tick it for repositories that deploy without GitHub deployments) | runs of each mapped **workflow file** created in the look-back: run number, head commit (12 characters), conclusion or status, branch, event and actor |
| Argo CD | `argocd_history` | `status.history` of each mapped **application**: revision (chart `targetRevision` or commit), deploy time, initiator and source; a rollback is **inferred** when a revision deployed earlier returns; `Failed`, `Error`, `Running` or `Terminating` operations in the look-back |

Every record is an `EventRecord` (`deployment`, `rollback`) with the source reference
`github/<template>/<service>:event N` or `argocd/argocd_history/<service>:event N`.

Not collected, so reported as unknown: configuration-change records (feature flags, parameter stores, Kubernetes
ConfigMaps), changes made outside the mapped repositories and applications (consoles, other pipelines, manual
`kubectl`), commit diffs and pull-request contents, and the change history of any service without a mapping.

Change history says **what changed**, not what broke. A snapshot with change records only cannot open an incident:
select a log, metric or trace source too.

## Requests

Only `GET`, only to the configured base URL, only to these paths built from the mapping:

| Request | When |
|---|---|
| `GET /repos/{owner}/{repo}/deployments?per_page=1` | connection test (each mapped repository, at most 10) |
| `GET /repos/{owner}/{repo}/deployments?environment={env}&per_page=100&page={n}` | `gh_deployments`, at most 3 pages per environment |
| `GET /repos/{owner}/{repo}/deployments/{id}/statuses?per_page=30` | the statuses of at most 20 deployments in the look-back |
| `GET /repos/{owner}/{repo}/actions/workflows/{file}/runs?created={start}..{end}&per_page=100` | `gh_workflow_runs` |
| `GET /api/version` | Argo CD connection test |
| `GET /api/v1/applications/{name}` | connection test (each mapped application, at most 10) and `argocd_history` |

Nothing is listed or searched: no organization, repository, environment, workflow or application enumeration. The
`{id}` segment is the only value taken from a response, and it must be numeric.

## Permissions

- **GitHub:** a [fine-grained personal access token](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)
  limited to the mapped repositories, with **Metadata: read**, **Deployments: read** and **Actions: read**. Nothing
  else. A classic token (`ghp_…`) works but is flagged in **Integrations** because it can write; use it only where
  fine-grained tokens are unavailable.
- **Argo CD:** a token of a local account (or project role) whose policy allows only `applications, get` on the mapped
  applications, for example:

  ```csv
  p, role:opspilot-readonly, applications, get, */shop-*-prod, allow
  g, opspilot, role:opspilot-readonly
  ```

Do not reuse an administrator token or a token that can sync. OpsPilot never syncs, rolls back or changes anything.

## Configuration

API environment only (`.env` or the process environment), never `NEXT_PUBLIC_*`. `GITHUB_CHANGES_`, `ARGOCD_` and
`CHANGE_` are on the web-process denylist. A `GITHUB_TOKEN` or `ARGOCD_AUTH_TOKEN` already in your shell is never used.

| Variable | Default | Meaning |
|---|---|---|
| `CHANGE_SOURCES_FILE` | empty | The mapping below (required) |
| `CHANGE_LOOKBACK_HOURS` | 24 | How far before the window end change records are read (1–72) |
| `GITHUB_CHANGES_ENABLED` | false | Turns the GitHub connector on |
| `GITHUB_CHANGES_API_URL` | `https://api.github.com` | GitHub Enterprise Server: `https://<host>/api/v3` |
| `GITHUB_CHANGES_TOKEN` | empty | The fine-grained token |
| `ARGOCD_URL` | empty (off) | The Argo CD API server, e.g. `https://argocd.example.com`; setting it turns the connector on |
| `ARGOCD_TOKEN` | empty | The read-only token |

The base URLs must be HTTPS (loopback HTTP is accepted for the local fixture). Restart the API after changing them.

### Mapping (`CHANGE_SOURCES_FILE`)

The mapping is the allowlist. Each OpsPilot service names exactly where its changes are recorded
([`infra/changes/sources.example.yaml`](../../infra/changes/sources.example.yaml)):

```yaml
services:
  checkout-api:
    github:
      repository: your-org/checkout-api   # owner/name
      environments: [production]          # GitHub environments whose deployments count (≤ 5)
      workflows: [deploy.yml]             # workflow files that deploy this service (≤ 5)
  payments:
    argocd:
      applications: [payments-prod]       # Argo CD applications (≤ 5)
```

At most 25 services. Unknown keys, invalid names and paths are rejected when the API starts; **Integrations** then
shows the problem. A service can have both `github` and `argocd`. A service without `environments` is not queried by
`gh_deployments`; without `workflows`, not by `gh_workflow_runs`.

## How it shows up

- **Preview.** Change queries appear in the query table with their repository, environments or workflows, or
  applications, and the look-back. Their status is `N change records`, `no change recorded` (nothing in that source
  during the look-back — not "nothing changed"), `not queried (no mapping)` (nothing was sent) or the error. A
  *Change history* sample tab lists the records.
- **Investigation.** `list_recent_deployments` returns the collected deployments with a `coverage` block (sources,
  services with change history). The changes agent scores them against the anomaly onset exactly as it scores uploaded
  events. `get_config_changes` reports configuration-change records as not available. The prompt says that change
  history was collected for the mapped services only and that a change near the onset is a suspect, not a proven
  cause.
- **Claims.** A hypothesis that uses change wording ("after the deployment …") but cites no collected deployment or
  configuration record is noted "Change claim without a change record". A hypothesis that cites the record is not.
  Not yet implemented: flagging a cited change that belongs to another service or lies outside the look-back.
- **Report.** The *Evidence coverage* table gains a *Change history* row (sources, services, number of records, and
  whose history is unknown), unqueried change queries are counted, configuration-change records are listed as not
  collected, and the provenance table shows `(change history, <repository>, <environments>, look-back 24 h)`.

Connected investigations stay read-only: a deployment record never makes a rollback executable.

## Try it without GitHub or Argo CD

```bash
make change-fixture
```

serves synthetic GitHub and Argo CD responses on `127.0.0.1:8135`. It tells the same story as the CloudWatch fixture:
inventory-service 3.8.0 (deployed 2026-11-18 13:58 UTC, "move DB pool settings to SSM") precedes the 14:12 alarm;
pricing-service deployed at 13:20; checkout-service has no deployment in the look-back; api-gateway was synced by Argo
CD at 09:05. Point the API at it (synthetic tokens; they grant nothing anywhere else):

```bash
GITHUB_CHANGES_ENABLED=true
GITHUB_CHANGES_API_URL=http://127.0.0.1:8135
GITHUB_CHANGES_TOKEN=github_pat_fixture_readonly
ARGOCD_URL=http://127.0.0.1:8135
ARGOCD_TOKEN=argocd-fixture-readonly
CHANGE_SOURCES_FILE=infra/changes/sources.fixture.yaml
```

With `make cloudwatch-fixture` configured as well, **Use the CloudWatch fixture incident** on the connected-telemetry
form selects CloudWatch, GitHub and Argo CD together. `infra/changes/sources.scenarios.yaml` adds a missing repository
(404), a denied Argo CD application (403) and an application with a rollback and a failed sync.

Browser journey: `E2E_CHANGES=1 E2E_CLOUDWATCH=1 make e2e` (fixture on `127.0.0.1:8137`; `apps/web/e2e/changes.spec.ts`).

## Troubleshooting

| Symptom | Cause |
|---|---|
| `auth_error` | The token was rejected: expired, revoked, or for another host |
| `permission_denied` on GitHub | The fine-grained token lacks Deployments or Actions read on that repository, or the rate limit was reached |
| `not_found` on GitHub | The repository or workflow file does not exist, or the token was not granted that (private) repository |
| `permission_denied` / `not_found` on Argo CD | The token's role cannot `get` that application, or it is in another project or namespace |
| `not queried (no mapping)` | The service, environment or workflow is not in `CHANGE_SOURCES_FILE` |
| `no change recorded` | Nothing in that source during the look-back; increase `CHANGE_LOOKBACK_HOURS` if the change may be older |
| "change history alone cannot describe the incident's impact" | Select a log, metric or trace source whose queries return records |
