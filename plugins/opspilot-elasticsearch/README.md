# opspilot-elasticsearch

A read-only **Elasticsearch** and **OpenSearch** log connector for OpsPilot AI, built as a *custom adapter* (v0.15).
It lives outside OpsPilot's source and is found through the `opspilot.connectors` entry-point group. OpsPilot loads
it only when you name it in `CONNECTOR_PLUGINS`.

It is also the reference example for writing your own adapter: see
[docs/integrations/CUSTOM_ADAPTERS.md](../../docs/integrations/CUSTOM_ADAPTERS.md).

## Install and enable

Install it into the environment OpsPilot runs in (it uses OpsPilot's `opspilot_shared` connector API), then enable
it in `.env`:

```bash
uv pip install ./plugins/opspilot-elasticsearch   # in this repository it is already installed for development
```

```dotenv
CONNECTOR_PLUGINS=elasticsearch          # or opensearch, or elasticsearch,opensearch
ELASTICSEARCH_URL=https://es.example.com:9200
ELASTICSEARCH_INDEX=logs-*               # index, alias, data stream or pattern (up to 5, comma-separated)
ELASTICSEARCH_API_KEY=<encoded API key>  # or ELASTICSEARCH_USERNAME / ELASTICSEARCH_PASSWORD
```

OpenSearch uses the same settings with the `OPENSEARCH_` prefix. API keys are an Elasticsearch feature; with the
OpenSearch security plugin, use a read-only user with `OPENSEARCH_USERNAME` and `OPENSEARCH_PASSWORD`.

Field names default to ECS (`@timestamp`, `message`, `log.level`, `service.name`, `trace.id`, `span.id`). Override
them with `<PREFIX>_TIME_FIELD`, `_MESSAGE_FIELD`, `_LEVEL_FIELD`, `_SERVICE_FIELD`, `_TRACE_FIELD` and `_SPAN_FIELD`.
The service field must be a keyword field, because the service is matched exactly with a `term` filter.

## A read-only API key (Elasticsearch)

```http
POST /_security/api_key
{"name": "opspilot-read", "role_descriptors": {"opspilot_read": {
  "cluster": ["monitor"],
  "indices": [{"names": ["logs-*"], "privileges": ["read", "view_index_metadata"]}]}}}
```

Use the `encoded` value of the answer. The connection test asks Elasticsearch (`_has_privileges`) whether the
credentials could also write, and warns if they could.

## What it does

| Template | Signal | What it returns |
|---|---|---|
| `errors_warnings` | log | lines at error/warning level, or mentioning an error, exception, timeout or refusal |
| `lifecycle` | log | lines about starting, stopping, restarting, deploying or a version |
| `error_count` | metric `log_error_count` | error/fatal lines per time bucket (an empty bucket is a real zero) |
| `log_volume` (off by default) | metric `log_volume` | all lines per time bucket |

It sends only `GET /` and `POST /<index>/_search`, plus, on Elasticsearch, `POST /_security/user/_has_privileges`.
The service goes into a `term` filter and the window into a `range` filter. The only text that reaches
`query_string` is the template's own, with `$level` and `$message` replaced by the configured field names. Leading
wildcards are refused. You can add templates for `elasticsearch` or `opensearch` in `TELEMETRY_TEMPLATES_FILE`,
following the same rules.

## Tests

`tests/` runs OpsPilot's conformance kit against both engines, plus unit tests for queries, records and errors.
`make search-up` (in OpsPilot) starts a real Elasticsearch 9.5.7 or OpenSearch 3.10.1 seeded with the synthetic
incident.
