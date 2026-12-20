"""Desktop revamp smoke tests (offscreen Qt, no display needed)."""

from __future__ import annotations

import os
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pandas as pd
import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox


@pytest.fixture(scope="module")
def app() -> QApplication:
    instance = QApplication.instance() or QApplication([])
    yield instance


@pytest.fixture()
def window(app: QApplication, monkeypatch: pytest.MonkeyPatch):
    # Never block a headless run on a modal dialog.
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: 0))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: 0))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: 0))
    from data_studio.ui.app import MainWindow

    win = MainWindow()
    win.app_ref = app  # background tasks are dispatched through the app
    win.show()
    app.processEvents()
    yield win
    win.close()
    app.processEvents()


def _wait_background(app: QApplication, condition=None, timeout: float = 60.0) -> None:
    """Process events until ``condition`` holds and the thread pool is idle."""
    import time

    from PySide6.QtCore import QThreadPool

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        idle = QThreadPool.globalInstance().activeThreadCount() == 0
        if idle and (condition is None or condition()):
            app.processEvents()
            return
        time.sleep(0.01)
    raise TimeoutError("background UI task did not finish")


def _select_list_item(window, list_widget, code: str) -> bool:
    for index in range(list_widget.count()):
        item = list_widget.item(index)
        if item.data(Qt.UserRole) == code:
            list_widget.setCurrentRow(index)
            return True
    return False


def test_five_page_navigation_and_aliases(window) -> None:
    assert list(window.nav_buttons) == ["home", "table", "prepare", "insights", "export"]
    assert window.pages.count() == 5
    for key, expected in [
        ("home", 0),
        ("table", 1),
        ("prepare", 2),
        ("insights", 3),
        ("export", 4),
        ("clean", 2),
        ("process", 2),
        ("analyze", 3),
        ("charts", 3),
        ("dashboards", 3),
    ]:
        window.show_page(key)
        assert window.pages.currentIndex() == expected


def test_context_header_shows_sample_and_stats(window) -> None:
    assert "Sample data" in window.context_label.text()
    assert "6 rows" in window.context_stats.text()
    assert not window.header_undo_btn.isEnabled()


def test_grouped_searchable_catalogues(window) -> None:
    headers = [
        window.analysis_list.item(i).text()
        for i in range(window.analysis_list.count())
        if not window.analysis_list.item(i).data(Qt.UserRole)
    ]
    assert "Summaries" in headers
    assert any("Tests" in header for header in headers)
    window._filter_analysis_list("t-test")
    visible = [
        window.analysis_list.item(i).text()
        for i in range(window.analysis_list.count())
        if not window.analysis_list.item(i).isHidden()
    ]
    assert "t-test" in visible
    window._filter_analysis_list("")

    step_headers = [
        window.step_list.item(i).text()
        for i in range(window.step_list.count())
        if not window.step_list.item(i).data(Qt.UserRole)
    ]
    assert "Text" in step_headers


def test_cell_edit_is_undoable(window) -> None:
    index = window.model.index(0, 2)  # temperature in the sample
    before = window.model.data(index)
    assert window.model.setData(index, "123.4", Qt.EditRole)
    assert window.model.data(index) == "123.4"
    assert window.header_undo_btn.isEnabled()
    window.undo()
    assert window.model.data(index) == before


def test_search_shows_counts(window) -> None:
    window._on_search_text("M-101")
    assert window.search_count.text() == "2 of 6 rows"
    window._on_search_text("")
    assert window.search_count.text() == ""


def test_analysis_run_and_proportion_blank_option(window) -> None:
    assert _select_list_item(window, window.analysis_list, "descriptive_stats")
    window._on_analysis_selected(window.analysis_list.currentItem())
    window._on_run_analysis()
    _wait_background(
        window.app_ref, lambda: "Summarised" in window.result_box.toPlainText()
    )
    assert "Summarised" in window.result_box.toPlainText()

    assert _select_list_item(window, window.analysis_list, "proportion_test")
    window._on_analysis_selected(window.analysis_list.currentItem())
    window._on_run_analysis()
    _wait_background(
        window.app_ref, lambda: "proportion" in window.result_box.toPlainText().lower()
    )
    assert "proportion" in window.result_box.toPlainText().lower()


