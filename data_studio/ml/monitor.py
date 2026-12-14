"""Monitoring: dataset profiles and population-stability drift.

An experiment saves a reference profile of the columns it used. Later runs compare a
fresh profile against it with PSI (population stability index), the usual rule of thumb
being ``< 0.1`` stable, ``0.1 - 0.25`` watch and ``> 0.25`` drift. The report is plain
JSON so it can live beside the experiment and be shown by the CLI or the API.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from .features import MISSING_CATEGORY, label_value

WATCH_THRESHOLD = 0.1
DRIFT_THRESHOLD = 0.25
_EPSILON = 1e-6
_BIN_COUNT = 10
_TOP_CATEGORIES = 10


def _is_numeric(series: pd.Series) -> bool:
    return bool(
        pd.api.types.is_numeric_dtype(series)
        and not pd.api.types.is_bool_dtype(series)
    )


def _finite(values: np.ndarray) -> np.ndarray:
    values = np.asarray(values, dtype=float)
    return values[np.isfinite(values)]


def _numeric_profile(series: pd.Series) -> dict[str, Any]:
    values = pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)
    finite = _finite(values)
    missing = int(len(values) - finite.size)
    if not finite.size:
        return {
            "kind": "numeric",
            "count": 0,
            "missing": missing,
            "mean": 0.0,
            "std": 0.0,
            "min": 0.0,
            "max": 0.0,
            "edges": [],
            "shares": [],
        }
    quantiles = np.unique(np.quantile(finite, np.linspace(0, 1, _BIN_COUNT + 1)))
    inner = [float(edge) for edge in quantiles[1:-1]]
    counts, _ = np.histogram(
        finite, bins=[-np.inf, *inner, np.inf] if inner else [-np.inf, np.inf]
    )
    shares = (counts / counts.sum()).tolist()
    return {
        "kind": "numeric",
        "count": int(finite.size),
        "missing": missing,
        "mean": float(finite.mean()),
        "std": float(finite.std()),
        "min": float(finite.min()),
        "max": float(finite.max()),
        "edges": inner,
        "shares": [float(share) for share in shares],
    }


def _categorical_profile(series: pd.Series) -> dict[str, Any]:
    labels = [label_value(value) for value in series.to_numpy(dtype=object)]
    counts: dict[str, int] = {}
    for label in labels:
        counts[label] = counts.get(label, 0) + 1
    total = len(labels) or 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    top: list[tuple[str, float]] = [
        (label, float(count) / total) for label, count in ordered[:_TOP_CATEGORIES]
    ]
    covered = sum(share for _, share in top)
    return {
        "kind": "categorical",
        "count": len(labels),
        "missing": counts.get(MISSING_CATEGORY, 0),
        "top": top,
        "other": max(0.0, 1.0 - covered),
        "distinct": len(counts),
    }


def profile_frame(frame: pd.DataFrame, columns: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """Summarise the columns an experiment used."""

    if not isinstance(frame, pd.DataFrame):
        raise TypeError("profile_frame expects a pandas DataFrame.")
    payload: dict[str, Any] = {}
    for name in columns:
        if name not in frame.columns:
            continue
        series = frame[name]
        payload[name] = (
            _numeric_profile(series) if _is_numeric(series) else _categorical_profile(series)
        )
    return {"rows": len(frame), "columns": payload}


def _psi(reference: list[float], current: list[float]) -> float:
    total = 0.0
    for ref_share, cur_share in zip(reference, current, strict=False):
        ref = max(float(ref_share), _EPSILON)
        cur = max(float(cur_share), _EPSILON)
        total += (cur - ref) * math.log(cur / ref)
    return float(total)


def _numeric_psi(reference: dict[str, Any], current_values: np.ndarray) -> float | None:
    edges = reference.get("edges") or []
    ref_shares = reference.get("shares") or []
    if not ref_shares or not len(current_values):
        return None
    bins = [-np.inf, *edges, np.inf] if edges else [-np.inf, np.inf]
    counts, _ = np.histogram(current_values, bins=bins)
    if counts.sum() == 0:
        return None
    cur_shares = (counts / counts.sum()).tolist()
    if len(cur_shares) != len(ref_shares):
        return None
    return _psi(ref_shares, cur_shares)


def _categorical_psi(reference: dict[str, Any], current: dict[str, Any]) -> float:
    ref_lookup = {label: share for label, share in reference.get("top", [])}
    cur_lookup = {label: share for label, share in current.get("top", [])}
    labels = sorted(set(ref_lookup) | set(cur_lookup))
    ref_shares = [ref_lookup.get(label, 0.0) for label in labels]
    cur_shares = [cur_lookup.get(label, 0.0) for label in labels]
    ref_shares.append(float(reference.get("other", 0.0)))
    cur_shares.append(float(current.get("other", 0.0)))
    return _psi(ref_shares, cur_shares)


def _status(score: float) -> str:
    if score >= DRIFT_THRESHOLD:
        return "drift"
    if score >= WATCH_THRESHOLD:
        return "watch"
    return "stable"


def compare_profiles(
    reference: dict[str, Any],
    current: dict[str, Any],
    frame: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Compare two profiles and report drift per column and overall.

    ``frame`` is optional; when given, numeric drift is computed against the exact
    reference bin edges instead of the rounded profile shares.
    """

    columns: list[dict[str, Any]] = []
    ref_columns = reference.get("columns", {})
    cur_columns = current.get("columns", {})
    for name in ref_columns:
        ref = ref_columns[name]
        cur = cur_columns.get(name)
        if cur is None:
            columns.append(
                {
                    "name": name,
                    "kind": ref.get("kind"),
                    "psi": None,
                    "status": "missing",
                    "detail": "Column is absent from the current data.",
                }
            )
            continue
        if ref.get("kind") == "numeric":
            if frame is None or name not in frame.columns:
                psi = None
            else:
                values = _finite(
                    pd.to_numeric(frame[name], errors="coerce").to_numpy(dtype=float)
                )
                psi = _numeric_psi(ref, values)
        else:
            psi = _categorical_psi(ref, cur)
        if psi is None:
            columns.append(
                {
                    "name": name,
                    "kind": ref.get("kind"),
                    "psi": None,
                    "status": "unknown",
                    "detail": "Not enough data to compare.",
                }
            )
            continue
        columns.append(
            {
                "name": name,
                "kind": ref.get("kind"),
                "psi": round(float(psi), 6),
                "status": _status(psi),
                "missing": {
                    "reference": int(ref.get("missing", 0)),
                    "current": int(cur.get("missing", 0)),
                },
            }
        )
    scored = [item["psi"] for item in columns if item["psi"] is not None]
    overall = float(np.mean(scored)) if scored else 0.0
    return {
        "status": _status(overall),
        "score": round(overall, 6),
        "thresholds": {"watch": WATCH_THRESHOLD, "drift": DRIFT_THRESHOLD},
        "rows": {
            "reference": int(reference.get("rows", 0)),
            "current": int(current.get("rows", 0)),
        },
        "columns": columns,
        "drifted": [item["name"] for item in columns if item["status"] == "drift"],
    }


__all__ = [
    "DRIFT_THRESHOLD",
    "WATCH_THRESHOLD",
    "compare_profiles",
    "profile_frame",
]
