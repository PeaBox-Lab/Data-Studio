"""Plain-language data helpers for the Data Studio desktop app.

Everything in this module is Qt-free so it can be unit tested and reused.
The UI layer in ``app.py`` calls these helpers and never re-implements them.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import numpy as np
import pandas as pd

SAMPLE = pd.DataFrame(
    {
        "time": ["2026-10-01 08:00", "2026-10-01 09:00", "2026-10-01 10:00",
                 "2026-10-01 11:00", "2026-10-01 12:00", "2026-10-01 13:00"],
        "machine": ["M-101", "M-102", "M-103", "M-101", "M-104", "M-102"],
        "temperature": [82.4, 91.8, np.nan, 84.2, 96.5, 88.1],
        "pressure": [4.9, 5.6, 5.1, 4.8, 6.2, 5.3],
        "vibration": [2.1, 4.8, 2.5, 2.3, 6.4, 3.2],
        "output": [1180, 1042, 1158, 1204, 906, 1098],
        "status": ["Normal", "Review", "Missing", "Normal", "Anomaly", "Normal"],
    }
)

SUPPORTED = "CSV, Excel, JSON or Parquet"


def excel_sheets(path: str | Path) -> list[str]:
    """List the worksheet (tab) names in an Excel workbook."""
    from ..io.readers import excel_sheets as _sheets

    return _sheets(path)


def load_table(
    path: str | Path,
    *,
    sheet_name: str | int = 0,
    header_row: int | None = 0,
    skip_rows: int = 0,
) -> pd.DataFrame:
    """Read a CSV/Excel/JSON/Parquet file into a DataFrame.

    For Excel, ``sheet_name`` selects one tab (name or 0-based index);
    the default is the first tab, matching older behaviour. Use
    :func:`load_workbook` to read every tab. ``skip_rows`` discards junk
    title rows before the header (CSV and Excel).
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in {".csv", ".txt"}:
        return pd.read_csv(path, skiprows=skip_rows)
    if suffix in {".xlsx", ".xls", ".xlsm"}:
        engine = "openpyxl" if suffix in {".xlsx", ".xlsm"} else None
        try:
            return pd.read_excel(
                path,
                sheet_name=sheet_name,
                engine=engine,
                header=header_row,
                skiprows=skip_rows,
            )
        except ImportError as exc:
            raise ValueError(
                "Opening Excel needs the 'openpyxl' package. "
                "Reinstall with run_data_studio.bat or run: pip install openpyxl"
            ) from exc
        except Exception as exc:
            sheets = ""
            if _is_excel(path):
                try:
                    sheets = ", ".join(excel_sheets(path))
                except Exception as listing_exc:  # enrich the error, never mask it
                    sheets = f"<could not list tabs: {listing_exc}>"
            hint = f" Available tabs: {sheets}." if sheets else ""
            raise ValueError(
                f"Could not read tab {sheet_name!r} from {path.name!r}.{hint} ({exc})"
            ) from exc
    if suffix == ".json":
        return pd.read_json(path)
    if suffix == ".parquet":
        return pd.read_parquet(path)
    raise ValueError(f"'{path.name}' is not supported yet. Supported files: {SUPPORTED}.")


def load_appended(
    paths: list[str | Path], *, sheet_name: str | int = 0
) -> pd.DataFrame:
    """Append several files into one frame, aligned by column name.

    Columns missing from some files become missing values; a
    ``_source_file`` column records where each row came from.
    """

    if not paths:
        raise ValueError("Choose at least one file to append.")
    frames: list[pd.DataFrame] = []
    for raw in paths:
        path = Path(raw)
        frame = load_table(path, sheet_name=sheet_name).copy()
        if "_source_file" not in frame.columns:
            frame["_source_file"] = path.name
        frames.append(frame)
    return pd.concat(frames, ignore_index=True, sort=False)


def _is_excel(path: Path) -> bool:
    return path.suffix.lower() in {".xlsx", ".xls", ".xlsm"}


