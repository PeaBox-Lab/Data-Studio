# Data Studio revamp roadmap — simple, clean, usable (2026-12-12)

Built from a three-agent audit (desktop UI, web workspace, personas/use-cases).
Retention rule: **no capability is deleted.** Simplification = fewer top-level
places, progressive disclosure, one consistent vocabulary, and cross-surface
handoffs instead of dead ends. Every catalogue item (20 analyses, 49 registry
steps, all reachable from the desktop) keeps a generated form on every surface
that claims it.

## Personas (who we are designing for)

1. **Maya, ops manager (desktop):** monthly multi-tab workbook → tidy → chart → send back as Excel, untrained, <10 min.
2. **Sasha, statistician (web):** defensible tests/regressions, saved analyses with schedules and HTML reports.
3. **Tomás, BI lead (web dashboards):** semantic model + calendar + YoY tiles, daily refresh for leadership.
4. **Priya, data engineer (CLI/API):** headless nightly pipeline, batch analyses, script export, bundles.
5. **Omar, ML owner (web/CLI):** experiments, leaderboard, model cards, PSI drift checks.
6. **Lena, Excel power user (web Prepare/Pivot):** formula bar, pivots, conditional formatting → reproducible project.

## Target information architecture (same labels on both shells)

Desktop: **Start · Data · Prepare · Insights · Share** (5 pages, down from 7)
with a persistent context header (current file/tab, quality chips, Undo, Save).
Web: **Home · Data · Prepare · Analyze · Dashboards · Library** (6 views, down
from 9) with a global Dataset + Source(Cleaned/Raw) context bar; Pivot and
Experiments become Analyze tabs, Saved+Export+Publish become Library tabs.

## Iterations

| Iter | Scope | Status |
|---|---|---|
| R0 | Freeze: parity inventory (17 analyses / 32 steps then, 46 after the power pack / 45 CLI / 67 API routes), fix doc drift (“5 vs 7 screens”), decide `.xls`/`openpyxl` dependency | Inventory in `docs/AUDIT_2026-12-12.md`; Excel/Power BI/Tableau mapping in `docs/POWER_FEATURES.md`; deps decision in R5 |
| R1 | Desktop revamp: 5-page IA, global header, Prepare = Quick clean + All steps, Insights = Analyses + Charts, master–detail + scrolling (fixes clipped pages), searchable/grouped catalogues, cell-edit undo integrity, accessibility basics (buddies, names, shortcuts), submit-only-touched params, quick-profile shows all tables/charts | **Done** (screenshots: `docs/screenshots/after-desktop-*.png`, tests: `tests/test_ui_revamp.py`) |
| R1w | Web Phase-1 safe restyle: dark-format selector fix, nav grouping labels, aria fixes (step arrows, slicer chips, table scope/caption, chart role), toast dismiss + reduced motion, token-aware downloads (real bug: raw `fetch` bypassed the API token) | **Done** (screenshots: `docs/screenshots/web-*.png`) |
| R2 | Web IA regroup 9→6, results-tabs everywhere, dashboard Filters drawer, full-page dashboard builder with dirty guard, replace `prompt()/confirm()`, hash routing + focus management, per-panel busy states, preview-limit disclosure | In progress: desktop results tabs done; CLI `analyze-many` + API workbook export done (R3 items pulled forward); **web regroup done** (Analyze tabs: Analyses/Pivot/Experiments; Library tabs: Saved/Export). **Done**: hash routing + heading focus, preview-limit selector/disclosure, `pivot_multi` step, all `prompt()/confirm()` replaced with dialogs, builder dirty-guard, dashboard Filters & views collapsible region, and the full-page builder (near-full-window dialog with Tiles/Slicers/Parameters tabs and collapsible per-row details) |
| R3 | Parity closure: desktop↔project bridge or explicit handoffs (join/union, saved analyses, dashboards), CLI `analyze-many`/`formula-check`, API workbook export, surface publish/script/plugins in web Library | **Done**: `analyze-many`, API workbook export, web Publish & scripts tab, CLI `formula-check`, CLI `pivot`/`chart`/`formats` (exploratory pivot, kernel SVG, conditional formatting — the last API-only surfaces), desktop↔project bridge (load/save datasets via Start/Share), desktop join/union (the second table is another open tab, with the registry-generated parameter form), and the desktop **Dashboards** tab (open a project, pick a dashboard, change slicers/what-if parameters, apply bookmarks, refresh, read KPI/table/chart tiles, and save the view as an HTML report) |
| R4 | Productise: single SemVer, locked deps, CI (pytest+ruff+mypy+offscreen Qt tests), installers | In progress: **mypy gate clean** (191 → 0, now including the Qt desktop shell: scoped Qt enums, typed model/delegate overrides and settings helpers, no UI override left); **CI workflow added** (`.github/workflows/ci.yml`: windows, py3.11/3.12, ruff+mypy+pytest offscreen). **Lockfile added** (`requirements.lock`, CI installs it). **Portable desktop build**: `scripts/package_desktop.ps1` runs the PyInstaller spec and zips the one-folder app (`dist/DataStudio-<version>-windows-x64.zip`), verified by launching the packaged exe. **MSI installer**: `scripts/package_msi.ps1` generates a WiX source for the 1,840-file desktop build, signs the exe and MSI with `osslsigncode` (a self-signed development certificate is created and trusted automatically; `-PfxPath`/`-PfxPassword` for a real one, `-PerMachine` for an all-users install), and the install → launch → uninstall cycle is verified. Remaining: a publicly trusted code-signing certificate for distribution |
| R5 | Depth (only after R1–R4 hold): worker threads/streaming grid for >250k rows in desktop, survey/survival/mixed models, background job queue | In progress: desktop worker threads done (analyses/steps/quick profile off the UI thread, cancellable); **preview-capped grid and streamed CSV open** (lazy DuckDB scan, full-table analyses, materialise-on-edit) done; **Kaplan-Meier survival analysis** (`kaplan_meier`, 18th built-in: product-limit curves, Greenwood log-log bands, median/RMST, grouped log-rank) done. API background analysis jobs (`POST /analyses/jobs` + poll/cancel, worker pool opening its own Project per job) done. **Survey-weighted estimates** (`survey_estimates`, 19th built-in: Taylor-linearized stratified SEs for weighted mean/total) done. **Linear mixed model** (`linear_mixed_model`, 20th built-in: random-intercept REML with variance components/ICC/EBLUPs, verified against balanced-ANOVA values and an independent dense-GLS computation) done |

## Acceptance criteria (per iteration)

- Persona script P1 passes in the desktop app: open 3-tab workbook → switch
  tabs → quick clean (no-op safe) → quick profile → chart → save Excel with
  all tabs; Ctrl+Z undoes a cell edit.
- No catalogue item disappears: parity test enumerates analyses/steps and the
  desktop lists show 20 analyses / 49 steps, including join/union (the second
  table is another open tab).
- `pytest` + ruff + mypy green; screenshots saved under `docs/screenshots/`
  (before/after per page) and reviewed.
- Web: all existing API flows unchanged (ids/payloads untouched in R1w);
  accessibility static-audit test still passes.

## QA gates (every iteration)

pytest + ruff; statistical reference fixtures unchanged unless the iteration
touches statistics; surface-parity counts; customers-100k regression file
(quick profile 5 OK + explained skips, ANOVA-by-Country ≤2s, chi-square
refusal instant); bundle tamper + token-auth tests; screenshot review.
