"""Kaplan-Meier survival analysis: reference values, grouping, guards."""

from __future__ import annotations

import pandas as pd
import pytest

from data_studio.analysis import DEFAULT_ANALYSIS_REGISTRY, AnalysisContext, AnalysisError
from data_studio.analysis.survival import kaplan_meier
from data_studio.engine.duckdb_engine import DuckDBEngine, DuckDBTable
from data_studio.ui.params import inspect_columns, suggest_params


@pytest.fixture
def engine() -> DuckDBEngine:
    instance = DuckDBEngine()
    try:
        yield instance
    finally:
        instance.close()


def _context(engine: DuckDBEngine, rows: list[dict], name: str = "surv") -> AnalysisContext:
    table: DuckDBTable = engine.from_records(rows, name=name)
    return AnalysisContext(dataset=name, table=table)


def _reference_rows() -> list[dict]:
    # times [1,2,2,3,5], events [1,1,0,1,1] (one censored at t=2)
    return [{"d": d, "ev": v} for d, v in zip([1, 2, 2, 3, 5], [1, 1, 0, 1, 1], strict=True)]


def test_kaplan_meier_reference_values(engine: DuckDBEngine) -> None:
    result = kaplan_meier(_context(engine, _reference_rows()), {"duration": "d", "event": "ev"})
    assert result.kind == "kaplan_meier"
    assert result.metrics["subjects"] == 5
    assert result.metrics["events"] == 4
    assert result.metrics["censored"] == 1
    # S: t1 4/5=0.8; t2 0.8*3/4=0.6; t3 0.6*1/2=0.3; t5 0. Median = first t with S<=0.5 -> 3.
    # RMST to tau=5: 1*1 + 0.8*1 + 0.6*1 + 0.3*2 = 3.0.
    assert result.metrics["median_survival"] == 3.0
    assert result.metrics["restricted_mean_survival"] == 3.0

    summary = result.tables[0]
    assert summary.rows == (("All subjects", 5, 4, 1, 3.0, 3.0),)

    curve = {row[1]: row for row in result.tables[1].rows}
    assert [curve[t][5] for t in (1.0, 2.0, 3.0, 5.0)] == [0.8, 0.6, 0.3, 0.0]
    assert curve[2.0][2] == 4  # at risk at t=2 (the censored subject still counts)
    assert curve[2.0][3] == 1  # events at t=2
    assert curve[2.0][4] == 1  # censored at t=2
    # Greenwood log-log band at t=1: V = 1/(5*4) = 0.05.
    assert curve[1.0][6] == pytest.approx(0.2038, abs=0.001)
    assert curve[1.0][7] == pytest.approx(0.9692, abs=0.001)
    assert curve[5.0][6] == curve[5.0][7] == 0.0

    assert "Median survival was 3" in result.narrative
    assert len(result.charts) == 1
    points = result.charts[0].data
    # Stepwise expansion: (0,1) then (t, S_prev), (t, S_new) pairs.
    assert points[0] == {"time": 0.0, "survival": 1.0, "group": "All subjects"}
    assert {"time": 1.0, "survival": 0.8, "group": "All subjects"} in points


def test_kaplan_meier_grouped_log_rank(engine: DuckDBEngine) -> None:
    rows = [{"d": d, "ev": v, "g": "A"} for d, v in zip([1, 2, 3], [1, 1, 1], strict=True)]
    rows += [{"d": d, "ev": v, "g": "B"} for d, v in zip([1, 2, 3], [1, 1, 0], strict=True)]
    result = kaplan_meier(
        _context(engine, rows), {"duration": "d", "event": "ev", "group": "g"}
    )
    # Hand-computed log-rank: U = 0.5, V = 0.4 + 1/3 + 0.25 = 0.98333,
    # chi-square = 0.25/0.98333 = 0.25424, df = 1, p = 0.6141.
    assert result.metrics["logrank_chi_square"] == pytest.approx(0.254237, abs=1e-6)
    assert result.metrics["logrank_df"] == 1
    assert result.metrics["logrank_p_value"] == pytest.approx(0.6141, abs=0.001)
    assert "log-rank" in result.narrative
    # Per-group medians live in the summary table, not top-level metrics.
    assert "median_survival" not in result.metrics
    summary = {row[0]: row for row in result.tables[0].rows}
    assert summary["A"] == ("A", 3, 3, 0, 2.0, 2.0)
    assert summary["B"] == ("B", 3, 2, 1, 2.0, 2.0)
    assert result.charts[0].encoding.color == "group"


def test_kaplan_meier_event_tokens_and_dropped_rows(engine: DuckDBEngine) -> None:
    rows = [
        {"d": 1, "ev": "yes"},
        {"d": 2, "ev": "yes"},
        {"d": 2, "ev": "no"},
        {"d": -3, "ev": "yes"},  # negative duration: dropped with a warning
        {"d": None, "ev": "yes"},  # missing duration: dropped
        {"d": 4, "ev": None},  # missing event: dropped
    ]
    result = kaplan_meier(_context(engine, rows), {"duration": "d", "event": "ev"})
    assert result.metrics["subjects"] == 3
    assert result.metrics["events"] == 2
    warnings = [item for item in result.diagnostics if item.code == "incomplete_rows"]
    assert len(warnings) == 1
    assert warnings[0].details["dropped"] == 3
    assert warnings[0].details["negative_durations"] == 1


