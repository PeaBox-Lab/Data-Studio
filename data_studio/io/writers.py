"""Atomic writers for derived tables.

Every export is written to a temporary file in the destination directory, flushed by
the database or pandas, and then moved into place with ``os.replace``. A failed export
never leaves a half-written file that looks valid.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from ..engine.duckdb_engine import DuckDBEngine, DuckDBTable, sql_path, sql_string
from ..kernel.schema import TableSchema
from ..kernel.table import TableData
from .sniff import SourceFormat, normalise_format


class WriterError(ValueError):
    """A writer or its registration was invalid."""


@dataclass(frozen=True, slots=True)
class DataWriter:
    """A plugin-provided export target.

    ``write`` receives the engine, the lazy table and a temporary destination path;
    the caller moves the file into place atomically.
    """

    name: str
    suffixes: tuple[str, ...]
    write: Callable[[DuckDBEngine, DuckDBTable, Path], None]
    description: str = ""

    def __post_init__(self) -> None:
        name = self.name.strip().casefold() if isinstance(self.name, str) else ""
        if not name:
            raise WriterError("DataWriter name must not be empty.")
        object.__setattr__(self, "name", name)
        suffixes = tuple(
            str(suffix).casefold() if str(suffix).startswith(".") else f".{str(suffix).casefold()}"
            for suffix in self.suffixes
        )
        if not suffixes:
            raise WriterError(f"DataWriter {name!r} needs at least one suffix.")
        object.__setattr__(self, "suffixes", suffixes)
        if not callable(self.write):
            raise WriterError(f"DataWriter {name!r} write must be callable.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "suffixes": list(self.suffixes),
            "description": self.description,
        }


#: Plugin export writers, keyed by format name.
WRITERS: dict[str, DataWriter] = {}


def register_writer(
    writer: DataWriter,
    *,
    registry: dict[str, DataWriter] | None = None,
    replace: bool = False,
) -> DataWriter:
    """Register an export writer; duplicates are rejected unless ``replace``."""

    if not isinstance(writer, DataWriter):
        raise TypeError("register_writer expects a DataWriter.")
    target = WRITERS if registry is None else registry
    if writer.name in target and not replace:
        raise WriterError(f"Data writer {writer.name!r} is already registered.")
    target[writer.name] = writer
    return writer


def writer_for(
    value: str | SourceFormat | None, path: str | Path
) -> DataWriter | None:
    """Find a plugin writer by explicit format name or file suffix."""

    if isinstance(value, str) and not isinstance(value, SourceFormat):
        writer = WRITERS.get(value.strip().casefold())
        if writer is not None:
            return writer
    suffix = Path(path).suffix.casefold()
    for writer in WRITERS.values():
        if suffix in writer.suffixes:
            return writer
    return None



def write_table(
    engine: DuckDBEngine,
    table: DuckDBTable,
    path: str | Path,
    *,
    source_format: str | SourceFormat | None = None,
    overwrite: bool = True,
) -> Path:
    """Export a lazy table to CSV, Parquet, JSON, Excel or a plugin writer."""

    resolved = Path(path).resolve()
    writer = writer_for(source_format, resolved)
    if writer is not None:
        return _write_with_writer(
            engine, table, resolved, writer, overwrite=overwrite
        )
    fmt = normalise_format(source_format, resolved)
    if fmt is SourceFormat.UNKNOWN:
        raise ValueError(
            f"Cannot export to {resolved.name!r}: use .parquet, .csv, .json or .xlsx."
        )
    if resolved.exists() and not overwrite:
        raise FileExistsError(f"Destination already exists: {resolved}")
    if resolved.exists() and resolved.is_dir():
        raise IsADirectoryError(f"Destination is a directory: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{resolved.stem}-",
        suffix=f".tmp{fmt.suffix}",
        dir=resolved.parent,
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        if fmt is SourceFormat.EXCEL:
            _write_excel(table, temporary)
        else:
            _write_with_duckdb(
                engine,
                table,
                temporary,
                fmt,
                tab_separated=resolved.suffix.casefold() == ".tsv",
            )
        os.replace(temporary, resolved)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return resolved


_BAD_SHEET_CHARS = set("[]:*?/\\")


def _safe_sheet_name(value: str, taken: set[str]) -> str:
    """Return a legal, unique Excel sheet name (max 31 chars)."""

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


def write_workbook(
    engine: DuckDBEngine,
    tables: dict[str, DuckDBTable],
    path: str | Path,
    *,
    overwrite: bool = True,
) -> Path:
    """Write several lazy tables to one Excel workbook, one sheet per table.

    Sheet names are the mapping keys, sanitised to Excel's rules (forbidden
    characters replaced, 31-character limit, de-duplicated). The file is
    written atomically like every other export.
    """

    if not tables:
        raise ValueError("At least one table is required to write a workbook.")
    resolved = Path(path).resolve()
    if resolved.suffix.casefold() not in {".xlsx", ".xlsm"}:
        raise ValueError("A workbook destination must end in .xlsx or .xlsm.")
    if resolved.exists() and not overwrite:
        raise FileExistsError(f"Destination already exists: {resolved}")
    if resolved.exists() and resolved.is_dir():
        raise IsADirectoryError(f"Destination is a directory: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{resolved.stem}-",
        suffix=f".tmp{resolved.suffix.casefold()}",
        dir=resolved.parent,
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        taken: set[str] = set()
        try:
            with pd.ExcelWriter(temporary, engine="openpyxl") as writer:
                for label, table in tables.items():
                    sheet = _safe_sheet_name(str(label), taken)
                    table.to_pandas().to_excel(writer, sheet_name=sheet, index=False)
        except ImportError as exc:
            raise RuntimeError(
                "Writing Excel requires the optional 'openpyxl' package: "
                "pip install openpyxl"
            ) from exc
        os.replace(temporary, resolved)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return resolved


def _write_with_writer(
    engine: DuckDBEngine,
    table: DuckDBTable,
    resolved: Path,
    writer: DataWriter,
    *,
    overwrite: bool,
) -> Path:
    if resolved.exists() and not overwrite:
        raise FileExistsError(f"Destination already exists: {resolved}")
    if resolved.exists() and resolved.is_dir():
        raise IsADirectoryError(f"Destination is a directory: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{resolved.stem}-", suffix=f".tmp{resolved.suffix}", dir=resolved.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        writer.write(engine, table, temporary)
        if not temporary.is_file():
            raise WriterError(
                f"Data writer {writer.name!r} did not create its output file."
            )
        os.replace(temporary, resolved)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return resolved


def _write_with_duckdb(
    engine: DuckDBEngine,
    table: DuckDBTable,
    path: Path,
    fmt: SourceFormat,
    *,
    tab_separated: bool = False,
) -> None:
    target = sql_path(path)
    if fmt is SourceFormat.PARQUET:
        options = "FORMAT PARQUET, COMPRESSION ZSTD"
    elif fmt is SourceFormat.CSV:
        delimiter = "\t" if tab_separated else ","
        options = f"FORMAT CSV, HEADER true, DELIMITER {sql_string(delimiter)}"
    elif fmt is SourceFormat.JSON:
        options = "FORMAT JSON, ARRAY true"
    else:
        raise ValueError(f"DuckDB cannot write {fmt.value!r} directly.")
    engine.execute(f"COPY ({table.sql}) TO {target} ({options})")


def _write_excel(table: DuckDBTable, path: Path) -> None:
    try:
        frame = table.to_pandas()
        frame.to_excel(path, index=False, engine="openpyxl")
    except ImportError as exc:
        raise RuntimeError(
            "Writing Excel requires the optional 'openpyxl' package: pip install openpyxl"
        ) from exc


def write_records(
    engine: DuckDBEngine,
    columns: tuple[str, ...],
    rows: tuple[tuple[object, ...], ...],
    path: str | Path,
    *,
    source_format: str | SourceFormat | None = None,
    overwrite: bool = True,
) -> Path:
    """Export already-materialised rows by wrapping them in a small DuckDB table."""

    if not columns:
        raise ValueError("At least one column is required.")
    schema = TableSchema.from_names(columns)
    data = TableData(schema, rows)
    frame = pd.DataFrame([list(row) for row in data.rows], columns=list(columns))
    table = engine.from_pandas(frame, name="export")
    return write_table(engine, table, path, source_format=source_format, overwrite=overwrite)


__all__ = [
    "WRITERS",
    "DataWriter",
    "WriterError",
    "register_writer",
    "write_records",
    "write_table",
    "write_workbook",
    "writer_for",
]
