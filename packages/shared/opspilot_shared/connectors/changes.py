"""Change-history connectors: GitHub deployments and workflow runs, Argo CD sync history (v0.13).

They implement the same read-only ``TelemetryConnector`` contract as the telemetry connectors, with signal ``event``:
each query returns ``EventRecord`` deployments, the records an uploaded change-event file produces, so the
investigation's ``list_recent_deployments`` tool reads them from the snapshot unchanged.

Scope and safety:

- **Mapped only.** ``CHANGE_SOURCES_FILE`` names, per service, the repository and GitHub environments or workflow
  files, or the Argo CD applications. Those exact paths are the connector's GET allowlist; nothing is listed or
  searched. A service without a mapping is recorded as *not queried* and nothing is sent for it.
- **Read-only.** GET only, through ``ReadOnlyHttp`` (no redirects, bounded, credential-free errors). GitHub's
  per-deployment status list is the one path with a variable part: a numeric deployment ID that GitHub returned.
- **Longer look-back.** A change that matters often precedes the first error by hours, so change queries cover
  ``CHANGE_LOOKBACK_HOURS`` (default 24 h) up to the end of the incident window. The provenance records it.
- **Correlation is not cause.** A deployment close to the onset is evidence that something changed, nothing more. The
  records carry what the provider recorded (time, version, status, author) and nothing is inferred beyond it, except
  an Argo CD redeploy of an earlier revision, which is labelled a rollback *inferred from the history*.
"""

from __future__ import annotations

import re
import ssl
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx

from opspilot_shared.connectors.base import HttpConnector, Limits
from opspilot_shared.connectors.change_sources import ChangeSources
from opspilot_shared.connectors.contract import (
    ConnectionStatus,
    ConnectorError,
    FetchResult,
    FetchWindow,
    QueryProvenance,
    QueryTemplate,
)
from opspilot_shared.uploads.model import EventRecord, EventType

MAX_EVENTS = 100  # change records per query
MAX_STATUS_LOOKUPS = 20  # GitHub deployment status lists fetched per query
MAX_DEPLOYMENT_PAGES = 3  # 100 deployments per page, newest first
DEFAULT_LOOKBACK_HOURS = 24.0
GITHUB_API = "https://api.github.com"

GITHUB_TEMPLATES = (
    QueryTemplate(
        id="gh_deployments",
        connector="github",
        label="Deployments to mapped environments",
        description="GitHub deployments of the mapped repository to its mapped environments, with each one's latest "
        "status, previous deployment and commit.",
        query="GET /repos/{repository}/deployments?environment={environment} (+ /deployments/{id}/statuses)",
        signal="event",
    ),
    QueryTemplate(
        id="gh_workflow_runs",
        connector="github",
        label="Runs of mapped deployment workflows",
        description="Runs of the mapped workflow files (the files that deploy this service), with their result. "
        "Off by default: deployments are the primary record; tick it for repositories that deploy without them.",
        query="GET /repos/{repository}/actions/workflows/{workflow}/runs?created={start}..{end}",
        signal="event",
        default=False,  # keeps the CloudWatch fixture story with change history inside the 40-query limit
    ),
)
ARGOCD_TEMPLATES = (
    QueryTemplate(
        id="argocd_history",
        connector="argocd",
        label="Argo CD sync history",
        description="Successful syncs recorded in the mapped applications' history, and a failed or running sync "
        "of the current operation.",
        query="GET /api/v1/applications/{application} (status.history, status.operationState)",
        signal="event",
    ),
)

_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")


def parse_time(raw: Any) -> datetime | None:
    """An RFC 3339 timestamp as both providers write it, or None. Never guessed."""
    if not isinstance(raw, str) or not _ISO.match(raw):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(UTC)


def _tz(raw: str) -> str:
    return "Z" if raw.endswith("Z") else raw[-6:]


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _login(obj: Any) -> str | None:
    return str(obj["login"])[:100] if isinstance(obj, dict) and isinstance(obj.get("login"), str) else None


