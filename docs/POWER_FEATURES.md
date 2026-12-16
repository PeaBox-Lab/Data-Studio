# Power features: Excel / Power BI / Tableau essentials in Data Studio

What the three reference tools teach about **data processing** (shaping data
before analysis), and where each capability lives here. Kernel first: every
item is a declarative, recorded step or a typed measure — the same numbers in
the desktop app, web workspace, CLI and API. Registry now holds **49 steps**
(all 49 in the desktop app; join/union/intersect/except use another open tab as
the second table) and **20 analyses**.

## Excel / Power Query

| Excel / Power Query capability | Data Studio equivalent |
|---|---|
| Promote headers, skip junk/title rows on import | `add_dataset(..., header_row, skip_rows)`; CLI `--header-row/--skip-rows`; API `?header_row=&skip_rows=`; also `promote_header` step to use a data row as headers later |
| Combine files / folder (monthly drops) | `Project.add_appended_dataset([...])` — union by column name + `_source_file` column; CLI `add-dataset f1 f2 --append`; desktop: multi-select files in Open |
| Append queries (stack tables) | `union` step (project datasets) / append-files |
| Merge queries, XLOOKUP / VLOOKUP / INDEX+MATCH | `join` step (project datasets, cardinality-checked); `lookup_column` step for first-match lookups within one table |
| Unpivot columns (wide → long) | `unpivot` step |
| Pivot (long → wide) | `pivot` step (single value) and `pivot_multi` step (several values/aggregations — the web Pivot view as a pipeline step) |
| Fill down / fill up (merged/group headers) | `fill_down` / `fill_up` steps and `fill_missing` with `ffill`/`bfill`, now with optional `partition_by` so filling restarts per group |
| Remove duplicates | `deduplicate` (keep first/last, optional order) |
| Remove errors / blanks, replace values | `drop_missing`, `cast` with `try_cast` (errors → nulls), `replace_values` exact-mapping step |
| Group By + SUMIFS/COUNTIFS-style conditional aggregation | `group_aggregate` step; semantic measures with `where` filters (`sum(amount) where region = 'North'`) |
| Split column / Text-to-Columns, TEXTSPLIT | `split_text` (one part), `split_to_rows` (explode to rows), `text_before` / `text_after` (TEXTBEFORE/TEXTAFTER with occurrence) |
| Conditional column (if-then rules) | `conditional_column` step; `derive` with `if_else(cond, a, b)` for multi-branch |
| Custom column | `derive` step (checked expression DSL) |
| Duplicate column | `derive` referencing the column, or `cast` with `output` |
| Add index column | `add_index` step (1-based/offset, restarting per group) |
| Transpose | Compose `unpivot` + `pivot` (full arbitrary transpose loses column types in every tool; deliberately not a single step) |
| Data validation lists | Desktop “Allowed values…” (dropdown editing, rejects out-of-list) |

## Power BI

| Power BI capability | Data Studio equivalent |
|---|---|
| Applied Steps pipeline, refreshable | Folder project: immutable source → Parquet snapshot → ordered `pipeline.json` steps with fingerprints, cache and step-level undo; `script` export freezes it as Python/R |
| Merge/Append queries | `join` / `union` / `intersect` / `except` steps; append-files import (above) |
| Measures vs calculated columns | Row-level: `derive` (stored when exported). Query-time: **semantic measures** in `models/semantic.json`, evaluated under slicer filters |
| CALCULATE with filter override (`where`) | Measure DSL `sum(amount) where region = 'North'` compiles to `SUM(...) FILTER (WHERE ...)` |
| ALL / percent of total (ignore slicers) | `pct_of_total(sum(amount))` measure (share of grouped total) |
| DIVIDE (safe division) | `divide(a, b[, alt])` measure function |
| SWITCH / conditional measures | `conditional_column` at row level; `derive` with nested `if_else` |
| Time intelligence: TOTALYTD/QTD/MTD, SAMEPERIODLASTYEAR, PREVIOUSMONTH | `ytd()`, `qtd()`, `mtd()`, `yoy()`, `yoy_pct()`, `prev()` measures over a grain-marked date dimension; calendar dataset generator (`date-table`) |

## Tableau

| Tableau capability | Data Studio equivalent |
|---|---|
| Data source joins (inner/left/right/full) + wildcard union | `join` step with cardinality validation; append-files / all-sheets import for wildcard-style ingestion |
| Pivot (columns → rows) | `unpivot` step (Prep pivot) |
| Clean step: replace/group values, trim, split, extract | `replace_values`, `replace_text`, `trim_text` (+ `pad_text` for fixed-width codes), `split_text`, `text_before/after`, `extract_text` |
| Calculated fields (row-level) | `derive` / formula bar with live type-check |
| Groups (manual members → one category) | `replace_values` mapping to a shared label, or `conditional_column` |
| Bins (fixed size / fixed count) | `bin` step: equal-width (optional start) or equal-count (NTILE) bins labelled as ranges, lower edges, or numbers |
| Hierarchies + drill-down | Semantic model hierarchies (Calendar Year→Quarter→Month→Day), dashboard drill breadcrumbs |
| Sets (dynamic IN/OUT) | `flag_duplicates`-style window flags + dashboard slicer/bookmark selections; full set algebra is a roadmap item |
| LOD expressions (FIXED/INCLUDE/EXCLUDE) | `lod_fixed(region, sum(amount))`, `lod_exclude(month, sum(amount))` and `lod_include(month, avg(amount))` measures: FIXED/EXCLUDE broadcast a per-dimension aggregate to view rows (CTE-joined by the semantic engine, fixed dims must be in the query); INCLUDE aggregates at the view grain plus the listed dimensions and folds back to the view grain with the matching aggregate |
| Table calculations (running total, % of total, rank, moving average, diff) | Semantic `running_total`, `pct_of_total`, `prev`; `window` step (lag/lead/rank/dense_rank/**percent_rank**/**ntile**/cumsum/rolling) at row grain |
| Metadata: rename/hide/role/default aggregation | Semantic model dimensions/measures with roles and grains; rename step; schema roles on import |
| Extracts vs live | Project datasets are Parquet extracts with checksums; `publish` bundles are the portable extract format |

## Expression DSL additions (formula bar)

`left/right`, `lpad/rpad`, `repeat`, `initcap`, `split_part`, `datediff` /
`date_diff` — alongside the existing math/text/date functions in
`data_studio/steps/expr.py`.

## Deliberate non-goals / roadmap gaps

- **Transpose as one step** — compose unpivot+pivot; a typed transpose is lossy everywhere.
- **General set algebra and remaining LOD edges** (LODs over joined tables' unrelated dimensions) — R5 in `docs/REVAMP_ROADMAP.md`.
- **Per-column sort directions** — added via `sort` step `directions` param (e.g. `["asc","desc"]`).
- **Grouped fill-down** — added via `partition_by` on fill steps (see above).
