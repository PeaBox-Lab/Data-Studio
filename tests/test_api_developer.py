"""Tests for the developer API: ad-hoc SQL, dataset profiles and the Python client."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest

import pytest
from fastapi.testclient import TestClient

from data_studio.api.app import create_app
from data_studio.api.client import APIError, DataStudioClient
from data_studio.api.state import ProjectManager
from data_studio.engine.duckdb_engine import DuckDBEngine, EngineError

CSV_BYTES = b"region,amount\nNorth,10.5\nSouth,7\nNorth,3.5\nSouth,\n"


@pytest.fixture
def manager() -> ProjectManager:
    return ProjectManager()


@pytest.fixture
def client(manager: ProjectManager) -> Any:
    with TestClient(create_app(manager=manager)) as instance:
        yield instance
    manager.close()


def open_project(client: TestClient, root: Path) -> dict:
    response = client.post(
        "/api/v1/project/create", json={"path": str(root), "name": "Developer API"}
    )
    assert response.status_code == 200, response.text
    return response.json()


def upload_sales(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/datasets",
        params={"filename": "sales.csv", "dataset_id": "sales"},
        content=CSV_BYTES,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 201, response.text
    return response.json()


# -- ad-hoc SQL endpoint -----------------------------------------------------


def test_sql_endpoint_aggregates_the_dataset(
    client: TestClient, tmp_path: Path
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.post(
        "/api/v1/query/sql",
        json={
            "sql": (
                "SELECT region, sum(amount) AS total, count(*) AS n "
                "FROM _src GROUP BY region ORDER BY region"
            ),
            "limit": 100,
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["columns"] == ["region", "total", "n"]
    assert payload["rows"] == [["North", 14.0, 2], ["South", 7.0, 2]]
    assert payload["row_count"] == 2
    assert payload["truncated"] is False
    assert payload["use_pipeline"] is True
    assert payload["elapsed_ms"] >= 0


def test_sql_endpoint_uses_the_prepared_pipeline(
    client: TestClient, tmp_path: Path
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    step = client.post(
        "/api/v1/pipeline/steps",
        json={"operation": "filter", "params": {"expression": "not_null(amount)"}},
    )
    assert step.status_code == 201, step.text

    prepared = client.post(
        "/api/v1/query/sql",
        json={"sql": "SELECT count(*) AS n FROM _src"},
    )
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["rows"] == [[3]]

    raw = client.post(
        "/api/v1/query/sql",
        json={"sql": "SELECT count(*) AS n FROM _src", "use_pipeline": False},
    )
    assert raw.status_code == 200, raw.text
    assert raw.json()["rows"] == [[4]]


def test_sql_endpoint_honours_the_row_limit(
    client: TestClient, tmp_path: Path
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.post(
        "/api/v1/query/sql",
        json={"sql": "SELECT region FROM _src ORDER BY region", "limit": 1},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["row_count"] == 1
    assert payload["truncated"] is True


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM _src",
        "DROP TABLE sales",
        "ATTACH 'other.db' AS other",
        "SELECT 1; DROP TABLE sales",
        "INSTALL httpfs",
        "PRAGMA database_list",
        "SELECT 1 --\r; DROP TABLE sales",
        "SELECT 1; COMMIT; DROP TABLE sales",
        "SELECT * FROM read_text('C:/Windows/win.ini')",
        "SELECT * FROM \"read_text\"('C:/Windows/win.ini')",
        "SELECT * FROM read_csv('http://example.com/data.csv')",
        "SELECT * FROM glob('*')",
        "SELECT * FROM query('SELECT 1')",
    ],
)
def test_sql_endpoint_rejects_statements_with_side_effects(
    client: TestClient, tmp_path: Path, sql: str
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.post("/api/v1/query/sql", json={"sql": sql})
    assert response.status_code == 400, response.text
    assert "detail" in response.json()


def test_sql_endpoint_leaves_the_project_untouched(
    client: TestClient, tmp_path: Path
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.post(
        "/api/v1/query/sql", json={"sql": "SELECT 1; COMMIT; DROP TABLE sales"}
    )
    assert response.status_code == 400
    datasets = client.get("/api/v1/datasets").json()
    assert [item["id"] for item in datasets] == ["sales"]


@pytest.mark.parametrize("sql", [None, "", "   ", 42])
def test_sql_endpoint_rejects_missing_sql(
    client: TestClient, tmp_path: Path, sql: Any
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.post("/api/v1/query/sql", json={"sql": sql})
    assert response.status_code == 400
    assert "sql" in response.json()["detail"]


def test_sql_endpoint_rejects_a_non_boolean_use_pipeline(
    client: TestClient, tmp_path: Path
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.post(
        "/api/v1/query/sql", json={"sql": "SELECT 1", "use_pipeline": "false"}
    )
    assert response.status_code == 400
    assert "use_pipeline" in response.json()["detail"]


def test_sql_endpoint_turns_non_finite_numbers_into_null(
    client: TestClient, tmp_path: Path
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.post(
        "/api/v1/query/sql",
        json={"sql": "SELECT 'nan'::DOUBLE AS x, 'inf'::DOUBLE AS y"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["rows"] == [[None, None]]


def test_sql_endpoint_ignores_keywords_inside_strings(
    client: TestClient, tmp_path: Path
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.post(
        "/api/v1/query/sql",
        json={"sql": "SELECT 'drop table sales' AS note, 1 AS one"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["rows"] == [["drop table sales", 1]]


def test_sql_endpoint_accepts_a_cte(client: TestClient, tmp_path: Path) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.post(
        "/api/v1/query/sql",
        json={
            "sql": (
                "WITH per_region AS (SELECT region, sum(amount) AS total "
                "FROM _src GROUP BY region) "
                "SELECT * FROM per_region WHERE total > 10"
            )
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["rows"] == [["North", 14.0]]


def test_sql_endpoint_rejects_a_bad_limit(
    client: TestClient, tmp_path: Path
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.post(
        "/api/v1/query/sql",
        json={"sql": "SELECT 1", "limit": 100000},
    )
    assert response.status_code == 400
    assert "limit" in response.json()["detail"]


def test_sql_endpoint_requires_a_project(client: TestClient) -> None:
    response = client.post("/api/v1/query/sql", json={"sql": "SELECT 1"})
    assert response.status_code == 409
    assert "No project" in response.json()["detail"]


def test_engine_read_only_query_rejects_writes() -> None:
    with DuckDBEngine() as engine:
        with pytest.raises(ValueError, match="SELECT"):
            engine.query_read_only("CREATE TABLE sneak AS SELECT 1 AS value")
        with pytest.raises(ValueError, match="one SQL statement"):
            engine.query_read_only("SELECT 1; DROP TABLE keep")
        remaining = engine.query(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_name = 'sneak'"
        )
        assert remaining == [(0,)]


def test_engine_read_only_query_recovers_after_an_error() -> None:
    with DuckDBEngine() as engine:
        with pytest.raises(EngineError):
            engine.query_read_only("SELECT * FROM does_not_exist")
        assert engine.query("SELECT 41 + 1") == [(42,)]


def test_engine_read_only_query_returns_columns_and_rows() -> None:
    with DuckDBEngine() as engine:
        columns, rows = engine.query_read_only(
            "SELECT 'a' AS label, 1 AS value UNION ALL SELECT 'b', 2"
        )
        assert columns == ["label", "value"]
        assert rows == [("a", 1), ("b", 2)]


# -- dataset profile endpoint ------------------------------------------------


def test_profile_endpoint_describes_columns(
    client: TestClient, tmp_path: Path
) -> None:
    open_project(client, tmp_path / "Demo")
    upload_sales(client)
    response = client.get("/api/v1/datasets/sales/profile")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["dataset"] == "sales"
    assert payload["use_pipeline"] is True
    assert [column["name"] for column in payload["schema"]["columns"]] == [
        "region",
        "amount",
    ]
    by_name = {column["column"]: column for column in payload["columns"]}
    assert by_name["amount"]["missing"] == 1
    assert by_name["amount"]["type"] == "float"
    assert payload["totals"]["rows"] == 4
    assert payload["totals"]["columns"] == 2
    assert isinstance(payload["narrative"], str) and payload["narrative"]


def test_profile_endpoint_reports_unknown_datasets(
    client: TestClient, tmp_path: Path
) -> None:
    open_project(client, tmp_path / "Demo")
    response = client.get("/api/v1/datasets/nope/profile")
    assert response.status_code == 404


def test_profile_endpoint_requires_a_project(client: TestClient) -> None:
    response = client.get("/api/v1/datasets/sales/profile")
    assert response.status_code == 409


# -- Python client -----------------------------------------------------------


class FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def read(self) -> bytes:
        return self.payload

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def test_client_returns_decoded_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[urlrequest.Request] = []

    def fake_urlopen(req: urlrequest.Request, timeout: float | None = None) -> FakeResponse:
        calls.append(req)
        return FakeResponse(json.dumps({"status": "ok", "version": "1.0"}).encode())

    monkeypatch.setattr(urlrequest, "urlopen", fake_urlopen)
    client = DataStudioClient("http://example.test:8765/", token="secret")
    assert client.health() == {"status": "ok", "version": "1.0"}
    assert calls[0].full_url == "http://example.test:8765/health"
    assert calls[0].get_header("Authorization") == "Bearer secret"


def test_client_encodes_query_params_and_raw_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[urlrequest.Request] = []

    def fake_urlopen(req: urlrequest.Request, timeout: float | None = None) -> FakeResponse:
        calls.append(req)
        return FakeResponse(b'{"id": "sales"}')

    monkeypatch.setattr(urlrequest, "urlopen", fake_urlopen)
    client = DataStudioClient("http://example.test")
    client.upload_dataset("sales.csv", b"a,b\n1,2\n", dataset_id="sales", sheet="Sheet1")
    url = calls[0].full_url
    assert "filename=sales.csv" in url
    assert "dataset_id=sales" in url
    assert "sheet=Sheet1" in url
    assert "replace=false" in url
    assert calls[0].data == b"a,b\n1,2\n"
    assert calls[0].get_header("Content-type") == "application/octet-stream"


def test_client_raises_api_error_with_the_server_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing(
        req: urlrequest.Request, timeout: float | None = None
    ) -> FakeResponse:
        raise urlerror.HTTPError(
            req.full_url,
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"detail": "Unknown analysis"}'),
        )

    monkeypatch.setattr(urlrequest, "urlopen", failing)
    client = DataStudioClient("http://example.test")
    with pytest.raises(APIError) as info:
        client.run_analysis("nope")
    assert info.value.status == 400
    assert info.value.detail == "Unknown analysis"


def test_client_flattens_validation_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b'{"detail": [{"msg": "field required", "loc": ["body", "spec"]}]}'

    def failing(
        req: urlrequest.Request, timeout: float | None = None
    ) -> FakeResponse:
        raise urlerror.HTTPError(
            req.full_url, 422, "Unprocessable Entity", {}, io.BytesIO(body)
        )

    monkeypatch.setattr(urlrequest, "urlopen", failing)
    client = DataStudioClient("http://example.test")
    with pytest.raises(APIError) as info:
        client.run_experiment({})
    assert info.value.status == 422
    assert info.value.detail == "field required"


def test_client_rejects_a_bad_timeout() -> None:
    with pytest.raises(ValueError, match="timeout"):
        DataStudioClient(timeout=0)


def test_client_reports_an_unreachable_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreachable(req: urlrequest.Request, timeout: float | None = None) -> FakeResponse:
        raise urlerror.URLError("connection refused")

    monkeypatch.setattr(urlrequest, "urlopen", unreachable)
    client = DataStudioClient("http://example.test")
    with pytest.raises(APIError) as info:
        client.health()
    assert info.value.status == 0
    assert "connection refused" in info.value.detail


def test_client_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_STUDIO_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("DATA_STUDIO_API_TOKEN", "env-token")
    client = DataStudioClient.from_env()
    assert client.base_url == "http://127.0.0.1:9999"
    assert client.token == "env-token"