def load_workbook(path: str | Path) -> dict[str, pd.DataFrame]:
    """Read every tab of an Excel workbook into ``{sheet: DataFrame}``.

    Completely empty tabs (no columns) are skipped. Non-Excel files return
    a single-entry dict keyed by the file stem, so callers can treat every
    source the same way.
    """
    path = Path(path)
    if _is_excel(path):
        engine = "openpyxl" if path.suffix.lower() in {".xlsx", ".xlsm"} else None
        try:
            frames = pd.read_excel(path, sheet_name=None, engine=engine)
        except ImportError as exc:
            raise ValueError(
                "Opening Excel needs the 'openpyxl' package. "
                "Reinstall with run_data_studio.bat or run: pip install openpyxl"
            ) from exc
        workbook = {
            str(name): frame
            for name, frame in frames.items()
            if frame is not None and len(frame.columns) > 0
        }
        if not workbook:
            raise ValueError(f"{path.name!r} has no tabs with data columns.")
        return workbook
    return {path.stem: load_table(path)}


def list_project_datasets(root: str | Path) -> list[dict[str, object]]:
    """List datasets in a folder project (desktop ↔ project bridge, read side)."""

    from ..project.store import Project

    project = Project.open(Path(root))
    try:
        return [
            {
                "id": summary.id,
                "rows": summary.rows,
                "columns": summary.columns,
                "path": summary.path,
            }
            for summary in project.datasets()
        ]
    finally:
        project.close()


def load_project_dataset(root: str | Path, dataset_id: str) -> pd.DataFrame:
    """Load one dataset from a folder project into a DataFrame."""

    from ..project.store import Project

    project = Project.open(Path(root))
    try:
        return project.dataset_table(dataset_id).to_pandas()
    finally:
        project.close()


def save_frame_to_project(
    root: str | Path,
    df: pd.DataFrame,
    dataset_id: str,
    *,
    replace: bool = False,
) -> str:
    """Store the current desktop table as a dataset in a folder project.

    Returns the final dataset id (de-duplicated unless ``replace``).
    """

    from ..project.store import Project

    project = Project.open(Path(root))
    try:
        table = project.engine.from_pandas(df.copy())
        entry = project.add_table(
            table,
            dataset_id=dataset_id,
            replace=replace,
            source_name="desktop app",
        )
        return entry.id
    finally:
        project.close()