class ChangeConnector(HttpConnector):
    """Common behaviour of the change-history connectors."""

    SIGNAL = "event"
    TEMPLATES: tuple[QueryTemplate, ...] = ()

    def __init__(
        self,
        *,
        url: str,
        token: str,
        sources: ChangeSources,
        limits: Limits,
        lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
        transport: httpx.AsyncBaseTransport | None = None,
        verify: ssl.SSLContext | bool = True,
    ) -> None:
        self.sources = sources
        self.lookback = timedelta(hours=lookback_hours)
        if not self.mapped_services():
            raise ConnectorError("not_configured", f"CHANGE_SOURCES_FILE maps no service to {self.NAME}")
        super().__init__(
            url=url,
            service_label="",
            templates=list(self.TEMPLATES),
            limits=limits,
            bearer_token=token,
            transport=transport,
            max_retries=1,
            max_retry_wait=10.0,
            verify=verify,
        )

    # -- scope ----------------------------------------------------------------------------------------------------
    def mapped_services(self) -> list[str]:
        return sorted(self.sources.mapped(self.KIND))

    def change_window(self, window: FetchWindow) -> FetchWindow:
        """From ``lookback`` before the end of the incident window (never later than its start) to its end."""
        return FetchWindow(start=min(window.start, window.end - self.lookback), end=window.end)

    def extra_info(self) -> dict[str, Any]:
        return {
            "mapped_services": self.mapped_services(),
            "lookback_hours": self.lookback.total_seconds() / 3600,
            "max_events_per_query": MAX_EVENTS,
        }

    async def services(self, window: FetchWindow) -> list[str]:
        return self.mapped_services()

    async def discover(self, window: FetchWindow) -> tuple[list[str], list[str]]:
        return self.mapped_services(), [f"services mapped to {self.NAME} in CHANGE_SOURCES_FILE (nothing is listed)"]

    # -- records --------------------------------------------------------------------------------------------------
    def _prov(
        self,
        t: QueryTemplate,
        service: str,
        window: FetchWindow,
        changes: dict[str, Any],
        requests: list[str] | None = None,
    ) -> QueryProvenance:
        """``requests``: the exact GET requests (path and parameters) that will be sent; the template text otherwise."""
        query = "; ".join(requests) if requests else t.query
        endpoint = requests[0].split(" ", 1)[1].split("?", 1)[0] if requests else t.query.split(" ", 2)[1]
        p = self.provenance(t, service, window, endpoint=endpoint, query=query[:2000], limit=MAX_EVENTS)
        p.changes = changes
        return p

    def not_queried(
        self, t: QueryTemplate, service: str, window: FetchWindow, why: str = "", changes: dict[str, Any] | None = None
    ) -> FetchResult:
        """Nothing was sent: the service (or this template's resource) is not mapped. Recorded so coverage stays
        explicit; it never counts as collected."""
        base = {"lookback_hours": self.lookback.total_seconds() / 3600}
        p = self._prov(t, service, window, {**base, **(changes or {}), "not_queried": True})
        p.status = "error"
        p.error = ConnectorError(
            "not_configured",
            why or f"{service} is not mapped to {self.NAME} in CHANGE_SOURCES_FILE; nothing was queried",
        ).as_dict()
        return FetchResult(provenance=p)

    def event(
        self,
        t: QueryTemplate,
        service: str,
        n: int,
        ts_raw: str,
        kind: EventType,
        type_original: str,
        summary: str,
        attributes: dict[str, Any],
    ) -> EventRecord | None:
        ts = parse_time(ts_raw)
        if ts is None:
            return None
        return EventRecord(
            ts=ts,
            ts_original=ts_raw,
            tz=_tz(ts_raw),
            service=service,
            service_source="query",
            source=f"{self.id}/{t.id}/{service}:event {n}",
            event_type=kind,
            type_original=type_original,
            summary=self.http.clean(summary, 300),
            attributes={k: (self.http.clean(v, 200) if isinstance(v, str) else v) for k, v in attributes.items()},
        )

    def explain(self, exc: ConnectorError) -> ConnectorError:
        return exc

    def failed(self, prov: QueryProvenance, exc: ConnectorError, started: float) -> FetchResult:
        exc = self.explain(exc)
        prov.status = "error"
        prov.error = {"kind": exc.kind, "message": self.http.clean(exc.message)}
        prov.duration_ms = round((time.perf_counter() - started) * 1000, 1)
        return FetchResult(provenance=prov)

    @staticmethod
    def finish(prov: QueryProvenance, events: list[EventRecord], started: float) -> FetchResult:
        events.sort(key=lambda e: e.ts)
        if len(events) > MAX_EVENTS:
            prov.truncated = True
            prov.issues.append(f"more than {MAX_EVENTS} changes in the look-back; only the newest {MAX_EVENTS} kept")
            events = events[-MAX_EVENTS:]
        for i, e in enumerate(events, 1):  # numbered in time order, so citations read naturally
            e.source = f"{e.source.rsplit(':', 1)[0]}:event {i}"
        prov.returned = len(events)
        prov.status = "ok" if events else "empty"
        prov.duration_ms = round((time.perf_counter() - started) * 1000, 1)
        return FetchResult(provenance=prov, events=events)