def test_result_tabs_visibility(window) -> None:
    assert _select_list_item(window, window.analysis_list, "descriptive_stats")
    window._on_analysis_selected(window.analysis_list.currentItem())
    window._on_run_analysis()
    _wait_background(window.app_ref, lambda: window.result_tabs.isTabVisible(1))
    assert window.result_tabs.isTabVisible(1)  # Tables
    assert not window.result_tabs.isTabVisible(2)  # Charts: none emitted
    assert window.result_tabs.tabText(0) == "Result"


def test_analysis_runs_in_background(window) -> None:
    """Heavy work must not block the UI thread: the button disables while it runs."""

    assert _select_list_item(window, window.analysis_list, "descriptive_stats")
    window._on_analysis_selected(window.analysis_list.currentItem())
    window._on_run_analysis()
    assert window.run_analysis_btn.isEnabled() is False  # dispatched, not blocked
    _wait_background(window.app_ref, lambda: window.run_analysis_btn.isEnabled())
    assert window.run_analysis_btn.isEnabled() is True
    assert window.result_box.toPlainText()


def test_background_cancel_discards_result(window) -> None:
    """Cancelling discards the outcome, restores controls via on_cancelled."""
    import threading

    calls: list[tuple[str, Any]] = []
    release = threading.Event()

    def slow() -> str:
        assert release.wait(timeout=30)
        return "value"

    window.run_in_background(
        slow,
        on_success=lambda value: calls.append(("ok", value)),
        on_failure=lambda message: calls.append(("err", message)),
        on_cancelled=lambda: calls.append(("cancelled", None)),
    )
    assert window.cancel_work_btn.isEnabled()  # work is in flight
    window.cancel_background_work()
    release.set()
    _wait_background(window.app_ref, lambda: calls == [("cancelled", None)])
    assert calls == [("cancelled", None)]
    assert window.cancel_work_btn.isEnabled() is False  # nothing left running


def test_quick_profile_cancel_stops_between_analyses(window, monkeypatch) -> None:
    """The Cancel button stops a quick profile between analyses (partial report)."""
    import threading

    import data_studio.ui.app as app_module

    original = app_module.run_quick_profile
    gate = threading.Event()

    def slow_profile(df, should_cancel=None):
        assert gate.wait(timeout=30)
        return original(df, should_cancel=should_cancel)

    monkeypatch.setattr(app_module, "run_quick_profile", slow_profile)
    window._on_run_quick_profile()
    assert window.cancel_work_btn.isEnabled()
    window.cancel_background_work()
    gate.set()
    _wait_background(
        window.app_ref,
        lambda: "cancelled" in window.result_box.toPlainText(),
    )
    text = window.result_box.toPlainText()
    assert "cancelled" in text
    assert window.quick_profile_btn.isEnabled()
    assert window.cancel_work_btn.isEnabled() is False


def test_run_quick_profile_should_cancel_unit() -> None:
    from data_studio.ui.analyses import run_quick_profile

    frame = pd.DataFrame({"amount": [1.0, 2.0, 3.0], "label": ["a", "b", "c"]})
    outcomes = run_quick_profile(frame, should_cancel=lambda: True)
    statuses = {outcome["status"] for outcome in outcomes}
    assert "cancelled" in statuses
    # Nothing runnable actually ran.
    assert "ok" not in statuses


def test_large_frame_preview_cap_and_edit_mapping(window) -> None:
    """Huge frames display a capped preview; edits still map to true rows."""
    from data_studio.ui.app import PREVIEW_ROW_LIMIT

    total = PREVIEW_ROW_LIMIT + 1000
    frame = pd.DataFrame({"n": range(total), "label": ["x"] * total})
    window.load_frame(frame, name="big.csv")
    model = window.model
    assert model.rowCount() == PREVIEW_ROW_LIMIT
    assert model.is_truncated
    assert model.total_rows == total
    assert model.visible_rows == total
    assert "Preview" in window.table_stats.text()
    assert "analyses use the full table" in window.table_stats.text()

    index = model.index(5, 0)
    assert model.data(index) == "5"
    assert model.setData(index, "999")
    assert model.frame().iat[5, 0] == 999
    # The full frame is untouched in length for analyses/saving.
    assert len(window.current_frame()) == total

    # Filtering below the cap lifts truncation and shows every match.
    model.set_filter("999")
    assert not model.is_truncated
    assert model.rowCount() == model.visible_rows
    assert model.visible_rows < PREVIEW_ROW_LIMIT


