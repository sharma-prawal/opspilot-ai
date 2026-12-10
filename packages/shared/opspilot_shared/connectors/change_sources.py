"""Change-history mapping for the GitHub and Argo CD connectors (v0.13).

Neither GitHub nor Argo CD knows which OpsPilot service a repository, environment or application belongs to, and
OpsPilot never guesses it from names. The operator states it in ``CHANGE_SOURCES_FILE`` (YAML)::

    services:
      inventory-service:                   # OpsPilot service name ([a-z][a-z0-9._-]{1,62}), kept exactly
        github:
          repository: acme/inventory-service   # owner/name
          environments: [production]           # deployments to these GitHub environments (≤ 5)
          workflows: [deploy.yml]              # runs of these workflow files are deployments (≤ 5)
      api-gateway:
        argocd:
          applications: [api-gateway-prod]     # Argo CD applications (≤ 5), in the Argo CD control-plane namespace
        kubernetes:                            # v0.21: read-only Kubernetes API
          namespace: shop                      # one namespace (DNS-1123 label)
          deployments: [api-gateway]           # Deployments (≤ 5) in that namespace

That file is the allowlist: only the repositories, environments, workflow files and applications named here are ever
requested, nothing is listed or searched account-wide, and a service without a mapping for a connector is recorded
as *not queried* for it. A service may be mapped for several connectors. For Kubernetes, objects are read only in the
mapped namespace, and only those belonging to the mapped Deployments are kept.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from opspilot_shared.connectors.contract import ConnectorError
from opspilot_shared.connectors.templates import DD_SERVICE

MAX_SERVICES = 25
MAX_PER_LIST = 5

# GitHub owner (user/org) and repository names; "." and ".." are not repositories.
REPOSITORY = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/(?!\.{1,2}$)[A-Za-z0-9._-]{1,100}$")
# GitHub environment names are sent as an encoded query parameter; printable, no control characters.
ENVIRONMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._/-]{0,99}$")
WORKFLOW = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.ya?ml$")
# Argo CD application names are Kubernetes resource names (DNS-1123 subdomain).
APPLICATION = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
# v0.21: a Kubernetes namespace is a DNS-1123 label; a Deployment name a DNS-1123 subdomain.
NAMESPACE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
DEPLOYMENT = APPLICATION


@dataclass(frozen=True)
class GitHubScope:
    repository: str
    environments: tuple[str, ...] = ()
    workflows: tuple[str, ...] = ()


@dataclass(frozen=True)
class ArgoScope:
    applications: tuple[str, ...]


@dataclass(frozen=True)
class KubernetesScope:
    namespace: str
    deployments: tuple[str, ...]


@dataclass(frozen=True)
class ServiceChanges:
    github: GitHubScope | None = None
    argocd: ArgoScope | None = None
    kubernetes: KubernetesScope | None = None


@dataclass(frozen=True)
class ChangeSources:
    services: dict[str, ServiceChanges] = field(default_factory=dict)

    def github(self, service: str) -> GitHubScope | None:
        s = self.services.get(service)
        return s.github if s else None

    def argocd(self, service: str) -> ArgoScope | None:
        s = self.services.get(service)
        return s.argocd if s else None

    def kubernetes(self, service: str) -> KubernetesScope | None:
        s = self.services.get(service)
        return s.kubernetes if s else None

    def mapped(self, connector: str) -> list[str]:
        return [name for name, s in self.services.items() if getattr(s, connector) is not None]


def _strings(value: Any, what: str, pattern: re.Pattern[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{what} must be a list of strings")
    if len(value) > MAX_PER_LIST:
        raise ValueError(f"{what}: at most {MAX_PER_LIST} entries")
    for v in value:
        if not pattern.match(v):
            raise ValueError(f"{what}: {v!r} is not a valid name")
    return tuple(dict.fromkeys(value))


def _keys(doc: dict[str, Any], allowed: set[str], where: str) -> None:
    extra = set(doc) - allowed
    if extra:
        raise ValueError(f"{where}: unknown key(s) {', '.join(sorted(map(str, extra)))}")


def parse_change_sources(doc: Any) -> ChangeSources:
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
        raise ValueError("the file needs a 'services' mapping")
    _keys(doc, {"services"}, "top level")
    services: dict[str, ServiceChanges] = {}
    if len(doc["services"]) > MAX_SERVICES:
        raise ValueError(f"at most {MAX_SERVICES} services")
    for name, raw in doc["services"].items():
        if not isinstance(name, str) or not DD_SERVICE.match(name):
            raise ValueError(f"{name!r} is not a valid service name")
        if not isinstance(raw, dict):
            raise ValueError(f"{name}: expected a mapping with 'github', 'argocd' and/or 'kubernetes'")
        _keys(raw, {"github", "argocd", "kubernetes"}, name)
        github = argocd = kubernetes = None
        if raw.get("github") is not None:
            g = raw["github"]
            if not isinstance(g, dict):
                raise ValueError(f"{name}.github must be a mapping")
            _keys(g, {"repository", "environments", "workflows"}, f"{name}.github")
            repo = g.get("repository")
            if not isinstance(repo, str) or not REPOSITORY.match(repo):
                raise ValueError(f"{name}.github.repository must be 'owner/name'")
            envs = _strings(g.get("environments"), f"{name}.github.environments", ENVIRONMENT)
            flows = _strings(g.get("workflows"), f"{name}.github.workflows", WORKFLOW)
            if not envs and not flows:
                raise ValueError(f"{name}.github needs at least one environment or workflow file")
            github = GitHubScope(repo, envs, flows)
        if raw.get("argocd") is not None:
            a = raw["argocd"]
            if not isinstance(a, dict):
                raise ValueError(f"{name}.argocd must be a mapping")
            _keys(a, {"applications"}, f"{name}.argocd")
            apps = _strings(a.get("applications"), f"{name}.argocd.applications", APPLICATION)
            if not apps:
                raise ValueError(f"{name}.argocd needs at least one application")
            argocd = ArgoScope(apps)
        if raw.get("kubernetes") is not None:
            k = raw["kubernetes"]
            if not isinstance(k, dict):
                raise ValueError(f"{name}.kubernetes must be a mapping")
            _keys(k, {"namespace", "deployments"}, f"{name}.kubernetes")
            ns = k.get("namespace")
            if not isinstance(ns, str) or not NAMESPACE.match(ns):
                raise ValueError(f"{name}.kubernetes.namespace must be a namespace name (DNS-1123 label)")
            deps = _strings(k.get("deployments"), f"{name}.kubernetes.deployments", DEPLOYMENT)
            if not deps:
                raise ValueError(f"{name}.kubernetes needs at least one deployment")
            kubernetes = KubernetesScope(ns, deps)
        if github is None and argocd is None and kubernetes is None:
            raise ValueError(f"{name}: map it to 'github', 'argocd' and/or 'kubernetes'")
        services[name] = ServiceChanges(github, argocd, kubernetes)
    return ChangeSources(services)


def load_change_sources(path: Path | str | None) -> ChangeSources:
    if path is None or not str(path).strip():
        raise ConnectorError(
            "not_configured",
            "set CHANGE_SOURCES_FILE (the service → repository / Argo CD application / Kubernetes deployment mapping)",
        )
    try:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return parse_change_sources(doc)
    except OSError as exc:
        raise ConnectorError("not_configured", f"CHANGE_SOURCES_FILE cannot be read ({exc.strerror})") from None
    except (ValueError, yaml.YAMLError) as exc:
        raise ConnectorError(
            "not_configured", f"CHANGE_SOURCES_FILE is invalid: {str(exc).splitlines()[0][:200]}"
        ) from None