class GitHubConnector(ChangeConnector):
    KIND = "github"
    NAME = "GitHub"
    TEMPLATES = GITHUB_TEMPLATES

    def __init__(
        self,
        *,
        token: str,
        sources: ChangeSources,
        limits: Limits,
        api_url: str = GITHUB_API,
        lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not token:
            raise ConnectorError("not_configured", "set GITHUB_CHANGES_TOKEN (a fine-grained, read-only token)")
        self._classic = token.startswith(("ghp_", "gho_", "ghu_"))
        super().__init__(
            url=api_url or GITHUB_API,
            token=token,
            sources=sources,
            limits=limits,
            lookback_hours=lookback_hours,
            transport=transport,
        )
        # Protocol headers, not credentials (headers passed to the base class are scrubbed from messages as secrets).
        self.http._headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})

    def _scopes(self) -> list[tuple[str, Any]]:
        return [(s, self.sources.github(s)) for s in self.mapped_services()]

    def allowed_paths(self) -> list[str]:
        paths: list[str] = []
        for _, g in self._scopes():
            paths += [f"/repos/{g.repository}", f"/repos/{g.repository}/deployments"]
            paths += [f"/repos/{g.repository}/actions/workflows/{w}/runs" for w in g.workflows]
        return sorted(set(paths))

    def allowed_path_patterns(self) -> list[str]:
        repos = sorted({g.repository for _, g in self._scopes()})
        return [rf"/repos/{re.escape(r)}/deployments/[0-9]{{1,20}}/statuses" for r in repos]

    def extra_info(self) -> dict[str, Any]:
        info = super().extra_info()
        info["repositories"] = sorted({g.repository for _, g in self._scopes()})
        info["token_kind"] = "classic (can write; prefer fine-grained read-only)" if self._classic else "fine-grained"
        info["permissions"] = {"role": "fine-grained token: Metadata, Deployments and Actions read-only"}
        info["read_only_endpoints"] = [
            "GET /repos/{owner}/{repo}",
            "GET /repos/{owner}/{repo}/deployments",
            "GET /repos/{owner}/{repo}/deployments/{id}/statuses",
            "GET /repos/{owner}/{repo}/actions/workflows/{file}/runs",
        ]
        return info

    def explain(self, exc: ConnectorError) -> ConnectorError:
        if exc.status == 403:
            return ConnectorError(
                "permission_denied",
                "GitHub refused the request (403): the token lacks read access to this repository's Deployments or "
                "Actions, or the API rate limit was exceeded",
                status=403,
            )
        if exc.status == 404:
            return ConnectorError(
                "not_found",
                "GitHub answered 404: the repository or workflow file does not exist, or the token cannot see it",
                status=404,
            )
        return exc

    async def test(self) -> ConnectionStatus:
        now = datetime.now(UTC)
        t0 = time.perf_counter()
        repos = sorted({g.repository for _, g in self._scopes()})[:10]
        denied: list[str] = []
        for repo in repos:
            try:
                await self.http.get_json(f"/repos/{repo}/deployments", {"per_page": "1"})
            except ConnectorError as exc:
                exc = self.explain(exc)
                if exc.kind == "auth_error":
                    return ConnectionStatus(connector=self.id, status="auth_error", message=exc.message, checked_at=now)
                if exc.kind in ("unavailable", "timeout", "redirect_refused"):
                    return ConnectionStatus(
                        connector=self.id, status="unavailable", message=exc.message, checked_at=now
                    )
                denied.append(f"{repo}: {exc.kind}")
        note = " The token is a classic token, which can write: prefer a fine-grained read-only token." * self._classic
        if denied:
            return ConnectionStatus(
                connector=self.id,
                status="partial" if len(denied) < len(repos) else "permission_denied",
                message=f"GitHub answered, but {len(denied)} of {len(repos)} repositories could not be read "
                f"({'; '.join(denied[:3])}).{note}",
                checked_at=now,
            )
        return ConnectionStatus(
            connector=self.id,
            status="ok",
            message=f"GitHub answered; deployments of {len(repos)} mapped repositories are readable.{note}",
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            checked_at=now,
        )

    async def fetch(self, template: QueryTemplate, service: str, window: FetchWindow) -> FetchResult:
        t = self.template(template.id)
        self.check_window(window)
        scope = self.sources.github(service)
        cw = self.change_window(window)
        if scope is None:
            return self.not_queried(t, service, cw)
        started = time.perf_counter()
        changes: dict[str, Any] = {
            "repository": scope.repository,
            "lookback_hours": self.lookback.total_seconds() / 3600,
        }
        if t.id == "gh_deployments":
            changes["environments"] = list(scope.environments)
            if not scope.environments:
                why = f"no GitHub environment is mapped for {service}; its deployments were not queried"
                return self.not_queried(t, service, cw, why, changes)
            reqs = [f"GET /repos/{scope.repository}/deployments?environment={e}" for e in scope.environments]
            prov = self._prov(t, service, cw, changes, reqs)
            try:
                events = await self._deployments(t, service, scope.repository, scope.environments, cw, prov)
            except ConnectorError as exc:
                return self.failed(prov, exc, started)
            prov.pages = len(scope.environments)
            return self.finish(prov, events, started)
        changes["workflows"] = list(scope.workflows)
        if not scope.workflows:
            why = f"no deployment workflow file is mapped for {service}; its workflow runs were not queried"
            return self.not_queried(t, service, cw, why, changes)
        created = f"{cw.start:%Y-%m-%dT%H:%M:%SZ}..{cw.end:%Y-%m-%dT%H:%M:%SZ}"
        reqs = [f"GET /repos/{scope.repository}/actions/workflows/{w}/runs?created={created}" for w in scope.workflows]
        prov = self._prov(t, service, cw, changes, reqs)
        try:
            events = await self._runs(t, service, scope.repository, scope.workflows, cw, prov)
        except ConnectorError as exc:
            return self.failed(prov, exc, started)
        return self.finish(prov, events, started)

    async def _deployments(
        self,
        t: QueryTemplate,
        service: str,
        repo: str,
        environments: tuple[str, ...],
        cw: FetchWindow,
        prov: QueryProvenance,
    ) -> list[EventRecord]:
        events: list[EventRecord] = []
        lookups = 0
        for env in environments:
            rows: list[dict[str, Any]] = []
            for page in range(1, MAX_DEPLOYMENT_PAGES + 1):
                doc, _ = await self.http.get_json(
                    f"/repos/{repo}/deployments", {"environment": env, "per_page": "100", "page": str(page)}
                )
                if not isinstance(doc, list):
                    raise ConnectorError("invalid_response", "GitHub deployments: expected a JSON list")
                rows += [d for d in doc if isinstance(d, dict)]
                oldest = parse_time(rows[-1].get("created_at")) if rows else None
                if len(doc) < 100 or (oldest is not None and oldest < cw.start):
                    break
            else:
                prov.issues.append(f"{env}: more than {MAX_DEPLOYMENT_PAGES * 100} deployments; older ones not read")
            dated: list[tuple[datetime, dict[str, Any]]] = []
            for d in rows:
                created_at = parse_time(d.get("created_at"))
                if created_at is not None:
                    dated.append((created_at, d))
            dated.sort(key=lambda x: x[0])
            for i, (when, d) in enumerate(dated):
                if not cw.start <= when <= cw.end:
                    continue
                previous = dated[i - 1][1] if i > 0 else None
                state, finished = "unspecified", None
                if lookups < MAX_STATUS_LOOKUPS and isinstance(d.get("id"), int):
                    lookups += 1
                    state, finished = await self._status(repo, d["id"])
                elif lookups >= MAX_STATUS_LOOKUPS and not any(x.startswith("statuses read") for x in prov.issues):
                    prov.issues.append(f"statuses read for the first {MAX_STATUS_LOOKUPS} deployments only")
                ref = str(d.get("ref") or "")[:100]
                sha = str(d.get("sha") or "")[:40]
                desc = str(d.get("description") or "").strip()
                ev = self.event(
                    t,
                    service,
                    0,
                    str(d.get("created_at")),
                    EventType.DEPLOYMENT,
                    "github_deployment",
                    f"{repo} deployment of {ref or sha[:12]} to {env}" + (f": {desc}" if desc else ""),
                    {
                        "id": str(d.get("id")),
                        "version": ref or sha[:12] or None,
                        "previous_version": (str(previous.get("ref") or "")[:100] or None) if previous else None,
                        "status": state,
                        "finished_at": finished,
                        "author": _login(d.get("creator")),
                        "environment": env,
                        "repository": repo,
                        "sha": sha or None,
                        "task": str(d.get("task") or "")[:40] or None,
                    },
                )
                if ev is not None:
                    events.append(ev)
        return events

    async def _status(self, repo: str, deployment_id: int) -> tuple[str, str | None]:
        """Latest state of a deployment and when it first succeeded ('unspecified' when GitHub has none)."""
        doc, _ = await self.http.get_json(f"/repos/{repo}/deployments/{deployment_id}/statuses", {"per_page": "30"})
        rows = [s for s in doc if isinstance(s, dict)] if isinstance(doc, list) else []
        if not rows:
            return "unspecified", None
        latest = max(rows, key=lambda s: str(s.get("created_at") or ""))
        ok = sorted(str(s.get("created_at")) for s in rows if s.get("state") == "success" and s.get("created_at"))
        return str(latest.get("state") or "unspecified")[:40], (ok[0] if ok else None)

    async def _runs(
        self,
        t: QueryTemplate,
        service: str,
        repo: str,
        workflows: tuple[str, ...],
        cw: FetchWindow,
        prov: QueryProvenance,
    ) -> list[EventRecord]:
        created = f"{cw.start:%Y-%m-%dT%H:%M:%SZ}..{cw.end:%Y-%m-%dT%H:%M:%SZ}"
        events: list[EventRecord] = []
        for wf in workflows:
            doc, _ = await self.http.get_json(
                f"/repos/{repo}/actions/workflows/{wf}/runs", {"created": created, "per_page": "100"}
            )
            runs = doc.get("workflow_runs") if isinstance(doc, dict) else None
            if not isinstance(runs, list):
                raise ConnectorError("invalid_response", "GitHub workflow runs: expected 'workflow_runs'")
            total = doc.get("total_count")
            if isinstance(total, int) and total > len(runs):
                prov.truncated = True
                prov.issues.append(f"{wf}: {total} runs in the look-back; only the newest {len(runs)} read")
            for r in runs:
                if not isinstance(r, dict):
                    continue
                when = str(r.get("run_started_at") or r.get("created_at") or "")
                done = r.get("status") == "completed"
                ev = self.event(
                    t,
                    service,
                    0,
                    when,
                    EventType.DEPLOYMENT,
                    "github_workflow_run",
                    f"{repo} {r.get('name') or wf} run #{r.get('run_number')}: {r.get('display_title') or ''}".strip(),
                    {
                        "id": str(r.get("id")),
                        "version": str(r.get("head_sha") or "")[:12] or None,
                        "status": str((r.get("conclusion") if done else r.get("status")) or "unspecified")[:40],
                        "finished_at": r.get("updated_at") if done else None,
                        "author": _login(r.get("triggering_actor")) or _login(r.get("actor")),
                        "workflow": wf,
                        "repository": repo,
                        "branch": str(r.get("head_branch") or "")[:100] or None,
                        "trigger": str(r.get("event") or "")[:40] or None,
                        "attempt": r.get("run_attempt") if isinstance(r.get("run_attempt"), int) else None,
                    },
                )
                if ev is not None and cw.start <= ev.ts <= cw.end:
                    events.append(ev)
        return events


