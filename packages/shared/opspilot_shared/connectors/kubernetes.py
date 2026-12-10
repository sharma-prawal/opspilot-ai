"""Read-only Kubernetes connector: rollout history, Warning events and container restarts (v0.21).

One connector, two kinds of evidence:

- **Change history** (signal ``event``, template ``k8s_rollouts``): each ReplicaSet revision of a mapped Deployment
  created in the look-back becomes a deployment ``EventRecord`` with its images and the previous revision's images,
  the same record GitHub and Argo CD produce, so ``list_recent_deployments`` reads it unchanged. A Deployment whose
  current ReplicaSet was reused from an earlier revision (``deployment.kubernetes.io/revision-history``) is reported as
  a rollback *inferred* from that annotation, timed by the Deployment's ``Progressing`` condition; a rollout that
  exceeded its progress deadline is reported as a failed rollout.
- **State** (signal ``log``): ``k8s_warnings`` turns Warning events about the mapped Deployments, their ReplicaSets and
  their pods into WARN log records; ``k8s_pod_restarts`` turns containers that restarted in the window into ERROR log
  records naming the last termination reason (``OOMKilled``, ``Error``) and exit code.

Scope and safety:

- **Mapped only.** ``CHANGE_SOURCES_FILE`` names, per service, one namespace and up to five Deployments. Requests go
  only to fixed paths in that namespace (GET): the Deployment itself, and the namespace's ReplicaSet, event and pod
  lists narrowed by the Deployment's own label selector or by ``type=Warning``. Objects that do not belong to a mapped
  Deployment (by owner UID or name) are dropped. Nothing is listed cluster-wide and no Secret, ConfigMap or log is
  read. A service without a mapping is recorded as *not queried*.
- **Credentials.** A bearer token (a service account bound to a read-only Role: ``get`` on deployments, ``list`` on
  replicasets, events and pods in the mapped namespaces), sent only to ``KUBERNETES_URL`` over HTTPS (or loopback HTTP
  for the fixture), verified against ``KUBERNETES_CA_FILE`` when the cluster uses a private CA. Never returned or
  logged.
- **Limits of the evidence.** Kubernetes keeps events for a limited time (one hour by default) and the pod list holds
  only pods that still exist, so an empty result for an older window, or after a rollout replaced the pods, is not
  evidence that nothing happened; the provenance says so.
"""

from __future__ import annotations

import re
import ssl
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx

from opspilot_shared.connectors.base import Limits
from opspilot_shared.connectors.change_sources import ChangeSources, KubernetesScope
from opspilot_shared.connectors.changes import DEFAULT_LOOKBACK_HOURS, ChangeConnector, _obj, _tz, parse_time
from opspilot_shared.connectors.contract import (
    ConnectionStatus,
    ConnectorError,
    FetchResult,
    FetchWindow,
    QueryProvenance,
    QueryTemplate,
    Signal,
)
from opspilot_shared.uploads.model import EventRecord, EventType, LogRecord

