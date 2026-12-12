"""Tests for portable project bundles (publish / verify / import)."""

from __future__ import annotations

import importlib
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from data_studio.api.app import create_app
from data_studio.formats import FormatRule, load_formats, save_formats
from data_studio.io.sniff import CsvOptions
from data_studio.pipeline import make_step
from data_studio.project.store import Project
from data_studio.publish import (
    BUNDLE_FORMAT,
    BUNDLE_METADATA,
    BUNDLE_VERSION,
    PublishError,
    import_bundle,
    publish_project,
    verify_bundle,
)

cli_main = importlib.import_module("data_studio.cli.main")

CSV_TEXT = "region,amount\nNorth,10\nSouth,20\nNorth,15\nSouth,5\n"


@pytest.fixture
def project(tmp_path: Path) -> Project:
    instance = Project.create(tmp_path / "Source", "Shareable")
    source = tmp_path / "sales.csv"
    source.write_text(CSV_TEXT, encoding="utf-8")
    instance.add_dataset(source, dataset_id="sales", csv_options=CsvOptions(header=True))
    pipeline = instance.load_pipeline()
    instance.add_step(pipeline, make_step("trim_text", {"columns": ["region"]}))
    save_formats(instance, "sales", [FormatRule("amount", "data_bars")])
    try:
        yield instance
    finally:
        instance.close()


def test_publish_zip_and_verify(project: Project, tmp_path: Path) -> None:
    destination = tmp_path / "bundle.zip"
    result = publish_project(project, destination)
    assert destination.is_file()
    assert result.files == 4
    assert result.bytes > 0
    paths = {entry.path for entry in result.entries}
    assert paths == {
        "project.json",
        "datasets/sales.parquet",
        "steps/pipeline.json",
        "formats/sales.json",
    }
    report = verify_bundle(destination)
    assert report["ok"] is True
    assert report["problems"] == []
    assert report["project"]["name"] == "Shareable"
    assert report["files"] == 4


def test_publish_folder_and_verify(project: Project, tmp_path: Path) -> None:
    destination = tmp_path / "bundle"
    publish_project(project, destination)
    assert (destination / BUNDLE_METADATA).is_file()
    assert (destination / "README.md").is_file()
    assert "bundle-verify" in (destination / "README.md").read_text(encoding="utf-8")
    assert verify_bundle(destination)["ok"] is True


def test_publish_can_skip_datasets(project: Project, tmp_path: Path) -> None:
    result = publish_project(project, tmp_path / "bundle.zip", include_datasets=False)
    assert all(not entry.path.startswith("datasets/") for entry in result.entries)
    assert verify_bundle(result.destination)["ok"] is True


def test_publish_rejects_destination_inside_project(
    project: Project,
) -> None:
    with pytest.raises(PublishError, match="outside the project"):
        publish_project(project, project.root / "bundle.zip")


def test_publish_refuses_existing_unless_overwrite(
    project: Project, tmp_path: Path
) -> None:
    destination = tmp_path / "bundle.zip"
    publish_project(project, destination)
    with pytest.raises(FileExistsError, match="already exists"):
        publish_project(project, destination)
    publish_project(project, destination, overwrite=True)
    assert verify_bundle(destination)["ok"] is True


def test_verify_detects_tampering(project: Project, tmp_path: Path) -> None:
    destination = tmp_path / "bundle"
    publish_project(project, destination)
    dataset = destination / "datasets" / "sales.parquet"
    dataset.write_bytes(b"\0" * dataset.stat().st_size)  # same size, wrong content
    report = verify_bundle(destination)
    assert report["ok"] is False
    assert any("checksum mismatch" in problem for problem in report["problems"])

    (destination / "steps" / "pipeline.json").unlink()
    report = verify_bundle(destination)
    assert any("missing" in problem for problem in report["problems"])


def test_verify_reports_missing_metadata(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    report = verify_bundle(empty)
    assert report["ok"] is False
    assert BUNDLE_METADATA in report["problems"][0]


def test_verify_rejects_escaping_entry(tmp_path: Path) -> None:
    bundle = tmp_path / "evil.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr(
            BUNDLE_METADATA,
            json.dumps(
                {
                    "format": BUNDLE_FORMAT,
                    "version": BUNDLE_VERSION,
                    "entries": [{"path": "../evil.txt", "size": 1, "sha256": "0" * 64}],
                }
            ),
        )
    report = verify_bundle(bundle)
    assert report["ok"] is False
    assert "entry 0" in report["problems"][0]
    with pytest.raises(PublishError, match="not valid"):
        import_bundle(bundle, tmp_path / "nope")
    assert not (tmp_path / "nope").exists()


def test_import_roundtrip(project: Project, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle.zip"
    publish_project(project, bundle)
    destination = tmp_path / "imported"
    result = import_bundle(bundle, destination)
    assert result["files"] == 4
    assert result["project"]["name"] == "Shareable"
    imported = Project.open(destination)
    try:
        assert imported.verify(check_checksums=True) == []
        assert imported.count("sales") == 4
        assert len(imported.load_pipeline().steps) == 1
        assert load_formats(imported, "sales")[0].kind == "data_bars"
    finally:
        imported.close()


def test_import_refuses_existing_and_overwrites(
    project: Project, tmp_path: Path
) -> None:
    bundle = tmp_path / "bundle.zip"
    publish_project(project, bundle)
    destination = tmp_path / "imported"
    destination.mkdir()
    with pytest.raises(FileExistsError, match="already exists"):
        import_bundle(bundle, destination)
    import_bundle(bundle, destination, overwrite=True)
    assert (destination / "project.json").is_file()


def test_cli_publish_verify_import(
    project: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = tmp_path / "cli-bundle.zip"
    root = str(project.root)
    assert cli_main.main(["publish", root, str(bundle)]) == 0
    assert "Published" in capsys.readouterr().out
    assert cli_main.main(["bundle-verify", str(bundle), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    destination = tmp_path / "cli-imported"
    assert cli_main.main(["bundle-import", str(bundle), str(destination)]) == 0
    assert "Imported 4 file(s)" in capsys.readouterr().out
    assert (destination / "project.json").is_file()


def test_cli_verify_fails_on_a_broken_bundle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "broken.zip"
    broken.write_bytes(b"not a zip")
    assert cli_main.main(["bundle-verify", str(broken)]) == 1
    assert "PROBLEMS" in capsys.readouterr().out


def test_api_publish_verify_import(project: Project, tmp_path: Path) -> None:
    client = TestClient(create_app(project_root=project.root))
    bundle = tmp_path / "api-bundle.zip"
    published = client.post(
        "/api/v1/publish", json={"destination": str(bundle)}
    )
    assert published.status_code == 200, published.text
    assert published.json()["files"] == 4

    verified = client.post("/api/v1/publish/verify", json={"bundle": str(bundle)})
    assert verified.status_code == 200
    assert verified.json()["ok"] is True

    destination = tmp_path / "api-imported"
    imported = client.post(
        "/api/v1/publish/import",
        json={"bundle": str(bundle), "destination": str(destination)},
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["files"] == 4
    assert (destination / "project.json").is_file()


def test_api_publish_requires_absolute_paths(project: Project) -> None:
    client = TestClient(create_app(project_root=project.root))
    response = client.post("/api/v1/publish", json={"destination": "relative.zip"})
    assert response.status_code == 400
    assert "absolute" in response.json()["detail"]
