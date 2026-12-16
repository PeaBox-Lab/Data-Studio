"""CLI parity extras: exploratory pivot, chart rendering and format rules."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

cli_main = importlib.import_module("data_studio.cli.main")

CSV_TEXT = (
    "region,quarter,amount,units\n"
    "North,Q1,10,1\n"
    "North,Q2,20,2\n"
    "South,Q1,5,3\n"
    "South,Q2,7,4\n"
)


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "Demo"
    assert cli_main.main(["init", str(root), "--name", "Demo"]) == 0
    source = tmp_path / "sales.csv"
    source.write_text(CSV_TEXT, encoding="utf-8")
    assert cli_main.main(["add-dataset", str(root), str(source), "--id", "sales"]) == 0
    return root


def test_pivot_command_prints_multi_value_table(
    project_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        cli_main.main(
            [
                "pivot",
                str(project_root),
                "--rows",
                "region",
                "--columns",
                "quarter",
                "--values",
                "amount:sum,units:sum",
                "--raw",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "region" in out
    assert "sum_amount | Q1" in out
    assert "sum_units | Q2" in out


def test_pivot_command_json_and_errors(
    project_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        cli_main.main(
            [
                "pivot",
                str(project_root),
                "--rows",
                "region",
                "--values",
                "amount:sum",
                "--raw",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["row_count"] == 2
    # aggregation over a text column is refused by the pivot engine
    assert (
        cli_main.main(
            [
                "pivot",
                str(project_root),
                "--rows",
                "region",
                "--values",
                "region:sum",
                "--raw",
            ]
        )
        == 1
    )
    assert "numeric" in capsys.readouterr().err


def test_chart_command_writes_svg(
    project_root: Path, tmp_path: Path
) -> None:
    destination = tmp_path / "charts" / "by_region.svg"
    assert (
        cli_main.main(
            [
                "chart",
                str(project_root),
                "--x",
                "region",
                "--y",
                "amount",
                "--type",
                "column",
                "--output",
                str(destination),
                "--raw",
            ]
        )
        == 0
    )
    svg = destination.read_text(encoding="utf-8")
    assert svg.lstrip().startswith("<svg")
    assert "North" in svg and "South" in svg


def test_chart_command_counts_rows_without_y(
    project_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        cli_main.main(
            ["chart", str(project_root), "--x", "region", "--raw", "--json"]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["rows"] == 2
    assert "<svg" in payload["svg"]


def test_chart_command_rejects_unknown_type_and_column(
    project_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        cli_main.main(
            ["chart", str(project_root), "--x", "region", "--type", "nope", "--raw"]
        )
        == 1
    )
    assert "Unknown chart type" in capsys.readouterr().err
    assert (
        cli_main.main(
            ["chart", str(project_root), "--x", "nope", "--raw"]
        )
        == 1
    )
    assert "Unknown x column" in capsys.readouterr().err


def test_formats_command_roundtrip(
    project_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli_main.main(["formats", str(project_root), "sales"]) == 0
    assert "No conditional-formatting rules" in capsys.readouterr().out

    rules = tmp_path / "rules.json"
    rules.write_text(
        json.dumps(
            [{"column": "amount", "kind": "data_bars", "color": "blue"}]
        ),
        encoding="utf-8",
    )
    assert (
        cli_main.main(
            ["formats", str(project_root), "sales", "--set", f"@{rules}", "--json"]
        )
        == 0
    )
    saved = json.loads(capsys.readouterr().out)
    assert saved[0]["column"] == "amount"
    assert saved[0]["kind"] == "data_bars"

    assert cli_main.main(["formats", str(project_root), "sales"]) == 0
    assert "amount" in capsys.readouterr().out

    assert cli_main.main(["formats", str(project_root), "sales", "--clear"]) == 0
    assert cli_main.main(["formats", str(project_root), "sales"]) == 0
    assert "No conditional-formatting rules" in capsys.readouterr().out
