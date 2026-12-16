"""Survey-weighted estimates: design-based SEs against hand-computed references."""

from __future__ import annotations

import pandas as pd
import pytest

from data_studio.analysis import DEFAULT_ANALYSIS_REGISTRY, AnalysisContext, AnalysisError
from data_studio.analysis.survey import survey_estimates
from data_studio.engine.duckdb_engine import DuckDBEngine, DuckDBTable
from data_studio.ui.params import inspect_columns, suggest_params


@pytest.fixture
def engine() -> DuckDBEngine:
    instance = DuckDBEngine()
    try:
        yield instance
    finally:
        instance.close()


def _context(engine: DuckDBEngine, rows: list[dict], name: str = "svy") -> AnalysisContext:
    table: DuckDBTable = engine.from_records(rows, name=name)
    return AnalysisContext(dataset=name, table=table)


def test_survey_unstratified_reference(engine: DuckDBEngine) -> None:
    rows = [{"x": 10, "w": 1}, {"x": 20, "w": 1}, {"x": 30, "w": 2}]
    result = survey_estimates(_context(engine, rows), {"value": "x", "weights": "w"})
    assert result.kind == "survey_estimates"
    # mean = (10 + 20 + 60)/4 = 22.5; linearized z = w(x-mean)/4 gives
    # Var = 3/2 * (3.125^2 + 0.625^2 + 3.75^2) = 36.328125 -> SE 6.027282.
    assert result.metrics["mean"] == 22.5
    assert result.metrics["mean_se"] == pytest.approx(6.027282, abs=1e-6)
    # total = 90; z = wx = [10, 20, 60] -> Var = 3/2 * 1400 = 2100 -> SE 45.825757.
    assert result.metrics["total"] == 90.0
    assert result.metrics["total_se"] == pytest.approx(45.825757, abs=1e-6)
    assert result.metrics["weight_sum"] == 4.0
    assert result.metrics["effective_n"] == pytest.approx(2.666667, abs=1e-6)
    assert result.metrics["degrees_of_freedom"] == 2
    assert result.metrics["strata"] == 1
    rows_out = {row[0]: row for row in result.tables[0].rows}
    assert rows_out["mean"][1] == 22.5
    assert rows_out["total"][1] == 90.0
    assert "Weighted mean of 'x' was 22.5" in result.narrative


def test_survey_stratified_reference(engine: DuckDBEngine) -> None:
    rows = [
        {"x": 10, "w": 1, "h": "A"},
        {"x": 20, "w": 1, "h": "A"},
        {"x": 30, "w": 2, "h": "B"},  # singleton stratum
    ]
    result = survey_estimates(
        _context(engine, rows), {"value": "x", "weights": "w", "strata": "h"}
    )
    # Mean still 22.5. Var(mean): stratum A contributes
    # 2 * ((-3.125+1.875)^2 + (-0.625+1.875)^2) = 6.25; B contributes 0.
    assert result.metrics["mean"] == 22.5
    assert result.metrics["mean_se"] == 2.5
    # Var(total): A: 2 * ((10-15)^2 + (20-15)^2) = 100 -> SE 10.
    assert result.metrics["total_se"] == 10.0
    assert result.metrics["strata"] == 2
    assert result.metrics["degrees_of_freedom"] == 1
    assert "singleton_strata" in {item.code for item in result.diagnostics}
    assert "Stratified Taylor-linearized" in result.tables[0].note


def test_survey_drops_missing_and_nonpositive(engine: DuckDBEngine) -> None:
    rows = [
        {"x": 10, "w": 1},
        {"x": 20, "w": 1},
        {"x": None, "w": 1},  # missing value
        {"x": 30, "w": 0},  # zero weight
        {"x": 40, "w": -2},  # negative weight
    ]
    result = survey_estimates(_context(engine, rows), {"value": "x", "weights": "w"})
    assert result.metrics["subjects"] == 2
    codes = {item.code: item for item in result.diagnostics}
    assert codes["incomplete_rows"].details["dropped"] == 1
    assert codes["invalid_weights"].details["dropped"] == 2
    assert result.metrics["mean"] == 15.0


def test_survey_errors(engine: DuckDBEngine) -> None:
    text_value = _context(
        engine, [{"x": "a", "w": 1}, {"x": "b", "w": 1}], name="txt"
    )
    with pytest.raises(AnalysisError, match="must be numeric"):
        survey_estimates(text_value, {"value": "x", "weights": "w"})

    context = _context(engine, [{"x": 1, "w": 1}, {"x": 2, "w": 1}])
    with pytest.raises(AnalysisError, match="different columns"):
        survey_estimates(context, {"value": "x", "weights": "x"})
    with pytest.raises(AnalysisError, match="Unknown weights column"):
        survey_estimates(context, {"value": "x", "weights": "nope"})
    with pytest.raises(AnalysisError, match="Confidence"):
        survey_estimates(
            context, {"value": "x", "weights": "w", "confidence": 0}
        )

    single = _context(engine, [{"x": 1, "w": 1}], name="one")
    with pytest.raises(AnalysisError, match="at least two"):
        survey_estimates(single, {"value": "x", "weights": "w"})


def test_survey_desktop_default_columns() -> None:
    frame = pd.DataFrame(
        {
            "amount": [10.0, 20.0, 30.0],
            "survey_wt": [1.0, 2.0, 1.0],
            "region": ["north", "south", "north"],
        }
    )
    profile = inspect_columns(frame)
    definition = DEFAULT_ANALYSIS_REGISTRY.get("survey_estimates")
    suggestions = suggest_params(
        definition.to_dict()["params"], profile, analysis_name="survey_estimates"
    )
    assert suggestions["value"] == "amount"
    assert suggestions["weights"] == "survey_wt"
    assert suggestions["strata"] == "region"


def test_survey_registered() -> None:
    definition = DEFAULT_ANALYSIS_REGISTRY.get("survey_estimates")
    assert definition.category == "survey"
    assert [param.name for param in definition.params] == [
        "value",
        "weights",
        "strata",
        "confidence",
    ]
    assert len(DEFAULT_ANALYSIS_REGISTRY) == 20
