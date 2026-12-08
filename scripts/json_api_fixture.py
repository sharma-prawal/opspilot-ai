"""Synthetic internal log API for the v0.15 declarative JSON-over-HTTP adapter (``infra/adapters/example.yaml``).

A stand-in for the kind of in-house log or metric service a team might put behind OpsPilot with a YAML file instead of
Python. It serves the same incident as ``make telemetry-up`` (2026-11-12 08:00-10:00Z; failing payments from 09:14Z)
over a small JSON API:

- ``GET /api/health``: ``{"status": "ok", "version": "1.4.2"}``;
- ``GET /api/services?from=&to=``: ``{"services": [...]}``;
- ``GET /api/logs/search?service=&from=&to=&level=&limit=``: newest first, ``{"results": [{"ts", "msg", "level",
  "svc", "trace_id"}], "total": N}``; ``from``/``to`` in epoch milliseconds;
- ``GET /api/metrics/error-ratio?service=&from=&to=``: share of error lines per minute, ``{"points": [{"t", "v"}]}``.

Every request needs ``Authorization: Bearer orders-api-fixture-readonly`` (else 401). Anything but GET is refused with
405. Loopback only.

Usage::

    uv run python scripts/json_api_fixture.py --port 8143      # ``make json-api-fixture``

Then, for the API process: ``JSON_ADAPTERS_FILE=infra/adapters/example.yaml`` and
``ORDERS_API_TOKEN=orders-api-fixture-readonly``.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections import defaultdict
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

_GEN = Path(__file__).resolve().parent / "generate_telemetry.py"
_spec = importlib.util.spec_from_file_location("opspilot_generate_telemetry", _GEN)
assert _spec and _spec.loader
gen = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("opspilot_generate_telemetry", gen)
_spec.loader.exec_module(gen)

TOKEN = "orders-api-fixture-readonly"  # noqa: S105 - the fixture's published test token


def load() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for stream in gen.loki_streams():
        svc = stream["stream"]["service_name"]
        for ns, line in stream["values"]:
            f = gen._fields(line)
            level = f.pop("level", "info")
            msg = f.pop("msg", line)
            trace = f.pop("trace_id", None)
            rest = " ".join(f"{k}={v}" for k, v in f.items())
            rows.append(
                {
                    "ts": int(ns) // 1_000_000,
                    "msg": f"{msg} {rest}".strip(),
                    "level": level,
                    "svc": svc,
                    "trace_id": trace,
                }
            )
    rows.sort(key=lambda r: r["ts"])
    return rows


ROWS = load()


def answer(path: str, q: dict[str, str], auth: str | None) -> tuple[int, dict[str, Any]]:
    if auth != f"Bearer {TOKEN}":
        return 401, {"error": "unauthorized"}
    if path == "/api/health":
        return 200, {"status": "ok", "version": "1.4.2"}
    try:
        lo, hi = int(q.get("from", "0")), int(q.get("to", str(2**62)))
    except ValueError:
        return 400, {"error": "from and to are epoch milliseconds"}
    window = [r for r in ROWS if lo <= r["ts"] <= hi]
    if path == "/api/services":
        return 200, {"services": sorted({r["svc"] for r in window})}
    svc = q.get("service", "")
    mine = [r for r in window if r["svc"] == svc]
    if path == "/api/logs/search":
        levels = {x for x in q.get("level", "").split(",") if x}
        hits = [r for r in mine if not levels or r["level"] in levels]
        limit = max(1, min(int(q.get("limit", "100") or 100), 5000))
        return 200, {"results": list(reversed(hits))[:limit], "total": len(hits)}
    if path == "/api/metrics/error-ratio":
        per: dict[int, list[int]] = defaultdict(lambda: [0, 0])
        for r in mine:
            minute = r["ts"] // 60_000 * 60_000
            per[minute][1] += 1
            per[minute][0] += r["level"] == "error"
        return 200, {"points": [{"t": m, "v": round(e / n, 4)} for m, (e, n) in sorted(per.items())]}
    return 404, {"error": "no such endpoint"}


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        self._send(*answer(parts.path, q, self.headers.get("Authorization")))

    def _refuse(self) -> None:
        self._send(405, {"error": "read-only fixture"})

    do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(f"{datetime.now(UTC):%H:%M:%S} {self.command} {self.path.split('?')[0]} {args[1]}\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--port", type=int, default=8143)
    args = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"internal log API fixture on http://127.0.0.1:{args.port}/api ({len(ROWS)} log lines)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
