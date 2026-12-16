"""Background analysis jobs: submit/poll/cancel semantics of /analyses/jobs."""

from __future__ import annotations

import importlib
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from data_studio.analysis import DEFAULT_ANALYSIS_REGISTRY
from data_studio.api.app import create_app

cli_main = importlib.import_module("data_studio.cli.main")

CSV_TEXT = "months,churned,amount\n1,1,10\n2,1,20\n2,0,30\n3,1,40\n5,1,50\n"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    root = tmp_path / "Jobs"
    assert cli_main.main(["init", str(root), "--name", "Jobs"]) == 0
    source = tmp_path / "surv.csv"
    source.write_text(CSV_TEXT, encoding="utf-8")
    assert cli_main.main(["add-dataset", str(root), str(source), "--id", "surv"]) == 0
    return TestClient(create_app(root))


def _poll(
    test_client: TestClient, job_id: str, want: set[str], timeout: float = 30.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = test_client.get(f"/api/v1/analyses/jobs/{job_id}").json()
        if job["status"] in want:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} never reached {sorted(want)}")


def _submit(test_client: TestClient, payload: dict[str, Any]) -> dict[str, Any]:
    response = test_client.post("/api/v1/analyses/jobs", json=payload)
    assert response.status_code == 202
    return response.json()


def test_workspace_surfaces_background_jobs() -> None:
    html = (
        Path(__file__).resolve().parent.parent
        / "data_studio"
        / "api"
        / "static"
        / "index.html"
    ).read_text(encoding="utf-8")
    for marker in (
        'id="runAnalysisJob"',
        'id="cancelAnalysisJob"',
        'id="analysisJobBar"',
        "/api/v1/analyses/jobs",
        "pollAnalysisJob",
    ):
        assert marker in html


def test_job_runs_and_matches_sync_result(client: TestClient) -> None:
    payload = {
        "analysis": "kaplan_meier",
        "params": {"duration": "months", "event": "churned"},
        "use_pipeline": False,
    }
    submitted = _submit(client, payload)
    assert submitted["status"] in ("queued", "running")
    assert "result" not in submitted  # submission responses omit the result
    assert submitted["started_at"] is None or submitted["status"] == "running"

    job = _poll(client, submitted["job_id"], {"done"})
    assert job["analysis"] == "kaplan_meier"
    assert job["error"] is None
    assert job["finished_at"] is not None
    assert job["result"]["kind"] == "kaplan_meier"
    assert job["result"]["metrics"]["median_survival"] == 3.0

    sync = client.post("/api/v1/analyses/run", json=payload)
    assert sync.status_code == 200
    assert job["result"]["metrics"] == sync.json()["metrics"]
    assert job["result"]["narrative"] == sync.json()["narrative"]

    listed = client.get("/api/v1/analyses/jobs").json()
    assert [item["job_id"] for item in listed] == [submitted["job_id"]]
    assert "result" not in listed[0]


def test_job_submission_fails_fast(client: TestClient) -> None:
    unknown = client.post("/api/v1/analyses/jobs", json={"analysis": "nope"})
    assert unknown.status_code == 400
    missing_param = client.post(
        "/api/v1/analyses/jobs",
        json={"analysis": "kaplan_meier", "params": {"event": "churned"}},
    )
    assert missing_param.status_code == 400
    unknown_dataset = client.post(
        "/api/v1/analyses/jobs",
        json={
            "analysis": "kaplan_meier",
            "params": {"duration": "months", "event": "churned"},
            "dataset": "missing",
        },
    )
    # Unknown dataset ids are 404s, matching the synchronous endpoints.
    assert unknown_dataset.status_code == 404
    # Nothing was queued.
    assert client.get("/api/v1/analyses/jobs").json() == []


def test_job_execution_error_is_recorded(client: TestClient) -> None:
    submitted = _submit(
        client,
        {
            "analysis": "value_counts",
            "params": {"column": "nope"},
            "use_pipeline": False,
        },
    )
    job = _poll(client, submitted["job_id"], {"error"})
    assert job["result"] is None
    assert "nope" in job["error"]


def test_unknown_job_404(client: TestClient) -> None:
    assert client.get("/api/v1/analyses/jobs/does-not-exist").status_code == 404
    assert (
        client.request("DELETE", "/api/v1/analyses/jobs/does-not-exist").status_code
        == 404
    )


def test_cancel_queued_and_running_jobs(client: TestClient) -> None:
    definition = DEFAULT_ANALYSIS_REGISTRY.get("kaplan_meier")
    original_run = definition.run
    release = threading.Event()

    def slow_run(context: Any, params: Any) -> Any:
        assert release.wait(timeout=30)
        return original_run(context, params)

    payload = {
        "analysis": "kaplan_meier",
        "params": {"duration": "months", "event": "churned"},
        "use_pipeline": False,
    }
    object.__setattr__(definition, "run", slow_run)
    try:
        first = _submit(client, payload)
        second = _submit(client, payload)
        third = _submit(client, payload)
        # Both workers (default 2) are busy in the slowed analysis; the
        # third job is still queued and cancels immediately.
        _poll(client, first["job_id"], {"running"})
        cancelled_queued = client.request(
            "DELETE", f"/api/v1/analyses/jobs/{third['job_id']}"
        ).json()
        assert cancelled_queued["status"] == "cancelled"
        assert cancelled_queued["finished_at"] is not None

        # A running job is flagged; its result is discarded on completion.
        flagged = client.request(
            "DELETE", f"/api/v1/analyses/jobs/{first['job_id']}"
        ).json()
        assert flagged["cancel_requested"] is True
        assert flagged["status"] == "running"

        release.set()
        done = _poll(client, second["job_id"], {"done"})
        assert done["result"]["kind"] == "kaplan_meier"
        discarded = _poll(client, first["job_id"], {"cancelled"})
        assert discarded["result"] is None
        assert discarded["error"] is None
        still_cancelled = _poll(client, third["job_id"], {"cancelled"})
        assert still_cancelled["result"] is None

        # Cancelling a finished job is idempotent.
        again = client.request(
            "DELETE", f"/api/v1/analyses/jobs/{second['job_id']}"
        ).json()
        assert again["status"] == "done"
        assert again["result"] is not None
    finally:
        release.set()
        object.__setattr__(definition, "run", original_run)
