"""Tests for the plugin API (entry-point discovery for every extension point)."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from data_studio.analysis import build_registry as build_analysis_registry
from data_studio.analysis.registry import AnalysisDefinition
from data_studio.api.app import create_app
from data_studio.engine.duckdb_engine import DuckDBEngine, DuckDBTable
from data_studio.io.readers import (
    SourceReader,
    describe_source,
    read_source,
)
from data_studio.io.writers import DataWriter, write_table
from data_studio.kernel.chart_render import ChartRenderer, ChartRenderError, render_chart
from data_studio.kernel.spec import ChartSpec
from data_studio.plugins import (
    ANALYSIS_GROUP,
    CHART_GROUP,
    PLUGIN_GROUPS,
    SOURCE_GROUP,
    STEP_GROUP,
    TARGET_GROUP,
    PluginInfo,
    PluginManager,
    load_plugins,
)
from data_studio.steps import build_registry
from data_studio.steps.registry import StepContext, StepDefinition, StepParam

cli_main = importlib.import_module("data_studio.cli.main")


def _echo(context: StepContext, table: DuckDBTable, params: dict[str, Any]) -> DuckDBTable:
    del context, params
    return table


def _step(name: str = "plugin_echo") -> StepDefinition:
    return StepDefinition(
        name=name,
        title="Plugin echo",
        category="Plugin",
        description="Return the input unchanged.",
        compile=_echo,
        params=(StepParam("column", kind="column"),),
    )


def _analysis(name: str = "plugin_summary") -> AnalysisDefinition:
    return AnalysisDefinition(
        name=name,
        title="Plugin summary",
        category="Plugin",
        description="A placeholder plugin analysis.",
        run=lambda context, params: None,  # registration never executes it
    )


class FakeEntryPoint:
    def __init__(self, name: str, group: str, target: Any, value: str = "") -> None:
        self.name = name
        self.group = group
        self.value = value or f"{group}:{name}"
        self._target = target

    def load(self) -> Any:
        if isinstance(self._target, BaseException):
            raise self._target
        return self._target


@pytest.fixture
def manager() -> PluginManager:
    return PluginManager(
        step_registry=build_registry(),
        analysis_registry=build_analysis_registry(),
        source_registry={},
        target_registry={},
        chart_registry={},
    )


def test_step_entry_point_is_registered(manager: PluginManager) -> None:
    entry = FakeEntryPoint("echo", STEP_GROUP, _step())
    infos = manager.load([entry])
    assert [info.loaded for info in infos] == [True]
    assert "plugin_echo" in manager.step_registry
    catalog = manager.step_registry.catalog()
    assert any(item["name"] == "plugin_echo" for item in catalog)
    assert manager.catalog()["registered"]["steps"] == len(manager.step_registry)


def test_analysis_entry_point_is_registered(manager: PluginManager) -> None:
    manager.load([FakeEntryPoint("summary", ANALYSIS_GROUP, _analysis())])
    assert "plugin_summary" in manager.analysis_registry
    assert manager.catalog()["plugins"][0]["kind"] == "analysis"


def test_factory_and_bundled_attributes_are_supported(manager: PluginManager) -> None:
    class Bundle:
        STEPS = (_step("from_bundle"),)

        ANALYSES = (_analysis("bundle_summary"),)

    manager.load(
        [
            FakeEntryPoint("factory", STEP_GROUP, lambda: [_step("from_factory")]),
            FakeEntryPoint("bundle", STEP_GROUP, Bundle()),
            FakeEntryPoint("bundle-analysis", ANALYSIS_GROUP, Bundle()),
        ]
    )
    assert "from_factory" in manager.step_registry
    assert "from_bundle" in manager.step_registry
    assert "bundle_summary" in manager.analysis_registry


def test_broken_plugin_is_recorded_not_raised(manager: PluginManager) -> None:
    import_error = FakeEntryPoint("broken", STEP_GROUP, RuntimeError("boom"))
    wrong_type = FakeEntryPoint("wrong", STEP_GROUP, "not a definition")
    manager.load([import_error, wrong_type])
    assert manager.errors[0] == "boom"
    assert "definitions, not strings" in manager.errors[1]
    infos = manager.catalog()["plugins"]
    assert all(info["loaded"] is False for info in infos)
    # The registries still hold every built-in step.
    assert "plugin_echo" not in manager.step_registry


def test_loading_twice_is_idempotent(manager: PluginManager) -> None:
    entries = [FakeEntryPoint("echo", STEP_GROUP, _step())]
    manager.load(entries)
    manager.load(entries)
    assert len(manager.infos) == 1


def test_duplicate_definition_name_is_recorded(manager: PluginManager) -> None:
    manager.load([FakeEntryPoint("first", STEP_GROUP, _step("same"))])
    manager.load([FakeEntryPoint("second", STEP_GROUP, _step("same"))])
    assert manager.infos[0].loaded is True
    assert manager.infos[1].loaded is False
    assert "already registered" in (manager.infos[1].error or "")


def test_plugin_info_validates_input() -> None:
    with pytest.raises(ValueError, match="kind"):
        PluginInfo("x", "widget", "src")
    with pytest.raises(ValueError, match="name"):
        PluginInfo(" ", "step", "src")


def test_load_plugins_with_explicit_registries() -> None:
    steps = build_registry()
    analyses = build_analysis_registry()
    manager = load_plugins(
        step_registry=steps,
        analysis_registry=analyses,
        entry_points=[FakeEntryPoint("echo", STEP_GROUP, _step())],
    )
    assert "plugin_echo" in steps
    assert manager.catalog()["errors"] == []


def test_cli_plugins_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli_main.main(["plugins", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["groups"] == list(PLUGIN_GROUPS)
    assert "plugins" in payload and "registered" in payload


def test_api_plugins_endpoint() -> None:
    client = TestClient(create_app())
    response = client.get("/api/v1/plugins")
    assert response.status_code == 200
    payload = response.json()
    assert payload["groups"] == list(PLUGIN_GROUPS)
    assert payload["registered"]["steps"] >= 25
    assert payload["registered"]["analyses"] >= 5
    assert set(payload["registered"]) == {
        "steps",
        "analyses",
        "sources",
        "targets",
        "charts",
    }


def test_source_plugin_reads_and_describes(
    manager: PluginManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("data_studio.io.readers.SOURCE_READERS", manager.source_registry)

    def read_pipe(engine: DuckDBEngine, path: Path, name: str) -> DuckDBTable:
        return engine.from_csv(path, name=name, header=True, delimiter="|")

    reader = SourceReader(name="pipe", suffixes=(".pipe",), read=read_pipe)
    manager.load([FakeEntryPoint("pipe", SOURCE_GROUP, reader)])
    assert manager.source_registry["pipe"] is reader

    source = tmp_path / "table.pipe"
    source.write_text("a|b\n1|2\n3|4\n", encoding="utf-8")
    engine = DuckDBEngine()
    try:
        table = read_source(engine, source)
        assert table.preview().rows == ((1, 2), (3, 4))
        described = describe_source(source)
        assert described["format"] == "pipe"
        assert described["plugin"] is True
    finally:
        engine.close()


def test_target_plugin_writes(
    manager: PluginManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pandas as pd

    monkeypatch.setattr("data_studio.io.writers.WRITERS", manager.target_registry)

    def write_log(engine: DuckDBEngine, table: DuckDBTable, path: Path) -> None:
        del engine
        path.write_text(
            table.to_pandas().to_csv(index=False), encoding="utf-8", newline=""
        )

    writer = DataWriter(name="log", suffixes=(".log",), write=write_log)
    manager.load([FakeEntryPoint("log", TARGET_GROUP, writer)])
    engine = DuckDBEngine()
    try:
        table = engine.from_pandas(pd.DataFrame({"a": [1, 2]}), name="t")
        destination = write_table(engine, table, tmp_path / "out.log")
        assert destination.read_text(encoding="utf-8").splitlines() == ["a", "1", "2"]
        with pytest.raises(FileExistsError):
            write_table(engine, table, destination, overwrite=False)
    finally:
        engine.close()


def test_chart_plugin_renders(
    manager: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "data_studio.kernel.chart_render.CHART_RENDERERS", manager.chart_registry
    )

    def render_spark(chart: ChartSpec, *, width: int, height: int, theme: str) -> str:
        del theme
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
            f'height="{height}"><text>{chart.title}</text></svg>'
        )

    def render_broken(chart: ChartSpec, **_: Any) -> str:
        del chart
        return "not svg"

    manager.load(
        [
            FakeEntryPoint("spark", CHART_GROUP, ChartRenderer("sparkline", render_spark)),
            FakeEntryPoint("broken", CHART_GROUP, ChartRenderer("broken", render_broken)),
        ]
    )
    svg = render_chart(
        ChartSpec(chart_type="custom", title="Trend", options={"renderer": "sparkline"})
    )
    assert "<text>Trend</text>" in svg
    with pytest.raises(ChartRenderError, match=r"options\.renderer"):
        render_chart(ChartSpec(chart_type="custom", title="No renderer"))
    with pytest.raises(ChartRenderError, match="did not return an SVG"):
        render_chart(
            ChartSpec(
                chart_type="custom", title="Bad", options={"renderer": "broken"}
            )
        )
