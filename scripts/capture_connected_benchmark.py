"""Capture the frozen inputs of the connected and uploaded incident benchmark (Track D, D194).

Runs OpsPilot's real connectors, in process, against the synthetic contract fixtures that the connector tests already
use (``scripts/*_fixture.py`` and the Loki/Prometheus fake in ``tests/fakes``): loopback servers or
``httpx.MockTransport``, never a real backend. Each snapshot is collected exactly as ``POST
/api/v1/incidents/connected`` collects it (``opspilot_shared.connectors.snapshot.collect``) and written, normalized,
to ``datasets/evaluation/connected/snapshots/``. Upload scenarios freeze copies of the synthetic example files from
``apps/web/public/examples/uploads/``. ``manifest.json`` lists every scenario's incident request and the SHA-256 of
each input file; ``opspilot-eval connected`` refuses to run when a file does not match it.

Answer keys are not written here: they live in ``datasets/evaluation/ground_truth/connected/`` and are read only by
the evaluation harness.

Usage::

    uv run python scripts/capture_connected_benchmark.py          # ``make benchmark-capture``
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # the fixtures' in-process wrappers live in tests/fakes

from opspilot_shared.connectors.contract import FetchWindow  # noqa: E402
from opspilot_shared.connectors.registry import ConnectorRegistry  # noqa: E402
from opspilot_shared.connectors.snapshot import SourceSelection, collect  # noqa: E402

OUT = ROOT / "datasets/evaluation/connected"
EXAMPLES = ROOT / "apps/web/public/examples/uploads"
FORMAT = 1

# Story A (generate_telemetry.py, json_api_fixture.py, trace_fixture.py, the upload examples): 2026-11-12.
A_WINDOW = ("2026-11-12T07:30:00Z", "2026-11-12T09:45:00Z")
A_TIME = "2026-11-12T09:16:00Z"
A_TITLE = "Checkout payments failing"
A_DESC = "The checkout error-rate alert fired at 09:16 UTC. Customers report payment errors. (Synthetic benchmark.)"


@dataclass
class Scenario:
    id: str
    provider: str
    kind: str  # "connector" | "upload"
    title: str
    description: str
    service: str
    affected: list[str]
    incident_time: str
    window: tuple[str, str] | None = None
    sources: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    registry: Callable[[], AbstractContextManager[ConnectorRegistry]] | None = None
    files: list[tuple[str, str | None]] = field(default_factory=list)  # (example file name, service hint)
    variant_of: str | None = None
    note: str = ""


@contextmanager
def _telemetry() -> Iterator[ConnectorRegistry]:
    from tests.fakes.telemetry import FakeTelemetry

    yield FakeTelemetry().registry()


@contextmanager
def _traces() -> Iterator[ConnectorRegistry]:
    from tests.fakes import traces

    with traces.fixture_server() as srv:
        yield traces.registry(srv.url)


@contextmanager
def _json_adapter() -> Iterator[ConnectorRegistry]:
    import importlib.util

    import httpx

    from opspilot_shared.config import Settings

    spec = importlib.util.spec_from_file_location("json_api_fixture", ROOT / "scripts/json_api_fixture.py")
    assert spec and spec.loader
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)

    def handler(req: httpx.Request) -> httpx.Response:
        status, body = fixture.answer(req.url.path, dict(req.url.params.items()), req.headers.get("Authorization"))
        return httpx.Response(status, json=body)

    settings = Settings(_env_file=None, json_adapters_file=ROOT / "infra/adapters/example.yaml")  # type: ignore[call-arg]
    yield ConnectorRegistry.from_settings(
        settings, environ={"ORDERS_API_TOKEN": fixture.TOKEN}, transports={"orders_api": httpx.MockTransport(handler)}
    )


@contextmanager
def _datadog() -> Iterator[ConnectorRegistry]:
    from tests.fakes.datadog import FakeDatadog

    yield FakeDatadog().registry()


@contextmanager
def _azure() -> Iterator[ConnectorRegistry]:
    from tests.fakes.azure_monitor import FakeAzureMonitor

    yield FakeAzureMonitor().registry()


@contextmanager
def _cloudwatch() -> Iterator[ConnectorRegistry]:
    from tests.fakes import cloudwatch

    with cloudwatch.fixture_server() as srv:
        reg = cloudwatch.registry(srv.url)
        reg.get("cloudwatch")._sleep = cloudwatch.no_sleep  # type: ignore[attr-defined]
        yield reg


@contextmanager
def _cloudwatch_and_changes() -> Iterator[ConnectorRegistry]:
    from tests.fakes import changes, cloudwatch

    with cloudwatch.fixture_server() as cw_srv, changes.fixture_server() as ch_srv:
        cw_settings = cloudwatch.settings(cw_srv.url)
        ch_settings = changes.settings(ch_srv.url)
        merged = cw_settings.model_copy(
            update={k: getattr(ch_settings, k) for k in ch_settings.model_fields_set if k != "_env_file"}
        )
        reg = cloudwatch.pin_clock(ConnectorRegistry.from_settings(merged))
        reg.get("cloudwatch")._sleep = cloudwatch.no_sleep  # type: ignore[attr-defined]
        yield reg


@contextmanager
def _cloudwatch_and_kubernetes() -> Iterator[ConnectorRegistry]:
    """v0.21: the CloudWatch story with the synthetic Kubernetes API (rollouts, Warning events, restarts)."""
    from tests.fakes import cloudwatch
    from tests.fakes.changes import STORY
    from tests.fakes.kubernetes import k8s_server, k8s_settings

    with cloudwatch.fixture_server() as cw_srv, k8s_server() as k8s_srv:
        cw_settings = cloudwatch.settings(cw_srv.url)
        k_settings = k8s_settings(k8s_srv.url, STORY)
        merged = cw_settings.model_copy(
            update={k: getattr(k_settings, k) for k in k_settings.model_fields_set if k != "_env_file"}
        )
        reg = cloudwatch.pin_clock(ConnectorRegistry.from_settings(merged))
        reg.get("cloudwatch")._sleep = cloudwatch.no_sleep  # type: ignore[attr-defined]
        yield reg


LOKI_PROM = [
    ("loki", ("errors_warnings", "lifecycle")),
    ("prometheus", ("http_5xx_ratio", "p95_latency_ms", "db_pool_in_use", "db_pool_max")),
]
EXAMPLE_FILES: list[tuple[str, str | None]] = [
    ("checkout-api.log", "checkout-api"),
    ("service-metrics.csv", None),
    ("change-events.json", None),
    ("checkout-traces.json", None),
]

SCENARIOS: list[Scenario] = [
    Scenario(
        id="CON-LOKI-PROM",
        provider="Loki + Prometheus",
        kind="connector",
        title=A_TITLE,
        description=A_DESC,
        service="checkout-api",
        affected=["payment-service", "search-api"],
        incident_time=A_TIME,
        window=A_WINDOW,
        sources=LOKI_PROM,
        registry=_telemetry,
    ),
    Scenario(
        id="CON-TEMPO",
        provider="Grafana Tempo",
        kind="connector",
        title=A_TITLE,
        description=A_DESC,
        service="checkout-api",
        affected=["payment-service", "search-api"],
        incident_time=A_TIME,
        window=A_WINDOW,
        sources=[("tempo", ("error_spans", "slow_spans"))],
        registry=_traces,
    ),
    Scenario(
        id="CON-JAEGER",
        provider="Jaeger",
        kind="connector",
        title=A_TITLE,
        description=A_DESC,
        service="checkout-api",
        affected=["payment-service", "search-api"],
        incident_time=A_TIME,
        window=A_WINDOW,
        sources=[("jaeger", ("error_spans", "slow_spans"))],
        registry=_traces,
    ),
    Scenario(
        id="CON-JSON-ADAPTER",
        provider="Custom adapter (declarative JSON API)",
        kind="connector",
        title=A_TITLE,
        description=A_DESC,
        service="checkout-api",
        affected=["payment-service", "search-api"],
        incident_time=A_TIME,
        window=A_WINDOW,
        sources=[("orders_api", ("errors_warnings", "error_ratio"))],
        registry=_json_adapter,
    ),
    Scenario(
        id="CON-DATADOG",
        provider="Datadog",
        kind="connector",
        title="Orders failing with timeouts",
        description="The orders-api 5xx monitor fired at 14:05 UTC. (Synthetic benchmark.)",
        service="orders-api",
        affected=["inventory-service", "notification-worker"],
        incident_time="2026-11-15T14:05:00Z",
        window=("2026-11-15T12:00:00Z", "2026-11-15T14:30:00Z"),
        sources=[("datadog", ("errors_warnings", "lifecycle", "http_5xx_ratio", "p95_latency_ms", "error_spans"))],
        registry=_datadog,
    ),
    Scenario(
        id="CON-AZURE",
        provider="Azure Monitor (Application Insights)",
        kind="connector",
        title="Orders failing with 502s",
        description="The orders-api failed-request alert fired at 10:35 UTC. (Synthetic benchmark.)",
        service="orders-api",
        affected=["payment-service", "inventory-service"],
        incident_time="2026-11-16T10:35:00Z",
        window=("2026-11-16T09:30:00Z", "2026-11-16T11:30:00Z"),
        sources=[
            (
                "azure_monitor",
                (
                    "trace_warnings",
                    "trace_lifecycle",
                    "exceptions",
                    "failed_requests",
                    "request_failure_ratio",
                    "p95_latency_ms",
                ),
            )
        ],
        registry=_azure,
    ),
    Scenario(
        id="CON-CLOUDWATCH",
        provider="AWS CloudWatch",
        kind="connector",
        title="Checkout failing with 502s",
        description="The api-gateway 5xx alarm fired at 14:12 UTC. (Synthetic benchmark.)",
        service="checkout-service",
        affected=["inventory-service", "api-gateway"],
        incident_time="2026-11-18T14:12:00Z",
        window=("2026-11-18T13:30:00Z", "2026-11-18T15:30:00Z"),
        sources=[
            ("cloudwatch", ("cw_errors", "cw_lifecycle", "cw_log_error_count", "alb_target_5xx", "custom_metrics"))
        ],
        registry=_cloudwatch,
    ),
    Scenario(
        id="CON-CW-CHANGES",
        provider="AWS CloudWatch + GitHub + Argo CD",
        kind="connector",
        title="Checkout failing with 502s",
        description="The api-gateway 5xx alarm fired at 14:12 UTC. (Synthetic benchmark.)",
        service="checkout-service",
        affected=["inventory-service", "api-gateway", "pricing-service"],
        incident_time="2026-11-18T14:12:00Z",
        window=("2026-11-18T13:30:00Z", "2026-11-18T15:30:00Z"),
        sources=[
            ("cloudwatch", ("cw_errors", "cw_lifecycle", "alb_target_5xx", "custom_metrics")),
            ("github", ("gh_deployments", "gh_workflow_runs")),
            ("argocd", ("argocd_history",)),
        ],
        registry=_cloudwatch_and_changes,
    ),
    Scenario(
        id="CON-CW-K8S",
        provider="AWS CloudWatch + Kubernetes",
        kind="connector",
        title="Checkout failing with 502s",
        description="The api-gateway 5xx alarm fired at 14:12 UTC. (Synthetic benchmark.)",
        service="checkout-service",
        affected=["inventory-service", "api-gateway", "pricing-service"],
        incident_time="2026-11-18T14:12:00Z",
        window=("2026-11-18T13:30:00Z", "2026-11-18T15:30:00Z"),
        sources=[
            ("cloudwatch", ("cw_errors", "cw_lifecycle", "alb_target_5xx", "custom_metrics")),
            ("kubernetes", ("k8s_rollouts", "k8s_warnings", "k8s_pod_restarts")),
        ],
        registry=_cloudwatch_and_kubernetes,
    ),
    Scenario(
        id="UPL-EXAMPLE",
        provider="Upload (log, CSV metrics, OTLP traces, change events)",
        kind="upload",
        title=A_TITLE,
        description=A_DESC,
        service="checkout-api",
        affected=["payment-service"],
        incident_time="2026-11-12T09:16",
        files=EXAMPLE_FILES,
    ),
    # Hard variants derived from the same synthetic data.
    Scenario(
        id="UPL-NO-CHANGES",
        provider="Upload without change events",
        kind="upload",
        title=A_TITLE,
        description=A_DESC,
        service="checkout-api",
        affected=["payment-service"],
        incident_time="2026-11-12T09:16",
        files=[f for f in EXAMPLE_FILES if f[0] != "change-events.json"],
        variant_of="UPL-EXAMPLE",
        note="change history not collected: absence of a change record proves nothing",
    ),
    Scenario(
        id="CON-LOKI-PROM-NO-CULPRIT",
        provider="Loki + Prometheus, culprit not queried",
        kind="connector",
        title=A_TITLE,
        description=A_DESC,
        service="checkout-api",
        affected=["search-api"],
        incident_time=A_TIME,
        window=A_WINDOW,
        sources=LOKI_PROM,
        registry=_telemetry,
        variant_of="CON-LOKI-PROM",
        note="the failing dependency's own telemetry was not collected; only the alerting service and a distractor",
    ),
    # v0.19: two more variants of the same kind, added after the v0.18 overconfidence finding (D199).
    Scenario(
        id="CON-DATADOG-NO-CULPRIT",
        provider="Datadog, culprit not queried",
        kind="connector",
        title="Orders failing with timeouts",
        description="The orders-api 5xx monitor fired at 14:05 UTC. (Synthetic benchmark.)",
        service="orders-api",
        affected=["notification-worker"],
        incident_time="2026-11-15T14:05:00Z",
        window=("2026-11-15T12:00:00Z", "2026-11-15T14:30:00Z"),
        sources=[("datadog", ("errors_warnings", "lifecycle", "http_5xx_ratio", "p95_latency_ms"))],  # no traces
        registry=_datadog,
        variant_of="CON-DATADOG",
        note="the failing dependency's own telemetry was not collected; only the alerting service and a distractor",
    ),
    Scenario(
        id="UPL-CALLER-LOG-ONLY",
        provider="Upload, caller's log only",
        kind="upload",
        title=A_TITLE,
        description=A_DESC,
        service="checkout-api",
        affected=["payment-service"],
        incident_time="2026-11-12T09:16",
        files=[f for f in EXAMPLE_FILES if f[0] == "checkout-api.log"],
        variant_of="UPL-EXAMPLE",
        note="only the alerting service's log was uploaded: no metrics, traces or change events",
    ),
]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _iso(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _dumps(data: dict[str, Any]) -> str:
    """JSON with one record per line (lists of objects at the top two levels): small and diffable."""

    def block(value: Any, pad: str) -> str:
        if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
            rows = ",\n".join(f"{pad}  {json.dumps(v, sort_keys=True)}" for v in value)
            return f"[\n{rows}\n{pad}]"
        if isinstance(value, dict) and pad == "":
            items = ",\n".join(f"  {json.dumps(k)}: {block(v, '  ')}" for k, v in sorted(value.items()))
            return f"{{\n{items}\n}}"
        return json.dumps(value, sort_keys=True)

    top = ",\n".join(f"{json.dumps(k)}: {block(v, '') if k == 'dataset' else block(v, ' ')}" for k, v in data.items())
    return f"{{\n{top}\n}}\n"


async def _capture(sc: Scenario) -> dict[str, Any]:
    assert sc.registry is not None and sc.window is not None
    with sc.registry() as reg:
        snap = await collect(
            reg,
            [SourceSelection(c, t) for c, t in sc.sources],
            [sc.service, *sc.affected],
            FetchWindow(start=_iso(sc.window[0]), end=_iso(sc.window[1]), incident_time=_iso(sc.incident_time)),
        )
    if not snap.usable:
        raise SystemExit(f"{sc.id}: the fixture returned no usable records")
    return {
        "format": FORMAT,
        "scenario": sc.id,
        "dataset": snap.dataset.model_dump(mode="json"),
        "queries": [q.model_dump(mode="json") for q in snap.queries],
    }


def main() -> None:
    snapshots, uploads = OUT / "snapshots", OUT / "uploads"
    for d in (snapshots, uploads):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)
    entries: list[dict[str, Any]] = []
    for sc in SCENARIOS:
        entry: dict[str, Any] = {
            "id": sc.id,
            "provider": sc.provider,
            "kind": sc.kind,
            "variant_of": sc.variant_of,
            "note": sc.note,
            "request": {
                "title": sc.title,
                "description": sc.description,
                "severity": "SEV2",
                "service": sc.service,
                "affected_services": sc.affected,
                "incident_time": sc.incident_time,
            },
        }
        if sc.kind == "connector":
            data = asyncio.run(_capture(sc))
            path = snapshots / f"{sc.id}.json"
            path.write_text(_dumps(data))
            assert sc.window is not None
            entry["request"] |= {
                "start": sc.window[0],
                "end": sc.window[1],
                "sources": [{"connector": c, "templates": list(t)} for c, t in sc.sources],
            }
            entry["inputs"] = [{"path": str(path.relative_to(OUT)), "sha256": _sha(path)}]
            counts = {k: len(data["dataset"][k]) for k in ("logs", "metrics", "spans", "events")}
            errors = sum(1 for q in data["queries"] if q["status"] == "error")
            print(f"{sc.id}: {counts}, {len(data['queries'])} queries ({errors} failed)")
        else:
            target = uploads / sc.id
            target.mkdir()
            files = []
            for name, service in sc.files:
                dst = target / name
                shutil.copyfile(EXAMPLES / name, dst)
                files.append({"path": str(dst.relative_to(OUT)), "sha256": _sha(dst), "service": service})
            entry["request"] |= {"timezone": "UTC"}
            entry["inputs"] = files
            print(f"{sc.id}: {len(files)} files")
        entries.append(entry)
    manifest = {
        "format": FORMAT,
        "description": "Frozen inputs of the connected and uploaded incident benchmark (synthetic data only). "
        "Written by scripts/capture_connected_benchmark.py; answer keys are in "
        "datasets/evaluation/ground_truth/connected/.",
        "scenarios": entries,
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"wrote {OUT / 'manifest.json'} ({len(entries)} scenarios)")


if __name__ == "__main__":
    main()
