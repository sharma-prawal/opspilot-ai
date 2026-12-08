# Elasticsearch and OpenSearch (v0.15 example plugin)

`plugins/opspilot-elasticsearch` is a read-only log connector for Elasticsearch and OpenSearch. It is built as a
[custom adapter](CUSTOM_ADAPTERS.md): a separate Python package found through the `opspilot.connectors` entry-point
group. It changes nothing in OpsPilot's source and is the reference example for writing your own plugin. Like every
custom adapter, it is shown as **Custom · unverified**.

**Verified:** against local `elasticsearch:9.5.7` (security on, read-only API key) and `opensearchproject/opensearch:3.10.1`
(security plugin off) containers seeded with the synthetic incident, and through the conformance kit for both
engines. **Not verified:** Elastic Cloud, Amazon OpenSearch Service, the OpenSearch security plugin, cross-cluster
search, Elasticsearch 7.x/8.x and OpenSearch 2.x.

## Enable it

The package is installed in this repository's development environment (`uv sync`). Elsewhere, install it into the
API's environment:

```bash
uv pip install ./plugins/opspilot-elasticsearch
```

Then set, in `.env` (backend only; never `NEXT_PUBLIC_*`), and restart the API:

```dotenv
CONNECTOR_PLUGINS=elasticsearch          # or opensearch, or elasticsearch,opensearch
ELASTICSEARCH_URL=https://es.example.com:9200
ELASTICSEARCH_INDEX=logs-*               # index, alias, data stream or pattern; up to 5, comma-separated
ELASTICSEARCH_API_KEY=<encoded API key>  # or ELASTICSEARCH_USERNAME / ELASTICSEARCH_PASSWORD
```

OpenSearch uses the same settings with the `OPENSEARCH_` prefix. API keys are an Elasticsearch feature; with the
OpenSearch security plugin, use a read-only user (`OPENSEARCH_USERNAME`, `OPENSEARCH_PASSWORD`). Credentials are sent
only over https or to a loopback address.

| Setting (`ELASTICSEARCH_` or `OPENSEARCH_`) | Default | Meaning |
|---|---|---|
| `URL` | (required) | The cluster's base URL |
| `INDEX` | `logs-*` | Index names or patterns to search (lower case; no leading `-`, `_` or `..`) |
| `API_KEY` | | Elasticsearch only: the `encoded` value of a read-only API key |
| `USERNAME`, `PASSWORD` | | Basic authentication |
| `TIME_FIELD` | `@timestamp` | Event time |
| `MESSAGE_FIELD` | `message` | Log text |
| `LEVEL_FIELD` | `log.level` | Severity |
| `SERVICE_FIELD` | `service.name` | Service; must be a `keyword` field, matched exactly |
| `TRACE_FIELD`, `SPAN_FIELD` | `trace.id`, `span.id` | Kept on log records for trace correlation |

## A read-only Elasticsearch API key

```http
POST /_security/api_key
{"name": "opspilot-read", "role_descriptors": {"opspilot_read": {
  "cluster": ["monitor"],
  "indices": [{"names": ["logs-*"], "privileges": ["read", "view_index_metadata"]}]}}}
```

Use the `encoded` value of the answer. The connection test asks Elasticsearch (`_has_privileges`) whether the
credentials could also write, and warns, without failing, if they could. OpsPilot only ever sends searches.

## What it sends

| Request | When |
|---|---|
| `GET /` | Connection test: version and distribution (OpenSearch reports `distribution: opensearch`) |
| `POST /<index>/_search` | Previews, service lists and snapshots: a search, never a write |
| `POST /_security/user/_has_privileges` | Elasticsearch connection test only |

Every other path and method is refused by the read-only HTTP client, and redirects are refused. The service goes into
a `term` filter and the window into a `range` filter. The only text that reaches `query_string` is the template's own,
with `$level` and `$message` replaced by the configured field names, and with leading wildcards and wildcard
analysis disabled.

## Templates

| Template | Signal | Returns |
|---|---|---|
| `errors_warnings` | log | lines at error or warning level, or mentioning an error, exception, timeout or refusal |
| `lifecycle` | log | lines about starting, stopping, restarting, deploying or a version |
| `error_count` | metric `log_error_count` | error and fatal lines per time bucket (`date_histogram` with `min_doc_count: 0`, so an empty bucket is a real zero) |
| `log_volume` (off by default) | metric `log_volume` | all lines per time bucket |

You can add templates for `elasticsearch` or `opensearch` in `TELEMETRY_TEMPLATES_FILE`. They are checked by the
plugin: the signal must be log or metric (a metric template needs a metric name), the only placeholders are
`$level` and `$message`, and leading wildcards are refused (except `*:*`, which matches everything).

Records are cited as `elasticsearch/<template>/<service>:entry N` (or `point N` for metrics).

## Try it locally

```bash
make search-up ENGINE=elasticsearch
```

This starts one engine (Elasticsearch on 127.0.0.1:9220 or, with `ENGINE=opensearch`, OpenSearch on 127.0.0.1:9230)
in `tmpfs` with a 1280 MiB memory limit, seeds 1584 synthetic log lines from the incident story and writes the
connector settings to `var/telemetry/<engine>.env` (mode 0600). For Elasticsearch that file holds a read-only API key.
Starting one engine removes the other. Load the file's settings into the API environment, restart the API, and
investigate the window 2026-11-12 08:00–10:00 UTC for `checkout-api`. `make search-down` removes the container (it has
no volume).

On Elasticsearch, `logs-*-*` names collide with the built-in data-stream template, so the seed writes the data stream
`logs-opspilot-default` and the settings use `INDEX=logs-opspilot-*`.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `auth_error` | Wrong API key or password |
| `permission_denied` on search | The key cannot read the index pattern |
| The test warns that the credentials can write | Create a key with only `read` and `view_index_metadata` |
| No records | Check `SERVICE_FIELD` (must be a keyword field) and that `INDEX` matches the indices or data streams |
| `invalid index pattern …` | Upper case, a leading `-`/`_`, `..` or more than 5 patterns |
