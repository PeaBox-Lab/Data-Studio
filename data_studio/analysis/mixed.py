"""Linear mixed model with a random intercept per group, fitted by REML.

The model is ``y_ij = x_ij . beta + b_i + e_ij`` with ``b_i ~ N(0, sigma_b^2)``
and ``e_ij ~ N(0, sigma^2)``. Estimation profiles the REML criterion over the
variance ratio ``lambda = sigma_b^2 / sigma^2 >= 0``: for a given lambda the
fixed effects are GLS (each group's covariance inverse is applied with the
Sherman-Morrison identity, never forming dense per-group matrices), ``sigma^2``
is profiled in closed form, and the one-dimensional profile criterion is
minimized by a deterministic log-grid search plus bounded refinement. Random
intercepts are the usual EBLUPs. All numerics are NumPy/SciPy.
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
from ._common import (
    NUMERIC_TYPES,
    num,
    p_text,
    p_value,
    require_columns,
    result,
    sort_key,
    unique_labels,
)
from .registry import AnalysisContext, AnalysisDefinition, AnalysisError

MAX_RANDOM_EFFECT_ROWS = 50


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
    rows = table.engine.query(f"SELECT {selected} FROM {wrap(table)} AS _mixed")
    return pd.DataFrame(rows, columns=list(columns))


# -- REML machinery ---------------------------------------------------------
#
# For group i with n_i rows, V_i = sigma^2 (I + lambda J) and
# W_i = (I + lambda J)^-1 = I - (lambda / (1 + lambda n_i)) J, applied without
# forming matrices:  W v = v - c * sum(v),  W X = X - c * 1 (1'X).


def _apply_w(matrix: np.ndarray, lam: float) -> np.ndarray:
    """Apply (I + lam J)^-1 to rows of a 2-D block (or a 1-D vector)."""

    n = matrix.shape[0]
    if lam == 0.0 or n == 0:
        return matrix.copy()
    c = lam / (1.0 + lam * n)
    sums = matrix.sum(axis=0)
    if matrix.ndim == 1:
        return matrix - c * float(sums)
    return matrix - c * sums


def _profile_criterion(
    lam: float,
    blocks: Sequence[tuple[np.ndarray, np.ndarray]],
    n_obs: int,
    n_params: int,
) -> tuple[float, np.ndarray, float, np.ndarray]:
    """REML profile criterion at ``lam`` plus GLS beta, RSS_W and X'WX.

    Returns ``(criterion, beta, rss_w, xtwx)``; criterion is ``inf`` when the
    weighted cross-product is not positive definite at this lambda.
    """

    xtwx = np.zeros((n_params, n_params))
    xtwy = np.zeros(n_params)
    for xs, ys in blocks:
        wx = _apply_w(xs, lam)
        wy = _apply_w(ys, lam)
        xtwx += xs.T @ wx
        xtwy += xs.T @ wy
    eigenvalues = np.linalg.eigvalsh(xtwx)
    if eigenvalues.size == 0 or eigenvalues[0] <= 1e-10 * float(eigenvalues[-1]):
        return math.inf, np.zeros(n_params), math.inf, xtwx
    sign, logdet = np.linalg.slogdet(xtwx)
    if sign <= 0 or not math.isfinite(float(logdet)):
        return math.inf, np.zeros(n_params), math.inf, xtwx
    try:
        beta = np.linalg.solve(xtwx, xtwy)
    except np.linalg.LinAlgError:
        return math.inf, np.zeros(n_params), math.inf, xtwx
    rss_w = 0.0
    logdet_v = 0.0
    for xs, ys in blocks:
        resid = ys - xs @ beta
        rss_w += float(resid @ _apply_w(resid, lam))
        logdet_v += math.log1p(lam * xs.shape[0])
    dof = n_obs - n_params
    if rss_w <= 0.0 or dof <= 0:
        return math.inf, beta, rss_w, xtwx
    criterion = dof * math.log(rss_w / dof) + logdet_v + float(logdet)
    return criterion, beta, rss_w, xtwx


def _fit_reml(
    blocks: Sequence[tuple[np.ndarray, np.ndarray]],
    n_obs: int,
    n_params: int,
) -> tuple[float, np.ndarray, float, np.ndarray]:
    """Minimize the profile criterion over lambda >= 0 (grid + refinement).

    Returns ``(lambda, beta, rss_w, xtwx)`` at the optimum.
    """

    def criterion(lam: float) -> float:
        return _profile_criterion(lam, blocks, n_obs, n_params)[0]

    def criterion_finite(lam: float) -> float:
        value = criterion(lam)
        return value if math.isfinite(value) else 1e100

    grid = [0.0, *np.logspace(-8, 8, 65).tolist()]
    values = [(criterion(lam), lam) for lam in grid]
    best_value, best_lam = min(values)
    if not math.isfinite(best_value):
        raise AnalysisError(
            "The design matrix is singular (collinear predictors or a "
            "constant predictor); the mixed model cannot be fitted."
        )
    if best_lam > 0.0:
        from scipy.optimize import minimize_scalar

        index = grid.index(best_lam)
        lo = grid[index - 1] if index > 0 else 0.0
        hi = grid[index + 1] if index + 1 < len(grid) else best_lam * 10.0
        refined = minimize_scalar(
            criterion_finite,
            bounds=(lo, hi),
            method="bounded",
            options={"xatol": max(lo, hi) * 1e-10 + 1e-12},
        )
        if refined.fun < best_value:
            best_value, best_lam = float(refined.fun), float(refined.x)
    _crit, beta, rss_w, xtwx = _profile_criterion(best_lam, blocks, n_obs, n_params)
    return best_lam, beta, rss_w, xtwx


def linear_mixed_model(context: AnalysisContext, params: Mapping[str, Any]) -> AnalysisResult:
    """Random-intercept linear mixed model fitted by REML."""

    table = context.table
    response_name = params.get("response")
    if not response_name:
        raise AnalysisError("A response column is required.")
    predictors_raw = params.get("predictors") or []
    predictors = [str(name) for name in predictors_raw]
    if not predictors:
        raise AnalysisError("At least one predictor column is required.")
    group_name = params.get("group")
    if not group_name:
        raise AnalysisError("A group column is required.")
    require_columns(table, (response_name,), label="response column")
    require_columns(table, tuple(predictors), label="predictor column")
    require_columns(table, (group_name,), label="group column")
    response_column = str(response_name)
    group_column = str(group_name)
    if table.schema.column(response_column).dtype not in NUMERIC_TYPES:
        raise AnalysisError(f"Response column {response_column!r} must be numeric.")
    for name in predictors:
        if table.schema.column(name).dtype not in NUMERIC_TYPES:
            raise AnalysisError(f"Predictor column {name!r} must be numeric.")
    if len(set([response_column, *predictors, group_column])) != 2 + len(predictors):
        raise AnalysisError("Response, predictors and group must be different columns.")

    confidence = _confidence(params)
    columns = [response_column, *predictors, group_column]
    frame = _load(
        table, columns, numeric=(response_column, *predictors)
    )
    total_rows = len(frame)
    numeric_frame = frame.copy()
    for name in (response_column, *predictors):
        numeric_frame[name] = pd.to_numeric(numeric_frame[name], errors="coerce")
    complete = numeric_frame[[response_column, *predictors]].notna().all(axis=1)
    complete &= frame[group_column].notna()
    dropped = int((~complete).sum())
    frame = numeric_frame.loc[complete].reset_index(drop=True)

    diagnostics: list[Diagnostic] = []
    if dropped:
        diagnostics.append(
            Diagnostic.warning(
                "incomplete_rows",
                f"Excluded {dropped} of {total_rows} row(s) with missing "
                "response, predictor or group values.",
                dropped=dropped,
            )
        )

    raw_groups = sorted(frame[group_column].unique(), key=sort_key)
    if len(raw_groups) < 3:
        raise AnalysisError(
            "A linear mixed model needs at least 3 groups to estimate the "
            f"between-group variance; found {len(raw_groups)}."
        )
    group_labels = unique_labels(raw_groups)
    n_obs = len(frame)
    n_params = 1 + len(predictors)
    if n_obs <= n_params:
        raise AnalysisError(
            f"Only {n_obs} complete observations for {n_params} parameters "
            "(including the intercept); more rows are needed."
        )

    response_values = frame[response_column].to_numpy(dtype=float)
    design = np.column_stack(
        [np.ones(n_obs)] + [frame[name].to_numpy(dtype=float) for name in predictors]
    )
    blocks: list[tuple[np.ndarray, np.ndarray]] = []
    group_sizes: list[int] = []
    for raw in raw_groups:
        mask = (frame[group_column] == raw).to_numpy()
        blocks.append((design[mask], response_values[mask]))
        group_sizes.append(int(mask.sum()))

    lam, beta, rss_w, xtwx = _fit_reml(blocks, n_obs, n_params)
    dof = n_obs - n_params
    sigma2 = rss_w / dof
    if sigma2 <= 0.0:
        raise AnalysisError(
            "Residual variance is zero (the model fits perfectly); variance "
            "components cannot be estimated."
        )
    sigma_b2 = lam * sigma2
    sigma_b = math.sqrt(sigma_b2)
    sigma = math.sqrt(sigma2)
    icc = lam / (1.0 + lam) if lam > 0 else 0.0
    sign, logdet_xtwx = np.linalg.slogdet(xtwx)
    logdet_v = sum(math.log1p(lam * size) for size in group_sizes)
    reml_loglik = -0.5 * (
        dof * (math.log(2.0 * math.pi * sigma2) + 1.0) + logdet_v + float(logdet_xtwx)
    ) if sign > 0 else float("nan")

    cov_beta = sigma2 * np.linalg.inv(xtwx)
    z_crit = float(stats.norm.ppf(0.5 + confidence / 2.0))
    terms = ["Intercept", *predictors]
    effect_rows: list[tuple[Any, ...]] = []
    for index, term in enumerate(terms):
        estimate = float(beta[index])
        se = math.sqrt(max(float(cov_beta[index, index]), 0.0))
        z_value = estimate / se if se > 0 else 0.0
        pvalue = float(2.0 * stats.norm.sf(abs(z_value)))
        effect_rows.append(
            (
                term,
                num(estimate),
                num(se),
                num(z_value),
                num(p_value(pvalue), digits=15),
                num(estimate - z_crit * se),
                num(estimate + z_crit * se),
            )
        )

    if lam <= 0.0:
        diagnostics.append(
            Diagnostic.info(
                "no_between_group_variance",
                "Estimated between-group variance is zero (ICC = 0); the "
                "fit reduces to ordinary least squares.",
            )
        )

    random_rows = []
    for group_label, (xs, ys) in zip(group_labels, blocks, strict=True):
        resid = ys - xs @ beta
        size = xs.shape[0]
        eblup = lam * float(resid.sum()) / (1.0 + lam * size) if lam > 0 else 0.0
        random_rows.append((group_label, size, eblup))
    random_rows.sort(key=lambda row: -abs(row[2]))
    shown_random = random_rows[:MAX_RANDOM_EFFECT_ROWS]
    random_note = None
    if len(random_rows) > MAX_RANDOM_EFFECT_ROWS:
        random_note = (
            f"Showing the {MAX_RANDOM_EFFECT_ROWS} largest absolute random "
            f"intercepts of {len(random_rows)} groups."
        )

    tables = [
        ResultTable(
            title="Fixed effects",
            columns=(
                "term",
                "estimate",
                "standard_error",
                "z",
                "p_value",
                "ci_low",
                "ci_high",
            ),
            rows=tuple(effect_rows),
            note=f"{confidence:.0%} Wald (normal) confidence intervals from the REML fit.",
        ),
        ResultTable(
            title="Variance components",
            columns=("component", "estimate"),
            rows=(
                ("between-group SD", num(sigma_b)),
                ("within-group SD", num(sigma)),
                ("ICC", num(icc)),
                ("groups", len(raw_groups)),
                ("observations", n_obs),
            ),
            note="ICC is the share of residual variation between groups.",
        ),
        ResultTable(
            title="Random intercepts by group",
            columns=("group", "observations", "random_intercept"),
            rows=tuple(
                (group_label, size, num(value))
                for group_label, size, value in shown_random
            ),
            note=random_note,
        ),
    ]

    intercept_estimate = float(beta[0])
    narrative = (
        f"Random-intercept model for {response_column!r} across "
        f"{len(raw_groups)} groups ({n_obs} observations), fitted by REML. "
        f"Between-group SD was {num(sigma_b):g}; within-group SD was "
        f"{num(sigma):g} (ICC {num(icc):g}). The intercept was "
        f"{num(intercept_estimate):g}."
    )
    if len(predictors) == 1:
        estimate = float(beta[1])
        se = math.sqrt(max(float(cov_beta[1, 1]), 0.0))
        z_value = estimate / se if se > 0 else 0.0
        narrative += (
            " Holding the group effect constant, each extra unit of "
            f"{predictors[0]!r} was associated with {num(estimate):g} "
            f"(SE {num(se):g}, p = {p_text(float(2.0 * stats.norm.sf(abs(z_value))))})."
        )

    metrics: dict[str, Any] = {
        "observations": n_obs,
        "groups": len(raw_groups),
        "sigma_between": num(sigma_b),
        "sigma_within": num(sigma),
        "icc": num(icc),
        "reml_loglik": num(reml_loglik),
    }
    return result(
        context,
        "linear_mixed_model",
        "Linear mixed model (random intercept)",
        dict(params),
        tables=tables,
        metrics=metrics,
        diagnostics=diagnostics,
        narrative=narrative,
    )


ANALYSES: tuple[AnalysisDefinition, ...] = (
    AnalysisDefinition(
        name="linear_mixed_model",
        title="Linear mixed model (random intercept)",
        category="mixed",
        description=(
            "Random-intercept linear mixed model fitted by REML: fixed-effect "
            "estimates with standard errors, between/within variance "
            "components, ICC and per-group random intercepts."
        ),
        run=linear_mixed_model,
        params=(
            StepParam(
                "response",
                "column",
                description="Numeric response column.",
            ),
            StepParam(
                "predictors",
                "columns",
                description="Numeric predictor columns (intercept included).",
            ),
            StepParam(
                "group",
                "column",
                description="Grouping column for the random intercepts.",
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
