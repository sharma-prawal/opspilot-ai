"""Custom adapters as a supported extension point (v0.15).

Two kinds of custom adapter add a connector without changing OpsPilot's source:

- **Entry-point plugins.** A separately installed Python package declares an entry point in the
  ``opspilot.connectors`` group whose object is a :class:`ConnectorPlugin`. Installed plugins are *never* loaded just
  because they are installed: only entry points named in ``CONNECTOR_PLUGINS`` (comma-separated) are imported. A
  listed plugin that is not installed, fails to import, is not a ``ConnectorPlugin``, or claims a built-in or already
  used kind is reported as a problem and skipped.
- **Declarative JSON-over-HTTP adapters** (``opspilot_shared.connectors.declarative``), described in a YAML file.

Both are shown as *custom, unverified* and run behind :class:`CustomConnector`, a guard that enforces the contract at
run time whatever the adapter does: the window and service are validated before the adapter sees them; a fetch that
raises anything but ``invalid_request``, hangs past its deadline or returns an inconsistent result becomes a typed
error in the provenance; record counts are capped; log text is redacted again; and the adapter's declared secrets are
scrubbed from every string it returns. The conformance kit (``opspilot_shared.connectors.conformance``) checks the
adapter itself before it is deployed.

A plugin is ordinary Python running inside the API process. The guard bounds what reaches the evidence, not what the
code can do, so install only plugins you would trust with this process's environment (docs/integrations/
CUSTOM_ADAPTERS.md).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib import metadata
from typing import Any

import httpx

from opspilot_shared.connectors.base import Limits
from opspilot_shared.connectors.contract import (
    BUILT_IN_KINDS,
    KIND_PATTERN,
    ConnectionStatus,
    ConnectorError,
    FetchResult,
    FetchWindow,
    QueryProvenance,
    QueryTemplate,
    Signal,
    TelemetryConnector,
)
from opspilot_shared.connectors.templates import _SERVICE
from opspilot_shared.redaction import REDACTED
from opspilot_shared.uploads.parse import scrub

ENTRY_POINT_GROUP = "opspilot.connectors"
MAX_CUSTOM = 8  # custom adapters (plugins plus declarative) one deployment may enable
MAX_SPANS = 5000
_KIND = re.compile(KIND_PATTERN)
_ENTRY = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
_STATUSES = {
    "ok",
    "partial",
    "not_configured",
    "auth_error",
    "permission_denied",
    "rate_limited",
    "unavailable",
    "error",
}


@dataclass(frozen=True)
class PluginContext:
    """What OpsPilot hands a plugin when it builds its connector.

    ``env`` holds only the variables whose names start with the plugin's prefix (``<KIND>_``, upper case), read from
    the process environment and the repository ``.env``. A value read through :meth:`secret` is registered so the
    guard scrubs it from everything the connector returns. ``transport`` is for tests (an ``httpx.MockTransport``)."""

    kind: str
    env: Mapping[str, str]
    limits: Limits
    templates: tuple[QueryTemplate, ...]
    transport: httpx.AsyncBaseTransport | None = None
    secrets: list[str] = field(default_factory=list)

    def setting(self, name: str, default: str = "") -> str:
        """The setting ``<KIND>_<name>``; an unset or blank value gives ``default`` (as a blank line in .env would)."""
        return self.env.get(f"{self.kind.upper()}_{name}", "").strip() or default

    def secret(self, name: str) -> str:
        value = self.env.get(f"{self.kind.upper()}_{name}", "")
        if value:
            self.secrets.append(value)
        return value


@dataclass(frozen=True)
class ConnectorPlugin:
    """The object an ``opspilot.connectors`` entry point must point at.

    ``build`` returns the connector, or ``None`` when the plugin's settings are absent (shown as not configured, with
    ``env_hint``); it raises ``ConnectorError('not_configured')`` for an invalid configuration. ``templates`` are the
    plugin's built-in templates (``source="plugin"``); ``check_template`` validates templates an operator adds for this
    kind in ``TELEMETRY_TEMPLATES_FILE`` (raise ``ValueError`` to refuse one)."""

    kind: str
    name: str
    signals: tuple[Signal, ...]
    env_hint: str
    build: Callable[[PluginContext], TelemetryConnector | None]
    templates: tuple[QueryTemplate, ...] = ()
    check_template: Callable[[QueryTemplate], None] | None = None
    docs_url: str | None = None


@dataclass
class CustomSpec:
    """One enabled custom adapter, before its connector is built."""

    kind: str
    name: str
    signals: tuple[Signal, ...]
    env_hint: str
    origin: dict[str, Any]  # {"source": "plugin"|"declarative", "package", "version", "entry_point"|"file"}
    templates: tuple[QueryTemplate, ...]
    check_template: Callable[[QueryTemplate], None]
    build: Callable[[PluginContext], TelemetryConnector | None]


def _no_check(t: QueryTemplate) -> None:
    raise ValueError(f"{t.id}: this custom adapter does not accept templates from the templates file")


def enabled_names(raw: str) -> tuple[list[str], list[str]]:
    """Entry-point names from ``CONNECTOR_PLUGINS`` and problems with the setting itself."""
    names: list[str] = []
    problems: list[str] = []
    for item in (p.strip() for p in raw.split(",")):
        if not item:
            continue
        if not _ENTRY.match(item):
            problems.append(f"CONNECTOR_PLUGINS: {item[:40]!r} is not a plugin name (lower-case letters, digits, _)")
        elif item not in names:
            names.append(item)
    if len(names) > MAX_CUSTOM:
        problems.append(f"CONNECTOR_PLUGINS names {len(names)} plugins; at most {MAX_CUSTOM} are loaded")
        names = names[:MAX_CUSTOM]
    return names, problems


def installed_plugins() -> dict[str, metadata.EntryPoint]:
    """Installed ``opspilot.connectors`` entry points by name. Listing them does not import anything."""
    return {ep.name: ep for ep in metadata.entry_points(group=ENTRY_POINT_GROUP)}


def load_plugins(raw: str) -> tuple[list[CustomSpec], dict[str, str]]:
    """Import the plugins named in ``CONNECTOR_PLUGINS``. Returns their specs and problems keyed by name."""
    names, setting_problems = enabled_names(raw)
    problems: dict[str, str] = {f"plugins:{i}": p for i, p in enumerate(setting_problems)}
    if not names:
        return [], problems
    available = installed_plugins()
    specs: list[CustomSpec] = []
    for name in names:
        ep = available.get(name)
        if ep is None:
            problems[name] = f"plugin {name!r} is listed in CONNECTOR_PLUGINS but not installed in this environment"
            continue
        try:
            obj = ep.load()
        except Exception as exc:
            problems[name] = f"plugin {name!r} could not be imported: {type(exc).__name__}: {str(exc)[:160]}"
            continue
        if not isinstance(obj, ConnectorPlugin):
            problems[name] = f"plugin {name!r} does not point at an opspilot ConnectorPlugin"
            continue
        dist = ep.dist
        specs.append(
            CustomSpec(
                kind=obj.kind,
                name=obj.name[:60],
                signals=tuple(obj.signals),
                env_hint=obj.env_hint[:200],
                origin={
                    "source": "plugin",
                    "entry_point": name,
                    "package": dist.metadata["Name"] if dist else None,
                    "version": dist.version if dist else None,
                    "docs_url": obj.docs_url,
                },
                templates=tuple(obj.templates),
                check_template=obj.check_template or _no_check,
                build=obj.build,
            )
        )
    return specs, problems


def admit(specs: Iterable[CustomSpec]) -> tuple[list[CustomSpec], dict[str, str]]:
    """Specs whose kind and templates are acceptable; problems for the rest (a kind is used once, never a built-in)."""
    ok: list[CustomSpec] = []
    problems: dict[str, str] = {}
    used: set[str] = set(BUILT_IN_KINDS)
    for spec in specs:
        where = spec.origin.get("entry_point") or spec.origin.get("file") or spec.kind
        if not _KIND.match(spec.kind):
            problems[str(where)] = f"custom adapter {where!r}: kind {spec.kind[:40]!r} is not a lower-case slug"
            continue
        if spec.kind in used:
            problems[spec.kind] = f"custom adapter {where!r}: kind {spec.kind!r} is already used by another connector"
            continue
        bad = [s for s in spec.signals if s not in ("log", "metric", "span")]
        if not spec.signals or bad:
            problems[spec.kind] = f"custom adapter {spec.kind!r}: signals must be log, metric and/or span"
            continue
        wrong = [t.id for t in spec.templates if t.connector != spec.kind or t.signal not in spec.signals]
        if wrong:
            problems[spec.kind] = (
                f"custom adapter {spec.kind!r}: templates {wrong[:3]} must name this kind and one of its signals"
            )
            continue
        if len(ok) >= MAX_CUSTOM:
            problems[spec.kind] = f"custom adapter {spec.kind!r} skipped: at most {MAX_CUSTOM} custom adapters"
            continue
        used.add(spec.kind)
        ok.append(spec)
    return ok, problems


def build_custom(
    spec: CustomSpec,
    *,
    env: Mapping[str, str],
    limits: Limits,
    templates: Iterable[QueryTemplate],
    transport: httpx.AsyncBaseTransport | None,
) -> CustomConnector | None:
    """Build and guard one custom connector; ``None`` when it is not configured. Raises ``ConnectorError``."""
    prefix = f"{spec.kind.upper()}_"
    ctx = PluginContext(
        kind=spec.kind,
        env={k: v for k, v in env.items() if k.startswith(prefix)},
        limits=limits,
        templates=tuple(t for t in templates if t.connector == spec.kind),
        transport=transport,
    )
    try:
        inner = spec.build(ctx)
    except ConnectorError:
        raise
    except Exception as exc:
        raise ConnectorError(
            "not_configured", f"{spec.name} could not be set up: {type(exc).__name__}: {_scrub(str(exc), ctx.secrets)}"
        ) from exc
    if inner is None:
        return None
    if inner.kind != spec.kind or inner.id != spec.kind:
        raise ConnectorError("not_configured", f"{spec.name} built a connector for {inner.kind!r}, not {spec.kind!r}")
    return CustomConnector(inner, spec, limits, ctx.secrets)


def _scrub(text: str, secrets: Iterable[str]) -> str:
    for s in secrets:
        if s and len(s) >= 4:
            text = text.replace(s, REDACTED)
    return text


def _scrub_obj(value: Any, secrets: list[str], depth: int = 0) -> Any:
    if depth > 6:
        return None
    if isinstance(value, str):
        return _scrub(value, secrets)
    if isinstance(value, dict):
        return {str(k)[:60]: _scrub_obj(v, secrets, depth + 1) for k, v in list(value.items())[:60]}
    if isinstance(value, list | tuple):
        return [_scrub_obj(v, secrets, depth + 1) for v in list(value)[:200]]
    return value


class CustomConnector:
    """Runs a custom adapter inside the contract (see the module docstring). Implements ``TelemetryConnector``."""

    def __init__(self, inner: TelemetryConnector, spec: CustomSpec, limits: Limits, secrets: list[str]) -> None:
        self.inner = inner
        self.spec = spec
        self.limits = limits
        self._secrets = secrets
        # one fetch may page or poll; a hung adapter is cut off well before a request handler would be
        self.deadline = max(5.0, limits.timeout * 3)

    # -- identity -----------------------------------------------------------------------------------------------
    @property
    def id(self) -> str:
        return self.spec.kind

    @property
    def kind(self) -> str:
        return self.spec.kind

    @property
    def signal(self) -> Signal:
        sig = self.inner.signal
        return sig if sig in self.spec.signals else self.spec.signals[0]

    @property
    def signals(self) -> tuple[Signal, ...]:
        return self.spec.signals

    def templates(self) -> list[QueryTemplate]:
        return [t for t in self.inner.templates() if t.connector == self.kind and t.signal in self.spec.signals]

    def info(self) -> dict[str, Any]:
        try:
            raw = self.inner.info()
        except Exception as exc:
            raw = {"problem": f"info() failed: {type(exc).__name__}"}
        info: dict[str, Any] = _scrub_obj(raw if isinstance(raw, dict) else {}, self._secrets)
        info.update(
            {
                "id": self.id,
                "kind": self.kind,
                "name": self.spec.name,
                "signal": self.signal,
                "signals": list(self.signals),
                "configured": True,
                "templates": [t.model_dump() for t in self.templates()],
                "limits": self.limits.as_dict(),
                "custom": {**self.spec.origin, "verified": False},
            }
        )
        return info

    # -- reads --------------------------------------------------------------------------------------------------
    def _check_window(self, window: FetchWindow) -> None:
        if window.start.tzinfo is None or window.end.tzinfo is None:
            raise ConnectorError("invalid_request", "start and end need a timezone")
        if window.end <= window.start:
            raise ConnectorError("invalid_request", "end must be after start")
        if window.end - window.start > self.limits.max_window:
            hours = self.limits.max_window.total_seconds() / 3600
            raise ConnectorError("invalid_request", f"the time window is longer than the {hours:g} h limit")
        if window.end > datetime.now(UTC) + timedelta(minutes=5):
            raise ConnectorError("invalid_request", "the time window ends in the future")

    async def test(self) -> ConnectionStatus:
        now = datetime.now(UTC)
        try:
            status = await asyncio.wait_for(self.inner.test(), self.deadline)
        except TimeoutError:
            return ConnectionStatus(
                connector=self.id, status="unavailable", message="no answer within the deadline", checked_at=now
            )
        except ConnectorError as exc:
            kind = exc.kind if exc.kind in _STATUSES else "error"
            return ConnectionStatus(
                connector=self.id,
                status=kind,  # type: ignore[arg-type]
                message=_scrub(exc.message, self._secrets),
                checked_at=now,
            )
        except Exception as exc:
            return ConnectionStatus(
                connector=self.id, status="error", message=f"the adapter failed: {type(exc).__name__}", checked_at=now
            )
        if not isinstance(status, ConnectionStatus):
            return ConnectionStatus(
                connector=self.id, status="error", message="the adapter returned no connection status", checked_at=now
            )
        status.connector = self.id
        status.message = _scrub(status.message, self._secrets)[:400]
        return status

    async def services(self, window: FetchWindow) -> list[str]:
        self._check_window(window)
        try:
            raw = await asyncio.wait_for(self.inner.services(window), self.deadline)
        except TimeoutError as exc:
            raise ConnectorError("timeout", f"{self.spec.name} did not list services in time") from exc
        except ConnectorError as exc:
            raise ConnectorError(exc.kind, _scrub(exc.message, self._secrets), status=exc.status) from None
        except Exception as exc:
            raise ConnectorError("invalid_response", f"the adapter failed: {type(exc).__name__}") from None
        return sorted({s for s in raw if isinstance(s, str) and _SERVICE.match(s)})[:200]

    async def fetch(self, template: QueryTemplate, service: str, window: FetchWindow) -> FetchResult:
        self._check_window(window)
        if not _SERVICE.match(service):
            raise ConnectorError("invalid_request", "service must be a lower-case slug such as checkout-api")
        if template not in self.templates():
            raise ConnectorError("invalid_request", f"unknown {self.spec.name} template {template.id!r}")
        try:
            result = await asyncio.wait_for(self.inner.fetch(template, service, window), self.deadline)
        except ConnectorError as exc:
            if exc.kind == "invalid_request":
                raise ConnectorError("invalid_request", _scrub(exc.message, self._secrets)) from None
            return self._failed(template, service, window, exc.kind, exc.message)
        except TimeoutError:
            return self._failed(template, service, window, "timeout", f"no result within {self.deadline:g} s")
        except Exception as exc:
            return self._failed(
                template, service, window, "invalid_response", f"the adapter failed: {type(exc).__name__}"
            )
        problem = self._inconsistent(result, template, service, window)
        if problem:
            return self._failed(
                template, service, window, "invalid_response", f"inconsistent adapter result: {problem}"
            )
        return self._cleaned(result)

    # -- guard helpers ------------------------------------------------------------------------------------------
    def _failed(self, t: QueryTemplate, service: str, window: FetchWindow, kind: str, message: str) -> FetchResult:
        prov = QueryProvenance(
            id=f"{self.id}/{t.id}/{service}",
            connector=self.kind,
            connector_name=self.spec.name,
            signal=t.returns,
            endpoint="(custom adapter)",
            template=t.id,
            template_label=t.label,
            service=service,
            query=t.query,
            start=window.start,
            end=window.end,
            status="error",
            error={"kind": kind, "message": _scrub(message, self._secrets)[:300]},
            unit=t.unit,
            fetched_at=datetime.now(UTC),
        )
        return FetchResult(provenance=prov)

    def _inconsistent(self, r: Any, t: QueryTemplate, service: str, window: FetchWindow) -> str | None:
        if not isinstance(r, FetchResult):
            return "not a FetchResult"
        p = r.provenance
        expected = f"{self.id}/{t.id}/{service}"
        if p.id != expected or p.connector != self.kind or p.template != t.id or p.service != service:
            return f"provenance names {p.id!r}, expected {expected!r}"
        if p.start != window.start or p.end != window.end:
            return "provenance window differs from the requested window"
        if p.returns != t.returns:
            return f"provenance signal {p.returns!r} differs from the template's {t.returns!r}"
        records = [*r.logs, *r.metrics, *r.spans, *r.events]
        if r.events:
            return "custom adapters cannot return change events"
        other = {"log": r.metrics or r.spans, "metric": r.logs or r.spans, "span": r.logs or r.metrics}[t.returns]
        if other:
            return f"a {t.returns} template returned records of another signal"
        if any(not rec.source.startswith(f"{expected}:") for rec in records):
            return "a record's source does not start with the query id"
        if p.status == "error" and records:
            return "an errored query returned records"
        if (p.status == "ok" and not records) or (p.status == "empty" and records):
            return f"status {p.status!r} does not match {len(records)} record(s)"
        if p.returned != len(records):
            return f"returned={p.returned} but {len(records)} record(s) were sent"
        if len(r.logs) > self.limits.max_log_lines or len(r.spans) > MAX_SPANS:
            return "more records than the configured limit"
        if r.metrics and len({tuple(sorted(m.labels.items())) for m in r.metrics}) > self.limits.max_series:
            return "more series than the configured limit"
        return None

    def _cleaned(self, r: FetchResult) -> FetchResult:
        p = r.provenance
        p.connector_name = self.spec.name
        if p.error:
            p.error = {k: _scrub(str(v), self._secrets)[:300] for k, v in p.error.items()}
        p.query = _scrub(p.query, self._secrets)
        p.issues = [_scrub(i, self._secrets)[:300] for i in p.issues[:10]]
        p.link = None  # a custom adapter's link is not checked; never shown as a trusted deep link
        for rec in r.logs:  # defense in depth: the adapter should already have redacted with log_line_fields
            text, n = scrub(_scrub(rec.message, self._secrets))
            if text != rec.message:
                rec.message = text
                p.redactions += max(n, 1)
            for k, v in list(rec.attributes.items()):
                if isinstance(v, str):
                    clean, m = scrub(_scrub(v, self._secrets))
                    if clean != v:
                        rec.attributes[k] = clean
                        p.redactions += max(m, 1)
        for sp in r.spans:
            for k, v in list(sp.attributes.items()):
                if isinstance(v, str):
                    clean, m = scrub(_scrub(v, self._secrets))
                    if clean != v:
                        sp.attributes[k] = clean
                        p.redactions += max(m, 1)
        return r
