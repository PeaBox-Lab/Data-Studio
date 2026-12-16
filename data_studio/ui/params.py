"""Smart parameter defaults for the desktop Analyze/Process forms.

Qt-free and unit-testable. The old form builder defaulted almost every
column parameter to the first numeric column, which on a file like
``sample-customers-100000.csv`` (only an ``Index`` column is numeric)
guaranteed failures: crosstab row == column, regression response ==
predictor, a text id picked as the time axis, and so on. This module
inspects the loaded table once and suggests role-appropriate columns:
measures for values, low-cardinality categories for groups, genuinely
parseable dates for time, and distinct columns for row/column pairs.
Users can still override every suggestion in the form.
"""

from __future__ import annotations

import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pandas as pd

_ID_NAMES = {"index", "id", "idx", "row", "rowid", "row id", "unnamed: 0"}
_ID_SUFFIXES = ("_id", "_key", "_code", " id")


def _is_id_name(name: str) -> bool:
    lowered = str(name).strip().casefold()
    return lowered in _ID_NAMES or lowered.endswith(_ID_SUFFIXES)


def _parseable_dates(series: pd.Series, sample: pd.Series) -> bool:
    values = sample.dropna()
    if values.empty:
        return False
    unique = values.astype(str).unique()[:500]
    if len(unique) < 1:
        return False
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            parsed = pd.to_datetime(pd.Series(unique), errors="coerce", format="mixed")
        except (TypeError, ValueError):
            parsed = pd.to_datetime(pd.Series(unique), errors="coerce")
    return float(parsed.notna().mean()) >= 0.9


def _is_sequential(series: pd.Series) -> bool:
    values = pd.to_numeric(series, errors="coerce").dropna()
    if len(values) < 10 or values.nunique() != len(values):
        return False
    ordered = values.sort_values()
    return bool((ordered.diff().dropna() == 1).all())


@dataclass(frozen=True)
class ColumnProfile:
    """Role classifications used to suggest sensible defaults."""

    all: tuple[str, ...]
    numeric: tuple[str, ...]
    measures: tuple[str, ...]
    identifiers: tuple[str, ...]
    dates: tuple[str, ...]
    categoricals: tuple[str, ...]
    binaries: tuple[str, ...]
    binary_numeric: tuple[str, ...]
    text: tuple[str, ...] = ()

    def first(
        self, *groups: tuple[str, ...], exclude: frozenset[str] = frozenset()
    ) -> str | None:
        for group in groups:
            for name in group:
                if name not in exclude:
                    return name
        return None


def inspect_columns(df: pd.DataFrame, *, sample_rows: int = 20_000) -> ColumnProfile:
    """Classify columns from a bounded sample (fast on 100k+ row tables)."""

    sample = df.head(sample_rows) if len(df) > sample_rows else df
    names = tuple(str(column) for column in df.columns)
    numeric: list[str] = []
    measures: list[str] = []
    identifiers: list[str] = []
    dates: list[str] = []
    categoricals: list[tuple[int, int, str]] = []
    binaries: list[str] = []
    binary_numeric: list[str] = []
    text_columns: list[str] = []

    for position, column in enumerate(df.columns):
        name = str(column)
        series = sample[column]
        is_numeric = pd.api.types.is_numeric_dtype(series.dtype)
        is_datetime = pd.api.types.is_datetime64_any_dtype(series.dtype)
        non_null = int(series.notna().sum())
        distinct = int(series.nunique(dropna=True)) if non_null else 0

        sequential = bool(is_numeric and distinct >= 10 and _is_sequential(series))
        id_like = _is_id_name(name) or sequential
        # Near-unique text columns (customer ids, emails) are identifiers for
        # grouping purposes even when their name says otherwise.
        near_unique = non_null >= 100 and distinct >= 0.99 * non_null

        if is_numeric:
            numeric.append(name)
            if id_like:
                identifiers.append(name)
            else:
                measures.append(name)
        elif id_like or near_unique:
            identifiers.append(name)

        if not is_numeric and not is_datetime:
            text_columns.append(name)

        if is_datetime or (not is_numeric and _parseable_dates(series, series)):
            dates.append(name)
        elif (
            not is_numeric
            and not id_like
            and not near_unique
            and 2 <= distinct <= 1000
        ):
            categoricals.append((distinct, position, name))

        if distinct == 2 and not id_like:
            binaries.append(name)
            if is_numeric or pd.api.types.is_bool_dtype(series.dtype):
                binary_numeric.append(name)

    categoricals.sort()
    return ColumnProfile(
        all=names,
        numeric=tuple(numeric),
        measures=tuple(measures),
        identifiers=tuple(identifiers),
        dates=tuple(dates),
        categoricals=tuple(name for _, _, name in categoricals),
        binaries=tuple(binaries),
        binary_numeric=tuple(binary_numeric),
        text=tuple(text_columns),
    )


_TEXT_STEPS = frozenset(
    {
        "trim_text",
        "replace_text",
        "normalize_text",
        "extract_text",
        "split_text",
        "concat_columns",
        "text_before",
        "text_after",
        "pad_text",
        "replace_values",
        "split_to_rows",
    }
)


