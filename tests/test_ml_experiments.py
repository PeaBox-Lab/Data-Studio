"""Tests for the ML experiment contract, leaderboard, explainability and monitoring."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from data_studio.api.app import create_app
from data_studio.io.sniff import CsvOptions
from data_studio.ml import (
    TASK_CLASSIFICATION,
    TASK_REGRESSION,
    ExperimentError,
    ExperimentRecord,
    ExperimentSpec,
    ExperimentStore,
    build_design,
    compare_profiles,
    profile_frame,
    run_experiment,
    slugify,
    train_classification,
    train_regression,
)
from data_studio.ml.monitor import DRIFT_THRESHOLD
from data_studio.project.store import Project

cli_main = importlib.import_module("data_studio.cli.main")


def _frame(rows: int = 160, seed: int = 7, shift: float = 0.0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    x1 = rng.normal(size=rows) + shift
    x2 = rng.normal(size=rows)
    category = rng.choice(["alpha", "beta", "gamma"], size=rows)
    y = 3.0 * x1 - 2.0 * x2 + 5.0 + rng.normal(scale=0.1, size=rows)
    score = x1 + 0.8 * (category == "alpha") + rng.normal(scale=0.2, size=rows)
    label = np.where(score > 0, "high", "low")
    return pd.DataFrame(
        {"x1": x1, "x2": x2, "category": category, "y": y, "label": label}
    )


@pytest.fixture
def project(tmp_path: Path) -> Project:
    instance = Project.create(tmp_path / "MLDemo", "ML demo")
    source = tmp_path / "data.csv"
    _frame().to_csv(source, index=False)
    instance.add_dataset(source, dataset_id="data", csv_options=CsvOptions(header=True))
    shifted = tmp_path / "shifted.csv"
    _frame(seed=11, shift=8.0).to_csv(shifted, index=False)
    instance.add_dataset(
        shifted, dataset_id="shifted", csv_options=CsvOptions(header=True)
    )
    try:
        yield instance
    finally:
        instance.close()


# -- specification ---------------------------------------------------------


def test_spec_defaults_and_roundtrip() -> None:
    spec = ExperimentSpec(name="  churn ", target="label", task="classification")
    assert spec.name == "churn"
    assert spec.task == TASK_CLASSIFICATION
    assert spec.primary_metric == "accuracy"
    restored = ExperimentSpec.from_dict(spec.to_dict())
    assert restored == spec


def test_spec_validation_rejects_bad_values() -> None:
    with pytest.raises(ExperimentError, match="task"):
        ExperimentSpec(name="x", target="y", task="ranking")
    with pytest.raises(ExperimentError, match="target"):
        ExperimentSpec(name="x", target="y", features=("y",))
    with pytest.raises(ExperimentError, match="metric"):
        ExperimentSpec(name="x", target="y", metric="accuracy")
    with pytest.raises(ExperimentError, match="test_fraction"):
        ExperimentSpec(name="x", target="y", test_fraction=1.5)
    with pytest.raises(ExperimentError, match="seed"):
        ExperimentSpec(name="x", target="y", seed=-1)
    with pytest.raises(ExperimentError, match="ridge"):
        ExperimentSpec(name="x", target="y", ridge=-0.1)
    with pytest.raises(ExperimentError, match="learning_rate"):
        ExperimentSpec(name="x", target="y", learning_rate=0)
    with pytest.raises(ExperimentError, match="iterations"):
        ExperimentSpec(name="x", target="y", iterations=0)
    with pytest.raises(ExperimentError, match="duplicates"):
        ExperimentSpec(name="x", target="y", features=("a", "a"))


def test_spec_from_dict_rejects_unknown_keys() -> None:
    with pytest.raises(ExperimentError, match="Unknown experiment key"):
        ExperimentSpec.from_dict({"name": "x", "target": "y", "targett": "z"})


# -- feature encoding ------------------------------------------------------


def test_build_design_encodes_numeric_and_categorical() -> None:
    frame = pd.DataFrame(
        {
            "x": [1.0, 2.0, np.nan, 4.0],
            "kind": ["a", "b", "a", None],
            "target": [1.0, 2.0, 3.0, 4.0],
        }
    )
    spec = ExperimentSpec(name="encode", target="target")
    design = build_design(frame, spec)
    assert design.rows == 4
    assert design.feature_names == ("x", "kind")
    assert design.blocks[0].kind == "numeric"
    assert design.blocks[1].kind == "categorical"
    assert design.X.shape == (4, 1 + 3)  # numeric + a, b, __missing__
    assert np.isfinite(design.X).all()
    assert design.X[:, 0].mean() == pytest.approx(0.0, abs=1e-12)


def test_build_design_drops_missing_targets_and_sets_classes() -> None:
    frame = pd.DataFrame(
        {
            "x": [1.0, 2.0, 3.0, 4.0],
            "label": ["b", None, "a", "b"],
        }
    )
    spec = ExperimentSpec(name="classify", target="label", task="classification")
    design = build_design(frame, spec)
    assert design.rows == 3
    assert design.dropped_rows == 1
    assert design.classes == ("a", "b")
    assert design.y.tolist() == [1, 0, 1]


def test_build_design_errors() -> None:
    frame = pd.DataFrame({"x": [1.0], "y": [1.0]})
    with pytest.raises(ExperimentError, match="Target column"):
        build_design(frame, ExperimentSpec(name="a", target="nope"))
    with pytest.raises(ExperimentError, match="Feature column"):
        build_design(frame, ExperimentSpec(name="a", target="y", features=("nope",)))
    single = pd.DataFrame({"x": [1.0, 2.0], "y": ["a", "a"]})
    with pytest.raises(ExperimentError, match="two distinct"):
        build_design(
            single,
            ExperimentSpec(name="a", target="y", task="classification"),
        )
    text_target = pd.DataFrame({"x": [1.0, 2.0], "y": ["a", "b"]})
    with pytest.raises(ExperimentError, match="No rows remain"):
        build_design(text_target, ExperimentSpec(name="a", target="y"))


# -- models and metrics ----------------------------------------------------


def test_regression_recovers_a_linear_relationship() -> None:
    rng = np.random.default_rng(3)
    X = rng.normal(size=(400, 2))
    y = 2.5 * X[:, 0] - 1.5 * X[:, 1] + 4.0
    model = train_regression(X, y, ridge=0.0)
    predictions = model.predict(X)
    assert np.allclose(predictions, y, atol=1e-8)
    assert model.weights[0] == pytest.approx(4.0, abs=1e-8)


def test_classification_learns_separable_data() -> None:
    rng = np.random.default_rng(4)
    X = np.vstack([rng.normal(loc=-2.0, size=(80, 2)), rng.normal(loc=2.0, size=(80, 2))])
    y = np.array([0] * 80 + [1] * 80)
    model = train_classification(X, y, ("left", "right"), iterations=500)
    accuracy = float(np.mean(model.predict(X) == y))
    assert accuracy > 0.95
    assert model.predict_labels(X)[:2].tolist() == ["left", "left"]


def test_regression_metrics_edge_cases() -> None:
    from data_studio.ml import compute_metrics

    perfect = compute_metrics(TASK_REGRESSION, np.array([1.0, 2.0]), np.array([1.0, 2.0]))
    assert perfect["rmse"] == 0.0
    assert perfect["mae"] == 0.0
    assert perfect["r2"] == 1.0
    constant = compute_metrics(TASK_REGRESSION, np.array([2.0, 2.0]), np.array([1.0, 3.0]))
    assert constant["r2"] == 0.0


def test_classification_metrics() -> None:
    from data_studio.ml import compute_metrics

    truth = np.array([0, 1, 1, 0])
    perfect = compute_metrics(TASK_CLASSIFICATION, truth, truth, ("no", "yes"))
    assert perfect["accuracy"] == 1.0
    assert perfect["f1_macro"] == 1.0
    imperfect = compute_metrics(
        TASK_CLASSIFICATION, truth, np.array([0, 0, 1, 0]), ("no", "yes")
    )
    assert imperfect["accuracy"] == pytest.approx(0.75)
    assert 0.0 < imperfect["f1_macro"] < 1.0


# -- end-to-end runs -------------------------------------------------------


def test_run_regression_experiment(project: Project) -> None:
    spec = ExperimentSpec(
        name="amount model",
        target="y",
        features=("x1", "x2", "category"),
        dataset="data",
        seed=5,
    )
    record = run_experiment(project, spec)
    assert record.metrics["r2"] > 0.95
    assert record.task == TASK_REGRESSION
    assert record.train_rows + record.test_rows == 160
    assert record.importance
    assert {item["feature"] for item in record.importance} == {"x1", "x2", "category"}
    top = record.importance[0]["feature"]
    assert top in {"x1", "x2"}
    assert set(record.profile["columns"]) == {"y", "x1", "x2", "category"}
    path = project.root / "experiments" / f"{record.id}.json"
    assert path.is_file()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["spec"]["name"] == "amount model"


def test_run_classification_experiment(project: Project) -> None:
    spec = ExperimentSpec(
        name="high or low",
        target="label",
        task=TASK_CLASSIFICATION,
        dataset="data",
        seed=9,
    )
    record = run_experiment(project, spec)
    assert record.metrics["accuracy"] > 0.8
    assert {"accuracy", "f1_macro"} <= set(record.metrics)
    assert record.model["classes"] == ["high", "low"]


def test_runs_are_deterministic(project: Project) -> None:
    spec = ExperimentSpec(name="repeatable", target="y", dataset="data", seed=3)
    first = run_experiment(project, spec)
    second = run_experiment(project, spec)
    assert first.id == second.id
    assert first.metrics == second.metrics
    assert first.importance == second.importance


def test_run_errors(project: Project, tmp_path: Path) -> None:
    with pytest.raises(KeyError):
        run_experiment(
            project,
            ExperimentSpec(name="no data", target="y", use_pipeline=False, dataset="nope"),
        )
    tiny = tmp_path / "tiny.csv"
    tiny.write_text("x,y\n1,2\n3,4\n", encoding="utf-8")
    project.add_dataset(tiny, dataset_id="tiny", csv_options=CsvOptions(header=True))
    with pytest.raises(ExperimentError, match="at least three rows"):
        run_experiment(project, ExperimentSpec(name="tiny", target="y", dataset="tiny"))


# -- registry and leaderboard ---------------------------------------------


def _record(
    name: str, score: float, *, task: str = "regression", metric: str = "rmse"
) -> ExperimentRecord:
    spec = ExperimentSpec(name=name, target="y", task=task, metric=metric)
    metrics = {metric: score}
    if task == TASK_REGRESSION and metric == "rmse":
        metrics.update({"mae": score / 2, "r2": 0.5})
    if task == TASK_CLASSIFICATION:
        metrics.update({"f1_macro": score - 0.05})
    return ExperimentRecord(
        id=f"{slugify(name)}-00000000",
        spec=spec,
        metrics=metrics,
        train_rows=10,
        test_rows=5,
        fingerprint="sha256:deadbeef",
    )


def test_store_roundtrip(project: Project) -> None:
    store = ExperimentStore(project)
    record = _record("first", 1.25)
    store.save(record)
    assert store.get(record.id) == record
    assert [item.id for item in store.list()] == [record.id]
    assert store.summaries()[0]["score"] == 1.25
    store.remove(record.id)
    assert store.list() == []
    with pytest.raises(KeyError):
        store.get(record.id)


def test_store_rejects_invalid_ids(project: Project) -> None:
    store = ExperimentStore(project)
    with pytest.raises(ExperimentError, match="Invalid experiment id"):
        store.get("../escape")


def test_store_skips_corrupt_records(project: Project) -> None:
    store = ExperimentStore(project)
    store.save(_record("good", 1.0))
    (project.root / "experiments" / "broken.json").write_text("{not json", encoding="utf-8")
    assert len(store.list()) == 1
    assert store.last_errors and "broken.json" in store.last_errors[0]


def test_leaderboard_orders_by_metric_direction(project: Project) -> None:
    store = ExperimentStore(project)
    slower = _record("slower", 2.0)
    faster = _record("faster", 1.0)
    store.save(slower)
    store.save(faster)
    board = store.leaderboard(task=TASK_REGRESSION)
    assert [row["id"] for row in board] == [faster.id, slower.id]
    assert [row["rank"] for row in board] == [1, 2]
    assert store.leaderboard(task=TASK_REGRESSION, limit=1)[0]["id"] == faster.id

    classifier = _record("classifier", 0.9, task=TASK_CLASSIFICATION, metric="accuracy")
    store.save(classifier)
    board = store.leaderboard(task=TASK_CLASSIFICATION)
    assert board[0]["id"] == classifier.id
    assert store.leaderboard(metric="rmse")[0]["id"] == faster.id


def test_leaderboard_validation(project: Project) -> None:
    store = ExperimentStore(project)
    with pytest.raises(ExperimentError, match="Unknown task"):
        store.leaderboard(task="ranking")
    store.save(_record("one", 1.0))
    with pytest.raises(ExperimentError, match="Unknown metric"):
        store.leaderboard(metric="auc")
    with pytest.raises(ExperimentError, match="limit"):
        store.leaderboard(task=TASK_REGRESSION, limit=0)


# -- monitoring ------------------------------------------------------------


def test_profiles_are_stable_for_the_same_data() -> None:
    frame = _frame()
    reference = profile_frame(frame, ["x1", "category"])
    current = profile_frame(frame, ["x1", "category"])
    report = compare_profiles(reference, current, frame=frame)
    assert report["status"] == "stable"
    assert report["score"] < 0.1
    assert all(item["status"] == "stable" for item in report["columns"])


def test_profiles_detect_drift() -> None:
    reference = profile_frame(_frame(), ["x1", "category"])
    shifted = _frame(seed=11, shift=8.0)
    current = profile_frame(shifted, ["x1", "category"])
    report = compare_profiles(reference, current, frame=shifted)
    assert report["status"] == "drift"
    assert report["score"] > DRIFT_THRESHOLD
    assert "x1" in report["drifted"]


def test_monitor_requires_frame_for_numeric_psi() -> None:
    reference = profile_frame(_frame(), ["x1"])
    current = profile_frame(_frame(), ["x1"])
    report = compare_profiles(reference, current)
    assert report["columns"][0]["psi"] is None
    assert report["columns"][0]["status"] == "unknown"


def test_monitor_experiment_is_saved(project: Project) -> None:
    from data_studio.ml import monitor_experiment

    record = run_experiment(
        project, ExperimentSpec(name="monitored", target="y", dataset="data", seed=2)
    )
    report = monitor_experiment(project, record.id)
    assert report["status"] == "stable"
    assert report["experiment"] == record.id
    saved = ExperimentStore(project).load_monitor(record.id)
    assert saved is not None and saved["status"] == "stable"

    drifted = monitor_experiment(
        project, record.id, dataset="shifted", use_pipeline=False
    )
    assert drifted["status"] == "drift"


# -- API -------------------------------------------------------------------


def test_api_experiment_lifecycle(project: Project) -> None:
    client = TestClient(create_app(project_root=project.root))
    created = client.post(
        "/api/v1/experiments",
        json={
            "name": "api model",
            "target": "y",
            "features": ["x1", "x2"],
            "dataset": "data",
            "seed": 4,
        },
    )
    assert created.status_code == 201, created.text
    record = created.json()
    experiment_id = record["id"]
    assert record["metrics"]["r2"] > 0.9

    listing = client.get("/api/v1/experiments?task=regression")
    assert listing.status_code == 200
    payload = listing.json()
    assert payload["experiments"][0]["id"] == experiment_id
    assert payload["leaderboard"][0]["id"] == experiment_id
    assert "regression" in payload["metrics"]

    shown = client.get(f"/api/v1/experiments/{experiment_id}")
    assert shown.status_code == 200
    assert shown.json()["monitor"] is None

    monitored = client.post(f"/api/v1/experiments/{experiment_id}/monitor", json={})
    assert monitored.status_code == 200
    assert monitored.json()["status"] == "stable"

    removed = client.delete(f"/api/v1/experiments/{experiment_id}")
    assert removed.json() == {"removed": experiment_id}
    assert client.get(f"/api/v1/experiments/{experiment_id}").status_code == 404


def test_api_rejects_invalid_experiment(project: Project) -> None:
    client = TestClient(create_app(project_root=project.root))
    response = client.post(
        "/api/v1/experiments", json={"name": "bad", "target": "y", "task": "ranking"}
    )
    assert response.status_code == 400
    assert "task" in response.json()["detail"]
    response = client.post(
        "/api/v1/experiments",
        json={"name": "bad", "target": "y", "repeats": 0},
    )
    assert response.status_code == 400


# -- CLI -------------------------------------------------------------------


def test_cli_experiment_workflow(
    project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    root = str(project.root)
    assert (
        cli_main.main(
            [
                "experiment-run",
                root,
                "--name",
                "cli model",
                "--target",
                "y",
                "--features",
                "x1,x2",
                "--seed",
                "6",
                "--json",
            ]
        )
        == 0
    )
    record = json.loads(capsys.readouterr().out)
    experiment_id = record["id"]
    assert record["metrics"]["r2"] > 0.9

    assert cli_main.main(["experiments", root, "--task", "regression", "--json"]) == 0
    board = json.loads(capsys.readouterr().out)
    assert board["leaderboard"][0]["id"] == experiment_id

    assert cli_main.main(["experiment-show", root, experiment_id, "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["monitor"] is None

    assert cli_main.main(["experiment-monitor", root, experiment_id, "--json"]) == 0
    monitor = json.loads(capsys.readouterr().out)
    assert monitor["status"] == "stable"

    assert (
        cli_main.main(
            [
                "experiment-card",
                root,
                experiment_id,
                "--output",
                "exports/model-card.md",
                "--json",
            ]
        )
        == 0
    )
    card_info = json.loads(capsys.readouterr().out)
    card_path = Path(card_info["destination"])
    assert card_path.is_file()
    assert "# Model card: cli model" in card_path.read_text(encoding="utf-8")

    assert cli_main.main(["experiment-remove", root, experiment_id]) == 0
    assert "Removed experiment" in capsys.readouterr().out


def test_cli_experiment_failure(project: Project, capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        cli_main.main(
            ["experiment-run", str(project.root), "--name", "bad", "--target", "nope"]
        )
        == 1
    )
    assert "Target column" in capsys.readouterr().err


# -- richer metrics and cross-validation -----------------------------------


def test_roc_auc_and_log_loss() -> None:
    from data_studio.ml import log_loss, roc_auc

    truth = np.array([0, 0, 1, 1])
    perfect = np.array([[0.9, 0.1], [0.8, 0.2], [0.2, 0.8], [0.1, 0.9]])
    assert roc_auc(truth, perfect, 2) == pytest.approx(1.0)
    assert roc_auc(truth, perfect[:, ::-1], 2) == pytest.approx(0.0)
    assert roc_auc(truth, np.full((4, 2), 0.5), 2) == pytest.approx(0.5)
    probabilities = np.array([[0.9, 0.1], [0.2, 0.8]])
    assert log_loss(np.array([0, 1]), probabilities) == pytest.approx(
        float(-np.mean(np.log([0.9, 0.8])))
    )


def test_multiclass_auc_and_confusion_matrix() -> None:
    from data_studio.ml import confusion_matrix, roc_auc

    truth = np.array([0, 1, 2, 0, 1, 2])
    scores = np.full((6, 3), 0.1)
    scores[np.arange(6), truth] = 0.9
    assert roc_auc(truth, scores, 3) == pytest.approx(1.0)
    matrix = confusion_matrix(truth, np.array([0, 2, 2, 0, 1, 1]), ("a", "b", "c"))
    assert matrix["labels"] == ["a", "b", "c"]
    assert matrix["matrix"][0] == [2, 0, 0]
    assert sum(sum(row) for row in matrix["matrix"]) == 6


def test_cross_validation_run(project: Project) -> None:
    spec = ExperimentSpec(name="cv model", target="y", dataset="data", cv_folds=3, seed=2)
    record = run_experiment(project, spec)
    assert record.spec.cv_folds == 3
    assert len(record.folds) == 3
    assert [fold["fold"] for fold in record.folds] == [1, 2, 3]
    assert sum(fold["test_rows"] for fold in record.folds) == 160
    assert record.metrics["r2"] > 0.9
    assert record.metric_std["rmse"] >= 0
    assert record.train_rows > record.test_rows
    payload = json.loads(
        (project.root / "experiments" / f"{record.id}.json").read_text(encoding="utf-8")
    )
    assert len(payload["folds"]) == 3
    assert payload["metric_std"]


def test_cross_validation_classification(project: Project) -> None:
    spec = ExperimentSpec(
        name="cv classify",
        target="label",
        task=TASK_CLASSIFICATION,
        dataset="data",
        cv_folds=4,
        seed=3,
    )
    record = run_experiment(project, spec)
    assert record.metrics["accuracy"] > 0.75
    assert "roc_auc" in record.metrics
    assert record.confusion["labels"] == ["high", "low"]
    assert sum(sum(row) for row in record.confusion["matrix"]) == 160


def test_cross_validation_needs_enough_rows(project: Project, tmp_path: Path) -> None:
    tiny = tmp_path / "tiny.csv"
    tiny.write_text("x,y\n1,2\n3,4\n5,6\n", encoding="utf-8")
    project.add_dataset(tiny, dataset_id="tiny", csv_options=CsvOptions(header=True))
    with pytest.raises(ExperimentError, match="at least 4 rows"):
        run_experiment(
            project, ExperimentSpec(name="tiny", target="y", dataset="tiny", cv_folds=2)
        )


def test_cv_folds_validation() -> None:
    with pytest.raises(ExperimentError, match="cv_folds"):
        ExperimentSpec(name="x", target="y", cv_folds=1)
    with pytest.raises(ExperimentError, match="cv_folds"):
        ExperimentSpec(name="x", target="y", cv_folds=11)
    spec = ExperimentSpec(name="x", target="y", cv_folds=5)
    assert ExperimentSpec.from_dict(spec.to_dict()).cv_folds == 5


def test_model_card(project: Project) -> None:
    from data_studio.ml import model_card, monitor_experiment

    record = run_experiment(
        project,
        ExperimentSpec(
            name="card model",
            target="label",
            task=TASK_CLASSIFICATION,
            dataset="data",
            cv_folds=2,
            seed=1,
        ),
    )
    bare = model_card(record)
    assert bare.startswith("# Model card: card model")
    assert "## Metrics" in bare
    assert "## Folds" in bare
    assert "## Confusion matrix" in bare
    assert "## Feature importance (permutation)" in bare
    assert "No monitoring report yet" in bare
    assert "| x1 |" in bare
    assert "--cv-folds 2" in bare

    monitor = monitor_experiment(project, record.id)
    card = model_card(record, monitor)
    assert "## Monitoring" in card
    assert "**Status:** stable" in card


def test_api_model_card(project: Project) -> None:
    client = TestClient(create_app(project_root=project.root))
    created = client.post(
        "/api/v1/experiments",
        json={"name": "api card", "target": "y", "dataset": "data", "cv_folds": 2},
    )
    assert created.status_code == 201, created.text
    experiment_id = created.json()["id"]
    response = client.get(f"/api/v1/experiments/{experiment_id}/card")
    assert response.status_code == 200
    payload = response.json()
    assert payload["experiment"] == experiment_id
    assert payload["markdown"].startswith("# Model card: api card")
    assert client.get("/api/v1/experiments/missing/card").status_code == 404
