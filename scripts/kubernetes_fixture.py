"""Synthetic Kubernetes API fixture (v0.21): documented wire formats, fictional data.

One loopback HTTP server answers the read-only endpoints the OpsPilot Kubernetes connector calls, in the JSON shapes
the Kubernetes API documents:

- ``GET /version`` (``major``, ``minor``, ``gitVersion``).
- ``GET /apis/apps/v1/namespaces/{ns}/deployments/{name}``: a Deployment with ``metadata.uid``, the
  ``deployment.kubernetes.io/revision`` annotation, ``spec.selector.matchLabels`` and ``status.conditions``.
- ``GET /apis/apps/v1/namespaces/{ns}/replicasets``, ``GET /api/v1/namespaces/{ns}/pods`` (``labelSelector``
  equality terms, ``limit``) and ``GET /api/v1/namespaces/{ns}/events`` (``fieldSelector=type=Warning``): lists
  ``{"kind": "...List", "metadata": {"resourceVersion", "continue"}, "items": [...]}``.
- Errors are ``Status`` objects (``{"kind": "Status", "status": "Failure", "reason", "message", "code"}``): 401
  ``Unauthorized``, 403 ``Forbidden``, 404 ``NotFound``.

Every request must carry ``Authorization: Bearer k8s-fixture-readonly``. Any method other than GET is refused with
405 and recorded, so tests can prove the connector only reads.

The story (all synthetic, matching ``scripts/change_history_fixture.py``; incident 2026-11-18 14:12Z): the
``deploy.yml`` run rolls Deployment ``shop/inventory-service`` from 3.7.2 (revision 7) to 3.8.0 (revision 8) at
13:59:12Z; from 14:12Z its pods fail their readiness probe (HTTP 503) and one container is restarted by its liveness
probe at 14:16:40Z. pricing-service rolled out 2.14.0 at 13:20:30Z and stays healthy. checkout-service has no rollout
in the look-back. Failure and edge entries: ``search-service`` was rolled back to its revision 3 (now revision 5) at
11:30Z; ``recommendation-service`` 1.9.0 crash-loops with ``OOMKilled`` and its rollout exceeded its progress deadline;
namespace ``payments`` is forbidden to the token (403); ``shop/audit-worker`` does not exist (404). A Warning event
about ``cart-service`` (not mapped) is in the namespace to prove the connector drops what it was not asked about.

Usage::

    uv run python scripts/kubernetes_fixture.py --port 8147          # ``make k8s-fixture``

Then, for the API process only: ``KUBERNETES_URL=http://127.0.0.1:8147 KUBERNETES_TOKEN=k8s-fixture-readonly
CHANGE_SOURCES_FILE=infra/changes/sources.fixture.yaml``.
"""

from __future__ import annotations

import argparse
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

TOKENS = {"k8s-fixture-readonly"}
INCIDENT_TIME = "2026-11-18T14:12:00Z"
REGISTRY = "registry.example.com/acme-shop"
FORBIDDEN_NAMESPACES = {"payments"}


def _rs(
    app: str, rs_hash: str, rev: int, version: str, created: str, history: str = "", cause: str = ""
) -> dict[str, Any]:
    annotations = {"deployment.kubernetes.io/revision": str(rev)}
    if history:
        annotations["deployment.kubernetes.io/revision-history"] = history
    if cause:
        annotations["kubernetes.io/change-cause"] = cause
    return {
        "metadata": {
            "name": f"{app}-{rs_hash}",
            "namespace": "shop",
            "uid": f"rs-{app}-{rev}",
            "creationTimestamp": created,
            "labels": {"app": app, "pod-template-hash": rs_hash},
            "annotations": annotations,
            "ownerReferences": [
                {"apiVersion": "apps/v1", "kind": "Deployment", "name": app, "uid": f"dep-{app}", "controller": True}
            ],
        },
        "spec": {
            "replicas": 2,
            "selector": {"matchLabels": {"app": app, "pod-template-hash": rs_hash}},
            "template": {
                "metadata": {"labels": {"app": app, "pod-template-hash": rs_hash}},
                "spec": {"containers": [{"name": app, "image": f"{REGISTRY}/{app}:{version}"}]},
            },
        },
        "status": {"replicas": 2, "readyReplicas": 2},
    }


