"""Run an experiment end to end: data -> split -> train -> score -> explain -> save."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np

from ..kernel.provenance import hash_parameters, utc_now_iso
from ..version import __version__
from .explain import permutation_importance
from .features import DesignMatrix, build_design
from .models import compute_metrics, train_model
from .monitor import compare_profiles, profile_frame
from .spec import TASK_CLASSIFICATION, ExperimentError, ExperimentSpec
from .store import ExperimentRecord, ExperimentStore, slugify

if TYPE_CHECKING:
    from ..project.store import Project


def _frame_for(project: Project, spec: ExperimentSpec) -> tuple[Any, str, str]:
    """Return (frame, dataset id, table fingerprint) for a spec."""

    if spec.use_pipeline:
        run = project.run_pipeline(dataset_id=spec.dataset, count_rows=False)
        table = run.table
        dataset_id = run.dataset
    else:
        dataset_id = spec.dataset or project.manifest.active_dataset
        if not dataset_id:
            raise ExperimentError("The project has no active dataset.")
        table = project.dataset_table(dataset_id)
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


def run_experiment(
    project: Project,
    spec: ExperimentSpec,
    *,
    repeats: int = 1,
    save: bool = True,
) -> ExperimentRecord:
    """Train, evaluate and explain one experiment."""

    if not isinstance(spec, ExperimentSpec):
        raise TypeError("run_experiment expects an ExperimentSpec.")
    frame, dataset_id, data_fingerprint = _frame_for(project, spec)
    design: DesignMatrix = build_design(frame, spec)
    train_index, test_index = _split(design.rows, spec.test_fraction, spec.seed)

    y_train = design.y[train_index]
    X_test, y_test = design.X[test_index], design.y[test_index]
    if spec.task == TASK_CLASSIFICATION and len(set(y_train.tolist())) < 2:
        raise ExperimentError(
            "The training split contains a single class; adjust the seed or "
            "test_fraction."
        )
    model = train_model(design, spec, train_index)

    predictions = model.predict(X_test)
    metrics = compute_metrics(spec.task, y_test, predictions, design.classes)
    importance = permutation_importance(
        model,
        X_test,
        y_test,
        design.blocks,
        spec.primary_metric,
        classes=design.classes,
        seed=spec.seed,
        repeats=repeats,
    )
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
        train_rows=len(train_index),
        test_rows=len(test_index),
        fingerprint=fingerprint,
        created_at=utc_now_iso(),
        importance=importance,
        profile=profile,
        model=model.to_dict(),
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