def _columns_suggestion(
    param_name: str,
    analysis_name: str,
    profile: ColumnProfile,
    chosen: frozenset[str],
) -> list[str] | None:
    if analysis_name == "quality_profile":
        return list(profile.all)
    if analysis_name in _TEXT_STEPS:
        pool = [name for name in profile.text if name not in chosen]
        return pool or None
    if param_name == "predictors":
        pool = [name for name in profile.measures if name not in chosen]
        if not pool:
            pool = [name for name in profile.numeric if name not in chosen]
        return pool or None
    if param_name == "columns":
        pool = list(profile.measures)
        if analysis_name == "correlation" and len(pool) < 2:
            pool = list(profile.numeric)
        if not pool:
            pool = list(profile.numeric)
        return pool or None
    pool = list(profile.measures) or list(profile.numeric)
    return pool or None


def _column_suggestion(
    param_name: str,
    analysis_name: str,
    profile: ColumnProfile,
    chosen: frozenset[str],
) -> str | None:
    if param_name == "time":
        return profile.first(
            profile.dates, profile.identifiers, profile.numeric, exclude=chosen
        )
    if param_name == "value":
        if analysis_name in {
            "time_series_summary",
            "acf_pacf",
            "seasonal_decompose",
            "trend_test",
            "arima_forecast",
        }:
            return profile.first(
                profile.measures,
                profile.numeric,
                profile.identifiers,
                profile.all,
                exclude=chosen,
            )
        return profile.first(profile.measures, profile.numeric, exclude=chosen)
    if param_name == "response":
        if analysis_name == "logistic_regression":
            return profile.first(
                profile.binary_numeric,
                profile.binaries,
                profile.measures,
                profile.numeric,
                exclude=chosen,
            )
        return profile.first(profile.measures, profile.numeric, exclude=chosen)
    if param_name == "row":
        return profile.first(
            profile.categoricals, profile.binaries, profile.all, exclude=chosen
        )
    if param_name == "column":
        if analysis_name in {"crosstab", "chi_square"}:
            return profile.first(
                profile.categoricals, profile.binaries, profile.all, exclude=chosen
            )
        if analysis_name == "proportion_test":
            return profile.first(
                profile.binary_numeric,
                profile.binaries,
                profile.categoricals,
                profile.all,
                exclude=chosen,
            )
        if analysis_name == "value_counts":
            return profile.first(
                profile.categoricals, profile.binaries, profile.all, exclude=chosen
            )
        return profile.first(
            profile.measures, profile.categoricals, profile.all, exclude=chosen
        )
    if param_name == "group":
        if analysis_name in {"t_test", "proportion_test"}:
            # Optional and only valid with exactly two groups; omit rather
            # than guess a many-valued column.
            return profile.first(
                profile.binary_numeric, profile.binaries, exclude=chosen
            )
        return profile.first(
            profile.categoricals, profile.binaries, exclude=chosen
        )
    if param_name == "duration":
        return profile.first(profile.measures, profile.numeric, exclude=chosen)
    if param_name == "event":
        # Survival event indicators are usually binary; measures are only a
        # fallback (a first numeric column is rarely a 0/1 indicator).
        return profile.first(
            profile.binary_numeric,
            profile.binaries,
            profile.measures,
            profile.numeric,
            exclude=chosen,
        )
    if param_name == "weights":
        return profile.first(profile.measures, profile.numeric, exclude=chosen)
    if param_name == "strata":
        return profile.first(
            profile.categoricals, profile.binaries, exclude=chosen
        )
    if param_name == "other":
        return profile.first(profile.measures, profile.numeric, exclude=chosen)
    if analysis_name in _TEXT_STEPS:
        return profile.first(profile.text, profile.categoricals, exclude=chosen)
    if analysis_name == "date_parse":
        return profile.first(profile.text, profile.dates, exclude=chosen)
    return profile.first(
        profile.measures,
        profile.categoricals,
        profile.dates,
        profile.all,
        exclude=chosen,
    )


def suggest_params(
    params_spec: Sequence[Mapping[str, Any]],
    profile: ColumnProfile,
    *,
    analysis_name: str = "",
) -> dict[str, Any]:
    """Suggest values for one catalog entry, honouring distinctness rules."""

    suggestions: dict[str, Any] = {}
    chosen: set[str] = set()
    for param in params_spec:
        name = str(param.get("name", ""))
        kind = str(param.get("kind", "any"))
        if not name:
            continue
        value: Any = None
        if kind == "columns":
            value = _columns_suggestion(name, analysis_name, profile, frozenset(chosen))
        elif kind == "column":
            value = _column_suggestion(
                name, analysis_name, profile, frozenset(chosen)
            )
        elif param.get("default") is not None:
            value = param.get("default")
        if value is None:
            continue
        suggestions[name] = value
        if kind == "column" and isinstance(value, str):
            chosen.add(value)
        elif kind == "columns" and isinstance(value, list):
            chosen.update(str(item) for item in value)
    return suggestions


__all__ = ["ColumnProfile", "inspect_columns", "suggest_params"]