def _deployment(app: str, rev: int, progressing: dict[str, Any]) -> dict[str, Any]:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": app,
            "namespace": "shop",
            "uid": f"dep-{app}",
            "annotations": {"deployment.kubernetes.io/revision": str(rev)},
            "labels": {"app": app},
        },
        "spec": {"replicas": 2, "selector": {"matchLabels": {"app": app}}, "progressDeadlineSeconds": 600},
        "status": {
            "observedGeneration": rev,
            "conditions": [
                {"type": "Available", "status": "True", "reason": "MinimumReplicasAvailable"},
                {"type": "Progressing", **progressing},
            ],
        },
    }


def _ok(at: str) -> dict[str, Any]:
    return {"status": "True", "reason": "NewReplicaSetAvailable", "lastUpdateTime": at, "lastTransitionTime": at,
            "message": "ReplicaSet has successfully progressed."}  # fmt: skip


DEPLOYMENTS = {
    "inventory-service": _deployment("inventory-service", 8, _ok("2026-11-18T14:02:15Z")),
    "pricing-service": _deployment("pricing-service", 12, _ok("2026-11-18T13:22:05Z")),
    "checkout-service": _deployment("checkout-service", 21, _ok("2026-11-12T09:34:00Z")),
    "search-service": _deployment("search-service", 5, _ok("2026-11-18T11:30:20Z")),
    "recommendation-service": _deployment(
        "recommendation-service",
        2,
        {"status": "False", "reason": "ProgressDeadlineExceeded", "lastUpdateTime": "2026-11-18T13:50:41Z",
         "lastTransitionTime": "2026-11-18T13:50:41Z",
         "message": 'ReplicaSet "recommendation-service-5f7d9c6b4" has timed out progressing.'},
    ),
}  # fmt: skip
REPLICASETS = [
    _rs("inventory-service", "6d9f7c8b5", 7, "3.7.2", "2026-11-17T18:21:02Z"),
    _rs("inventory-service", "7c4b9d6f8", 8, "3.8.0", "2026-11-18T13:59:12Z",
        cause="deploy.yml run 4471: inventory-service 3.8.0 (move DB pool settings to SSM)"),
    _rs("pricing-service", "58b7c9d4f", 11, "2.13.4", "2026-11-10T10:02:00Z"),
    _rs("pricing-service", "84c6d2b9a", 12, "2.14.0", "2026-11-18T13:20:30Z"),
    _rs("checkout-service", "7b5f8d9c2", 21, "5.2.0", "2026-11-12T09:30:40Z"),
    _rs("search-service", "6c8d7f5b9", 5, "4.1.0", "2026-11-18T08:00:10Z", history="3"),
    _rs("search-service", "79f4b6c8d", 4, "4.2.0", "2026-11-18T10:05:00Z"),
    _rs("recommendation-service", "6b8c4d7f2", 1, "1.8.3", "2026-11-03T12:00:00Z"),
    _rs("recommendation-service", "5f7d9c6b4", 2, "1.9.0", "2026-11-18T13:40:41Z"),
]  # fmt: skip


def _pod(app: str, rs_hash: str, suffix: str, version: str, restarts: int = 0, last: dict[str, Any] | None = None,
         waiting: str = "") -> dict[str, Any]:  # fmt: skip
    status: dict[str, Any] = {
        "name": app,
        "image": f"{REGISTRY}/{app}:{version}",
        "ready": not waiting,
        "restartCount": restarts,
        "state": {"waiting": {"reason": waiting}} if waiting else {"running": {"startedAt": "2026-11-18T13:59:30Z"}},
        "lastState": {"terminated": last} if last else {},
    }
    return {
        "metadata": {
            "name": f"{app}-{rs_hash}-{suffix}",
            "namespace": "shop",
            "labels": {"app": app, "pod-template-hash": rs_hash},
            "ownerReferences": [
                {
                    "apiVersion": "apps/v1",
                    "kind": "ReplicaSet",
                    "name": f"{app}-{rs_hash}",
                    "uid": f"rs-{app}",
                    "controller": True,
                }
            ],
        },
        "spec": {"containers": [{"name": app, "image": f"{REGISTRY}/{app}:{version}"}]},
        "status": {"phase": "Running", "containerStatuses": [status]},
    }


