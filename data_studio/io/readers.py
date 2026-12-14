"""Readers that turn external files into lazy DuckDB tables.

A reader never changes the file. It validates that the path exists, infers or accepts
explicit dialect options, and returns a `DuckDBTable` whose SQL still points at the
source. Persisting a dataset into a project is a separate, explicit step
(`Project.add_dataset`), which writes Parquet.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..engine.duckdb_engine import DuckDBEngine, DuckDBTable
from .sniff import (
    CsvOptions,
    SourceFormat,
    detect_format,
    normalise_format,
    sniff_csv,
)


class SourceError(ValueError):
    """A source reader or its registration was invalid."""


@dataclass(frozen=True, slots=True)
class SourceReader:
    """A plugin-provided source format.

    ``read`` receives the engine, the resolved file path and the logical dataset
    name, and must return a lazy :class:`DuckDBTable`.
    """

    name: str
    suffixes: tuple[str, ...]
    read: Callable[[DuckDBEngine, Path, str], DuckDBTable]
    description: str = ""

    def __post_init__(self) -> None:
        name = self.name.strip().casefold() if isinstance(self.name, str) else ""
        if not name:
            raise SourceError("SourceReader name must not be empty.")
        object.__setattr__(self, "name", name)
        suffixes = tuple(
            str(suffix).casefold() if str(suffix).startswith(".") else f".{str(suffix).casefold()}"
            for suffix in self.suffixes
        )
        if not suffixes:
            raise SourceError(f"SourceReader {name!r} needs at least one suffix.")
        object.__setattr__(self, "suffixes", suffixes)
        if not callable(self.read):
            raise SourceError(f"SourceReader {name!r} read must be callable.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "suffixes": list(self.suffixes),
            "description": self.description,
        }


#: Plugin source readers, keyed by format name.
SOURCE_READERS: dict[str, SourceReader] = {}


def register_source(
    reader: SourceReader,
    *,
    registry: dict[str, SourceReader] | None = None,
    replace: bool = False,
) -> SourceReader:
    """Register a source reader; duplicates are rejected unless ``replace``."""

    if not isinstance(reader, SourceReader):
        raise TypeError("register_source expects a SourceReader.")
    target = SOURCE_READERS if registry is None else registry
    if reader.name in target and not replace:
        raise SourceError(f"Source reader {reader.name!r} is already registered.")
    target[reader.name] = reader
    return reader


def source_reader(
    value: str | SourceFormat | None, path: str | Path
) -> SourceReader | None:
    """Find a plugin reader by explicit format name or file suffix."""

    if isinstance(value, str) and not isinstance(value, SourceFormat):
        reader = SOURCE_READERS.get(value.strip().casefold())
        if reader is not None:
            return reader
    suffix = Path(path).suffix.casefold()
    for reader in SOURCE_READERS.values():
        if suffix in reader.suffixes:
            return reader
    return None


def excel_sheets(path: str | Path) -> list[str]:
    """List worksheet names in an Excel workbook."""

    resolved = Path(path)
    if not resolved.is_file():
        raise FileNotFoundError(f"Excel file not found: {resolved}")
    try:
        import pandas as pd
    except ImportError as exc:  # pragma: no cover - pandas is a core dependency
        raise RuntimeError("Reading Excel requires pandas.") from exc
    engine = "openpyxl" if resolved.suffix.casefold() in {".xlsx", ".xlsm"} else None
    try:
        with pd.ExcelFile(resolved, engine=engine) as workbook:
            return [str(name) for name in workbook.sheet_names]
    except ImportError as exc:
        raise RuntimeError(
            "Reading Excel requires the optional 'openpyxl' package: pip install openpyxl"
        ) from exc


def excel_sheet_info(path: str | Path) -> list[dict[str, Any]]:
    """Describe each worksheet: name, approximate rows/columns, and visibility.

    Row/column counts come from workbook metadata when openpyxl can provide
    them (cheap for large workbooks); otherwise they are ``None``.
    """

    resolved = Path(path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Excel file not found: {resolved}")
    sheets = excel_sheets(resolved)
    info: dict[str, dict[str, Any]] = {
        name: {
            "name": name,
            "rows": None,
            "columns": None,
            "hidden": False,
        }
        for name in sheets
    }
    if resolved.suffix.casefold() in {".xlsx", ".xlsm"}:
        try:
            import openpyxl

            workbook = openpyxl.load_workbook(
                resolved, read_only=True, data_only=True
            )
            try:
                for worksheet in workbook.worksheets:
                    entry = info.get(str(worksheet.title))
                    if entry is None:
                        continue
                    entry["hidden"] = worksheet.sheet_state != "visible"
                    max_row = worksheet.max_row
                    max_column = worksheet.max_column
                    entry["rows"] = (
                        max(0, int(max_row) - 1) if max_row else 0
                    )
                    entry["columns"] = int(max_column) if max_column else 0
            finally:
                workbook.close()
        except ImportError as exc:
            raise RuntimeError(
                "Reading Excel requires the optional 'openpyxl' package: "
                "pip install openpyxl"
            ) from exc
    return [info[name] for name in sheets]


def read_excel_sheets(
    engine: DuckDBEngine,
    path: str | Path,
    *,
    name_prefix: str | None = None,
    header_row: int | None = 0,
    skip_rows: int = 0,
) -> dict[str, DuckDBTable]:
    """Read every worksheet in an Excel workbook as its own lazy table."""

    return engine.from_excel_sheets(
        path, name_prefix=name_prefix, header_row=header_row, skip_rows=skip_rows
    )


def read_source(
    engine: DuckDBEngine,
    path: str | Path,
    *,
    name: str | None = None,
    source_format: str | SourceFormat | None = None,
    csv_options: CsvOptions | dict[str, object] | None = None,
    sheet_name: str | int = 0,
    table: str | None = None,
    header_row: int | None = 0,
    skip_rows: int = 0,
) -> DuckDBTable:
    """Read a supported source into a lazy table.

    Parameters
    ----------
    engine:
        Engine that owns the connection.
    path:
        Existing source file.
    name:
        Logical dataset name; defaults to the file stem.
    source_format:
        Override suffix detection.
    csv_options:
        Explicit CSV dialect, or ``None`` to sniff.
    sheet_name:
        Worksheet for Excel sources (name or 0-based index). Use
        :func:`read_excel_sheets` to import every tab of a workbook.
    table:
        Table name for DuckDB database sources.
    header_row:
        Excel row (0-based) holding column names.
    skip_rows:
        Junk/title rows to skip before the header (CSV and Excel).
    """

    resolved = Path(path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Source file not found: {resolved}")

    dataset_name = name or resolved.stem

    reader = source_reader(source_format, resolved)
    if reader is not None:
        return reader.read(engine, resolved, dataset_name)

    fmt = normalise_format(source_format, resolved)

    if fmt is SourceFormat.CSV:
        options = (
            CsvOptions.from_dict(csv_options)
            if isinstance(csv_options, dict)
            else csv_options or sniff_csv(resolved)
        )
        if skip_rows and not isinstance(csv_options, CsvOptions):
            options = CsvOptions(
                delimiter=options.delimiter,
                quote=options.quote,
                header=options.header,
                encoding=options.encoding,
                sample_size=options.sample_size,
                skip_rows=skip_rows,
            )
        return engine.from_csv(
            resolved,
            name=dataset_name,
            header=options.header,
            delimiter=options.delimiter,
            quote=options.quote,
            encoding=options.encoding,
            sample_size=options.sample_size,
            skip_rows=options.skip_rows,
        )
    if fmt is SourceFormat.PARQUET:
        return engine.from_parquet(resolved, name=dataset_name)
    if fmt is SourceFormat.JSON:
        return engine.from_json(resolved, name=dataset_name)
    if fmt is SourceFormat.EXCEL:
        return engine.from_excel(
            resolved,
            name=dataset_name,
            sheet_name=sheet_name,
            header_row=header_row,
            skip_rows=skip_rows,
        )
    if fmt is SourceFormat.DUCKDB:
        if not table:
            raise ValueError("A DuckDB source requires a table name.")
        alias = _safe_alias(dataset_name)
        return engine.attach_duckdb(resolved, alias=alias, table=table)

    raise ValueError(
        f"Cannot read {resolved.name!r}: unsupported format. "
        "Supported formats are CSV, Parquet, JSON, Excel and DuckDB."
    )


def _safe_alias(value: str) -> str:
    candidate = re.sub(r"[^A-Za-z0-9_]", "_", value)
    if not candidate or not (candidate[0].isalpha() or candidate[0] == "_"):
        candidate = "src_" + candidate
    return candidate[:60]


def describe_source(path: str | Path, *, sample_bytes: int = 64 * 1024) -> dict[str, object]:
    """Return a lightweight, JSON-safe description used by the workspace UI."""

    resolved = Path(path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Source file not found: {resolved}")
    reader = source_reader(None, resolved)
    if reader is not None:
        return {
            "path": str(resolved),
            "name": resolved.name,
            "format": reader.name,
            "size_bytes": resolved.stat().st_size,
            "plugin": True,
        }
    fmt = detect_format(resolved)
    payload: dict[str, object] = {
        "path": str(resolved),
        "name": resolved.name,
        "format": fmt.value,
        "size_bytes": resolved.stat().st_size,
    }
    if fmt is SourceFormat.CSV:
        payload["csv"] = sniff_csv(resolved).to_dict()
    elif fmt is SourceFormat.EXCEL:
        sheets = excel_sheets(resolved)
        payload["sheets"] = sheets
        payload["sheet_info"] = excel_sheet_info(resolved)
        payload["sheet_count"] = len(sheets)
    return payload


__all__ = [
    "SOURCE_READERS",
    "SourceError",
    "SourceReader",
    "describe_source",
    "excel_sheet_info",
    "excel_sheets",
    "read_excel_sheets",
    "read_source",
    "register_source",
    "source_reader",
]
