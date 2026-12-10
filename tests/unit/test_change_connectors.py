"""v0.13: GitHub and Argo CD change-history connectors, read-only and scoped to CHANGE_SOURCES_FILE.

Runs the real connectors and ``ReadOnlyHttp`` against the synthetic fixture (scripts/change_history_fixture.py).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from opspilot_shared.connectors.base import Limits
from opspilot_shared.connectors.change_sources import load_change_sources, parse_change_sources
from opspilot_shared.connectors.changes import ArgoCDConnector, GitHubConnector
from opspilot_shared.connectors.contract import ConnectorError, FetchWindow
from opspilot_shared.connectors.snapshot import SourceSelection, collect
from opspilot_shared.connectors.templates import load_templates
from opspilot_shared.uploads.model import EventType
from tests.fakes.changes import (
    ARGOCD_TOKEN,
    CLASSIC_TOKEN,
    GITHUB_TOKEN,
    SCENARIOS,
    STORY,
    FixtureServer,
    W,
    fixture_server,
    registry,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def srv() -> Iterator[FixtureServer]:
    with fixture_server() as s:
        yield s


def github(srv: FixtureServer, sources: Path = SCENARIOS, token: str = GITHUB_TOKEN, **kw: Any) -> GitHubConnector:
    return GitHubConnector(token=token, sources=load_change_sources(sources), limits=Limits(), api_url=srv.url, **kw)


def argocd(srv: FixtureServer, sources: Path = SCENARIOS, token: str = ARGOCD_TOKEN) -> ArgoCDConnector:
    return ArgoCDConnector(url=srv.url, token=token, sources=load_change_sources(sources), limits=Limits())


# ---------------------------------------------------------------------------------------------------- mapping file
def test_the_fixture_and_example_mappings_load() -> None:
    story = load_change_sources(STORY)
    assert story.mapped("github") == ["inventory-service", "pricing-service", "checkout-service"]
    assert story.mapped("argocd") == ["api-gateway"]
    gh = story.github("inventory-service")
    assert gh and gh.repository == "acme-shop/inventory-service" and gh.workflows == ("deploy.yml",)
    example = load_change_sources(ROOT / "infra/changes/sources.example.yaml")
    assert example.mapped("github") == ["checkout-api"] and example.mapped("argocd") == ["payments"]


@pytest.mark.parametrize(
    ("doc", "message"),
    [
        ({}, "'services' mapping"),
        ({"services": {"x": {"github": {"repository": "a/b", "environments": ["prod"]}}}}, "not a valid service"),
        ({"services": {"api": {}}}, "map it to 'github', 'argocd' and/or 'kubernetes'"),
        ({"services": {"api": {"gitlab": {}}}}, "unknown key(s) gitlab"),
        ({"services": {"api": {"github": {"repository": "../etc", "environments": ["p"]}}}}, "'owner/name'"),
        ({"services": {"api": {"github": {"repository": "a/..", "environments": ["p"]}}}}, "'owner/name'"),
        ({"services": {"api": {"github": {"repository": "a/b"}}}}, "at least one environment or workflow"),
        ({"services": {"api": {"github": {"repository": "a/b", "workflows": ["deploy.sh"]}}}}, "not a valid name"),
        ({"services": {"api": {"github": {"repository": "a/b", "environments": ["p"] * 6}}}}, "at most 5"),
        ({"services": {"api": {"github": {"repository": "a/b", "environments": ["p"], "token": "x"}}}}, "unknown key"),
        ({"services": {"api": {"argocd": {"applications": ["Bad_Name"]}}}}, "not a valid name"),
        ({"services": {"api": {"argocd": {"applications": []}}}}, "at least one application"),
        ({"services": {f"svc-{i}": {"argocd": {"applications": ["a"]}} for i in range(26)}}, "at most 25"),
    ],
)
def test_invalid_mappings_are_refused(doc: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message.replace("(", r"\(").replace(")", r"\)")):
        parse_change_sources(doc)


def test_a_missing_or_invalid_mapping_file_disables_both_connectors(tmp_path: Path) -> None:
    reg = registry("http://127.0.0.1:9", sources=tmp_path / "missing.yaml")
    assert reg.configured == []
    with pytest.raises(ConnectorError, match="CHANGE_SOURCES_FILE cannot be read"):
        reg.get("github")
    bad = tmp_path / "bad.yaml"
    bad.write_text("services: {api: {github: {repository: nope}}}\n")
    desc = {c["id"]: c for c in registry("http://127.0.0.1:9", sources=bad).describe()["connectors"]}
    assert "CHANGE_SOURCES_FILE is invalid" in desc["github"]["problem"]
    assert "CHANGE_SOURCES_FILE is invalid" in desc["argocd"]["problem"]


# --------------------------------------------------------------------------------------------- configuration
def test_only_the_dedicated_variables_enable_change_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """A GITHUB_TOKEN (gh CLI) or ARGOCD_AUTH_TOKEN/ARGOCD_SERVER (argocd CLI) in the shell is never used."""
    from opspilot_shared.config import Settings
    from opspilot_shared.connectors.registry import ConnectorRegistry

    monkeypatch.setenv("GITHUB_TOKEN", "ghp_shell_token_with_write_scopes")
    monkeypatch.setenv("ARGOCD_AUTH_TOKEN", "shell-argocd-token")
    monkeypatch.setenv("ARGOCD_SERVER", "argocd.example.com")
    monkeypatch.setenv("CHANGE_SOURCES_FILE", str(STORY))
    reg = ConnectorRegistry.from_settings(Settings(_env_file=None))  # type: ignore[call-arg]
    assert reg.configured == []
    on = Settings(_env_file=None, github_changes_enabled=True)  # type: ignore[call-arg]
    desc = {c["id"]: c for c in ConnectorRegistry.from_settings(on).describe()["connectors"]}
    assert "set GITHUB_CHANGES_TOKEN" in desc["github"]["problem"]


def test_describe_never_contains_a_token(srv: FixtureServer) -> None:
    reg = registry(srv.url, github_changes_token=CLASSIC_TOKEN)
    assert reg.configured == ["github", "argocd"]
    text = str(reg.describe())
    assert CLASSIC_TOKEN not in text and ARGOCD_TOKEN not in text
    gh = next(c for c in reg.describe()["connectors"] if c["id"] == "github")
    assert gh["signals"] == ["event"] and gh["auth"] == "bearer token"
    assert gh["mapped_services"] == ["checkout-service", "inventory-service", "pricing-service"]
    assert gh["lookback_hours"] == 24 and "classic" in gh["token_kind"]
    assert [t["id"] for t in gh["templates"]] == ["gh_deployments", "gh_workflow_runs"]
    assert [t["id"] for t in gh["templates"] if t["default"]] == ["gh_deployments"]  # workflow runs are opt-in


def test_change_templates_cannot_come_from_the_templates_file(tmp_path: Path) -> None:
    f = tmp_path / "templates.json"
    f.write_text(
        '{"templates": ['
        '{"id": "gh_custom", "connector": "github", "label": "x", "query": "GET /anything", "signal": "event"},'
        ' {"id": "loki_events", "connector": "loki", "label": "x", "query": "{$selector}", "signal": "event"}]}'
    )
    _, problems = load_templates(f)
    assert any("github templates are built in" in p for p in problems)
    assert any("only the built-in GitHub, Argo CD and Kubernetes templates return change events" in p for p in problems)


def test_credentials_are_sent_only_over_https_or_to_loopback() -> None:
    with pytest.raises(ConnectorError, match="only sent over https"):
        GitHubConnector(
            token=GITHUB_TOKEN, sources=load_change_sources(STORY), limits=Limits(), api_url="http://ghe.example.com"
        )


# --------------------------------------------------------------------------------------------------- GitHub
async def test_github_deployments_carry_version_status_and_previous_release(srv: FixtureServer) -> None:
    c = github(srv)
    t = c.template("gh_deployments")
    res = await c.fetch(t, "inventory-service", W)
    q = res.provenance
    assert q.status == "ok" and q.returned == 2 and q.signal == "event"
    assert q.start == W.end - timedelta(hours=24) and q.end == W.end  # the change look-back, recorded
    assert q.changes == {
        "repository": "acme-shop/inventory-service",
        "lookback_hours": 24.0,
        "environments": ["production"],
    }
    assert q.query == "GET /repos/acme-shop/inventory-service/deployments?environment=production"
    old, new = res.events  # the staging deployment is not in a mapped environment
    assert new.event_type is EventType.DEPLOYMENT and new.type_original == "github_deployment"
    assert new.source == "github/gh_deployments/inventory-service:event 2"
    assert new.ts == datetime(2026, 11, 18, 13, 58, 40, tzinfo=UTC) and new.service_source == "query"
    attrs = new.attributes
    assert attrs["version"] == "v3.8.0" and attrs["previous_version"] == "v3.7.2" and attrs["status"] == "success"
    assert attrs["finished_at"] == "2026-11-18T14:02:20Z" and attrs["author"] == "release-bot"
    assert "move DB pool settings to SSM (#482)" in new.summary
    assert old.attributes["version"] == "v3.7.2" and old.source.endswith(":event 1")


async def test_github_workflow_runs_are_filtered_by_the_look_back(srv: FixtureServer) -> None:
    c = github(srv)
    res = await c.fetch(c.template("gh_workflow_runs"), "inventory-service", W)
    assert res.provenance.status == "ok" and [e.attributes["status"] for e in res.events] == ["success", "success"]
    run = res.events[-1]
    assert run.type_original == "github_workflow_run" and run.attributes["version"] == "9f2c1ab4e7d0"
    assert run.attributes["author"] == "dana-ops" and run.attributes["workflow"] == "deploy.yml"
    sent = [c for c in srv.calls() if c["path"].endswith("/runs")]
    assert sent[0]["query"]["created"] == "2026-11-17T15:30:00Z..2026-11-18T15:30:00Z"


async def test_a_mapped_service_with_no_deployment_is_empty_not_unknown(srv: FixtureServer) -> None:
    c = github(srv)
    res = await c.fetch(c.template("gh_deployments"), "checkout-service", W)
    assert res.provenance.status == "empty" and res.events == []


async def test_unmapped_services_and_resources_are_not_queried(srv: FixtureServer) -> None:
    c = github(srv)
    unmapped = await c.fetch(c.template("gh_deployments"), "api-gateway", W)
    no_workflow = await c.fetch(c.template("gh_workflow_runs"), "pricing-service", W)
    for res in (unmapped, no_workflow):
        assert res.provenance.status == "error" and res.provenance.changes
        assert res.provenance.changes["not_queried"] and (res.provenance.error or {})["kind"] == "not_configured"
    assert "no deployment workflow file is mapped" in (no_workflow.provenance.error or {})["message"]
    assert srv.calls() == []  # nothing was sent


async def test_github_errors_are_typed_and_explained(srv: FixtureServer) -> None:
    c = github(srv)
    hidden = await c.fetch(c.template("gh_deployments"), "audit-worker", W)
    assert (hidden.provenance.error or {})["kind"] == "not_found"
    assert "the token cannot see it" in (hidden.provenance.error or {})["message"]
    bad = github(srv, token="github_pat_revoked")
    denied = await bad.fetch(bad.template("gh_deployments"), "inventory-service", W)
    assert (denied.provenance.error or {})["kind"] == "auth_error"
    assert "github_pat_revoked" not in str(denied.provenance.model_dump())


async def test_github_connection_test_reports_partial_access_and_classic_tokens(srv: FixtureServer) -> None:
    status = await github(srv).test()
    assert status.status == "partial" and "acme-shop/audit-worker: not_found" in status.message
    classic = await github(srv, sources=STORY, token=CLASSIC_TOKEN).test()
    assert classic.status == "ok" and "classic token, which can write" in classic.message
    assert (await github(srv, token="nope").test()).status == "auth_error"


async def test_only_mapped_paths_are_requested_and_only_with_get(srv: FixtureServer) -> None:
    c = github(srv)
    with pytest.raises(ConnectorError, match="not allowed"):
        await c.http.get_json("/repos/acme-shop/other-repo/deployments")
    with pytest.raises(ConnectorError, match="not allowed"):
        await c.http.get_json("/repos/acme-shop/inventory-service/deployments/../../../user/statuses")
    with pytest.raises(ConnectorError, match="not an approved read-only query"):
        await c.http.post_json("/repos/acme-shop/inventory-service/deployments", {})
    for svc in ("inventory-service", "pricing-service", "checkout-service"):
        for t in c.templates():
            await c.fetch(t, svc, W)
    calls = srv.calls()
    assert {x["method"] for x in calls} == {"GET"} and {x["token"] for x in calls} == {"github"}
    assert {x["api_version"] for x in calls} == {"2022-11-28"}
    paths = {x["path"] for x in calls}
    assert paths <= {
        "/repos/acme-shop/inventory-service/deployments",
        "/repos/acme-shop/inventory-service/deployments/910001/statuses",
        "/repos/acme-shop/inventory-service/deployments/910002/statuses",
        "/repos/acme-shop/inventory-service/actions/workflows/deploy.yml/runs",
        "/repos/acme-shop/pricing-service/deployments",
        "/repos/acme-shop/pricing-service/deployments/920001/statuses",
        "/repos/acme-shop/checkout-service/deployments",
    }


async def test_the_incident_window_keeps_its_limits(srv: FixtureServer) -> None:
    c = github(srv)
    too_long = FetchWindow(start=W.start - timedelta(hours=10), end=W.end)
    with pytest.raises(ConnectorError, match="longer than"):
        await c.fetch(c.template("gh_deployments"), "inventory-service", too_long)
    future = datetime.now(UTC) + timedelta(hours=2)
    with pytest.raises(ConnectorError, match="future"):
        await c.fetch(
            c.template("gh_deployments"),
            "inventory-service",
            FetchWindow(start=future, end=future + timedelta(hours=1)),
        )
    short = github(srv, lookback_hours=1)
    res = await short.fetch(short.template("gh_deployments"), "inventory-service", W)
    assert res.provenance.start == W.start  # the look-back never starts after the incident window
    assert [e.attributes["version"] for e in res.events] == ["v3.8.0"]  # v3.7.2 (the day before) is outside it


# --------------------------------------------------------------------------------------------------- Argo CD
async def test_argocd_history_operation_and_rollback(srv: FixtureServer) -> None:
    c = argocd(srv)
    t = c.template("argocd_history")
    gw = await c.fetch(t, "api-gateway", W)
    assert gw.provenance.status == "ok" and len(gw.events) == 1
    sync = gw.events[0]
    assert sync.attributes["version"] == "b22d4f6a8c0e" and sync.attributes["previous_version"] == "a11c2e4f6a8b"
    assert sync.attributes["author"] == "automated sync" and sync.attributes["status"] == "Succeeded"
    assert sync.source == "argocd/argocd_history/api-gateway:event 1"
    search = await c.fetch(t, "search-service", W)
    kinds = [(e.event_type, e.attributes["status"]) for e in search.events]
    assert kinds == [
        (EventType.DEPLOYMENT, "Succeeded"),
        (EventType.ROLLBACK, "Succeeded"),  # c1 was deployed before: inferred from the history, and labelled so
        (EventType.DEPLOYMENT, "Failed"),  # the current operation failed: a change attempt
    ]
    assert "rollback inferred from the history" in search.events[1].summary
    assert "one or more objects failed to apply" in search.events[2].summary
    forbidden = await c.fetch(t, "billing-service", W)
    assert (forbidden.provenance.error or {})["kind"] == "permission_denied"


async def test_argocd_connection_test_and_auth(srv: FixtureServer) -> None:
    status = await argocd(srv).test()
    assert status.status == "partial" and status.version == "v2.13.2+fixture"
    assert "billing-service-prod: permission_denied" in status.message
    assert (await argocd(srv, sources=STORY).test()).status == "ok"
    assert (await argocd(srv, token="expired").test()).status == "auth_error"


# ---------------------------------------------------------------------------------------------------- snapshot
async def test_snapshot_coverage_keeps_unknown_change_history_apart(srv: FixtureServer) -> None:
    services = ["inventory-service", "checkout-service", "api-gateway", "audit-worker", "billing-service"]
    sources = [
        SourceSelection("github", ("gh_deployments", "gh_workflow_runs")),
        SourceSelection("argocd", ("argocd_history",)),
    ]
    snap = await collect(registry(srv.url, SCENARIOS), sources, services, W)
    d = snap.dataset
    assert d.collected and d.collected["event"] == ["api-gateway", "checkout-service", "inventory-service"]
    assert not snap.usable  # change history alone never makes a snapshot usable
    assert d.events == sorted(d.events, key=lambda e: e.ts)
    assert "no change history could be collected for audit-worker, billing-service; they stay unknown" in d.warnings
    assert "github/gh_deployments/api-gateway not queried (no mapping in CHANGE_SOURCES_FILE)" in d.warnings
    assert any("checkout-service recorded no change in its look-back" in w for w in d.warnings)


async def test_snapshots_without_a_change_source_have_no_event_coverage(srv: FixtureServer) -> None:
    from tests.fakes.telemetry import FakeTelemetry, window_dt

    start, end = window_dt()
    snap = await collect(
        FakeTelemetry().registry(), [SourceSelection("loki", ("errors_warnings",))], ["checkout-api"],
        FetchWindow(start=start, end=end),
    )  # fmt: skip
    assert snap.dataset.collected is not None and "event" not in snap.dataset.collected and not snap.dataset.events
