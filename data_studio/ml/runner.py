"""Run an experiment end to end: data -> split/CV -> train -> score -> explain -> save."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np

from ..kernel.provenance import hash_parameters, utc_now_iso
from ..version import __version__
from .explain import permutation_importance
from .features import DesignMatrix, build_design
from .models import compute_metrics, confusion_matrix, train_model
from .monitor import compare_profiles, profile_frame
from .spec import TASK_CLASSIFICATION, ExperimentError, ExperimentSpec
from .store import ExperimentRecord, ExperimentStore, slugify

if TYPE_CHECKING:
    from ..project.store import Project


def _frame_for(project: Project, spec: ExperimentSpec) -> tuple[Any, str, str]:
    """Return (frame, dataset id, table fingerprint) for a spec."""

    dataset_id: str | None
    if spec.use_pipeline:
        run = project.run_pipeline(dataset_id=spec.dataset, count_rows=False)
        table = run.table
        dataset_id = run.dataset
    else:
        dataset_id = spec.dataset or project.manifest.active_dataset
        if not dataset_id:
            raise ExperimentError("The project has no active dataset.")
        table = project.dataset_table(dataset_id)
    assert dataset_id is not None
    return table.to_pandas(), dataset_id, table.fingerprint()


def _split(rows: int, fraction: float, seed: int) -> tuple[np.ndarray, np.ndarray]:
    if rows < 3:
        raise ExperimentError("An experiment needs at least three rows of data.")
    rng = np.random.default_rng(seed)
    order = rng.permutation(rows)
    test_rows = min(max(1, round(rows * fraction)), rows - 1)
    return order[test_rows:], order[:test_rows]


def experiment_id(spec: ExperimentSpec, fingerprint: str) -> str:
    digest = fingerprint.split(":")[-1][:8]
    return f"{slugify(spec.name)}-{digest}"


def _evaluate(
    model: Any,
    X: np.ndarray,
    y: np.ndarray,
    classes: tuple[str, ...],
    task: str,
) -> tuple[dict[str, float], np.ndarray]:
    predictions = model.predict(X)
    scores = model.predict_proba(X) if task == TASK_CLASSIFICATION else None
    metrics = compute_metrics(task, y, predictions, classes, y_score=scores)
    return metrics, predictions


def _aggregate(fold_metrics: list[dict[str, float]]) -> tuple[dict[str, float], dict[str, float]]:
    keys = sorted({key for metrics in fold_metrics for key in metrics})
    means: dict[str, float] = {}
    spreads: dict[str, float] = {}
    for key in keys:
        values = [metrics[key] for metrics in fold_metrics if key in metrics]
        means[key] = float(np.mean(values))
        spreads[key] = float(np.std(values))
    return means, spreads


def _aggregate_importance(
    runs: list[tuple[dict[str, Any], ...]],
) -> tuple[dict[str, Any], ...]:
    totals: dict[str, list[float]] = {}
    kinds: dict[str, str] = {}
    for run in runs:
        for item in run:
            totals.setdefault(item["feature"], []).append(float(item["importance"]))
            kinds[item["feature"]] = str(item.get("kind", "numeric"))
    merged = [
        {
            "feature": name,
            "kind": kinds[name],
            "importance": round(float(np.mean(values)), 6),
        }
        for name, values in totals.items()
    ]
    return tuple(sorted(merged, key=lambda item: (-item["importance"], item["feature"])))


def _check_training_classes(y_train: np.ndarray) -> None:
    if len(set(y_train.tolist())) < 2:
        raise ExperimentError(
            "The training split contains a single class; adjust the seed, "
            "test_fraction or cv_folds."
        )


def run_experiment(
    project: Project,
    spec: ExperimentSpec,
    *,
    repeats: int = 1,
    save: bool = True,
) -> ExperimentRecord:
    """Train, evaluate and explain one experiment (holdout or k-fold)."""

    if not isinstance(spec, ExperimentSpec):
        raise TypeError("run_experiment expects an ExperimentSpec.")
    frame, dataset_id, data_fingerprint = _frame_for(project, spec)
    design: DesignMatrix = build_design(frame, spec)
    metric = spec.primary_metric

    folds: tuple[dict[str, Any], ...] = ()
    metric_std: dict[str, float] = {}
    confusion: dict[str, Any] = {}
    if spec.cv_folds:
        if design.rows < spec.cv_folds * 2:
            raise ExperimentError(
                f"{spec.cv_folds}-fold cross-validation needs at least "
                f"{spec.cv_folds * 2} rows."
            )
        order = np.random.default_rng(spec.seed).permutation(design.rows)
        chunks = np.array_split(order, spec.cv_folds)
        fold_metrics: list[dict[str, float]] = []
        fold_importance: list[tuple[dict[str, Any], ...]] = []
        fold_rows: list[dict[str, Any]] = []
        pooled_truth: list[np.ndarray] = []
        pooled_predictions: list[np.ndarray] = []
        for number, chunk in enumerate(chunks, start=1):
            train_index = np.concatenate(
                [other for index, other in enumerate(chunks) if index != number - 1]
            )
            if spec.task == TASK_CLASSIFICATION:
                _check_training_classes(design.y[train_index])
            model = train_model(design, spec, train_index)
            metrics, predictions = _evaluate(
                model, design.X[chunk], design.y[chunk], design.classes, spec.task
            )
            fold_metrics.append(metrics)
            fold_importance.append(
                permutation_importance(
                    model,
                    design.X[chunk],
                    design.y[chunk],
                    design.blocks,
                    metric,
                    classes=design.classes,
                    seed=spec.seed + number,
                    repeats=repeats,
                )
            )
            pooled_truth.append(design.y[chunk])
            pooled_predictions.append(predictions)
            fold_rows.append(
                {
                    "fold": number,
                    "train_rows": len(train_index),
                    "test_rows": len(chunk),
                    "metrics": metrics,
                }
            )
        metrics, metric_std = _aggregate(fold_metrics)
        importance = _aggregate_importance(fold_importance)
        folds = tuple(fold_rows)
        train_rows = round(np.mean([row["train_rows"] for row in fold_rows]))
        test_rows = round(np.mean([row["test_rows"] for row in fold_rows]))
        if spec.task == TASK_CLASSIFICATION:
            confusion = confusion_matrix(
                np.concatenate(pooled_truth),
                np.concatenate(pooled_predictions),
                design.classes,
            )
        model = train_model(design, spec)
    else:
        train_index, test_index = _split(design.rows, spec.test_fraction, spec.seed)
        if spec.task == TASK_CLASSIFICATION:
            _check_training_classes(design.y[train_index])
        model = train_model(design, spec, train_index)
        metrics, predictions = _evaluate(
            model, design.X[test_index], design.y[test_index], design.classes, spec.task
        )
        importance = permutation_importance(
            model,
            design.X[test_index],
            design.y[test_index],
            design.blocks,
            metric,
            classes=design.classes,
            seed=spec.seed,
            repeats=repeats,
        )
        if spec.task == TASK_CLASSIFICATION:
            confusion = confusion_matrix(
                design.y[test_index], predictions, design.classes
            )
        train_rows = len(train_index)
        test_rows = len(test_index)

    profile_columns = [spec.target, *design.feature_names]
    profile = profile_frame(frame.loc[:, profile_columns], profile_columns)
    fingerprint = hash_parameters(
        {
            "spec": spec.to_dict(),
            "data": data_fingerprint,
            "dataset": dataset_id,
            "app_version": __version__,
        }
    )
    record = ExperimentRecord(
        id=experiment_id(spec, fingerprint),
        spec=spec,
        metrics=metrics,
        train_rows=train_rows,
        test_rows=test_rows,
        fingerprint=fingerprint,
        created_at=utc_now_iso(),
        importance=importance,
        profile=profile,
        model=model.to_dict(),
        metric_std=metric_std,
        folds=folds,
        confusion=confusion,
    )
    if save:
        ExperimentStore(project).save(record)
    return record


def monitor_experiment(
    project: Project,
    experiment_id_value: str,
    *,
    dataset: str | None = None,
    use_pipeline: bool | None = None,
) -> dict[str, Any]:
    """Compare current data against an experiment's reference profile."""

    store = ExperimentStore(project)
    record = store.get(experiment_id_value)
    spec = record.spec
    if dataset is not None or use_pipeline is not None:
        spec = ExperimentSpec.from_dict(
            {
                **spec.to_dict(),
                "dataset": dataset if dataset is not None else spec.dataset,
                "use_pipeline": (
                    use_pipeline if use_pipeline is not None else spec.use_pipeline
                ),
            }
        )
    frame, dataset_id, _ = _frame_for(project, spec)
    columns = list(record.profile.get("columns", {}))
    current = profile_frame(frame, columns)
    report = compare_profiles(record.profile, current, frame=frame)
    report.update(
        {
            "experiment": record.id,
            "name": record.name,
            "dataset": dataset_id,
            "created_at": utc_now_iso(),
        }
    )
    store.save_monitor(record.id, report)
    return report


__all__ = ["experiment_id", "monitor_experiment", "run_experiment"]
