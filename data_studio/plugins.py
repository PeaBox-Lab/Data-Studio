"""Plugin API for steps and analyses.

Third-party packages extend Data Studio by advertising entry points in one of two
groups:

* ``data_studio.steps`` -- a :class:`~data_studio.steps.registry.StepDefinition`
* ``data_studio.analyses`` -- an :class:`~data_studio.analysis.registry.AnalysisDefinition`

An entry point may resolve to a single definition, a sequence of definitions, a
registry-like object with ``STEPS``/``ANALYSES`` attributes, or a zero-argument factory
returning any of those. Plugins are loaded explicitly (the CLI and the HTTP app do it at
startup) and a broken plugin is recorded, never raised: one bad package must not stop the
application from opening.

The module is deliberately dependency-free so plugin authors can test against it without
the desktop or web extras installed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import metadata
from typing import Any

from .analysis import DEFAULT_ANALYSIS_REGISTRY
from .analysis.registry import AnalysisDefinition, AnalysisRegistry
from .io.readers import SOURCE_READERS, SourceReader, register_source
from .io.writers import WRITERS, DataWriter, register_writer
from .kernel.chart_render import CHART_RENDERERS, ChartRenderer, register_chart_renderer
from .steps import DEFAULT_REGISTRY
from .steps.registry import StepDefinition, StepRegistry

STEP_GROUP = "data_studio.steps"
ANALYSIS_GROUP = "data_studio.analyses"
SOURCE_GROUP = "data_studio.sources"
TARGET_GROUP = "data_studio.targets"
CHART_GROUP = "data_studio.charts"
PLUGIN_GROUPS = (
    STEP_GROUP,
    ANALYSIS_GROUP,
    SOURCE_GROUP,
    TARGET_GROUP,
    CHART_GROUP,
)

KIND_STEP = "step"
KIND_ANALYSIS = "analysis"
KIND_SOURCE = "source"
KIND_TARGET = "target"
KIND_CHART = "chart"
KINDS = (KIND_STEP, KIND_ANALYSIS, KIND_SOURCE, KIND_TARGET, KIND_CHART)

_DEFINITION_TYPES: dict[str, type] = {
    KIND_STEP: StepDefinition,
    KIND_ANALYSIS: AnalysisDefinition,
    KIND_SOURCE: SourceReader,
    KIND_TARGET: DataWriter,
    KIND_CHART: ChartRenderer,
}
_BUNDLE_ATTRIBUTES = {
    KIND_STEP: "STEPS",
    KIND_ANALYSIS: "ANALYSES",
    KIND_SOURCE: "SOURCES",
    KIND_TARGET: "TARGETS",
    KIND_CHART: "CHARTS",
}


class PluginError(ValueError):
    """A plugin entry point could not be interpreted."""


@dataclass(frozen=True, slots=True)
class PluginInfo:
    """One entry point discovered while loading plugins."""

    name: str
    kind: str
    source: str
    loaded: bool = True
    error: str | None = None

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("PluginInfo name must not be empty.")
        if self.kind not in KINDS:
            raise ValueError(f"Unknown plugin kind: {self.kind!r}.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "source": self.source,
            "loaded": self.loaded,
            "error": self.error,
        }


def _select(entry_points: Any, group: str) -> list[Any]:
    """Return entry points for one group from any importlib.metadata shape."""

    if entry_points is None:
        entry_points = metadata.entry_points()
    if hasattr(entry_points, "select"):
        return list(entry_points.select(group=group))
    selected = []
    for item in entry_points:
        if getattr(item, "group", group) == group:
            selected.append(item)
    return selected


def _flatten(value: Any, kind: str, depth: int = 0) -> list[Any]:
    """Normalise whatever an entry point returned into a list of definitions."""

    if depth > 3:
        raise PluginError("Plugin value is nested too deeply.")
    expected = _DEFINITION_TYPES[kind]
    attribute = _BUNDLE_ATTRIBUTES[kind]
    if isinstance(value, expected):
        return [value]
    if isinstance(value, Mapping):
        raise PluginError("Plugin values must not be mappings; return definitions.")
    if isinstance(value, (str, bytes)):
        raise PluginError("Plugin values must be definitions, not strings.")
    if isinstance(value, (Sequence, Iterable)):
        definitions: list[Any] = []
        for item in value:
            definitions.extend(_flatten(item, kind, depth + 1))
        return definitions
    bundled = getattr(value, attribute, None)
    if bundled is not None:
        return _flatten(bundled, kind, depth + 1)
    if callable(value):
        return _flatten(value(), kind, depth + 1)
    raise PluginError(
        f"Entry point returned {type(value).__name__}; expected {expected.__name__}."
    )


@dataclass
class PluginManager:
    """Discover and register plugin-provided steps and analyses."""

    step_registry: StepRegistry = field(default_factory=lambda: DEFAULT_REGISTRY)
    analysis_registry: AnalysisRegistry = field(
        default_factory=lambda: DEFAULT_ANALYSIS_REGISTRY
    )
    source_registry: dict[str, SourceReader] = field(
        default_factory=lambda: SOURCE_READERS
    )
    target_registry: dict[str, DataWriter] = field(default_factory=lambda: WRITERS)
    chart_registry: dict[str, ChartRenderer] = field(
        default_factory=lambda: CHART_RENDERERS
    )
    infos: list[PluginInfo] = field(default_factory=list)
    _loaded_keys: set[tuple[str, str, str]] = field(default_factory=set, repr=False)
    _installed: list[Any] = field(default_factory=list, repr=False)

    @property
    def errors(self) -> list[str]:
        return [info.error for info in self.infos if info.error]

    def load(self, entry_points: Any = None) -> tuple[PluginInfo, ...]:
        """Import every plugin entry point once; never raises for a bad plugin."""

        if entry_points is not None:
            self._installed = entry_points
        discovered: list[PluginInfo] = []
        for group, kind, register in (
            (STEP_GROUP, KIND_STEP, self.step_registry.register),
            (ANALYSIS_GROUP, KIND_ANALYSIS, self.analysis_registry.register),
            (
                SOURCE_GROUP,
                KIND_SOURCE,
                lambda item: register_source(item, registry=self.source_registry),
            ),
            (
                TARGET_GROUP,
                KIND_TARGET,
                lambda item: register_writer(item, registry=self.target_registry),
            ),
            (
                CHART_GROUP,
                KIND_CHART,
                lambda item: register_chart_renderer(
                    item, registry=self.chart_registry
                ),
            ),
        ):
            for entry in _select(self._installed, group):
                name = str(getattr(entry, "name", "") or "plugin")
                value = str(getattr(entry, "value", "") or "")
                key = (group, name, value)
                if key in self._loaded_keys:
                    continue
                self._loaded_keys.add(key)
                info = self._load_one(name, kind, value, entry, register)
                self.infos.append(info)
                discovered.append(info)
        return tuple(discovered)

    def _load_one(
        self,
        name: str,
        kind: str,
        value: str,
        entry: Any,
        register: Any,
    ) -> PluginInfo:
        try:
            loaded = entry.load()
            definitions = _flatten(loaded, kind)
            if not definitions:
                raise PluginError("The entry point exposed no definitions.")
            for definition in definitions:
                register(definition)
        except Exception as exc:  # a broken plugin must not break the app
            return PluginInfo(
                name=name, kind=kind, source=value, loaded=False, error=str(exc)
            )
        return PluginInfo(name=name, kind=kind, source=value)

    def catalog(self) -> dict[str, Any]:
        return {
            "plugins": [info.to_dict() for info in self.infos],
            "errors": self.errors,
            "registered": {
                "steps": len(self.step_registry),
                "analyses": len(self.analysis_registry),
                "sources": len(self.source_registry),
                "targets": len(self.target_registry),
                "charts": len(self.chart_registry),
            },
            "groups": list(PLUGIN_GROUPS),
        }


_DEFAULT_MANAGER: PluginManager | None = None


def default_plugin_manager() -> PluginManager:
    """Return the process-wide manager bound to the default registries."""

    global _DEFAULT_MANAGER
    if _DEFAULT_MANAGER is None:
        _DEFAULT_MANAGER = PluginManager()
    return _DEFAULT_MANAGER


def load_plugins(
    *,
    step_registry: StepRegistry | None = None,
    analysis_registry: AnalysisRegistry | None = None,
    entry_points: Any = None,
) -> PluginManager:
    """Load installed plugins into the default (or supplied) registries."""

    if step_registry is None and analysis_registry is None:
        manager = default_plugin_manager()
        manager.load(entry_points)
        return manager
    manager = PluginManager(
        step_registry=step_registry or DEFAULT_REGISTRY,
        analysis_registry=analysis_registry or DEFAULT_ANALYSIS_REGISTRY,
    )
    manager.load(entry_points)
    return manager


__all__ = [
    "ANALYSIS_GROUP",
    "CHART_GROUP",
    "KINDS",
    "KIND_ANALYSIS",
    "KIND_CHART",
    "KIND_SOURCE",
    "KIND_STEP",
    "KIND_TARGET",
    "PLUGIN_GROUPS",
    "SOURCE_GROUP",
    "STEP_GROUP",
    "TARGET_GROUP",
    "PluginError",
    "PluginInfo",
    "PluginManager",
    "default_plugin_manager",
    "load_plugins",
]
