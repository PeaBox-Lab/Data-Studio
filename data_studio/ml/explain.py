"""Explainability: permutation importance on the held-out split.

For every source feature the encoder produced, the whole block of design columns is
shuffled together (so a one-hot category stays a valid row), the model is scored again
and the metric change is recorded. Positive importance always means "this feature
helped", for both lower-is-better error metrics and higher-is-better scores.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from .features import DesignMatrix, FeatureBlock
from .models import TrainedModel, compute_metrics, is_lower_better, metric_value
from .spec import TASK_CLASSIFICATION


def _score(
    model: TrainedModel,
    X: np.ndarray,
    y: np.ndarray,
    classes: tuple[str, ...],
    metric: str,
) -> float:
    predictions = model.predict(X)
    scores = model.predict_proba(X) if model.task == TASK_CLASSIFICATION else None
    metrics = compute_metrics(model.task, y, predictions, classes, y_score=scores)
    return metric_value(metrics, metric)


def permutation_importance(
    model: TrainedModel,
    X: np.ndarray,
    y: np.ndarray,
    blocks: tuple[FeatureBlock, ...],
    metric: str,
    *,
    classes: tuple[str, ...] = (),
    seed: int = 0,
    repeats: int = 1,
) -> tuple[dict[str, Any], ...]:
    """Return per-feature importance, largest first."""

    matrix = np.asarray(X, dtype=float)
    target = np.asarray(y)
    baseline = _score(model, matrix, target, classes, metric)
    rng = np.random.default_rng(seed)
    results: list[dict[str, Any]] = []
    for block in blocks:
        columns = list(block.columns)
        scores: list[float] = []
        for _ in range(max(1, int(repeats))):
            shuffled = matrix.copy()
            order = rng.permutation(len(matrix))
            shuffled[:, columns] = matrix[np.ix_(order, columns)]
            scores.append(_score(model, shuffled, target, classes, metric))
        permuted = float(np.mean(scores)) if scores else baseline
        importance = (
            permuted - baseline if is_lower_better(metric) else baseline - permuted
        )
        results.append(
            {
                "feature": block.name,
                "kind": block.kind,
                "importance": round(float(importance), 6),
                "baseline": round(baseline, 6),
                "permuted": round(permuted, 6),
            }
        )
    return tuple(sorted(results, key=lambda item: (-item["importance"], item["feature"])))


def importance_from_design(
    model: TrainedModel,
    design: DesignMatrix,
    metric: str,
    *,
    seed: int = 0,
    repeats: int = 1,
) -> tuple[dict[str, Any], ...]:
    """Convenience wrapper over :func:`permutation_importance`."""

    return permutation_importance(
        model,
        design.X,
        design.y,
        design.blocks,
        metric,
        classes=design.classes,
        seed=seed,
        repeats=repeats,
    )


__all__ = ["importance_from_design", "permutation_importance"]
