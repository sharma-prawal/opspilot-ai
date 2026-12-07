"""Synthetic GitHub and Argo CD change-history fixture (v0.13): documented wire formats, fictional data.

One loopback HTTP server answers the read-only endpoints the OpsPilot change connectors call, in the JSON shapes the
providers document:

- GitHub REST API (``X-GitHub-Api-Version: 2022-11-28``): ``GET /repos/{owner}/{repo}/deployments`` (filtered by
  ``environment``, newest first, ``per_page``/``page``), ``GET .../deployments/{id}/statuses`` (newest first) and
  ``GET .../actions/workflows/{file}/runs`` (``created=<start>..<end>``, ``{"total_count", "workflow_runs"}``).
  Errors are ``{"message", "documentation_url", "status"}``: 401 ``Bad credentials``, 404 ``Not Found``.
- Argo CD API: ``GET /api/version`` and ``GET /api/v1/applications/{name}`` with ``status.history`` (successful syncs:
  ``revision``, ``deployedAt``, ``deployStartedAt``, ``source``, ``initiatedBy``) and ``status.operationState``.
  Errors are ``{"error", "code", "message"}``: 401 (code 16), 403 ``permission denied`` (code 7), 404.

Every request must carry ``Authorization: Bearer <token>``; only the tokens below are accepted. Any method other than
GET is refused with 405 and recorded, so tests can prove the connectors only read.

The story (all synthetic, matching ``scripts/cloudwatch_fixture.py``; incident 2026-11-18 14:12Z): inventory-service
3.8.0 ("move DB pool settings to SSM") is deployed to production by its ``deploy.yml`` workflow from 13:56Z; the
GitHub deployment is created at 13:58:40Z and succeeds at 14:02:20Z, seconds after the service logs that it loaded
``db.pool.max_size=8``. pricing-service 2.14.0 was deployed at 13:20Z: close in time, unrelated to the failing call
chain. checkout-service had no deployment in the look-back. api-gateway is deployed by Argo CD and synced at 09:05Z.
Scenario entries exercise failures: audit-worker's repository is invisible to the token (404), search-service's
Argo CD application has a rollback in its history and a failed current sync, billing-service's application is
forbidden (403).

Usage::

    uv run python scripts/change_history_fixture.py --port 8135          # ``make change-fixture``

Then, for the API process only: ``GITHUB_CHANGES_ENABLED=true GITHUB_CHANGES_API_URL=http://127.0.0.1:8135
GITHUB_CHANGES_TOKEN=github_pat_fixture_readonly ARGOCD_URL=http://127.0.0.1:8135 ARGOCD_TOKEN=argocd-fixture-readonly
CHANGE_SOURCES_FILE=infra/changes/sources.fixture.yaml``.
"""

from __future__ import annotations

import argparse
import json
import re
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

GITHUB_TOKENS = {"github_pat_fixture_readonly": "fine-grained", "ghp_fixture_classic_token": "classic"}
ARGOCD_TOKENS = {"argocd-fixture-readonly"}
INCIDENT_TIME = "2026-11-18T14:12:00Z"
OWNER = "acme-shop"


def _user(login: str) -> dict[str, Any]:
    return {"login": login, "id": abs(hash(login)) % 10_000_000, "type": "Bot" if login.endswith("bot") else "User"}


def _deployment(
    repo: str, dep_id: int, ref: str, sha: str, env: str, created: str, desc: str, who: str
) -> dict[str, Any]:
    base = f"https://api.github.com/repos/{OWNER}/{repo}/deployments/{dep_id}"
    return {
        "url": base,
        "id": dep_id,
        "node_id": f"DE_fixture{dep_id}",
        "sha": sha,
        "ref": ref,
        "task": "deploy",
        "payload": {},
        "original_environment": env,
        "environment": env,
        "description": desc,
        "creator": _user(who),
        "created_at": created,
        "updated_at": created,
        "statuses_url": f"{base}/statuses",
        "repository_url": f"https://api.github.com/repos/{OWNER}/{repo}",
        "transient_environment": False,
        "production_environment": env == "production",
    }