def test_streamed_csv_open_preview_analysis_and_edit(window, tmp_path) -> None:
    """A CSV opens lazily: preview grid, full-table analyses, edits load all rows."""
    import csv

    from data_studio.ui.analyses import run_analysis
    from data_studio.ui.app import PREVIEW_ROW_LIMIT

    total = PREVIEW_ROW_LIMIT + 10_000
    source = tmp_path / "big.csv"
    with source.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["n", "label"])
        for i in range(total):
            writer.writerow([i, f"row-{i}"])

    window._load_path(source)
    assert window._streamed_table is not None
    assert window._streamed_rows == total
    assert window.model.rowCount() == PREVIEW_ROW_LIMIT
    assert "(streamed)" in window.table_stats.text()

    # Analyses run against the full lazy scan, not the preview.
    result = run_analysis(window.analysis_input(), "descriptive_stats")
    assert result.metrics["rows"] == total
    from data_studio.ui.analyses import run_quick_profile

    profile = run_quick_profile(window.analysis_input())
    assert any(item["status"] == "ok" for item in profile)

    # Editing a preview cell first loads every row, then applies the edit.
    index = window.model.index(0, 0)
    window.model.setData(index, "12345")
    assert window._streamed_table is None
    frame = window.current_frame()
    assert len(frame) == total
    assert frame.iat[0, 0] == 12345
    assert window._workbook[window._current_sheet].shape[0] == total

    window.undo()
    assert window.current_frame().iat[0, 0] == 0


def test_streamed_csv_save_writes_every_row(window, tmp_path, monkeypatch) -> None:
    """Saving while streamed exports the full scan, never just the preview."""
    import csv

    from PySide6.QtWidgets import QFileDialog

    from data_studio.ui.app import PREVIEW_ROW_LIMIT

    total = PREVIEW_ROW_LIMIT + 500
    source = tmp_path / "big.csv"
    with source.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["n"])
        for i in range(total):
            writer.writerow([i])
    window._load_path(source)
    assert window._streamed_table is not None

    destination = tmp_path / "saved.csv"
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(destination), ""))
    )
    window.save_file()
    with destination.open(encoding="utf-8") as handle:
        saved_rows = sum(1 for _ in handle) - 1  # minus the header
    assert saved_rows == total


def test_join_step_lists_other_open_tabs(window) -> None:
    first = pd.DataFrame({"id": [1, 2], "amount": [10.0, 20.0]})
    second = pd.DataFrame({"id": [1, 2], "label": ["a", "b"]})
    window.load_frame(
        first,
        name="first.csv",
        remember=False,
        workbook={"First": first, "Second": second},
        sheet="First",
    )
    assert _select_list_item(window, window.step_list, "join")
    window._on_step_selected(window.step_list.currentItem())
    combo = window._step_param_widgets["dataset"]
    assert combo.isEnabled()
    assert [combo.itemText(i) for i in range(combo.count())] == ["Second"]
    assert window._collect_step_params()["dataset"] == "Second"


def test_apply_step_joins_and_unions_other_tables() -> None:
    from data_studio.ui.process import apply_step

    left = pd.DataFrame({"id": [1, 2], "amount": [10.0, 20.0]})
    right = pd.DataFrame({"id": [1, 2], "label": ["a", "b"]})
    joined = apply_step(
        left,
        "join",
        {"dataset": "other", "how": "left", "left_on": "id", "right_on": "id"},
        {"other": right},
    )
    assert list(joined.columns) == ["id", "amount", "label"]
    assert joined["label"].tolist() == ["a", "b"]

    stacked = apply_step(
        left,
        "union",
        {"datasets": "other", "all": True},
        {"other": pd.DataFrame({"id": [3], "amount": [30.0]})},
    )
    assert len(stacked) == 3

    other = pd.DataFrame({"id": [2, 3], "amount": [20.0, 30.0]})
    common = apply_step(left, "intersect", {"dataset": "other"}, {"other": other})
    assert common["id"].tolist() == [2]
    remaining = apply_step(left, "except", {"dataset": "other"}, {"other": other})
    assert remaining["id"].tolist() == [1]


def test_apply_join_step_end_to_end(window, app: QApplication) -> None:
    first = pd.DataFrame({"id": [1, 2], "amount": [10.0, 20.0]})
    second = pd.DataFrame({"id": [1, 2], "label": ["a", "b"]})
    window.load_frame(
        first,
        name="first.csv",
        remember=False,
        workbook={"First": first, "Second": second},
        sheet="First",
    )
    assert _select_list_item(window, window.step_list, "join")
    window._on_step_selected(window.step_list.currentItem())
    window._step_param_widgets["left_on"].setText("id")
    window._step_param_widgets["right_on"].setText("id")

    window._on_apply_step()
    _wait_background(app, lambda: "label" in window.current_frame().columns)

    assert window.current_frame()["label"].tolist() == ["a", "b"]
    assert window.header_undo_btn.isEnabled()

    window.undo()
    assert "label" not in window.current_frame().columns


