"""Linear mixed model: REML references, GLS cross-check, guards."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from data_studio.analysis import DEFAULT_ANALYSIS_REGISTRY, AnalysisContext, AnalysisError
from data_studio.analysis.mixed import linear_mixed_model
from data_studio.engine.duckdb_engine import DuckDBEngine, DuckDBTable
from data_studio.ui.params import inspect_columns, suggest_params


@pytest.fixture
def engine() -> DuckDBEngine:
    instance = DuckDBEngine()
    try:
        yield instance
    finally:
        instance.close()


def _context(engine: DuckDBEngine, rows: list[dict], name: str = "mx") -> AnalysisContext:
    table: DuckDBTable = engine.from_records(rows, name=name)
    return AnalysisContext(dataset=name, table=table)


def _balanced_rows() -> list[dict]:
    # x pattern [-3,-1,1,3] per group (sums to 0); y deviations [-1,3,-3,1]
    # (sum 0, sumsq 20, orthogonal to x). Group means 0/10/20/30.
    rows = []
    for group, mean in [("A", 0), ("B", 10), ("C", 20), ("D", 30)]:
        for xv, dev in zip([-3, -1, 1, 3], [-1, 3, -3, 1], strict=True):
            rows.append({"y": mean + dev, "x": float(xv), "g": group})
    return rows


def test_mixed_balanced_reml_reference(engine: DuckDBEngine) -> None:
    result = linear_mixed_model(
        _context(engine, _balanced_rows()),
        {"response": "y", "predictors": ["x"], "group": "g"},
    )
    assert result.kind == "linear_mixed_model"
    fixed = {row[0]: row for row in result.tables[0].rows}
    assert fixed["Intercept"][1] == 15.0
    assert fixed["x"][1] == 0.0
    # ANOVA components for reference: MSW = 80/12 = 6.667, sigma_b^2 = 165.
    # With a (null, orthogonal) predictor the REML fit is within a fraction
    # of a percent of those values; sigma^2 = RSS_W/(N-p) = 7.2727.
    assert result.metrics["sigma_between"] == pytest.approx(math.sqrt(165.0), rel=0.01)
    assert result.metrics["sigma_within"] == pytest.approx(math.sqrt(7.272727), abs=5e-3)
    assert result.metrics["icc"] == pytest.approx(165.0 / (165.0 + 80.0 / 12.0), abs=0.01)
    assert result.metrics["groups"] == 4
    assert result.metrics["observations"] == 16
    random = {row[0]: row for row in result.tables[2].rows}
    assert random["A"][2] == pytest.approx(-14.85, abs=0.05)
    assert random["D"][2] == pytest.approx(14.85, abs=0.05)
    assert "Between-group SD was" in result.narrative


def test_mixed_zero_between_variance(engine: DuckDBEngine) -> None:
    rows = [
        {"y": v, "x": float(xv), "g": g}
        for g in "ABCD"
        for v, xv in zip([0, 2, 4, 6], [-1, 1, -1, 1], strict=True)
    ]
    result = linear_mixed_model(
        _context(engine, rows, name="flat"),
        {"response": "y", "predictors": ["x"], "group": "g"},
    )
    assert result.metrics["icc"] == 0.0
    assert result.metrics["sigma_between"] == 0.0
    # OLS limit: intercept 3, slope 1, sigma^2 = 64/14.
    assert result.metrics["sigma_within"] == pytest.approx(math.sqrt(64.0 / 14.0), abs=1e-6)
    fixed = {row[0]: row for row in result.tables[0].rows}
    assert fixed["Intercept"][1] == 3.0
    assert fixed["x"][1] == 1.0
    assert "no_between_group_variance" in {item.code for item in result.diagnostics}
    random = {row[0]: row[2] for row in result.tables[2].rows}
    assert set(random.values()) == {0.0}


def test_mixed_gls_crosscheck(engine: DuckDBEngine) -> None:
    rng = np.random.default_rng(7)
    rows = []
    for group_index, group in enumerate(["s1", "s2", "s3", "s4", "s5"]):
        offset = 3.0 * group_index
        for _ in range(6):
            x = float(rng.normal())
            y = 2.0 + 1.5 * x + offset + float(rng.normal(scale=0.7))
            rows.append({"y": y, "x": x, "g": group})
    context = _context(engine, rows, name="panel")
    result = linear_mixed_model(
        context, {"response": "y", "predictors": ["x"], "group": "g"}
    )
    fixed = {row[0]: row for row in result.tables[0].rows}

    # Independent dense-block GLS at the fitted variance ratio.
    icc = float(result.metrics["icc"])
    lam = icc / (1.0 - icc)
    sigma2 = float(result.metrics["sigma_within"]) ** 2
    frame = pd.DataFrame(rows)
    xtwx = np.zeros((2, 2))
    xtwy = np.zeros(2)
    for _group, block in frame.groupby("g"):
        xs = np.column_stack([np.ones(len(block)), block["x"].to_numpy(dtype=float)])
        ys = block["y"].to_numpy(dtype=float)
        cov = sigma2 * (np.eye(len(block)) + lam * np.ones((len(block), len(block))))
        inv = np.linalg.inv(cov)
        xtwx += xs.T @ inv @ xs
        xtwy += xs.T @ inv @ ys
    beta_gls = np.linalg.solve(xtwx, xtwy)
    assert fixed["Intercept"][1] == pytest.approx(float(beta_gls[0]), rel=1e-4)
    assert fixed["x"][1] == pytest.approx(float(beta_gls[1]), rel=1e-4)
    # EBLUP cross-check for the first group from dense V.
    block = frame[frame["g"] == "s1"]
    xs = np.column_stack([np.ones(len(block)), block["x"].to_numpy(dtype=float)])
    ys = block["y"].to_numpy(dtype=float)
    cov = sigma2 * (np.eye(len(block)) + lam * np.ones((len(block), len(block))))
    resid = ys - xs @ beta_gls
    eblup_dense = float(lam * sigma2 * np.ones(len(block)) @ np.linalg.inv(cov) @ resid)
    random = {row[0]: row[2] for row in result.tables[2].rows}
    assert random["s1"] == pytest.approx(eblup_dense, abs=1e-4)


def test_mixed_dropped_rows(engine: DuckDBEngine) -> None:
    rows = _balanced_rows()
    rows.append({"y": None, "x": 1.0, "g": "A"})
    rows.append({"y": 5, "x": None, "g": "B"})
    result = linear_mixed_model(
        _context(engine, rows, name="drop"),
        {"response": "y", "predictors": ["x"], "group": "g"},
    )
    assert result.metrics["observations"] == 16
    codes = {item.code: item for item in result.diagnostics}
    assert codes["incomplete_rows"].details["dropped"] == 2


def test_mixed_errors(engine: DuckDBEngine) -> None:
    two_groups = [
        {"y": 1, "x": 1.0, "g": "A"},
        {"y": 2, "x": 2.0, "g": "A"},
        {"y": 3, "x": 3.0, "g": "B"},
        {"y": 4, "x": 4.0, "g": "B"},
    ]
    with pytest.raises(AnalysisError, match="at least 3 groups"):
        linear_mixed_model(
            _context(engine, two_groups, name="two"),
            {"response": "y", "predictors": ["x"], "group": "g"},
        )

    collinear = [
        {"y": float(i), "x": float(i), "z": float(i), "g": f"g{i % 4}"}
        for i in range(12)
    ]
    with pytest.raises(AnalysisError, match="singular"):
        linear_mixed_model(
            _context(engine, collinear, name="col"),
            {"response": "y", "predictors": ["x", "z"], "group": "g"},
        )

    context = _context(engine, _balanced_rows(), name="errs")
    with pytest.raises(AnalysisError, match="different columns"):
        linear_mixed_model(
            context, {"response": "y", "predictors": ["y"], "group": "g"}
        )
    with pytest.raises(AnalysisError, match="Unknown predictor column"):
        linear_mixed_model(
            context, {"response": "y", "predictors": ["nope"], "group": "g"}
        )


def test_mixed_desktop_default_columns() -> None:
    frame = pd.DataFrame(
        {
            "sales": [1.0, 2.0, 3.0],
            "ads": [0.5, 1.5, 2.5],
            "store": ["a", "b", "a"],
        }
    )
    profile = inspect_columns(frame)
    definition = DEFAULT_ANALYSIS_REGISTRY.get("linear_mixed_model")
    suggestions = suggest_params(
        definition.to_dict()["params"], profile, analysis_name="linear_mixed_model"
    )
    assert suggestions["response"] == "sales"
    assert suggestions["predictors"] == ["ads"]
    assert suggestions["group"] == "store"


def test_mixed_registered() -> None:
    definition = DEFAULT_ANALYSIS_REGISTRY.get("linear_mixed_model")
    assert definition.category == "mixed"
    assert [param.name for param in definition.params] == [
        "response",
        "predictors",
        "group",
        "confidence",
    ]
    assert len(DEFAULT_ANALYSIS_REGISTRY) == 20
