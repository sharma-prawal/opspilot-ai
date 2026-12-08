# Custom adapters (v0.15)

A custom adapter adds a log, metric or trace store to OpsPilot without changing OpsPilot's source. There are two
kinds:

| | Entry-point plugin | Declarative JSON-over-HTTP adapter |
|---|---|---|
| What you write | A Python package | A YAML file |
| Fits | Any store with a read API: query languages, POST search APIs, pagination | An internal JSON API whose requests need only the service, the window and a limit |
| Enabled by | Installing the package and naming its entry point in `CONNECTOR_PLUGINS` | `JSON_ADAPTERS_FILE` |
| Example | [`plugins/opspilot-elasticsearch`](../../plugins/opspilot-elasticsearch) ([ELASTICSEARCH.md](ELASTICSEARCH.md)) | [`infra/adapters/example.yaml`](../../infra/adapters/example.yaml) |

Both run behind the same guard and are shown as **Custom · unverified** in the connector list, the incident form,
the query provenance and the RCA report. Evidence from a custom adapter is investigated like any other connected
telemetry. The report says which sources came through a custom adapter OpsPilot has not verified.

## Trust model

- **A plugin is trusted code.** It is ordinary Python imported into the API process. It can read that process's
  memory and environment and open any connection. OpsPilot's guard limits **what reaches the evidence**, not what
  the code can do. Install only packages you would trust with the API's credentials, from a source you control.
- **Nothing is loaded just because it is installed.** OpsPilot imports only the entry points named in
  `CONNECTOR_PLUGINS`. Installed but unlisted plugins are listed as *available* in `GET /api/v1/connectors` and in
  the UI, and are never imported.
- **A declarative adapter is data, not code.** It can only send GET requests to the paths it declares below its
  `base_url`, with four placeholders. It cannot run code.
- **Each adapter sees only its own settings.** A plugin is handed the variables whose names start with its kind
  in upper case (`ELASTICSEARCH_…` for `elasticsearch`), read from the repository `.env` and the process
  environment. A declarative adapter's `token_env`/`password_env` must use that prefix too. Custom adapter settings
  are never passed to the web process.
- **Built-in names are reserved.** A custom adapter cannot use a built-in connector's kind (`loki`, `datadog`, …) or
  a kind already taken by another adapter. At most 8 custom adapters are loaded.

## The guard

Every custom adapter is wrapped in `CustomConnector` (`opspilot_shared/connectors/plugins.py`). Whatever the adapter
does, the guard:

1. validates the window (timezone, order, the maximum length, not in the future) and the service slug, and checks
   that the template is one of the adapter's own, **before** the adapter is called;
2. stops a `test`, `services` or `fetch` call that runs longer than max(5 s, 3 × the request timeout);
3. turns an exception into a typed error in the provenance (`invalid_response`, `timeout`, …), so a broken adapter
   cannot break the snapshot or the investigation;
4. refuses a result that does not match the request: another query id, window, signal or service, a record whose
   source does not carry the query id, counts that do not match, a status that contradicts the records, or change
   events (custom adapters cannot report change history);
5. caps records at the configured line, series and span limits and marks the result truncated;
6. redacts credential-shaped text in log messages and attributes again, and scrubs every secret the adapter declared
   from statuses, errors, queries and records;
7. drops the adapter's deep link (it is not checked, so it is never shown as a trusted link).

A rejected result is recorded as a failed query with the reason. The rest of the snapshot is kept.

## Writing a plugin

A plugin package declares an entry point in the `opspilot.connectors` group that points at a `ConnectorPlugin`:

```toml
# pyproject.toml
[project.entry-points."opspilot.connectors"]
mystore = "opspilot_mystore:PLUGIN"
```

