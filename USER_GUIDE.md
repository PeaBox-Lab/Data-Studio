# Data Studio - quick guide

Data Studio is a small, friendly desktop app for everyday data work.
Open a file, tidy it, chart it, save it. That is all.

## Install and start

Double-click `run_data_studio.bat`, or from a terminal:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m data_studio.ui
```

## The five screens

| Screen | What it does |
|---|---|
| Start | Open your file (CSV / Excel / JSON / Parquet), or try the built-in sample |
| Data | See and search your data. Click any cell to fix it (undoable). Amber = missing. Excel files use the **Tab** picker to switch worksheets |
| Prepare | Quick clean (fill gaps, dedupe, trim, text-to-numbers) plus **All steps**: filter, cast, rename, calculate, pivot, dates, and join/union/intersect/except with another open tab |
| Insights | 20 built-in analyses (including Kaplan-Meier survival, survey-weighted estimates and a linear mixed model) with sensible column choices already filled in, **Run quick profile** for several at once, a chart builder (bar/line/scatter/histogram → PNG), and a **Dashboards** tab that opens a project's dashboards with their slicers, what-if parameters, bookmarks and KPI/table/chart tiles, and saves the view as an HTML report |
| Share | Save CSV / Excel / Parquet copies (Excel keeps every tab), or copy a summary |

## Good to know

- **Several Excel tabs?** Opening the workbook keeps every tab — switch with the Tab picker on Data, and Save as Excel writes them all back. In projects, each tab becomes its own dataset (`data-studio add-dataset … --all-sheets`).
- **Your original file is never overwritten.** You work on a copy in the app.
- **The header bar** always shows the current file/tab and quality counts, with Undo and Save a copy one click away. Shortcuts: Ctrl+O open, Ctrl+S save, Ctrl+Z undo, Ctrl+F search.
- **Ctrl+Z** undoes the last change — including individual cell edits — as far back as you like, per tab.
- **It opened the wrong thing / failed?** A message tells you exactly why -
  usually an unsupported or password-protected file.
- Hover any button if you are unsure what it does.

Want the classic all-features workbench? It lives in [`legacy/`](legacy/README.md).

## The web workspace (bigger projects)

`data-studio serve` (after installing with `pip install -e .`) starts the full analytics
workbench in your browser. It works on *projects*: folders with your datasets as Parquet
plus the steps, analyses, model and dashboards you defined. Everything reopens exactly as
you left it — no pickle, and your original files are never touched.

When the API is reachable beyond your machine, protect it:
`data-studio serve --token SECRET` (or `DATA_STUDIO_API_TOKEN=SECRET`) requires
`Authorization: Bearer SECRET` or `X-API-Token: SECRET` on every `/api/*` route.
`/health` stays open, and the workspace prompts for the token once and remembers it.

Open it, then work from the sidebar: **Data** (import, clean, join, filter), **Prepare**
(pipeline steps with undo), **Analyze** (20 typed analyses), **Dashboards** and **Saved**.

Dashboards worth knowing about:

- **Calendar & time intelligence.** Generate a calendar in the Model panel
  ("Generate calendar"), or `data-studio date-table . --start 2020-01-01 --end 2030-12-31`.
  Then ask for `running_total(sum(amount))` or `yoy_pct(sum(amount))` in a measure — ordered
  by the date dimension you mark with a grain. The model panel has a grain dropdown per date
  dimension.
- **Drill-down & cross-highlighting.** Click a chart bar or a table row to filter every
  tile; breadcrumbs above a hierarchy chart walk year → quarter → month → day.
- **What-if parameters.** Declare them on the dashboard ("Add parameter"), reference them
  as `@name` in a tile filter or Top N, then change them live in the parameter bar.
- **Refresh on schedule.** Each dashboard can be `manual`, `on open`, `hourly` or `daily`;
  the workspace refreshes due dashboards while it's open, and `data-studio refresh --due`
  from Task Scheduler covers unattended runs. A dashboard shows a **Fresh/Stale** pill.

Terminal equivalents live under `data-studio` (see `README.md`): `model-derive`,
`model-set`, `date-table`, `dashboard-save`, `dashboard-render`, `dashboard-report`,
`script`, `pivot`, `chart`, `formats`, `refresh --due`, `experiment-run`, `experiments`,
`experiment-show`, `experiment-card`, `experiment-monitor`, `experiment-remove`,
`plugins`, `publish`, `bundle-verify`, `bundle-import`.

Handy new spots in the workspace:

- **Prepare → Formula bar** for typed expressions (`round(amount * 1.2, 2)`) with live checks, plus fill down, find &amp; replace, rename, cast, drop and copy-as-TSV.
- **Data → Import** — choose an Excel file and its tabs appear in the worksheet dropdown *before* you import; each imported dataset remembers which tab it came from (shown in the dataset list and `data-studio datasets`).
- **Pivot** (new screen) for quick cross-tabs with per-value aggregations - including a one-click "Add to pipeline".
- **Data → Preview → Conditional formatting** to colour cells once and forget: data bars, heatmap or highlight rules saved in the project. The desktop app adds **Lists…** to restrict a column to allowed values.
- **Experiments** (new screen) to train a regression/classification model on the cleaned data, rank runs on the leaderboard and monitor drift against the saved profile. Runs live in the project under `experiments/`.
- **Plugins** installed as Python packages appear automatically in `data-studio plugins` and extend the step/analysis catalogs.
- **Share a project** with `data-studio publish .\project .\shared\demo.zip`, check it with `bundle-verify`, and open a copy with `bundle-import .\shared\demo.zip .\shared\demo-copy`. Bundles carry data and project documents only.
