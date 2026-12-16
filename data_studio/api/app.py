"""FastAPI application for the local Data Studio client.

Phase 1 exposes the project store, dataset import, schema/preview, the step catalog,
pipeline editing, execution and export. Phase 2 adds the analysis catalog and typed
result execution. Every endpoint is a thin wrapper over the kernel: no business logic
lives here, so the CLI and the workspace UI behave identically.

The app owns one open project (see ``state.ProjectManager``). It starts with a project if
``create_app(project_root=...)`` is given or ``DATA_STUDIO_PROJECT`` is set; otherwise the
workspace asks the user to create or open one.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import tempfile
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from ..analysis import DEFAULT_ANALYSIS_REGISTRY, AnalysisContext, AnalysisError
from ..analysis.saved import (
    SCHEDULES,
    SavedAnalysisStore,
)
from ..dashboard import (
    Dashboard,
    DashboardBookmark,
    DashboardParameter,
    DashboardRenderer,
    DashboardSlicer,
    DashboardStore,
    DashboardTile,
    render_dashboard_html,
    slugify,
    write_dashboard_report,
)
from ..engine.duckdb_engine import EngineError
from ..formats import FormatError, FormatRule, load_formats, save_formats
from ..io.readers import describe_source
from ..kernel.chart_render import DEFAULT_HEIGHT, DEFAULT_WIDTH, render_chart
from ..kernel.spec import ChartSpec
from ..ml import (
    METRICS,
    ExperimentSpec,
    ExperimentStore,
    model_card,
    monitor_experiment,
    run_experiment,
)
from ..pipeline import Pipeline, PipelineRunError, make_step
from ..pipeline.runner import PipelineRunner
from ..pivot import PivotQuery, pivot_query
from ..plugins import default_plugin_manager, load_plugins
from ..project.manifest import safe_project_path
from ..project.store import Project, ProjectError
from ..publish import import_bundle, publish_project, verify_bundle
from ..reporting import write_html_report
from ..script import SCRIPT_FORMATS, generate_script
from ..semantic import (
    CalendarError,
    SemanticEngine,
    SemanticModel,
    SemanticModelStore,
    SemanticQuery,
    generate_calendar,
)
from ..steps import DEFAULT_REGISTRY
from ..steps.expr import compile_expression
from ..steps.registry import StepError, UnknownStepError
from ..version import API_VERSION, PROJECT_FORMAT_VERSION, __version__
from .state import NoProjectError, ProjectManager

_STATIC_DIR = Path(__file__).resolve().parent / "static"

_FALLBACK_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Data Studio</title></head>
<body style="font-family: system-ui, sans-serif; padding: 40px">
<h1>Data Studio</h1>
<p>The workspace UI is not installed. The API is available at <a href="/docs">/docs</a>.</p>
</body></html>
"""

# Statement keywords that are never accepted by the ad-hoc SQL endpoint. The
# engine also parses every statement and allows exactly one SELECT, so this list
# is a friendly guardrail rather than the only line of defence. Quote an
# identifier (for example "set") if it happens to collide with a keyword.
_FORBIDDEN_SQL_TOKENS = frozenset(
    {
        "abort",
        "alter",
        "attach",
        "begin",
        "call",
        "checkpoint",
        "commit",
        "copy",
        "create",
        "delete",
        "detach",
        "drop",
        "export",
        "force",
        "import",
        "insert",
        "install",
        "load",
        "pragma",
        "release",
        "reset",
        "rollback",
        "savepoint",
        "set",
        "transaction",
        "truncate",
        "update",
        "vacuum",
    }
)

# Table functions that reach outside the prepared table: file reads, globs,
# remote scans and nested query execution. ``read_*`` and ``*_scan`` names are
# rejected wholesale; quote an identifier if a column collides.
_FILE_FUNCTIONS = frozenset(
    {
        "glob",
        "parquet_metadata",
        "parquet_schema",
        "query",
        "query_table",
        "sniff_csv",
    }
)
_URL_SCHEMES = (
    "http://",
    "https://",
    "file://",
    "ftp://",
    "s3://",
    "gcs://",
    "gs://",
    "azure://",
)


