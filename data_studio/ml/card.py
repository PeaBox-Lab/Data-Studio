"""Model cards: a deterministic Markdown summary of one experiment.

A card is generated from the saved record only (plus an optional monitoring
report), so it can be written to a file, attached to a review or printed by the CLI
without touching the data again.
"""

from __future__ import annotations

from typing import Any

from .store import ExperimentRecord


def _number(value: Any) -> str:
    return f"{float(value):.6f}"


def _reproduce(record: ExperimentRecord) -> str:
    spec = record.spec
    parts = [
        "data-studio experiment-run <project>",
        f'--name "{spec.name}"',
        f"--target {spec.target}",
        f"--task {spec.task}",
    ]
    if spec.features:
        parts.append(f'--features "{",".join(spec.features)}"')
    if spec.dataset:
        parts.append(f"--dataset {spec.dataset}")
    if not spec.use_pipeline:
        parts.append("--raw")
    parts.extend(
        [
            f"--test-fraction {spec.test_fraction}",
            f"--seed {spec.seed}",
        ]
    )
    if spec.metric:
        parts.append(f"--metric {spec.metric}")
    if spec.cv_folds:
        parts.append(f"--cv-folds {spec.cv_folds}")
    return " ".join(parts)


def model_card(
    record: ExperimentRecord, monitor: dict[str, Any] | None = None
) -> str:
    """Render one experiment as Markdown."""

    spec = record.spec
    feature_text = (
        ", ".join(f"`{name}`" for name in spec.features)
        if spec.features
        else "all other columns"
    )
    rows_text = f" ({spec.cv_folds}-fold CV)" if spec.cv_folds else " (holdout)"
    lines = [
        f"# Model card: {record.name}",
        "",
        f"- **Experiment:** `{record.id}`",
        f"- **Created:** {record.created_at}",
        f"- **Dataset:** {spec.dataset or 'active dataset'}"
        f" ({'pipeline output' if spec.use_pipeline else 'raw dataset'})",
        f"- **Task:** {spec.task}",
        f"- **Target:** `{spec.target}`",
        f"- **Features:** {feature_text}",
        f"- **Rows:** {record.train_rows} train / {record.test_rows} test{rows_text}",
        f"- **Seed:** {spec.seed}",
        f"- **Fingerprint:** `{record.fingerprint}`",
        "",
        "## Metrics",
        "",
        f"Primary metric: **{record.metric}** = **{_number(record.score)}**",
        "",
        "| Metric | Value | Std dev |",
        "|---|---|---|",
    ]
    for name in sorted(record.metrics):
        spread = record.metric_std.get(name)
        lines.append(
            f"| {name} | {_number(record.metrics[name])} | "
            f"{_number(spread) if spread is not None else '-'} |"
        )
    if record.folds:
        lines.extend(["", "## Folds", "", "| Fold | Train | Test | Metrics |", "|---|---|---|---|"])
        for fold in record.folds:
            metrics = ", ".join(
                f"{name} {_number(value)}" for name, value in sorted(fold["metrics"].items())
            )
            lines.append(
                f"| {fold['fold']} | {fold['train_rows']} | {fold['test_rows']} | {metrics} |"
            )
    if record.confusion:
        labels = record.confusion.get("labels", [])
        matrix = record.confusion.get("matrix", [])
        lines.extend(
            [
                "",
                "## Confusion matrix",
                "",
                "| actual \\ predicted | " + " | ".join(labels) + " |",
                "|---|" + "---|" * len(labels),
            ]
        )
        for label, row in zip(labels, matrix, strict=False):
            lines.append(f"| {label} | " + " | ".join(str(value) for value in row) + " |")
    if record.importance:
        lines.extend(
            [
                "",
                "## Feature importance (permutation)",
                "",
                "| Feature | Kind | Importance |",
                "|---|---|---|",
            ]
        )
        for item in record.importance[:10]:
            lines.append(
                f"| {item['feature']} | {item.get('kind', '-')} | "
                f"{_number(item['importance'])} |"
            )
    profile_columns = record.profile.get("columns", {})
    if profile_columns:
        lines.extend(
            [
                "",
                "## Reference profile",
                "",
                f"{record.profile.get('rows', 0)} rows, {len(profile_columns)} columns: "
                + ", ".join(
                    f"`{name}` ({payload.get('kind', 'unknown')})"
                    for name, payload in profile_columns.items()
                ),
            ]
        )
    if monitor:
        lines.extend(
            [
                "",
                "## Monitoring",
                "",
                f"- **Status:** {monitor.get('status', 'unknown')} "
                f"(PSI {_number(monitor.get('score', 0.0))})",
                f"- **Thresholds:** watch "
                f"{monitor.get('thresholds', {}).get('watch')}, drift "
                f"{monitor.get('thresholds', {}).get('drift')}",
            ]
        )
        drifted = monitor.get("drifted") or []
        lines.append(
            f"- **Drifted columns:** {', '.join(drifted) if drifted else 'none'}"
        )
        for column in monitor.get("columns", []):
            if column.get("psi") is None:
                continue
            lines.append(
                f"  - `{column['name']}`: {column['status']} "
                f"(PSI {_number(column['psi'])})"
            )
    else:
        lines.extend(
            [
                "",
                "## Monitoring",
                "",
                "No monitoring report yet. Run `data-studio experiment-monitor` "
                "after new data arrives.",
            ]
        )
    lines.extend(
        [
            "",
            "## Reproduce",
            "",
            "```powershell",
            _reproduce(record),
            "```",
            "",
        ]
    )
    return "\n".join(lines)


__all__ = ["model_card"]
