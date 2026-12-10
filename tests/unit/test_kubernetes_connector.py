"""v0.21: the read-only Kubernetes connector, scoped to CHANGE_SOURCES_FILE.

Runs the real connector and ``ReadOnlyHttp`` against the synthetic fixture (scripts/kubernetes_fixture.py).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from opspilot_shared.connectors.base import Limits
from opspilot_shared.connectors.change_sources import load_change_sources, parse_change_sources
from opspilot_shared.connectors.contract import ConnectorError, FetchResult
from opspilot_shared.connectors.kubernetes import KubernetesConnector, label_selector
from opspilot_shared.connectors.snapshot import SourceSelection, collect
from opspilot_shared.uploads.model import EventType
from tests.fakes.changes import SCENARIOS, STORY, W
from tests.fakes.kubernetes import K8S_TOKEN, K8sServer, k8s_registry, k8s_server


@pytest.fixture
def srv() -> Iterator[K8sServer]:
    with k8s_server() as s:
        yield s


def k8s(srv: K8sServer, sources: Path = SCENARIOS, token: str = K8S_TOKEN, **kw: Any) -> KubernetesConnector:
    return KubernetesConnector(url=srv.url, token=token, sources=load_change_sources(sources), limits=Limits(), **kw)


async def fetch(c: KubernetesConnector, template: str, service: str) -> FetchResult:
    return await c.fetch(c.template(template), service, W)


# ---------------------------------------------------------------------------------------------------- mapping file
@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"namespace": "Shop", "deployments": ["a"]}, "namespace must be a namespace name"),
        ({"namespace": "shop", "deployments": []}, "needs at least one deployment"),
        ({"namespace": "shop", "deployments": ["a", "b", "c", "d", "e", "f"]}, "at most 5 entries"),
        ({"namespace": "shop", "deployments": ["Bad_Name"]}, "is not a valid name"),
        ({"namespace": "shop", "deployments": ["a"], "selector": "x"}, "unknown key(s) selector"),
        ("shop/a", "kubernetes must be a mapping"),
    ],
)
def test_invalid_kubernetes_mappings_are_refused(raw: Any, message: str) -> None:
    with pytest.raises(ValueError) as exc:
        parse_change_sources({"services": {"svc-a": {"kubernetes": raw}}})
    assert message in str(exc.value)


def test_the_fixture_mapping_names_namespaces_and_deployments() -> None:
    src = load_change_sources(STORY)
    scope = src.kubernetes("inventory-service")
    assert scope is not None and scope.namespace == "shop" and scope.deployments == ("inventory-service",)
    assert src.github("inventory-service") is not None  # several connectors per service
    assert src.kubernetes("api-gateway") is None


def test_label_selectors_are_only_built_from_valid_match_labels() -> None:
    assert label_selector({"matchLabels": {"app": "inv", "tier": "api"}}) == "app=inv,tier=api"
    assert label_selector({"matchLabels": {"app": "inv"}, "matchExpressions": [{"key": "x"}]}) is None
    assert label_selector({"matchLabels": {"app": "inv,role=admin"}}) is None
    assert label_selector({}) is None


# ---------------------------------------------------------------------------------------------------- configuration
def test_a_token_and_https_or_loopback_are_required(tmp_path: Path) -> None:
    src = load_change_sources(STORY)
    with pytest.raises(ConnectorError, match="KUBERNETES_TOKEN"):
        KubernetesConnector(url="https://k8s.example.com", token="", sources=src, limits=Limits())
    with pytest.raises(ConnectorError, match="only sent over https"):
        KubernetesConnector(url="http://k8s.example.com", token="t0ken-x", sources=src, limits=Limits())
    with pytest.raises(ConnectorError, match="KUBERNETES_CA_FILE cannot be read"):
        KubernetesConnector(
            url="https://k8s.example.com", token="t0ken-x", sources=src, limits=Limits(), ca_file=str(tmp_path / "no")
        )
    unmapped = parse_change_sources({"services": {"svc-a": {"argocd": {"applications": ["a"]}}}})
    with pytest.raises(ConnectorError, match="maps no service to Kubernetes"):
        KubernetesConnector(url="https://k8s.example.com", token="t0ken-x", sources=unmapped, limits=Limits())


def test_the_registry_builds_it_from_dedicated_settings_and_never_describes_the_token(srv: K8sServer) -> None:
    reg = k8s_registry(srv.url, STORY)
    assert "kubernetes" in reg.configured
    info = reg.describe()
    text = json.dumps(info, default=str)
    assert K8S_TOKEN not in text
    k8s_info = next(c for c in info["connectors"] if c["id"] == "kubernetes")
    assert k8s_info["signals"] == ["event", "log"]
    assert k8s_info["deployments"] == ["shop/checkout-service", "shop/inventory-service", "shop/pricing-service"]
    broken = k8s_registry(srv.url, STORY, kubernetes_token="")
    assert "kubernetes" not in broken.configured


def test_kubernetes_variables_never_reach_the_web_process() -> None:
    from opspilot_shared.web_env import BACKEND_DENYLIST_PREFIXES

    assert "KUBERNETES_" in BACKEND_DENYLIST_PREFIXES and "KUBECONFIG" in BACKEND_DENYLIST_PREFIXES


# ---------------------------------------------------------------------------------------------------- rollouts
async def test_rollouts_carry_images_previous_version_and_change_cause(srv: K8sServer) -> None:
    res = await fetch(k8s(srv, STORY), "k8s_rollouts", "inventory-service")
    assert res.provenance.status == "ok" and res.provenance.signal == "event"
    new = res.events[-1]
    assert new.event_type == EventType.DEPLOYMENT and new.ts.isoformat() == "2026-11-18T13:59:12+00:00"
    assert new.attributes["version"] == "3.8.0" and new.attributes["previous_version"] == "3.7.2"
    assert new.attributes["revision"] == 8 and "move DB pool settings" in new.attributes["change_cause"]
    assert new.source == f"kubernetes/k8s_rollouts/inventory-service:event {len(res.events)}"
    assert res.provenance.changes and res.provenance.changes["namespace"] == "shop"


async def test_a_reused_revision_is_an_inferred_rollback_and_keeps_its_original_number(srv: K8sServer) -> None:
    res = await fetch(k8s(srv), "k8s_rollouts", "search-service")
    kinds = [(e.event_type, e.attributes.get("revision")) for e in res.events]
    assert kinds == [(EventType.DEPLOYMENT, 3), (EventType.DEPLOYMENT, 4), (EventType.ROLLBACK, 5)]
    assert "rollback inferred" in res.events[-1].summary and res.events[-1].attributes["version"] == "4.1.0"


async def test_a_rollout_past_its_progress_deadline_is_reported(srv: K8sServer) -> None:
    res = await fetch(k8s(srv), "k8s_rollouts", "recommendation-service")
    stalled = [e for e in res.events if e.type_original == "k8s_rollout_failed"]
    assert len(stalled) == 1 and stalled[0].attributes["status"] == "ProgressDeadlineExceeded"


# ---------------------------------------------------------------------------------------------------- state
async def test_warning_events_are_scoped_to_the_mapped_deployment(srv: K8sServer) -> None:
    res = await fetch(k8s(srv, STORY), "k8s_warnings", "inventory-service")
    assert res.provenance.signal == "log" and res.provenance.returned == 3
    assert all(r.level == "WARN" and r.logger == "kubernetes" for r in res.logs)
    assert any("Readiness probe failed" in r.message and "14 times" in r.message for r in res.logs)
    assert not any("cart-service" in r.message for r in res.logs)  # in the namespace, not mapped
    assert any("Kubernetes keeps events for a limited time" in i for i in res.provenance.issues)


async def test_container_restarts_name_the_termination_reason(srv: K8sServer) -> None:
    inv = await fetch(k8s(srv, STORY), "k8s_pod_restarts", "inventory-service")
    assert [r.attributes["exit_code"] for r in inv.logs] == [137] and inv.logs[0].level == "ERROR"
    rec = await fetch(k8s(srv), "k8s_pod_restarts", "recommendation-service")
    assert "OOMKilled" in rec.logs[0].message and "CrashLoopBackOff" in rec.logs[0].message
    old = await fetch(k8s(srv, STORY), "k8s_pod_restarts", "checkout-service")
    assert old.provenance.status == "empty"  # restarted days before the window
    assert any("only pods that still exist" in i for i in old.provenance.issues)


# ---------------------------------------------------------------------------------------------------- errors, scope
async def test_errors_are_typed_and_unmapped_services_are_not_queried(srv: K8sServer) -> None:
    c = k8s(srv)
    forbidden = await fetch(c, "k8s_rollouts", "payments-api")
    assert forbidden.provenance.error and forbidden.provenance.error["kind"] == "permission_denied"
    missing = await fetch(c, "k8s_warnings", "audit-worker-k8s")
    assert missing.provenance.error and missing.provenance.error["kind"] == "not_found"
    before = len(srv.calls())
    unmapped = await fetch(c, "k8s_pod_restarts", "api-gateway")
    assert unmapped.provenance.changes and unmapped.provenance.changes["not_queried"] is True
    assert len(srv.calls()) == before  # nothing was sent
    bad = await fetch(k8s(srv, token="wrong-token"), "k8s_rollouts", "search-service")
    assert bad.provenance.error and bad.provenance.error["kind"] == "auth_error"
    assert "wrong-token" not in json.dumps(bad.provenance.model_dump(mode="json"))


async def test_connection_test_reports_partial_access(srv: K8sServer) -> None:
    status = await k8s(srv).test()
    assert status.status == "partial" and status.version == "v1.31.4+fixture"
    assert "payments/payments-api: permission_denied" in status.message
    assert (await k8s(srv, STORY).test()).status == "ok"


async def test_only_mapped_namespaced_paths_are_requested_and_only_with_get(srv: K8sServer) -> None:
    c = k8s(srv, STORY)
    for t in c.templates():
        for svc in ("inventory-service", "pricing-service", "checkout-service"):
            await c.fetch(t, svc, W)
    calls = srv.calls()
    assert calls and {x["method"] for x in calls} == {"GET"}
    allowed = set(c.allowed_paths())
    assert {x["path"] for x in calls} <= allowed
    assert all("/secrets" not in p and "/configmaps" not in p and "/log" not in p for p in allowed)
    assert all(x["path"].startswith(("/apis/apps/v1/namespaces/shop/", "/api/v1/namespaces/shop/")) for x in calls)
    with pytest.raises(ConnectorError):
        await c.http.get_json("/api/v1/namespaces/shop/secrets")


async def test_a_snapshot_with_kubernetes_has_change_history_and_state(srv: K8sServer) -> None:
    sources = [SourceSelection("kubernetes", ("k8s_rollouts", "k8s_warnings", "k8s_pod_restarts"))]
    snap = await collect(k8s_registry(srv.url, STORY), sources, ["inventory-service", "api-gateway"], W)
    d = snap.dataset
    assert d.collected and d.collected["event"] == ["inventory-service"] and d.collected["log"] == ["inventory-service"]
    assert snap.usable  # Warning events and restarts are state records about the service
    assert any(e.summary.startswith("Deployment shop/inventory-service rolled out revision 8") for e in d.events)
    assert "kubernetes/k8s_rollouts/api-gateway not queried (no mapping in CHANGE_SOURCES_FILE)" in d.warnings
