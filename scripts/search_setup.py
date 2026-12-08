"""Seed the local Elasticsearch or OpenSearch with the synthetic incident and write the plugin settings (v0.15).

Run by ``make search-up``; talks only to a loopback address. The logs are the ones ``generate_telemetry.py`` pushes
to Loki (2026-11-12 08:00-10:00Z, three services), stored as ECS documents: ``@timestamp``, ``message`` (the line's
``msg`` followed by its other ``key=value`` fields), ``log.level``, ``service.name`` and ``trace.id``.

- Elasticsearch: the data stream ``logs-opspilot-default`` (the built-in ``logs-*-*`` template maps ECS fields), and
  a read-only API key (``read`` and ``view_index_metadata`` on ``logs-*``, cluster ``monitor``) created with the
  ``elastic`` superuser whose password comes from ``ELASTIC_PASSWORD``.
- OpenSearch: the index ``logs-opspilot-default`` with an explicit ECS mapping (security plugin off locally).

Writes ``var/telemetry/<engine>.env`` (0600) with ``CONNECTOR_PLUGINS`` and the ``<ENGINE>_*`` settings. The API key
is never printed.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
_GEN = ROOT / "scripts/generate_telemetry.py"
_spec = importlib.util.spec_from_file_location("opspilot_generate_telemetry", _GEN)
assert _spec and _spec.loader
gen = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("opspilot_generate_telemetry", gen)
_spec.loader.exec_module(gen)

STREAM = "logs-opspilot-default"
MAPPING = {
    "properties": {
        "@timestamp": {"type": "date"},
        "message": {"type": "text"},
        "log": {"properties": {"level": {"type": "keyword"}}},
        "service": {"properties": {"name": {"type": "keyword"}}},
        "trace": {"properties": {"id": {"type": "keyword"}}},
        "labels": {"type": "object", "dynamic": True},
    }
}


def call(
    base: str, path: str, auth: str | None, method: str = "GET", body: Any = None, ndjson: str | None = None
) -> tuple[int, Any]:
    data = ndjson.encode() if ndjson is not None else json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/x-ndjson" if ndjson is not None else "application/json"}
    if auth:
        headers["Authorization"] = auth
    req = urllib.request.Request(base + path, method=method, data=data, headers=headers)  # noqa: S310 - loopback
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - loopback URL checked in main()
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (OSError, http.client.HTTPException):  # not listening yet, or closing connections while it starts
        return 0, None


def documents() -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    for stream in gen.loki_streams():
        labels = stream["stream"]
        for ns, line in stream["values"]:
            f = gen._fields(line)
            level = f.pop("level", "info")
            msg = f.pop("msg", line)
            trace = f.pop("trace_id", None)
            rest = " ".join(f"{k}={v}" for k, v in f.items())
            ts = datetime.fromtimestamp(int(ns) / 1e9, UTC).isoformat().replace("+00:00", "Z")
            doc: dict[str, Any] = {
                "@timestamp": ts,
                "message": f"{msg} {rest}".strip(),
                "log": {"level": level},
                "service": {"name": labels["service_name"]},
                "labels": {"env": labels.get("env"), "namespace": labels.get("namespace")},
            }
            if trace:
                doc["trace"] = {"id": trace}
            docs.append(doc)
    return docs


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--engine", choices=("elasticsearch", "opensearch"), required=True)
    ap.add_argument("--url", required=True)
    args = ap.parse_args()
    base = args.url.rstrip("/")
    if (urllib.parse.urlsplit(base).hostname or "") not in ("127.0.0.1", "localhost", "::1"):
        print("refusing: the local search setup only talks to a loopback address", file=sys.stderr)
        return 2
    admin: str | None = None
    if args.engine == "elasticsearch":
        password = os.environ.get("ELASTIC_PASSWORD", "")
        if not password:
            print("ELASTIC_PASSWORD is not set", file=sys.stderr)
            return 2
        admin = "Basic " + base64.b64encode(f"elastic:{password}".encode()).decode()
    for _ in range(90):
        status, health = call(base, "/_cluster/health", admin)
        if status == 200 and isinstance(health, dict) and health.get("status") in ("green", "yellow"):
            break
        time.sleep(2)
    else:
        print(f"{args.engine} did not become ready", file=sys.stderr)
        return 1

    op = "create"
    if args.engine == "elasticsearch":
        call(base, f"/_data_stream/{STREAM}", admin, "DELETE")
    else:
        call(base, f"/{STREAM}", admin, "DELETE")
        status, _ = call(base, f"/{STREAM}", admin, "PUT", {"mappings": MAPPING})
        if status != 200:
            print(f"cannot create the index (HTTP {status})", file=sys.stderr)
            return 1
        op = "index"
    docs = documents()
    for i in range(0, len(docs), 500):
        lines = [x for d in docs[i : i + 500] for x in (json.dumps({op: {"_index": STREAM}}), json.dumps(d))]
        status, result = call(base, "/_bulk", admin, "POST", ndjson="\n".join(lines) + "\n")
        if status != 200 or not isinstance(result, dict) or result.get("errors"):
            print(f"bulk indexing failed (HTTP {status})", file=sys.stderr)
            return 1
    call(base, f"/{STREAM}/_refresh", admin, "POST")

    prefix = args.engine.upper()
    settings = [f"CONNECTOR_PLUGINS={args.engine}", f"{prefix}_URL={base}", f"{prefix}_INDEX=logs-opspilot-*"]
    if args.engine == "elasticsearch":
        body = {
            "name": "opspilot-read",
            "role_descriptors": {
                "opspilot_read": {
                    "cluster": ["monitor"],
                    "indices": [{"names": ["logs-*"], "privileges": ["read", "view_index_metadata"]}],
                }
            },
        }
        status, key = call(base, "/_security/api_key", admin, "POST", body)
        if status != 200 or not isinstance(key, dict) or not key.get("encoded"):
            print(f"cannot create the read-only API key (HTTP {status})", file=sys.stderr)
            return 1
        settings.append(f"{prefix}_API_KEY={key['encoded']}")

    out = ROOT / f"var/telemetry/{args.engine}.env"
    out.parent.mkdir(parents=True, exist_ok=True)
    header = [
        f"# Written by `make search-up` (scripts/search_setup.py): the {args.engine} plugin for the local test setup.",
        "# Local, loopback-only test credentials. Load these into the API process environment.",
    ]
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join([*header, *settings]) + "\n")
    out.chmod(0o600)
    print(f"{len(docs)} log documents in {STREAM}; settings written to {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