class ArgoCDConnector(ChangeConnector):
    KIND = "argocd"
    NAME = "Argo CD"
    TEMPLATES = ARGOCD_TEMPLATES

    def __init__(
        self,
        *,
        url: str,
        token: str,
        sources: ChangeSources,
        limits: Limits,
        lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not url.strip():
            raise ConnectorError("not_configured", "set ARGOCD_URL")
        if not token:
            raise ConnectorError("not_configured", "set ARGOCD_TOKEN (a read-only project role or account token)")
        super().__init__(
            url=url, token=token, sources=sources, limits=limits, lookback_hours=lookback_hours, transport=transport
        )

    def _apps(self) -> list[str]:
        out: list[str] = []
        for s in self.mapped_services():
            a = self.sources.argocd(s)
            out += list(a.applications) if a else []
        return sorted(set(out))

    def allowed_paths(self) -> list[str]:
        return ["/api/version", *(f"/api/v1/applications/{a}" for a in self._apps())]

    def extra_info(self) -> dict[str, Any]:
        return {
            **super().extra_info(),
            "applications": self._apps(),
            "permissions": {"role": "an Argo CD role allowed only applications, get, on the mapped applications"},
            "read_only_endpoints": ["GET /api/version", "GET /api/v1/applications/{name}"],
        }

    def explain(self, exc: ConnectorError) -> ConnectorError:
        if exc.status == 403:
            return ConnectorError(
                "permission_denied",
                "Argo CD refused the request (403): the token's role cannot get this application",
                status=403,
            )
        if exc.status == 404:
            return ConnectorError(
                "not_found",
                "Argo CD answered 404: the application does not exist or the token's role cannot see it",
                status=404,
            )
        return exc

    async def test(self) -> ConnectionStatus:
        now = datetime.now(UTC)
        t0 = time.perf_counter()
        version = None
        apps = self._apps()[:10]
        denied: list[str] = []
        try:
            doc, _ = await self.http.get_json("/api/version")
            if isinstance(doc, dict) and isinstance(doc.get("Version"), str):
                version = doc["Version"][:40]
            for app in apps:
                try:
                    await self.http.get_json(f"/api/v1/applications/{app}")
                except ConnectorError as exc:
                    if exc.status not in (403, 404):
                        raise
                    denied.append(f"{app}: {self.explain(exc).kind}")
        except ConnectorError as exc:
            exc = self.explain(exc)
            status: Literal["auth_error", "permission_denied", "unavailable", "error"] = "error"
            if exc.kind in ("auth_error", "permission_denied"):
                status = "auth_error" if exc.kind == "auth_error" else "permission_denied"
            elif exc.kind in ("unavailable", "timeout", "redirect_refused"):
                status = "unavailable"
            return ConnectionStatus(connector=self.id, status=status, message=exc.message, checked_at=now)
        answered = "Argo CD answered" + (f" (version {version})" if version else "")
        if denied:
            return ConnectionStatus(
                connector=self.id,
                status="partial" if len(denied) < len(apps) else "permission_denied",
                message=f"{answered}, but {len(denied)} of {len(apps)} mapped applications could not be read "
                f"({'; '.join(denied[:3])})",
                version=version,
                checked_at=now,
            )
        return ConnectionStatus(
            connector=self.id,
            status="ok",
            message=f"{answered}; the {len(apps)} mapped applications are readable",
            version=version,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            checked_at=now,
        )

    async def fetch(self, template: QueryTemplate, service: str, window: FetchWindow) -> FetchResult:
        t = self.template(template.id)
        self.check_window(window)
        scope = self.sources.argocd(service)
        cw = self.change_window(window)
        if scope is None:
            return self.not_queried(t, service, cw)
        started = time.perf_counter()
        prov = self._prov(
            t,
            service,
            cw,
            {"applications": list(scope.applications), "lookback_hours": self.lookback.total_seconds() / 3600},
            [f"GET /api/v1/applications/{a}" for a in scope.applications],
        )
        events: list[EventRecord] = []
        try:
            for app in scope.applications:
                doc, _ = await self.http.get_json(f"/api/v1/applications/{app}")
                if not isinstance(doc, dict) or not isinstance(doc.get("status"), dict):
                    raise ConnectorError("invalid_response", "Argo CD application: expected a 'status' object")
                events += self._history(t, service, app, doc["status"], cw, prov)
        except ConnectorError as exc:
            return self.failed(prov, exc, started)
        prov.pages = len(scope.applications)
        return self.finish(prov, events, started)

    def _history(
        self,
        t: QueryTemplate,
        service: str,
        app: str,
        status: dict[str, Any],
        cw: FetchWindow,
        prov: QueryProvenance,
    ) -> list[EventRecord]:
        history = [h for h in status.get("history") or [] if isinstance(h, dict)]
        history.sort(key=lambda h: str(h.get("deployedAt") or ""))
        events: list[EventRecord] = []
        seen: list[str] = []
        for i, h in enumerate(history):
            rev = str(h.get("revision") or "")[:64]
            previous = str(history[i - 1].get("revision") or "")[:64] if i > 0 else None
            rollback = bool(rev) and rev in seen[:-1] and rev != previous
            seen.append(rev)
            when = parse_time(h.get("deployedAt"))
            if when is None or not cw.start <= when <= cw.end:
                continue
            src = _obj(h.get("source"))
            who = _obj(h.get("initiatedBy"))
            version = str(src.get("targetRevision") or "")[:100] if src.get("chart") else rev[:12]
            ev = self.event(
                t,
                service,
                0,
                str(h.get("deployedAt")),
                EventType.ROLLBACK if rollback else EventType.DEPLOYMENT,
                "argocd_sync",
                f"Argo CD {app} synced to {version or 'an unrecorded revision'}"
                + (" (a revision deployed earlier: rollback inferred from the history)" if rollback else ""),
                {
                    "id": f"{app}#{h.get('id')}",
                    "version": version or None,
                    "previous_version": (previous[:12] if previous else None),
                    "status": "Succeeded",  # Argo CD records only successful syncs in the history
                    "started_at": h.get("deployStartedAt") if isinstance(h.get("deployStartedAt"), str) else None,
                    "finished_at": h.get("deployedAt"),
                    "author": (str(who.get("username"))[:100] if who.get("username") else None)
                    or ("automated sync" if who.get("automated") else None),
                    "application": app,
                    "repository": str(src.get("repoURL") or "")[:200] or None,
                    "path": str(src.get("path") or src.get("chart") or "")[:200] or None,
                },
            )
            if ev is not None:
                events.append(ev)
        op = _obj(status.get("operationState"))
        phase = str(op.get("phase") or "")
        started_raw = op.get("startedAt")
        when = parse_time(started_raw)
        if phase in ("Failed", "Error", "Running", "Terminating") and when and cw.start <= when <= cw.end:
            sync = _obj(op.get("syncResult"))
            operation = _obj(op.get("operation"))
            who = _obj(operation.get("initiatedBy"))
            rev = str(sync.get("revision") or "")[:12]
            ev = self.event(
                t,
                service,
                0,
                str(started_raw),
                EventType.DEPLOYMENT,
                "argocd_operation",
                f"Argo CD {app} sync {phase.lower()}"
                + (f" at revision {rev}" if rev else "")
                + (f": {op.get('message')}" if op.get("message") else ""),
                {
                    "id": f"{app}#operation",
                    "version": rev or None,
                    "status": phase,
                    "finished_at": op.get("finishedAt") if isinstance(op.get("finishedAt"), str) else None,
                    "author": (str(who.get("username"))[:100] if who.get("username") else None)
                    or ("automated sync" if who.get("automated") else None),
                    "application": app,
                },
            )
            if ev is not None:
                events.append(ev)
        if not history and not events:
            prov.issues.append(f"{app}: Argo CD returned no sync history (it keeps a limited number of entries)")
        return events