def _status(dep_id: int, n: int, state: str, at: str, env: str) -> dict[str, Any]:
    return {
        "id": dep_id * 10 + n,
        "state": state,
        "creator": _user("release-bot"),
        "description": f"Deployment {state}",
        "environment": env,
        "target_url": "",
        "created_at": at,
        "updated_at": at,
        "log_url": "",
    }


INV_SHA = "9f2c1ab4e7d03c5b8a6f1e2d4c9b7a0e3f5d8c21"
DEPLOYMENTS: dict[str, list[dict[str, Any]]] = {
    "inventory-service": [
        _deployment("inventory-service", 910001, "v3.7.2", "4be61c0a9d2e7f3b5c8a1d6e0f9b2c4a7d3e5f18", "production",
                    "2026-11-17T18:20:05Z", "inventory-service 3.7.2", "release-bot"),
        _deployment("inventory-service", 910002, "v3.8.0", INV_SHA, "production", "2026-11-18T13:58:40Z",
                    "inventory-service 3.8.0: move DB pool settings to SSM (#482)", "release-bot"),
        _deployment("inventory-service", 910003, "v3.8.1-rc1", "0c3d5e7f9a1b2c4d6e8f0a2b4c6d8e0f1a3b5c7d", "staging",
                    "2026-11-18T12:40:00Z", "staging candidate", "dana-ops"),
    ],
    "pricing-service": [
        _deployment("pricing-service", 920001, "v2.14.0", "7a1b3c5d7e9f1a2b4c6d8e0f2a4b6c8d0e1f3a5b", "production",
                    "2026-11-18T13:20:12Z", "pricing-service 2.14.0: currency rounding fix (#311)", "lee-pricing"),
    ],
    "checkout-service": [
        _deployment("checkout-service", 930001, "v5.2.0", "2d4f6a8c0e1b3d5f7a9c1e3b5d7f9a0c2e4b6d8f", "production",
                    "2026-11-12T09:30:00Z", "checkout-service 5.2.0", "release-bot"),
    ],
}  # fmt: skip
STATUSES: dict[int, list[dict[str, Any]]] = {
    910001: [_status(910001, 1, "in_progress", "2026-11-17T18:20:09Z", "production"),
             _status(910001, 2, "success", "2026-11-17T18:23:40Z", "production")],
    910002: [_status(910002, 1, "in_progress", "2026-11-18T13:58:45Z", "production"),
             _status(910002, 2, "success", "2026-11-18T14:02:20Z", "production")],
    920001: [_status(920001, 1, "success", "2026-11-18T13:24:05Z", "production")],
    930001: [_status(930001, 1, "success", "2026-11-12T09:34:10Z", "production")],
}  # fmt: skip


def _run(
    repo: str, run_id: int, number: int, title: str, sha: str, started: str, updated: str, who: str
) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": "Deploy",
        "head_branch": "main",
        "head_sha": sha,
        "path": ".github/workflows/deploy.yml",
        "display_title": title,
        "run_number": number,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "workflow_id": 61001,
        "url": f"https://api.github.com/repos/{OWNER}/{repo}/actions/runs/{run_id}",
        "html_url": f"https://github.com/{OWNER}/{repo}/actions/runs/{run_id}",
        "created_at": started,
        "updated_at": updated,
        "run_started_at": started,
        "run_attempt": 1,
        "actor": _user(who),
        "triggering_actor": _user(who),
    }


RUNS: dict[tuple[str, str], list[dict[str, Any]]] = {
    ("inventory-service", "deploy.yml"): [
        _run("inventory-service", 7000, 213, "Release 3.7.2", "4be61c0a9d2e7f3b5c8a1d6e0f9b2c4a7d3e5f18",
             "2026-11-17T18:17:30Z", "2026-11-17T18:24:02Z", "dana-ops"),
        _run("inventory-service", 7001, 214, "Release 3.8.0: move DB pool settings to SSM (#482)", INV_SHA,
             "2026-11-18T13:56:10Z", "2026-11-18T14:02:31Z", "dana-ops"),
    ],
}  # fmt: skip