def test_kaplan_meier_median_not_reached_and_no_event_group(engine: DuckDBEngine) -> None:
    rows = [
        {"d": 1, "ev": 1, "g": "sparse"},
        {"d": 10, "ev": 0, "g": "sparse"},
        {"d": 10, "ev": 0, "g": "sparse"},
        {"d": 5, "ev": 0, "g": "quiet"},
        {"d": 8, "ev": 0, "g": "quiet"},
    ]
    result = kaplan_meier(
        _context(engine, rows), {"duration": "d", "event": "ev", "group": "g"}
    )
    codes = {item.code for item in result.diagnostics}
    assert "median_not_reached" in codes  # sparse: S goes 1 -> 2/3, never <= 0.5
    assert "no_events_in_group" in codes  # quiet: no events at all
    summary = {row[0]: row for row in result.tables[0].rows}
    assert summary["sparse"][4] is None
    assert summary["quiet"][4] is None
    assert summary["quiet"][5] == 8.0  # flat curve at 1.0 up to tau=8


def test_kaplan_meier_errors(engine: DuckDBEngine) -> None:
    context = _context(engine, _reference_rows())
    with pytest.raises(AnalysisError, match="Unknown duration column"):
        kaplan_meier(context, {"duration": "ev_missing", "event": "ev"})
    text_duration = _context(
        engine,
        [{"d": "soon", "ev": 1}, {"d": "later", "ev": 0}],
        name="textd",
    )
    with pytest.raises(AnalysisError, match="must be numeric"):
        kaplan_meier(text_duration, {"duration": "d", "event": "ev"})
    with pytest.raises(AnalysisError, match="Unknown event column"):
        kaplan_meier(context, {"duration": "d", "event": "missing"})
    with pytest.raises(AnalysisError, match="different columns"):
        kaplan_meier(context, {"duration": "d", "event": "d"})

    bad_values = _context(
        engine,
        [{"d": 1, "ev": "maybe"}, {"d": 2, "ev": "yes"}],
        name="bad",
    )
    with pytest.raises(AnalysisError, match="unrecognised"):
        kaplan_meier(bad_values, {"duration": "d", "event": "ev"})

    bad_numeric = _context(
        engine,
        [{"d": 1, "ev": 2}, {"d": 2, "ev": 1}],
        name="bad2",
    )
    with pytest.raises(AnalysisError, match="unrecognised"):
        kaplan_meier(bad_numeric, {"duration": "d", "event": "ev"})

    no_events = _context(
        engine,
        [{"d": 1, "ev": 0}, {"d": 2, "ev": 0}],
        name="none",
    )
    with pytest.raises(AnalysisError, match="No events were recorded"):
        kaplan_meier(no_events, {"duration": "d", "event": "ev"})

    with pytest.raises(AnalysisError, match="Confidence"):
        kaplan_meier(
            context, {"duration": "d", "event": "ev", "confidence": 1.5}
        )


def test_kaplan_meier_group_cap(engine: DuckDBEngine) -> None:
    rows = [{"d": 1, "ev": 1, "g": f"g{i:02d}"} for i in range(20)]
    rows.append({"d": 3, "ev": 1, "g": "g00"})
    with pytest.raises(AnalysisError, match="at most 12 curves"):
        kaplan_meier(
            _context(engine, rows, name="many"),
            {"duration": "d", "event": "ev", "group": "g"},
        )


def test_kaplan_meier_curve_thinning(engine: DuckDBEngine) -> None:
    # 600 distinct event times -> display thinned to <=400 points, maths exact.
    rows = [{"d": i + 1, "ev": 1} for i in range(600)]
    result = kaplan_meier(_context(engine, rows, name="long"), {"duration": "d", "event": "ev"})
    assert result.metrics["events"] == 600
    # S(t) = (600-t)/600, so S first reaches 0.5 at t=300.
    assert result.metrics["median_survival"] == 300.0
    assert len(result.tables[1].rows) <= 400
    assert "curve_thinned" in {item.code for item in result.diagnostics}
    # RMST integrates every event time: sum_{t=1}^{600} (601-t)/600 = 300.5.
    assert result.metrics["restricted_mean_survival"] == pytest.approx(300.5, abs=1e-6)


def test_kaplan_meier_desktop_default_columns() -> None:
    frame = pd.DataFrame(
        {
            "months": [1.0, 5.0, 9.0, 3.0],
            "churned": [1, 0, 1, 0],
            "segment": ["a", "b", "a", "b"],
        }
    )
    profile = inspect_columns(frame)
    definition = DEFAULT_ANALYSIS_REGISTRY.get("kaplan_meier")
    suggestions = suggest_params(
        definition.to_dict()["params"], profile, analysis_name="kaplan_meier"
    )
    assert suggestions["duration"] == "months"
    assert suggestions["event"] == "churned"
    assert suggestions["group"] == "segment"
    assert suggestions["confidence"] == 0.95


def test_kaplan_meier_registered() -> None:
    definition = DEFAULT_ANALYSIS_REGISTRY.get("kaplan_meier")
    assert definition.title == "Kaplan-Meier survival"
    assert definition.category == "survival"
    param_names = [param.name for param in definition.params]
    assert param_names == ["duration", "event", "group", "confidence"]
    assert len(DEFAULT_ANALYSIS_REGISTRY) == 20
