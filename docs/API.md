# Data Studio HTTP API

The Data Studio API is the same kernel the workspace, CLI, desktop app and tests use,
exposed over HTTP with FastAPI. Every endpoint is a thin wrapper: no business logic lives
in the API layer, so an analysis run over HTTP returns exactly the numbers the workspace
shows.

- **Base URL (local):** `http://127.0.0.1:8765`
- **API version:** `v1` (all routes under `/api/v1`)
- **App version:** see `data_studio/version.py` or `GET /health`
- **Interactive docs:** `/docs` (Swagger UI), `/redoc` (ReDoc), `/openapi.json` (schema)

## Start the server

```powershell
data-studio serve --project .\examples\demo --port 8765
# or without a project (the workspace asks you to create/open one):
data-studio serve --port 8765
```

`serve` accepts `--token SECRET` (or `DATA_STUDIO_API_TOKEN`). When a token is set every
`/api/*` route requires `Authorization: Bearer SECRET` or `X-API-Token: SECRET`.
`/health`, `/docs` and the workspace page stay open.

## Python client

`data_studio.api.client.DataStudioClient` wraps every endpoint with one method each and
uses only the standard library:

```python
from data_studio.api import DataStudioClient

client = DataStudioClient("http://127.0.0.1:8765")  # or DataStudioClient.from_env()
client.open_project(r"C:\work\demo")
print(client.health())
print(client.run_analysis("descriptive_stats"))
```

`DATA_STUDIO_URL` and `DATA_STUDIO_API_TOKEN` are read by `from_env()`. Errors raise
`APIError` with `.status`, `.detail` and the decoded `.payload`.

## Conventions

**One project at a time.** A server process owns at most one open project. Opening or
creating another closes the previous one. Most endpoints return `409` when no project is
open:

```json
{"detail": "No project is open. Create or open a project first."}
```

**Prepared vs raw data.** `use_pipeline` defaults to `true`: analyses, queries and
profiles run on the prepared pipeline output so numbers match the cleaned preview. Pass
`use_pipeline: false` to work on the raw stored dataset.

**Dataset selection.** `dataset` is optional; when omitted the project's active dataset
is used. Dataset ids come from `GET /api/v1/datasets`.

**Errors.** Failures use conventional status codes with a `detail` string:

| Status | Meaning |
|---|---|
| `400` | Invalid parameters, step/analysis failure, bad expression or SQL |
| `401` | Missing/invalid API token (when one is configured) |
| `404` | Unknown dataset, saved analysis, dashboard, experiment or file |
| `409` | No project open, or a name already exists |
| `422` | Request body did not match the expected JSON shape |

## Endpoint reference

### System

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Liveness, app version and API version. No project needed. |
| `GET` | `/api/v1/meta` | Capabilities, versions, operation/analysis counts. |
| `GET` | `/api/v1/plugins` | Loaded plugins, errors and registered counts. |

### Project lifecycle

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/project` | Current project (`open`, `root`, manifest) or `{"open": false}`. |
| `POST` | `/api/v1/project/open` | Open a project: `{"path": "...", "verify": false}`. |
| `POST` | `/api/v1/project/create` | Create one: `{"path": "...", "name": "Demo"}`. |
| `POST` | `/api/v1/project/close` | Close the current project. |

A project is a folder (`project.json`, Parquet datasets, JSON definitions). See
[`PROJECT_FORMAT.md`](PROJECT_FORMAT.md).

### Datasets

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/datasets` | List datasets with rows, schema and source summary. |
| `POST` | `/api/v1/datasets` | Upload a file body and import it. |
| `GET` | `/api/v1/datasets/describe-source` | Inspect a local file before import (`?path=`). |
| `POST` | `/api/v1/datasets/describe-upload` | Inspect an uploaded file body before import (`?filename=`); lists Excel tabs for a picker. |
| `DELETE` | `/api/v1/datasets/{dataset_id}` | Remove a dataset. |
| `GET` | `/api/v1/datasets/{dataset_id}/schema` | Typed `TableSchema`. |
| `GET` | `/api/v1/datasets/{dataset_id}/preview` | First `limit` rows (`0-5000`). |
| `GET` | `/api/v1/datasets/{dataset_id}/profile` | Column profile: types, roles, missing, ranges, duplicates. |
| `GET` / `PUT` | `/api/v1/datasets/{dataset_id}/format` | Conditional-formatting rules. |

**Upload** takes the raw file as the request body and metadata as query parameters:

```powershell
curl -X POST "http://127.0.0.1:8765/api/v1/datasets?filename=sales.csv&dataset_id=sales" `
  -H "Content-Type: application/octet-stream" --data-binary "@sales.csv"
```

| Query parameter | Default | Meaning |
|---|---|---|
| `filename` | required | Original file name including suffix. |
| `dataset_id` | derived | Stored dataset id. |
| `format` | inferred | Force `csv`, `excel`, `json`, `parquet`, `duckdb`. |
| `replace` | `false` | Overwrite an existing dataset id. |
| `sheet` | first sheet | Excel worksheet name or index. |
| `all_sheets` | `false` | Import every Excel tab as `<file>__<sheet>`. |
| `header_row` | `0` | Excel row holding column names (0-based). |
| `skip_rows` | `0` | Junk/title rows above the header. |

**Profile** (`GET /api/v1/datasets/{dataset_id}/profile?use_pipeline=true`) is a one-call
data-quality summary:

```json
{
  "dataset": "sales",
  "use_pipeline": true,
  "schema": {"columns": [{"name": "amount", "dtype": "float", "role": "measure"}], "primary_key": []},
  "columns": [
    {"column": "amount", "type": "float", "role": "measure", "count": 4, "missing": 1,
     "missing_pct": 25.0, "distinct": 3, "min": 3.5, "max": 10.5}
  ],
  "totals": {"rows": 4, "columns": 2, "missing": 1, "missing_pct": 12.5,
             "duplicate_rows": 0, "constant_columns": 0},
  "diagnostics": [{"code": "high_missing", "message": "'amount' is 25.0% missing.", "severity": "warning", "details": {}}],
  "narrative": "Profiled 2 column(s) across 4 row(s). ..."
}
```

### Pipeline, run and export

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/operations` | Step catalog: names, categories, typed parameters. |
| `GET` / `PUT` | `/api/v1/pipeline` | Read or replace the ordered pipeline document. |
| `POST` | `/api/v1/pipeline/steps` | Append a step: `{"operation": "trim_text", "params": {...}}`. |
| `DELETE` | `/api/v1/pipeline/steps/{step_id}` | Remove a step. |
| `POST` | `/api/v1/pipeline/undo` | Remove the last step. |
| `POST` | `/api/v1/run` | Run the pipeline (`?dataset=&use_cache=true&count_rows=true`). |
| `POST` | `/api/v1/run/preview` | Run and return the first rows plus the run summary. |
| `POST` | `/api/v1/export` | Run and write CSV/Parquet/JSON/Excel (`destination`, `format`, `workbook`). |
| `POST` | `/api/v1/script` | Generate a reproducible Python or R script for the pipeline. |
| `POST` | `/api/v1/formula/check` | Type-check a derive expression; returns SQL, type and sample. |
| `POST` | `/api/v1/pivot` | Conditional-aggregate pivot (rows, pivot column, values). |

The step catalog currently holds 47 operations across `aggregate`, `clean`, `code`,
`datetime`, `join`, `reshape`, `sample`, `text`, `transform` and `window`. Fetch the live
list (with parameter kinds, defaults and choices) from `/api/v1/operations` or
`data-studio steps`.

### Ad-hoc SQL

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/query/sql` | Run one read-only `SELECT`/`WITH` statement over the prepared data. |

The prepared table is available as `_src`:

```json
{
  "sql": "SELECT region, sum(amount) AS total FROM _src GROUP BY region ORDER BY total DESC",
  "dataset": null,
  "use_pipeline": true,
  "limit": 1000
}
```

Response:

```json
{
  "dataset": "sales",
  "use_pipeline": true,
  "sql": "SELECT region, sum(amount) AS total ...",
  "columns": ["region", "total"],
  "rows": [["North", 14.0], ["South", 7.0]],
  "row_count": 2,
  "limit": 1000,
  "truncated": false,
  "elapsed_ms": 3.21
}
```

Only a single statement is accepted, it must start with `SELECT` or `WITH`, and it runs
inside a transaction that is always rolled back. The engine re-parses the statement with
DuckDB and allows exactly one `SELECT`, so multi-statement strings, DDL/DML, `SET` and
transaction control cannot run or end the transaction early. File-reading and remote
table functions (`read_*`, `*_scan`, `glob`, `query`, ...) and URL schemes are rejected
before execution. `limit` is `1-10000`.

This endpoint is a convenience for local or trusted deployments, not a sandbox for
hostile SQL: run the server on localhost, or set an API token when exposing it.

### Analyses

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/analyses` | Catalog with titles, categories and typed parameters. |
| `POST` | `/api/v1/analyses/run` | Run one analysis and return its `AnalysisResult`. |
| `POST` | `/api/v1/analyses/batch` | Run many; one failure does not abort the rest. |
| `POST` | `/api/v1/analyses/jobs` | Queue one analysis in the background (202 + `job_id`); same body as `/run`. |
| `GET` | `/api/v1/analyses/jobs` | List queued/recent jobs, newest first (summaries without results). |
| `GET` | `/api/v1/analyses/jobs/{job_id}` | One job: `queued`/`running`/`done`/`error`/`cancelled`, plus its result when done. |
| `DELETE` | `/api/v1/analyses/jobs/{job_id}` | Cancel a queued job; a running job finishes but its result is discarded. |
| `POST` | `/api/v1/analyses/report` | Render one or more results into a self-contained HTML report. |
| `POST` | `/api/v1/charts/render` | Render chart specs to SVG. |