PODS = [
    _pod("inventory-service", "7c4b9d6f8", "2xkqp", "3.8.0", 1,
         {"reason": "Error", "exitCode": 137, "startedAt": "2026-11-18T13:59:30Z",
          "finishedAt": "2026-11-18T14:16:40Z"}),
    _pod("inventory-service", "7c4b9d6f8", "9mzt4", "3.8.0"),
    _pod("pricing-service", "84c6d2b9a", "k2v8n", "2.14.0"),
    _pod("checkout-service", "7b5f8d9c2", "q7w2e", "5.2.0", 2,
         {"reason": "Error", "exitCode": 1, "startedAt": "2026-11-13T02:00:00Z",
          "finishedAt": "2026-11-13T02:10:00Z"}),  # restarted days ago: outside any window here
    _pod("recommendation-service", "5f7d9c6b4", "h4j6k", "1.9.0", 6,
         {"reason": "OOMKilled", "exitCode": 137, "startedAt": "2026-11-18T13:47:02Z",
          "finishedAt": "2026-11-18T13:47:31Z"}, waiting="CrashLoopBackOff"),
]  # fmt: skip


def _event(
    n: int, kind: str, name: str, reason: str, message: str, first: str, last: str, count: int
) -> dict[str, Any]:
    return {
        "metadata": {"name": f"{name}.{n:016x}", "namespace": "shop"},
        "involvedObject": {"kind": kind, "namespace": "shop", "name": name},
        "reason": reason,
        "message": message,
        "source": {"component": "kubelet"},
        "firstTimestamp": first,
        "lastTimestamp": last,
        "count": count,
        "type": "Warning",
        "eventTime": None,
    }


EVENTS = [
    _event(1, "Pod", "inventory-service-7c4b9d6f8-2xkqp", "Unhealthy",
           "Readiness probe failed: HTTP probe failed with statuscode: 503",
           "2026-11-18T14:12:30Z", "2026-11-18T14:19:00Z", 14),
    _event(2, "Pod", "inventory-service-7c4b9d6f8-9mzt4", "Unhealthy",
           "Readiness probe failed: HTTP probe failed with statuscode: 503",
           "2026-11-18T14:12:45Z", "2026-11-18T14:18:50Z", 12),
    _event(3, "Pod", "inventory-service-7c4b9d6f8-2xkqp", "Unhealthy",
           "Liveness probe failed: Get \"http://10.42.3.17:8080/healthz\": context deadline exceeded",
           "2026-11-18T14:15:40Z", "2026-11-18T14:16:30Z", 3),
    _event(4, "Pod", "recommendation-service-5f7d9c6b4-h4j6k", "BackOff",
           "Back-off restarting failed container recommendation-service in pod "
           "recommendation-service-5f7d9c6b4-h4j6k_shop(4f1c...)",
           "2026-11-18T13:41:30Z", "2026-11-18T13:50:00Z", 21),
    _event(5, "Pod", "cart-service-5d6f7c8b9-zz1aa", "FailedScheduling",
           "0/6 nodes are available: 6 Insufficient memory.", "2026-11-18T14:05:00Z", "2026-11-18T14:20:00Z", 9),
]  # fmt: skip


class State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []


STATE = State()


def _matches(labels: dict[str, str], selector: str) -> bool:
    for term in filter(None, selector.split(",")):
        key, _, value = term.partition("=")
        if labels.get(key) != value:
            return False
    return True


