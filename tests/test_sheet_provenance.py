"""Sheet provenance: imported datasets record their Excel worksheet; upload describe."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from data_studio.api.app import create_app
from data_studio.project.manifest import DatasetEntry, DatasetFormat, sha256_file
from data_studio.project.store import Project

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
    return path


def test_manifest_source_sheet_roundtrip_and_legacy_payload(tmp_path: Path) -> None:
    relative = "datasets/sales.parquet"
    stored = tmp_path / relative
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(b"PAR1 test payload")
    from data_studio.kernel.schema import Column, DataType, TableSchema

    entry = DatasetEntry(
        id="sales",
        path=relative,
        format=DatasetFormat.PARQUET,
        schema=TableSchema(columns=(Column("id", DataType.INTEGER),)),
        checksum_sha256=sha256_file(stored),
        rows=1,
        source="book.xlsx",
        source_sheet="Sales",
    )
    payload = entry.to_dict()
    assert payload["source_sheet"] == "Sales"
    assert DatasetEntry.from_dict(payload) == entry

    # Manifests written before source_sheet existed still load.
    legacy = dict(payload)
    del legacy["source_sheet"]
    assert DatasetEntry.from_dict(legacy).source_sheet is None

    # Blank sheet names normalise away rather than failing validation.
    blank = DatasetEntry(
        id="sales",
        path=relative,
        format=DatasetFormat.PARQUET,
        schema=entry.schema,
        checksum_sha256=entry.checksum_sha256,
        source_sheet="  ",
    )
    assert blank.source_sheet is None


def test_project_records_source_sheet(tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    project = Project.create(tmp_path / "proj")
    try:
        by_name = project.add_dataset(path, dataset_id="by_name", sheet_name="Sales")
        assert by_name.source_sheet == "Sales"
        by_index = project.add_dataset(path, dataset_id="by_index", sheet_name=2)
        assert by_index.source_sheet == "Regions"
        first = project.add_dataset(path, dataset_id="first")
        assert first.source_sheet == "README"

        csv_path = tmp_path / "plain.csv"
        csv_path.write_text("a,b\n1,2\n", encoding="utf-8")
        csv_entry = project.add_dataset(csv_path, dataset_id="plain")
        assert csv_entry.source_sheet is None
    finally:
        project.close()

    # Provenance survives a manifest reload.
    reopened = Project.open(tmp_path / "proj")
    try:
        assert reopened.dataset_entry("by_name").source_sheet == "Sales"
        assert reopened.dataset_entry("plain").source_sheet is None
    finally:
        reopened.close()


def test_project_workbook_and_upload_record_sheets(tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    project = Project.create(tmp_path / "proj")
    try:
        entries = project.add_excel_workbook(path)
        assert {entry.id: entry.source_sheet for entry in entries} == {
            "book__README": "README",
            "book__Sales": "Sales",
            "book__Regions": "Regions",
        }
        uploaded = project.add_dataset_bytes(
            path.read_bytes(), "book.xlsx", dataset_id="uploaded", sheet_name="Regions"
        )
        assert not isinstance(uploaded, list)
        assert uploaded.source_sheet == "Regions"
    finally:
        project.close()


def test_api_describe_upload_and_sheet_provenance(tmp_path: Path) -> None:
    path = make_workbook(tmp_path)
    root = tmp_path / "ApiProj"
    assert cli_main.main(["init", str(root), "--name", "Demo"]) == 0
    client = TestClient(create_app(root))

    described = client.post(
        "/api/v1/datasets/describe-upload",
        params={"filename": "book.xlsx"},
        content=path.read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert described.status_code == 200
    payload = described.json()
    assert payload["sheets"] == ["README", "Sales", "Regions"]
    assert payload["sheet_count"] == 3
    # The temporary server path is never exposed; the client filename is.
    assert payload["path"] == "book.xlsx"
    assert ".describe-" not in payload["path"]

    empty = client.post(
        "/api/v1/datasets/describe-upload",
        params={"filename": "book.xlsx"},
        content=b"",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert empty.status_code == 400

    uploaded = client.post(
        "/api/v1/datasets",
        params={"filename": "book.xlsx", "dataset_id": "just_sales", "sheet": "Sales"},
        content=path.read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert uploaded.status_code == 201
    assert uploaded.json()["source_sheet"] == "Sales"

    listed = client.get("/api/v1/datasets")
    by_id = {item["id"]: item for item in listed.json()}
    assert by_id["just_sales"]["source_sheet"] == "Sales"


def test_cli_datasets_shows_source_sheet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_workbook(tmp_path)
    root = tmp_path / "Demo"
    assert cli_main.main(["init", str(root), "--name", "Demo"]) == 0
    capsys.readouterr()  # discard the init banner before the JSON output
    assert (
        cli_main.main(
            [
                "add-dataset",
                str(root),
                str(path),
                "--id",
                "sales_only",
                "--sheet",
                "Sales",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["source_sheet"] == "Sales"

    assert cli_main.main(["datasets", str(root)]) == 0
    table = capsys.readouterr().out
    assert "sheet" in table.splitlines()[0]
    assert "Sales" in table

    assert cli_main.main(["datasets", str(root), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["source_sheet"] == "Sales"
