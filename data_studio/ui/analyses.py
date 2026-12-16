"""Qt-free analysis bridge for the Data Studio desktop app.

Takes a pandas DataFrame, registers it with a DuckDBEngine, creates an
AnalysisContext, runs a DEFAULT_ANALYSIS_REGISTRY analysis, and returns
an AnalysisResult with plain-language narrative, metrics, and diagnostics.

Also provides ``run_quick_profile``: a batch of safe descriptive analyses
chosen from the table's actual columns, where each analysis succeeds or is
reported with a reason instead of aborting the batch.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pandas as pd

from ..analysis import DEFAULT_ANALYSIS_REGISTRY
from ..analysis.registry import AnalysisContext, AnalysisResult
from ..engine.duckdb_engine import DuckDBEngine, DuckDBTable
from .params import inspect_columns, suggest_params


def _context_for(engine: DuckDBEngine, df: pd.DataFrame) -> AnalysisContext:
    dataset_name = getattr(df, "name", None) or "analysis"
    return AnalysisContext(
        dataset=str(dataset_name),
        table=engine.from_pandas(df),
        step_ids=(),
        engine="duckdb",
    )


def _context_for_table(table: DuckDBTable) -> AnalysisContext:
    return AnalysisContext(
        dataset=str(table.name or "analysis"),
        table=table,
        step_ids=(),
        engine="duckdb",
    )


def _planning_frame(source: pd.DataFrame | DuckDBTable, rows: int = 20_000) -> pd.DataFrame:
    """A small DataFrame for column inspection when the source is lazy."""

    if isinstance(source, pd.DataFrame):
        return source
    preview = source.preview(rows)
    return pd.DataFrame(list(preview.rows), columns=list(preview.schema.names))


def run_analysis(
    df: pd.DataFrame | DuckDBTable,
    analysis_name: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> AnalysisResult:
    """Run an analysis on the given table and return an AnalysisResult.

    The AnalysisResult contains a plain-language narrative, headline metrics,
    diagnostic warnings, and ResultTable(s) that the UI can render.

    Args:
        df: A pandas DataFrame, or a lazy DuckDBTable (every row is scanned
            without materialising it).
        analysis_name: Name of the analysis to run (defaults to 'descriptive_stats').
        params: Optional mapping of StepParam name -> value (e.g. column, limit, etc.).
            ``None`` values are treated as "use the default".

    Returns:
        An AnalysisResult containing metrics, narrative, diagnostics, and result tables.
    """
    if isinstance(df, DuckDBTable):
        return DEFAULT_ANALYSIS_REGISTRY.run(
            analysis_name or "descriptive_stats", _context_for_table(df), params
        )
    engine = DuckDBEngine(database=":memory:")
    try:
        context = _context_for(engine, df)
        result = DEFAULT_ANALYSIS_REGISTRY.run(
            analysis_name or "descriptive_stats", context, params
        )
    finally:
        engine.close()
    return result


def _catalog_entry(name: str) -> dict[str, Any]:
    for entry in DEFAULT_ANALYSIS_REGISTRY.catalog():
        if entry["name"] == name:
            return entry
    raise KeyError(name)  # pragma: no cover - names below are registered


def quick_profile_plan(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Plan a descriptive batch profile for this table.

    Returns entries ``{"analysis", "params"}`` to run, or
    ``{"analysis", "skip": reason}`` when the table cannot support that
    analysis (e.g. correlation with fewer than two numeric columns).
    """

    profile = inspect_columns(df)

    def suggested(name: str) -> dict[str, Any]:
        entry = _catalog_entry(name)
        return suggest_params(
            entry["params"], profile, analysis_name=name
        )

    plan: list[dict[str, Any]] = []

    if profile.numeric:
        plan.append({"analysis": "descriptive_stats", "params": suggested("descriptive_stats")})
    else:
        plan.append(
            {
                "analysis": "descriptive_stats",
                "skip": "No numeric columns to summarise.",
            }
        )

    plan.append(
        {"analysis": "quality_profile", "params": suggested("quality_profile")}
    )

    if profile.categoricals:
        plan.append({"analysis": "value_counts", "params": suggested("value_counts")})
    else:
        plan.append(
            {
                "analysis": "value_counts",
                "skip": "No low-cardinality text column to count.",
            }
        )

    numeric_pool = profile.measures or profile.numeric
    if len(numeric_pool) >= 2:
        plan.append({"analysis": "correlation", "params": suggested("correlation")})
    else:
        plan.append(
            {
                "analysis": "correlation",
                "skip": "Correlation needs at least two numeric columns.",
            }
        )

    if len(profile.categoricals) >= 2:
        plan.append({"analysis": "crosstab", "params": suggested("crosstab")})
    else:
        plan.append(
            {
                "analysis": "crosstab",
                "skip": "Crosstab needs two category columns with few distinct values.",
            }
        )

    time_column = profile.dates[0] if profile.dates else None
    value_column = next(
        (name for name in (*profile.measures, *profile.numeric) if name != time_column),
        None,
    )
    if time_column and value_column:
        plan.append(
            {
                "analysis": "time_series_summary",
                "params": {"time": time_column, "value": value_column},
            }
        )
    else:
        plan.append(
            {
                "analysis": "time_series_summary",
                "skip": "Needs a date column plus a numeric column.",
            }
        )
    return plan