def _strip_sql_noise(sql: str, *, keep_identifiers: bool = False) -> str:
    """Blank out comments and quoted text so keywords can be inspected.

    With ``keep_identifiers`` the text inside double-quoted identifiers is kept
    (without the quotes) so a quoted function name such as ``"read_text"(...)``
    is still visible, while string literals are always blanked.
    """

    out: list[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char in "'\"":
            quote = char
            keep = quote == '"' and keep_identifiers
            content: list[str] = []
            index += 1
            while index < length:
                if sql[index] == quote:
                    if index + 1 < length and sql[index + 1] == quote:
                        content.append(quote)
                        index += 2  # escaped quote
                        continue
                    index += 1
                    break
                content.append(sql[index])
                index += 1
            out.append("".join(content) if keep else " ")
        elif char == "-" and index + 1 < length and sql[index + 1] == "-":
            while index < length and sql[index] != "\n":
                index += 1
            out.append(" ")
        elif char == "/" and index + 1 < length and sql[index + 1] == "*":
            index += 2
            while index + 1 < length and not (
                sql[index] == "*" and sql[index + 1] == "/"
            ):
                index += 1
            index = min(length, index + 2)
            out.append(" ")
        else:
            out.append(char)
            index += 1
    return "".join(out)


def validate_read_sql(sql: Any) -> str:
    """Validate one ad-hoc SQL statement and return it trimmed.

    Only a single ``SELECT``/``WITH`` statement is accepted. The check inspects
    the statement with comments and quoted literals removed, so a string such as
    ``'drop'`` never trips the keyword guard. The engine re-parses the statement
    and enforces the same rule, so this layer only produces clearer messages.
    """

    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("A non-empty 'sql' string is required.")
    statement = sql.strip()
    if statement.endswith(";"):
        statement = statement[:-1].rstrip()
    if not statement:
        raise ValueError("A non-empty 'sql' string is required.")
    # DuckDB ends a line comment at CR or LF. Normalise line endings so this
    # inspection and DuckDB's parser agree on where a comment ends.
    statement = statement.replace("\r\n", "\n").replace("\r", "\n")
    if any(ord(char) < 32 and char not in "\n\t" for char in statement):
        raise ValueError("Control characters are not allowed in SQL.")
    lowered = statement.casefold()
    for scheme in _URL_SCHEMES:
        if scheme in lowered:
            raise ValueError(f"URLs are not allowed in an API query ({scheme}).")
    structure = _strip_sql_noise(statement)
    if ";" in structure:
        raise ValueError("Only a single SQL statement is allowed.")
    if not re.match(r"(?is)^\s*(select|with)\b", structure):
        raise ValueError("Only SELECT or WITH queries are allowed.")
    for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", structure):
        if token.casefold() in _FORBIDDEN_SQL_TOKENS:
            raise ValueError(
                f"SQL keyword {token.upper()!r} is not allowed in an API query."
            )
    functions = _strip_sql_noise(statement, keep_identifiers=True)
    for match in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", functions):
        name = match.group(1)
        key = name.casefold()
        if key.startswith("read_") or key.endswith("_scan") or key in _FILE_FUNCTIONS:
            raise ValueError(
                f"Table function {name!r} is not allowed in an API query."
            )
    return statement


def _json_cell(value: Any) -> Any:
    """Coerce a DuckDB value to a JSON-safe scalar."""

    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def _workspace_html() -> str:
    path = _STATIC_DIR / "index.html"
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return _FALLBACK_HTML


def _initial_root(project_root: str | Path | None) -> str | None:
    if project_root is not None:
        return str(Path(project_root).resolve())
    return os.environ.get("DATA_STUDIO_PROJECT") or None


def _initial_token(token: str | None) -> str | None:
    candidate = token if token is not None else os.environ.get("DATA_STUDIO_API_TOKEN")
    if candidate is None:
        return None
    candidate = str(candidate).strip()
    return candidate or None


def _job_worker_count() -> int:
    try:
        count = int(os.environ.get("DATA_STUDIO_ANALYSIS_WORKERS", "2"))
    except ValueError:
        return 2
    return count if count > 0 else 2


_JOB_EXECUTOR = ThreadPoolExecutor(
    max_workers=_job_worker_count(), thread_name_prefix="data-studio-analysis"
)


@dataclass
class _AnalysisJob:
    """One queued background analysis (see ``POST /api/v1/analyses/jobs``).

    The job captures the project root, dataset and pipeline choice at
    submission time, so switching projects afterwards never changes what a
    queued job runs against. Workers open a fresh ``Project`` (their own
    engine) rather than sharing the request-thread engine.
    """

    job_id: str
    analysis: str
    params: dict[str, Any]
    dataset: str | None
    use_pipeline: bool
    project_root: str
    status: str = "queued"  # queued | running | done | error | cancelled
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    started_at: str | None = None
    finished_at: str | None = None
    cancel_requested: bool = False
    future: Future[Any] | None = field(default=None, repr=False, compare=False)

    def to_dict(self, *, include_result: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "analysis": self.analysis,
            "params": self.params,
            "dataset": self.dataset,
            "use_pipeline": self.use_pipeline,
            "project_root": self.project_root,
            "status": self.status,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "cancel_requested": self.cancel_requested,
        }
        if include_result:
            payload["result"] = self.result
        return payload


def create_app(
    project_root: str | Path | None = None,
    *,
    manager: ProjectManager | None = None,
    token: str | None = None,
) -> FastAPI:
    app = FastAPI(
        title="Data Studio API",
        version=__version__,
        description=(
            "Local API for the Data Studio workbench: project storage, dataset import, "
            "schemas, previews and profiles, pipeline editing, execution and export, "
            "typed analyses and reports, semantic models, dashboards, experiments, "
            "publishing and ad-hoc read-only SQL."
        ),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.api_token = _initial_token(token)

    @app.middleware("http")
    async def require_api_token(request: Request, call_next: Any) -> Any:
        expected = app.state.api_token
        if (
            not expected
            or not request.url.path.startswith("/api/")
        ):
            return await call_next(request)
        provided = request.headers.get("x-api-token") or ""
        if not provided:
            authorization = request.headers.get("authorization") or ""
            if authorization.lower().startswith("bearer "):
                provided = authorization[7:].strip()
        if not secrets.compare_digest(provided, expected):
            return JSONResponse(
                {"detail": "Invalid or missing API token."}, status_code=401
            )
        return await call_next(request)

    state = manager or ProjectManager(_initial_root(project_root))
    app.state.project_manager = state
    app.state.pipeline_runner = PipelineRunner(DEFAULT_REGISTRY)
    try:
        app.state.plugins = load_plugins()
    except Exception:  # plugin discovery must never block startup
        app.state.plugins = default_plugin_manager()

    # -- background analysis jobs -------------------------------------------
    # Jobs live only in memory for this app instance. Each worker opens its
    # own Project on the captured root, so no engine is shared across threads.

    analysis_jobs: dict[str, _AnalysisJob] = {}
    analysis_jobs_lock = threading.Lock()
    app.state.analysis_jobs = analysis_jobs

    def _now_iso() -> str:
        return datetime.now(UTC).isoformat()

    def _execute_analysis_job(job: _AnalysisJob) -> None:
        with analysis_jobs_lock:
            if job.cancel_requested:
                job.status = "cancelled"
                job.finished_at = _now_iso()
                return
            job.status = "running"
            job.started_at = _now_iso()
        outcome: dict[str, Any] | None = None
        failure: str | None = None
        try:
            with Project.open(job.project_root) as job_project:
                context = job_project.analysis_context(
                    dataset_id=job.dataset, use_pipeline=job.use_pipeline
                )
                outcome = DEFAULT_ANALYSIS_REGISTRY.run(
                    job.analysis, context, job.params
                ).to_dict()
        except Exception as exc:  # a worker must never die without recording why
            failure = str(exc)
        with analysis_jobs_lock:
            if job.cancel_requested:
                # Running jobs cannot be interrupted mid-analysis; the
                # computed outcome is discarded instead.
                job.status = "cancelled"
            elif failure is not None:
                job.status = "error"
                job.error = failure
            else:
                job.status = "done"
                job.result = outcome
            job.finished_at = _now_iso()

    def _get_job(job_id: str) -> _AnalysisJob:
        with analysis_jobs_lock:
            job = analysis_jobs.get(job_id)
        if job is None:
            raise HTTPException(
                status_code=404, detail=f"Unknown analysis job {job_id!r}."
            )
        return job

    # -- error handling ----------------------------------------------------

    @app.exception_handler(NoProjectError)
    async def no_project(_: Request, exc: NoProjectError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ProjectError)
    async def project_error(_: Request, exc: ProjectError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(PipelineRunError)
    async def run_error(_: Request, exc: PipelineRunError) -> JSONResponse:
        payload = {"detail": str(exc), **exc.to_dict()}
        return JSONResponse(payload, status_code=400)

    @app.exception_handler(UnknownStepError)
    async def unknown_step(_: Request, exc: UnknownStepError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(StepError)
    async def step_error(_: Request, exc: StepError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(AnalysisError)
    async def analysis_error(_: Request, exc: AnalysisError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(FileNotFoundError)
    async def missing_file(_: Request, exc: FileNotFoundError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(FileExistsError)
    async def exists(_: Request, exc: FileExistsError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(KeyError)
    async def missing_key(_: Request, exc: KeyError) -> JSONResponse:
        detail = exc.args[0] if exc.args else str(exc)
        return JSONResponse({"detail": str(detail)}, status_code=404)

    @app.exception_handler(ValueError)
    async def value_error(_: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(TypeError)
    async def type_error(_: Request, exc: TypeError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(EngineError)
    async def engine_error(_: Request, exc: EngineError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    def project() -> Project:
        return state.current()

    def analysis_context(
        dataset_id: str | None, use_pipeline: bool
    ) -> AnalysisContext:
        return project().analysis_context(
            dataset_id=dataset_id, use_pipeline=use_pipeline
        )

    def saved_store() -> SavedAnalysisStore:
        return SavedAnalysisStore(project())

    def model_store() -> SemanticModelStore:
        return SemanticModelStore(project())

    def semantic_engine(use_pipeline: bool = True) -> SemanticEngine:
        return SemanticEngine(
            project(), model_store().get(), use_pipeline=use_pipeline
        )

    def dashboard_store() -> DashboardStore:
        return DashboardStore(project())

    def refresh_on_open(active: Project) -> None:
        # A scheduled refresh must never stop a project from opening.
        with suppress(OSError, ValueError, TypeError, KeyError, RuntimeError):
            SavedAnalysisStore(active).refresh_due(only_on_open=True)
            DashboardStore(active).refresh_due(only_on_open=True)

    def parse_requested_dataset(payload: dict[str, Any]) -> str | None:
        dataset_id = payload.get("dataset")
        if dataset_id is not None and not isinstance(dataset_id, str):
            raise ValueError("Analysis 'dataset' must be a string or null.")
        return dataset_id.strip() if dataset_id else None

    def report_results(payload: dict[str, Any]) -> list[Any]:
        raw = payload.get("analyses")
        if raw is None:
            if "analysis" not in payload:
                raise ValueError(
                    "A report needs an 'analysis' name or an 'analyses' list."
                )
            raw = [payload]
        if not isinstance(raw, list) or not raw:
            raise ValueError("'analyses' must be a non-empty list of analysis requests.")
        results = []
        for index, entry in enumerate(raw):
            if not isinstance(entry, dict):
                raise ValueError(f"Analysis request {index} must be an object.")
            name = entry.get("analysis")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(
                    f"Analysis request {index} needs a non-empty 'analysis' name."
                )
            params = entry.get("params") or {}
            if not isinstance(params, dict):
                raise ValueError(f"Analysis request {index} 'params' must be an object.")
            context = analysis_context(
                parse_requested_dataset(entry),
                bool(entry.get("use_pipeline", True)),
            )
            results.append(DEFAULT_ANALYSIS_REGISTRY.run(name, context, params))
        return results

    # -- system ------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index() -> str:
        return _workspace_html()

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__, "api": API_VERSION}

    @app.get("/api/v1/meta", tags=["system"])
    def meta() -> dict[str, object]:
        return {
            "name": "Data Studio",
            "version": __version__,
            "api_version": API_VERSION,
            "project_format_version": PROJECT_FORMAT_VERSION,
            "phase": 5,
            "capabilities": {
                "projects": True,
                "datasets": True,
                "pipelines": True,
                "exports": True,
                "analyses": True,
                "semantic_model": True,
                "dashboards": True,
                "experiments": True,
                "plugins": True,
                "dataset_profiles": True,
                "sql_query": True,
            },
            "operations": len(DEFAULT_REGISTRY),
            "analysis_operations": len(DEFAULT_ANALYSIS_REGISTRY),
        }

    @app.get("/api/v1/plugins", tags=["system"])
    def plugins() -> dict[str, Any]:
        manager = getattr(app.state, "plugins", None) or default_plugin_manager()
        return manager.catalog()

    # -- project lifecycle -------------------------------------------------

    @app.get("/api/v1/project", tags=["project"])
    def get_project() -> dict[str, Any]:
        if not state.is_open and state.root is None:
            return {"open": False, "root": None, "project": None}
        active = project()
        return {
            "open": True,
            "root": str(active.root),
            "project": active.to_dict(),
        }

    @app.post("/api/v1/project/open", tags=["project"])
    def open_project(payload: dict[str, Any]) -> dict[str, Any]:
        path = payload.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("An object with a 'path' string is required.")
        active = state.open(path, verify=bool(payload.get("verify", False)))
        refresh_on_open(active)
        return {"open": True, "root": str(active.root), "project": active.to_dict()}

    @app.post("/api/v1/project/create", tags=["project"])
    def create_project(payload: dict[str, Any]) -> dict[str, Any]:
        path = payload.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("An object with a 'path' string is required.")
        name = payload.get("name")
        active = state.create(path, str(name) if name else None)
        refresh_on_open(active)
        return {"open": True, "root": str(active.root), "project": active.to_dict()}

    @app.post("/api/v1/project/close", tags=["project"])
    def close_project() -> dict[str, bool]:
        state.close()
        return {"open": False}

    # -- datasets ----------------------------------------------------------

    @app.get("/api/v1/datasets", tags=["datasets"])
    def list_datasets() -> list[dict[str, Any]]:
        return [summary.to_dict() for summary in project().datasets()]

    @app.post("/api/v1/datasets", status_code=201, tags=["datasets"])
    async def upload_dataset(
        request: Request,
        filename: str = Query(..., description="Original file name, including suffix."),
        dataset_id: str | None = Query(None),
        format: str | None = Query(None),
        replace: bool = Query(False),
        sheet: str | None = Query(
            None, description="Excel worksheet name (or index) to import."
        ),
        all_sheets: bool = Query(
            False, description="Import every Excel tab as its own dataset."
        ),
        header_row: int = Query(0, description="Excel row holding column names (0-based)."),
        skip_rows: int = Query(0, description="Junk/title rows to skip before the header."),
    ) -> dict[str, Any]:
        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="The request body is empty.")
        sheet_name: str | int = sheet if sheet is not None else 0
        if isinstance(sheet, str) and sheet.isdigit():
            sheet_name = int(sheet)
        result = project().add_dataset_bytes(
            data,
            filename,
            dataset_id=dataset_id,
            source_format=format,
            sheet_name=sheet_name,
            replace=replace,
            all_sheets=all_sheets,
            header_row=header_row,
            skip_rows=skip_rows,
        )
        if isinstance(result, list):
            return {"datasets": [entry.to_dict() for entry in result]}
        return result.to_dict()

    @app.get("/api/v1/datasets/describe-source", tags=["datasets"])
    def describe_dataset_source(
        path: str = Query(..., description="Absolute path to a source file."),
    ) -> dict[str, Any]:
        """Describe a file (format, CSV dialect, Excel sheets) before import."""

        resolved = Path(path).expanduser()
        if not resolved.is_absolute():
            raise ValueError("'path' must be an absolute path.")
        return describe_source(resolved)

    @app.post("/api/v1/datasets/describe-upload", tags=["datasets"])
    async def describe_dataset_upload(
        request: Request,
        filename: str = Query(..., description="Original file name, including suffix."),
    ) -> dict[str, Any]:
        """Describe an uploaded file (format, Excel sheets) before importing it.

        Upload counterpart of ``describe-source``: the bytes are inspected
        from a temporary file and discarded, so the workspace can offer a
        tab picker for a file the server has never seen on disk. The
        returned ``path`` is the client-supplied filename, not a server path.
        """

        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="The request body is empty.")
        suffix = Path(filename).suffix
        descriptor, temporary_name = tempfile.mkstemp(prefix=".describe-", suffix=suffix)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
            payload = describe_source(temporary)
        finally:
            temporary.unlink(missing_ok=True)
        payload["path"] = filename
        payload["name"] = Path(filename).name
        return payload

    @app.delete("/api/v1/datasets/{dataset_id}", tags=["datasets"])
    def remove_dataset(dataset_id: str) -> dict[str, Any]:
        active = project()
        active.remove_dataset(dataset_id)
        return {"removed": dataset_id}

    @app.get("/api/v1/datasets/{dataset_id}/schema", tags=["datasets"])
    def dataset_schema(dataset_id: str) -> dict[str, Any]:
        return project().dataset_schema(dataset_id).to_dict()

    @app.get("/api/v1/datasets/{dataset_id}/preview", tags=["datasets"])
    def dataset_preview(
        dataset_id: str,
        limit: int = Query(50, ge=0, le=5000),
    ) -> dict[str, Any]:
        data = project().preview(dataset_id, limit)
        return {
            "schema": data.schema.to_dict(),
            "rows": [list(row) for row in data.rows],
        }

    @app.get("/api/v1/datasets/{dataset_id}/profile", tags=["datasets"])
    def dataset_profile(
        dataset_id: str,
        use_pipeline: bool = Query(
            True, description="Profile the prepared pipeline output (default) or the raw dataset."
        ),
        missing_threshold: float = Query(5.0, ge=0, le=100),
        check_duplicates: bool = Query(True),
    ) -> dict[str, Any]:
        """One-call column profile: types, roles, missing values, ranges, duplicates."""

        context = project().analysis_context(
            dataset_id=dataset_id, use_pipeline=use_pipeline
        )
        result = DEFAULT_ANALYSIS_REGISTRY.run(
            "quality_profile",
            context,
            {
                "missing_threshold": missing_threshold,
                "check_duplicates": check_duplicates,
            },
        )
        columns: list[dict[str, Any]] = []
        if result.primary_table is not None:
            table = result.primary_table
            columns = [
                dict(zip(table.columns, row, strict=True)) for row in table.rows
            ]
        return {
            "dataset": context.dataset,
            "use_pipeline": use_pipeline,
            "schema": context.table.schema.to_dict(),
            "columns": columns,
            "totals": dict(result.metrics),
            "diagnostics": [item.to_dict() for item in result.diagnostics],
            "narrative": result.narrative,
        }

    @app.get("/api/v1/datasets/{dataset_id}/format", tags=["datasets"])
    def get_dataset_format(dataset_id: str) -> dict[str, Any]:
        project().dataset_entry(dataset_id)  # 404s for unknown datasets
        rules = load_formats(project(), dataset_id)
        return {"rules": [rule.to_dict() for rule in rules]}

    @app.put("/api/v1/datasets/{dataset_id}/format", tags=["datasets"])
    def put_dataset_format(dataset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        raw = payload.get("rules")
        if raw is None or not isinstance(raw, list):
            raise ValueError("A 'rules' list is required.")
        try:
            rules = save_formats(
                project(),
                dataset_id,
                [FormatRule.from_dict(item) for item in raw],
            )
        except FormatError as exc:
            raise ValueError(str(exc)) from exc
        return {"rules": [rule.to_dict() for rule in rules]}

    # -- experiments -------------------------------------------------------

    def experiment_store() -> ExperimentStore:
        return ExperimentStore(project())

    @app.get("/api/v1/experiments", tags=["experiments"])
    def list_experiments(
        task: str | None = None,
        metric: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        store = experiment_store()
        return {
            "experiments": store.summaries(),
            "leaderboard": store.leaderboard(task=task, metric=metric, limit=limit),
            "errors": store.last_errors,
            "metrics": {name: list(values) for name, values in METRICS.items()},
        }

    @app.post("/api/v1/experiments", status_code=201, tags=["experiments"])
    def create_experiment(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("An experiment request object is required.")
        raw_spec = payload.get("spec")
        if raw_spec is None:
            raw_spec = {key: value for key, value in payload.items() if key != "repeats"}
        if not isinstance(raw_spec, dict):
            raise ValueError("Experiment 'spec' must be an object.")
        spec = ExperimentSpec.from_dict(raw_spec)
        repeats = payload.get("repeats", 1)
        if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
            raise ValueError("Experiment 'repeats' must be a positive integer.")
        return run_experiment(project(), spec, repeats=repeats).to_dict()

    @app.get("/api/v1/experiments/{experiment_id}", tags=["experiments"])
    def get_experiment(experiment_id: str) -> dict[str, Any]:
        store = experiment_store()
        record = store.get(experiment_id)
        payload = record.to_dict()
        payload["monitor"] = store.load_monitor(experiment_id)
        return payload

    @app.get("/api/v1/experiments/{experiment_id}/card", tags=["experiments"])
    def experiment_card(experiment_id: str) -> dict[str, str]:
        store = experiment_store()
        record = store.get(experiment_id)
        return {
            "experiment": record.id,
            "markdown": model_card(record, store.load_monitor(record.id)),
        }

    @app.delete("/api/v1/experiments/{experiment_id}", tags=["experiments"])
    def remove_experiment(experiment_id: str) -> dict[str, str]:
        experiment_store().remove(experiment_id)
        return {"removed": experiment_id}

    @app.post("/api/v1/experiments/{experiment_id}/monitor", tags=["experiments"])
    def monitor(experiment_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        request = payload or {}
        if not isinstance(request, dict):
            raise ValueError("A monitoring request must be an object.")
        dataset = request.get("dataset")
        if dataset is not None and not isinstance(dataset, str):
            raise ValueError("Monitoring 'dataset' must be a string or null.")
        use_pipeline = request.get("use_pipeline")
        if use_pipeline is not None and not isinstance(use_pipeline, bool):
            raise ValueError("Monitoring 'use_pipeline' must be true or false.")
        return monitor_experiment(
            project(), experiment_id, dataset=dataset, use_pipeline=use_pipeline
        )

    # -- publish and share -------------------------------------------------

    def absolute_path(value: Any, label: str) -> Path:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"A non-empty '{label}' path string is required.")
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError(f"'{label}' must be an absolute path.")
        return path

    @app.post("/api/v1/publish", tags=["publish"])
    def publish(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A publish request object is required.")
        destination = absolute_path(payload.get("destination"), "destination")
        result = publish_project(
            project(),
            destination,
            include_datasets=bool(payload.get("include_datasets", True)),
            include_reports=bool(payload.get("include_reports", True)),
            overwrite=bool(payload.get("overwrite", False)),
        )
        return result.to_dict()

    @app.post("/api/v1/publish/verify", tags=["publish"])
    def verify_publish(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A verify request object is required.")
        return verify_bundle(str(absolute_path(payload.get("bundle"), "bundle")))

    @app.post("/api/v1/publish/import", tags=["publish"])
    def import_publish(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("An import request object is required.")
        bundle = absolute_path(payload.get("bundle"), "bundle")
        destination = absolute_path(payload.get("destination"), "destination")
        return import_bundle(
            bundle, destination, overwrite=bool(payload.get("overwrite", False))
        )

    # -- steps and pipeline ------------------------------------------------

    @app.get("/api/v1/operations", tags=["pipeline"])
    def operations() -> list[dict[str, Any]]:
        return DEFAULT_REGISTRY.catalog()

    @app.get("/api/v1/pipeline", tags=["pipeline"])
    def get_pipeline() -> dict[str, Any]:
        return project().load_pipeline().to_dict()

    @app.put("/api/v1/pipeline", tags=["pipeline"])
    def put_pipeline(payload: dict[str, Any]) -> dict[str, Any]:
        active = project()
        pipeline = Pipeline.from_dict(payload)
        return active.save_pipeline(pipeline).to_dict()

    @app.post("/api/v1/pipeline/steps", status_code=201, tags=["pipeline"])
    def add_step(payload: dict[str, Any]) -> dict[str, Any]:
        active = project()
        operation = payload.get("operation")
        if not isinstance(operation, str) or not operation.strip():
            raise ValueError("A step needs an 'operation' string.")
        params = payload.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ValueError("Step 'params' must be an object.")
        pipeline = active.load_pipeline()
        step = make_step(
            operation,
            params,
            step_id=payload.get("id"),
            existing=[item.id for item in pipeline.steps],
            title=payload.get("title"),
            enabled=bool(payload.get("enabled", True)),
        )
        position = payload.get("position")
        pipeline = active.save_pipeline(pipeline.add_step(step, position=position))
        return {"step": step.to_dict(), "pipeline": pipeline.to_dict()}

    @app.delete("/api/v1/pipeline/steps/{step_id}", tags=["pipeline"])
    def remove_step(step_id: str) -> dict[str, Any]:
        active = project()
        pipeline = active.save_pipeline(active.load_pipeline().remove_step(step_id))
        return pipeline.to_dict()

    @app.post("/api/v1/pipeline/undo", tags=["pipeline"])
    def undo_step() -> dict[str, Any]:
        active = project()
        pipeline = active.undo(active.load_pipeline())
        return pipeline.to_dict()

    # -- run and export ----------------------------------------------------

    @app.post("/api/v1/run", tags=["pipeline"])
    def run_pipeline(
        dataset: str | None = Query(None),
        use_cache: bool = Query(True),
        count_rows: bool = Query(True),
    ) -> dict[str, Any]:
        result = project().run_pipeline(
            dataset_id=dataset,
            use_cache=use_cache,
            count_rows=count_rows,
        )
        return result.to_dict()

    @app.post("/api/v1/run/preview", tags=["pipeline"])
    def run_preview(
        limit: int = Query(50, ge=0, le=5000),
        dataset: str | None = Query(None),
    ) -> dict[str, Any]:
        result = project().run_pipeline(dataset_id=dataset)
        data = result.preview(limit)
        return {
            "run": result.to_dict(),
            "schema": data.schema.to_dict(),
            "rows": [list(row) for row in data.rows],
        }

    @app.post("/api/v1/export", tags=["pipeline"])
    def export(payload: dict[str, Any]) -> dict[str, Any]:
        destination = payload.get("destination")
        if not isinstance(destination, str) or not destination.strip():
            raise ValueError("An object with a 'destination' string is required.")
        active = project()
        path = Path(destination)
        if not path.is_absolute():
            path = active.root / path
        if bool(payload.get("workbook")):
            # Every stored dataset becomes one worksheet of the workbook.
            written = active.export_all_datasets_workbook(
                path,
                overwrite=bool(payload.get("overwrite", True)),
            )
            return {
                "destination": str(written),
                "workbook": True,
                "sheets": list(active.dataset_ids()),
            }
        result = active.run_pipeline(
            dataset_id=payload.get("dataset"),
            use_cache=bool(payload.get("use_cache", True)),
        )
        written = active.export(
            result,
            path,
            source_format=payload.get("format"),
            overwrite=bool(payload.get("overwrite", True)),
        )
        return {
            "destination": str(written),
            "rows": result.rows,
            "schema": result.schema.to_dict(),
        }

    @app.post("/api/v1/script", tags=["pipeline"])
    def export_script(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A script request object is required.")
        fmt = str(payload.get("format", "python")).strip().lower()
        if fmt not in SCRIPT_FORMATS:
            raise ValueError("Script 'format' must be 'python' or 'r'.")
        script = generate_script(project(), fmt=fmt)
        destination = payload.get("destination")
        written = None
        if destination is not None:
            if not isinstance(destination, str) or not destination.strip():
                raise ValueError("'destination' must be a non-empty string.")
            path = Path(destination)
            if not path.is_absolute():
                path = safe_project_path(
                    project().root, destination.replace("\\", "/")
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(script, encoding="utf-8", newline="\n")
            written = str(path)
        return {"script": script, "format": fmt, "destination": written}

    # -- formula and pivot ----------------------------------------------------

    @app.post("/api/v1/formula/check", tags=["pipeline"])
    def check_formula(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A formula check object is required.")
        expression = payload.get("expression")
        if not isinstance(expression, str) or not expression.strip():
            raise ValueError("A non-empty 'expression' string is required.")
        dataset = payload.get("dataset")
        if dataset is not None and not isinstance(dataset, str):
            raise ValueError("'dataset' must be a string or null.")
        use_pipeline = bool(payload.get("use_pipeline", True))
        active = project()
        if use_pipeline:
            table = active.run_pipeline(dataset_id=dataset, count_rows=False).table
        else:
            target = dataset or active.manifest.active_dataset
            if not target:
                raise ValueError("The project has no active dataset.")
            table = active.dataset_table(target)
        compiled = compile_expression(expression, table.schema)
        try:
            describe_rows = active.engine.query(
                f"DESCRIBE SELECT ({compiled}) AS __formula__ "
                f"FROM ({table.sql}) AS _src LIMIT 0"
            )
            sample_rows = active.engine.query(
                f"SELECT ({compiled}) AS __formula__ "
                f"FROM ({table.sql}) AS _src LIMIT 5"
            )
        except Exception as exc:
            raise ValueError(f"Expression does not compile or run: {exc}") from exc
        column_type = str(describe_rows[0][1]) if describe_rows else "unknown"
        sample: list[Any] = []
        for row in sample_rows:
            value = row[0] if row else None
            if value is None or isinstance(value, (bool, int, float, str)):
                sample.append(value)
            else:
                sample.append(str(value))
        return {
            "ok": True,
            "expression": expression.strip(),
            "sql": compiled,
            "type": column_type,
            "sample": sample,
        }

    @app.post("/api/v1/pivot", tags=["pivot"])
    def run_pivot(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A pivot request object is required.")
        dataset = payload.get("dataset")
        if dataset is not None and not isinstance(dataset, str):
            raise ValueError("'dataset' must be a string or null.")
        use_pipeline = bool(payload.get("use_pipeline", True))
        active = project()
        if use_pipeline:
            table = active.run_pipeline(dataset_id=dataset, count_rows=False).table
        else:
            target = dataset or active.manifest.active_dataset
            if not target:
                raise ValueError("The project has no active dataset.")
            table = active.dataset_table(target)
        query = PivotQuery.from_dict(payload.get("query", payload))
        return pivot_query(active.engine, table, query).to_dict()

    # -- ad-hoc SQL --------------------------------------------------------

    @app.post("/api/v1/query/sql", tags=["query"])
    def run_sql(payload: dict[str, Any]) -> dict[str, Any]:
        """Run one read-only SQL statement against the prepared data.

        The prepared table is exposed as ``_src``::

            {"sql": "SELECT region, sum(amount) AS total FROM _src GROUP BY 1"}

        Exactly one parsed ``SELECT`` statement is accepted. File-reading and
        remote table functions are rejected, and the engine runs the statement
        in a transaction that is always rolled back. The API is meant for local
        or trusted networks; set an API token when exposing it.
        """

        statement = validate_read_sql(payload.get("sql"))
        dataset = payload.get("dataset")
        if dataset is not None and not isinstance(dataset, str):
            raise ValueError("'dataset' must be a string or null.")
        use_pipeline = payload.get("use_pipeline", True)
        if not isinstance(use_pipeline, bool):
            raise ValueError("'use_pipeline' must be true or false.")
        limit = payload.get("limit", 1000)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
            raise ValueError("'limit' must be an integer between 1 and 10000.")
        active = project()
        if use_pipeline:
            table = active.run_pipeline(dataset_id=dataset, count_rows=False).table
        else:
            target = dataset or active.manifest.active_dataset
            if not target:
                raise ValueError("The project has no active dataset.")
            table = active.dataset_table(target)
        wrapped = (
            f"WITH _src AS ({table.sql})\n"
            f"SELECT * FROM (\n{statement}\n) AS _query LIMIT {limit + 1}"
        )
        started = perf_counter()
        columns, raw_rows = table.engine.query_read_only(wrapped)
        elapsed_ms = round((perf_counter() - started) * 1000, 2)
        rows = [[_json_cell(value) for value in row] for row in raw_rows[:limit]]
        return {
            "dataset": table.name or dataset or active.manifest.active_dataset,
            "use_pipeline": use_pipeline,
            "sql": statement,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "limit": limit,
            "truncated": len(raw_rows) > limit,
            "elapsed_ms": elapsed_ms,
        }

    # -- analyses ----------------------------------------------------------

    @app.get("/api/v1/analyses", tags=["analyses"])
    def analyses_catalog() -> list[dict[str, Any]]:
        return DEFAULT_ANALYSIS_REGISTRY.catalog()

    @app.post("/api/v1/analyses/run", tags=["analyses"])
    def run_analysis(payload: dict[str, Any]) -> dict[str, Any]:
        name = payload.get("analysis")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("An object with an 'analysis' name is required.")
        params = payload.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ValueError("Analysis 'params' must be an object.")
        context = analysis_context(
            parse_requested_dataset(payload),
            bool(payload.get("use_pipeline", True)),
        )
        return DEFAULT_ANALYSIS_REGISTRY.run(name, context, params).to_dict()

    @app.post("/api/v1/analyses/batch", tags=["analyses"])
    def run_analyses_batch(payload: dict[str, Any]) -> dict[str, Any]:
        """Run several analyses; one failure does not abort the others.

        Body: ``{"analyses": [{"analysis": name, "params": {...}}, ...],
        "dataset": ..., "use_pipeline": true}``. Per-analysis dataset overrides
        inside each entry are honoured. Returns per-entry ``ok``/``error``.
        """

        raw = payload.get("analyses")
        if not isinstance(raw, list) or not raw:
            raise ValueError("'analyses' must be a non-empty list of requests.")
        default_context = analysis_context(
            parse_requested_dataset(payload),
            bool(payload.get("use_pipeline", True)),
        )
        results: list[dict[str, Any]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                results.append(
                    {"analysis": None, "status": "error", "error": "Request must be an object."}
                )
                continue
            name = entry.get("analysis")
            # Per-entry dataset/use_pipeline overrides get their own context.
            if "dataset" in entry or "use_pipeline" in entry:
                try:
                    context = analysis_context(
                        parse_requested_dataset(entry),
                        bool(entry.get("use_pipeline", payload.get("use_pipeline", True))),
                    )
                except Exception as exc:
                    results.append(
                        {"analysis": name, "status": "error", "error": str(exc)}
                    )
                    continue
            else:
                context = default_context
            outcome = DEFAULT_ANALYSIS_REGISTRY.run_many(context, [entry])[0]
            if outcome["status"] == "ok":
                results.append(
                    {
                        "analysis": outcome["analysis"],
                        "status": "ok",
                        "result": outcome["result"].to_dict(),
                    }
                )
            else:
                results.append(outcome)
        succeeded = sum(1 for item in results if item["status"] == "ok")
        return {
            "results": results,
            "succeeded": succeeded,
            "failed": len(results) - succeeded,
        }

    @app.post("/api/v1/analyses/jobs", tags=["analyses"], status_code=202)
    def submit_analysis_job(payload: dict[str, Any]) -> dict[str, Any]:
        """Queue one analysis on a worker thread; poll ``GET /analyses/jobs/{id}``.

        Body mirrors ``/analyses/run``. Unknown analyses/parameters and an
        unknown dataset fail fast with 400 at submission; execution errors
        surface later as ``status: "error"`` on the job.
        """

        name = payload.get("analysis")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("An object with an 'analysis' name is required.")
        params = payload.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ValueError("Analysis 'params' must be an object.")
        DEFAULT_ANALYSIS_REGISTRY.get(name).validate(params)
        dataset = parse_requested_dataset(payload)
        if dataset:
            project().dataset_entry(dataset)
        job = _AnalysisJob(
            job_id=uuid.uuid4().hex,
            analysis=name,
            params=dict(params),
            dataset=dataset,
            use_pipeline=bool(payload.get("use_pipeline", True)),
            project_root=str(project().root),
        )
        with analysis_jobs_lock:
            analysis_jobs[job.job_id] = job
        job.future = _JOB_EXECUTOR.submit(_execute_analysis_job, job)
        return job.to_dict(include_result=False)

    @app.get("/api/v1/analyses/jobs", tags=["analyses"])
    def list_analysis_jobs() -> list[dict[str, Any]]:
        with analysis_jobs_lock:
            jobs = list(analysis_jobs.values())
        return [job.to_dict(include_result=False) for job in reversed(jobs)]

    @app.get("/api/v1/analyses/jobs/{job_id}", tags=["analyses"])
    def get_analysis_job(job_id: str) -> dict[str, Any]:
        return _get_job(job_id).to_dict()

    @app.delete("/api/v1/analyses/jobs/{job_id}", tags=["analyses"])
    def cancel_analysis_job(job_id: str) -> dict[str, Any]:
        """Cancel a queued job, or flag a running one for its result to be discarded.

        Finished jobs (done/error/cancelled) are returned unchanged.
        """

        job = _get_job(job_id)
        with analysis_jobs_lock:
            if job.status == "queued" and job.future is not None and job.future.cancel():
                job.status = "cancelled"
                job.finished_at = _now_iso()
            elif job.status in ("queued", "running"):
                job.cancel_requested = True
        return job.to_dict()

    # -- saved analyses ----------------------------------------------------

    def saved_view(saved: Any, store: SavedAnalysisStore) -> dict[str, Any]:
        view = store.describe(saved)
        view["result"] = saved.result.to_dict() if saved.result else None
        return view

    @app.get("/api/v1/saved-analyses", tags=["analyses"])
    def list_saved_analyses() -> dict[str, Any]:
        store = saved_store()
        return {
            "analyses": store.summaries(),
            "errors": store.last_errors,
            "schedules": list(SCHEDULES),
        }

    @app.post("/api/v1/saved-analyses", status_code=201, tags=["analyses"])
    def save_analysis(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A saved analysis request object is required.")
        name = payload.get("name") or payload.get("title") or payload.get("id")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A saved analysis needs a non-empty 'name'.")
        analysis = payload.get("analysis")
        if not isinstance(analysis, str) or not analysis.strip():
            raise ValueError("A saved analysis needs an 'analysis' name.")
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError("Saved analysis 'params' must be an object.")
        schedule = payload.get("schedule") or "manual"
        if schedule not in SCHEDULES:
            raise ValueError(f"Schedule must be one of: {', '.join(SCHEDULES)}.")
        report_path = payload.get("report_path")
        if report_path is None and payload.get("report"):
            report_path = True
        store = saved_store()
        saved = store.save(
            name=name,
            analysis=analysis,
            params=params,
            dataset=parse_requested_dataset(payload),
            use_pipeline=bool(payload.get("use_pipeline", True)),
            schedule=str(schedule),
            title=payload.get("title"),
            report_path=report_path,
            overwrite=bool(payload.get("overwrite", False)),
        )
        return saved_view(saved, store)

    @app.post("/api/v1/saved-analyses/refresh", tags=["analyses"])
    def refresh_saved_analyses(
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request = payload or {}
        if not isinstance(request, dict):
            raise ValueError("A refresh request must be an object.")
        store = saved_store()
        saved_id = request.get("id") or request.get("name")
        if saved_id is not None:
            refreshed = [store.refresh(str(saved_id))]
            failures: list[dict[str, str]] = []
        elif bool(request.get("due", True)):
            refreshed, failures = store.refresh_due()
        else:
            refreshed, failures = store.refresh_all()
        return {
            "analyses": [saved_view(item, store) for item in refreshed],
            "failed": failures,
        }

    @app.get("/api/v1/saved-analyses/{saved_id}", tags=["analyses"])
    def get_saved_analysis(saved_id: str) -> dict[str, Any]:
        store = saved_store()
        return saved_view(store.get(saved_id), store)

    @app.delete("/api/v1/saved-analyses/{saved_id}", tags=["analyses"])
    def remove_saved_analysis(saved_id: str) -> dict[str, str]:
        saved_store().remove(saved_id)
        return {"removed": saved_id}

    @app.post("/api/v1/saved-analyses/{saved_id}/refresh", tags=["analyses"])
    def refresh_saved_analysis(saved_id: str) -> dict[str, Any]:
        store = saved_store()
        return saved_view(store.refresh(saved_id), store)

    @app.get(
        "/api/v1/saved-analyses/{saved_id}/report",
        response_class=HTMLResponse,
        tags=["analyses"],
    )
    def saved_analysis_report(saved_id: str) -> HTMLResponse:
        saved = saved_store().get(saved_id)
        if not saved.report_path:
            raise ValueError("This saved analysis has no report artifact.")
        path = safe_project_path(project().root, saved.report_path)
        if not path.is_file():
            raise KeyError("Report artifact not found; refresh the saved analysis.")
        return HTMLResponse(path.read_text(encoding="utf-8"))

    # -- charts and reports ------------------------------------------------

    @app.post("/api/v1/charts/render", tags=["charts"])
    def render_chart_spec(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A chart specification object is required.")
        theme = payload.get("theme") or "light"
        width = int(payload.get("width") or DEFAULT_WIDTH)
        height = int(payload.get("height") or DEFAULT_HEIGHT)
        if "charts" in payload:
            raw = payload["charts"]
            if not isinstance(raw, list) or not raw:
                raise ValueError("'charts' must be a non-empty list of specifications.")
            specs = [ChartSpec.from_dict(item) for item in raw]
            return {
                "svgs": [
                    render_chart(spec, width=width, height=height, theme=theme)
                    for spec in specs
                ]
            }
        chart_payload = payload.get("chart", payload)
        spec = ChartSpec.from_dict(chart_payload)
        return {
            "title": spec.title,
            "chart_type": spec.chart_type.value,
            "svg": render_chart(spec, width=width, height=height, theme=theme),
        }

    @app.post("/api/v1/analyses/report", tags=["analyses"])
    def analysis_report(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A report request object is required.")
        results = report_results(payload)
        active = project()
        title = payload.get("title") or "Data Studio report"
        if not isinstance(title, str):
            raise ValueError("Report 'title' must be a string.")
        theme = payload.get("theme") or "light"
        if theme not in ("light", "dark"):
            raise ValueError("Report theme must be 'light' or 'dark'.")
        destination = payload.get("destination")
        if destination is None:
            stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
            destination = f"reports/report-{stamp}.html"
        if not isinstance(destination, str) or not destination.strip():
            raise ValueError("Report 'destination' must be a non-empty string.")
        relative = destination.strip().replace("\\", "/")
        path = safe_project_path(active.root, relative)
        written = write_html_report(
            results,
            path,
            title=title,
            subtitle=payload.get("subtitle"),
            theme=theme,
            chart_width=int(payload.get("width") or DEFAULT_WIDTH),
            chart_height=int(payload.get("height") or DEFAULT_HEIGHT),
        )
        return {
            "title": title,
            "destination": str(written),
            "relative_path": relative,
            "bytes": written.stat().st_size,
            "results": [item.result_id for item in results],
            "html": written.read_text(encoding="utf-8"),
        }

    # -- semantic model ----------------------------------------------------

    @app.get("/api/v1/model", tags=["semantic"])
    def get_semantic_model() -> dict[str, Any]:
        return model_store().to_dict()

    @app.put("/api/v1/model", tags=["semantic"])
    def put_semantic_model(payload: dict[str, Any]) -> dict[str, Any]:
        raw = payload.get("model", payload)
        if not isinstance(raw, dict):
            raise ValueError("A semantic model object is required.")
        model = SemanticModel.from_dict(raw)
        store = model_store()
        saved = store.save(model)
        return store.to_dict(saved)

    @app.post("/api/v1/model/derive", status_code=201, tags=["semantic"])
    def derive_semantic_model(payload: dict[str, Any]) -> dict[str, Any]:
        name = payload.get("name") or "Semantic model"
        if not isinstance(name, str):
            raise ValueError("Model 'name' must be a string.")
        base_table = payload.get("base_table")
        if base_table is not None and not isinstance(base_table, str):
            raise ValueError("Model 'base_table' must be a dataset id or null.")
        datasets = payload.get("datasets")
        if datasets is not None and (
            not isinstance(datasets, list)
            or not all(isinstance(item, str) for item in datasets)
        ):
            raise ValueError("Model 'datasets' must be a list of dataset ids.")
        store = model_store()
        model = store.derive(
            name=name,
            base_table=base_table,
            dataset_ids=datasets,
        )
        return store.to_dict(model)

    @app.post("/api/v1/model/date-table", status_code=201, tags=["semantic"])
    def create_date_table(payload: dict[str, Any]) -> dict[str, Any]:
        start = payload.get("start")
        end = payload.get("end")
        if not isinstance(start, str) or not start.strip():
            raise ValueError("A calendar 'start' date (YYYY-MM-DD) is required.")
        if not isinstance(end, str) or not end.strip():
            raise ValueError("A calendar 'end' date (YYYY-MM-DD) is required.")
        dataset_id = payload.get("dataset", "calendar")
        if not isinstance(dataset_id, str) or not dataset_id.strip():
            raise ValueError("'dataset' must be a non-empty dataset id.")
        overwrite = bool(payload.get("overwrite", False))
        try:
            entry = generate_calendar(
                project(),
                start=start.strip(),
                end=end.strip(),
                dataset_id=dataset_id.strip(),
                overwrite=overwrite,
            )
        except CalendarError as exc:
            raise ValueError(str(exc)) from exc
        rederive = bool(payload.get("rederive", False))
        result: dict[str, Any] = {
            "dataset": entry.id,
            "rows": entry.rows,
            "checksum_sha256": entry.checksum_sha256,
        }
        if rederive:
            store = model_store()
            model = store.derive(name=f"{project().name} model")
            result["model"] = store.to_dict(model)
        return result

    @app.delete("/api/v1/model", tags=["semantic"])
    def delete_semantic_model() -> dict[str, str]:
        model_store().remove()
        return {"removed": "semantic"}

    @app.post("/api/v1/model/query", tags=["semantic"])
    def semantic_query(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A semantic query object is required.")
        query = SemanticQuery.from_dict(payload)
        engine = semantic_engine(bool(payload.get("use_pipeline", True)))
        return engine.query(query).to_dict()

    @app.get(
        "/api/v1/model/dimensions/{dimension}/values",
        tags=["semantic"],
    )
    def semantic_dimension_values(
        dimension: str,
        limit: int = Query(100, ge=1, le=1000),
        search: str | None = Query(None),
    ) -> dict[str, Any]:
        return semantic_engine().dimension_values(
            dimension, limit=limit, search=search
        )

    # -- dashboards --------------------------------------------------------

    @app.get("/api/v1/dashboards", tags=["dashboards"])
    def list_dashboards() -> dict[str, Any]:
        store = dashboard_store()
        payload = store.to_dict()
        model_obj = store.load_model()
        if model_obj is not None:
            payload["dashboards"] = store.summaries(model=model_obj)
        return payload

    @app.post("/api/v1/dashboards", status_code=201, tags=["dashboards"])
    def create_dashboard(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A dashboard object is required.")
        store = dashboard_store()
        model = model_store().load()
        overwrite = bool(payload.get("overwrite", False))
        if payload.get("id"):
            saved = store.save(
                Dashboard.from_dict(payload), model=model, overwrite=overwrite
            )
        else:
            tiles = tuple(
                DashboardTile.from_dict(item) for item in payload.get("tiles", ())
            )
            slicers = tuple(
                DashboardSlicer.from_dict(item)
                for item in payload.get("slicers", ())
            )
            bookmarks = tuple(
                DashboardBookmark.from_dict(item)
                for item in payload.get("bookmarks", ())
            )
            parameters = tuple(
                DashboardParameter.from_dict(item)
                for item in payload.get("parameters", ())
            )
            saved = store.create(
                title=str(payload.get("title", "")),
                description=str(payload.get("description", "")),
                tiles=tiles,
                slicers=slicers,
                bookmarks=bookmarks,
                parameters=parameters,
                schedule=str(payload.get("schedule", "manual")),
                report_path=payload.get("report_path"),
                model=model,
                overwrite=overwrite,
            )
        return saved.to_dict()

    @app.post("/api/v1/dashboards/refresh", tags=["dashboards"])
    def refresh_dashboards(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        if not isinstance(body, dict):
            raise ValueError("A refresh request must be an object.")
        store = dashboard_store()
        dashboard_id = body.get("id") or body.get("dashboard")
        if dashboard_id is not None:
            refreshed = [store.refresh(str(dashboard_id))]
            failures: list[dict[str, str]] = []
        elif bool(body.get("due", False)):
            refreshed, failures = store.refresh_due()
        else:
            refreshed, failures = store.refresh_all()
        model_obj = store.load_model()
        return {
            "dashboards": [
                store.describe(item, model=model_obj) for item in refreshed
            ],
            "failures": failures,
        }

    @app.get("/api/v1/dashboards/{dashboard_id}", tags=["dashboards"])
    def get_dashboard(dashboard_id: str) -> dict[str, Any]:
        return dashboard_store().get(dashboard_id).to_dict()

    @app.put("/api/v1/dashboards/{dashboard_id}", tags=["dashboards"])
    def update_dashboard(
        dashboard_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A dashboard object is required.")
        raw = dict(payload)
        raw["id"] = dashboard_id
        dashboard = Dashboard.from_dict(raw)
        return dashboard_store().save(
            dashboard, model=model_store().load(), overwrite=True
        ).to_dict()

    @app.delete("/api/v1/dashboards/{dashboard_id}", tags=["dashboards"])
    def delete_dashboard(dashboard_id: str) -> dict[str, str]:
        dashboard_store().remove(dashboard_id)
        return {"removed": dashboard_id}

    @app.post(
        "/api/v1/dashboards/{dashboard_id}/bookmarks",
        status_code=201,
        tags=["dashboards"],
    )
    def create_dashboard_bookmark(
        dashboard_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("A bookmark object is required.")
        title = str(payload.get("title", "")).strip()
        if not title:
            raise ValueError("Bookmark title must not be empty.")
        selections = payload.get("selections") or {}
        if not isinstance(selections, dict):
            raise ValueError("Bookmark selections must be an object.")
        store = dashboard_store()
        dashboard = store.get(dashboard_id)
        base = slugify(title)
        used = {item.id for item in dashboard.bookmarks}
        identifier = base
        counter = 2
        while identifier in used:
            suffix = f"-{counter}"
            identifier = f"{base[: 64 - len(suffix)]}{suffix}"
            counter += 1
        bookmark = DashboardBookmark(identifier, title, selections)
        saved = store.save(
            replace(dashboard, bookmarks=(*dashboard.bookmarks, bookmark)),
            model=model_store().load(),
            overwrite=True,
        )
        return {"bookmark": bookmark.to_dict(), "dashboard": saved.to_dict()}

    @app.delete(
        "/api/v1/dashboards/{dashboard_id}/bookmarks/{bookmark_id}",
        tags=["dashboards"],
    )
    def delete_dashboard_bookmark(
        dashboard_id: str, bookmark_id: str
    ) -> dict[str, Any]:
        store = dashboard_store()
        dashboard = store.get(dashboard_id)
        remaining = tuple(
            item for item in dashboard.bookmarks if item.id != bookmark_id
        )
        if len(remaining) == len(dashboard.bookmarks):
            raise KeyError(f"Bookmark {bookmark_id!r} does not exist.")
        saved = store.save(
            replace(dashboard, bookmarks=remaining),
            model=model_store().load(),
            overwrite=True,
        )
        return saved.to_dict()

    def render_dashboard(
        dashboard_id: str,
        payload: dict[str, Any] | None,
        *,
        theme: str = "light",
        selections: dict[str, Any] | None = None,
        filters: list[Any] | None = None,
        drill: dict[str, Any] | None = None,
        parameters: dict[str, Any] | None = None,
    ) -> Any:
        body = payload or {}
        dashboard = dashboard_store().get(dashboard_id)
        engine = semantic_engine(bool(body.get("use_pipeline", True)))
        return DashboardRenderer(engine).render(
            dashboard,
            selections=selections or body.get("selections") or {},
            filters=filters if filters is not None else body.get("filters") or (),
            drill=drill if drill is not None else body.get("drill") or {},
            parameters=parameters if parameters is not None else body.get("parameters") or {},
            theme=theme,
        )

    @app.post("/api/v1/dashboards/{dashboard_id}/render", tags=["dashboards"])
    def render_dashboard_view(
        dashboard_id: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        body = payload or {}
        theme = body.get("theme") or "light"
        if theme not in ("light", "dark"):
            raise ValueError("Dashboard theme must be 'light' or 'dark'.")
        filters = body.get("filters")
        if filters is not None and not isinstance(filters, list):
            raise ValueError("Dashboard 'filters' must be a list.")
        drill = body.get("drill")
        if drill is not None and not isinstance(drill, dict):
            raise ValueError("Dashboard 'drill' must be an object keyed by tile id.")
        parameters = body.get("parameters")
        if parameters is not None and not isinstance(parameters, dict):
            raise ValueError("Dashboard 'parameters' must be an object.")
        return render_dashboard(
            dashboard_id,
            body,
            theme=theme,
            filters=filters,
            drill=drill,
            parameters=parameters,
        ).to_dict()

    @app.get(
        "/api/v1/dashboards/{dashboard_id}/report",
        response_class=HTMLResponse,
        tags=["dashboards"],
    )
    def dashboard_report(
        dashboard_id: str,
        theme: str = Query("light"),
        selections: str | None = Query(None),
        filters: str | None = Query(None),
        drill: str | None = Query(None),
        parameters: str | None = Query(None),
    ) -> HTMLResponse:
        if theme not in ("light", "dark"):
            raise ValueError("Dashboard theme must be 'light' or 'dark'.")

        def _json_query(value: str | None, label: str) -> Any:
            if not value:
                return None
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{label!r} is not valid JSON: {exc}") from exc
            return parsed

        chosen = _json_query(selections, "selections") or {}
        if not isinstance(chosen, dict):
            raise ValueError("'selections' must be a JSON object.")
        cross = _json_query(filters, "filters") or []
        if not isinstance(cross, list):
            raise ValueError("'filters' must be a JSON array.")
        states = _json_query(drill, "drill") or {}
        if not isinstance(states, dict):
            raise ValueError("'drill' must be a JSON object.")
        params = _json_query(parameters, "parameters") or {}
        if not isinstance(params, dict):
            raise ValueError("'parameters' must be a JSON object.")
        view = render_dashboard(
            dashboard_id,
            {},
            theme=theme,
            selections=chosen,
            filters=cross,
            drill=states,
            parameters=params,
        )
        return HTMLResponse(
            render_dashboard_html(view, theme=theme)
        )

    @app.post("/api/v1/dashboards/{dashboard_id}/report", tags=["dashboards"])
    def write_dashboard_report_file(
        dashboard_id: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        body = payload or {}
        theme = body.get("theme") or "light"
        if theme not in ("light", "dark"):
            raise ValueError("Dashboard theme must be 'light' or 'dark'.")
        destination = body.get("destination")
        if destination is None:
            destination = f"reports/dashboard-{dashboard_id}.html"
        if not isinstance(destination, str) or not destination.strip():
            raise ValueError("Report 'destination' must be a non-empty string.")
        relative = destination.strip().replace("\\", "/")
        view = render_dashboard(dashboard_id, body, theme=theme)
        path = safe_project_path(project().root, relative)
        written = write_dashboard_report(
            view,
            path,
            title=body.get("title"),
            theme=theme,
        )
        return {
            "destination": str(written),
            "relative_path": relative,
            "bytes": written.stat().st_size,
            "tiles": len(view.tiles),
        }

    return app


app = create_app()
