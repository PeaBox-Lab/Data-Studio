"""Dependency-free Python client for the Data Studio HTTP API.

The client mirrors the REST surface one method per endpoint so a developer can
drive a running ``data-studio serve`` instance from Python without hand-writing
requests::

    from data_studio.api import DataStudioClient

    client = DataStudioClient("http://127.0.0.1:8765")
    client.create_project(r"C:\\work\\demo", name="Demo")
    client.upload_dataset("sales", "sales.csv", Path("sales.csv").read_bytes())
    result = client.run_analysis("descriptive_stats")

It uses only the standard library (``urllib``), so it adds no dependency to the
package. Every method returns the API's decoded JSON (or text for HTML report
endpoints) and raises :class:`APIError` for an error status or an unreachable
server.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib import error, parse, request

DEFAULT_BASE_URL = "http://127.0.0.1:8765"


class APIError(RuntimeError):
    """The API answered with an error status, or could not be reached."""

    def __init__(self, status: int, detail: str, payload: Any = None) -> None:
        super().__init__(f"{status}: {detail}" if status else detail)
        self.status = status
        self.detail = detail
        self.payload = payload


class DataStudioClient:
    """A thin client for one running Data Studio server."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        token: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty string.")
        self.base_url = base_url.strip().rstrip("/")
        self.token = token or None
        self.timeout = float(timeout)
        if self.timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds.")

    @classmethod
    def from_env(cls) -> DataStudioClient:
        """Build a client from ``DATA_STUDIO_URL`` and ``DATA_STUDIO_API_TOKEN``."""

        return cls(
            os.environ.get("DATA_STUDIO_URL", DEFAULT_BASE_URL),
            token=os.environ.get("DATA_STUDIO_API_TOKEN") or None,
        )

    # -- transport ---------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
        content_type: str | None = None,
        expect_json: bool = True,
    ) -> Any:
        url = self.base_url + path
        if params:
            clean = {
                key: (
                    "true" if value is True else "false" if value is False else value
                )
                for key, value in params.items()
                if value is not None
            }
            if clean:
                url = f"{url}?{parse.urlencode(clean, doseq=True)}"
        headers = {"Accept": "application/json" if expect_json else "text/html"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body: bytes | None = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif data is not None:
            body = bytes(data)
            headers["Content-Type"] = content_type or "application/octet-stream"
        req = request.Request(url, data=body, headers=headers, method=method.upper())
        try:
            with request.urlopen(req, timeout=self.timeout) as response:
                raw = response.read()
        except error.HTTPError as exc:
            raw = exc.read()
            payload: Any = None
            detail = str(exc.reason)
            if raw:
                try:
                    payload = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    detail = raw.decode("utf-8", "replace")
                else:
                    if isinstance(payload, dict) and payload.get("detail"):
                        value = payload["detail"]
                        if isinstance(value, list):
                            detail = "; ".join(
                                str(item.get("msg", item))
                                if isinstance(item, dict)
                                else str(item)
                                for item in value
                            )
                        else:
                            detail = str(value)
            raise APIError(exc.code, detail, payload) from exc
        except error.URLError as exc:
            raise APIError(0, f"Cannot reach {url}: {exc.reason}") from exc
        if not raw:
            return None
        if not expect_json:
            return raw.decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return raw.decode("utf-8", "replace")

    # -- system ------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def meta(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/meta")

    def plugins(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/plugins")

    def openapi(self) -> dict[str, Any]:
        return self._request("GET", "/openapi.json")

    # -- project lifecycle --------------------------------------------------

    def project(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/project")

    def open_project(self, path: str | Path, *, verify: bool = False) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/project/open",
            json_body={"path": str(path), "verify": verify},
        )

    def create_project(self, path: str | Path, *, name: str | None = None) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/project/create",
            json_body={"path": str(path), "name": name},
        )

    def close_project(self) -> dict[str, Any]:
        return self._request("POST", "/api/v1/project/close")

    # -- datasets -----------------------------------------------------------

    def datasets(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/datasets")

    def upload_dataset(
        self,
        filename: str,
        content: bytes | bytearray | memoryview | str,
        *,
        dataset_id: str | None = None,
        format: str | None = None,
        replace: bool = False,
        sheet: str | int | None = None,
        all_sheets: bool = False,
        header_row: int = 0,
        skip_rows: int = 0,
    ) -> dict[str, Any]:
        """Upload a CSV/Excel/JSON/Parquet file and import it as a dataset."""

        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        return self._request(
            "POST",
            "/api/v1/datasets",
            params={
                "filename": filename,
                "dataset_id": dataset_id,
                "format": format,
                "replace": replace,
                "sheet": sheet,
                "all_sheets": all_sheets,
                "header_row": header_row,
                "skip_rows": skip_rows,
            },
            data=data,
        )

    def describe_source(self, path: str | Path) -> dict[str, Any]:
        return self._request(
            "GET", "/api/v1/datasets/describe-source", params={"path": str(path)}
        )

    def describe_upload(self, data: bytes, filename: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/datasets/describe-upload",
            params={"filename": filename},
            data=data,
        )

    def remove_dataset(self, dataset_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/datasets/{dataset_id}")

    def dataset_schema(self, dataset_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/datasets/{dataset_id}/schema")

    def preview_dataset(self, dataset_id: str, *, limit: int = 50) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/datasets/{dataset_id}/preview",
            params={"limit": limit},
        )

    def dataset_profile(
        self,
        dataset_id: str,
        *,
        use_pipeline: bool = True,
        missing_threshold: float = 5.0,
        check_duplicates: bool = True,
    ) -> dict[str, Any]:
        """Column types, missing values, ranges, distinct counts and duplicates."""

        return self._request(
            "GET",
            f"/api/v1/datasets/{dataset_id}/profile",
            params={
                "use_pipeline": use_pipeline,
                "missing_threshold": missing_threshold,
                "check_duplicates": check_duplicates,
            },
        )

    def get_format(self, dataset_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/datasets/{dataset_id}/format")

    def put_format(self, dataset_id: str, rules: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        return self._request(
            "PUT",
            f"/api/v1/datasets/{dataset_id}/format",
            json_body={"rules": list(rules)},
        )

    # -- pipeline ------------------------------------------------------------

    def operations(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/operations")

    def pipeline(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/pipeline")

    def save_pipeline(self, pipeline: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("PUT", "/api/v1/pipeline", json_body=dict(pipeline))

    def add_step(
        self,
        operation: str,
        params: Mapping[str, Any] | None = None,
        *,
        step_id: str | None = None,
        title: str | None = None,
        enabled: bool = True,
        position: int | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/pipeline/steps",
            json_body={
                "operation": operation,
                "params": dict(params or {}),
                "id": step_id,
                "title": title,
                "enabled": enabled,
                "position": position,
            },
        )

    def remove_step(self, step_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/pipeline/steps/{step_id}")

    def undo(self) -> dict[str, Any]:
        return self._request("POST", "/api/v1/pipeline/undo")

    def run(
        self,
        *,
        dataset: str | None = None,
        use_cache: bool = True,
        count_rows: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/run",
            params={
                "dataset": dataset,
                "use_cache": use_cache,
                "count_rows": count_rows,
            },
        )

    def run_preview(
        self, *, limit: int = 50, dataset: str | None = None
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/run/preview",
            params={"limit": limit, "dataset": dataset},
        )

    def export_data(
        self,
        destination: str,
        *,
        dataset: str | None = None,
        format: str | None = None,
        workbook: bool = False,
        overwrite: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/export",
            json_body={
                "destination": destination,
                "dataset": dataset,
                "format": format,
                "workbook": workbook,
                "overwrite": overwrite,
            },
        )

    def export_script(
        self, *, format: str = "python", destination: str | None = None
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/script",
            json_body={"format": format, "destination": destination},
        )

    def check_formula(
        self,
        expression: str,
        *,
        dataset: str | None = None,
        use_pipeline: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/formula/check",
            json_body={
                "expression": expression,
                "dataset": dataset,
                "use_pipeline": use_pipeline,
            },
        )

    def pivot(
        self,
        query: Mapping[str, Any],
        *,
        dataset: str | None = None,
        use_pipeline: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/pivot",
            json_body={
                "query": dict(query),
                "dataset": dataset,
                "use_pipeline": use_pipeline,
            },
        )

    def run_sql(
        self,
        sql: str,
        *,
        dataset: str | None = None,
        use_pipeline: bool = True,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Run one read-only SELECT/WITH statement; the prepared table is ``_src``."""

        return self._request(
            "POST",
            "/api/v1/query/sql",
            json_body={
                "sql": sql,
                "dataset": dataset,
                "use_pipeline": use_pipeline,
                "limit": limit,
            },
        )

    # -- analyses ------------------------------------------------------------

    def analyses(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/analyses")

    def run_analysis(
        self,
        analysis: str,
        params: Mapping[str, Any] | None = None,
        *,
        dataset: str | None = None,
        use_pipeline: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/analyses/run",
            json_body={
                "analysis": analysis,
                "params": dict(params or {}),
                "dataset": dataset,
                "use_pipeline": use_pipeline,
            },
        )

    def run_analyses_batch(
        self,
        analyses: Sequence[Mapping[str, Any]],
        *,
        dataset: str | None = None,
        use_pipeline: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/analyses/batch",
            json_body={
                "analyses": [dict(item) for item in analyses],
                "dataset": dataset,
                "use_pipeline": use_pipeline,
            },
        )

    def submit_analysis_job(
        self,
        analysis: str,
        params: Mapping[str, Any] | None = None,
        *,
        dataset: str | None = None,
        use_pipeline: bool = True,
    ) -> dict[str, Any]:
        """Queue an analysis in the background; poll :meth:`analysis_job`."""

        return self._request(
            "POST",
            "/api/v1/analyses/jobs",
            json_body={
                "analysis": analysis,
                "params": dict(params or {}),
                "dataset": dataset,
                "use_pipeline": use_pipeline,
            },
        )

    def analysis_jobs(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/analyses/jobs")

    def analysis_job(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/analyses/jobs/{job_id}")

    def cancel_analysis_job(self, job_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/analyses/jobs/{job_id}")

    def analysis_report(
        self,
        analyses: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        *,
        title: str | None = None,
        theme: str = "light",
        destination: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(analyses, Mapping):
            entries = [dict(analyses)]
        else:
            entries = [dict(item) for item in analyses]
        return self._request(
            "POST",
            "/api/v1/analyses/report",
            json_body={
                "analyses": entries,
                "title": title,
                "theme": theme,
                "destination": destination,
            },
        )

    # -- saved analyses ------------------------------------------------------

    def saved_analyses(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/saved-analyses")

    def save_analysis(
        self,
        name: str,
        analysis: str,
        params: Mapping[str, Any] | None = None,
        *,
        dataset: str | None = None,
        use_pipeline: bool = True,
        schedule: str = "manual",
        report: bool = False,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/saved-analyses",
            json_body={
                "name": name,
                "analysis": analysis,
                "params": dict(params or {}),
                "dataset": dataset,
                "use_pipeline": use_pipeline,
                "schedule": schedule,
                "report": report,
                "overwrite": overwrite,
            },
        )

    def saved_analysis(self, saved_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/saved-analyses/{saved_id}")

    def refresh_saved_analyses(
        self, *, saved_id: str | None = None, due: bool = True
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"due": due}
        if saved_id is not None:
            body["id"] = saved_id
        return self._request(
            "POST", "/api/v1/saved-analyses/refresh", json_body=body
        )

    def refresh_saved_analysis(self, saved_id: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/saved-analyses/{saved_id}/refresh"
        )

    def remove_saved_analysis(self, saved_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/saved-analyses/{saved_id}")

    def saved_analysis_report(self, saved_id: str) -> str:
        return self._request(
            "GET",
            f"/api/v1/saved-analyses/{saved_id}/report",
            expect_json=False,
        )

    # -- charts --------------------------------------------------------------

    def render_chart(
        self,
        chart: Mapping[str, Any],
        *,
        theme: str = "light",
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/charts/render",
            json_body={
                "chart": dict(chart),
                "theme": theme,
                "width": width,
                "height": height,
            },
        )

    def render_charts(
        self,
        charts: Sequence[Mapping[str, Any]],
        *,
        theme: str = "light",
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/charts/render",
            json_body={
                "charts": [dict(chart) for chart in charts],
                "theme": theme,
                "width": width,
                "height": height,
            },
        )

    # -- semantic model ------------------------------------------------------

    def model(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/model")

    def save_model(self, model: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("PUT", "/api/v1/model", json_body={"model": dict(model)})

    def derive_model(
        self,
        *,
        name: str | None = None,
        base_table: str | None = None,
        datasets: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/model/derive",
            json_body={
                "name": name,
                "base_table": base_table,
                "datasets": list(datasets) if datasets is not None else None,
            },
        )

    def delete_model(self) -> dict[str, Any]:
        return self._request("DELETE", "/api/v1/model")

    def create_date_table(
        self,
        start: str,
        end: str,
        *,
        dataset_id: str = "calendar",
        overwrite: bool = False,
        rederive: bool = False,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/model/date-table",
            json_body={
                "start": start,
                "end": end,
                "dataset": dataset_id,
                "overwrite": overwrite,
                "rederive": rederive,
            },
        )

    def semantic_query(
        self,
        query: Mapping[str, Any],
        *,
        use_pipeline: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/model/query",
            json_body={**dict(query), "use_pipeline": use_pipeline},
        )

    def dimension_values(
        self,
        dimension: str,
        *,
        limit: int = 100,
        search: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/model/dimensions/{dimension}/values",
            params={"limit": limit, "search": search},
        )

    # -- dashboards ----------------------------------------------------------

    def dashboards(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/dashboards")

    def create_dashboard(self, dashboard: Mapping[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", "/api/v1/dashboards", json_body=dict(dashboard)
        )

    def dashboard(self, dashboard_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/dashboards/{dashboard_id}")

    def save_dashboard(
        self, dashboard_id: str, dashboard: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "PUT",
            f"/api/v1/dashboards/{dashboard_id}",
            json_body=dict(dashboard),
        )

    def remove_dashboard(self, dashboard_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/dashboards/{dashboard_id}")

    def refresh_dashboards(
        self, *, dashboard_id: str | None = None, due: bool = False
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"due": due}
        if dashboard_id is not None:
            body["id"] = dashboard_id
        return self._request(
            "POST", "/api/v1/dashboards/refresh", json_body=body
        )

    def add_bookmark(
        self,
        dashboard_id: str,
        title: str,
        selections: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/dashboards/{dashboard_id}/bookmarks",
            json_body={"title": title, "selections": dict(selections or {})},
        )

    def remove_bookmark(self, dashboard_id: str, bookmark_id: str) -> dict[str, Any]:
        return self._request(
            "DELETE", f"/api/v1/dashboards/{dashboard_id}/bookmarks/{bookmark_id}"
        )

    def render_dashboard(
        self,
        dashboard_id: str,
        *,
        selections: Mapping[str, Any] | None = None,
        filters: Sequence[Mapping[str, Any]] | None = None,
        drill: Mapping[str, Any] | None = None,
        parameters: Mapping[str, Any] | None = None,
        theme: str = "light",
        use_pipeline: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/dashboards/{dashboard_id}/render",
            json_body={
                "selections": dict(selections or {}),
                "filters": list(filters or ()),
                "drill": dict(drill or {}),
                "parameters": dict(parameters or {}),
                "theme": theme,
                "use_pipeline": use_pipeline,
            },
        )

    def dashboard_report(
        self,
        dashboard_id: str,
        *,
        theme: str = "light",
        selections: Mapping[str, Any] | None = None,
    ) -> str:
        params: dict[str, Any] = {"theme": theme}
        if selections:
            params["selections"] = json.dumps(dict(selections))
        return self._request(
            "GET",
            f"/api/v1/dashboards/{dashboard_id}/report",
            params=params,
            expect_json=False,
        )

    def write_dashboard_report(
        self,
        dashboard_id: str,
        *,
        destination: str | None = None,
        theme: str = "light",
        title: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/dashboards/{dashboard_id}/report",
            json_body={
                "destination": destination,
                "theme": theme,
                "title": title,
            },
        )

    # -- experiments ---------------------------------------------------------

    def experiments(
        self,
        *,
        task: str | None = None,
        metric: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/experiments",
            params={"task": task, "metric": metric, "limit": limit},
        )

    def run_experiment(
        self, spec: Mapping[str, Any], *, repeats: int = 1
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/experiments",
            json_body={"spec": dict(spec), "repeats": repeats},
        )

    def experiment(self, experiment_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/experiments/{experiment_id}")

    def experiment_card(self, experiment_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/experiments/{experiment_id}/card")

    def monitor_experiment(
        self,
        experiment_id: str,
        *,
        dataset: str | None = None,
        use_pipeline: bool | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/experiments/{experiment_id}/monitor",
            json_body={"dataset": dataset, "use_pipeline": use_pipeline},
        )

    def remove_experiment(self, experiment_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/experiments/{experiment_id}")

    # -- publish -------------------------------------------------------------

    def publish(
        self,
        destination: str | Path,
        *,
        include_datasets: bool = True,
        include_reports: bool = True,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/publish",
            json_body={
                "destination": str(destination),
                "include_datasets": include_datasets,
                "include_reports": include_reports,
                "overwrite": overwrite,
            },
        )

    def verify_bundle(self, bundle: str | Path) -> dict[str, Any]:
        return self._request(
            "POST", "/api/v1/publish/verify", json_body={"bundle": str(bundle)}
        )

    def import_bundle(
        self, bundle: str | Path, destination: str | Path, *, overwrite: bool = False
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/publish/import",
            json_body={
                "bundle": str(bundle),
                "destination": str(destination),
                "overwrite": overwrite,
            },
        )


__all__ = ["DEFAULT_BASE_URL", "APIError", "DataStudioClient"]
