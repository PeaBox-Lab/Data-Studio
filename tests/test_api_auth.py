"""Tests for optional API token authentication."""

from __future__ import annotations

import importlib
import os

import pytest
from fastapi.testclient import TestClient

from data_studio.api.app import create_app

cli_main = importlib.import_module("data_studio.cli.main")


def test_api_is_open_without_a_token() -> None:
    client = TestClient(create_app())
    assert client.get("/api/v1/meta").status_code == 200


def test_token_is_required_for_api_routes() -> None:
    client = TestClient(create_app(token="secret"))
    assert client.get("/api/v1/meta").status_code == 401
    assert client.get("/api/v1/meta", headers={"X-API-Token": "wrong"}).status_code == 401
    assert (
        client.get("/api/v1/meta", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    assert client.get("/api/v1/meta", headers={"X-API-Token": "secret"}).status_code == 200
    assert (
        client.get(
            "/api/v1/meta", headers={"Authorization": "Bearer secret"}
        ).status_code
        == 200
    )


def test_health_and_workspace_stay_open() -> None:
    client = TestClient(create_app(token="secret"))
    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 200


def test_token_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_STUDIO_API_TOKEN", "env-secret")
    client = TestClient(create_app())
    assert client.get("/api/v1/meta").status_code == 401
    assert (
        client.get("/api/v1/meta", headers={"X-API-Token": "env-secret"}).status_code
        == 200
    )


def test_explicit_token_overrides_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_STUDIO_API_TOKEN", "env-secret")
    client = TestClient(create_app(token="explicit"))
    assert (
        client.get("/api/v1/meta", headers={"X-API-Token": "explicit"}).status_code == 200
    )
    assert client.get("/api/v1/meta", headers={"X-API-Token": "env-secret"}).status_code == 401


def test_blank_environment_token_means_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_STUDIO_API_TOKEN", "   ")
    client = TestClient(create_app())
    assert client.get("/api/v1/meta").status_code == 200


def test_cli_serve_passes_token_to_the_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import uvicorn

    calls: list[dict[str, object]] = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append(kwargs))
    monkeypatch.setenv("DATA_STUDIO_API_TOKEN", "old")
    assert cli_main.main(["serve", "--token", "new-token", "--port", "9998"]) == 0
    assert os.environ["DATA_STUDIO_API_TOKEN"] == "new-token"
    assert calls[0]["port"] == 9998
    assert "http://127.0.0.1:9998" in capsys.readouterr().out
