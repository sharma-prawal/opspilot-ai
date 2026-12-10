"""v0.20: a connected incident created soon after its preview reuses the preview's snapshot (no second query round).

The kept snapshot lives only in the API process, is single use, expires, and is reused only when the sources,
templates, services, window and incident time match exactly. Everything else queries the backends again.
"""

from __future__ import annotations

from typing import Any

import pytest

from opspilot_api.schemas import ConnectedIncidentRequest, ConnectedPreviewRequest
from opspilot_api.services import connected as connected_mod
from opspilot_api.services.connected import MAX_KEPT_PREVIEWS, ConnectedService
from tests.fakes.telemetry import INCIDENT_TIME, WINDOW, FakeTelemetry

SOURCES = [
    {"connector": "loki", "templates": ["errors_warnings", "lifecycle"]},
    {"connector": "prometheus", "templates": ["http_5xx_ratio", "p95_latency_ms"]},
]


def _preview(**over: Any) -> ConnectedPreviewRequest:
    return ConnectedPreviewRequest.model_validate(
        {
            "sources": SOURCES,
            "service": "checkout-api",
            "affected_services": ["payment-service"],
            "incident_time": INCIDENT_TIME,
            **WINDOW,
            **over,
        }
    )


def _create(preview_id: str | None, **over: Any) -> ConnectedIncidentRequest:
    base = _preview(**over).model_dump(mode="json")
    return ConnectedIncidentRequest.model_validate(
        {**base, "title": "Checkout payments failing", "preview_id": preview_id}
    )


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(connected_mod.time, "monotonic", c)
    return c


@pytest.fixture
def fake() -> FakeTelemetry:
    return FakeTelemetry()


def _service(fake: FakeTelemetry, reuse_seconds: int = 300) -> ConnectedService:
    return ConnectedService(None, fake.registry(), reuse_seconds=reuse_seconds)  # type: ignore[arg-type]  # no DB


async def test_a_matching_recent_preview_is_reused_once(fake: FakeTelemetry, clock: _Clock) -> None:
    svc = _service(fake)
    p = await svc.preview(_preview())
    assert len(p["preview_id"]) >= 24 and p["preview_expires_at"]
    clock.now += 120
    snap, age = svc._reuse(_create(p["preview_id"]))
    assert snap is not None and age == 120.0
    assert svc._reuse(_create(p["preview_id"])) == (None, None)  # single use


@pytest.mark.parametrize(
    "change",
    [
        {"start": "2026-11-12T07:00:00Z"},
        {"end": "2026-11-12T09:50:00Z"},
        {"incident_time": "2026-11-12T09:17:00Z"},
        {"affected_services": ["payment-service", "search-api"]},
        {"sources": [SOURCES[0]]},
        {"sources": [SOURCES[0], {"connector": "prometheus", "templates": ["http_5xx_ratio"]}]},
    ],
)
async def test_any_change_to_what_is_queried_means_querying_again(
    fake: FakeTelemetry, clock: _Clock, change: dict[str, Any]
) -> None:
    svc = _service(fake)
    p = await svc.preview(_preview())
    assert svc._reuse(_create(p["preview_id"], **change)) == (None, None)


async def test_an_expired_or_unknown_preview_is_not_reused(fake: FakeTelemetry, clock: _Clock) -> None:
    svc = _service(fake, reuse_seconds=60)
    p = await svc.preview(_preview())
    clock.now += 61
    assert svc._reuse(_create(p["preview_id"])) == (None, None)
    assert svc._reuse(_create("x" * 32)) == (None, None)
    assert svc._reuse(_create(None)) == (None, None)


async def test_reuse_can_be_turned_off(fake: FakeTelemetry, clock: _Clock) -> None:
    svc = _service(fake, reuse_seconds=0)
    p = await svc.preview(_preview())
    assert "preview_id" not in p and "preview_expires_at" not in p and not svc._kept


async def test_only_a_bounded_number_of_previews_is_kept(fake: FakeTelemetry, clock: _Clock) -> None:
    svc = _service(fake)
    ids = [(await svc.preview(_preview()))["preview_id"] for _ in range(MAX_KEPT_PREVIEWS + 2)]
    assert len(svc._kept) == MAX_KEPT_PREVIEWS
    assert svc._reuse(_create(ids[0])) == (None, None)  # the oldest were dropped
    assert svc._reuse(_create(ids[-1]))[0] is not None


async def test_the_reused_snapshot_is_the_previewed_one_and_no_backend_is_queried(
    fake: FakeTelemetry, clock: _Clock
) -> None:
    svc = _service(fake)
    p = await svc.preview(_preview())
    sent = len(fake.requests)
    snap, _ = svc._reuse(_create(p["preview_id"]))
    assert snap is not None and len(fake.requests) == sent
    assert [q.model_dump(mode="json") for q in snap.queries] == p["queries"]


def test_preview_id_is_validated() -> None:
    with pytest.raises(ValueError):
        _create("short")
    with pytest.raises(ValueError):
        _create("not/an id with spaces and slashes")