def test_dashboard_panel_renders_slicers_and_parameters(
    tmp_path, app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QFileDialog, QListWidget

    from data_studio.dashboard import (
        Dashboard,
        DashboardBookmark,
        DashboardParameter,
        DashboardSlicer,
        DashboardStore,
        DashboardTile,
    )
    from data_studio.io.sniff import CsvOptions
    from data_studio.project.store import Project
    from data_studio.semantic import SemanticModel, SemanticModelStore
    from data_studio.ui.dashboards import DashboardPanel

    project = Project.create(tmp_path / "DesktopDash", "Desktop dashboards")
    source = tmp_path / "sales.csv"
    source.write_text(
        "region,amount\nNorth,10\nSouth,20\nNorth,15\n", encoding="utf-8"
    )
    project.add_dataset(
        source, dataset_id="sales", csv_options=CsvOptions(header=True)
    )
    model = SemanticModel.derive(
        {"sales": project.dataset_schema("sales")}, name="Sales"
    )
    SemanticModelStore(project).save(model)
    DashboardStore(project).save(
        Dashboard(
            id="sales-dashboard",
            title="Sales dashboard",
            tiles=(
                DashboardTile(
                    "total", "Total revenue", kind="kpi", measures=("total_amount",)
                ),
                DashboardTile(
                    "detail",
                    "Region detail",
                    kind="table",
                    dimensions=("region",),
                    measures=("total_amount",),
                ),
            ),
            slicers=(DashboardSlicer("region", "region"),),
            bookmarks=(
                DashboardBookmark("south", "South only", {"region": ("South",)}),
            ),
            parameters=(
                DashboardParameter(
                    "min_amount",
                    "number",
                    title="Minimum amount",
                    default=5.0,
                    minimum=0.0,
                    maximum=100.0,
                ),
            ),
        ),
        model=model,
        overwrite=True,
    )
    folder = project.root
    project.close()

    panel = DashboardPanel()
    panel.open_folder(folder)

    assert panel.dashboard_combo.count() == 1
    assert panel.last_view is not None
    assert [tile.tile.id for tile in panel.last_view.tiles] == ["total", "detail"]
    assert all(tile.result is not None for tile in panel.last_view.tiles)

    slicer = panel.slicer_widgets["region"]
    assert isinstance(slicer, QListWidget)
    for index in range(slicer.count()):
        item = slicer.item(index)
        item.setSelected(item.text() == "North")

    kind, parameter = panel.parameter_widgets["min_amount"]
    assert kind == "number"
    parameter.setValue(42.0)

    panel.refresh()

    assert panel.last_view is not None
    assert [(item.field, tuple(item.value)) for item in panel.last_view.filters] == [
        ("region", ("North",))
    ]
    assert panel.last_view.parameters == {"min_amount": 42.0}

    # A bookmark restores a saved selection and re-renders.
    assert panel.bookmark_combo is not None
    assert panel.bookmark_button is not None
    panel.bookmark_combo.setCurrentIndex(panel.bookmark_combo.findData("south"))
    panel.bookmark_button.click()
    assert panel.last_view is not None
    assert [(item.field, tuple(item.value)) for item in panel.last_view.filters] == [
        ("region", ("South",))
    ]

    # The rendered view can be saved as a standalone HTML report.
    report = tmp_path / "dashboard.html"
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *args, **kwargs: (str(report), "HTML (*.html)")),
    )
    assert panel.report_button.isEnabled()
    panel._save_report()
    assert report.is_file()
    assert "Sales dashboard" in report.read_text(encoding="utf-8")


def test_trim_text_suggestion_prefers_text_columns(window) -> None:
    frame = pd.DataFrame(
        {
            "amount": [1.0, 2.0],
            "label": ["  a  ", " b "],
            "note": [" x", "y "],
        }
    )
    window.load_frame(frame, name="t.csv", remember=False, workbook={"t": frame}, sheet="t")
    assert _select_list_item(window, window.step_list, "trim_text")
    window._on_step_selected(window.step_list.currentItem())
    columns_widget = window._step_param_widgets["columns"]
    text = columns_widget.text()
    assert "label" in text and "note" in text
    assert "amount" not in text
