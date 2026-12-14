"""Experiment registry and leaderboard.

Every run is a JSON document under ``experiments/`` in the project. The record keeps the
spec, the metrics, the model, permutation importance and the reference profile used by
monitoring, so an experiment can be reproduced, ranked and watched without re-reading
the data.
"""

from __future__ import annotations

import builtins
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..kernel.provenance import utc_now_iso
from ..project.manifest import safe_project_path
from .models import is_lower_better
from .spec import (
    METRICS,
    PRIMARY_METRIC,
    TASK_TYPES,
    ExperimentError,
    ExperimentSpec,
)

if TYPE_CHECKING:
    from ..project.store import Project

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def slugify(value: str) -> str:
    """A filesystem-safe identifier fragment."""

    candidate = re.sub(r"[^a-z0-9]+", "-", str(value).casefold()).strip("-")
    return candidate[:64] or "experiment"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.stem}-", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


@dataclass(frozen=True, slots=True)
class ExperimentRecord:
    """One completed experiment run."""

    id: str
    spec: ExperimentSpec
    metrics: dict[str, float]
    train_rows: int
    test_rows: int
    fingerprint: str
    created_at: str = field(default_factory=utc_now_iso)
    importance: tuple[dict[str, Any], ...] = ()
    profile: dict[str, Any] = field(default_factory=dict)
    model: dict[str, Any] = field(default_factory=dict)
    metric_std: dict[str, float] = field(default_factory=dict)
    folds: tuple[dict[str, Any], ...] = ()
    confusion: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _ID_PATTERN.match(str(self.id)):
            raise ExperimentError(f"Invalid experiment id: {self.id!r}.")
        if not isinstance(self.spec, ExperimentSpec):
            raise ExperimentError("ExperimentRecord needs an ExperimentSpec.")
        if not isinstance(self.metrics, dict) or not self.metrics:
            raise ExperimentError("ExperimentRecord needs at least one metric.")
        cleaned: dict[str, float] = {}
        for name, value in self.metrics.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ExperimentError(f"Metric {name!r} must be a number.")
            cleaned[str(name)] = float(value)
        object.__setattr__(self, "metrics", cleaned)
        if self.spec.primary_metric not in cleaned:
            raise ExperimentError(
                f"Experiment is missing its primary metric "
                f"{self.spec.primary_metric!r}."
            )
        for label, value in (("train_rows", self.train_rows), ("test_rows", self.test_rows)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ExperimentError(f"ExperimentRecord {label} must be a non-negative int.")
        if self.train_rows + self.test_rows == 0:
            raise ExperimentError("ExperimentRecord has no rows.")
        importance = tuple(dict(item) for item in self.importance)
        object.__setattr__(self, "importance", importance)
        spreads: dict[str, float] = {}
        for name, value in (self.metric_std or {}).items():
            if name not in cleaned:
                raise ExperimentError(
                    f"Metric spread {name!r} has no matching metric."
                )
            spreads[str(name)] = float(value)
        object.__setattr__(self, "metric_std", spreads)
        object.__setattr__(self, "folds", tuple(dict(item) for item in self.folds))

    # -- convenience -------------------------------------------------------

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def task(self) -> str:
        return self.spec.task

    @property
    def metric(self) -> str:
        return self.spec.primary_metric

    @property
    def score(self) -> float:
        return float(self.metrics[self.metric])

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "task": self.task,
            "target": self.spec.target,
            "dataset": self.spec.dataset,
            "metric": self.metric,
            "score": self.score,
            "metrics": dict(self.metrics),
            "metric_std": dict(self.metric_std),
            "cv_folds": self.spec.cv_folds,
            "features": list(self.spec.features),
            "train_rows": self.train_rows,
            "test_rows": self.test_rows,
            "created_at": self.created_at,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "spec": self.spec.to_dict(),
            "metrics": dict(self.metrics),
            "train_rows": self.train_rows,
            "test_rows": self.test_rows,
            "fingerprint": self.fingerprint,
            "created_at": self.created_at,
            "importance": [dict(item) for item in self.importance],
            "profile": self.profile,
            "model": self.model,
            "metric_std": dict(self.metric_std),
            "folds": [dict(item) for item in self.folds],
            "confusion": self.confusion,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ExperimentRecord:
        if not isinstance(payload, dict):
            raise ExperimentError("An experiment record must be an object.")
        return cls(
            id=str(payload.get("id", "")),
            spec=ExperimentSpec.from_dict(payload.get("spec", {})),
            metrics=payload.get("metrics", {}),
            train_rows=payload.get("train_rows", 0),
            test_rows=payload.get("test_rows", 0),
            fingerprint=str(payload.get("fingerprint", "")),
            created_at=str(payload.get("created_at") or utc_now_iso()),
            importance=tuple(payload.get("importance", [])),
            profile=payload.get("profile", {}),
            model=payload.get("model", {}),
            metric_std=payload.get("metric_std", {}),
            folds=tuple(payload.get("folds", [])),
            confusion=payload.get("confusion", {}),
        )


class ExperimentStore:
    """Read and write experiment records beneath one project folder."""

    def __init__(self, project: Project) -> None:
        self.project = project
        self.directory = project.root / "experiments"
        self.last_errors: list[str] = []

    # -- files -------------------------------------------------------------

    def _path(self, experiment_id: str) -> Path:
        if not _ID_PATTERN.match(str(experiment_id)):
            raise ExperimentError(f"Invalid experiment id: {experiment_id!r}.")
        return safe_project_path(
            self.project.root, f"experiments/{experiment_id}.json"
        )

    def save(self, record: ExperimentRecord) -> ExperimentRecord:
        if not isinstance(record, ExperimentRecord):
            raise TypeError("save expects an ExperimentRecord.")
        path = self._path(record.id)
        _atomic_write_text(
            path, json.dumps(record.to_dict(), indent=2, ensure_ascii=False) + "\n"
        )
        return record

    def get(self, experiment_id: str) -> ExperimentRecord:
        path = self._path(experiment_id)
        if not path.is_file():
            raise KeyError(f"Experiment {experiment_id!r} does not exist.")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ExperimentError(
                f"Experiment {experiment_id!r} is not valid JSON: {exc}"
            ) from exc
        record = ExperimentRecord.from_dict(payload)
        if record.id != experiment_id:
            raise ExperimentError(
                f"Experiment file {path.name!r} declares id {record.id!r}."
            )
        return record

    def list(self) -> list[ExperimentRecord]:
        self.last_errors = []
        if not self.directory.is_dir():
            return []
        records: list[ExperimentRecord] = []
        for path in sorted(self.directory.glob("*.json")):
            if path.name.endswith(".monitor.json"):
                continue
            try:
                records.append(ExperimentRecord.from_dict(
                    json.loads(path.read_text(encoding="utf-8"))
                ))
            except (ValueError, TypeError, KeyError) as exc:
                self.last_errors.append(f"{path.name}: {exc}")
        records.sort(key=lambda item: (item.created_at, item.id), reverse=True)
        return records

    def summaries(self) -> builtins.list[dict[str, Any]]:
        return [record.summary() for record in self.list()]

    def remove(self, experiment_id: str) -> None:
        path = self._path(experiment_id)
        if not path.is_file():
            raise KeyError(f"Experiment {experiment_id!r} does not exist.")
        path.unlink()
        monitor = self._path(f"{experiment_id}.monitor")
        monitor.unlink(missing_ok=True)

    # -- monitoring --------------------------------------------------------

    def save_monitor(self, experiment_id: str, report: dict[str, Any]) -> Path:
        path = self._path(f"{experiment_id}.monitor")
        _atomic_write_text(
            path, json.dumps(report, indent=2, ensure_ascii=False) + "\n"
        )
        return path

    def load_monitor(self, experiment_id: str) -> dict[str, Any] | None:
        path = self._path(f"{experiment_id}.monitor")
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    # -- leaderboard -------------------------------------------------------

    def leaderboard(
        self,
        *,
        task: str | None = None,
        metric: str | None = None,
        limit: int | None = None,
    ) -> builtins.list[dict[str, Any]]:
        """Rank experiments for one task/metric, best first."""

        if task is not None and task not in TASK_TYPES:
            raise ExperimentError(f"Unknown task: {task!r}.")
        records = self.list()
        if not records:
            return []
        if task is None and metric is None:
            task = records[0].task
        if metric is None:
            if task is None:
                for candidate, names in METRICS.items():
                    if all(record.metric in names for record in records):
                        task, metric = candidate, records[0].metric
                        break
            else:
                metric = PRIMARY_METRIC[task]
        if metric is not None:
            known = any(metric in names for names in METRICS.values())
            if not known:
                raise ExperimentError(f"Unknown metric: {metric!r}.")
            if task is None:
                task = next(name for name, names in METRICS.items() if metric in names)
        assert task is not None and metric is not None
        selected = [
            record
            for record in records
            if record.task == task and record.metric == metric and metric in record.metrics
        ]
        selected.sort(
            key=lambda record: record.metrics[metric],
            reverse=not is_lower_better(metric),
        )
        if limit is not None:
            if limit < 1:
                raise ExperimentError("Leaderboard limit must be positive.")
            selected = selected[:limit]
        return [
            {**record.summary(), "rank": index + 1}
            for index, record in enumerate(selected)
        ]


__all__ = ["ExperimentRecord", "ExperimentStore", "slugify"]
