"""Regression tests for analysis failures on awkward real-world tables.

Covers the reported 100k-row customers file shape (only an ``Index``
column is numeric, dates are text): null optional parameters, batch runs
with partial failures, and guards that keep high-cardinality or very
long-series analyses from hanging.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from data_studio.analysis import DEFAULT_ANALYSIS_REGISTRY
from data_studio.analysis.registry import AnalysisContext, AnalysisError
from data_studio.api.app import create_app
from data_studio.engine.duckdb_engine import DuckDBEngine
from data_studio.project.store import Project
from data_studio.steps.registry import StepParam
from data_studio.ui.analyses import quick_profile_plan, run_quick_profile
from data_studio.ui.params import inspect_columns, suggest_params


@pytest.fixture
def engine() -> DuckDBEngine:
    instance = DuckDBEngine()
    try:
        yield instance
    finally:
        instance.close()


def customers_like(rows: int = 2000) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    return pd.DataFrame(
        {
            "Index": np.arange(1, rows + 1),
            "Customer Id": [f"c{i}" for i in range(rows)],
            "Country": rng.choice(["Aland", "Bland", "Cland"], size=rows),
            "First Name": rng.choice(["Ana", "Bo", "Cy", "Di"], size=rows),
            "Subscription Date": rng.choice(
                pd.date_range("2021-01-01", periods=90, freq="D").strftime("%Y-%m-%d"),
                size=rows,
            ),
        }
    )


def context(engine: DuckDBEngine, frame: pd.DataFrame) -> AnalysisContext:
    return AnalysisContext(
        dataset="t", table=engine.from_pandas(frame), engine="duckdb"
    )


# -- parameter validation ----------------------------------------------------


def test_null_optional_params_use_defaults(engine: DuckDBEngine) -> None:
    ctx = context(engine, customers_like())
    result = DEFAULT_ANALYSIS_REGISTRY.run(
        "proportion_test",
        ctx,
        {
            "test": "one_sample",
            "column": "Country",
            "success_value": None,
            "group": None,
            "p0": 0.5,
        },
    )
    assert result.kind == "proportion_test"


def test_integral_floats_coerce_but_strings_stay_strict() -> None:
    # Existing contract (test_steps.py): JSON strings are not silently
    # parsed as numbers. Integral floats (e.g. 12.0 from a JSON client) are.
    assert StepParam("limit", "integer").coerce(12.0) == 12
    with pytest.raises(AnalysisError, match="must be an integer"):
        DEFAULT_ANALYSIS_REGISTRY.get("value_counts").validate({"column": "x", "limit": "many"})


def test_missing_required_param_still_rejected(engine: DuckDBEngine) -> None:
    ctx = context(engine, customers_like(10))
    with pytest.raises(AnalysisError, match="Missing required parameter"):
        DEFAULT_ANALYSIS_REGISTRY.run("value_counts", ctx, {"column": None})


# -- batch execution ----------------------------------------------------------


def test_run_many_keeps_partial_failures(engine: DuckDBEngine) -> None:
    ctx = context(engine, customers_like())
    outcomes = DEFAULT_ANALYSIS_REGISTRY.run_many(
        ctx,
        [
            {"analysis": "descriptive_stats", "params": {"columns": ["Index"]}},
            {"analysis": "correlation", "params": {"columns": ["Index"]}},
            {"analysis": "no_such_analysis", "params": {}},
            {"analysis": "value_counts", "params": {"column": "Country"}},
        ],
    )
    statuses = [item["status"] for item in outcomes]
    assert statuses == ["ok", "error", "error", "ok"]
    assert "at least two" in outcomes[1]["error"]


def test_api_batch_endpoint_partial_failures(tmp_path: Path) -> None:
    frame = customers_like(500)
    source = tmp_path / "customers.csv"
    frame.to_csv(source, index=False)
    project = Project.create(tmp_path / "proj")
    try:
        project.add_dataset(source, dataset_id="customers")
        client = TestClient(create_app(tmp_path / "proj"))
        response = client.post(
            "/api/v1/analyses/batch",
            json={
                "analyses": [
                    {"analysis": "descriptive_stats", "params": {"columns": ["Index"]}},
                    {"analysis": "not_real", "params": {}},
                    {"analysis": "value_counts", "params": {"column": "Country"}},
                ],
                "use_pipeline": False,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["succeeded"] == 2
        assert body["failed"] == 1
        assert body["results"][1]["status"] == "error"
    finally:
        project.close()


# -- high-cardinality / long-series guards ------------------------------------


def test_chi_square_refuses_huge_table_quickly(engine: DuckDBEngine) -> None:
    rows = [
        {"r": f"r{i % 600}", "c": f"c{i % 600}"} for i in range(6000)
    ]
    ctx = context(engine, pd.DataFrame(rows))
    with pytest.raises(AnalysisError, match=r"too large|Group rare"):
        DEFAULT_ANALYSIS_REGISTRY.run("chi_square", ctx, {"row": "r", "column": "c"})


def test_anova_skips_tukey_for_many_groups(engine: DuckDBEngine) -> None:
    rng = np.random.default_rng(3)
    frame = pd.DataFrame(
        {
            "value": rng.normal(size=51 * 20),
            "group": [f"g{i}" for i in range(51) for _ in range(20)],
        }
    )
    ctx = context(engine, frame)
    result = DEFAULT_ANALYSIS_REGISTRY.run(
        "anova", ctx, {"value": "value", "group": "group", "posthoc": True}
    )
    assert all(not table.title.startswith("Tukey") for table in result.tables)
    assert any(d.code == "many_groups_checks_skipped" for d in result.diagnostics)


def test_pairwise_refuses_too_many_groups(engine: DuckDBEngine) -> None:
    rng = np.random.default_rng(3)
    frame = pd.DataFrame(
        {
            "value": rng.normal(size=40 * 10),
            "group": [f"g{i}" for i in range(40) for _ in range(10)],
        }
    )
    ctx = context(engine, frame)
    with pytest.raises(AnalysisError, match="Aggregate to at most 30 groups"):
        DEFAULT_ANALYSIS_REGISTRY.run(
            "pairwise_tests", ctx, {"value": "value", "group": "group"}
        )


def test_trend_test_subsamples_long_series(engine: DuckDBEngine) -> None:
    frame = pd.DataFrame(
        {
            "t": pd.date_range("2020-01-01", periods=6000, freq="D"),
            "v": np.linspace(0, 60, 6000) + np.sin(np.arange(6000) / 9),
        }
    )
    ctx = context(engine, frame)
    result = DEFAULT_ANALYSIS_REGISTRY.run(
        "trend_test", ctx, {"time": "t", "value": "v"}
    )
    assert result.metrics["n_total"] == 6000
    assert result.metrics["n"] < 6000
    assert any(d.code == "series_subsampled" for d in result.diagnostics)


def test_logistic_accepts_true_false_text_response(engine: DuckDBEngine) -> None:
    rng = np.random.default_rng(1)
    frame = pd.DataFrame(
        {
            "y": rng.choice(["True", "False"], size=200),
            "x": rng.normal(size=200),
        }
    )
    ctx = context(engine, frame)
    result = DEFAULT_ANALYSIS_REGISTRY.run(
        "logistic_regression", ctx, {"response": "y", "predictors": ["x"]}
    )
    assert result.kind == "logistic_regression"


# -- desktop suggestions + quick profile --------------------------------------


def test_inspect_columns_on_customers_shape() -> None:
    profile = inspect_columns(customers_like())
    assert profile.numeric == ("Index",)
    assert profile.measures == ()
    assert profile.dates == ("Subscription Date",)
    assert profile.categoricals[0] == "Country"
    assert "Customer Id" not in profile.categoricals


def test_suggestions_give_distinct_crosstab_columns() -> None:
    from data_studio.ui.analyses import list_analyses

    frame = customers_like()
    profile = inspect_columns(frame)
    entry = next(e for e in list_analyses() if e["name"] == "crosstab")
    suggested = suggest_params(entry["params"], profile, analysis_name="crosstab")
    assert suggested["row"] != suggested["column"]

    entry = next(e for e in list_analyses() if e["name"] == "time_series_summary")
    suggested = suggest_params(
        entry["params"], profile, analysis_name="time_series_summary"
    )
    assert suggested == {"time": "Subscription Date", "value": "Index"}


def test_cli_analyze_many_partial_failure(tmp_path: Path) -> None:
    import importlib
    import json

    cli_main = importlib.import_module("data_studio.cli.main")
    source = tmp_path / "customers.csv"
    customers_like(300).to_csv(source, index=False)
    root = tmp_path / "proj"
    assert cli_main.main(["init", str(root)]) == 0
    assert cli_main.main(["add-dataset", str(root), str(source), "--id", "customers"]) == 0
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            [
                {"analysis": "descriptive_stats", "params": {"columns": ["Index"]}},
                {"analysis": "correlation", "params": {"columns": ["Index"]}},
                {"analysis": "value_counts", "params": {"column": "Country"}},
            ]
        ),
        encoding="utf-8",
    )
    # One failure (correlation needs 2 numeric) -> exit 1, others still ran.
    assert (
        cli_main.main(
            ["analyze-many", str(root), "--plan", f"@{plan}", "--raw", "--json"]
        )
        == 1
    )


def test_quick_profile_on_customers_shape() -> None:
    frame = customers_like(3000)
    plan = quick_profile_plan(frame)
    by_name = {item["analysis"]: item for item in plan}
    assert by_name["correlation"]["skip"]
    assert by_name["time_series_summary"]["params"] == {
        "time": "Subscription Date",
        "value": "Index",
    }

    outcomes = run_quick_profile(frame)
    statuses = {item["analysis"]: item["status"] for item in outcomes}
    assert statuses["descriptive_stats"] == "ok"
    assert statuses["quality_profile"] == "ok"
    assert statuses["correlation"] == "skipped"
    assert statuses["time_series_summary"] == "ok"