def _hist(n: int, rev: str, started: str, deployed: str, path: str, automated: bool, user: str = "") -> dict[str, Any]:
    who: dict[str, Any] = {"automated": True} if automated else {"username": user}
    return {
        "id": n,
        "revision": rev,
        "deployStartedAt": started,
        "deployedAt": deployed,
        "source": {"repoURL": f"https://github.com/{OWNER}/deploy-config.git", "path": path, "targetRevision": "main"},
        "initiatedBy": who,
    }


APPLICATIONS: dict[str, dict[str, Any]] = {
    "shop-api-gateway-prod": {
        "history": [
            _hist(41, "a11c2e4f6a8b0c1d3e5f7a9b1c3d5e7f9a0b2c4d", "2026-11-16T10:00:02Z", "2026-11-16T10:00:41Z",
                  "apps/api-gateway/prod", True),
            _hist(42, "b22d4f6a8c0e1b3d5f7a9c1e3b5d7f9a0c2e4b6d", "2026-11-18T09:05:01Z", "2026-11-18T09:05:30Z",
                  "apps/api-gateway/prod", True),
        ],
        "operationState": {"phase": "Succeeded", "message": "successfully synced (all tasks run)",
                           "startedAt": "2026-11-18T09:05:01Z", "finishedAt": "2026-11-18T09:05:30Z",
                           "syncResult": {"revision": "b22d4f6a8c0e1b3d5f7a9c1e3b5d7f9a0c2e4b6d"},
                           "operation": {"initiatedBy": {"automated": True}}},
    },
    "search-service-prod": {  # scenario: a rollback in the history, then a failed sync
        "history": [
            _hist(7, "c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1", "2026-11-17T08:00:00Z", "2026-11-17T08:00:30Z",
                  "apps/search/prod", True),
            _hist(8, "c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2", "2026-11-18T11:00:00Z", "2026-11-18T11:00:40Z",
                  "apps/search/prod", True),
            _hist(9, "c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1", "2026-11-18T11:30:00Z", "2026-11-18T11:30:25Z",
                  "apps/search/prod", False, "sam-oncall"),
        ],
        "operationState": {"phase": "Failed", "message": "one or more objects failed to apply",
                           "startedAt": "2026-11-18T13:40:00Z", "finishedAt": "2026-11-18T13:41:10Z",
                           "syncResult": {"revision": "c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3"},
                           "operation": {"initiatedBy": {"username": "sam-oncall"}}},
    },
}  # fmt: skip
FORBIDDEN_APPS = {"billing-service-prod"}


class State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []


STATE = State()


