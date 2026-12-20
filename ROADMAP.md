# Data Studio roadmap (friendly desktop app)

The goal is one local-first app that anyone can open without training: **import → clean → analyze → chart → share**. The legacy all-features prototype lives in `legacy/` and is kept runnable but frozen.

## Release tracking

| Release | Status | What it adds |
|---------|--------|--------------|
| 0.1 (current) | Done | Simple UI: Home, My table, Clean, Charts, Save & share |
| 0.2 | Done | **Analyze** screen — all 17 built-in analyses with friendly names and parameter forms |
| 0.3 | Done | **Statistics** — t-test, ANOVA, chi-square, proportion test, linear & logistic regression, time-series (summary, trend, decomposition, ARIMA) — all exposed on the Analyze screen |
| 0.4 | Done | **Process** — real data processing steps: filter, cast, rename, derive, pivot, unpivot, group & aggregate, dates, window functions, rolling operations, sampling |
| 0.5 | Done | **Reports** — Save analysis results as standalone HTML reports from the Analyze screen |
| 0.6 | Done | **Workspace dashboards** — calendar & time intelligence (running total, YoY), drill-down + cross-filter, what-if parameters, scheduled dashboard refresh |
| 0.7 | Done | **Phase 4** — formula bar (typed DSL, fill down, find/replace, TSV copy), Pivot view (rows/values/columns with per-value aggregations), conditional formatting (data bars, heatmap, highlight) persisted per dataset, desktop validation lists, Python/R code steps, and reproducible script export (Python or R) |
| 0.8 | Done | **Phase 5 (first slices)** — ML experiment contract with holdout/k-fold evaluation, leaderboard, permutation importance, ROC AUC/log loss, confusion matrices, Markdown model cards, PSI drift monitoring, plugin API across steps, analyses, sources, targets and charts, optional API tokens, portable project bundles, an accessibility pass, and a 10M-row performance baseline |
| 0.9 | Done | **Workbook + analysis robustness** — Excel workbooks import every tab (desktop Tab picker, CLI `--all-sheets`/`sheets`, API `sheet`/`all_sheets`, project `add_excel_workbook`, workbook export); Analyze options are visible with role-aware column defaults, failures render inline, **Run quick profile** + `POST /analyses/batch` run several analyses without one bad option aborting the rest, and chi-square/ANOVA/pairwise/trend/ARIMA refuse or subsample instead of hanging on high-cardinality or very long data. See [`docs/AUDIT_2026-12-12.md`](docs/AUDIT_2026-12-12.md) |
| 0.11 | Done | **Parity + robustness pack** — desktop analyses/steps/quick-profile run off the UI thread with status feedback; CLI gains `pivot`/`chart`/`formats` mirroring the API; imported Excel datasets record their source sheet and the workspace Import box offers a tab picker (`POST /datasets/describe-upload`), with legacy `.xls` support via `xlrd` in the `excel` extra; **Kaplan-Meier survival analysis** (18th built-in) with Greenwood confidence bands, median/restricted-mean summaries and a grouped log-rank test; **survey-weighted estimates** (19th built-in) with Taylor-linearized stratified standard errors; **linear mixed model** (20th built-in, random-intercept REML); API background analysis jobs with poll/cancel; cancellable desktop background work |
| 0.10 | Done | **UI revamp + Power pack** — desktop 7 pages → 5 (Start/Data/Prepare/Insights/Share) with context header, master–detail catalogues and results tabs; web 9 views → 6 with sub-tabs; Excel/Power BI/Tableau essentials: header-row/skip-rows import, append-files combine, bins, XLOOKUP-style lookup, conditional column, index column, promote-header, grouped fill down/up, flag duplicates, TEXTBEFORE/AFTER, pad, replace-values, split-to-rows, date difference, percent-rank/NTILE windows, per-column sort directions, and DAX-lite measures (`divide`, `pct_of_total`, `prev`, `ytd/qtd/mtd`). See [`docs/POWER_FEATURES.md`](docs/POWER_FEATURES.md) and [`docs/REVAMP_ROADMAP.md`](docs/REVAMP_ROADMAP.md) |

## Phase 0.2 — Analyze (done)

**Problem:** The app can tidy and chart data, but it can't yet *answer questions* about it ("are these two machines different?", "what's missing?", "is temperature correlated with output?").

**What was built:**
- New **Analyze** screen next to Clean.
- Chooser lists all 17 built-in kernel analyses with friendly, plain-English names ("Summarize my data", "How often do values happen?", "Are two groups different?").
- Selecting an analysis builds only the parameter widgets it needs (combo boxes for columns/enums, spin boxes for numbers, checkboxes for booleans) with sensible defaults from the loaded DataFrame.
- **Run analysis** validates against the built-in registry, executes against the table currently loaded on My table, and renders: one plain-English result sentence, headline metrics, warnings/info as plain text, and the first rows of the result table.

