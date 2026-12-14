"""Power BI / Tableau / Excel essentials added in the 0.48 power pack.

Steps (bin, lookup, conditional column, index, promote header, flag
duplicates, grouped fill, text before/after, pad, replace values, split to
rows, date difference, percent-rank/ntile windows, per-column sort), import
header/skip control, append-files combine, and DAX-lite measures
(DIVIDE, pct_of_total, prev, YTD/QTD/MTD).
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pandas as pd
import pytest

from data_studio.engine.duckdb_engine import DuckDBEngine
from data_studio.project.store import Project
from data_studio.semantic.dsl import ResolvedColumn, compile_measure
from data_studio.semantic.engine import SemanticEngine, SemanticQuery
from data_studio.semantic.model import (
    SemanticDimension,
    SemanticMeasure,
    SemanticModel,
    SemanticTable,
)
from data_studio.steps import DEFAULT_REGISTRY
from data_studio.steps.registry import StepContext
from data_studio.ui import core as ui_core

cli_main = importlib.import_module("data_studio.cli.main")


@pytest.fixture
def engine() -> DuckDBEngine:
    instance = DuckDBEngine()
    try:
        yield instance
    finally:
        instance.close()


def frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "id": [1, 2, 3, 4],
            "cat": ["A", None, "B", "B"],
            "amt": [10.0, 25.0, 33.0, 92.0],
            "when": pd.to_datetime(
                ["2024-01-01", "2024-02-01", "2024-03-15", "2024-03-20"]
            ),
            "label": ["new-york-01", "la-02", "new-york-03", "x"],
        }
    )


def apply_steps(engine: DuckDBEngine, steps: list[tuple[str, dict]]) -> pd.DataFrame:
    table = engine.from_pandas(frame())
    context = StepContext(engine, {})
    for name, params in steps:
        table = DEFAULT_REGISTRY.apply(name, context, table, params)
    return table.to_pandas()


def test_bin_width_and_count(engine: DuckDBEngine) -> None:
    out = apply_steps(engine, [("bin", {"column": "amt", "width": 30})])
    assert list(out["amt_bin"]) == ["10.0 - 40.0", "10.0 - 40.0", "10.0 - 40.0", "70.0 - 100.0"]
    out = apply_steps(
        engine,
        [("bin", {"column": "amt", "mode": "count", "bins": 2, "label": "number"})],
    )
    assert sorted(out["amt_bin"].tolist()) == [1, 1, 2, 2]


def test_lookup_conditional_and_index(engine: DuckDBEngine) -> None:
    out = apply_steps(
        engine,
        [
            ("lookup_column", {"key": "cat", "lookup_key": "cat", "lookup_value": "label"}),
            (
                "conditional_column",
                {
                    "output": "size",
                    "condition": "amt >= 30",
                    "then_value": "big",
                    "else_value": "small",
                },
            ),
            ("add_index", {"group_by": ["cat"]}),
        ],
    )
    out = out.sort_values("id").reset_index(drop=True)
    # First match per key: A->itself, the lone null key->itself, B->row 3.
    assert out["label_lookup"].tolist() == [
        "new-york-01",
        "la-02",
        "new-york-03",
        "new-york-03",
    ]
    assert out["size"].tolist() == ["small", "small", "big", "big"]
    assert out["index"].tolist() == [1, 1, 1, 2]  # A, None, B, B groups


def test_flag_duplicates_and_grouped_fill(engine: DuckDBEngine) -> None:
    out = apply_steps(engine, [("flag_duplicates", {"columns": ["cat"]})])
    out = out.sort_values("id").reset_index(drop=True)
    # A and the lone null are unique; both B rows are duplicates.
    assert out["is_duplicate"].tolist() == [False, False, True, True]
    out = apply_steps(engine, [("fill_down", {"columns": ["cat"]})])
    out = out.sort_values("id").reset_index(drop=True)
    assert out["cat"].tolist() == ["A", "A", "B", "B"]
    # Grouped fill must not leak across groups: filling within id groups
    # leaves the blank in its own group untouched.
    out = apply_steps(
        engine,
        [("fill_missing", {"columns": ["cat"], "method": "ffill", "partition_by": ["id"]})],
    )
    out = out.sort_values("id").reset_index(drop=True)
    assert pd.isna(out["cat"].iloc[1])


def test_text_before_after_pad_replace_split(engine: DuckDBEngine) -> None:
    out = apply_steps(
        engine,
        [
            ("text_before", {"column": "label", "delimiter": "-"}),
            ("text_after", {"column": "label", "delimiter": "-", "occurrence": 2}),
        ],
    )
    out = out.sort_values("id").reset_index(drop=True)
    assert out["label_before"].tolist() == ["new", "la", "new", "x"]
    assert out["label_after"].tolist() == ["01", "", "03", ""]

    out = apply_steps(
        engine,
        [("pad_text", {"columns": ["label"], "width": 5, "side": "left", "pad_char": "_"})],
    )
    out = out.sort_values("id").reset_index(drop=True)
    assert out["label"].iloc[3] == "____x"

    out = apply_steps(
        engine, [("replace_values", {"column": "cat", "mapping": {"A": "Alpha"}})]
    )
    assert out["cat"].iloc[0] == "Alpha"

    out = apply_steps(engine, [("split_to_rows", {"column": "label", "delimiter": "-"})])
    assert len(out) == 9  # 3 + 2 + 3 + 1 parts


def test_date_difference_and_windows(engine: DuckDBEngine) -> None:
    df = frame()
    df["later"] = df["when"] + pd.Timedelta(days=10)
    table = engine.from_pandas(df)
    context = StepContext(engine, {})
    table = DEFAULT_REGISTRY.apply(
        "date_difference", context, table, {"start": "when", "end": "later", "unit": "day"}
    )
    out = table.to_pandas()
    assert out["days_between_later"].tolist() == [10, 10, 10, 10]

    out = apply_steps(
        engine,
        [
            ("window", {"function": "percent_rank", "column": "amt", "order_by": ["amt"]}),
            ("window", {"function": "ntile", "n": 2, "order_by": ["amt"]}),
        ],
    )
    assert out["percent_rank_amt"].tolist() == pytest.approx([0.0, 1 / 3, 2 / 3, 1.0])
    assert out["ntile"].tolist() == [1, 1, 2, 2]


def test_promote_header_and_sort_directions(engine: DuckDBEngine) -> None:
    messy = pd.DataFrame([["h1", "h2"], ["a", "1"], ["b", "2"]], columns=["c1", "c2"])
    table = engine.from_pandas(messy)
    context = StepContext(engine, {})
    table = DEFAULT_REGISTRY.apply("promote_header", context, table, {"row": 1})
    assert table.schema.names == ("h1", "h2")
    assert table.count() == 2

    out = apply_steps(
        engine,
        [("sort", {"columns": ["cat", "amt"], "directions": ["asc", "desc"]})],
    )
    # cat ascending (nulls last), amt descending within each group.
    assert out["amt"].tolist() == [10.0, 92.0, 33.0, 25.0]


def test_expr_dsl_additions(engine: DuckDBEngine) -> None:
    out = apply_steps(
        engine,
        [
            ("derive", {"column": "first_part", "expression": "split_part(label, '-', 1)"}),
            ("derive", {"column": "initials", "expression": "left(label, 2)"}),
            ("derive", {"column": "span", "expression": "datediff('day', when, when)"}),
        ],
    )
    assert out["first_part"].tolist() == ["new", "la", "new", "x"]
    assert out["initials"].tolist() == ["ne", "la", "ne", "x"]
    assert out["span"].tolist() == [0, 0, 0, 0]


def test_import_skip_and_header_rows(tmp_path: Path) -> None:
    project = Project.create(tmp_path / "proj")
    try:
        csv_path = tmp_path / "messy.csv"
        csv_path.write_text(
            "Monthly export\nGenerated 2026-01-01\nid,amount\n1,10\n2,20\n",
            encoding="utf-8",
        )
        entry = project.add_dataset(csv_path, dataset_id="jan", skip_rows=2)
        assert entry.rows == 2
        assert entry.schema.names == ("id", "amount")

        book = tmp_path / "report.xlsx"
        with pd.ExcelWriter(book, engine="openpyxl") as writer:
            pd.DataFrame(
                [["Sales report", ""], ["id", "amount"], [1, 5], [2, 7]]
            ).to_excel(writer, sheet_name="Data", index=False, header=False)
        entry = project.add_dataset(book, dataset_id="rep", header_row=1)
        assert entry.schema.names == ("id", "amount")
        assert entry.rows == 2
    finally:
        project.close()


def test_append_files_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    jan = tmp_path / "jan.csv"
    jan.write_text("id,amount\n1,10\n2,20\n", encoding="utf-8")
    feb = tmp_path / "feb.csv"
    feb.write_text("id,amount,extra\n3,30,x\n", encoding="utf-8")

    project = Project.create(tmp_path / "proj")
    try:
        entry = project.add_appended_dataset([jan, feb], dataset_id="all")
        assert entry.rows == 3
        assert "_source_file" in entry.schema.names
        assert "extra" in entry.schema.names
        rows = project.preview("all", 10).rows
        sources = {row[entry.schema.names.index("_source_file")] for row in rows}
        assert sources == {"jan.csv", "feb.csv"}
    finally:
        project.close()

    root = tmp_path / "Demo"
    assert cli_main.main(["init", str(root)]) == 0
    assert (
        cli_main.main(
            ["add-dataset", str(root), str(jan), str(feb), "--append", "--id", "combined"]
        )
        == 0
    )
    assert "Appended 2 file(s)" in capsys.readouterr().out


def test_pivot_multi_step(engine: DuckDBEngine) -> None:
    sales = pd.DataFrame(
        {
            "region": ["North", "North", "South", "South"],
            "quarter": ["Q1", "Q2", "Q1", "Q2"],
            "amount": [10.0, 20.0, 5.0, 7.0],
            "units": [1, 2, 3, 4],
        }
    )
    table = engine.from_pandas(sales)
    context = StepContext(engine, {})
    table = DEFAULT_REGISTRY.apply(
        "pivot_multi",
        context,
        table,
        {
            "rows": ["region"],
            "columns": "quarter",
            "values": [
                {"column": "amount", "function": "sum", "label": "Sales"},
                {"column": "units", "function": "sum", "label": "Units"},
            ],
        },
    )
    assert table.schema.names == (
        "region",
        "Sales | Q1",
        "Sales | Q2",
        "Units | Q1",
        "Units | Q2",
    )
    rows = {row[0]: row for row in table.preview(10).rows}
    assert rows["North"][1:] == (10.0, 20.0, 1, 2)


def test_desktop_load_appended(tmp_path: Path) -> None:
    a = tmp_path / "a.csv"
    a.write_text("id,v\n1,10\n", encoding="utf-8")
    b = tmp_path / "b.csv"
    b.write_text("id,w\n2,20\n", encoding="utf-8")
    combined = ui_core.load_appended([a, b])
    assert len(combined) == 2
    assert set(combined["_source_file"]) == {"a.csv", "b.csv"}


def _resolve(name: str) -> ResolvedColumn:
    return ResolvedColumn(sql='"t"."amount"', table="t", name=name, numeric=True)


@pytest.mark.parametrize(
    "expression",
    [
        "divide(sum(amount), count())",
        "pct_of_total(sum(amount))",
        "prev(sum(amount))",
        "ytd(sum(amount))",
        "qtd(sum(amount))",
        "mtd(sum(amount))",
    ],
)
def test_measure_dsl_compiles(expression: str) -> None:
    compiled = compile_measure(
        expression, _resolve, time_axis=('"t_cal"."month_start"', 12)
    )
    assert compiled.sql


def test_semantic_measures_end_to_end(tmp_path: Path) -> None:
    source = tmp_path / "sales.csv"
    pd.DataFrame(
        {
            "month_start": pd.to_datetime(
                ["2024-01-01", "2024-02-01", "2024-03-01", "2025-01-01", "2025-02-01"]
            ),
            "amount": [100.0, 50.0, 30.0, 200.0, 10.0],
        }
    ).to_csv(source, index=False)
    project = Project.create(tmp_path / "proj")
    try:
        project.add_dataset(source, dataset_id="sales")
        model = SemanticModel(
            name="Sales",
            tables=(SemanticTable("sales", "sales"),),
            dimensions=(
                SemanticDimension("month", "sales", "month_start", title="Month", grain="month"),
            ),
            measures=(
                SemanticMeasure("total", "sum(amount)", "Total"),
                SemanticMeasure("ytd_amt", "ytd(sum(amount))", "YTD"),
                SemanticMeasure("share", "pct_of_total(sum(amount))", "Share %"),
                SemanticMeasure("prev_amt", "prev(sum(amount))", "Prev"),
                SemanticMeasure("avg_ticket", "divide(sum(amount), count())", "Avg"),
            ),
            default_table="sales",
        )
        result = SemanticEngine(project, model, use_pipeline=False).query(
            SemanticQuery(
                dimensions=["month"],
                measures=["total", "ytd_amt", "share", "prev_amt", "avg_ticket"],
            )
        )
        by_month = {str(row["month"])[:10]: row for row in result.rows}
        assert by_month["2024-03-01"]["ytd_amt"] == pytest.approx(180.0)  # resets per year
        assert by_month["2025-01-01"]["ytd_amt"] == pytest.approx(200.0)
        assert by_month["2025-02-01"]["ytd_amt"] == pytest.approx(210.0)
        assert by_month["2024-01-01"]["prev_amt"] is None  # no prior period
        assert by_month["2024-02-01"]["prev_amt"] == pytest.approx(100.0)
        total_share = sum(row["share"] for row in result.rows)
        assert total_share == pytest.approx(100.0)
        assert by_month["2024-01-01"]["avg_ticket"] == pytest.approx(100.0)
    finally:
        project.close()