def _t(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


class Handler(BaseHTTPRequestHandler):
    server_version = "change-history-fixture"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet
        return

    def _send(self, status: int, doc: Any) -> None:
        body = json.dumps(doc).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self, method: str) -> tuple[str, dict[str, str]]:
        parts = urlsplit(self.path)
        query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
        auth = self.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
        with STATE.lock:
            STATE.calls.append(
                {
                    "method": method,
                    "path": parts.path,
                    "query": query,
                    "token": "github" if token in GITHUB_TOKENS else "argocd" if token in ARGOCD_TOKENS else "other",
                    "api_version": self.headers.get("X-GitHub-Api-Version"),
                }
            )
        return parts.path, query

    def _refuse(self) -> None:
        self._record(self.command)
        self._send(405, {"message": "fixture is read-only"})

    do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

    def do_GET(self) -> None:
        if self.path == "/_fixture/state":
            with STATE.lock:
                self._send(200, {"calls": STATE.calls[-300:]})
            return
        path, query = self._record("GET")
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        try:
            if path.startswith("/repos/"):
                self._github(path, query, token)
            elif path.startswith("/api/"):
                self._argocd(path, token)
            else:
                self._send(404, {"message": "Not Found"})
        except BrokenPipeError:
            return

    # -- GitHub -----------------------------------------------------------------------------------------------------
    def _gh_error(self, status: int, message: str) -> None:
        self._send(
            status, {"message": message, "documentation_url": "https://docs.github.com/rest", "status": str(status)}
        )

    def _github(self, path: str, query: dict[str, str], token: str) -> None:
        if token not in GITHUB_TOKENS:
            self._gh_error(401, "Bad credentials")
            return
        m = re.fullmatch(rf"/repos/{OWNER}/([a-z0-9-]+)(/.*)?", path)
        if not m or m.group(1) not in {*DEPLOYMENTS, *(r for r, _ in RUNS)}:
            self._gh_error(404, "Not Found")
            return
        repo, rest = m.group(1), m.group(2) or ""
        if rest == "":
            self._send(200, {"full_name": f"{OWNER}/{repo}", "private": True})
        elif rest == "/deployments":
            rows = [
                d
                for d in DEPLOYMENTS.get(repo, [])
                if not query.get("environment") or d["environment"] == query["environment"]
            ]
            rows.sort(key=lambda d: d["created_at"], reverse=True)
            per, page = min(int(query.get("per_page", "30")), 100), max(int(query.get("page", "1")), 1)
            self._send(200, rows[(page - 1) * per : page * per])
        elif sm := re.fullmatch(r"/deployments/(\d+)/statuses", rest):
            dep = int(sm.group(1))
            if not any(d["id"] == dep for d in DEPLOYMENTS.get(repo, [])):
                self._gh_error(404, "Not Found")
                return
            self._send(200, sorted(STATUSES.get(dep, []), key=lambda s: s["created_at"], reverse=True))
        elif wm := re.fullmatch(r"/actions/workflows/([A-Za-z0-9._-]+)/runs", rest):
            if (repo, wm.group(1)) not in RUNS:
                self._gh_error(404, "Not Found")
                return
            runs = RUNS[(repo, wm.group(1))]
            if "created" in query:
                lo, _, hi = query["created"].partition("..")
                runs = [r for r in runs if _t(lo) <= _t(r["created_at"]) <= _t(hi)]
            runs = sorted(runs, key=lambda r: r["created_at"], reverse=True)
            per = min(int(query.get("per_page", "30")), 100)
            self._send(200, {"total_count": len(runs), "workflow_runs": runs[:per]})
        else:
            self._gh_error(404, "Not Found")

    # -- Argo CD ----------------------------------------------------------------------------------------------------
    def _argocd(self, path: str, token: str) -> None:
        if path == "/api/version":
            self._send(200, {"Version": "v2.13.2+fixture", "BuildDate": "2026-10-01T00:00:00Z"})
            return
        if token not in ARGOCD_TOKENS:
            self._send(
                401, {"error": "invalid session: token signature is invalid", "code": 16, "message": "invalid session"}
            )
            return
        m = re.fullmatch(r"/api/v1/applications/([a-z0-9.-]+)", path)
        if not m:
            self._send(404, {"error": "not found", "code": 5, "message": "not found"})
            return
        name = m.group(1)
        if name in FORBIDDEN_APPS:
            self._send(403, {"error": "permission denied", "code": 7, "message": "permission denied"})
            return
        app = APPLICATIONS.get(name)
        if app is None:
            self._send(
                404, {"error": f'applications.argoproj.io "{name}" not found', "code": 5, "message": "not found"}
            )
            return
        last = app["history"][-1]
        self._send(
            200,
            {
                "metadata": {"name": name, "namespace": "argocd"},
                "spec": {"project": "shop", "source": last["source"], "destination": {"namespace": "shop-prod"}},
                "status": {
                    "sync": {"status": "Synced", "revision": last["revision"]},
                    "health": {"status": "Healthy"},
                    "history": app["history"],
                    "operationState": app["operationState"],
                    "resources": [],
                },
            },
        )


def serve(port: int) -> ThreadingHTTPServer:
    STATE.__init__()  # type: ignore[misc]  # a fresh call log per server (tests start one per case)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    return httpd


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--port", type=int, default=8135)
    args = ap.parse_args()
    httpd = serve(args.port)
    print(
        f"synthetic GitHub / Argo CD change-history fixture on http://127.0.0.1:{args.port} (incident {INCIDENT_TIME})"
    )
    httpd.serve_forever()


if __name__ == "__main__":
    main()