MAX_LIST = 500  # items per list request (one page; more is recorded as truncated)
MAX_RECORDS = 300  # state records per query
EVENT_TTL_HOURS = 1  # the API server's default --event-ttl
REVISION = "deployment.kubernetes.io/revision"
REVISION_HISTORY = "deployment.kubernetes.io/revision-history"
CHANGE_CAUSE = "kubernetes.io/change-cause"
WAITING_REASONS = frozenset(
    {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError", "CreateContainerError"}
)

K8S_TEMPLATES = (
    QueryTemplate(
        id="k8s_rollouts",
        connector="kubernetes",
        label="Deployment rollout history",
        description="Revisions of the mapped Deployments created in the look-back (ReplicaSets) with their images, a "
        "rollback inferred from a reused revision, and a rollout that exceeded its progress deadline.",
        query="GET /apis/apps/v1/namespaces/{namespace}/deployments/{deployment}; "
        "GET /apis/apps/v1/namespaces/{namespace}/replicasets?labelSelector={deployment selector}",
        signal="event",
    ),
    QueryTemplate(
        id="k8s_warnings",
        connector="kubernetes",
        label="Warning events",
        description="Warning events (BackOff, Unhealthy, FailedScheduling, OOMKilling…) about the mapped Deployments, "
        "their ReplicaSets and pods in the window. Kubernetes keeps events for about an hour by default.",
        query="GET /api/v1/namespaces/{namespace}/events?fieldSelector=type=Warning",
        signal="log",
    ),
    QueryTemplate(
        id="k8s_pod_restarts",
        connector="kubernetes",
        label="Container restarts",
        description="Containers of the mapped Deployments' current pods that restarted in the window, with the last "
        "termination reason (OOMKilled, Error) and exit code, and a crash-loop or image-pull wait.",
        query="GET /api/v1/namespaces/{namespace}/pods?labelSelector={deployment selector}",
        signal="log",
    ),
)

# Label keys and values as Kubernetes validates them; a selector is only ever built from these.
_LABEL_KEY = re.compile(
    r"^(?:[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?)*/)?"
    r"[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$"
)
_LABEL_VALUE = re.compile(r"^(?:[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)?$")


def label_selector(selector: Any) -> str | None:
    """``matchLabels`` as an equality selector (``a=b,c=d``), or None when it cannot be expressed exactly (empty,
    ``matchExpressions``, or a key or value Kubernetes would not accept)."""
    sel = _obj(selector)
    labels = _obj(sel.get("matchLabels"))
    if not labels or sel.get("matchExpressions"):
        return None
    parts = []
    for k, v in sorted(labels.items()):
        if not isinstance(k, str) or not isinstance(v, str) or not _LABEL_KEY.match(k) or not _LABEL_VALUE.match(v):
            return None
        parts.append(f"{k}={v}")
    return ",".join(parts)


def _images(template: Any) -> dict[str, str]:
    spec = _obj(_obj(_obj(template).get("spec")))
    out: dict[str, str] = {}
    for c in spec.get("containers") or []:
        if isinstance(c, dict) and isinstance(c.get("name"), str) and isinstance(c.get("image"), str):
            out[c["name"][:63]] = c["image"][:200]
    return out


def _tag(image: str) -> str:
    """The version part of an image reference: the tag, or a short digest."""
    if "@" in image:
        return image.rsplit("@", 1)[1][:19]
    last = image.rsplit("/", 1)[-1]
    return last.rsplit(":", 1)[1] if ":" in last else "latest"


def _revision(meta: dict[str, Any]) -> int | None:
    raw = _obj(meta.get("annotations")).get(REVISION)
    try:
        return int(str(raw))
    except ValueError:
        return None


def _describe(images: dict[str, str]) -> str:
    return ", ".join(f"{n}={i}" for n, i in sorted(images.items())) or "no container image recorded"


class KubernetesConnector(ChangeConnector):
    KIND = "kubernetes"
    NAME = "Kubernetes"
    TEMPLATES = K8S_TEMPLATES

    def __init__(
        self,
        *,
        url: str,
        token: str,
        sources: ChangeSources,
        limits: Limits,
        ca_file: str | None = None,
        lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not token:
            raise ConnectorError(
                "not_configured", "set KUBERNETES_TOKEN (a token of a service account with a read-only Role)"
            )
        verify: ssl.SSLContext | bool = True
        if ca_file:
            try:
                verify = ssl.create_default_context(cafile=ca_file)
            except (OSError, ssl.SSLError) as exc:
                raise ConnectorError("not_configured", f"KUBERNETES_CA_FILE cannot be read ({exc})") from None
        self._verify = verify
        self._ca = bool(ca_file)
        super().__init__(
            url=url,
            token=token,
            sources=sources,
            limits=limits,
            lookback_hours=lookback_hours,
            transport=transport,
            verify=verify,
        )

    # -- scope ----------------------------------------------------------------------------------------------------
    @property
    def signals(self) -> tuple[Signal, ...]:
        return ("event", "log")

    def _scopes(self) -> list[KubernetesScope]:
        return [s for name in self.mapped_services() if (s := self.sources.kubernetes(name)) is not None]

    def allowed_paths(self) -> list[str]:
        paths = {"/version"}
        for s in self._scopes():
            paths |= {
                f"/apis/apps/v1/namespaces/{s.namespace}/replicasets",
                f"/api/v1/namespaces/{s.namespace}/events",
                f"/api/v1/namespaces/{s.namespace}/pods",
            }
            paths |= {f"/apis/apps/v1/namespaces/{s.namespace}/deployments/{d}" for d in s.deployments}
        return sorted(paths)

    def extra_info(self) -> dict[str, Any]:
        return {
            **super().extra_info(),
            "namespaces": sorted({s.namespace for s in self._scopes()}),
            "deployments": sorted(f"{s.namespace}/{d}" for s in self._scopes() for d in s.deployments),
            "custom_ca": self._ca,
            "max_list_items": MAX_LIST,
            "permissions": {
                "role": "a service account bound to a Role in each mapped namespace: get deployments; list "
                "replicasets, events and pods"
            },
            "read_only_endpoints": [
                "GET /version",
                "GET /apis/apps/v1/namespaces/{ns}/deployments/{name}",
                "GET /apis/apps/v1/namespaces/{ns}/replicasets?labelSelector=…",
                "GET /api/v1/namespaces/{ns}/events?fieldSelector=type=Warning",
                "GET /api/v1/namespaces/{ns}/pods?labelSelector=…",
            ],
        }

    def explain(self, exc: ConnectorError) -> ConnectorError:
        if exc.status == 401:
            return ConnectorError(
                "auth_error", "the Kubernetes API rejected the token (401): check KUBERNETES_TOKEN", status=401
            )
        if exc.status == 403:
            return ConnectorError(
                "permission_denied",
                "the Kubernetes API refused the request (403): the service account's Role must allow get on "
                "deployments and list on replicasets, events and pods in the mapped namespace",
                status=403,
            )
        if exc.status == 404:
            return ConnectorError(
                "not_found", "the Kubernetes API answered 404: the namespace or Deployment does not exist", status=404
            )
        return exc

    # -- TelemetryConnector -------------------------------------------------------------------------------------
    async def test(self) -> ConnectionStatus:
        now = datetime.now(UTC)
        t0 = time.perf_counter()
        version = None
        targets = [(s.namespace, d) for s in self._scopes() for d in s.deployments][:10]
        denied: list[str] = []
        try:
            doc, _ = await self.http.get_json("/version")
            if isinstance(doc, dict) and isinstance(doc.get("gitVersion"), str):
                version = doc["gitVersion"][:40]
            for ns, dep in targets:
                try:
                    await self.http.get_json(f"/apis/apps/v1/namespaces/{ns}/deployments/{dep}")
                except ConnectorError as exc:
                    if exc.status not in (403, 404):
                        raise
                    denied.append(f"{ns}/{dep}: {self.explain(exc).kind}")
        except ConnectorError as exc:
            exc = self.explain(exc)
            status: Literal["auth_error", "permission_denied", "unavailable", "error"] = "error"
            if exc.kind in ("auth_error", "permission_denied"):
                status = exc.kind  # type: ignore[assignment]
            elif exc.kind in ("unavailable", "timeout", "redirect_refused"):
                status = "unavailable"
            return ConnectionStatus(connector=self.id, status=status, message=exc.message, checked_at=now)
        answered = "the Kubernetes API answered" + (f" (version {version})" if version else "")
        if denied:
            return ConnectionStatus(
                connector=self.id,
                status="partial" if len(denied) < len(targets) else "permission_denied",
                message=f"{answered}, but {len(denied)} of {len(targets)} mapped Deployments could not be read "
                f"({'; '.join(denied[:3])})",
                version=version,
                checked_at=now,
            )
        return ConnectionStatus(
            connector=self.id,
            status="ok",
            message=f"{answered}; the {len(targets)} mapped Deployments are readable",
            version=version,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            checked_at=now,
        )

    async def fetch(self, template: QueryTemplate, service: str, window: FetchWindow) -> FetchResult:
        t = self.template(template.id)
        self.check_window(window)
        scope = self.sources.kubernetes(service)
        span = self.change_window(window) if t.id == "k8s_rollouts" else window
        base = {"namespace": scope.namespace, "deployments": list(scope.deployments)} if scope else {}
        if scope is None:
            return self.not_queried(t, service, span)
        started = time.perf_counter()
        ns = scope.namespace
        requests = [f"GET /apis/apps/v1/namespaces/{ns}/deployments/{d}" for d in scope.deployments]
        requests.append(
            {
                "k8s_rollouts": f"GET /apis/apps/v1/namespaces/{ns}/replicasets?labelSelector=<each Deployment's>",
                "k8s_warnings": f"GET /api/v1/namespaces/{ns}/events?fieldSelector=type=Warning",
                "k8s_pod_restarts": f"GET /api/v1/namespaces/{ns}/pods?labelSelector=<each Deployment's>",
            }[t.id]
        )
        extra = {"lookback_hours": self.lookback.total_seconds() / 3600} if t.id == "k8s_rollouts" else {}
        prov = self._prov(t, service, span, {**base, **extra}, requests)
        prov.limit = MAX_LIST
        try:
            deployments = [await self._deployment(ns, d) for d in scope.deployments]
            if t.id == "k8s_rollouts":
                events: list[EventRecord] = []
                for dep in deployments:
                    events += self._rollouts(t, service, dep, await self._replicasets(ns, dep, prov), span)
                prov.pages = len(deployments) * 2
                return self.finish(prov, events, started)
            if t.id == "k8s_warnings":
                owned = [(dep, await self._replicasets(ns, dep, prov)) for dep in deployments]
                logs = await self._warnings(t, service, ns, owned, span, prov)
                prov.pages = len(deployments) * 2 + 1
            else:
                logs = []
                for dep in deployments:
                    rss = await self._replicasets(ns, dep, prov)
                    logs += await self._restarts(t, service, ns, dep, rss, span, prov)
                prov.pages = len(deployments) * 3
                prov.issues.append(
                    "only pods that still exist are read: restarts of pods replaced by a rollout or rescheduled are "
                    "not visible"
                )
        except ConnectorError as exc:
            return self.failed(prov, exc, started)
        return self._finish_logs(prov, logs, started)

    # -- reads ----------------------------------------------------------------------------------------------------
    async def _deployment(self, ns: str, name: str) -> dict[str, Any]:
        doc, _ = await self.http.get_json(f"/apis/apps/v1/namespaces/{ns}/deployments/{name}")
        if not isinstance(doc, dict) or not isinstance(doc.get("metadata"), dict):
            raise ConnectorError("invalid_response", "Kubernetes Deployment: expected an object with metadata")
        return doc

    async def _list(self, path: str, params: dict[str, str], prov: QueryProvenance, what: str) -> list[dict[str, Any]]:
        doc, _ = await self.http.get_json(path, {**params, "limit": str(MAX_LIST)})
        if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
            raise ConnectorError("invalid_response", f"Kubernetes {what} list: expected an object with 'items'")
        if _obj(doc.get("metadata")).get("continue"):
            prov.truncated = True
            prov.issues.append(f"more than {MAX_LIST} {what} in the namespace: only the first {MAX_LIST} were read")
        return [i for i in doc["items"] if isinstance(i, dict)]

    async def _replicasets(self, ns: str, dep: dict[str, Any], prov: QueryProvenance) -> list[dict[str, Any]]:
        """ReplicaSets owned by ``dep`` (owner UID), by its label selector when it is a plain ``matchLabels``."""
        sel = label_selector(_obj(dep.get("spec")).get("selector"))
        name = str(_obj(dep.get("metadata")).get("name") or "")
        if sel is None:
            prov.issues.append(
                f"{name}: its selector is not a plain matchLabels selector, so the namespace's ReplicaSets were "
                "listed and filtered by owner"
            )
        items = await self._list(
            f"/apis/apps/v1/namespaces/{ns}/replicasets", {"labelSelector": sel} if sel else {}, prov, "ReplicaSets"
        )
        uid = _obj(dep.get("metadata")).get("uid")
        return [
            rs
            for rs in items
            if any(
                isinstance(o, dict) and o.get("kind") == "Deployment" and o.get("uid") == uid
                for o in _obj(rs.get("metadata")).get("ownerReferences") or []
            )
        ]

    # -- k8s_rollouts ----------------------------------------------------------------------------------------------
    def _rollouts(
        self, t: QueryTemplate, service: str, dep: dict[str, Any], rss: list[dict[str, Any]], cw: FetchWindow
    ) -> list[EventRecord]:
        meta = _obj(dep.get("metadata"))
        name, ns = str(meta.get("name") or ""), str(meta.get("namespace") or "")
        ordered = sorted(
            ((r, rs) for rs in rss if (r := _revision(_obj(rs.get("metadata")))) is not None), key=lambda x: x[0]
        )
        events: list[EventRecord] = []
        previous: dict[str, str] = {}
        # In creation order: a ReplicaSet reused by a rollback is renumbered but keeps its creation time, so its
        # creation is reported under the revision it was created as (the first entry of its revision history).
        by_creation = sorted(ordered, key=lambda x: str(_obj(x[1].get("metadata")).get("creationTimestamp") or ""))
        for rev, rs in by_creation:
            rmeta = _obj(rs.get("metadata"))
            images = _images(_obj(rs.get("spec")).get("template"))
            created = rmeta.get("creationTimestamp")
            when = parse_time(created)
            history = _obj(rmeta.get("annotations")).get(REVISION_HISTORY)
            if isinstance(history, str) and history.split(",")[0].strip().isdigit():
                rev = int(history.split(",")[0])
            if when is not None and cw.start <= when <= cw.end:
                changed = {c: i for c, i in images.items() if previous.get(c) != i}
                was = {c: previous[c] for c in changed if c in previous}
                main = next(iter(sorted(images.values())), "")
                cause = _obj(rmeta.get("annotations")).get(CHANGE_CAUSE)
                ev = self.event(
                    t,
                    service,
                    0,
                    str(created),
                    EventType.DEPLOYMENT,
                    "k8s_rollout",
                    f"Deployment {ns}/{name} rolled out revision {rev}: {_describe(changed or images)}"
                    + (f" (was {_describe(was)})" if was else ""),
                    {
                        "id": f"{ns}/{rmeta.get('name')}",
                        "version": _tag(main) if main else None,
                        "previous_version": _tag(next(iter(sorted(previous.values())))) if previous else None,
                        "revision": rev,
                        "images": images,
                        "status": "created",
                        "change_cause": str(cause)[:200] if isinstance(cause, str) else None,
                        "deployment": f"{ns}/{name}",
                    },
                )
                if ev is not None:
                    events.append(ev)
            previous = images
        events += self._current(t, service, dep, ordered, cw)
        return events

    def _current(
        self,
        t: QueryTemplate,
        service: str,
        dep: dict[str, Any],
        ordered: list[tuple[int, dict[str, Any]]],
        cw: FetchWindow,
    ) -> list[EventRecord]:
        """A rollback (the current revision reuses an earlier ReplicaSet) and a rollout past its progress deadline,
        both timed by the Deployment's ``Progressing`` condition."""
        meta = _obj(dep.get("metadata"))
        name, ns = str(meta.get("name") or ""), str(meta.get("namespace") or "")
        cond = next(
            (
                c
                for c in _obj(dep.get("status")).get("conditions") or []
                if isinstance(c, dict) and c.get("type") == "Progressing"
            ),
            {},
        )
        out: list[EventRecord] = []
        current = _revision(meta)
        rs = next((r for rev, r in ordered if rev == current), None)
        history = _obj(_obj(_obj(rs).get("metadata")).get("annotations")).get(REVISION_HISTORY) if rs else None
        changed_at = cond.get("lastUpdateTime") or cond.get("lastTransitionTime")
        when = parse_time(changed_at)
        if rs is not None and isinstance(history, str) and history and when and cw.start <= when <= cw.end:
            images = _images(_obj(rs.get("spec")).get("template"))
            main = next(iter(sorted(images.values())), "")
            ev = self.event(
                t,
                service,
                0,
                str(changed_at),
                EventType.ROLLBACK,
                "k8s_rollback",
                f"Deployment {ns}/{name} returned to the pod template of revision {history.split(',')[-1]} "
                f"(now revision {current}: {_describe(images)}): rollback inferred from a reused ReplicaSet; time "
                "from the Deployment's Progressing condition",
                {
                    "id": f"{ns}/{_obj(rs.get('metadata')).get('name')}",
                    "version": _tag(main) if main else None,
                    "revision": current,
                    "earlier_revisions": history[:100],
                    "images": images,
                    "status": str(cond.get("reason") or "")[:60] or None,
                    "deployment": f"{ns}/{name}",
                },
            )
            if ev is not None:
                out.append(ev)
        stalled_at = cond.get("lastTransitionTime")
        when = parse_time(stalled_at)
        stalled = cond.get("status") == "False" and cond.get("reason") == "ProgressDeadlineExceeded"
        if stalled and when and cw.start <= when <= cw.end:
            ev = self.event(
                t,
                service,
                0,
                str(stalled_at),
                EventType.DEPLOYMENT,
                "k8s_rollout_failed",
                f"Deployment {ns}/{name} rollout of revision {current} exceeded its progress deadline"
                + (f": {cond.get('message')}" if cond.get("message") else ""),
                {
                    "id": f"{ns}/{name}#progressing",
                    "revision": current,
                    "status": "ProgressDeadlineExceeded",
                    "deployment": f"{ns}/{name}",
                },
            )
            if ev is not None:
                out.append(ev)
        return out

    # -- k8s_warnings ----------------------------------------------------------------------------------------------
    async def _warnings(
        self,
        t: QueryTemplate,
        service: str,
        ns: str,
        owned: list[tuple[dict[str, Any], list[dict[str, Any]]]],
        window: FetchWindow,
        prov: QueryProvenance,
    ) -> list[LogRecord]:
        names = {str(_obj(d.get("metadata")).get("name")) for d, _ in owned}
        rs_names = {str(_obj(r.get("metadata")).get("name")) for _, rss in owned for r in rss}
        items = await self._list(f"/api/v1/namespaces/{ns}/events", {"fieldSelector": "type=Warning"}, prov, "events")
        if window.end < datetime.now(UTC) - timedelta(hours=EVENT_TTL_HOURS):
            prov.issues.append(
                f"the window ended more than {EVENT_TTL_HOURS} h ago: Kubernetes keeps events for a limited time "
                "(one hour by default), so older events may already be gone; an empty result is not evidence that "
                "nothing happened"
            )
        logs: list[LogRecord] = []
        for e in items:
            obj = _obj(e.get("involvedObject"))
            kind, name = str(obj.get("kind") or ""), str(obj.get("name") or "")
            ours = (
                (kind == "Deployment" and name in names)
                or (kind == "ReplicaSet" and name in rs_names)
                or (kind == "Pod" and any(name.startswith(f"{r}-") for r in rs_names))
            )
            if not ours:
                continue
            series = _obj(e.get("series"))
            raw = next(
                (
                    v
                    for v in (
                        series.get("lastObservedTime"),
                        e.get("lastTimestamp"),
                        e.get("eventTime"),
                        e.get("firstTimestamp"),
                    )
                    if isinstance(v, str) and parse_time(v)
                ),
                None,
            )
            when = parse_time(raw)
            if raw is None or when is None or not window.start <= when <= window.end:
                continue
            count = series.get("count") or e.get("count") or 1
            first = e.get("firstTimestamp") if isinstance(e.get("firstTimestamp"), str) else None
            reason = str(e.get("reason") or "Warning")[:60]
            message = (
                f"Kubernetes Warning {reason} on {kind} {name}: {self.http.clean(str(e.get('message') or ''), 400)}"
                + (
                    f" ({count} times" + (f" since {first}" if first and first != raw else "") + ")"
                    if isinstance(count, int) and count > 1
                    else ""
                )
            )
            logs.append(
                self._log(
                    t,
                    service,
                    raw,
                    when,
                    "WARN",
                    message,
                    {"reason": reason, "object": f"{kind}/{name}", "count": count, "first_seen": first},
                )
            )
        return logs

    # -- k8s_pod_restarts ------------------------------------------------------------------------------------------
    async def _restarts(
        self,
        t: QueryTemplate,
        service: str,
        ns: str,
        dep: dict[str, Any],
        rss: list[dict[str, Any]],
        window: FetchWindow,
        prov: QueryProvenance,
    ) -> list[LogRecord]:
        sel = label_selector(_obj(dep.get("spec")).get("selector"))
        rs_names = {str(_obj(r.get("metadata")).get("name")) for r in rss}
        items = await self._list(f"/api/v1/namespaces/{ns}/pods", {"labelSelector": sel} if sel else {}, prov, "pods")
        logs: list[LogRecord] = []
        for pod in items:
            pmeta = _obj(pod.get("metadata"))
            owners = {
                o.get("name")
                for o in pmeta.get("ownerReferences") or []
                if isinstance(o, dict) and o.get("kind") == "ReplicaSet"
            }
            if not owners & rs_names:
                continue
            pname = str(pmeta.get("name") or "")[:120]
            for cs in _obj(pod.get("status")).get("containerStatuses") or []:
                if not isinstance(cs, dict):
                    continue
                restarts = cs.get("restartCount") if isinstance(cs.get("restartCount"), int) else 0
                term = _obj(_obj(cs.get("lastState")).get("terminated"))
                raw = term.get("finishedAt")
                when = parse_time(raw)
                if not restarts or when is None or not window.start <= when <= window.end:
                    continue
                waiting = str(_obj(_obj(cs.get("state")).get("waiting")).get("reason") or "")
                reason = str(term.get("reason") or "unknown")[:60]
                code = term.get("exitCode")
                cname = str(cs.get("name") or "")[:63]
                message = (
                    f"Kubernetes container {cname} of pod {pname} restarted ({restarts} restarts so far); last "
                    f"termination: {reason}"
                    + (f" (exit code {code})" if isinstance(code, int) else "")
                    + f" at {raw}"
                    + (f"; now waiting: {waiting}" if waiting in WAITING_REASONS else "")
                )
                logs.append(
                    self._log(
                        t,
                        service,
                        str(raw),
                        when,
                        "ERROR",
                        message,
                        {
                            "pod": pname,
                            "container": cname,
                            "restart_count": restarts,
                            "reason": reason,
                            "exit_code": code if isinstance(code, int) else None,
                            "waiting": waiting or None,
                        },
                    )
                )
        return logs

    # -- records --------------------------------------------------------------------------------------------------
    def _log(
        self,
        t: QueryTemplate,
        service: str,
        raw: str,
        when: datetime,
        level: Literal["WARN", "ERROR"],
        message: str,
        attributes: dict[str, Any],
    ) -> LogRecord:
        return LogRecord(
            ts=when,
            ts_original=raw,
            tz=_tz(raw),
            service=service,
            service_source="query",
            source=f"{self.id}/{t.id}/{service}:entry 0",
            level=level,
            message=self.http.clean(message, 600),
            logger="kubernetes",
            attributes={k: v for k, v in attributes.items() if v is not None},
        )

    @staticmethod
    def _finish_logs(prov: QueryProvenance, logs: list[LogRecord], started: float) -> FetchResult:
        logs.sort(key=lambda r: r.ts)
        if len(logs) > MAX_RECORDS:
            prov.truncated = True
            prov.issues.append(f"more than {MAX_RECORDS} records in the window; only the newest {MAX_RECORDS} kept")
            logs = logs[-MAX_RECORDS:]
        for i, r in enumerate(logs, 1):
            r.source = f"{r.source.rsplit(':', 1)[0]}:entry {i}"
        prov.returned = len(logs)
        prov.status = "ok" if logs else "empty"
        prov.duration_ms = round((time.perf_counter() - started) * 1000, 1)
        return FetchResult(provenance=prov, logs=logs)
