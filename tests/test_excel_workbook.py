"""Multi-sheet Excel: engine, readers, writers, project, CLI, API, desktop core."""

from __future__ import annotations

import importlib
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from data_studio.api.app import create_app
from data_studio.engine.duckdb_engine import DuckDBEngine, EngineError
from data_studio.io.readers import (
    describe_source,
    excel_sheet_info,
    excel_sheets,
    read_excel_sheets,
)
from data_studio.io.writers import write_workbook
from data_studio.project.store import Project
from data_studio.ui import core as ui_core

cli_main = importlib.import_module("data_studio.cli.main")


def make_workbook(tmp_path: Path) -> Path:
    path = tmp_path / "book.xlsx"
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        pd.DataFrame({"cover": ["welcome"]}).to_excel(
            writer, sheet_name="README", index=False
        )
        pd.DataFrame({"id": [1, 2], "amount": [10, 20]}).to_excel(
            writer, sheet_name="Sales", index=False
        )
        pd.DataFrame({"id": [1], "region": ["North"]}).to_excel(
            writer, sheet_name="Regions", index=False
        )
        pd.DataFrame().to_excel(writer, sheet_name="Empty", index=False)
    return path


@pytest.fixture
def engine() -> DuckDBEngine:
    instance = DuckDBEngine()
    try:
        yield instance
    finally:
        instance.close()


