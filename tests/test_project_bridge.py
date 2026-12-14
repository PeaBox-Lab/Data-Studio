"""Desktop ↔ project bridge helpers and CLI formula-check."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pandas as pd
import pytest

from data_studio.project.store import Project
from data_studio.ui import core as ui_core

cli_main = importlib.import_module("data_studio.cli.main")


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    project = Project.create(root, name="Bridge demo")
    try:
        source = tmp_path / "sales.csv"
        source.write_text("id,amount\n1,10\n2,20\n", encoding="utf-8")
        project.add_dataset(source, dataset_id="sales")
    finally:
        project.close()
    return root


def test_list_and_load_project_dataset(project_root: Path) -> None:
    datasets = ui_core.list_project_datasets(project_root)
    assert [item["id"] for item in datasets] == ["sales"]
    frame = ui_core.load_project_dataset(project_root, "sales")
    assert frame.shape == (2, 2)
    assert list(frame.columns) == ["id", "amount"]


def test_save_frame_to_project(project_root: Path) -> None:
    edited = pd.DataFrame({"id": [1, 2, 3], "amount": [10.0, 20.0, 30.0]})
    final_id = ui_core.save_frame_to_project(project_root, edited, "sales")
    # Existing id is de-duplicated, not overwritten, by default.
    assert final_id == "sales_2"
    loaded = ui_core.load_project_dataset(project_root, final_id)
    assert len(loaded) == 3

    replaced = ui_core.save_frame_to_project(
        project_root, edited, "sales", replace=True
    )
    assert replaced == "sales"
    assert len(ui_core.load_project_dataset(project_root, "sales")) == 3


def test_bridge_rejects_non_project_folder(tmp_path: Path) -> None:
    from data_studio.project.store import ProjectError

    with pytest.raises(ProjectError):
        ui_core.list_project_datasets(tmp_path)


def test_cli_formula_check(
    project_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        cli_main.main(
            [
                "formula-check",
                str(project_root),
                "--raw",
                "--expression",
                "amount * 1.2",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["type"] == "DOUBLE"
    assert payload["sample"][0] == pytest.approx(12.0)

    assert (
        cli_main.main(
            [
                "formula-check",
                str(project_root),
                "--raw",
                "--expression",
                "no_such_fn(amount)",
            ]
        )
        == 1
    )
