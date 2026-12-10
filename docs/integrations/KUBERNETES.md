# Kubernetes (read-only, v0.21)

OpsPilot reads three things about explicitly mapped Deployments from the Kubernetes API and stores them in the
incident snapshot next to the rest of the telemetry:

| Template | Signal | What it returns |
|---|---|---|
| `k8s_rollouts` — Deployment rollout history | change history (`event`) | Each ReplicaSet revision created in the look-back, with its container images and the previous revision's; a rollback inferred from a reused revision; a rollout that exceeded its progress deadline |
| `k8s_warnings` — Warning events | logs (`WARN`) | Warning events about the mapped Deployments, their ReplicaSets and pods in the incident window (probe failures, back-offs, OOM kills, scheduling failures), with how often they repeated |
| `k8s_pod_restarts` — Container restarts | logs (`ERROR`) | Containers of the current pods that restarted in the window, with the last termination reason and exit code (`OOMKilled`, `Error` 137) and a crash-loop or image-pull wait |

Rollouts are deployment records: the agent reads them with `list_recent_deployments` and scores them against the
anomaly onset exactly like GitHub and Argo CD records ([CHANGE_HISTORY.md](CHANGE_HISTORY.md)). Warning events and
restarts are log records (logger `kubernetes`, source `kubernetes/<template>/<service>:entry N`) that `search_logs`
returns, so they count as telemetry about the service itself.

**Not collected:** pod logs (use your log backend), Secrets, ConfigMaps, Nodes, anything cluster-wide, and objects
in namespaces or of Deployments that are not mapped. Nothing is ever changed: no restart, scale, rollback or exec.

**Limits of the evidence.** The API server keeps events for a limited time (`--event-ttl`, one hour by default), so
for an incident more than an hour old Warning events may already be gone; the query records this. Only pods that
still exist are read, so restarts of pods replaced by a later rollout are not visible. A rollback is *inferred* from
the `deployment.kubernetes.io/revision-history` annotation of a reused ReplicaSet and timed by the Deployment's
`Progressing` condition, which also moves on later progress; the record says so. An empty result is never evidence
that nothing happened.

## Requests

Every request is a GET to a fixed path in a mapped namespace, through the same read-only HTTP client as the other
connectors (no redirects, bounded responses, credential-free errors). Per mapped Deployment:

```
GET /apis/apps/v1/namespaces/<ns>/deployments/<name>
GET /apis/apps/v1/namespaces/<ns>/replicasets?labelSelector=<the Deployment's matchLabels>&limit=500
GET /api/v1/namespaces/<ns>/events?fieldSelector=type=Warning&limit=500      (k8s_warnings)
GET /api/v1/namespaces/<ns>/pods?labelSelector=<the Deployment's matchLabels>&limit=500   (k8s_pod_restarts)
```

The label selector is built only from the Deployment's own `matchLabels`, and only when every key and value is valid
Kubernetes syntax; otherwise the namespace's ReplicaSets are listed and filtered (the query records it). ReplicaSets
are kept only when owned by the Deployment (owner UID), pods only when owned by one of those ReplicaSets, and events
only when they concern the Deployment, one of its ReplicaSets or their pods. A list larger than 500 items is read
once and marked truncated. Test connection sends `GET /version` and gets each mapped Deployment.

## Permissions

Create a dedicated service account and a Role in each mapped namespace; nothing else is needed:

```yaml
apiVersion: v1
kind: ServiceAccount
metadata: {name: opspilot-reader, namespace: opspilot}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: opspilot-reader, namespace: shop}
rules:
  - apiGroups: ["apps"]
    resources: ["deployments"]
    verbs: ["get"]
  - apiGroups: ["apps"]
    resources: ["replicasets"]
    verbs: ["list"]
  - apiGroups: [""]
    resources: ["events", "pods"]
    verbs: ["list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: opspilot-reader, namespace: shop}
subjects: [{kind: ServiceAccount, name: opspilot-reader, namespace: opspilot}]
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: Role, name: opspilot-reader}
```

Then issue a token for it, for example `kubectl -n opspilot create token opspilot-reader --duration=24h` (a
long-lived token Secret also works). Do not use a cluster-admin kubeconfig: OpsPilot never needs write access, and
the Role is what limits it.

## Configuration

Backend only (never `NEXT_PUBLIC_*`; the web process refuses `KUBERNETES_*` and `KUBECONFIG`):

```bash
KUBERNETES_URL=https://k8s.example.com:6443     # the API server; setting it enables the connector
KUBERNETES_TOKEN=<service-account token>        # sent only to KUBERNETES_URL, over https (or loopback http)
KUBERNETES_CA_FILE=/etc/opspilot/cluster-ca.pem # when the API server's certificate comes from a private CA
CHANGE_SOURCES_FILE=infra/changes/sources.yaml  # the mapping below (shared with GitHub and Argo CD)
CHANGE_LOOKBACK_HOURS=24                        # how far back rollouts are read (1-72)
```

OpsPilot never reads a kubeconfig or `KUBECONFIG`. The CA bundle is the decoded `certificate-authority-data` of
your kubeconfig. Restart the API after changing these.

### Mapping

Add a `kubernetes` entry to the service in `CHANGE_SOURCES_FILE`: one namespace and up to five Deployments. A service
may also have `github` and `argocd` entries.

```yaml
services:
  inventory-service:
    github:
      repository: acme/inventory-service
      environments: [production]
    kubernetes:
      namespace: shop                 # DNS-1123 label
      deployments: [inventory-service] # Deployment names (≤ 5)
```

A service without a `kubernetes` entry is recorded as *not queried (no mapping)*; nothing is sent for it.

## How it shows up

- **New incident → Connected telemetry:** Kubernetes lists its three templates; the snapshot preview shows rollouts as
  change records and Warning events and restarts as records, each with the namespace and Deployments it covered.
- **Investigation:** the prompt says rollout history was collected for the mapped services only, and that Kubernetes
  state records are what the cluster recorded about the pods, not application logs, kept for a limited time.
- **Report:** the *Change history* row names Kubernetes and the services whose history is unknown; each record is
  cited by its source (`kubernetes/k8s_rollouts/<service>:event N`).

## Try it without a cluster

```bash
make k8s-fixture   # synthetic Kubernetes API on 127.0.0.1:8147 (scripts/kubernetes_fixture.py)
```

Then start the API with `KUBERNETES_URL=http://127.0.0.1:8147 KUBERNETES_TOKEN=k8s-fixture-readonly
CHANGE_SOURCES_FILE=infra/changes/sources.fixture.yaml`. The fixture tells the same story as the CloudWatch and
change-history fixtures (inventory-service 3.8.0 rolled out at 13:59:12Z, readiness probes failing with 503 from
14:12Z) and also serves a rollback, an OOM crash loop past its progress deadline, a forbidden namespace and a missing
Deployment (`infra/changes/sources.scenarios.yaml`). It refuses every method other than GET.

**Status:** verified only against that synthetic fixture, which follows the documented API shapes; not yet against a
real cluster (D206).

## Troubleshooting

| Symptom | Cause |
|---|---|
| `auth_error` (401) | The token is wrong or expired; issue a new one for the service account |
| `permission_denied` (403) | The Role is missing a verb, or is bound in another namespace |
| `not_found` (404) | The namespace or Deployment name in `CHANGE_SOURCES_FILE` is wrong |
| A TLS error | Set `KUBERNETES_CA_FILE` to the cluster CA bundle |
| No Warning events for an older incident | The API server already expired them; ship events to your log backend to keep them |
| `not queried (no mapping)` | Add a `kubernetes` entry for the service |
