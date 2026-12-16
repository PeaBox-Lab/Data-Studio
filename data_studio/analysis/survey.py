"""Survey-weighted estimation: design-based means and totals with standard errors.

For stratified samples with unequal selection probabilities, the Horvitz-Thompson
style weighted mean/total are the headline numbers — but the plain weighted
standard deviation understates uncertainty. This analysis reports Taylor-
linearized (with-replacement, within-stratum) standard errors, the usual
design-based variance estimator: each stratum contributes
``n_h/(n_h - 1) * sum((z_i - zbar_h)^2)`` of its linearized values ``z``, where
``z = w*(x - mean)/W`` for the mean and ``z = w*x`` for the total. Singleton
strata contribute no variance (the standard certainty/singleton convention)
and are reported in a diagnostic. Numbers use NumPy/SciPy only, like every
other built-in analysis.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats

from ..engine.duckdb_engine import DuckDBTable
from ..kernel.results import AnalysisResult, Diagnostic, ResultTable
from ..steps.registry import StepParam
from ..steps.sql import q, wrap
from ._common import NUMERIC_TYPES, num, require_columns, result
from .registry import AnalysisContext, AnalysisDefinition, AnalysisError


def _confidence(params: Mapping[str, Any]) -> float:
    value = params.get("confidence")
    confidence = 0.95 if value is None else float(value)
    if not 0.0 < confidence < 1.0:
        raise AnalysisError("Confidence must be strictly between 0 and 1.")
    return confidence


def _load(
    table: DuckDBTable, columns: Sequence[str], numeric: Sequence[str]
) -> pd.DataFrame:
    numeric_set = set(numeric)
    selected = ", ".join(
        (
            f"CAST({q(name)} AS DOUBLE) AS {q(name)}"
            if name in numeric_set
            else f"{q(name)} AS {q(name)}"
        )
        for name in columns
    )
    rows = table.engine.query(f"SELECT {selected} FROM {wrap(table)} AS _survey")
    return pd.DataFrame(rows, columns=list(columns))


def _linearized_variance(
    z: np.ndarray, strata_codes: np.ndarray, n_strata: int
) -> tuple[float, int]:
    """Stratified with-replacement variance of a linearized total.

    Returns ``(variance, singleton_strata)``. Singleton strata contribute 0.
    """

    variance = 0.0
    singletons = 0
    for code in range(n_strata):
        values = z[strata_codes == code]
        n_h = values.size
        if n_h == 0:
            continue
        if n_h == 1:
            singletons += 1
            continue
        variance += (n_h / (n_h - 1.0)) * float(np.sum((values - values.mean()) ** 2))
    return variance, singletons


def survey_estimates(context: AnalysisContext, params: Mapping[str, Any]) -> AnalysisResult:
    """Weighted mean and total with design-based (linearized) standard errors."""

    table = context.table
    value_name = params.get("value")
    if not value_name:
        raise AnalysisError("A value column is required.")
    weights_name = params.get("weights")
    if not weights_name:
        raise AnalysisError("A weights column is required.")
    require_columns(table, (value_name,), label="value column")
    require_columns(table, (weights_name,), label="weights column")
    if table.schema.column(str(value_name)).dtype not in NUMERIC_TYPES:
        raise AnalysisError(f"Value column {value_name!r} must be numeric.")
    if table.schema.column(str(weights_name)).dtype not in NUMERIC_TYPES:
        raise AnalysisError(f"Weights column {weights_name!r} must be numeric.")
    value_column = str(value_name)
    weights_column = str(weights_name)
    if value_column == weights_column:
        raise AnalysisError("Value and weights must be different columns.")

    strata_name = params.get("strata")
    strata_column = str(strata_name) if strata_name else None
    if strata_column:
        require_columns(table, (strata_column,), label="strata column")
        if strata_column in (value_column, weights_column):
            raise AnalysisError("The strata column must differ from value and weights.")

    confidence = _confidence(params)
    columns = [value_column, weights_column]
    if strata_column:
        columns.append(strata_column)
    frame = _load(table, columns, numeric=(value_column, weights_column))

    values_series = pd.to_numeric(frame[value_column], errors="coerce")
    weights_series = pd.to_numeric(frame[weights_column], errors="coerce")
    complete = values_series.notna() & weights_series.notna()
    if strata_column:
        complete &= frame[strata_column].notna()
    missing_count = int((~complete).sum())
    frame = frame.loc[complete].reset_index(drop=True)
    values_series = values_series.loc[complete].reset_index(drop=True)
    weights_series = weights_series.loc[complete].reset_index(drop=True)

    diagnostics: list[Diagnostic] = []
    if missing_count:
        diagnostics.append(
            Diagnostic.warning(
                "incomplete_rows",
                f"Excluded {missing_count} row(s) with missing value, weight "
                "or strata values.",
                dropped=missing_count,
            )
        )
    non_positive = weights_series <= 0
    invalid_weights = int(non_positive.sum())
    if invalid_weights:
        diagnostics.append(
            Diagnostic.warning(
                "invalid_weights",
                f"Excluded {invalid_weights} row(s) with zero or negative "
                "weights; survey weights must be positive.",
                dropped=invalid_weights,
            )
        )
        keep = ~non_positive
        frame = frame.loc[keep].reset_index(drop=True)
        values_series = values_series.loc[keep].reset_index(drop=True)
        weights_series = weights_series.loc[keep].reset_index(drop=True)

    n = len(frame)
    if n < 2:
        raise AnalysisError(
            "Survey estimation needs at least two complete observations with "
            "positive weights."
        )

    values = values_series.to_numpy(dtype=float)
    weights = weights_series.to_numpy(dtype=float)
    if strata_column:
        codes, _uniques = pd.factorize(frame[strata_column], sort=False)
        strata_codes = np.asarray(codes, dtype=int)
        n_strata = int(strata_codes.max()) + 1
    else:
        strata_codes = np.zeros(n, dtype=int)
        n_strata = 1

    weight_sum = float(np.sum(weights))
    weighted_total = float(np.sum(weights * values))
    weighted_mean = weighted_total / weight_sum

    z_mean = weights * (values - weighted_mean) / weight_sum
    z_total = weights * values
    var_mean, singletons_mean = _linearized_variance(z_mean, strata_codes, n_strata)
    var_total, _singletons_total = _linearized_variance(z_total, strata_codes, n_strata)
    se_mean = math.sqrt(max(var_mean, 0.0))
    se_total = math.sqrt(max(var_total, 0.0))

    df = n - n_strata
    if df >= 1:
        critical = float(stats.t.ppf(0.5 + confidence / 2.0, df))
    else:
        critical = float(stats.norm.ppf(0.5 + confidence / 2.0))
    mean_low = weighted_mean - critical * se_mean
    mean_high = weighted_mean + critical * se_mean
    total_low = weighted_total - critical * se_total
    total_high = weighted_total + critical * se_total
    effective_n = weight_sum * weight_sum / float(np.sum(weights**2))

    if singletons_mean:
        diagnostics.append(
            Diagnostic.info(
                "singleton_strata",
                f"{singletons_mean} stratum/strata contain a single observation "
                "and contribute no variance (certainty convention); standard "
                "errors may be understated.",
                singleton_strata=singletons_mean,
            )
        )

    design_note = (
        "Stratified Taylor-linearized standard errors (with-replacement within "
        "strata)"
        if strata_column
        else "Taylor-linearized standard errors (single-stratum design)"
    )
    table_result = ResultTable(
        title="Survey-weighted estimates",
        columns=("estimate", "value", "standard_error", "ci_low", "ci_high"),
        rows=(
            ("mean", num(weighted_mean), num(se_mean), num(mean_low), num(mean_high)),
            (
                "total",
                num(weighted_total),
                num(se_total),
                num(total_low),
                num(total_high),
            ),
        ),
        note=(
            f"{design_note}; {confidence:.0%} intervals use a t critical value "
            f"with {max(df, 1)} degree(s) of freedom ({n} observations minus "
            f"{n_strata} strata)."
        ),
    )

    metrics: dict[str, Any] = {
        "subjects": n,
        "weight_sum": num(weight_sum),
        "effective_n": num(effective_n),
        "strata": n_strata,
        "degrees_of_freedom": max(df, 1),
        "mean": num(weighted_mean),
        "mean_se": num(se_mean),
        "mean_ci_low": num(mean_low),
        "mean_ci_high": num(mean_high),
        "total": num(weighted_total),
        "total_se": num(se_total),
        "total_ci_low": num(total_low),
        "total_ci_high": num(total_high),
    }

    narrative = (
        f"Weighted mean of {value_column!r} was {num(weighted_mean):g} "
        f"(standard error {num(se_mean):g}, {confidence:.0%} CI "
        f"{num(mean_low):g} to {num(mean_high):g}) from {n} observation(s) "
        f"with weight sum {num(weight_sum):g} (effective sample size "
        f"{num(effective_n):g}). Weighted total was {num(weighted_total):g} "
        f"(standard error {num(se_total):g})."
    )

    return result(
        context,
        "survey_estimates",
        "Survey-weighted estimates",
        dict(params),
        tables=(table_result,),
        metrics=metrics,
        diagnostics=diagnostics,
        narrative=narrative,
    )


ANALYSES: tuple[AnalysisDefinition, ...] = (
    AnalysisDefinition(
        name="survey_estimates",
        title="Survey-weighted estimates",
        category="survey",
        description=(
            "Design-based weighted mean and total with Taylor-linearized "
            "standard errors for stratified samples with unequal weights."
        ),
        run=survey_estimates,
        params=(
            StepParam(
                "value",
                "column",
                description="Numeric value column to estimate.",
            ),
            StepParam(
                "weights",
                "column",
                description="Positive survey-weight column.",
            ),
            StepParam(
                "strata",
                "column",
                required=False,
                description="Optional strata column for the design.",
            ),
            StepParam(
                "confidence",
                "number",
                required=False,
                default=0.95,
                description="Confidence level for intervals (0-1).",
            ),
        ),
    ),
)
