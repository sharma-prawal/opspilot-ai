"""OpsPilot custom adapter: read-only Elasticsearch and OpenSearch logs (v0.15).

Two entry points in the ``opspilot.connectors`` group, ``elasticsearch`` and ``opensearch``. OpsPilot loads them only
when they are named in ``CONNECTOR_PLUGINS``. Each reads its own settings (``ELASTICSEARCH_*`` or ``OPENSEARCH_*``):

========================  ===============================================================================
``<P>_URL``               base URL of the cluster (required; https unless loopback when credentials are set)
``<P>_INDEX``             index, alias, data stream or pattern to read (default ``logs-*``; up to 5, comma-separated)
``<P>_API_KEY``           Elasticsearch API key (the base64 ``encoded`` value), or
``<P>_USERNAME``          basic auth user, with ``<P>_PASSWORD``
``<P>_SERVICE_FIELD``     keyword field holding the service name (default ``service.name``, ECS)
``<P>_TIME_FIELD``        default ``@timestamp``; ``<P>_MESSAGE_FIELD`` default ``message``
``<P>_LEVEL_FIELD``       default ``log.level``; ``<P>_TRACE_FIELD`` ``trace.id``; ``<P>_SPAN_FIELD`` ``span.id``
========================  ===============================================================================

This package depends on OpsPilot's ``opspilot_shared`` (install it into the same environment as OpsPilot) and uses
only its public connector API, so OpsPilot's source needs no change to use it.
"""

from __future__ import annotations

from opspilot_elasticsearch.connector import SearchConnector, check_template
from opspilot_shared.connectors.contract import QueryTemplate
from opspilot_shared.connectors.plugins import ConnectorPlugin, PluginContext

__version__ = "0.1.0"

ERRORS = (
    "$level:(error OR ERROR OR Error OR err OR warn OR WARN OR Warn OR warning OR WARNING OR fatal OR FATAL "
    "OR critical OR CRITICAL) OR $message:(error OR exception OR timeout OR refused OR unavailable OR failed "
    "OR panic)"
)
LIFECYCLE = (
    '$message:(starting OR started OR "shutting down" OR shutdown OR deploy OR deployed OR rollout OR restart OR '
    "restarted OR version OR config)"
)
ERROR_LEVELS = "$level:(error OR ERROR OR Error OR fatal OR FATAL OR critical OR CRITICAL)"


def templates(kind: str) -> tuple[QueryTemplate, ...]:
    def t(**kw: object) -> QueryTemplate:
        return QueryTemplate.model_validate({"connector": kind, "source": "plugin", **kw})

    return (
        t(
            id="errors_warnings",
            label="Errors and warnings",
            signal="log",
            query=ERRORS,
            description="Log lines at error/warning level or mentioning an error, exception, timeout or refusal",
        ),
        t(
            id="lifecycle",
            label="Starts, stops and deploys",
            signal="log",
            query=LIFECYCLE,
            description="Log lines about starting, stopping, restarting, deploying or a version",
        ),
        t(
            id="error_count",
            label="Error lines per interval",
            signal="metric",
            query=ERROR_LEVELS,
            metric="log_error_count",
            unit="count",
            description="Number of error/fatal log lines per time bucket (empty buckets are zero)",
        ),
        t(
            id="log_volume",
            label="Log lines per interval",
            signal="metric",
            query="*:*",
            metric="log_volume",
            unit="count",
            default=False,
            description="Number of log lines per time bucket",
        ),
    )


def _build(kind: str, ctx: PluginContext) -> SearchConnector | None:
    url = ctx.setting("URL")
    if not url:
        return None
    api_key = ctx.secret("API_KEY") if kind == "elasticsearch" else ""
    password = ctx.secret("PASSWORD")
    return SearchConnector(
        engine=kind,
        url=url,
        index=ctx.setting("INDEX", "logs-*"),
        service_label=ctx.setting("SERVICE_FIELD", "service.name"),
        time_field=ctx.setting("TIME_FIELD", "@timestamp"),
        message_field=ctx.setting("MESSAGE_FIELD", "message"),
        level_field=ctx.setting("LEVEL_FIELD", "log.level"),
        trace_field=ctx.setting("TRACE_FIELD", "trace.id"),
        span_field=ctx.setting("SPAN_FIELD", "span.id"),
        api_key=api_key,
        username=ctx.setting("USERNAME") if not api_key else "",
        password=password if not api_key else "",
        templates=list(ctx.templates),
        limits=ctx.limits,
        transport=ctx.transport,
    )


ELASTICSEARCH = ConnectorPlugin(
    kind="elasticsearch",
    name="Elasticsearch",
    signals=("log", "metric"),
    env_hint="ELASTICSEARCH_URL (and ELASTICSEARCH_API_KEY or ELASTICSEARCH_USERNAME/PASSWORD)",
    build=lambda ctx: _build("elasticsearch", ctx),
    templates=templates("elasticsearch"),
    check_template=check_template,
    docs_url="https://github.com/sharma-prawal/opspilot-ai/blob/main/docs/integrations/ELASTICSEARCH.md",
)

OPENSEARCH = ConnectorPlugin(
    kind="opensearch",
    name="OpenSearch",
    signals=("log", "metric"),
    env_hint="OPENSEARCH_URL (and OPENSEARCH_USERNAME/PASSWORD when the security plugin is on)",
    build=lambda ctx: _build("opensearch", ctx),
    templates=templates("opensearch"),
    check_template=check_template,
    docs_url="https://github.com/sharma-prawal/opspilot-ai/blob/main/docs/integrations/ELASTICSEARCH.md",
)

__all__ = ["ELASTICSEARCH", "OPENSEARCH", "SearchConnector", "check_template", "templates"]
