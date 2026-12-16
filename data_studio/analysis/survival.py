"""Survival analysis: Kaplan-Meier curves, median/RMST summaries and the log-rank test.

The estimator is the standard product-limit (Kaplan-Meier) curve with Greenwood
standard errors and log-log confidence bands, computed here with NumPy/SciPy so
the numbers are explicit and identical on every surface. Subjects contribute a
non-negative duration and an event indicator (1 = the event happened, 0 =
censored at that time); an optional grouping column stratifies the curves and
enables the k-sample log-rank test.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

from ..engine.duckdb_engine import DuckDBTable
from ..kernel.results import AnalysisResult, Diagnostic, ResultTable
from ..kernel.spec import ChartSpec, ChartType, Encoding
from ..steps.registry import StepParam
from ..steps.sql import q, wrap
from ._common import (
    NUMERIC_TYPES,
    label,
    num,
    p_text,
    require_columns,
    result,
    sort_key,
    unique_labels,
)
from .registry import AnalysisContext, AnalysisDefinition, AnalysisError

MAX_GROUPS = 12
MAX_CURVE_POINTS = 400

_EVENT_TRUE = frozenset({"1", "1.0", "true", "t", "yes", "y", "event", "failed", "dead"})
_EVENT_FALSE = frozenset(
    {"0", "0.0", "false", "f", "no", "n", "censored", "alive", "survived"}
)


def _confidence(params: Mapping[str, Any]) -> float:
    value = params.get("confidence")
    confidence = 0.95 if value is None else float(value)
    if not 0.0 < confidence < 1.0:
        raise AnalysisError("Confidence must be strictly between 0 and 1.")
    return confidence


def _event_value(raw: Any) -> int:
    """Map one raw event-indicator cell to 1/0; raise ValueError if unknown."""

    if isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, (int, float, np.integer, np.floating)) and not (
        isinstance(raw, float) and math.isnan(raw)
    ):
        if float(raw) == 1.0:
            return 1
        if float(raw) == 0.0:
            return 0
        raise ValueError(f"numeric value {raw!r}")
    text = str(raw).strip().casefold()
    if text in _EVENT_TRUE:
        return 1
    if text in _EVENT_FALSE:
        return 0
    raise ValueError(f"value {raw!r}")


def _coerce_events(values: Sequence[Any], column: str) -> np.ndarray:
    """Coerce a whole event column, naming the offending values on failure."""

    mapping: dict[Any, int] = {}
    unknown: list[str] = []
    for raw in pd.unique(pd.Series(list(values))):
        try:
            mapping[raw] = _event_value(raw)
        except ValueError:
            unknown.append(label(raw))
    if unknown:
        shown = ", ".join(unknown[:5])
        raise AnalysisError(
            f"Event column {column!r} has unrecognised value(s): {shown}. "
            "Use 1/0, true/false or yes/no (1 = the event happened)."
        )
    return np.array([mapping[value] for value in values], dtype=float)


@dataclass(frozen=True)
class _Curve:
    group_label: str
    subjects: int
    events_total: int
    censored_total: int
    event_times: tuple[float, ...]
    at_risk: tuple[int, ...]
    events_at: tuple[int, ...]
    censored_at: tuple[int, ...]
    survival: tuple[float, ...]
    ci_low: tuple[float, ...]
    ci_high: tuple[float, ...]
    shown: tuple[int, ...]
    median: float | None
    restricted_mean: float
    tau: float


def _shown_indices(count: int) -> tuple[int, ...]:
    """Indices to display, stride-thinned past MAX_CURVE_POINTS (first/last kept)."""

    if count <= MAX_CURVE_POINTS:
        return tuple(range(count))
    stride = math.ceil(count / MAX_CURVE_POINTS)
    indices = list(range(0, count, stride))
    if indices[-1] != count - 1:
        indices.append(count - 1)
    return tuple(indices)


def _compute_curve(
    group_label: str,
    durations: np.ndarray,
    events: np.ndarray,
    confidence: float,
) -> _Curve:
    z = float(stats.norm.ppf(0.5 + confidence / 2.0))
    event_times = np.unique(durations[events == 1.0])
    survival: list[float] = []
    ci_low: list[float] = []
    ci_high: list[float] = []
    at_risk: list[int] = []
    events_at: list[int] = []
    censored_at: list[int] = []

    current = 1.0
    greenwood = 0.0
    for time in event_times:
        at_time = durations == time
        n_risk = int(np.sum(durations >= time))
        n_events = int(np.sum(at_time & (events == 1.0)))
        n_censored = int(np.sum(at_time & (events == 0.0)))
        if n_risk > 0:
            current *= 1.0 - n_events / n_risk
        if n_risk - n_events > 0 and n_events > 0:
            greenwood += n_events / (n_risk * (n_risk - n_events))
        if 0.0 < current < 1.0 and greenwood > 0.0:
            log_survival = math.log(current)
            theta = math.log(-log_survival)
            se_theta = math.sqrt(greenwood) / abs(log_survival)
            low = math.exp(-math.exp(theta + z * se_theta))
            high = math.exp(-math.exp(theta - z * se_theta))
        else:
            low = high = current
        at_risk.append(n_risk)
        events_at.append(n_events)
        censored_at.append(n_censored)
        survival.append(current)
        ci_low.append(min(1.0, max(0.0, low)))
        ci_high.append(min(1.0, max(0.0, high)))

    median: float | None = None
    restricted_mean = 0.0
    previous_time = 0.0
    previous_survival = 1.0
    for time, surv in zip(event_times, survival, strict=True):
        restricted_mean += previous_survival * (float(time) - previous_time)
        if median is None and surv <= 0.5:
            median = float(time)
        previous_time = float(time)
        previous_survival = surv
    tau = float(np.max(durations)) if durations.size else 0.0
    restricted_mean += previous_survival * (tau - previous_time)

    return _Curve(
        group_label=group_label,
        subjects=int(durations.size),
        events_total=int(np.sum(events == 1.0)),
        censored_total=int(np.sum(events == 0.0)),
        event_times=tuple(float(time) for time in event_times),
        at_risk=tuple(at_risk),
        events_at=tuple(events_at),
        censored_at=tuple(censored_at),
        survival=tuple(survival),
        ci_low=tuple(ci_low),
        ci_high=tuple(ci_high),
        shown=_shown_indices(len(event_times)),
        median=median,
        restricted_mean=float(restricted_mean),
        tau=tau,
    )


def _log_rank(
    groups: Sequence[tuple[np.ndarray, np.ndarray]],
) -> tuple[float, int, float] | None:
    """k-sample log-rank test; returns (chi_square, df, p_value) or None."""

    k = len(groups)
    if k < 2:
        return None
    pooled_times = np.unique(
        np.concatenate([d[e == 1.0] for d, e in groups if np.any(e == 1.0)])
    ) if any(np.any(e == 1.0) for _, e in groups) else np.array([])
    observed_minus_expected = np.zeros(k)
    variance = np.zeros((k, k))
    for time in pooled_times:
        n = np.array([float(np.sum(d >= time)) for d, _ in groups])
        d = np.array(
            [float(np.sum((d == time) & (e == 1.0))) for d, e in groups]
        )
        total_n = float(np.sum(n))
        total_d = float(np.sum(d))
        if total_n <= 0 or total_d <= 0:
            continue
        observed_minus_expected += d - total_d * n / total_n
        if total_n > 1:
            factor = total_d * (total_n - total_d) / (total_n * total_n * (total_n - 1.0))
            variance += factor * (np.diag(n) * total_n - np.outer(n, n))
    sub_u = observed_minus_expected[:-1]
    sub_v = variance[:-1, :-1]
    try:
        solved = np.linalg.solve(sub_v, sub_u)
    except np.linalg.LinAlgError:
        return None
    chi_square = max(0.0, float(sub_u @ solved))
    df = k - 1
    pvalue = float(stats.chi2.sf(chi_square, df))
    return chi_square, df, pvalue


def _load_subjects(
    table: DuckDBTable,
    columns: Sequence[str],
    duration_column: str,
) -> pd.DataFrame:
    selected_parts: list[str] = []
    for name in columns:
        if name == duration_column:
            selected_parts.append(f"CAST({q(name)} AS DOUBLE) AS {q(name)}")
        else:
            selected_parts.append(f"{q(name)} AS {q(name)}")
    selection = ", ".join(selected_parts)
    rows = table.engine.query(f"SELECT {selection} FROM {wrap(table)} AS _survival")
    return pd.DataFrame(rows, columns=list(columns))


def kaplan_meier(context: AnalysisContext, params: Mapping[str, Any]) -> AnalysisResult:
    """Kaplan-Meier survival curves with an optional grouped log-rank test."""

    table = context.table
    duration_name = params.get("duration")
    if not duration_name:
        raise AnalysisError("A duration column is required.")
    require_columns(table, (duration_name,), label="duration column")
    if table.schema.column(str(duration_name)).dtype not in NUMERIC_TYPES:
        raise AnalysisError(f"Duration column {duration_name!r} must be numeric.")
    duration_column = str(duration_name)

    event_name = params.get("event")
    if not event_name:
        raise AnalysisError("An event column is required.")
    require_columns(table, (event_name,), label="event column")
    event_column = str(event_name)
    if event_column == duration_column:
        raise AnalysisError("Duration and event must be different columns.")

    group_name = params.get("group")
    group_column = str(group_name) if group_name else None
    if group_column:
        require_columns(table, (group_column,), label="group column")
        if group_column in (duration_column, event_column):
            raise AnalysisError("The grouping column must differ from duration and event.")

    confidence = _confidence(params)
    columns = [duration_column, event_column]
    if group_column:
        columns.append(group_column)
    frame = _load_subjects(table, columns, duration_column)
    total_rows = len(frame)

    durations_all = pd.to_numeric(frame[duration_column], errors="coerce")
    complete = durations_all.notna() & frame[event_column].notna()
    if group_column:
        complete &= frame[group_column].notna()
    frame = frame.loc[complete].reset_index(drop=True)
    durations_series = pd.to_numeric(frame[duration_column], errors="coerce")
    negative = durations_series < 0
    negative_count = int(negative.sum())
    if negative_count:
        frame = frame.loc[~negative].reset_index(drop=True)
        durations_series = durations_series.loc[~negative].reset_index(drop=True)

    diagnostics: list[Diagnostic] = []
    dropped = total_rows - len(frame)
    if dropped > 0:
        diagnostics.append(
            Diagnostic.warning(
                "incomplete_rows",
                f"Excluded {dropped} row(s) with missing or invalid duration, "
                f"event or group values (including {negative_count} with a "
                "negative duration).",
                dropped=dropped,
                negative_durations=negative_count,
            )
        )
    if frame.empty:
        raise AnalysisError(
            "No complete rows remain: every row needs a non-negative duration "
            "and an event value."
        )

    events_all = _coerce_events(list(frame[event_column]), event_column)
    durations_all_values = durations_series.to_numpy(dtype=float)
    if not np.any(events_all == 1.0):
        raise AnalysisError(
            "No events were recorded (the event column is 0 everywhere), so "
            "there is no survival curve to estimate."
        )

    if group_column:
        raw_groups = sorted(frame[group_column].unique(), key=sort_key)
        if len(raw_groups) > MAX_GROUPS:
            raise AnalysisError(
                f"The grouping column has {len(raw_groups)} groups; Kaplan-Meier "
                f"supports at most {MAX_GROUPS} curves. Aggregate to fewer "
                "groups first (e.g. keep the largest categories)."
            )
        group_labels = unique_labels(raw_groups)
        group_masks = [
            (frame[group_column] == raw).to_numpy() for raw in raw_groups
        ]
    else:
        group_labels = ["All subjects"]
        group_masks = [np.ones(len(frame), dtype=bool)]

    curves: list[_Curve] = []
    group_data: list[tuple[np.ndarray, np.ndarray]] = []
    for group_label, mask in zip(group_labels, group_masks, strict=True):
        durations = durations_all_values[mask]
        events = events_all[mask]
        group_data.append((durations, events))
        curves.append(_compute_curve(group_label, durations, events, confidence))

    thinned = [
        curve.group_label
        for curve in curves
        if len(curve.shown) < len(curve.event_times)
    ]
    if thinned:
        diagnostics.append(
            Diagnostic.info(
                "curve_thinned",
                "Curve points are stride-thinned to at most "
                f"{MAX_CURVE_POINTS} per group for display ({', '.join(thinned)}); "
                "medians and restricted means use every event time.",
                groups=thinned,
            )
        )
    for curve in curves:
        if curve.events_total == 0:
            diagnostics.append(
                Diagnostic.warning(
                    "no_events_in_group",
                    f"Group {curve.group_label!r} has no events; its survival "
                    "curve stays at 1.",
                    group=curve.group_label,
                )
            )
        elif curve.median is None:
            diagnostics.append(
                Diagnostic.info(
                    "median_not_reached",
                    f"Median survival was not reached in group "
                    f"{curve.group_label!r} (survival stays above 0.5).",
                    group=curve.group_label,
                )
            )

    log_rank: tuple[float, int, float] | None = None
    if len(curves) >= 2:
        log_rank = _log_rank(group_data)
        if log_rank is None:
            diagnostics.append(
                Diagnostic.warning(
                    "logrank_unavailable",
                    "The log-rank test could not be computed for these groups "
                    "(singular variance); curves are still reported.",
                )
            )

    summary_rows = [
        (
            curve.group_label,
            curve.subjects,
            curve.events_total,
            curve.censored_total,
            num(curve.median),
            num(curve.restricted_mean),
        )
        for curve in curves
    ]
    curve_rows: list[tuple[Any, ...]] = []
    for curve in curves:
        for index in curve.shown:
            curve_rows.append(
                (
                    curve.group_label,
                    num(curve.event_times[index]),
                    curve.at_risk[index],
                    curve.events_at[index],
                    curve.censored_at[index],
                    num(curve.survival[index]),
                    num(curve.ci_low[index]),
                    num(curve.ci_high[index]),
                )
            )

    tables = [
        ResultTable(
            title="Survival summary",
            columns=(
                "group",
                "subjects",
                "events",
                "censored",
                "median_survival",
                "restricted_mean_survival",
            ),
            rows=tuple(summary_rows),
            note=(
                "Restricted mean survival is the area under the curve up to "
                "each group's largest observed time; median survival is the "
                "first time the curve reaches 0.5 (empty when not reached)."
            ),
        ),
        ResultTable(
            title="Kaplan-Meier curve",
            columns=(
                "group",
                "time",
                "at_risk",
                "events",
                "censored",
                "survival",
                "ci_low",
                "ci_high",
            ),
            rows=tuple(curve_rows),
            note=(
                f"Survival just after each event time, with "
                f"{confidence:.0%} log-log (Greenwood) confidence bands."
            ),
        ),
    ]

    subjects = int(sum(curve.subjects for curve in curves))
    total_events = int(sum(curve.events_total for curve in curves))
    total_censored = int(sum(curve.censored_total for curve in curves))
    metrics: dict[str, Any] = {
        "subjects": subjects,
        "events": total_events,
        "censored": total_censored,
        "groups": len(curves),
    }
    if len(curves) == 1:
        metrics["median_survival"] = num(curves[0].median)
        metrics["restricted_mean_survival"] = num(curves[0].restricted_mean)
    if log_rank is not None:
        chi_square, df, pvalue = log_rank
        metrics["logrank_chi_square"] = num(chi_square)
        metrics["logrank_df"] = df
        metrics["logrank_p_value"] = num(pvalue, digits=15)

    chart_records: list[dict[str, Any]] = []
    for curve in curves:
        previous_survival = 1.0
        chart_records.append(
            {"time": 0.0, "survival": 1.0, "group": curve.group_label}
        )
        for index in curve.shown:
            time = curve.event_times[index]
            chart_records.append(
                {"time": time, "survival": previous_survival, "group": curve.group_label}
            )
            chart_records.append(
                {
                    "time": time,
                    "survival": curve.survival[index],
                    "group": curve.group_label,
                }
            )
            previous_survival = curve.survival[index]
        if curve.event_times and curve.tau > curve.event_times[curve.shown[-1]]:
            chart_records.append(
                {"time": curve.tau, "survival": previous_survival, "group": curve.group_label}
            )
    charts = (
        ChartSpec(
            chart_type=ChartType.LINE,
            title="Kaplan-Meier survival curves",
            encoding=Encoding(
                x="time",
                y="survival",
                color="group" if len(curves) >= 2 else None,
            ),
            data=tuple(chart_records),
        ),
    )

    if len(curves) == 1:
        curve = curves[0]
        median_text = (
            f"Median survival was {num(curve.median):g}."
            if curve.median is not None
            else "Median survival was not reached (survival stays above 0.5)."
        )
        narrative = (
            f"Kaplan-Meier estimate from {subjects} subject(s) "
            f"({total_events} event(s), {total_censored} censored) using "
            f"{duration_column!r} and {event_column!r}. {median_text} "
            f"Restricted mean survival to time {num(curve.tau):g} was "
            f"{num(curve.restricted_mean):g}."
        )
    else:
        narrative = (
            f"Kaplan-Meier curves for {len(curves)} group(s) from {subjects} "
            f"subject(s) ({total_events} event(s), {total_censored} censored)."
        )
        if log_rank is not None:
            chi_square, df, pvalue = log_rank
            narrative += (
                f" Survival differed across groups by the log-rank test "
                f"(chi-square {num(chi_square):g}, df {df}, "
                f"p = {p_text(pvalue)})."
            )

    return result(
        context,
        "kaplan_meier",
        "Kaplan-Meier survival",
        dict(params),
        tables=tables,
        metrics=metrics,
        diagnostics=diagnostics,
        narrative=narrative,
        charts=charts,
    )


ANALYSES: tuple[AnalysisDefinition, ...] = (
    AnalysisDefinition(
        name="kaplan_meier",
        title="Kaplan-Meier survival",
        category="survival",
        description=(
            "Estimate survival over time from a duration column and an event "
            "indicator (1 = event, 0 = censored), with medians, restricted "
            "mean survival, Greenwood confidence bands and an optional "
            "grouped log-rank test."
        ),
        run=kaplan_meier,
        params=(
            StepParam(
                "duration",
                "column",
                description="Time-to-event (or follow-up) column; numeric, >= 0.",
            ),
            StepParam(
                "event",
                "column",
                description="Event indicator: 1/0, true/false or yes/no.",
            ),
            StepParam(
                "group",
                "column",
                required=False,
                description="Optional grouping column to compare curves.",
            ),
            StepParam(
                "confidence",
                "number",
                required=False,
                default=0.95,
                description="Confidence level for the survival bands (0-1).",
            ),
        ),
    ),
)