**Analyses exposed:**
- Summary: Descriptive statistics, Value counts, Crosstab, Correlation matrix, Data-quality profile
- Inferential: t-test, One-way ANOVA, Chi-square, Proportion test, Linear regression, Logistic regression, Pairwise comparisons
- Time-series: Time-series summary, Mann-Kendall trend, Autocorrelation (ACF/PACF), Seasonal decomposition, ARIMA forecast

**What's still needed for a polished 0.2/0.3:**
- ~~Result tables should render as a scrollable table widget instead of a text preview.~~ — done: result tables now render as scrollable `QTableWidget`s with title, up to 200 rows, row count and note.
- ~~Chart output from analyses (some analyses emit ChartSpec) is not yet rendered.~~ — done: analyses that emit `ChartSpec` are drawn on the Analyze screen as SVG images.

## Phase 0.3 — Statistics (done via Analyze)

- Two-sample t-test, ANOVA, chi-square, proportion test
- Linear & logistic regression with coefficients + R²
- Time-series summary, Mann-Kendall trend, ACF/PACF, seasonal decomposition, ARIMA forecast
- All exposed on the Analyze screen with parameter forms.

Note: These are already wired into the Analyze screen. Future releases can add polish (effect-size emphasis, grouped result tables, chart rendering).

## Phase 0.4 — Process (done)

**Problem:** The Clean screen was good for one-click fixes, but users need real data processing steps: cast types, rename, select/drop columns, filter rows, derive a calculated column, split/join text, parse/extract dates, pivot/unpivot, group & aggregate, sample, limit.

**What was built:**
- New **Process** screen next to Clean.
- Lists all 29 built-in kernel steps with friendly labels ("Filter rows", "Add calculated column", "Pivot wider", "Keep first N rows", etc.) grouped by category (clean, text, math, datetime, reshape, aggregate, window, sample).
- Selecting a step builds only the parameter widgets it needs with sensible defaults from the loaded DataFrame.
- Premium parameters are supported: `aggregations` parses shorthand like `output:sum, temperature:mean` into kernel objects; `mapping` parses `old=new, old2=new2` for rename.
- Steps execute through the existing kernel `DEFAULT_REGISTRY` (DuckDB engine) so the same numbers are produced everywhere.
- Changes go through the undo stack (`apply_change`), so Ctrl+Z / 'Undo last change' works.

**Steps exposed:**
- Clean: drop_missing, fill_missing, flag_outliers, deduplicate
- Text: trim_text, replace_text, split_text, extract_text, normalize_text, concat_columns
- Transform: cast, derive, select, drop, rename, sort, distinct
- Date/Time: date_parse, date_extract, date_trunc, date_shift
- Reshape: pivot, unpivot
- Aggregate: group_aggregate, value_counts
- Window: window (lag, lead, row_number, rank, dense_rank, cumsum, rolling)
- Sample: sample, limit

- Join: join, union, intersect, except (the second table is another open tab in the desktop app).
- Insights → Dashboards: open a project folder, pick one of its dashboards, change slicers and what-if parameters, apply a saved bookmark, refresh, read every KPI/table/chart tile, and save the view as an HTML report.

## Phase 0.5 — Reports (done)

**Problem:** Analysis results were visible on the screen but could not be shared without copy-pasting the narrative.

**What was built:**
- "Save report as HTML..." button on the Analyze screen.
- Enabled after running an analysis; captures the last `AnalysisResult`.
- Uses the existing kernel report renderer (`data_studio.reporting.write_html_report`) to emit a self-contained HTML document with the result narrative, metrics, diagnostics, tables and provenance.
- File is saved with a suggested name based on the analysis kind and the user chooses the destination.

## Phase 0.6 — Workspace dashboards (done)

**Problem:** Dashboards could KPI/chart/table with slicers and saved views, but every time-intelligence question ("how are we tracking YoY?") needed manual exports, parameters were re-hardcoded per tile, and nobody could tell whether a dashboard was stale.