Run request:

```json
{
  "analysis": "linear_regression",
  "params": {"response": "amount", "predictors": ["units", "region"]},
  "dataset": null,
  "use_pipeline": true
}
```

**Background jobs** run the same request on a worker pool (2 threads by
default, `DATA_STUDIO_ANALYSIS_WORKERS` to change): submission validates the
analysis, parameters and dataset immediately (400/404), then returns
`202 {"job_id": ...}`. Poll the job until `done` (result attached), `error`
(message attached) or `cancelled`. Jobs are in-memory only and capture the
project/dataset at submission time; each worker opens its own project
connection, so results match `/run` exactly.

Every analysis returns the same typed envelope:

```json
{
  "schema_version": "1",
  "result_id": "res_…",
  "kind": "linear_regression",
  "title": "Linear regression",
  "params": {"response": "amount"},
  "tables": [{"title": "Coefficients", "columns": ["term", "estimate"], "rows": [["const", 1.2]], "note": null}],
  "metrics": {"r_squared": 0.81, "n": 120},
  "diagnostics": [{"code": "perfect_separation", "message": "…", "severity": "info", "details": {}}],
  "narrative": "The model explains 81% of the variance in 'amount'.",
  "charts": [],
  "provenance": {"dataset": "sales", "dataset_fingerprint": "sha256:…", "step_ids": [], "engine": "duckdb", "parameters_hash": "…"}
}
```

The 20 built-in analyses:

| Analysis | Required parameters | Optional parameters |
|---|---|---|
| `descriptive_stats` | - | `columns` |
| `value_counts` | `column` | `limit` (10), `drop_missing` (false) |
| `crosstab` | `row`, `column` | `normalize` (none), `max_columns` (20), `max_rows` (100) |
| `correlation` | - | `columns`, `method` (pearson/spearman) |
| `quality_profile` | - | `columns`, `missing_threshold` (5.0), `check_duplicates` (true) |
| `t_test` | `column` | `test`, `other`, `group`, `mu`, `equal_var`, `alternative`, `confidence` |
| `anova` | `value`, `group` | `posthoc` (true), `confidence` |
| `chi_square` | `row`, `column` | `correction` |
| `proportion_test` | `column` | `test`, `group`, `success_value`, `p0`, `alternative`, `confidence` |
| `pairwise_tests` | `value`, `group` | `equal_var`, `correction`, `alpha`, `alternative`, `confidence` |
| `linear_regression` | `response`, `predictors` | `intercept`, `confidence` |
| `logistic_regression` | `response`, `predictors` | `intercept`, `max_iterations`, `confidence` |
| `time_series_summary` | `time`, `value` | - |
| `acf_pacf` | `time`, `value` | `max_lag` |
| `seasonal_decompose` | `time`, `value` | `period`, `model` (additive/multiplicative) |
| `trend_test` | `time`, `value` | `alpha` |
| `arima_forecast` | `time`, `value` | `p`, `d`, `q`, `horizon`, `backtest`, `trend`, `confidence` |
| `kaplan_meier` | `duration`, `event` | `group`, `confidence` (0.95) |
| `survey_estimates` | `value`, `weights` | `strata`, `confidence` (0.95) |
| `linear_mixed_model` | `response`, `predictors`, `group` | `confidence` (0.95) |

Batch request and response:

