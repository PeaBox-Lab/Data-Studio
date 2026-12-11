"""Tests for the plugin API (entry-point discovery for steps and analyses)."""

from __future__ import annotations

import importlib
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from data_studio.analysis import build_registry as build_analysis_registry
from data_studio.analysis.registry import AnalysisDefinition
from data_studio.api.app import create_app
from data_studio.engine.duckdb_engine import DuckDBTable
from data_studio.plugins import (
    ANALYSIS_GROUP,
    STEP_GROUP,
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
        PluginInfo("x", "chart", "src")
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
    assert payload["groups"] == [STEP_GROUP, ANALYSIS_GROUP]
    assert "plugins" in payload and "registered" in payload


def test_api_plugins_endpoint() -> None:
    client = TestClient(create_app())
    response = client.get("/api/v1/plugins")
    assert response.status_code == 200
    payload = response.json()
    assert payload["groups"] == [STEP_GROUP, ANALYSIS_GROUP]
    assert payload["registered"]["steps"] >= 25
    assert payload["registered"]["analyses"] >= 5