**What was built:**
- `data-studio date-table` (or the Dashboards → Model panel) generates a one-row-per-day **calendar dataset**; deriving the model afterwards yields grain-tagged date dimensions (`year`/`quarter`/`month`/`week`/`day`) and a `Calendar` hierarchy (year → quarter → month → day). Grain can also be edited per dimension in the model panel.
- Measures can wrap one aggregate with **time intelligence**: `running_total(sum(amount))`, `yoy(sum(amount))`, `yoy_pct(sum(amount))`, ordered by the grain-marked dimension the query groups by.
- Dashboards are interactive: chart marks and table rows **cross-filter** every tile (chips show what's active), hierarchy tiles **drill** year → quarter → month → day with breadcrumbs, and each tile has a **SQL** button showing dimensions, measures, elapsed time and compiled SQL.
- **What-if parameters** (number/text/choice/bool) are declared on the dashboard and referenced as `@name` in tile filters and row caps; viewers change them in the parameter bar and tiles re-query live. The builder has a parameter repeater and per-tile filter rows.
- Dashboards now carry a **schedule** (`manual`/`on_open`/`hourly`/`daily`) and an input fingerprint; `data-studio refresh --due`, the workspace timer and project open refresh due dashboards alongside saved analyses, with fresh/stale badges and an optional HTML artifact under `reports/`.

## Phase 0.7 — Phase 4: Excel-like editing and scripting (done)

**Problem:** the workspace could clean (pipeline) and chart (dashboards), but a working analyst still had to round-trip through Excel for ad-hoc derived columns, quick pivot cross-tabs, colour-coded cells and throwaway scripts — nothing a routine workbook replacement would accept.

**What was built:**
- **Formula bar** in Prepare — typed DSL expressions with live checks (`round(amount * 1.2, 2)`), target picker (replace a column or create one), apply-and-rerun, plus fill down, find &amp; replace, rename, cast, drop and copy-as-TSV quick actions.
- **Pivot view** — rows, an optional single pivot column and any number of value aggregations (sum, average, count, distinct count, min, max, median, stddev), server-side as one DuckDB conditional-aggregate query; copy as TSV or promote a single-value pivot to the pipeline.
- **Conditional formatting** per dataset, stored in the project (`formats/<dataset>.json`): data bars, heatmap and highlight (six operators, four colours); every grid freezes the header and first column. The desktop app gained **validation lists** (dropdown-only editing with rejected out-of-list values).
- **Python / R code step** — trusted local script executes on the table mid-pipeline with declared input/output Parquet paths, timeout kill and captured stderr/stdout on failure.
- **Script export** — `data-studio script .\project --format python|r [--output PATH]` writes a standalone reproducible pipeline (SQL steps verbatim with project-relative paths; code steps inlined).

## Phase 0.8 - Phase 5: ML, scale and extension (first slices done)

**Problem:** every phase so far ended at "a person can do this by hand". Phase 5 asks the next questions: can a model be trained, ranked, explained and watched without leaving the project? Can a third party add a step without forking the app? Does any of it hold at ten million rows?

**What was built:**
- **Experiment contract** (`ExperimentSpec`, JSON-only): task, target, features, deterministic split, metric and trainer hyper-parameters, validated before data is touched.
- **Built-in trainers** (numpy-only): ridge linear regression and softmax logistic regression; numeric features mean-imputed and standardised, categories one-hot with an `__other__` bucket; `MODEL_REGISTRY` accepts plugin trainers per task.
- **Leaderboard registry**: every run saved as `experiments/<id>.json` with metrics, coefficients, permutation importance and a reference profile; ranked per task/metric with the right sort direction.
- **Explainability and reporting**: permutation importance over encoded feature blocks, ROC AUC/log loss, labelled confusion matrices, and Markdown model cards (`experiment-card`).
- **Monitoring**: PSI drift report (stable/watch/drift) against the saved profile, persisted beside the experiment.
- **Plugin API**: `data_studio.steps` / `data_studio.analyses` / `data_studio.sources` / `data_studio.targets` / `data_studio.charts` entry points, with broken plugins recorded instead of raised. New source formats, export targets and custom chart marks register into the same dispatch the built-ins use.
- **API authentication**: optional bearer token (`serve --token` / `DATA_STUDIO_API_TOKEN`) over `/api/*`.
- **Shareable bundles**: `publish` / `bundle-verify` / `bundle-import` with per-file SHA-256 metadata and path-safe extraction.
- **Accessibility pass**: skip link, labelled controls and dialogs, decorative icons hidden, live regions, focus-visible outlines and a static audit test.
- **Performance baseline**: 10M-row DuckDB aggregation in ~0.2s against a 30s budget.

## Next (0.10, from the 2026-12-12 audit)

- Desktop analyses/steps now run off the UI thread with a status-bar progress message and a **Cancel** button: single operations finish but discard their result, and a quick profile stops between analyses with a partial report. Very large frames open in a **preview-capped grid** (first 50,000 visible rows displayed, disclosed in the stats line) and delimited text files open **streamed**: the CSV stays a lazy DuckDB scan, analyses run over every row, and the grid only materialises rows when you edit, apply a step, chart or save to Excel (saving CSV/Parquet exports the full scan directly).
- Sheet picker before import: desktop tab picker plus a workspace worksheet dropdown populated by `POST /api/v1/datasets/describe-upload`, and every imported dataset records its source sheet (`source_sheet` in the manifest, CLI `datasets` output and API dataset payloads).
- CLI `analyze-many` mirroring `POST /api/v1/analyses/batch` (done); `xlrd` is in the `excel` extra alongside `openpyxl`, so legacy `.xls` files import and list tabs.
- Single version scheme, locked dependencies, CI running mypy, and the desktop build: `scripts\desktop.spec` (PyInstaller one-folder) plus `scripts\package_desktop.ps1` (portable ZIP) and `scripts\package_msi.ps1` (WiX MSI, signed with a self-signed development certificate by default or a real PFX; install → launch → uninstall verified). A publicly trusted code-signing certificate is still needed before distributing the MSI (see [`docs/AUDIT_2026-12-12.md`](docs/AUDIT_2026-12-12.md)).
