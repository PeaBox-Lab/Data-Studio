"""FIXED level-of-detail measures: lod_fixed(region, sum(amount)) and friends."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from data_studio.project.store import Project
from data_studio.semantic.dsl import compile_measure, referenced_columns
from data_studio.semantic.engine import SemanticEngine, SemanticError, SemanticQuery
from data_studio.semantic.model import (
    SemanticDimension,
    SemanticMeasure,
    SemanticModel,
    SemanticTable,
)

SALES_ROWS = [
    {"region": "North", "month_start": "2024-01-01", "amount": 10.0},
    {"region": "North", "month_start": "2024-02-01", "amount": 30.0},
    {"region": "South", "month_start": "2024-01-01", "amount": 20.0},
    {"region": "South", "month_start": "2024-02-01", "amount": 20.0},
]


def _project(tmp_path: Path) -> Project:
    source = tmp_path / "sales.csv"
    pd.DataFrame(SALES_ROWS).to_csv(source, index=False)
    project = Project.create(tmp_path / "proj")
    project.add_dataset(source, dataset_id="sales")
    return project


def _model() -> SemanticModel:
    return SemanticModel(
        name="Sales",
        tables=(SemanticTable("sales", "sales"),),
        dimensions=(
            SemanticDimension("region", "sales", "region"),
            SemanticDimension("month", "sales", "month_start"),
        ),
        measures=(
            SemanticMeasure("total", "sum(amount)", "Total"),
            SemanticMeasure("region_total", "lod_fixed(region, sum(amount))", "Region total"),
            SemanticMeasure(
                "share",
                "divide(sum(amount), lod_fixed(region, sum(amount)), 0)",
                "Share of region",
            ),
            SemanticMeasure("region_rows", "lod_fixed(region, count())", "Region rows"),
            SemanticMeasure(
                "region_avg", "lod_fixed(region, avg(amount))", "Region average"
            ),
            SemanticMeasure(
                "month_excluded",
                "lod_exclude(month_start, sum(amount))",
                "Region total ignoring month",
            ),
        ),
        default_table="sales",
    )


def test_lod_fixed_broadcasts_per_fixed_dimension(tmp_path: Path) -> None:
    project = _project(tmp_path)
    try:
        engine = SemanticEngine(project, _model(), use_pipeline=False)
        result = engine.query(
            SemanticQuery(
                dimensions=["region", "month"],
                measures=[
                    "total",
                    "region_total",
                    "share",
                    "region_rows",
                    "region_avg",
                    "month_excluded",
                ],
            )
        )
        by_key = {
            (row["region"], str(row["month"])[:10]): row for row in result.rows
        }
        north_jan = by_key[("North", "2024-01-01")]
        assert north_jan["total"] == 10.0
        assert north_jan["region_total"] == 40.0  # fixed at region grain
        assert north_jan["share"] == pytest.approx(0.25)
        assert north_jan["region_rows"] == 2
        assert north_jan["region_avg"] == pytest.approx(20.0)
        # EXCLUDE computes at the view grain minus month: the region total.
        assert north_jan["month_excluded"] == 40.0
        assert by_key[("North", "2024-02-01")]["share"] == pytest.approx(0.75)
        assert by_key[("South", "2024-01-01")]["region_total"] == 40.0
        assert by_key[("South", "2024-02-01")]["share"] == pytest.approx(0.5)
        # Shares sum to 1 within each region.
        for region in ("North", "South"):
            total_share = sum(
                row["share"] for row in result.rows if row["region"] == region
            )
            assert total_share == pytest.approx(1.0)
    finally:
        project.close()


def test_lod_fixed_requires_fixed_dimensions_in_query(tmp_path: Path) -> None:
    project = _project(tmp_path)
    try:
        engine = SemanticEngine(project, _model(), use_pipeline=False)
        with pytest.raises(SemanticError, match="lod_fixed"):
            engine.query(
                SemanticQuery(dimensions=["month"], measures=["region_total"])
            )
        with pytest.raises(SemanticError, match="lod_fixed"):
            engine.query(SemanticQuery(measures=["region_total"]))
    finally:
        project.close()


def test_lod_measure_cannot_be_filter(tmp_path: Path) -> None:
    from data_studio.semantic.engine import QueryFilter

    project = _project(tmp_path)
    try:
        engine = SemanticEngine(project, _model(), use_pipeline=False)
        with pytest.raises(SemanticError, match="cannot be used as a filter"):
            engine.query(
                SemanticQuery(
                    dimensions=["region"],
                    measures=["total"],
                    filters=[QueryFilter("region_total", ">", 30)],
                )
            )
    finally:
        project.close()


def test_lod_respects_query_filters(tmp_path: Path) -> None:
    from data_studio.semantic.engine import QueryFilter

    project = _project(tmp_path)
    try:
        engine = SemanticEngine(project, _model(), use_pipeline=False)
        result = engine.query(
            SemanticQuery(
                dimensions=["region"],
                measures=["region_total"],
                filters=[QueryFilter("month", "=", "2024-01-01")],
            )
        )
        by_region = {row["region"]: row["region_total"] for row in result.rows}
        # LOD CTE shares the query WHERE: January only -> North 10, South 20.
        assert by_region == {"North": 10.0, "South": 20.0}
    finally:
        project.close()


def test_lod_dsl_compiles_and_references() -> None:
    from data_studio.semantic.dsl import ResolvedColumn

    def resolve(name: str) -> ResolvedColumn:
        return ResolvedColumn(
            sql=f'"t"."{name}"', table="t", name=name, numeric=name == "amount"
        )

    compiled = compile_measure("lod_fixed(region, sum(amount))", resolve)
    assert len(compiled.lods) == 1
    assert compiled.lods[0].dimensions == ('"t"."region"',)
    assert compiled.lods[0].aggregate_sql == 'SUM("t"."amount")'
    assert '"__ds_lod_0"' in compiled.sql
    assert referenced_columns("lod_fixed(region, sum(amount))") == ("region", "amount")


def test_lod_dsl_errors() -> None:
    from data_studio.semantic.dsl import MeasureError, ResolvedColumn

    def resolve(name: str) -> ResolvedColumn:
        return ResolvedColumn(
            sql=f'"t"."{name}"', table="t", name=name, numeric=name == "amount"
        )

    with pytest.raises(MeasureError, match="at least one dimension"):
        compile_measure("lod_fixed(sum(amount))", resolve)
    with pytest.raises(MeasureError, match="lod_fixed expects"):
        compile_measure("lod_fixed(region)", resolve)
    with pytest.raises(MeasureError):
        compile_measure("lod_fixed(region, sum(amount) + 1)", resolve)
    with pytest.raises(MeasureError, match="at least one dimension"):
        compile_measure("lod_include(sum(amount))", resolve)
    with pytest.raises(MeasureError, match="cannot fold"):
        compile_measure("lod_include(region, count_distinct(amount))", resolve)


def test_lod_include_and_exclude_compile() -> None:
    from data_studio.semantic.dsl import ResolvedColumn

    def resolve(name: str) -> ResolvedColumn:
        return ResolvedColumn(
            sql=f'"t"."{name}"', table="t", name=name, numeric=name == "amount"
        )

    included = compile_measure("lod_include(month, avg(amount))", resolve)
    assert included.lods[0].kind == "include"
    assert included.lods[0].function == "avg"
    excluded = compile_measure("lod_exclude(month, sum(amount))", resolve)
    assert excluded.lods[0].kind == "exclude"
    assert excluded.lods[0].function == "sum"
    assert referenced_columns("lod_exclude(month, sum(amount))") == (
        "month",
        "amount",
    )


def test_lod_include_folds_back_to_view_grain(tmp_path: Path) -> None:
    rows = [
        {"region": "East", "month": "2024-01-01", "amount": 10.0},
        {"region": "East", "month": "2024-01-01", "amount": 20.0},
        {"region": "East", "month": "2024-02-01", "amount": 60.0},
        {"region": "West", "month": "2024-01-01", "amount": 40.0},
    ]
    source = tmp_path / "uneven.csv"
    pd.DataFrame(rows).to_csv(source, index=False)
    project = Project.create(tmp_path / "include_proj")
    project.add_dataset(source, dataset_id="sales")
    model = SemanticModel(
        name="Sales",
        tables=(SemanticTable("sales", "sales"),),
        dimensions=(
            SemanticDimension("region", "sales", "region"),
            SemanticDimension("month", "sales", "month"),
        ),
        measures=(
            SemanticMeasure("total", "sum(amount)", "Total"),
            SemanticMeasure("plain_avg", "avg(amount)", "Average"),
            SemanticMeasure(
                "monthly_avg",
                "lod_include(month, avg(amount))",
                "Average of monthly averages",
            ),
            SemanticMeasure(
                "monthly_sum",
                "lod_include(month, sum(amount))",
                "Sum of monthly sums",
            ),
        ),
        default_table="sales",
    )
    try:
        engine = SemanticEngine(project, model, use_pipeline=False)
        result = engine.query(
            SemanticQuery(
                dimensions=["region"],
                measures=["total", "plain_avg", "monthly_avg", "monthly_sum"],
            )
        )
        by_region = {row["region"]: row for row in result.rows}
        east = by_region["East"]
        assert east["total"] == 90.0
        assert east["plain_avg"] == pytest.approx(30.0)  # (10 + 20 + 60) / 3
        # Monthly averages are 15 and 60; INCLUDE averages those.
        assert east["monthly_avg"] == pytest.approx(37.5)
        # SUM folds back to the region total exactly.
        assert east["monthly_sum"] == 90.0
        assert by_region["West"]["monthly_avg"] == pytest.approx(40.0)
        assert by_region["West"]["monthly_sum"] == 40.0
    finally:
        project.close()


def test_lod_exclude_of_unviewed_dimension_is_noop(tmp_path: Path) -> None:
    project = _project(tmp_path)
    try:
        engine = SemanticEngine(project, _model(), use_pipeline=False)
        result = engine.query(
            SemanticQuery(dimensions=["region"], measures=["month_excluded"])
        )
        by_region = {row["region"]: row["month_excluded"] for row in result.rows}
        # month is not in the view, so EXCLUDE has nothing to remove.
        assert by_region == {"North": 40.0, "South": 40.0}
    finally:
        project.close()
