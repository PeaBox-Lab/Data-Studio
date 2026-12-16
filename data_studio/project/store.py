"""Project store: the single API every surface uses to work with a project.

A `Project` owns one DuckDB engine and one folder on disk. It imports sources into
project-owned Parquet files, records validated schemas in the manifest, loads pipelines
from ``steps/pipeline.json``, runs them through the incremental runner and exports
results atomically.

The store contains no UI, HTTP or argument-parsing code, so the CLI, FastAPI app and
tests all exercise exactly the same behaviour.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..engine.duckdb_engine import (
    DuckDBEngine,
    DuckDBTable,
    SourceRef,
    sql_path,
    sql_string,
)
from ..engine.duckdb_engine import (
    quote_identifier as _quote,
)
from ..io.readers import excel_sheets, read_excel_sheets, read_source
from ..io.sniff import CsvOptions, SourceFormat, detect_format
from ..io.writers import write_table, write_workbook
from ..kernel.schema import TableSchema
from ..kernel.table import TableData
from ..pipeline.model import Pipeline
from ..pipeline.runner import PipelineRunner, RunResult

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..analysis import AnalysisContext

from .manifest import (
    DatasetEntry,
    DatasetFormat,
    ProjectManifest,
    init_project,
    load_manifest,
    safe_project_path,
    save_manifest,
    sha256_file,
    verify_integrity,
)

PIPELINE_FILENAME = "pipeline.json"
_DATASET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_UNSAFE_ID_CHARS = re.compile(r"[^A-Za-z0-9_.-]")


def _source_sheet_name(
    path: Path,
    sheet_name: str | int,
    source_format: str | SourceFormat | None,
) -> str | None:
    """Worksheet name a single-sheet Excel import came from, when it is known.

    A string selector is recorded as-is; an index is resolved against the
    workbook's tab list. Non-Excel sources and any failure to inspect the
    file yield ``None`` (provenance is best-effort, never a reason to fail
    an import that already read successfully).
    """

    fmt = source_format
    if fmt is None:
        try:
            fmt = detect_format(path)
        except Exception:  # provenance must not fail the import
            return None
    elif isinstance(fmt, str):
        try:
            fmt = SourceFormat(fmt.casefold())
        except ValueError:
            return None
    if fmt is not SourceFormat.EXCEL:
        return None
    if isinstance(sheet_name, str):
        return sheet_name.strip() or None
    try:
        sheets = excel_sheets(path)
    except Exception:  # provenance must not fail the import
        return None
    return sheets[sheet_name] if 0 <= sheet_name < len(sheets) else None


class ProjectError(RuntimeError):
    """A project could not be created, opened or modified safely."""


def _sanitise_dataset_id(value: str) -> str:
    candidate = _UNSAFE_ID_CHARS.sub("_", str(value).strip())
    candidate = candidate.lstrip("_.-") or "dataset"
    candidate = candidate[:128]
    if not _DATASET_ID.match(candidate):
        candidate = "dataset"
    return candidate


def _unique_dataset_id(candidate: str, existing: Sequence[str]) -> str:
    taken = {name.casefold() for name in existing}
    if candidate.casefold() not in taken:
        return candidate
    counter = 2
    while True:
        suffix = f"_{counter}"
        unique = f"{candidate[: 128 - len(suffix)]}{suffix}"
        if unique.casefold() not in taken:
            return unique
        counter += 1


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.stem}-", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


@dataclass(frozen=True, slots=True)
class DatasetSummary:
    """A JSON-safe dataset description for the CLI and API."""

    id: str
    path: str
    format: str
    rows: int | None
    columns: int
    schema: TableSchema
    checksum_sha256: str
    source: str | None = None
    source_sheet: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "path": self.path,
            "format": self.format,
            "rows": self.rows,
            "columns": self.columns,
            "schema": self.schema.to_dict(),
            "checksum_sha256": self.checksum_sha256,
            "source": self.source,
            "source_sheet": self.source_sheet,
        }


class Project:
    """An open project directory plus its engine and pipeline runner."""

    def __init__(
        self,
        root: str | Path,
        manifest: ProjectManifest,
        *,
        engine: DuckDBEngine | None = None,
        runner: PipelineRunner | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.manifest = manifest
        self.engine = engine or DuckDBEngine()
        self.runner = runner or PipelineRunner()
        self._tables: dict[str, DuckDBTable] = {}

    # -- lifecycle ---------------------------------------------------------

    @classmethod
    def create(
        cls,
        root: str | Path,
        name: str | None = None,
        *,
        engine: DuckDBEngine | None = None,
    ) -> Project:
        path = Path(root)
        manifest = init_project(path, name or path.name)
        return cls(path, manifest, engine=engine)

    @classmethod
    def open(
        cls,
        root: str | Path,
        *,
        engine: DuckDBEngine | None = None,
        verify: bool = False,
        check_checksums: bool = True,
    ) -> Project:
        path = Path(root)
        try:
            manifest = load_manifest(path)
        except FileNotFoundError as exc:
            raise ProjectError(f"No project found at {path}.") from exc
        if verify:
            problems = verify_integrity(path, manifest, check_checksums=check_checksums)
            if problems:
                raise ProjectError(
                    "Project integrity check failed: " + "; ".join(problems)
                )
        return cls(path, manifest, engine=engine)

    def close(self) -> None:
        self._tables.clear()
        self.engine.close()

    def __enter__(self) -> Project:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def name(self) -> str:
        return self.manifest.name

    @property
    def project_id(self) -> str:
        return self.manifest.project_id

    # -- datasets ----------------------------------------------------------

    def datasets(self) -> list[DatasetSummary]:
        return [
            DatasetSummary(
                id=entry.id,
                path=entry.path,
                format=entry.format.value,
                rows=entry.rows,
                columns=len(entry.schema),
                schema=entry.schema,
                checksum_sha256=entry.checksum_sha256,
                source=entry.source,
                source_sheet=entry.source_sheet,
            )
            for entry in self.manifest.datasets
        ]

    def dataset_ids(self) -> tuple[str, ...]:
        return tuple(entry.id for entry in self.manifest.datasets)

    def dataset_entry(self, dataset_id: str) -> DatasetEntry:
        return self.manifest.dataset(dataset_id)

    def dataset_schema(self, dataset_id: str) -> TableSchema:
        return self.dataset_entry(dataset_id).schema

    def add_dataset(
        self,
        source: str | Path,
        *,
        dataset_id: str | None = None,
        source_format: str | SourceFormat | None = None,
        csv_options: CsvOptions | Mapping[str, Any] | None = None,
        sheet_name: str | int = 0,
        table: str | None = None,
        replace: bool = False,
        source_name: str | None = None,
        header_row: int | None = 0,
        skip_rows: int = 0,
    ) -> DatasetEntry:
        """Import a file, normalise it to project Parquet and record its schema."""

        resolved = Path(source).resolve()
        if not resolved.is_file():
            raise ProjectError(f"Source file not found: {resolved}")

        source_table = read_source(
            self.engine,
            resolved,
            name=dataset_id or resolved.stem,
            source_format=source_format,
            csv_options=dict(csv_options) if isinstance(csv_options, Mapping) else csv_options,
            sheet_name=sheet_name,
            table=table,
            header_row=header_row,
            skip_rows=skip_rows,
        )

        return self._store_table(
            source_table,
            dataset_id=dataset_id or resolved.stem,
            replace=replace,
            strict_replace=True,
            source_name=source_name or str(resolved),
            source_sheet=_source_sheet_name(resolved, sheet_name, source_format),
        )

    def add_excel_workbook(
        self,
        source: str | Path,
        *,
        dataset_prefix: str | None = None,
        source_format: str | SourceFormat | None = None,
        replace: bool = False,
        source_name: str | None = None,
        header_row: int | None = 0,
        skip_rows: int = 0,
    ) -> list[DatasetEntry]:
        """Import every worksheet of an Excel workbook as its own dataset.

        Each tab becomes ``<prefix>__<sheet>`` (sanitised, de-duplicated), so a
        three-tab workbook yields three datasets that can be joined, analysed
        and modelled independently. Completely empty tabs are skipped.
        ``replace=True`` replaces a dataset only when that exact id already
        exists; new sheets are added.
        """

        resolved = Path(source).resolve()
        if not resolved.is_file():
            raise ProjectError(f"Source file not found: {resolved}")
        fmt = detect_format(resolved)
        if source_format is not None:
            try:
                fmt = SourceFormat(str(source_format).casefold())
            except ValueError as exc:
                raise ProjectError(
                    f"Unsupported source format: {source_format!r}."
                ) from exc
        if fmt is not SourceFormat.EXCEL:
            raise ProjectError(
                f"{resolved.name!r} is not an Excel workbook; "
                "use add_dataset() for a single file."
            )
        prefix = dataset_prefix or resolved.stem
        sheets = read_excel_sheets(
            self.engine,
            resolved,
            name_prefix=prefix,
            header_row=header_row,
            skip_rows=skip_rows,
        )
        entries: list[DatasetEntry] = []
        for sheet_name, table in sheets.items():
            entries.append(
                self._store_table(
                    table,
                    dataset_id=f"{prefix}__{sheet_name}",
                    replace=replace,
                    source_name=source_name or str(resolved),
                    source_sheet=sheet_name,
                )
            )
        return entries

    def add_appended_dataset(
        self,
        sources: Sequence[str | Path],
        *,
        dataset_id: str | None = None,
        source_format: str | SourceFormat | None = None,
        sheet_name: str | int = 0,
        header_row: int | None = 0,
        skip_rows: int = 0,
        source_column: str | None = "_source_file",
        replace: bool = False,
    ) -> DatasetEntry:
        """Append several files into one dataset, aligned by column name.

        This is Power Query's Combine Files / Tableau's wildcard union: rows
        from every file stack into one table, columns present in only some
        files become null, and ``source_column`` (when set) records which
        file each row came from — split it later to recover month/region
        encoded in filenames.
        """

        resolved_sources = [Path(source).resolve() for source in sources]
        if not resolved_sources:
            raise ProjectError("At least one source file is required to append.")
        for resolved in resolved_sources:
            if not resolved.is_file():
                raise ProjectError(f"Source file not found: {resolved}")
        branches: list[str] = []
        for position, resolved in enumerate(resolved_sources):
            table = read_source(
                self.engine,
                resolved,
                name=f"{resolved.stem}_{position}",
                source_format=source_format,
                sheet_name=sheet_name,
                header_row=header_row,
                skip_rows=skip_rows,
            )
            extra = (
                f", {sql_string(resolved.name)} AS {_quote(source_column)}"
                if source_column
                else ""
            )
            branches.append(f"SELECT *{extra} FROM ({table.sql}) AS _branch{position}")
        union_sql = " UNION ALL BY NAME ".join(branches)
        combined = self.engine.table(
            union_sql, name=dataset_id or f"{resolved_sources[0].stem}_all"
        )
        return self._store_table(
            combined,
            dataset_id=dataset_id or f"{resolved_sources[0].stem}_all",
            replace=replace,
            strict_replace=False,
            source_name=", ".join(str(path) for path in resolved_sources),
            # Every file was read from the same sheet selector, so recording
            # the first file's resolved tab is truthful for the union.
            source_sheet=_source_sheet_name(resolved_sources[0], sheet_name, source_format),
        )

    def _store_table(
        self,
        source_table: DuckDBTable,
        *,
        dataset_id: str,
        replace: bool,
        source_name: str,
        strict_replace: bool = False,
        source_sheet: str | None = None,
    ) -> DatasetEntry:
        """Write a lazy table into the project as Parquet and record it."""

        requested = _sanitise_dataset_id(dataset_id)
        if replace and strict_replace and requested not in self.dataset_ids():
            raise ProjectError(f"Cannot replace unknown dataset {requested!r}.")
        if replace and requested in self.dataset_ids():
            final_id = requested
        else:
            final_id = _unique_dataset_id(requested, self.dataset_ids())

        relative = f"datasets/{final_id}.parquet"
        destination = safe_project_path(self.root, relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        write_table(self.engine, source_table, destination, overwrite=True)

        stored = self._table_for_parquet(destination, final_id, source_table.schema)
        entry = DatasetEntry(
            id=final_id,
            path=relative,
            format=DatasetFormat.PARQUET,
            schema=stored.schema,
            checksum_sha256=sha256_file(destination),
            rows=stored.count(),
            source=source_name,
            source_sheet=source_sheet,
        )
        manifest = (
            self.manifest.replace_dataset(entry)
            if replace and final_id in self.dataset_ids()
            else self.manifest.add_dataset(entry)
        )
        self.manifest = save_manifest(self.root, manifest)
        self._tables.pop(final_id, None)
        return entry

    def add_table(
        self,
        table: DuckDBTable,
        *,
        dataset_id: str,
        replace: bool = False,
        source_name: str = "generated",
    ) -> DatasetEntry:
        """Store an engine-created table as a project dataset (e.g. a calendar)."""

        if not isinstance(table, DuckDBTable):
            raise TypeError("add_table expects a DuckDBTable.")
        requested = _sanitise_dataset_id(dataset_id)
        if replace:
            if requested not in self.dataset_ids():
                raise ProjectError(f"Cannot replace unknown dataset {requested!r}.")
            final_id = requested
        else:
            final_id = _unique_dataset_id(requested, self.dataset_ids())

        relative = f"datasets/{final_id}.parquet"
        destination = safe_project_path(self.root, relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        write_table(self.engine, table, destination, overwrite=True)
        sql = f"SELECT * FROM read_parquet({sql_path(destination)})"
        schema = self.engine.describe(sql)
        stored = self._table_for_parquet(destination, final_id, schema)
        rows = stored.count()
        entry = DatasetEntry(
            id=final_id,
            path=relative,
            format=DatasetFormat.PARQUET,
            schema=stored.schema,
            checksum_sha256=sha256_file(destination),
            rows=rows,
            source=source_name,
        )
        manifest = (
            self.manifest.replace_dataset(entry)
            if replace
            else self.manifest.add_dataset(entry)
        )
        self.manifest = save_manifest(self.root, manifest)
        self._tables.pop(final_id, None)
        return entry

    def add_dataset_bytes(
        self,
        data: bytes,
        filename: str,
        *,
        dataset_id: str | None = None,
        source_format: str | SourceFormat | None = None,
        csv_options: CsvOptions | Mapping[str, Any] | None = None,
        sheet_name: str | int = 0,
        replace: bool = False,
        all_sheets: bool = False,
        header_row: int | None = 0,
        skip_rows: int = 0,
    ) -> DatasetEntry | list[DatasetEntry]:
        """Import an uploaded file without keeping the original bytes.

        With ``all_sheets=True`` an Excel upload becomes one dataset per tab
        and a list of entries is returned; otherwise a single entry.
        """

        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("Uploaded data must be bytes.")
        suffix = Path(filename).suffix
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".upload-", suffix=suffix, dir=self.root
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(bytes(data))
            if all_sheets:
                return self.add_excel_workbook(
                    temporary,
                    dataset_prefix=dataset_id or Path(filename).stem,
                    source_format=source_format,
                    replace=replace,
                    source_name=filename,
                    header_row=header_row,
                    skip_rows=skip_rows,
                )
            return self.add_dataset(
                temporary,
                dataset_id=dataset_id or Path(filename).stem,
                source_format=source_format,
                csv_options=csv_options,
                sheet_name=sheet_name,
                replace=replace,
                source_name=filename,
                header_row=header_row,
                skip_rows=skip_rows,
            )
        finally:
            temporary.unlink(missing_ok=True)

    def remove_dataset(self, dataset_id: str) -> None:
        entry = self.dataset_entry(dataset_id)
        manifest = self.manifest.remove_dataset(dataset_id)
        self.manifest = save_manifest(self.root, manifest)
        self._tables.pop(dataset_id, None)
        path = safe_project_path(self.root, entry.path)
        path.unlink(missing_ok=True)

    def dataset_table(self, dataset_id: str) -> DuckDBTable:
        """Return a lazy table over a stored dataset, preserving recorded roles."""

        if dataset_id in self._tables:
            return self._tables[dataset_id]
        entry = self.dataset_entry(dataset_id)
        path = safe_project_path(self.root, entry.path)
        if not path.is_file():
            raise ProjectError(
                f"Dataset {dataset_id!r} is missing its file {entry.path!r}."
            )
        if entry.format is DatasetFormat.PARQUET:
            sql = f"SELECT * FROM read_parquet({sql_path(path)})"
        else:
            sql = f"SELECT * FROM read_{entry.format.value}_auto({sql_path(path)})"
        source = SourceRef(
            name=dataset_id,
            kind=entry.format.value,
            fingerprint="sha256:" + entry.checksum_sha256,
            path=str(path),
        )
        table = self.engine.table(
            sql,
            name=dataset_id,
            sources=(source,),
            base_schema=entry.schema,
        )
        self._tables[dataset_id] = table
        return table

    def dataset_tables(self, *, exclude: str | None = None) -> dict[str, DuckDBTable]:
        return {
            dataset_id: self.dataset_table(dataset_id)
            for dataset_id in self.dataset_ids()
            if dataset_id != exclude
        }

    def preview(self, dataset_id: str, limit: int = 100) -> TableData:
        return self.dataset_table(dataset_id).preview(limit)

    def count(self, dataset_id: str) -> int:
        return self.dataset_table(dataset_id).count()

    # -- pipeline ----------------------------------------------------------

    @property
    def pipeline_path(self) -> Path:
        return self.root / "steps" / PIPELINE_FILENAME

    def load_pipeline(self) -> Pipeline:
        path = self.pipeline_path
        if not path.is_file():
            return Pipeline(dataset=self.manifest.active_dataset)
        try:
            return Pipeline.from_json(path.read_text(encoding="utf-8"))
        except (ValueError, TypeError) as exc:
            raise ProjectError(f"Invalid pipeline document: {exc}") from exc

    def save_pipeline(self, pipeline: Pipeline) -> Pipeline:
        if not isinstance(pipeline, Pipeline):
            raise TypeError("save_pipeline expects a Pipeline.")
        _atomic_write_text(self.pipeline_path, pipeline.to_json())
        return pipeline

    def add_step(self, pipeline: Pipeline, step: Any) -> Pipeline:
        updated = pipeline.add_step(step)
        return self.save_pipeline(updated)

    def remove_step(self, pipeline: Pipeline, step_id: str) -> Pipeline:
        return self.save_pipeline(pipeline.remove_step(step_id))

    def undo(self, pipeline: Pipeline) -> Pipeline:
        return self.save_pipeline(pipeline.undo())

    # -- run and export ----------------------------------------------------

    def run_pipeline(
        self,
        pipeline: Pipeline | None = None,
        *,
        dataset_id: str | None = None,
        use_cache: bool = True,
        count_rows: bool = True,
    ) -> RunResult:
        active = pipeline or self.load_pipeline()
        target = dataset_id or active.dataset or self.manifest.active_dataset
        if not target:
            raise ProjectError("The project has no active dataset to run.")
        base = self.dataset_table(target)
        datasets = self.dataset_tables(exclude=target)
        return self.runner.run(
            active,
            base,
            datasets=datasets,
            dataset_id=target,
            use_cache=use_cache,
            count_rows=count_rows,
        )

    # -- analyses ----------------------------------------------------------

    def analysis_context(
        self,
        dataset_id: str | None = None,
        use_pipeline: bool = True,
    ) -> AnalysisContext:
        """Build the typed context every analysis runs against.

        The default is the prepared pipeline output, so analysis numbers match the
        cleaned preview. ``use_pipeline=False`` exposes the raw stored dataset.
        """

        from ..analysis import AnalysisContext

        if use_pipeline:
            run = self.run_pipeline(dataset_id=dataset_id, count_rows=False)
            return AnalysisContext(
                dataset=run.dataset,
                table=run.table,
                step_ids=tuple(step.step_id for step in run.steps),
                engine="duckdb",
            )
        target = dataset_id or self.manifest.active_dataset
        if not target:
            raise ProjectError("The project has no active dataset to analyse.")
        return AnalysisContext(
            dataset=target,
            table=self.dataset_table(target),
            engine="duckdb",
        )

    # -- export ------------------------------------------------------------

    def export(
        self,
        result: RunResult | DuckDBTable,
        destination: str | Path,
        *,
        source_format: str | SourceFormat | None = None,
        overwrite: bool = True,
    ) -> Path:
        table = result.table if isinstance(result, RunResult) else result
        if not isinstance(table, DuckDBTable):
            raise TypeError("export expects a RunResult or DuckDBTable.")
        return write_table(
            self.engine,
            table,
            destination,
            source_format=source_format,
            overwrite=overwrite,
        )

    def export_workbook(
        self,
        tables: dict[str, DuckDBTable],
        destination: str | Path,
        *,
        overwrite: bool = True,
    ) -> Path:
        """Export several tables as one multi-sheet Excel workbook."""

        return write_workbook(
            self.engine, tables, destination, overwrite=overwrite
        )

    def export_all_datasets_workbook(
        self,
        destination: str | Path,
        *,
        overwrite: bool = True,
    ) -> Path:
        """Export every stored dataset as one sheet of a workbook."""

        tables = {
            dataset_id: self.dataset_table(dataset_id)
            for dataset_id in self.dataset_ids()
        }
        if not tables:
            raise ProjectError("The project has no datasets to export.")
        return self.export_workbook(
            tables, destination, overwrite=overwrite
        )

    # -- integrity ---------------------------------------------------------

    def verify(self, *, check_checksums: bool = True) -> list[str]:
        return verify_integrity(self.root, self.manifest, check_checksums=check_checksums)

    def verify_or_raise(self, *, check_checksums: bool = True) -> None:
        problems = self.verify(check_checksums=check_checksums)
        if problems:
            raise ProjectError("Project integrity check failed: " + "; ".join(problems))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.manifest.name,
            "project_id": self.manifest.project_id,
            "root": str(self.root),
            "active_dataset": self.manifest.active_dataset,
            "datasets": [summary.to_dict() for summary in self.datasets()],
        }

    # -- internals ---------------------------------------------------------

    def _table_for_parquet(
        self,
        path: Path,
        name: str,
        base_schema: TableSchema,
    ) -> DuckDBTable:
        sql = f"SELECT * FROM read_parquet({sql_path(path)})"
        source = SourceRef(
            name=name,
            kind="parquet",
            fingerprint="sha256:" + sha256_file(path),
            path=str(path),
        )
        return self.engine.table(
            sql,
            name=name,
            sources=(source,),
            base_schema=base_schema,
        )


def open_project(root: str | Path, *, verify: bool = False) -> Project:
    """Convenience wrapper used by the CLI and API."""

    return Project.open(root, verify=verify)


__all__ = [
    "PIPELINE_FILENAME",
    "DatasetSummary",
    "Project",
    "ProjectError",
    "open_project",
]
