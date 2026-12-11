"""Feature engineering shared by training, explanation and monitoring.

The encoder is intentionally tiny and dependency-light (pandas + numpy):

* numeric columns are mean-imputed and standardised;
* categorical columns are one-hot encoded over their most frequent values, with a
  trailing ``__other__`` column when values are truncated;
* rows with a missing target are dropped, never silently imputed.

Everything the encoder learned is stored in :class:`FeatureBlock` objects, so a second
frame can be encoded with exactly the same transformation (this is what monitoring and
permutation importance need).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from .spec import TASK_CLASSIFICATION, ExperimentError, ExperimentSpec

MISSING_CATEGORY = "__missing__"
OTHER_CATEGORY = "__other__"


@dataclass(frozen=True, slots=True)
class FeatureBlock:
    """How one source column became one or more design-matrix columns."""

    name: str
    kind: str  # "numeric" | "categorical"
    columns: tuple[int, ...]
    categories: tuple[str, ...] = ()
    mean: float = 0.0
    std: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "columns": list(self.columns),
            "categories": list(self.categories),
            "mean": self.mean,
            "std": self.std,
        }


@dataclass(frozen=True, slots=True)
class DesignMatrix:
    """Encoded features, target and the blocks needed to explain them."""

    X: np.ndarray
    y: np.ndarray
    blocks: tuple[FeatureBlock, ...]
    feature_names: tuple[str, ...]
    classes: tuple[str, ...]
    rows: int
    dropped_rows: int = 0

    @property
    def width(self) -> int:
        return int(self.X.shape[1]) if self.X.ndim == 2 else 0


def label_value(value: Any) -> str:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return MISSING_CATEGORY
    if isinstance(value, str):
        return value
    if isinstance(value, (np.str_,)):
        return str(value)
    text = str(value)
    if text in {"nan", "None", "<NA>", "NaT"}:
        return MISSING_CATEGORY
    return text


def _numeric_block(
    name: str, column: pd.Series, offset: int
) -> tuple[FeatureBlock, np.ndarray]:
    values = pd.to_numeric(column, errors="coerce").to_numpy(dtype=float)
    finite = values[np.isfinite(values)]
    mean = float(finite.mean()) if finite.size else 0.0
    values = np.where(np.isfinite(values), values, mean)
    std = float(values.std()) if values.size else 0.0
    if not np.isfinite(std) or std == 0.0:
        std = 1.0
    standardised = (values - mean) / std
    block = FeatureBlock(
        name=name,
        kind="numeric",
        columns=(offset,),
        mean=mean,
        std=std,
    )
    return block, standardised.reshape(-1, 1)


def _categorical_block(
    name: str, column: pd.Series, offset: int, max_categories: int
) -> tuple[FeatureBlock, np.ndarray]:
    labels = np.array([label_value(value) for value in column.to_numpy(dtype=object)])
    counts: dict[str, int] = {}
    for label in labels:
        counts[label] = counts.get(label, 0) + 1
    ordered = sorted(counts, key=lambda item: (-counts[item], item))
    kept = tuple(ordered[:max_categories])
    truncated = len(ordered) > len(kept)
    categories = kept + ((OTHER_CATEGORY,) if truncated else ())
    mapping = {category: index for index, category in enumerate(kept)}
    other_index = len(kept)

    matrix = np.zeros((len(labels), len(categories)), dtype=float)
    for row, label in enumerate(labels):
        index = mapping.get(label)
        if index is None:
            # defensive: a label appeared after counting
            index = len(kept) if not truncated else other_index
        matrix[row, index] = 1.0

    block = FeatureBlock(
        name=name,
        kind="categorical",
        columns=tuple(range(offset, offset + len(categories))),
        categories=categories,
    )
    return block, matrix


def build_design(frame: pd.DataFrame, spec: ExperimentSpec) -> DesignMatrix:
    """Encode a frame according to an experiment specification."""

    if not isinstance(frame, pd.DataFrame):
        raise ExperimentError("Experiment data must be a pandas DataFrame.")
    if spec.target not in frame.columns:
        raise ExperimentError(f"Target column {spec.target!r} does not exist.")
    feature_names = spec.features or tuple(
        column for column in frame.columns if column != spec.target
    )
    missing = [name for name in feature_names if name not in frame.columns]
    if missing:
        raise ExperimentError(f"Feature column(s) do not exist: {', '.join(missing)}.")
    if not feature_names:
        raise ExperimentError("An experiment needs at least one feature column.")

    target = frame[spec.target]
    if spec.task == TASK_CLASSIFICATION:
        mask = ~target.isna()
    else:
        target = pd.to_numeric(target, errors="coerce")
        mask = target.notna()
    kept = frame.loc[mask]
    dropped = int(len(frame) - len(kept))
    if kept.empty:
        raise ExperimentError("No rows remain after dropping a missing target.")

    matrices: list[np.ndarray] = []
    blocks: list[FeatureBlock] = []
    offset = 0
    for name in feature_names:
        column = kept[name]
        numeric = pd.api.types.is_numeric_dtype(column) and not pd.api.types.is_bool_dtype(
            column
        )
        if numeric:
            block, matrix = _numeric_block(name, column, offset)
        else:
            block, matrix = _categorical_block(
                name, column, offset, spec.max_categories
            )
        blocks.append(block)
        matrices.append(matrix)
        offset += matrix.shape[1]

    X = np.hstack(matrices) if matrices else np.empty((len(kept), 0))
    classes: tuple[str, ...] = ()
    if spec.task == TASK_CLASSIFICATION:
        labels = np.array([label_value(value) for value in kept[spec.target].to_numpy()])
        classes = tuple(sorted(set(labels.tolist())))
        if len(classes) < 2:
            raise ExperimentError(
                "Classification needs at least two distinct target values."
            )
        lookup = {label: index for index, label in enumerate(classes)}
        y = np.array([lookup[label] for label in labels], dtype=int)
    else:
        y = pd.to_numeric(kept[spec.target], errors="coerce").to_numpy(dtype=float)
        if not np.isfinite(y).all():
            raise ExperimentError("Regression target must be numeric.")

    return DesignMatrix(
        X=X,
        y=y,
        blocks=tuple(blocks),
        feature_names=tuple(feature_names),
        classes=classes,
        rows=len(kept),
        dropped_rows=dropped,
    )


__all__ = [
    "MISSING_CATEGORY",
    "OTHER_CATEGORY",
    "DesignMatrix",
    "FeatureBlock",
    "build_design",
    "label_value",
]
