"""v0.15 custom adapters: allowlisted plugin loading, the run-time guard and declarative adapter files."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from opspilot_shared.config import Settings
from opspilot_shared.connectors import plugins
from opspilot_shared.connectors.conformance import Scenario
from opspilot_shared.connectors.contract import (
    ConnectionStatus,
    ConnectorError,
    FetchResult,
    FetchWindow,
    QueryProvenance,
    QueryTemplate,
)
from opspilot_shared.connectors.declarative import load_declarative
from opspilot_shared.connectors.plugins import ConnectorPlugin, PluginContext, admit, enabled_names, load_plugins
from opspilot_shared.connectors.registry import ConnectorRegistry
from opspilot_shared.connectors.snapshot import SourceSelection, collect
from opspilot_shared.uploads.model import LogRecord
from tests.unit.test_conformance_kit import ADAPTER, SECRET, orders_backend

WINDOW = FetchWindow(start=datetime(2026, 11, 12, 8, 0, tzinfo=UTC), end=datetime(2026, 11, 12, 10, 0, tzinfo=UTC))
TPL = QueryTemplate(id="logs", connector="acme", label="Logs", query="all logs", signal="log", source="plugin")


class Acme:
    """A plugin connector whose behaviour each test chooses."""

    id = kind = "acme"
    signal = "log"
    signals = ("log",)

    def __init__(self, ctx: PluginContext, mode: str = "ok") -> None:
        self.ctx = ctx
        self.mode = mode
        self.token = ctx.secret("TOKEN")
        self.seen: list[str] = []

    def info(self) -> dict[str, Any]:
        return {"endpoint": "https://acme.test", "note": f"token {self.token}"}

    def templates(self) -> list[QueryTemplate]:
        return list(self.ctx.templates)

    async def test(self) -> ConnectionStatus:
        if self.mode == "raise":
            raise RuntimeError("boom")
        return ConnectionStatus(
            connector="acme", status="ok", message=f"acme ok {self.token}", checked_at=datetime.now(UTC)
        )

    async def services(self, window: FetchWindow) -> list[str]:
        return ["checkout-api", "Not A Slug", "payment-service"]

    async def fetch(self, template: QueryTemplate, service: str, window: FetchWindow) -> FetchResult:
        self.seen.append(service)
        if self.mode == "raise":
            raise RuntimeError(f"crashed with {self.token}")
        if self.mode == "hang":
            await asyncio.sleep(3600)
        qid = f"acme/{template.id}/{service}" if self.mode != "wrong_id" else "acme/other/x"
        n = 3 if self.mode != "flood" else self.ctx.limits.max_log_lines + 5
        logs = [
            LogRecord(
                ts=window.start + timedelta(minutes=i),
                ts_original=str(i),
                tz="UTC",
                service=service,
                service_source="query",
                source=f"{qid}:entry {i + 1}",
                level="ERROR",
                message=f"declined token={self.token} {i}" if self.mode == "leak" else f"declined {i}",
            )
            for i in range(n)
        ]
        prov = QueryProvenance(
            id=qid,
            connector="acme",
            connector_name="whatever",
            signal="log",
            endpoint="/logs",
            template=template.id,
            template_label=template.label,
            service=service,
            query="all logs",
            start=window.start,
            end=window.end,
            status="ok",
            returned=len(logs),
            fetched_at=datetime.now(UTC),
        )
        return FetchResult(provenance=prov, logs=logs)


def acme_plugin(mode: str = "ok", **kw: Any) -> ConnectorPlugin:
    def build(ctx: PluginContext) -> Acme | None:
        if not ctx.setting("URL"):
            return None
        return Acme(ctx, mode)

    return ConnectorPlugin(
        kind=kw.get("kind", "acme"),
        name="Acme Logs",
        signals=kw.get("signals", ("log",)),
        env_hint="ACME_URL and ACME_TOKEN",
        build=build,
        templates=kw.get("templates", (TPL,)),
        check_template=kw.get("check_template"),
    )


class FakeEntryPoint:
    def __init__(self, name: str, obj: Any) -> None:
        self.name = name
        self.obj = obj
        self.dist = None

    def load(self) -> Any:
        if isinstance(self.obj, Exception):
            raise self.obj
        return self.obj


def install(monkeypatch: pytest.MonkeyPatch, **eps: Any) -> None:
    monkeypatch.setattr(plugins, "installed_plugins", lambda: {n: FakeEntryPoint(n, o) for n, o in eps.items()})
    monkeypatch.setattr("opspilot_shared.connectors.registry.installed_plugins", plugins.installed_plugins)


def registry(monkeypatch: pytest.MonkeyPatch, env: dict[str, str] | None = None, **settings: Any) -> ConnectorRegistry:
    s = Settings(_env_file=None, **settings)  # type: ignore[call-arg]
    return ConnectorRegistry.from_settings(s, environ=env or {})


# -- loading --------------------------------------------------------------------------------------------------------
def test_plugin_names_are_validated_and_bounded() -> None:
    names, problems = enabled_names(" acme, acme ,Bad-Name, " + ",".join(f"p{i}x" for i in range(9)))
    assert names[0] == "acme" and len(names) == plugins.MAX_CUSTOM
    assert any("Bad-Name" in p for p in problems) and any("at most" in p for p in problems)


def test_only_listed_plugins_are_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded: list[str] = []

    class Spy(FakeEntryPoint):
        def load(self) -> Any:
            loaded.append(self.name)
            return super().load()

    monkeypatch.setattr(
        plugins,
        "installed_plugins",
        lambda: {"acme": Spy("acme", acme_plugin()), "other": Spy("other", acme_plugin(kind="other"))},
    )
    specs, problems = load_plugins("acme,missing")
    assert [s.kind for s in specs] == ["acme"] and loaded == ["acme"]  # "other" is installed but never imported
    assert "not installed" in problems["missing"]


@pytest.mark.parametrize(
    ("obj", "needle"),
    [(ImportError("no module named acme_sdk"), "could not be imported"), (object(), "does not point at")],
)
def test_broken_plugins_are_reported(monkeypatch: pytest.MonkeyPatch, obj: Any, needle: str) -> None:
    install(monkeypatch, acme=obj)
    specs, problems = load_plugins("acme")
    assert not specs and needle in problems["acme"]


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"kind": "loki"}, "already used"),
        ({"kind": "Bad"}, "not a lower-case slug"),
        ({"signals": ("event",)}, "signals must be"),
        ({"templates": (TPL.model_copy(update={"connector": "other"}),)}, "must name this kind"),
    ],
)
def test_unacceptable_plugins_are_refused(monkeypatch: pytest.MonkeyPatch, kw: dict[str, Any], needle: str) -> None:
    install(monkeypatch, acme=acme_plugin(**kw))
    specs, _ = load_plugins("acme")
    ok, problems = admit(specs)
    assert not ok and needle in " ".join(problems.values())


def test_a_configured_plugin_is_listed_as_custom_and_unverified(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, acme=acme_plugin())
    reg = registry(
        monkeypatch,
        {"ACME_URL": "https://acme.test", "ACME_TOKEN": SECRET, "DATABASE_URL": "x"},
        connector_plugins="acme",
    )
    doc = reg.describe()
    acme = next(c for c in doc["connectors"] if c["id"] == "acme")
    assert acme["configured"] and acme["custom"]["verified"] is False and acme["custom"]["source"] == "plugin"
    assert SECRET not in json.dumps(doc)
    assert [t["id"] for t in acme["templates"]] == ["logs"]
    assert reg.get("acme").kind == "acme"
    assert set(reg.get("acme").inner.ctx.env) == {"ACME_URL", "ACME_TOKEN"}  # type: ignore[attr-defined]


def test_an_unconfigured_plugin_says_what_to_set(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, acme=acme_plugin())
    reg = registry(monkeypatch, {}, connector_plugins="acme")
    acme = next(c for c in reg.describe()["connectors"] if c["id"] == "acme")
    assert not acme["configured"] and acme["hint"] == "set ACME_URL and ACME_TOKEN"
    with pytest.raises(ConnectorError, match="Acme Logs is not configured: set ACME_URL"):
        reg.get("acme")


def test_installed_but_not_enabled_plugins_are_only_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, acme=acme_plugin())
    doc = registry(monkeypatch).describe()
    assert doc["available_plugins"] == ["acme"] and all(c["id"] != "acme" for c in doc["connectors"])
    assert doc["planned"] == []


def test_template_file_entries_for_custom_kinds_use_the_plugin_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def check(t: QueryTemplate) -> None:
        if "drop" in t.query:
            raise ValueError("no drop")

    install(monkeypatch, acme=acme_plugin(check_template=check))
    f = tmp_path / "t.json"
    f.write_text(
        json.dumps(
            {
                "templates": [
                    {"id": "warns", "connector": "acme", "signal": "log", "label": "W", "query": "level:warn"},
                    {"id": "bad", "connector": "acme", "signal": "log", "label": "B", "query": "drop it"},
                    {"id": "xx", "connector": "nobody", "signal": "log", "label": "X", "query": "$selector"},
                ]
            }
        )
    )
    reg = registry(monkeypatch, {"ACME_URL": "https://acme.test"}, connector_plugins="acme", telemetry_templates_file=f)
    assert [t.id for t in reg.get("acme").templates()] == ["logs", "warns"]
    assert any("no drop" in p for p in reg.template_problems)
    assert any("unknown connector 'nobody'" in p for p in reg.template_problems)


# -- the guard ------------------------------------------------------------------------------------------------------
def guarded(monkeypatch: pytest.MonkeyPatch, mode: str) -> Any:
    install(monkeypatch, acme=acme_plugin(mode))
    reg = registry(
        monkeypatch,
        {"ACME_URL": "https://acme.test", "ACME_TOKEN": SECRET},
        connector_plugins="acme",
        telemetry_timeout_seconds=0.5,
    )
    return reg.get("acme")


async def test_the_guard_turns_a_crash_into_a_typed_error_without_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    c = guarded(monkeypatch, "raise")
    res = await c.fetch(TPL, "checkout-api", WINDOW)
    assert res.provenance.status == "error" and res.provenance.error["kind"] == "invalid_response"
    assert SECRET not in res.model_dump_json()
    status = await c.test()
    assert status.status == "error" and "RuntimeError" in status.message


async def test_the_guard_cuts_off_a_hung_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    c = guarded(monkeypatch, "hang")
    res = await c.fetch(TPL, "checkout-api", WINDOW)
    assert res.provenance.error == {"kind": "timeout", "message": "no result within 5 s"}


@pytest.mark.parametrize(("mode", "needle"), [("wrong_id", "provenance names"), ("flood", "more records")])
async def test_the_guard_refuses_inconsistent_results(monkeypatch: pytest.MonkeyPatch, mode: str, needle: str) -> None:
    res = await guarded(monkeypatch, mode).fetch(TPL, "checkout-api", WINDOW)
    assert res.provenance.status == "error" and needle in res.provenance.error["message"]
    assert not res.logs


async def test_the_guard_scrubs_secrets_and_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    c = guarded(monkeypatch, "leak")
    res = await c.fetch(TPL, "checkout-api", WINDOW)
    assert res.provenance.status == "ok" and res.provenance.connector_name == "Acme Logs"
    assert SECRET not in res.model_dump_json() and res.provenance.redactions >= 3
    assert SECRET not in json.dumps(c.info()) and SECRET not in (await c.test()).message


async def test_the_guard_validates_before_the_adapter_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    c = guarded(monkeypatch, "ok")
    for svc in ('x"} or {a="b', "Checkout", "a" * 70):
        with pytest.raises(ConnectorError, match="lower-case slug"):
            await c.fetch(TPL, svc, WINDOW)
    with pytest.raises(ConnectorError, match="longer than"):
        await c.fetch(TPL, "checkout-api", FetchWindow(start=WINDOW.start - timedelta(hours=8), end=WINDOW.end))
    other = TPL.model_copy(update={"id": "unlisted"})
    with pytest.raises(ConnectorError, match="unknown Acme Logs template"):
        await c.fetch(other, "checkout-api", WINDOW)
    assert c.inner.seen == []
    assert await c.services(WINDOW) == ["checkout-api", "payment-service"]


async def test_a_custom_connector_feeds_an_ordinary_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, acme=acme_plugin())
    reg = registry(monkeypatch, {"ACME_URL": "https://acme.test"}, connector_plugins="acme")
    snap = await collect(reg, [SourceSelection("acme", ("logs",))], ["checkout-api", "payment-service"], WINDOW)
    assert len(snap.dataset.logs) == 6 and snap.usable
    assert {q.id for q in snap.queries} == {"acme/logs/checkout-api", "acme/logs/payment-service"}


# -- declarative files ----------------------------------------------------------------------------------------------
def adapters_file(tmp_path: Path, *adapters: dict[str, Any]) -> Path:
    f = tmp_path / "adapters.yaml"
    f.write_text(yaml.safe_dump({"adapters": list(adapters)}, sort_keys=False))
    return f


def variant(path: str, value: Any) -> dict[str, Any]:
    doc = json.loads(json.dumps(ADAPTER))
    target = doc
    *parents, last = path.split(".")
    for p in parents:
        target = target[int(p)] if p.isdigit() else target[p]
    target[int(last) if last.isdigit() else last] = value
    return doc


@pytest.mark.parametrize(
    ("path", "value", "needle"),
    [
        ("templates.0.path", "/logs/${service}", "fixed path"),
        ("templates.0.path", "/a/../admin", "fixed path"),
        ("templates.0.params", {"service": "${service}", "q": "${query}"}, "only ${service}"),
        ("templates.0.params", {"service": "${service}", "q": "$x"}, "only in a placeholder"),
        ("templates.0.params", {"from": "${start}"}, "must send ${service}"),
        ("templates.0.fields", {"time": "$.ts[*]", "message": "$.m"}, "only allowed in items"),
        ("templates.0.items", "results", "not a supported JSONPath"),
        ("auth", {"type": "bearer", "token_env": "DATABASE_PASSWORD"}, "must start with ORDERS_API_"),
        ("auth", {"type": "basic", "username": "u"}, "missing its settings"),
        ("templates.1.metric", None, "metric name"),
        ("base_url", "ftp://x.test", None),
        ("kind", "loki", None),
    ],
)
def test_declarative_files_are_validated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str, value: Any, needle: str | None
) -> None:
    f = adapters_file(tmp_path, variant(path, value))
    reg = registry(monkeypatch, {"ORDERS_API_TOKEN": SECRET}, json_adapters_file=f)
    assert "orders_api" not in reg.configured
    text = " ".join(reg.describe()["custom_problems"]) + " ".join(
        str(c.get("problem")) for c in reg.describe()["connectors"]
    )
    if needle:
        assert needle in text, text


def test_a_broken_adapters_file_is_reported(tmp_path: Path) -> None:
    f = tmp_path / "a.yaml"
    f.write_text("adapters: [\n")
    specs, problems = load_declarative(f)
    assert not specs and "JSON_ADAPTERS_FILE not used" in problems[0]


async def test_a_declarative_adapter_end_to_end(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    f = adapters_file(tmp_path, ADAPTER)
    seen: list[httpx.Request] = []
    scenario = Scenario(start=WINDOW.start, end=WINDOW.end, records=4, echo="password=hunter2")

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return orders_backend(req, scenario)

    s = Settings(_env_file=None, json_adapters_file=f)  # type: ignore[call-arg]
    reg = ConnectorRegistry.from_settings(
        s, environ={"ORDERS_API_TOKEN": SECRET}, transports={"orders_api": httpx.MockTransport(handler)}
    )
    info = next(c for c in reg.describe()["connectors"] if c["id"] == "orders_api")
    assert info["custom"] == {"source": "declarative", "file": "adapters.yaml", "verified": False}
    assert info["auth"] == "bearer token" and SECRET not in json.dumps(info)
    assert info["templates"][0]["query"].startswith("GET /logs/search?service=${service}")
    c = reg.get("orders_api")
    assert (await c.test()).message == "Orders log API answered (version 1.4.2)"
    assert await c.services(WINDOW) == ["checkout-api", "payment-service"]
    snap = await collect(reg, [SourceSelection("orders_api", ("errors", "error_ratio"))], ["checkout-api"], WINDOW)
    assert len(snap.dataset.logs) == 4 and len(snap.dataset.metrics) == 4
    assert "hunter2" not in snap.dataset.model_dump_json() and sum(q.redactions for q in snap.queries) == 4
    assert {r.method for r in seen} == {"GET"}
    q = dict(seen[-2].url.params)
    assert q["service"] == "checkout-api" and q["from"] == str(int(WINDOW.start.timestamp() * 1000))
    assert q["limit"] == str(s.telemetry_max_log_lines + 1)


async def test_a_declarative_adapter_rejects_foreign_records(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        start = int(WINDOW.start.timestamp() * 1000)
        rows = [
            {"ts": start + 1000, "msg": "ok", "level": "info", "svc": "checkout-api"},
            {"ts": start + 2000, "msg": "other", "level": "error", "svc": "search-api"},
            {"ts": start - 3_600_000, "msg": "old", "level": "error", "svc": "checkout-api"},
            {"ts": "yesterday", "msg": "?", "svc": "checkout-api"},
        ]
        return httpx.Response(200, json={"results": rows})

    s = Settings(_env_file=None, json_adapters_file=adapters_file(tmp_path, ADAPTER))  # type: ignore[call-arg]
    reg = ConnectorRegistry.from_settings(
        s, environ={"ORDERS_API_TOKEN": SECRET}, transports={"orders_api": httpx.MockTransport(handler)}
    )
    c = reg.get("orders_api")
    res = await c.fetch(c.templates()[0], "checkout-api", WINDOW)
    assert [r.message for r in res.logs] == ["ok"] and res.provenance.rejected == 3
    assert "3 item(s) rejected" in res.provenance.issues[0]


async def test_the_example_adapters_file_works_against_the_fixture_api() -> None:
    """infra/adapters/example.yaml + scripts/json_api_fixture.py (no server: its answer() through a mock transport)."""
    import importlib.util

    from opspilot_shared.config import REPO_ROOT

    spec = importlib.util.spec_from_file_location("json_api_fixture", REPO_ROOT / "scripts/json_api_fixture.py")
    assert spec and spec.loader
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        q = {k: v for k, v in req.url.params.items()}
        status, body = fixture.answer(req.url.path.removeprefix(""), q, req.headers.get("Authorization"))
        return httpx.Response(status, json=body)

    s = Settings(_env_file=None, json_adapters_file="infra/adapters/example.yaml")  # type: ignore[call-arg]
    reg = ConnectorRegistry.from_settings(
        s, environ={"ORDERS_API_TOKEN": fixture.TOKEN}, transports={"orders_api": httpx.MockTransport(handler)}
    )
    assert reg.describe()["custom_problems"] == []
    c = reg.get("orders_api")
    assert (await c.test()).message == "Orders log API answered (version 1.4.2)"
    assert await c.services(WINDOW) == ["checkout-api", "payment-service", "search-api"]
    snap = await collect(
        reg, [SourceSelection("orders_api", ("errors_warnings", "error_ratio"))], ["payment-service"], WINDOW
    )
    errors = [r for r in snap.dataset.logs if r.level == "ERROR"]
    assert errors and errors[0].ts >= datetime(2026, 11, 12, 9, 14, tzinfo=UTC)
    peak = max(snap.dataset.metrics, key=lambda m: m.value)
    assert peak.metric == "log_error_ratio" and peak.ts >= datetime(2026, 11, 12, 9, 14, tzinfo=UTC)
    assert {r.url.path for r in seen} >= {"/api/health", "/api/logs/search", "/api/metrics/error-ratio"}
    # provenance records the request as sent, never the token
    q = next(x for x in snap.queries if x.template == "errors_warnings")
    assert q.query.startswith("GET /logs/search?service=payment-service&from=") and "${" not in q.query
    assert "&level=error,warn&limit=" in q.query and fixture.TOKEN not in q.query


def test_custom_adapter_settings_never_reach_the_web_process() -> None:
    from opspilot_shared.web_env import build_web_env, is_backend_only

    env = {
        "CONNECTOR_PLUGINS": "elasticsearch",
        "JSON_ADAPTERS_FILE": "infra/adapters/example.yaml",
        "ELASTICSEARCH_API_KEY": "es-sentinel-key",
        "OPENSEARCH_PASSWORD": "os-sentinel-password",
        "ORDERS_API_TOKEN": "orders-sentinel-token",  # a declarative adapter's own prefix: not on the allowlist
        "OPSPILOT_API_URL": "http://127.0.0.1:8000",
    }
    web = build_web_env(env)
    for key in ("CONNECTOR_PLUGINS", "JSON_ADAPTERS_FILE", "ELASTICSEARCH_API_KEY", "OPENSEARCH_PASSWORD"):
        assert is_backend_only(key), key
    assert not any("sentinel" in v for v in web.values())
    assert "ORDERS_API_TOKEN" not in web


def test_blank_plugin_setting_falls_back_to_its_default() -> None:
    from opspilot_shared.connectors.base import Limits

    ctx = PluginContext(
        kind="mystore", env={"MYSTORE_INDEX": "  ", "MYSTORE_URL": " http://x "}, limits=Limits(), templates=()
    )
    assert ctx.setting("INDEX", "logs-*") == "logs-*"
    assert ctx.setting("URL") == "http://x"
    assert ctx.setting("MISSING", "d") == "d"