def save_table(df: pd.DataFrame, path: str | Path) -> Path:
    """Write a DataFrame to CSV/Excel/Parquet based on the file extension."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".csv":
        df.to_csv(path, index=False)
    elif suffix in {".xlsx", ".xlsm"}:
        df.to_excel(path, index=False)
    elif suffix == ".parquet":
        df.to_parquet(path, index=False)
    else:
        raise ValueError("Choose a .csv, .xlsx or .parquet file name.")
    return path


_BAD_SHEET_CHARS = set("[]:*?/\\")


def _safe_sheet_name(value: str, taken: set[str]) -> str:
    cleaned = "".join("_" if char in _BAD_SHEET_CHARS else char for char in str(value))
    cleaned = cleaned.strip().strip("'") or "Sheet"
    candidate = cleaned[:31]
    counter = 2
    stem = candidate
    while candidate.casefold() in taken:
        suffix = f"_{counter}"
        candidate = f"{stem[: 31 - len(suffix)]}{suffix}"
        counter += 1
    taken.add(candidate.casefold())
    return candidate


def save_workbook(frames: Mapping[str, pd.DataFrame], path: str | Path) -> Path:
    """Write several DataFrames to one Excel workbook, one tab each."""
    if not frames:
        raise ValueError("There is nothing to save yet.")
    path = Path(path)
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        raise ValueError("Choose an .xlsx file name for a workbook.")
    taken: set[str] = set()
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for name, frame in frames.items():
            frame.to_excel(writer, sheet_name=_safe_sheet_name(str(name), taken), index=False)
    return path


def quality_summary(df: pd.DataFrame) -> dict[str, int | float]:
    """Friendly headline numbers about a table."""
    rows = len(df)
    missing = int(df.isna().sum().sum())
    duplicates = int(df.duplicated().sum())
    completeness = 100.0
    if df.size:
        completeness = round(100 * (1 - missing / df.size), 1)
    return {
        "rows": rows,
        "columns": len(df.columns),
        "missing": missing,
        "duplicates": duplicates,
        "completeness": completeness,
    }


def fill_missing(df: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """Fill gaps: median for numbers, most common value for text."""
    result = df.copy()
    changed = int(result.isna().sum().sum())
    for column in result.columns:
        series = result[column]
        if not series.isna().any():
            continue
        if pd.api.types.is_numeric_dtype(series):
            result[column] = series.fillna(series.median())
        else:
            mode = series.mode(dropna=True)
            if not mode.empty:
                result[column] = series.fillna(mode.iloc[0])
    return result, changed


def drop_duplicates(df: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    removed = int(df.duplicated().sum())
    return df.drop_duplicates().reset_index(drop=True), removed


def trim_text(df: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    result = df.copy()
    changed = 0
    for column in result.columns:
        if pd.api.types.is_numeric_dtype(result[column]):
            continue
        trimmed = result[column].map(lambda v: v.strip() if isinstance(v, str) else v)
        changed += int((trimmed != result[column]).sum())
        result[column] = trimmed
    return result, changed


def to_numbers(df: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """Convert text columns that are really numbers (e.g. '1,200' or '82.4')."""
    result = df.copy()
    converted = 0
    for column in result.columns:
        if pd.api.types.is_numeric_dtype(result[column]):
            continue
        cleaned = result[column].astype(str).str.replace(",", "", regex=False).str.strip()
        numeric = pd.to_numeric(cleaned, errors="coerce")
        original_missing = int(result[column].isna().sum())
        new_missing = int(numeric.isna().sum())
        # Only convert when the column is mostly numeric to begin with.
        mostly_numeric = (len(result) - new_missing) >= max(1, len(result) // 2)
        not_much_worse = new_missing <= original_missing + len(result) // 10
        if mostly_numeric and not_much_worse:
            result[column] = numeric
            converted += 1
    return result, converted


def clean_all(df: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """One pass of the gentle fixes, in a safe order."""
    steps: list[str] = []
    df, n = trim_text(df)
    if n:
        steps.append(f"Trimmed extra spaces in {n} cell(s)")
    df, n = to_numbers(df)
    if n:
        steps.append(f"Converted {n} text column(s) to numbers")
    df, n = drop_duplicates(df)
    if n:
        steps.append(f"Removed {n} duplicate row(s)")
    df, n = fill_missing(df)
    if n:
        steps.append(f"Filled {n} missing value(s)")
    if not steps:
        steps.append("Nothing needed fixing - the table looks tidy already")
    return df, steps


def describe(df: pd.DataFrame) -> str:
    """A short, readable summary suitable for pasting into an email."""
    summary = quality_summary(df)
    lines = [
        f"Rows: {summary['rows']:,}",
        f"Columns: {summary['columns']}",
        f"Missing values: {summary['missing']}",
        f"Duplicate rows: {summary['duplicates']}",
        f"Completeness: {summary['completeness']}%",
        "",
        "Numbers at a glance:",
    ]
    numeric = df.select_dtypes(include="number")
    if numeric.empty:
        lines.append("(no numeric columns)")
    else:
        lines.append(numeric.describe().round(2).to_string())
    return "\n".join(lines)


__all__ = [
    "SAMPLE",
    "SUPPORTED",
    "clean_all",
    "describe",
    "drop_duplicates",
    "excel_sheets",
    "fill_missing",
    "list_project_datasets",
    "load_appended",
    "load_project_dataset",
    "load_table",
    "load_workbook",
    "quality_summary",
    "save_frame_to_project",
    "save_table",
    "save_workbook",
    "to_numbers",
    "trim_text",
]
