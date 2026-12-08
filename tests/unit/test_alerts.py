"""v0.16 alert intake: Alertmanager payload parsing, cleaning and routing (no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from opspilot_shared.alerts import (
    MAX_ALERTS,
    AlertmanagerPayload,
    AlertRouting,
    SnapshotSpec,
    load_routing,
    normalize,
    snapshot_window,
)
from opspilot_shared.domain.common import Severity


def alert(**over: object) -> dict[str, object]:
    return {
        "status": "firing",
        "labels": {"alertname": "CheckoutErrors", "service": "checkout-api", "severity": "critical"},
        "annotations": {"summary": "5xx ratio above 5%"},
        "startsAt": "2026-11-12T09:14:00Z",
        "endsAt": "0001-01-01T00:00:00Z",
        "generatorURL": "http://prometheus:9090/graph?g0.expr=x",
        "fingerprint": "a1b2c3d4e5f60718",
        **over,
    }


def payload(*alerts: dict[str, object]) -> AlertmanagerPayload:
    return AlertmanagerPayload.model_validate(
        {"version": "4", "status": "firing", "receiver": "opspilot", "alerts": list(alerts) or [alert()]}
    )


def test_normalize_keeps_bounded_clean_data() -> None:
    a = normalize(payload().alerts[0])
    assert a.alertname == "CheckoutErrors" and a.severity is Severity.SEV1 and a.severity_label == "critical"
    assert a.starts_at == datetime(2026, 11, 12, 9, 14, tzinfo=UTC) and a.ends_at is None  # Go zero time = unset
    assert a.summary == "5xx ratio above 5%" and a.generator_url and a.redactions == 0


def test_alert_text_is_data_credentials_and_control_characters_are_removed() -> None:
    raw = alert(
        labels={"alertname": "X\x00\x1bY", "service": "checkout-api", "bad-name": "dropped", "token": "a"},
        annotations={"description": "retry with password=hunter2 now", "runbook": "z" * 5000},
        generatorURL="javascript:alert(1)",
    )
    a = normalize(payload(raw).alerts[0])
    assert a.alertname == "X  Y" and "bad-name" not in a.labels
    assert "hunter2" not in a.annotations["description"] and a.redactions >= 1
    assert len(a.annotations["runbook"]) == 2000 and a.generator_url is None


def test_unidentifiable_alerts_and_bad_payloads_are_refused() -> None:
    with pytest.raises(ValueError, match="fingerprint"):
        normalize(payload(alert(fingerprint="not hex!")).alerts[0])
    with pytest.raises(ValidationError):
        AlertmanagerPayload.model_validate({"version": "3", "status": "firing", "alerts": [alert()]})
    with pytest.raises(ValidationError):
        AlertmanagerPayload.model_validate({"version": "4", "status": "firing", "alerts": []})
    with pytest.raises(ValidationError):
        AlertmanagerPayload.model_validate({"version": "4", "status": "firing", "alerts": [alert()] * (MAX_ALERTS + 1)})
    with pytest.raises(ValidationError):  # timezone required
        payload(alert(startsAt="2026-11-12T09:14:00"))


def test_severity_labels_map_to_incident_severity() -> None:
    def sev(label: str) -> Severity:
        return normalize(payload(alert(labels={"alertname": "A", "severity": label})).alerts[0]).severity

    assert sev("critical") is Severity.SEV1 and sev("Warning") is Severity.SEV3 and sev("info") is Severity.SEV4
    assert sev("unheard-of") is Severity.SEV2


def test_routing_rules_first_then_allowlisted_label() -> None:
    r = AlertRouting.model_validate(
        {
            "service_label": "service",
            "services": ["checkout-api", "payment-service"],
            "rules": [{"match": {"job": "payments", "env": "prod"}, "service": "payment-service"}],
        }
    )
    assert r.service_for({"job": "payments", "env": "prod", "service": "checkout-api"}) == "payment-service"
    assert r.service_for({"job": "payments", "service": "checkout-api"}) == "checkout-api"
    assert r.service_for({"service": "search-api"}) is None  # not in the allowlist: a person decides
    assert r.service_for({"service": "../etc"}) is None
    assert AlertRouting().service_for({"service": "checkout-api"}) is None  # no file: everything unmapped


def test_routing_file_is_validated(tmp_path: Path) -> None:
    def load(text: str) -> tuple[AlertRouting, str | None]:
        f = tmp_path / "alerts.yaml"
        f.write_text(text)
        return load_routing(f)

    assert load_routing(None)[1] is None
    _, problem = load("service_label: service\n")
    assert problem and "allowlist" in problem
    _, problem = load(
        "snapshot: {before_minutes: 300, after_minutes: 120, sources: [{connector: loki, templates: [a1]}]}"
    )
    assert problem and "360" in problem
    _, problem = load("snapshot: {sources: [{connector: 'Loki!', templates: [errors]}]}")
    assert problem and "snapshot.sources.0.connector" in problem
    _, problem = load("rules: [{match: {job: x}, service: 'Bad Name'}]")
    assert problem and "rules.0.service" in problem
    _, problem = load("url: http://evil\n")
    assert problem and "url" in problem  # unknown keys are refused
    _, problem = load(": : :")
    assert problem and "could not be read" in problem
    routing, problem = load(
        "service_label: service\nservices: [checkout-api]\nsnapshot:\n  sources:\n"
        "    - {connector: loki, templates: [errors_warnings]}\n"
    )
    assert problem is None and routing.snapshot and routing.snapshot.before_minutes == 180


def test_snapshot_window_never_ends_in_the_future() -> None:
    spec = SnapshotSpec.model_validate({"sources": [{"connector": "loki", "templates": ["errors_warnings"]}]})
    fired = datetime(2026, 11, 12, 9, 14, tzinfo=UTC)
    assert snapshot_window(fired, spec, fired + timedelta(hours=5)) == (
        fired - timedelta(minutes=180),
        fired + timedelta(minutes=30),
    )
    now = fired + timedelta(minutes=2)
    assert snapshot_window(fired, spec, now)[1] == now


def test_example_routing_file_is_valid() -> None:
    from opspilot_shared.config import REPO_ROOT

    for name in ("sources.example.yaml", "sources.local.yaml"):
        routing, problem = load_routing(REPO_ROOT / "infra/alerts" / name)
        assert problem is None, (name, problem)
        assert routing.snapshot is not None and routing.service_for({"service": "checkout-api"}) == "checkout-api"


def test_alert_settings_never_reach_the_web_process() -> None:
    from opspilot_shared.web_env import build_web_env, is_backend_only

    env = {
        "ALERTS_ENABLED": "true",
        "ALERTMANAGER_WEBHOOK_TOKEN": "am-sentinel-token-" + "x" * 32,
        "ALERT_SOURCES_FILE": "infra/alerts/sources.local.yaml",
        "ALERT_INTAKE_MODE": "investigate",
        "OPSPILOT_API_URL": "http://127.0.0.1:8000",
    }
    web = build_web_env(env)
    for key in env:
        if key != "OPSPILOT_API_URL":
            assert is_backend_only(key) and key not in web, key
    assert not any("sentinel" in v for v in web.values())