```json
{"analyses": [{"analysis": "descriptive_stats"}, {"analysis": "quality_profile"}]}
```

```json
{
  "results": [
    {"analysis": "descriptive_stats", "status": "ok", "result": {"…": "…"}},
    {"analysis": "quality_profile", "status": "error", "error": "Column 'nope' does not exist."}
  ],
  "succeeded": 1,
  "failed": 1
}
```

### Saved analyses and schedules

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/saved-analyses` | List with status, due flag and next refresh. |
| `POST` | `/api/v1/saved-analyses` | Save an analysis with schedule and optional report. |
| `GET` | `/api/v1/saved-analyses/{saved_id}` | Definition plus last typed result. |
| `DELETE` | `/api/v1/saved-analyses/{saved_id}` | Delete the document. |
| `POST` | `/api/v1/saved-analyses/{saved_id}/refresh` | Refresh one. |
| `POST` | `/api/v1/saved-analyses/refresh` | Refresh `due` entries, or all with `{"due": false}`. |
| `GET` | `/api/v1/saved-analyses/{saved_id}/report` | Download the stored HTML artifact. |

Schedules: `manual`, `on_open`, `hourly`, `daily`. A saved document stores an input
fingerprint (dataset checksum + pipeline + app version); a changed input marks the result
*stale* until refreshed.

### Charts

`POST /api/v1/charts/render` accepts one `chart` or a `charts` list:

```json
{
  "theme": "light",
  "chart": {
    "chart_type": "column",
    "title": "Revenue by region",
    "encoding": {"x": "region", "y": "amount"},
    "data": [{"region": "North", "amount": 14.0}, {"region": "South", "amount": 7.0}]
  }
}
```

Chart types: `line`, `bar`, `column`, `area`, `scatter`, `histogram`, `box`, `heatmap`,
`pie`, `donut`, `waterfall`, `custom`. Specs carry their own data; rendering is local SVG
with no charting library or network access.

### Semantic model

| Method | Path | Purpose |
|---|---|---|
| `GET` / `PUT` / `DELETE` | `/api/v1/model` | Read, replace or remove `models/semantic.json`. |
| `POST` | `/api/v1/model/derive` | Derive a starter model from recorded schemas. |
| `POST` | `/api/v1/model/date-table` | Generate a calendar dataset (`start`, `end`, `dataset`, `rederive`). |
| `POST` | `/api/v1/model/query` | Run a typed dimension/measure query. |
| `GET` | `/api/v1/model/dimensions/{dimension}/values` | Slicer values with `limit` and `search`. |

Measures use a safe DSL, not SQL: `sum(amount)`, `sum(amount) / count()`,
`sum(units) where region = 'North'`, `yoy_pct(sum(amount))`, `running_total(sum(amount))`,
and Tableau-style level-of-detail aggregates: `lod_fixed(region, sum(amount))` (the fixed
dimensions must be among the query dimensions; the aggregate is computed per
fixed-dimension combination over the filtered rows and broadcast to each row),
`lod_exclude(month, sum(amount))` (computed at the view grain minus the listed
dimensions), and `lod_include(month, avg(amount))` (computed at the view grain plus
the listed dimensions, then folded back to the view grain with the matching aggregate;
use `sum`, `avg`, `count`, `min` or `max`).
Query request:

```json
{
  "dimensions": ["region"],
  "measures": ["total_amount"],
  "filters": [{"field": "region", "operator": "in", "value": ["North"]}],
  "order_by": [{"field": "total_amount", "direction": "desc"}],
  "limit": 100
}
```

### Dashboards

| Method | Path | Purpose |
|---|---|---|
| `GET` / `POST` | `/api/v1/dashboards` | List or create dashboards. |
| `GET` / `PUT` / `DELETE` | `/api/v1/dashboards/{dashboard_id}` | Read, replace or delete one. |
| `POST` | `/api/v1/dashboards/refresh` | Refresh one (`id`), `due` entries or all. |
| `POST` | `/api/v1/dashboards/{dashboard_id}/bookmarks` | Save a named slicer selection set. |
| `DELETE` | `/api/v1/dashboards/{dashboard_id}/bookmarks/{bookmark_id}` | Delete a bookmark. |
| `POST` | `/api/v1/dashboards/{dashboard_id}/render` | Render tiles with slicers, filters, drill state and parameters. |
| `GET` | `/api/v1/dashboards/{dashboard_id}/report` | Download the rendered dashboard as HTML. |
| `POST` | `/api/v1/dashboards/{dashboard_id}/report` | Write the HTML report under the project. |

Render request:

```json
{
  "selections": {"region": ["North"]},
  "filters": [{"field": "region", "operator": "=", "value": "North"}],
  "drill": {"calendar": {"year": 2026}},
  "parameters": {"min_total": 100},
  "theme": "light",
  "use_pipeline": true
}
```

Dashboards reference model dimensions and measures by name; they never store SQL or
pre-computed numbers. Tiles are `kpi`, `chart`, `table` or `text` and support `order_by`,
`limit`, conditional formatting, drill-down hierarchies and what-if parameters.

### Experiments (ML)

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/experiments` | Runs, ranked leaderboard and metric metadata. |
| `POST` | `/api/v1/experiments` | Train, score, explain and save one spec. |
| `GET` / `DELETE` | `/api/v1/experiments/{experiment_id}` | Show (with last monitor report) or delete. |
| `GET` | `/api/v1/experiments/{experiment_id}/card` | Markdown model card. |
| `POST` | `/api/v1/experiments/{experiment_id}/monitor` | PSI drift report against the saved profile. |

