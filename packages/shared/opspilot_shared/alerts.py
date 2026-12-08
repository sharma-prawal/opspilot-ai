"""Alert intake (v0.16): Alertmanager webhook payloads and the operator's routing file.

An alert is **data**: its labels and annotations are bounded, stripped of control characters and credential-like
values, and never interpreted as instructions. It names a service only through the operator's routing file
(``ALERT_SOURCES_FILE``): an explicit rule, or the value of one configured label when that value is in the file's
service allowlist. Nothing else in an alert chooses what OpsPilot queries.

Routing file (YAML)::

    service_label: service                 # this label names the service ...
    services: [checkout-api, payment-service, search-api]   # ... only when its value is one of these
    rules:                                 # explicit matchers, checked first (all labels must be equal)
      - match: {job: payments}
        service: payment-service
    merge_minutes: 30                      # alerts of one service this close together share an incident
    snapshot:                              # used when ALERT_INTAKE_MODE is snapshot or investigate
      before_minutes: 180                  # window starts this long before the alert fired ...
      after_minutes: 30                    # ... and ends this long after (never in the future)
      sources:                             # connectors and approved template IDs, as in the incident form
        - {connector: loki, templates: [errors_warnings, lifecycle]}
        - {connector: prometheus, templates: [http_error_ratio]}
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from opspilot_shared.connectors.contract import KIND_PATTERN
from opspilot_shared.domain.common import Severity
from opspilot_shared.uploads.parse import scrub

MAX_BODY_BYTES = 256 * 1024
MAX_ALERTS = 100  # per notification
MAX_LABELS = 40
MAX_ANNOTATIONS = 20
MAX_LABEL_VALUE = 300
MAX_ANNOTATION_VALUE = 2000
FUTURE_SKEW = timedelta(minutes=5)
MAX_WINDOW = timedelta(hours=6)  # the connectors' own window limit

SERVICE = re.compile(r"^[a-z][a-z0-9._-]{1,62}$")
_LABEL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{8,64}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_ZERO_TIME = datetime(1, 1, 1, tzinfo=UTC)

SEVERITY_BY_LABEL: dict[str, Severity] = {
    "critical": Severity.SEV1,
    "page": Severity.SEV1,
    "p1": Severity.SEV1,
    "sev1": Severity.SEV1,
    "error": Severity.SEV2,
    "high": Severity.SEV2,
    "major": Severity.SEV2,
    "p2": Severity.SEV2,
    "sev2": Severity.SEV2,
    "warning": Severity.SEV3,
    "warn": Severity.SEV3,
    "medium": Severity.SEV3,
    "p3": Severity.SEV3,
    "sev3": Severity.SEV3,
    "info": Severity.SEV4,
    "low": Severity.SEV4,
    "p4": Severity.SEV4,
    "sev4": Severity.SEV4,
}


def clean_text(value: Any, limit: int) -> tuple[str, int]:
    """A bounded, control-character-free, credential-redacted string. Returns it and how many values were redacted."""
    text = _CONTROL.sub(" ", str(value))[:limit]
    return scrub(text)


# -- Alertmanager webhook (payload version 4) ------------------------------------------------------------------------
class AlertmanagerAlert(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: Literal["firing", "resolved"]
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: AwareDatetime
    endsAt: AwareDatetime | None = None
    generatorURL: str = Field(default="", max_length=2000)
    fingerprint: str = Field(default="", max_length=64)


class AlertmanagerPayload(BaseModel):
    """The documented webhook body. Unknown fields are ignored; the alert list is bounded."""

    model_config = ConfigDict(extra="ignore")
    version: Literal["4"]
    status: Literal["firing", "resolved"]
    receiver: str = Field(default="", max_length=200)
    groupKey: str = Field(default="", max_length=2000)
    truncatedAlerts: int = Field(default=0, ge=0)
    alerts: list[AlertmanagerAlert] = Field(min_length=1, max_length=MAX_ALERTS)


@dataclass(frozen=True)
class NormalizedAlert:
    fingerprint: str
    status: str  # firing | resolved
    starts_at: datetime
    ends_at: datetime | None
    alertname: str
    severity: Severity
    severity_label: str
    labels: dict[str, str]
    annotations: dict[str, str]
    generator_url: str | None
    redactions: int

    @property
    def summary(self) -> str:
        return self.annotations.get("summary") or self.annotations.get("description") or ""


def normalize(a: AlertmanagerAlert) -> NormalizedAlert:
    """Bound and clean one alert. Raises ``ValueError`` for an alert that cannot be identified."""
    if not _FINGERPRINT.match(a.fingerprint):
        raise ValueError("alert without a valid fingerprint")
    redactions = 0
    labels: dict[str, str] = {}
    for k, v in list(a.labels.items())[:MAX_LABELS]:
        if _LABEL_NAME.match(k):
            labels[k], n = clean_text(v, MAX_LABEL_VALUE)
            redactions += n
    annotations: dict[str, str] = {}
    for k, v in list(a.annotations.items())[:MAX_ANNOTATIONS]:
        if _LABEL_NAME.match(k):
            annotations[k], n = clean_text(v, MAX_ANNOTATION_VALUE)
            redactions += n
    ends = a.endsAt if a.endsAt and a.endsAt > _ZERO_TIME + timedelta(days=1) else None
    sev_label = labels.get("severity", "").strip().lower()
    url = a.generatorURL.strip()
    return NormalizedAlert(
        fingerprint=a.fingerprint,
        status=a.status,
        starts_at=a.startsAt.astimezone(UTC),
        ends_at=ends.astimezone(UTC) if ends else None,
        alertname=labels.get("alertname", "")[:200] or "unnamed alert",
        severity=SEVERITY_BY_LABEL.get(sev_label, Severity.SEV2),
        severity_label=sev_label[:32],
        labels=labels,
        annotations=annotations,
        generator_url=url[:500] if url.startswith(("http://", "https://")) and not _CONTROL.search(url) else None,
        redactions=redactions,
    )


# -- routing file ------------------------------------------------------------------------------------------------------
class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Rule(_Model):
    match: dict[str, str] = Field(min_length=1, max_length=10)
    service: str = Field(pattern=SERVICE.pattern)

    @field_validator("match")
    @classmethod
    def _names(cls, v: dict[str, str]) -> dict[str, str]:
        bad = [k for k in v if not _LABEL_NAME.match(k)]
        if bad:
            raise ValueError(f"not label names: {bad[:3]}")
        return v


class SnapshotSource(_Model):
    connector: str = Field(pattern=KIND_PATTERN)
    templates: list[str] = Field(min_length=1, max_length=12)

    @field_validator("templates")
    @classmethod
    def _ids(cls, v: list[str]) -> list[str]:
        bad = [t for t in v if not re.match(r"^[a-z][a-z0-9_]{1,40}$", t)]
        if bad:
            raise ValueError(f"not template IDs: {bad[:3]}")
        return v


class SnapshotSpec(_Model):
    before_minutes: int = Field(default=180, ge=5, le=300)  # the 3 h the investigation examines
    after_minutes: int = Field(default=30, ge=0, le=120)
    sources: list[SnapshotSource] = Field(min_length=1, max_length=17)

    @model_validator(mode="after")
    def _window(self) -> SnapshotSpec:
        if timedelta(minutes=self.before_minutes + self.after_minutes) > MAX_WINDOW:
            raise ValueError("before_minutes + after_minutes must not exceed 360 (the connectors' 6 h window)")
        kinds = [s.connector for s in self.sources]
        if len(kinds) != len(set(kinds)):
            raise ValueError("each connector may appear once")
        return self


class AlertRouting(_Model):
    service_label: str | None = Field(default=None, pattern=_LABEL_NAME.pattern)
    services: list[str] = Field(default_factory=list, max_length=200)
    rules: list[Rule] = Field(default_factory=list, max_length=100)
    merge_minutes: int = Field(default=30, ge=0, le=720)
    snapshot: SnapshotSpec | None = None

    @field_validator("services")
    @classmethod
    def _services(cls, v: list[str]) -> list[str]:
        bad = [s for s in v if not SERVICE.match(s)]
        if bad:
            raise ValueError(f"not service names: {bad[:3]}")
        return v

    @model_validator(mode="after")
    def _label_needs_services(self) -> AlertRouting:
        if self.service_label and not self.services:
            raise ValueError("service_label needs a services allowlist")
        return self

    def service_for(self, labels: dict[str, str]) -> str | None:
        """The OpsPilot service an alert belongs to, or None (unmapped: a person decides)."""
        for rule in self.rules:
            if all(labels.get(k) == v for k, v in rule.match.items()):
                return rule.service
        if self.service_label:
            value = labels.get(self.service_label, "").strip()
            if value in self.services:
                return value
        return None


def load_routing(path: Path | None) -> tuple[AlertRouting, str | None]:
    """The routing file, or an empty routing (every alert unmapped) and the reason it could not be used."""
    if path is None:
        return AlertRouting(), None
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        return AlertRouting(), f"ALERT_SOURCES_FILE could not be read: {type(exc).__name__}"
    try:
        return AlertRouting.model_validate(raw), None
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        return AlertRouting(), f"ALERT_SOURCES_FILE is invalid at {where or 'top level'}: {first['msg'][:160]}"


def snapshot_window(starts_at: datetime, spec: SnapshotSpec, now: datetime) -> tuple[datetime, datetime]:
    """The incident window for an alert: before/after its start, never ending in the future."""
    start = starts_at - timedelta(minutes=spec.before_minutes)
    end = min(starts_at + timedelta(minutes=spec.after_minutes), now)
    return start, end
