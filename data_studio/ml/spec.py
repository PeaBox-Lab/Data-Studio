"""Experiment contract for the ML slice of Phase 5.

An experiment is a *specification*, not a script: a task (regression or
classification), a target column, optional feature columns, a deterministic split and
the hyper-parameters of the built-in trainers. The spec validates itself before any data
is touched, serialises to plain JSON (so experiments are project artifacts) and carries
no SQL or Python.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

TASK_REGRESSION = "regression"
TASK_CLASSIFICATION = "classification"
TASK_TYPES = (TASK_REGRESSION, TASK_CLASSIFICATION)

METRICS: dict[str, tuple[str, ...]] = {
    TASK_REGRESSION: ("rmse", "mae", "r2"),
    TASK_CLASSIFICATION: ("accuracy", "f1_macro", "roc_auc", "log_loss"),
}

#: The metric a leaderboard sorts by when none is requested.
PRIMARY_METRIC = {TASK_REGRESSION: "rmse", TASK_CLASSIFICATION: "accuracy"}

#: Metrics where lower is better.
LOWER_IS_BETTER = frozenset({"rmse", "mae", "log_loss"})

_SPEC_KEYS = {
    "name",
    "task",
    "target",
    "features",
    "dataset",
    "use_pipeline",
    "test_fraction",
    "seed",
    "metric",
    "ridge",
    "l2",
    "learning_rate",
    "iterations",
    "max_categories",
    "cv_folds",
}


class ExperimentError(ValueError):
    """An experiment specification, dataset or model was invalid."""


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExperimentError(f"Experiment {label} must be a non-empty string.")
    return value.strip()


def _feature_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [part for part in value.split(",")]
    if not isinstance(value, Sequence) or isinstance(value, (bytes, str)):
        raise ExperimentError("Experiment 'features' must be a list of column names.")
    features = tuple(str(item).strip() for item in value if str(item).strip())
    if len(set(features)) != len(features):
        raise ExperimentError("Experiment 'features' contains duplicates.")
    return features


@dataclass(frozen=True, slots=True)
class ExperimentSpec:
    """A reproducible experiment definition."""

    name: str
    target: str
    task: str = TASK_REGRESSION
    features: tuple[str, ...] = ()
    dataset: str | None = None
    use_pipeline: bool = True
    test_fraction: float = 0.25
    seed: int = 42
    metric: str | None = None
    ridge: float = 1e-3
    l2: float = 1e-3
    learning_rate: float = 0.5
    iterations: int = 400
    max_categories: int = 20
    cv_folds: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _text(self.name, "name"))
        object.__setattr__(self, "target", _text(self.target, "target"))
        task = _text(self.task, "task").casefold()
        if task not in TASK_TYPES:
            raise ExperimentError(f"Experiment 'task' must be one of: {', '.join(TASK_TYPES)}.")
        object.__setattr__(self, "task", task)

        features = _feature_tuple(self.features)
        if self.target in features:
            raise ExperimentError("Experiment 'features' must not include the target.")
        object.__setattr__(self, "features", features)

        dataset = self.dataset
        if dataset is not None:
            dataset = _text(dataset, "dataset")
        object.__setattr__(self, "dataset", dataset)

        if not isinstance(self.use_pipeline, bool):
            raise ExperimentError("Experiment 'use_pipeline' must be true or false.")

        fraction = float(self.test_fraction)
        if not 0.05 <= fraction <= 0.9:
            raise ExperimentError(
                "Experiment 'test_fraction' must be between 0.05 and 0.9."
            )
        object.__setattr__(self, "test_fraction", fraction)

        if isinstance(self.seed, bool) or not isinstance(self.seed, int) or self.seed < 0:
            raise ExperimentError("Experiment 'seed' must be a non-negative integer.")

        metric = self.metric
        if metric is not None:
            metric = _text(metric, "metric")
            if metric not in METRICS[task]:
                raise ExperimentError(
                    f"Experiment 'metric' must be one of: {', '.join(METRICS[task])}."
                )
        object.__setattr__(self, "metric", metric)

        for label in ("ridge", "l2"):
            value = getattr(self, label)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ExperimentError(f"Experiment {label!r} must be a non-negative number.")
            object.__setattr__(self, label, float(value))
        rate = self.learning_rate
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not rate > 0:
            raise ExperimentError("Experiment 'learning_rate' must be a positive number.")
        object.__setattr__(self, "learning_rate", float(rate))
        if (
            isinstance(self.iterations, bool)
            or not isinstance(self.iterations, int)
            or self.iterations < 1
        ):
            raise ExperimentError("Experiment 'iterations' must be a positive integer.")
        if (
            isinstance(self.max_categories, bool)
            or not isinstance(self.max_categories, int)
            or self.max_categories < 1
        ):
            raise ExperimentError("Experiment 'max_categories' must be a positive integer.")
        if (
            isinstance(self.cv_folds, bool)
            or not isinstance(self.cv_folds, int)
            or (self.cv_folds != 0 and not 2 <= self.cv_folds <= 10)
        ):
            raise ExperimentError(
                "Experiment 'cv_folds' must be 0 (holdout) or between 2 and 10."
            )

    @property
    def primary_metric(self) -> str:
        return self.metric or PRIMARY_METRIC[self.task]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "task": self.task,
            "target": self.target,
            "features": list(self.features),
            "dataset": self.dataset,
            "use_pipeline": self.use_pipeline,
            "test_fraction": self.test_fraction,
            "seed": self.seed,
            "metric": self.metric,
            "ridge": self.ridge,
            "l2": self.l2,
            "learning_rate": self.learning_rate,
            "iterations": self.iterations,
            "max_categories": self.max_categories,
            "cv_folds": self.cv_folds,
            "primary_metric": self.primary_metric,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ExperimentSpec:
        if not isinstance(payload, Mapping):
            raise ExperimentError("An experiment specification must be an object.")
        unknown = sorted(set(payload) - _SPEC_KEYS - {"primary_metric"})
        if unknown:
            raise ExperimentError(
                f"Unknown experiment key(s): {', '.join(unknown)}."
            )
        return cls(
            name=payload.get("name", ""),
            target=payload.get("target", ""),
            task=payload.get("task", TASK_REGRESSION),
            features=payload.get("features") or (),
            dataset=payload.get("dataset"),
            use_pipeline=payload.get("use_pipeline", True),
            test_fraction=payload.get("test_fraction", 0.25),
            seed=payload.get("seed", 42),
            metric=payload.get("metric"),
            ridge=payload.get("ridge", 1e-3),
            l2=payload.get("l2", 1e-3),
            learning_rate=payload.get("learning_rate", 0.5),
            iterations=payload.get("iterations", 400),
            max_categories=payload.get("max_categories", 20),
            cv_folds=payload.get("cv_folds", 0),
        )


__all__ = [
    "LOWER_IS_BETTER",
    "METRICS",
    "PRIMARY_METRIC",
    "TASK_CLASSIFICATION",
    "TASK_REGRESSION",
    "TASK_TYPES",
    "ExperimentError",
    "ExperimentSpec",
]