```json
{
  "spec": {
    "name": "amount model",
    "task": "regression",
    "target": "amount",
    "features": ["units", "region"],
    "test_fraction": 0.2,
    "seed": 42,
    "metric": "rmse"
  },
  "repeats": 1
}
```

Tasks are `regression` and `classification`; metrics include `rmse`, `mae`, `r2`,
`accuracy`, `f1_macro`, `roc_auc` and `log_loss`. Use `cv_folds` instead of
`test_fraction` for k-fold evaluation.

### Publish and share

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/publish` | Write a checksummed project bundle to an absolute path. |
| `POST` | `/api/v1/publish/verify` | Verify a bundle's metadata and SHA-256 checksums. |
| `POST` | `/api/v1/publish/import` | Extract a verified bundle into a new project folder. |

```json
{"destination": "C:\\shared\\demo-bundle.zip", "include_datasets": true, "include_reports": true, "overwrite": false}
```

Bundles are data only; importing never executes code and archive paths cannot escape the
destination.

## Worked example

Upload a CSV, clean it, profile it, then run a regression - all over HTTP:

```powershell
# 1. create a project
curl -X POST http://127.0.0.1:8765/api/v1/project/create `
  -H "Content-Type: application/json" -d '{"path":"C:\\work\\demo","name":"Demo"}'

# 2. import a dataset
curl -X POST "http://127.0.0.1:8765/api/v1/datasets?filename=sales.csv&dataset_id=sales" `
  -H "Content-Type: application/octet-stream" --data-binary "@sales.csv"

# 3. clean it
curl -X POST http://127.0.0.1:8765/api/v1/pipeline/steps `
  -H "Content-Type: application/json" `
  -d '{"operation":"drop_missing","params":{"columns":["amount"]}}'

# 4. one-call profile
curl "http://127.0.0.1:8765/api/v1/datasets/sales/profile"

# 5. ad-hoc SQL
curl -X POST http://127.0.0.1:8765/api/v1/query/sql `
  -H "Content-Type: application/json" `
  -d '{"sql":"SELECT region, avg(amount) AS avg_amount FROM _src GROUP BY region"}'

# 6. regression
curl -X POST http://127.0.0.1:8765/api/v1/analyses/run `
  -H "Content-Type: application/json" `
  -d '{"analysis":"linear_regression","params":{"response":"amount","predictors":["units"]}}'
```

The same flow in Python:

```python
from pathlib import Path

from data_studio.api import DataStudioClient

client = DataStudioClient()
client.create_project(r"C:\work\demo", name="Demo")
client.upload_dataset("sales.csv", Path("sales.csv").read_bytes(), dataset_id="sales")
client.add_step("drop_missing", {"columns": ["amount"]})
profile = client.dataset_profile("sales")
print(profile["totals"])
print(client.run_sql("SELECT region, avg(amount) FROM _src GROUP BY region"))
print(client.run_analysis("linear_regression", {"response": "amount", "predictors": ["units"]}))
```

## Versioning

`API_VERSION` (`v1`) is the URL contract; `PROJECT_FORMAT_VERSION` (`1.0`) covers the
on-disk project format; `RESULT_SCHEMA_VERSION` and `CHART_SCHEMA_VERSION` cover typed
result and chart documents. Additive fields are allowed within a version; breaking changes
bump the version.
