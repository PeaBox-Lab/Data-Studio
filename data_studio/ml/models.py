"""Built-in trainers and metrics.

Two deterministic, numpy-only learners keep the ML contract usable without the
``ml`` extra: ridge linear regression (closed form) and multinomial logistic
regression (softmax gradient descent). They are deliberately small, but they are real
models -- and the same :class:`TrainedModel` interface is what a plugin trainer returns.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from .features import DesignMatrix
from .spec import (
    LOWER_IS_BETTER,
    TASK_CLASSIFICATION,
    TASK_REGRESSION,
    ExperimentError,
    ExperimentSpec,
)

MODEL_REGISTRY: dict[str, Callable[..., TrainedModel]] = {}


@dataclass(frozen=True, slots=True)
class TrainedModel:
    """A fitted model: linear weights plus class labels for classifiers."""

    task: str
    weights: np.ndarray
    classes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.task not in {TASK_REGRESSION, TASK_CLASSIFICATION}:
            raise ExperimentError(f"Unknown model task: {self.task!r}.")
        weights = np.asarray(self.weights, dtype=float)
        if weights.ndim not in (1, 2):
            raise ExperimentError("Model weights must be a vector or a matrix.")
        object.__setattr__(self, "weights", weights)
        if self.task == TASK_CLASSIFICATION and len(self.classes) < 2:
            raise ExperimentError("A classifier needs at least two classes.")

    def _design(self, X: np.ndarray) -> np.ndarray:
        matrix = np.asarray(X, dtype=float)
        if matrix.ndim != 2:
            raise ExperimentError("Model input must be a 2-D matrix.")
        return np.column_stack([np.ones(len(matrix)), matrix])

    def decision(self, X: np.ndarray) -> np.ndarray:
        design = self._design(X)
        if self.task == TASK_REGRESSION:
            return design @ self.weights
        return design @ self.weights.T

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        if self.task != TASK_CLASSIFICATION:
            raise ExperimentError("Only classifiers expose probabilities.")
        logits = self.decision(X)
        logits = logits - logits.max(axis=1, keepdims=True)
        exponentiated = np.exp(logits)
        return exponentiated / exponentiated.sum(axis=1, keepdims=True)

    def predict(self, X: np.ndarray) -> np.ndarray:
        if self.task == TASK_REGRESSION:
            return self.decision(X)
        return self.predict_proba(X).argmax(axis=1)

    def predict_labels(self, X: np.ndarray) -> np.ndarray:
        if self.task != TASK_CLASSIFICATION:
            raise ExperimentError("Only classifiers have labels.")
        indices = self.predict(X)
        labels = np.asarray(self.classes, dtype=object)
        return labels[indices]

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "classes": list(self.classes),
            "coefficients": self.weights.tolist(),
        }


def train_regression(X: np.ndarray, y: np.ndarray, ridge: float = 1e-3) -> TrainedModel:
    """Fit ridge linear regression in closed form."""

    design = np.column_stack([np.ones(len(X)), np.asarray(X, dtype=float)])
    target = np.asarray(y, dtype=float)
    penalty = float(ridge) * np.eye(design.shape[1])
    penalty[0, 0] = 0.0  # never shrink the intercept
    gram = design.T @ design + penalty
    try:
        weights = np.linalg.solve(gram, design.T @ target)
    except np.linalg.LinAlgError:
        weights = np.linalg.lstsq(gram, design.T @ target, rcond=None)[0]
    return TrainedModel(task=TASK_REGRESSION, weights=weights)


def train_classification(
    X: np.ndarray,
    y: np.ndarray,
    classes: tuple[str, ...],
    *,
    learning_rate: float = 0.5,
    iterations: int = 400,
    l2: float = 1e-3,
) -> TrainedModel:
    """Fit multinomial logistic regression with softmax gradient descent."""

    design = np.column_stack([np.ones(len(X)), np.asarray(X, dtype=float)])
    labels = np.asarray(y, dtype=int)
    class_count = len(classes)
    onehot = np.zeros((len(labels), class_count))
    onehot[np.arange(len(labels)), labels] = 1.0
    weights = np.zeros((class_count, design.shape[1]))
    rate = float(learning_rate)
    rows = max(len(labels), 1)
    for _ in range(int(iterations)):
        logits = design @ weights.T
        logits -= logits.max(axis=1, keepdims=True)
        exponentiated = np.exp(logits)
        probabilities = exponentiated / exponentiated.sum(axis=1, keepdims=True)
        gradient = (probabilities - onehot).T @ design / rows
        gradient[:, 1:] += float(l2) * weights[:, 1:]
        weights -= rate * gradient
    return TrainedModel(task=TASK_CLASSIFICATION, weights=weights, classes=classes)


def train_model(
    design: DesignMatrix,
    spec: ExperimentSpec,
    train_index: np.ndarray | None = None,
) -> TrainedModel:
    """Fit a model for a spec, honouring a trainer registered in ``MODEL_REGISTRY``.

    A registered trainer is called as ``trainer(X, y, spec, classes=...)`` and must
    return a :class:`TrainedModel`; without one the numpy built-ins are used.
    """

    X = design.X if train_index is None else design.X[train_index]
    y = design.y if train_index is None else design.y[train_index]
    trainer = MODEL_REGISTRY.get(spec.task)
    if trainer is not None:
        return trainer(X, y, spec, classes=design.classes)
    if spec.task == TASK_CLASSIFICATION:
        return train_classification(
            X,
            y,
            design.classes,
            learning_rate=spec.learning_rate,
            iterations=spec.iterations,
            l2=spec.l2,
        )
    return train_regression(X, y, ridge=spec.ridge)


def regression_metrics(y_true: np.ndarray, y_pred: np.ndarray) -> dict[str, float]:
    truth = np.asarray(y_true, dtype=float)
    prediction = np.asarray(y_pred, dtype=float)
    errors = truth - prediction
    rmse = float(np.sqrt(np.mean(errors**2))) if len(errors) else 0.0
    mae = float(np.mean(np.abs(errors))) if len(errors) else 0.0
    total = float(np.sum((truth - truth.mean()) ** 2)) if len(truth) else 0.0
    residual = float(np.sum(errors**2))
    r2 = 1.0 - residual / total if total > 0 else 0.0
    return {"rmse": rmse, "mae": mae, "r2": float(r2)}


def classification_metrics(
    y_true: np.ndarray, y_pred: np.ndarray, class_count: int
) -> dict[str, float]:
    truth = np.asarray(y_true, dtype=int)
    prediction = np.asarray(y_pred, dtype=int)
    if not len(truth):
        return {"accuracy": 0.0, "f1_macro": 0.0}
    accuracy = float(np.mean(truth == prediction))
    scores: list[float] = []
    for label in range(class_count):
        true_positive = float(np.sum((prediction == label) & (truth == label)))
        false_positive = float(np.sum((prediction == label) & (truth != label)))
        false_negative = float(np.sum((prediction != label) & (truth == label)))
        precision = (
            true_positive / (true_positive + false_positive)
            if true_positive + false_positive
            else 0.0
        )
        recall = (
            true_positive / (true_positive + false_negative)
            if true_positive + false_negative
            else 0.0
        )
        scores.append(
            2 * precision * recall / (precision + recall) if precision + recall else 0.0
        )
    return {"accuracy": accuracy, "f1_macro": float(np.mean(scores))}


def compute_metrics(
    task: str,
    y_true: np.ndarray,
    y_pred: np.ndarray,
    classes: tuple[str, ...] = (),
) -> dict[str, float]:
    if task == TASK_CLASSIFICATION:
        return classification_metrics(y_true, y_pred, len(classes))
    return regression_metrics(y_true, y_pred)


def metric_value(metrics: dict[str, float], metric: str) -> float:
    if metric not in metrics:
        raise ExperimentError(f"Metric {metric!r} was not computed.")
    return float(metrics[metric])


def is_lower_better(metric: str) -> bool:
    return metric in LOWER_IS_BETTER


__all__ = [
    "MODEL_REGISTRY",
    "TrainedModel",
    "classification_metrics",
    "compute_metrics",
    "is_lower_better",
    "metric_value",
    "regression_metrics",
    "train_classification",
    "train_model",
    "train_regression",
]