def _status(code: int, reason: str, message: str) -> dict[str, Any]:
    return {"kind": "Status", "apiVersion": "v1", "metadata": {}, "status": "Failure", "message": message,
            "reason": reason, "code": code}  # fmt: skip


class Handler(BaseHTTPRequestHandler):
    server_version = "kubernetes-fixture"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet
        return

    def _send(self, status: int, doc: Any) -> None:
        body = json.dumps(doc).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self, method: str) -> tuple[str, dict[str, str]]:
        parts = urlsplit(self.path)
        query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
        auth = self.headers.get("Authorization", "")
        ok = auth.removeprefix("Bearer ") in TOKENS if auth.startswith("Bearer ") else False
        with STATE.lock:
            STATE.calls.append({"method": method, "path": parts.path, "query": query, "token": ok})
        return parts.path, query

    def _refuse(self) -> None:
        self._record(self.command)
        self._send(405, _status(405, "MethodNotAllowed", "fixture is read-only"))

    do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

    def do_GET(self) -> None:
        if self.path == "/_fixture/state":
            with STATE.lock:
                self._send(200, {"calls": STATE.calls[-300:]})
            return
        path, query = self._record("GET")
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or auth.removeprefix("Bearer ") not in TOKENS:
            self._send(401, _status(401, "Unauthorized", "Unauthorized"))
            return
        try:
            self._route(path, query)
        except BrokenPipeError:
            return

    def _route(self, path: str, query: dict[str, str]) -> None:
        if path == "/version":
            self._send(200, {"major": "1", "minor": "31", "gitVersion": "v1.31.4+fixture", "platform": "linux/amd64"})
            return
        m = re.fullmatch(r"/(?:api/v1|apis/apps/v1)/namespaces/([a-z0-9-]+)/([a-z]+)(?:/([a-z0-9.-]+))?", path)
        if not m:
            self._send(404, _status(404, "NotFound", "the server could not find the requested resource"))
            return
        ns, resource, name = m.groups()
        if ns in FORBIDDEN_NAMESPACES:
            self._send(403, _status(403, "Forbidden", f'{resource} is forbidden: User "system:serviceaccount:'
                                    f'opspilot:opspilot-reader" cannot list resource "{resource}" in the namespace '
                                    f'"{ns}"'))  # fmt: skip
            return
        if ns != "shop":
            self._send(404, _status(404, "NotFound", f'namespaces "{ns}" not found'))
            return
        if resource == "deployments" and name:
            dep = DEPLOYMENTS.get(name)
            if dep is None:
                self._send(404, _status(404, "NotFound", f'deployments.apps "{name}" not found'))
            else:
                self._send(200, dep)
            return
        selector = query.get("labelSelector", "")
        limit = int(query.get("limit", "500"))
        if resource == "replicasets" and not name:
            items = [r for r in REPLICASETS if _matches(r["metadata"]["labels"], selector)]
            kind = "ReplicaSetList"
        elif resource == "pods" and not name:
            items = [p for p in PODS if _matches(p["metadata"]["labels"], selector)]
            kind = "PodList"
        elif resource == "events" and not name:
            wanted = query.get("fieldSelector", "")
            items = [e for e in EVENTS if wanted in ("", "type=Warning") or e["type"] in wanted]
            kind = "EventList"
        else:
            self._send(404, _status(404, "NotFound", "the server could not find the requested resource"))
            return
        meta: dict[str, Any] = {"resourceVersion": "48211"}
        if len(items) > limit:
            meta["continue"] = "fixture-continue-token"
        self._send(200, {"kind": kind, "apiVersion": "v1", "metadata": meta, "items": items[:limit]})


def serve(port: int) -> ThreadingHTTPServer:
    STATE.__init__()  # type: ignore[misc]  # a fresh call log per server (tests start one per case)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    return httpd


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--port", type=int, default=8147)
    args = ap.parse_args()
    httpd = serve(args.port)
    print(f"synthetic Kubernetes API fixture on http://127.0.0.1:{args.port} (incident {INCIDENT_TIME})")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