```python
from opspilot_shared.connectors.base import HttpConnector
from opspilot_shared.connectors.contract import ConnectorError, QueryTemplate
from opspilot_shared.connectors.plugins import ConnectorPlugin, PluginContext

TEMPLATES = (
    QueryTemplate(
        id="errors",
        connector="mystore",
        label="Errors",
        description="Error lines of the service",
        query="level:error",
        signal="log",
        source="plugin",
    ),
)


class MyStore(HttpConnector):
    KIND, SIGNAL, NAME = "mystore", "log", "My store"

    def allowed_paths(self) -> list[str]:
        return ["/api/search", "/api/health"]

    async def fetch(self, template, service, window): ...  # -> FetchResult(provenance, logs=[...])


def build(ctx: PluginContext) -> MyStore | None:
    url = ctx.setting("URL")  # MYSTORE_URL
    if not url:
        return None  # shown as "not configured" with env_hint
    token = ctx.secret("TOKEN")  # MYSTORE_TOKEN; registered so the guard scrubs it everywhere
    return MyStore(
        url=url,
        bearer_token=token,
        service_label="service",
        templates=list(ctx.templates),
        limits=ctx.limits,
        transport=ctx.transport,
    )


PLUGIN = ConnectorPlugin(
    kind="mystore", name="My store", signals=("log",), env_hint="MYSTORE_URL", build=build, templates=TEMPLATES
)
```

- `kind` matches `^[a-z][a-z0-9_]{1,30}$` and is the connector id, the citation prefix
  (`mystore/<template>/<service>:entry N`) and the settings prefix.
- `signals` are `log`, `metric` and/or `span`. Every template must use one of them and name this kind.
- `build` returns `None` when the settings are absent, raises `ConnectorError("not_configured", …)` for an invalid
  configuration, and otherwise returns a `TelemetryConnector`. Use `ctx.transport` so the conformance kit can record
  the requests, and `ctx.limits` for the configured limits.
- `check_template` (optional) validates templates an operator adds for this kind in `TELEMETRY_TEMPLATES_FILE`.
  Raise `ValueError` to refuse one. Without it, file templates for the kind are refused.
