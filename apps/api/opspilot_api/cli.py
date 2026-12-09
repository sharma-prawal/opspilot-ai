"""``opspilot`` management CLI: migrate, worker, ingest, search, simulate, investigate, models, sanitize-secrets.

Evaluation has its own entry point (``opspilot-eval``) so nothing in the app imports the harness.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from typing import Any

from opspilot_shared.config import REPO_ROOT, get_settings
from opspilot_shared.domain.knowledge import RetrievalMode
from opspilot_shared.logging import configure_logging


def _worker(args: argparse.Namespace) -> None:
    """v0.17: run the background worker (EXECUTION_MODE=worker) until SIGTERM/SIGINT or loss of execution ownership."""
    import signal

    from opspilot_api.worker import serve

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)

    async def run() -> int:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        return await serve(settings, stop)

    sys.exit(asyncio.run(run()))


def _migrate(args: argparse.Namespace) -> None:
    import os

    from alembic import command
    from alembic.config import Config

    from opspilot_api.checkpointing import setup_checkpointer

    settings = get_settings()
    database = args.database or settings.db_name
    os.environ["OPSPILOT_MIGRATE_DATABASE"] = database
    command.upgrade(Config(str(REPO_ROOT / "alembic.ini")), "head")
    asyncio.run(setup_checkpointer(settings, database=database))
    print(json.dumps({"database": database, "alembic": "head", "langgraph_checkpointer": "ready"}))


async def _with_infra(fn: Callable[[Any], Awaitable[Any]]) -> Any:
    from opspilot_api.container import Infrastructure

    infra = Infrastructure.create(get_settings())
    try:
        return await fn(infra)
    finally:
        await infra.aclose()


def _ingest(args: argparse.Namespace) -> None:
    async def run(infra: Any) -> None:
        report = await infra.ingestion().ingest_directory(reindex=args.reindex)
        out = report.as_dict()
        if not args.verbose:
            out.pop("items")
        print(json.dumps(out, indent=2))
        if report.status == "failed":
            sys.exit(1)

    asyncio.run(_with_infra(run))


def _search(args: argparse.Namespace) -> None:
    async def run(infra: Any) -> None:
        resp = await infra.retriever().search(args.query, mode=RetrievalMode(args.mode), top_k=args.top_k, caller="cli")
        for r in resp.results:
            print(f"{r.score:.4f}  v={r.vector_rank} k={r.keyword_rank}  {r.source_uri} :: {r.heading_path}")
        print(f"-- {len(resp.results)} results in {resp.latency_ms} ms (query_id={resp.query_id})")

    asyncio.run(_with_infra(run))


def _simulate(args: argparse.Namespace) -> None:
    from opspilot_api.services.incidents import simulate_incident_cli

    asyncio.run(_with_infra(lambda infra: simulate_incident_cli(infra, args.scenario, if_none=args.if_none)))


def _investigate(args: argparse.Namespace) -> None:
    from opspilot_api.demo import run_demo

    asyncio.run(run_demo(get_settings(), scenario=args.scenario, decision=args.decision, out=args.out))


def _models(args: argparse.Namespace) -> None:
    from opspilot_shared.llm.models import inspect_configured_models

    settings = get_settings()
    if args.model:  # check a candidate without editing .env (same as running with LLM_MODEL=<name>)
        settings = settings.model_copy(update={"llm_model": args.model})
    report = asyncio.run(inspect_configured_models(settings, probe=args.probe))
    print(json.dumps(report, indent=2))
    if not (report["llm"]["compatible"] and report["embedding"]["compatible"]):
        sys.exit(1)


def _sanitize_secrets(args: argparse.Namespace) -> None:
    from opspilot_api.services.sanitize import sanitize_secrets

    async def run(infra: Any) -> None:
        print(json.dumps(await sanitize_secrets(infra.session_factory, apply=args.apply), indent=2))

    asyncio.run(_with_infra(run))


def _uploads(args: argparse.Namespace) -> None:
    """List or purge uploaded incidents (v0.5). Purging also deletes their investigation checkpoints, which needs the
    execution-owner lock: stop the API first (or delete single incidents from the web UI while it runs).

    ``migrate-storage`` (v0.9.1) copies raw files recorded in another location (e.g. an older checkout's
    ``var/uploads``) into ``UPLOAD_DIR``, verified by SHA-256. Dry run unless ``--apply``; it never deletes the
    originals and never changes database rows. It only reads the database, so the API may keep running."""
    from sqlalchemy import select

    from opspilot_api.checkpointing import checkpointer_pool
    from opspilot_api.ownership import ExecutionOwnership
    from opspilot_api.services.upload_storage import UploadStorage
    from opspilot_api.services.uploads import UploadService
    from opspilot_shared.db.models import OpsIncident, OpsUploadedDataset

    settings = get_settings()
    storage = UploadStorage(settings.upload_dir)

    async def rows_of(infra: Any) -> list[Any]:
        async with infra.session_factory() as s:
            return list(
                (
                    await s.execute(
                        select(OpsIncident, OpsUploadedDataset)
                        .join(OpsUploadedDataset, OpsUploadedDataset.incident_id == OpsIncident.id)
                        .where(OpsIncident.evidence_source == "upload")
                        .order_by(OpsIncident.created_at)
                    )
                ).all()
            )

    async def migrate_storage(infra: Any) -> None:
        results = [
            {"incident": inc.reference, **storage.migrate(ds.id, ds.storage_dir, apply=args.apply)}
            for inc, ds in await rows_of(infra)
        ]
        counts: dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print(
            json.dumps(
                {"upload_dir": str(storage.root), "applied": args.apply, "summary": counts, "datasets": results},
                indent=2,
            )
        )

    async def listing(infra: Any) -> None:
        async with infra.session_factory() as s:
            rows = (
                await s.execute(
                    select(OpsIncident, OpsUploadedDataset)
                    .join(OpsUploadedDataset, OpsUploadedDataset.incident_id == OpsIncident.id)
                    .order_by(OpsIncident.created_at)
                )
            ).all()
        items = [
            {
                "incident": inc.reference,
                "id": str(inc.id),
                "created_at": inc.created_at.isoformat(),
                "files": [f["name"] for f in ds.files],
                "records": ds.summary.get("records"),
                **({"storage": storage.locate(ds.id, ds.storage_dir)} if inc.evidence_source == "upload" else {}),
            }
            for inc, ds in rows
        ]
        print(json.dumps({"upload_dir": str(storage.root), "uploads": items}, indent=2))

    async def purge(infra: Any) -> None:
        ownership = ExecutionOwnership(settings)
        try:
            await ownership.acquire()
        except Exception as exc:
            print(json.dumps({"error": f"cannot take the execution-owner lock ({exc}); stop the API and retry"}))
            sys.exit(2)
        try:
            async with checkpointer_pool(settings, fence=ownership.fence) as saver:
                svc = UploadService(infra.session_factory, settings, checkpointer=saver)
                print(json.dumps(await svc.purge(older_than_days=args.older_than_days), indent=2))
        finally:
            await ownership.release()

    actions = {"purge": purge, "list": listing, "migrate-storage": migrate_storage}
    asyncio.run(_with_infra(actions[args.action]))


def main(argv: list[str] | None = None) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, "console")
    parser = argparse.ArgumentParser(prog="opspilot")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("migrate", help="apply Alembic migrations and LangGraph checkpointer setup")
    p.add_argument("--database", default=None)
    p.set_defaults(fn=_migrate)

    p = sub.add_parser("worker", help="run the background worker (EXECUTION_MODE=worker): investigations, decisions")
    p.set_defaults(fn=_worker)

    p = sub.add_parser("ingest", help="ingest the knowledge directory (incremental)")
    p.add_argument("--reindex", action="store_true", help="re-chunk and re-embed every document")
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(fn=_ingest)

    p = sub.add_parser("search", help="query the knowledge base")
    p.add_argument("query")
    p.add_argument("--mode", default="hybrid", choices=[m.value for m in RetrievalMode])
    p.add_argument("--top-k", type=int, default=5)
    p.set_defaults(fn=_search)

    p = sub.add_parser("simulate", help="create a simulated environment + incident")
    p.add_argument("--scenario", default="INC-001")
    p.add_argument("--if-none", action="store_true", help="skip if an open incident for the scenario exists")
    p.set_defaults(fn=_simulate)

    p = sub.add_parser("investigate", help="end-to-end: simulate, investigate, decide approval, report")
    p.add_argument("--scenario", default="INC-001")
    p.add_argument("--decision", default="approve", choices=["approve", "reject", "none"])
    p.add_argument("--out", default=None, help="write the run summary JSON here")
    p.set_defaults(fn=_investigate)

    p = sub.add_parser(
        "models", help="show the configured chat/embedding models, their local capabilities and compatibility"
    )
    p.add_argument("--probe", action="store_true", help="also run one structured-output call through the adapter")
    p.add_argument("--model", default=None, help="check this chat model instead of LLM_MODEL")
    p.set_defaults(fn=_models)

    p = sub.add_parser(
        "sanitize-secrets", help="count (default) or redact credentials stored in JSON columns; prints counts only"
    )
    p.add_argument("--apply", action="store_true", help="redact the values in place (otherwise dry-run)")
    p.set_defaults(fn=_sanitize_secrets)

    p = sub.add_parser("uploads", help="list uploaded incidents, or purge those older than the retention period")
    p.add_argument("action", choices=["list", "purge", "migrate-storage"])
    p.add_argument("--apply", action="store_true", help="migrate-storage: copy (default: dry run)")
    p.add_argument("--older-than-days", type=int, default=None, help="default: UPLOAD_RETENTION_DAYS")
    p.set_defaults(fn=_uploads)

    args = parser.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