def test_excel_sheets_and_info(engine: DuckDBEngine, tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    assert excel_sheets(path) == ["README", "Sales", "Regions", "Empty"]
    info = {item["name"]: item for item in excel_sheet_info(path)}
    assert info["Sales"]["rows"] == 2
    assert info["Sales"]["columns"] == 2
    described = describe_source(path)
    assert described["sheet_count"] == 4
    assert described["sheets"] == ["README", "Sales", "Regions", "Empty"]


def test_engine_from_excel_sheets_skips_empty(engine: DuckDBEngine, tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    tables = engine.from_excel_sheets(path)
    assert list(tables) == ["README", "Sales", "Regions"]
    assert tables["Sales"].count() == 2
    assert tables["Sales"].schema.names == ("id", "amount")
    assert tables["Sales"].name == "book__Sales"


def test_engine_from_excel_rejects_multi_sheet_argument(
    engine: DuckDBEngine, tmp_path: Path
) -> None:
    path = make_workbook(tmp_path)
    with pytest.raises(ValueError, match="one sheet"):
        engine.from_excel(path, sheet_name=None)
    with pytest.raises(ValueError, match="one sheet"):
        engine.from_excel(path, sheet_name=["Sales", "Regions"])


def test_engine_from_excel_missing_sheet_lists_available(
    engine: DuckDBEngine, tmp_path: Path
) -> None:
    path = make_workbook(tmp_path)
    with pytest.raises(EngineError, match="available sheets"):
        engine.from_excel(path, sheet_name="Nope")


def test_read_excel_sheets(engine: DuckDBEngine, tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    tables = read_excel_sheets(engine, path, name_prefix="book")
    assert tables["Regions"].count() == 1
    assert tables["Regions"].schema.names == ("id", "region")


def test_write_workbook_roundtrip(engine: DuckDBEngine, tmp_path: Path) -> None:
    sales = engine.from_records(
        [{"id": 1, "amount": 10}, {"id": 2, "amount": 20}], name="sales"
    )
    regions = engine.from_records([{"id": 1, "region": "North"}], name="regions")
    destination = tmp_path / "out.xlsx"
    written = write_workbook(
        engine, {"Sales Data": sales, "Regions": regions}, destination
    )
    assert written == destination.resolve()
    tables = engine.from_excel_sheets(destination)
    assert list(tables) == ["Sales Data", "Regions"]
    assert tables["Sales Data"].count() == 2


def test_write_workbook_sanitises_sheet_names(
    engine: DuckDBEngine, tmp_path: Path
) -> None:
    frame = engine.from_records([{"a": 1}], name="t")
    destination = tmp_path / "names.xlsx"
    write_workbook(
        engine,
        {"a/b:c": frame, "a_b_c": frame, "x" * 60: frame},
        destination,
    )
    sheets = excel_sheets(destination)
    assert len(sheets) == 3
    assert all(len(sheet) <= 31 for sheet in sheets)
    assert sheets[0] != sheets[1]


def test_project_add_excel_workbook(tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    project = Project.create(tmp_path / "proj")
    try:
        entries = project.add_excel_workbook(path)
        assert [entry.id for entry in entries] == [
            "book__README",
            "book__Sales",
            "book__Regions",
        ]
        assert entries[1].rows == 2
        assert project.dataset_ids() == tuple(entry.id for entry in entries)
        assert project.preview("book__Sales", 10).schema.names == ("id", "amount")
    finally:
        project.close()


def test_project_add_dataset_bytes_sheet_and_all_sheets(tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    data = path.read_bytes()
    project = Project.create(tmp_path / "proj")
    try:
        single = project.add_dataset_bytes(
            data, "book.xlsx", dataset_id="sales_only", sheet_name="Sales"
        )
        assert not isinstance(single, list)
        assert single.rows == 2
        everything = project.add_dataset_bytes(
            data, "book.xlsx", dataset_id="book", all_sheets=True
        )
        assert isinstance(everything, list)
        assert {entry.id for entry in everything} == {
            "book__README",
            "book__Sales",
            "book__Regions",
        }
    finally:
        project.close()


def test_project_export_all_datasets_workbook(tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    project = Project.create(tmp_path / "proj")
    try:
        project.add_excel_workbook(path)
        destination = tmp_path / "roundtrip.xlsx"
        written = project.export_all_datasets_workbook(destination)
        assert written.is_file()
        tables = read_excel_sheets(project.engine, written)
        assert set(tables) == {"book__README", "book__Sales", "book__Regions"}
        assert tables["book__Sales"].count() == 2
    finally:
        project.close()


def test_cli_sheets_and_all_sheets(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = make_workbook(tmp_path)
    assert cli_main.main(["sheets", str(path)]) == 0
    listed = capsys.readouterr().out
    assert "Sales" in listed and "Regions" in listed

    root = tmp_path / "Demo"
    assert cli_main.main(["init", str(root), "--name", "Demo"]) == 0
    assert (
        cli_main.main(
            ["add-dataset", str(root), str(path), "--all-sheets", "--json"]
        )
        == 0
    )
    imported = capsys.readouterr().out
    assert "book__Sales" in imported

    assert cli_main.main(["export", str(root), str(tmp_path / "wb.xlsx"), "--workbook"]) == 0
    assert excel_sheets(tmp_path / "wb.xlsx") == [
        "book__README",
        "book__Sales",
        "book__Regions",
    ]


def test_api_upload_workbook_and_describe(tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    root = tmp_path / "ApiProj"
    assert cli_main.main(["init", str(root), "--name", "Demo"]) == 0
    client = TestClient(create_app(root))

    described = client.get(
        "/api/v1/datasets/describe-source", params={"path": str(path)}
    )
    assert described.status_code == 200
    assert described.json()["sheet_count"] == 4

    uploaded = client.post(
        "/api/v1/datasets",
        params={"filename": "book.xlsx", "all_sheets": "true"},
        content=path.read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 201
    ids = {item["id"] for item in uploaded.json()["datasets"]}
    assert ids == {"book__README", "book__Sales", "book__Regions"}

    single = client.post(
        "/api/v1/datasets",
        params={"filename": "book.xlsx", "dataset_id": "just_sales", "sheet": "Sales"},
        content=path.read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert single.status_code == 201
    assert single.json()["rows"] == 2


def test_api_export_workbook(tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    root = tmp_path / "ApiProj"
    assert cli_main.main(["init", str(root), "--name", "Demo"]) == 0
    client = TestClient(create_app(root))
    uploaded = client.post(
        "/api/v1/datasets",
        params={"filename": "book.xlsx", "all_sheets": "true"},
        content=path.read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 201
    exported = client.post(
        "/api/v1/export",
        json={"destination": "out.xlsx", "workbook": True},
    )
    assert exported.status_code == 200
    body = exported.json()
    assert body["workbook"] is True
    assert set(body["sheets"]) == {"book__README", "book__Sales", "book__Regions"}
    assert excel_sheets(root / "out.xlsx") == [
        "book__README",
        "book__Sales",
        "book__Regions",
    ]


def test_desktop_core_workbook_roundtrip(tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    assert ui_core.excel_sheets(path) == ["README", "Sales", "Regions", "Empty"]
    assert ui_core.load_table(path, sheet_name="Sales").shape == (2, 2)
    workbook = ui_core.load_workbook(path)
    assert list(workbook) == ["README", "Sales", "Regions"]
    destination = tmp_path / "saved.xlsx"
    ui_core.save_workbook(workbook, destination)
    assert ui_core.excel_sheets(destination) == ["README", "Sales", "Regions"]
    assert ui_core.load_table(destination, sheet_name="Regions").shape == (1, 2)