- The connector must meet the [provider contract](CONNECTORS.md#interface-contract-for-new-providers): approved
  templates only, typed errors, provenance, and `ReadOnlyHttp` (GET to allowlisted paths; POST only to the paths a
  store documents as read queries, listed in `allowed_post_paths()`).

## The conformance kit

`opspilot_shared.connectors.conformance` is a pytest suite that every custom adapter should pass before it is
enabled. You describe a fake backend; the kit drives the adapter through a recording transport and checks:

| Check | What it verifies |
|---|---|
| `info` | id, kind, signals and templates are consistent; no secret in the info |
| `read_only` | GET only, or POST only to declared read paths; one destination host; no secret in a URL |
| `redirects` | a 3xx answer becomes `redirect_refused` and its target is never requested |
| `window_and_service` | bad windows and injection-shaped services are refused before any request |
| `caps` | the line and series limits are applied and marked truncated; an oversized answer is an error |
| `provenance` | id `<kind>/<template>/<service>`, the requested window, query and endpoint, status consistent with records, record sources prefixed with the id |
| `typed_errors` | 401, 403, 404, 429, 500, 503, a timeout, a refused connection, non-JSON and unexpected JSON each become a typed error; nothing is raised |
| `redaction` | configured secrets never appear anywhere; credential-shaped text in records is redacted and counted |
| `cancellation` | a cancelled fetch stops promptly and sends nothing more |
| `request_values` | requests for two services differ only by the service value |

```python
import pytest
from opspilot_shared.connectors.conformance import ConformanceCase, ConformanceSuite


class TestMyStore(ConformanceSuite):
    @pytest.fixture
    def conformance_case(self) -> ConformanceCase:
        return ConformanceCase(build=build_for_tests, respond=fake_backend, secrets=["test-token"])
```

`build(transport, limits)` returns the adapter wired to the recording transport. `respond(request, scenario)` answers
like the real backend, returning `scenario.records` items (or `scenario.series` series for metric templates) inside
the scenario's window, with `scenario.echo` in each message. See `plugins/opspilot-elasticsearch/tests` and
`tests/unit/test_conformance_kit.py` (which also runs the kit against Loki and the declarative adapter, and shows
that a deliberately broken adapter fails it).

The kit tests the adapter against your description of the backend. It does not prove the adapter reads the real
store correctly: test that against the real store too.

## Declarative JSON-over-HTTP adapters

Set `JSON_ADAPTERS_FILE` to a YAML file (a relative path is resolved against the repository). It describes up to 8
adapters. The example `infra/adapters/example.yaml` describes the synthetic API that `make json-api-fixture` serves on
127.0.0.1:8143:

```yaml
adapters:
  - kind: orders_api                     # connector id; settings prefix ORDERS_API_
    name: Orders log API
    base_url: http://127.0.0.1:8143/api   # https, or http only for a loopback address
    auth: {type: bearer, token_env: ORDERS_API_TOKEN}   # none | bearer | basic (username, password_env) | header
    time_format: epoch_ms                # how ${start} and ${end} are written: rfc3339 | epoch_s | epoch_ms
    service_label: svc                   # shown in the UI
    test: {path: /health, version: $.version}
    services: {path: /services, params: {from: "${start}", to: "${end}"}, items: "$.services[*]"}
    templates:
      - id: errors_warnings
        label: Errors and warnings
        signal: log
        path: /logs/search
        params: {service: "${service}", from: "${start}", to: "${end}", level: "error,warn", limit: "${limit}"}
        items: $.results[*]
        fields: {time: $.ts, message: $.msg, level: $.level, service: $.svc, trace_id: $.trace_id}
      - id: error_ratio
        label: Share of error lines per minute
        signal: metric
        metric: log_error_ratio
        unit: ratio
        path: /metrics/error-ratio
        params: {service: "${service}", from: "${start}", to: "${end}"}
        items: $.points[*]
        fields: {time: $.t, value: $.v}
```

Rules, checked when the file loads (a broken adapter is reported under *custom problems* and skipped, never half
loaded):

- **GET only, fixed paths.** Paths are literal text below `base_url`. Only the declared paths are allowlisted;
  redirects are refused and responses are size-capped.
- **Four placeholders.** Parameter values may contain only `${service}`, `${start}`, `${end}` and `${limit}`. Every
  template's parameters must include `${service}`. `${limit}` is the line limit plus one, so truncation is detected.
- **Secrets from the environment.** `token_env` and `password_env` must start with the adapter's prefix
  (`ORDERS_API_`). The file never holds a credential.
- **JSONPath subset.** `items` may use `[*]` (`$.results[*]`). `fields` use `$.a.b` and `$.a[0]`. Logs need `time`
  and `message`; metrics need `time`, `value` and the template's `metric`. Optional log fields: `level`, `service`,
  `trace_id`, `span_id`.
- **Records are checked, not trusted.** A record outside the window, or of another service when `service` is
  mapped, is rejected and counted, never re-labelled.
- Templates are declared in the adapter file. Templates for a declarative kind in `TELEMETRY_TEMPLATES_FILE` are
  refused.

To try the example locally:

```bash
make json-api-fixture
```

```dotenv
JSON_ADAPTERS_FILE=infra/adapters/example.yaml
ORDERS_API_TOKEN=orders-api-fixture-readonly
```

Restart the API. **Orders log API** appears under the connected sources with the custom badge.

## Status and troubleshooting

`GET /api/v1/connectors` lists custom adapters after the built-in connectors, each with a `custom` object
(`source`, `entry_point` or `file`, `package`, `version`, `docs_url`, `verified: false`). It also returns
`custom_problems` and `available_plugins`.

| Message | Meaning |
|---|---|
| `plugin 'x' is listed in CONNECTOR_PLUGINS but not installed in this environment` | Install the package into the API's environment (`uv pip install …`) |
| `plugin 'x' could not be imported: …` | The package raised on import; OpsPilot keeps running without it |
| `does not point at an opspilot ConnectorPlugin` | The entry point names the wrong object |
| `kind 'loki' is already used by another connector` | Built-in and duplicate kinds are refused |
| `… does not accept templates from the templates file` | A file template names a custom kind that has no `check_template` |
| `inconsistent adapter result: …` | The guard refused a result; the query is recorded as failed with this reason |
| `no result within N s` | The adapter exceeded the guard's deadline |

## Not covered

- Plugins are not sandboxed (see the trust model).
- Custom adapters cannot provide change history (`event`) or be reached through the Grafana proxy.
- OpsPilot verifies only the example Elasticsearch/OpenSearch plugin against local containers and the declarative
  example against a local fixture. Every custom adapter, including those two, is shown as unverified.
