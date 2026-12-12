"""ML experiments, leaderboard, explainability and monitoring (Phase 5).

A project owns its experiments as JSON documents under ``experiments/``. The public
surface is small on purpose::

    from data_studio.ml import ExperimentSpec, run_experiment, ExperimentStore

    spec = ExperimentSpec(name="churn", task="classification", target="churned")
    record = run_experiment(project, spec)
    ExperimentStore(project).leaderboard(task="classification")

Built-in trainers are numpy-only (ridge regression, softmax logistic regression);
third-party trainers plug in through :data:`data_studio.ml.models.MODEL_REGISTRY`.
"""

from __future__ import annotations

from .card import model_card
from .explain import importance_from_design, permutation_importance
from .features import DesignMatrix, FeatureBlock, build_design
from .models import (
    MODEL_REGISTRY,
    TrainedModel,
    compute_metrics,
    confusion_matrix,
    is_lower_better,
    log_loss,
    metric_value,
    roc_auc,
    train_classification,
    train_model,
    train_regression,
)
from .monitor import compare_profiles, profile_frame
from .runner import experiment_id, monitor_experiment, run_experiment
from .spec import (
    LOWER_IS_BETTER,
    METRICS,
    PRIMARY_METRIC,
    TASK_CLASSIFICATION,
    TASK_REGRESSION,
    TASK_TYPES,
    ExperimentError,
    ExperimentSpec,
)
from .store import ExperimentRecord, ExperimentStore, slugify

__all__ = [
    "LOWER_IS_BETTER",
    "METRICS",
    "MODEL_REGISTRY",
    "PRIMARY_METRIC",
    "TASK_CLASSIFICATION",
    "TASK_REGRESSION",
    "TASK_TYPES",
    "DesignMatrix",
    "ExperimentError",
    "ExperimentRecord",
    "ExperimentSpec",
    "ExperimentStore",
    "FeatureBlock",
    "TrainedModel",
    "build_design",
    "compare_profiles",
    "compute_metrics",
    "confusion_matrix",
    "experiment_id",
    "importance_from_design",
    "is_lower_better",
    "log_loss",
    "metric_value",
    "model_card",
    "monitor_experiment",
    "permutation_importance",
    "profile_frame",
    "roc_auc",
    "run_experiment",
    "slugify",
    "train_classification",
    "train_model",
    "train_regression",
]