def run_quick_profile(
    df: pd.DataFrame | DuckDBTable,
    should_cancel: Any = None,
) -> list[dict[str, Any]]:
    """Run the quick-profile plan; failures are reported, never raised.

    Each outcome is ``{"analysis", "status", "result"|"error"}`` with status
    ``"ok"``, ``"error"``, ``"skipped"`` or ``"cancelled"``. When
    ``should_cancel`` (a zero-argument callable) returns true before an
    analysis starts, that analysis — and every one after it — is reported
    as cancelled instead of running, so a long profile can stop between
    analyses even though a single analysis cannot be interrupted.

    A lazy DuckDBTable is planned from a bounded preview but every analysis
    runs against the full scan.
    """

    plan = quick_profile_plan(_planning_frame(df))
    runnable = [item for item in plan if "skip" not in item]
    engine: DuckDBEngine | None = None
    if isinstance(df, DuckDBTable):
        context = _context_for_table(df)
    else:
        engine = DuckDBEngine(database=":memory:")
        context = _context_for(engine, df)
    outcomes: list[dict[str, Any]] = []
    try:
        for item in runnable:
            name = item["analysis"]
            if should_cancel is not None and should_cancel():
                outcomes.append(
                    {
                        "analysis": name,
                        "status": "cancelled",
                        "error": "Cancelled before it ran.",
                    }
                )
                continue
            try:
                outcome_result = DEFAULT_ANALYSIS_REGISTRY.run(
                    name, context, item["params"]
                )
            except Exception as exc:  # one bad analysis must not lose the rest
                outcomes.append(
                    {"analysis": name, "status": "error", "error": str(exc)}
                )
            else:
                outcomes.append(
                    {"analysis": name, "status": "ok", "result": outcome_result}
                )
    finally:
        if engine is not None:
            engine.close()

    by_analysis = {outcome["analysis"]: outcome for outcome in outcomes}
    results: list[dict[str, Any]] = []
    for item in plan:
        name = item["analysis"]
        if "skip" in item:
            results.append(
                {"analysis": name, "params": {}, "status": "skipped", "error": item["skip"]}
            )
            continue
        outcome = by_analysis[name]
        entry: dict[str, Any] = {
            "analysis": name,
            "params": item["params"],
            "status": outcome["status"],
        }
        if outcome["status"] == "ok":
            entry["result"] = outcome["result"]
        else:
            entry["error"] = outcome["error"]
        results.append(entry)
    return results


def list_analyses() -> list[dict[str, Any]]:
    """Return every registered analysis as a catalog entry for parameter forms.

    Each entry carries name, title, category, description and the declared
    parameter specs (name/kind/required/default/choices/description).
    """
    entries: list[dict[str, Any]] = []
    for definition in DEFAULT_ANALYSIS_REGISTRY.catalog():
        entries.append(
            {
                "name": definition["name"],
                "title": definition["title"],
                "category": definition["category"],
                "description": definition["description"],
                "params": [dict(param) for param in definition["params"]],
            }
        )
    # Keep summary-style analyses first, then groupings/tests, then time-series.
    order = {
        "descriptive_stats": 0,
        "value_counts": 1,
        "crosstab": 2,
        "correlation": 3,
        "quality_profile": 4,
    }
    entries.sort(key=lambda e: order.get(e["name"], 99))
    return entries


__all__ = [
    "list_analyses",
    "quick_profile_plan",
    "run_analysis",
    "run_quick_profile",
]
