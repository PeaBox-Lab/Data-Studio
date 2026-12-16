"""Data Studio - a friendly desktop app for everyday data work.

Open a file, look at it, tidy it, chart it and save it. Everything else
lives behind the same five simple screens. Launch with:

    python -m data_studio.ui            (or: data-studio-ui, or run_data_studio.bat)
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, ClassVar

import pandas as pd
from PySide6.QtCore import (
    QAbstractItemModel,
    QAbstractTableModel,
    QByteArray,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QRunnable,
    QSettings,
    Qt,
    QThreadPool,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..engine.duckdb_engine import DuckDBEngine
from ..kernel.chart_render import render_chart
from ..reporting import write_html_report
from ..version import __version__ as APP_VERSION
from . import core
from .analyses import list_analyses, run_analysis, run_quick_profile
from .dashboards import DashboardPanel
from .params import inspect_columns, suggest_params
from .process import apply_step, list_steps, parse_aggregations, parse_mapping

STYLE = """
QMainWindow, QWidget { background: #f8fafc; color: #0f172a; font-size: 13px;
  font-family: "Segoe UI", "Inter", sans-serif; }
#sidebar { background: #ffffff; border-right: 1px solid #e2e8f0; }
#appName { font-size: 19px; font-weight: 700; color: #1d4ed8; padding: 8px 12px 2px 12px; }
#appTag { color: #475569; font-size: 11px; padding: 0 12px 12px 12px; }
#contextbar { background: #ffffff; border-bottom: 1px solid #e2e8f0; }
#contextTitle { font-size: 13px; font-weight: 600; }
#contextStats { color: #475569; font-size: 12px; }
QToolButton#nav { border: none; border-radius: 8px; padding: 11px 14px;
  font-size: 14px; text-align: left; color: #334155; }
QToolButton#nav:hover { background: #eff6ff; }
QToolButton#nav:checked { background: #dbeafe; color: #1d4ed8; font-weight: 600; }
QToolButton#nav:focus { outline: 2px solid #2563eb; outline-offset: -2px; }
#pageTitle { font-size: 24px; font-weight: 700; color: #0f172a; }
#pageHint { color: #475569; font-size: 13px; }
#card { background: #ffffff; border: 1px solid #e2e8f0; border-radius: 12px; }
#cardTitle { font-size: 16px; font-weight: 700; color: #0f172a; }
QPushButton { border: 1px solid #cbd5e1; background: #ffffff; color: #0f172a;
  border-radius: 8px; padding: 8px 16px; }
QPushButton:hover { background: #eff6ff; border-color: #93c5fd; }
QPushButton:focus { outline: 2px solid #2563eb; outline-offset: 1px; }
QPushButton:disabled { color: #94a3b8; background: #f1f5f9; }
QPushButton#primary { background: #2563eb; border-color: #2563eb; color: white; font-weight: 600; }
QPushButton#primary:hover { background: #1d4ed8; }
QPushButton#primary:disabled { background: #93c5fd; border-color: #93c5fd; color: white; }
QPushButton#big { padding: 14px 18px; font-size: 14px; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox { border: 1px solid #cbd5e1; border-radius: 8px;
  padding: 7px 10px; background: white; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
  border: 2px solid #2563eb; }
QListWidget { background: white; border: 1px solid #e2e8f0; border-radius: 10px; padding: 4px; }
QListWidget::item:selected { background: #dbeafe; color: #1e3a8a; }
QTableView { background: white; border: 1px solid #e2e8f0;
  border-radius: 10px; gridline-color: #eef2f7; }
QTabWidget::pane { border: 1px solid #e2e8f0; background: #f8fafc; border-radius: 10px; }
QTabBar::tab { background: #e2e8f0; border: 1px solid #cbd5e1; padding: 8px 18px;
  border-bottom: none; border-top-left-radius: 8px; border-top-right-radius: 8px; }
QTabBar::tab:selected { background: #ffffff; font-weight: 600; color: #1d4ed8; }
QSplitter::handle { background: #e2e8f0; width: 6px; }
QStatusBar { background: #ffffff; border-top: 1px solid #e2e8f0; color: #334155; }
"""


PREVIEW_ROW_LIMIT = 50_000
"""Rows the grid will display at once.

The full frame stays loaded (analyses, sorting, filtering and saving all see
every row); only the *view* is capped so multi-million-row files scroll
smoothly instead of building a giant index list. The Data page discloses the
preview whenever it applies.
"""


class DataFrameModel(QAbstractTableModel):
    """Editable table model - missing values are highlighted amber.

    Columns may carry a validation list (a small set of allowed values). Cells in
    those columns are edited through a dropdown that only offers valid entries, and
    any out-of-list value is rejected with a message in the status bar.
    """

    rejected = Signal(str)
    edited = Signal(int, int, object)  # df row, column index, previous value

    def __init__(self) -> None:
        super().__init__()
        self._df = pd.DataFrame()
        self._visible: list[int] = []
        self._displayed: list[int] = []
        self._numeric_columns: list[bool] = []
        self.validation_lists: dict[str, list[str]] = {}

    @property
    def total_rows(self) -> int:
        return len(self._df)

    @property
    def visible_rows(self) -> int:
        """Rows matching the current filter (before the preview cap)."""

        return len(self._visible)

    @property
    def is_truncated(self) -> bool:
        """Whether the preview cap hides some visible rows."""

        return len(self._visible) > PREVIEW_ROW_LIMIT

    def _sync_displayed(self) -> None:
        self._displayed = self._visible[:PREVIEW_ROW_LIMIT]

    def column_names(self) -> list[str]:
        return list(self._df.columns)

    def validation_for(self, column: str) -> list[str]:
        return self.validation_lists.get(column, [])

    def set_validation(self, column: str, values: list[str] | None) -> None:
        if values:
            self.validation_lists[column] = list(dict.fromkeys(str(v) for v in values))
        else:
            self.validation_lists.pop(column, None)

    def set_frame(self, df: pd.DataFrame) -> None:
        self.beginResetModel()
        self._df = df.reset_index(drop=True).copy()
        self._visible = list(range(len(self._df)))
        self._numeric_columns = [
            bool(pd.api.types.is_numeric_dtype(dtype)) for dtype in self._df.dtypes
        ]
        self._sync_displayed()
        self.endResetModel()

    def frame(self) -> pd.DataFrame:
        return self._df.copy()

    def peek_frame(self) -> pd.DataFrame:
        """Return the live frame without copying (callers must not mutate it)."""
        return self._df

    def set_filter(self, text: str) -> None:
        self.beginResetModel()
        needle = text.strip().lower()
        if not needle:
            self._visible = list(range(len(self._df)))
        elif len(self._df.columns) == 0:
            self._visible = []
        else:
            # Vectorised per-column contains: iterrows over 100k rows took
            # seconds per keystroke.
            mask = pd.Series(False, index=self._df.index)
            for column in self._df.columns:
                mask |= self._df[column].astype(str).str.contains(
                    needle, regex=False, case=False, na=False
                )
            self._visible = [i for i, keep in enumerate(mask.to_numpy()) if keep]
        self._sync_displayed()
        self.endResetModel()

    def rowCount(
        self, parent: QModelIndex | QPersistentModelIndex | None = None
    ) -> int:
        return len(self._displayed)

    def columnCount(
        self, parent: QModelIndex | QPersistentModelIndex | None = None
    ) -> int:
        return len(self._df.columns)

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if not index.isValid():
            return None
        row = self._displayed[index.row()]
        value = self._df.iat[row, index.column()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return "" if pd.isna(value) else str(value)
        if role == Qt.ItemDataRole.BackgroundRole and pd.isna(value):
            return QColor("#fff4d6")
        if role == Qt.ItemDataRole.ForegroundRole and pd.isna(value):
            return QColor("#a16207")
        if role == Qt.ItemDataRole.AccessibleTextRole and pd.isna(value):
            return "missing"
        column = index.column()
        is_num = column < len(self._numeric_columns) and self._numeric_columns[column]
        if role == Qt.ItemDataRole.TextAlignmentRole and is_num:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        return None

    def setData(
        self,
        index: QModelIndex | QPersistentModelIndex,
        value: Any,
        role: int = Qt.ItemDataRole.EditRole,
    ) -> bool:
        if role != Qt.ItemDataRole.EditRole or not index.isValid():
            return False
        row = self._displayed[index.row()]
        column = self._df.columns[index.column()]
        allowed = self.validation_lists.get(column)
        text = str(value).strip()
        if allowed is not None and text.lower() not in {item.lower() for item in allowed}:
            self.rejected.emit(
                f"'{text}' is not allowed in {column}; pick one of: {', '.join(allowed)}"
            )
            return False
        previous = self._df.iat[row, index.column()]
        if str(previous) == text:
            return True
        try:
            if pd.api.types.is_numeric_dtype(self._df[column]):
                value = float("nan") if str(value).strip() == "" else float(value)
            self._df.iat[row, index.column()] = value
            self.dataChanged.emit(index, index)
            self.edited.emit(row, index.column(), previous)
            return True
        except (ValueError, TypeError):
            self.rejected.emit(f"'{text}' is not a number for {column}; leave blank for missing.")
            return False

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        return super().flags(index) | Qt.ItemFlag.ItemIsEditable

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return str(self._df.columns[section])
        return str(section + 1)


def heading(title: str, hint: str) -> QVBoxLayout:
    layout = QVBoxLayout()
    title_label = QLabel(title)
    title_label.setObjectName("pageTitle")
    hint_label = QLabel(hint)
    hint_label.setObjectName("pageHint")
    hint_label.setWordWrap(True)
    layout.addWidget(title_label)
    layout.addWidget(hint_label)
    return layout


class ValidationDelegate(QStyledItemDelegate):
    """Dropdown editor for columns with a validation list."""

    def __init__(self, model: DataFrameModel, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._model = model

    def createEditor(
        self,
        parent: QWidget,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QWidget:
        column = self._model.column_names()[index.column()]
        values = self._model.validation_for(column)
        if values:
            editor = QComboBox(parent)
            editor.addItems(values)
            return editor
        return super().createEditor(parent, option, index)

    def setEditorData(
        self, editor: QWidget, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        column = self._model.column_names()[index.column()]
        values = self._model.validation_for(column)
        if values and isinstance(editor, QComboBox):
            text = str(index.data(Qt.ItemDataRole.EditRole) or "")
            position = editor.findText(text, Qt.MatchFlag.MatchFixedString)
            editor.setCurrentIndex(position if position >= 0 else 0)
            return
        super().setEditorData(editor, index)

    def setModelData(
        self,
        editor: QWidget,
        model: QAbstractItemModel,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        if isinstance(editor, QComboBox):
            model.setData(index, editor.currentText(), Qt.ItemDataRole.EditRole)
            return
        super().setModelData(editor, model, index)


class FunctionTask(QRunnable):
    """Run one callable on a worker thread and deliver its outcome on the UI thread.

    ``success`` is emitted with the return value, ``failure`` with the exception
    text, and ``finished`` always last, so the window can re-enable its controls.
    """

    class Signals(QObject):
        success = Signal(object)
        failure = Signal(str)
        finished = Signal()

    def __init__(self, function: Any, *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self._function = function
        self._args = args
        self._kwargs = kwargs
        self.signals = FunctionTask.Signals()
        self.setAutoDelete(True)

    def run(self) -> None:
        try:
            outcome = self._function(*self._args, **self._kwargs)
        except Exception as exc:  # report to the UI thread, never crash the pool
            self.signals.failure.emit(str(exc))
        else:
            self.signals.success.emit(outcome)
        finally:
            self.signals.finished.emit()


class MainWindow(QMainWindow):
    """The whole app: one window, five simple screens."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Data Studio")
        self.resize(1180, 760)
        self.setStyleSheet(STYLE)
        self.settings = QSettings("Data Studio", "Data Studio")
        self.undo_stack: list[tuple[pd.DataFrame, str]] = []
        self.current_file: Path | None = None
        self._last_analysis_result: Any = None
        self._last_analysis_results: list[Any] = []
        self._workbook: dict[str, pd.DataFrame] = {}
        self._current_sheet: str | None = None
        self._undo_by_sheet: dict[str, list[tuple[pd.DataFrame, str]]] = {}
        self._param_for_analysis: str | None = None
        self._chart_drawn = False
        self._quick_cancel_requested = False
        self._streamed_table: Any = None
        self._streamed_sheet: str | None = None
        self._streamed_rows = 0
        self._build()
        self.cancel_work_btn = QPushButton("Cancel")
        self.cancel_work_btn.setToolTip(
            "Cancel the running analysis, step or quick profile "
            "(its result is discarded when it finishes)"
        )
        self.cancel_work_btn.clicked.connect(self.cancel_background_work)
        self.cancel_work_btn.setEnabled(False)
        self.statusBar().addPermanentWidget(self.cancel_work_btn)
        self._install_shortcuts()
        self.load_frame(core.SAMPLE, name="Sample data", remember=False, announce=False)
        self.statusBar().showMessage("Ready - try the buttons on the left, starting with Start.")

    def _install_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+O"), self, self.open_file)
        QShortcut(QKeySequence("Ctrl+S"), self, lambda: self.save_file())
        QShortcut(QKeySequence("Ctrl+Z"), self, self.undo)
        find = QShortcut(QKeySequence("Ctrl+F"), self)
        find.activated.connect(self._focus_search)

    def _focus_search(self) -> None:
        self.show_page("table")
        search = getattr(self, "search_box", None)
        if search is not None:
            search.setFocus()

    def run_in_background(
        self,
        function: Any,
        *args: Any,
        on_success: Any,
        on_failure: Any,
        busy_message: str = "Working…",
        on_cancelled: Any = None,
        discard_on_cancel: bool = True,
        **kwargs: Any,
    ) -> FunctionTask:
        """Run ``function`` off the UI thread and dispatch its outcome back.

        The status bar shows ``busy_message`` until the task finishes; the
        outcome callbacks always run on the UI thread. When the user cancels
        (see :meth:`cancel_background_work`), a running callable cannot be
        interrupted safely, so by default its outcome is discarded and
        ``on_cancelled`` (if given) restores the controls instead. Operations
        that can stop between steps (quick profile) pass
        ``discard_on_cancel=False`` and their own ``should_cancel`` callable;
        their partial outcomes are then delivered normally.
        """

        task = FunctionTask(function, *args, **kwargs)
        token: dict[str, bool] = {"cancelled": False}
        # Keep a reference until the pool is done: a QRunnable queued for
        # execution must not be garbage-collected before it runs.
        running: list[tuple[FunctionTask, dict[str, bool]]] = getattr(
            self, "_background_tasks", []
        )
        self._background_tasks = running
        running.append((task, token))

        def deliver_success(outcome: Any) -> None:
            if discard_on_cancel and token["cancelled"]:
                return
            on_success(outcome)

        def deliver_failure(message: str) -> None:
            if discard_on_cancel and token["cancelled"]:
                return
            on_failure(message)

        def cleanup() -> None:
            entry = (task, token)
            if entry in running:
                running.remove(entry)
            self.unsetCursor()
            if token["cancelled"]:
                if discard_on_cancel and on_cancelled is not None:
                    on_cancelled()
                self.statusBar().showMessage("Cancelled.", 6000)
            else:
                self.statusBar().showMessage("Done.", 4000)
            self._refresh_cancel_button()

        task.signals.success.connect(deliver_success)
        task.signals.failure.connect(deliver_failure)
        task.signals.finished.connect(cleanup)
        self.statusBar().showMessage(busy_message)
        self.setCursor(Qt.CursorShape.BusyCursor)
        self._refresh_cancel_button()
        QThreadPool.globalInstance().start(task)
        return task

    def _refresh_cancel_button(self) -> None:
        button = getattr(self, "cancel_work_btn", None)
        if button is not None:
            button.setEnabled(bool(getattr(self, "_background_tasks", [])))

    def cancel_background_work(self) -> None:
        """Cancel in-flight background work at the next safe point.

        Single analyses/steps run to completion but their results are
        discarded; a quick profile also stops between analyses (via the
        ``_quick_cancel_requested`` flag its ``should_cancel`` polls).
        """

        self._quick_cancel_requested = True
        pending: list[tuple[FunctionTask, dict[str, bool]]] = getattr(
            self, "_background_tasks", []
        )
        for _task, token in pending:
            token["cancelled"] = True
        if pending:
            self.statusBar().showMessage(
                "Cancelling… running work will be discarded when it finishes.",
                6000,
            )
        self._refresh_cancel_button()

    # ------------------------------------------------------------- layout

    def _build(self) -> None:
        root = QWidget()
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Persistent context header: what am I looking at, and safety actions.
        header = QFrame()
        header.setObjectName("contextbar")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(16, 8, 16, 8)
        self.context_label = QLabel("Sample data")
        self.context_label.setObjectName("contextTitle")
        self.context_stats = QLabel("")
        self.context_stats.setObjectName("contextStats")
        header_layout.addWidget(self.context_label)
        header_layout.addWidget(self.context_stats)
        header_layout.addStretch(1)
        self.header_undo_btn = QPushButton("Undo")
        self.header_undo_btn.setToolTip("Undo the last change (Ctrl+Z)")
        self.header_undo_btn.clicked.connect(self.undo)
        self.header_undo_btn.setEnabled(False)
        header_save_btn = QPushButton("Save a copy…")
        header_save_btn.setToolTip("Save the current table (Ctrl+S)")
        header_save_btn.clicked.connect(lambda: self.save_file())
        header_layout.addWidget(self.header_undo_btn)
        header_layout.addWidget(header_save_btn)
        outer.addWidget(header)

        shell = QHBoxLayout()
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        outer.addLayout(shell, 1)

        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(200)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(10, 14, 10, 14)
        name = QLabel("Data Studio")
        name.setObjectName("appName")
        tag = QLabel(f"Everyday data work\nVersion {APP_VERSION}")
        tag.setObjectName("appTag")
        tag.setWordWrap(True)
        side.addWidget(name)
        side.addWidget(tag)

        self.nav_buttons: dict[str, QToolButton] = {}
        for key, label, tip in [
            ("home", "Start", "Open a file, or pick up where you left off"),
            ("table", "Data", "See and search your data, fix cells by hand"),
            ("prepare", "Prepare", "Quick clean fixes plus all processing steps"),
            ("insights", "Insights", "Analyses, quick profile, and charts"),
            ("export", "Share", "Save a copy, reports, and summaries"),
        ]:
            button = QToolButton()
            button.setObjectName("nav")
            button.setText(label)
            button.setAccessibleName(label)
            button.setCheckable(True)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.clicked.connect(lambda _=False, k=key: self.show_page(k))
            button.setToolTip(tip)
            side.addWidget(button)
            self.nav_buttons[key] = button
        side.addStretch(1)
        help_button = QPushButton("Help & shortcuts")
        help_button.setToolTip(
            "Open the quick guide: what to do first, and answers to common questions"
        )
        help_button.clicked.connect(self.show_help)
        side.addWidget(help_button)
        shell.addWidget(sidebar)

        self.pages = QStackedWidget()
        self.pages.addWidget(self._home_page())
        self.pages.addWidget(self._table_page())
        self.pages.addWidget(self._prepare_page())
        self.pages.addWidget(self._insights_page())
        self.pages.addWidget(self._export_page())
        shell.addWidget(self.pages, 1)
        self.setCentralWidget(root)
        self.show_page("home")

    def _prepare_page(self) -> QWidget:
        """Clean presets and full processing steps, one destination."""
        tabs = QTabWidget()
        tabs.setAccessibleName("Prepare")
        tabs.addTab(self._clean_page(), "Quick clean")
        tabs.addTab(self._process_page(), "All steps")
        self.prepare_tabs = tabs
        return tabs

    def _insights_page(self) -> QWidget:
        """Analyses, the chart builder and project dashboards, one destination."""
        tabs = QTabWidget()
        tabs.setAccessibleName("Insights")
        tabs.addTab(self._analyze_page(), "Analyses")
        tabs.addTab(self._charts_page(), "Charts")
        tabs.addTab(self._dashboards_page(), "Dashboards")
        self.insights_tabs = tabs
        return tabs

    def _dashboards_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.addLayout(
            heading(
                "Dashboards",
                "View a project's dashboards here: pick the project folder, "
                "choose a dashboard, change its filters and refresh.",
            )
        )
        self.dashboard_panel = DashboardPanel(
            page, run_in_background=self.run_in_background
        )
        layout.addWidget(self.dashboard_panel, 1)
        return page

    def show_page(self, key: str) -> None:
        aliases = {
            "start": "home",
            "data": "table",
            "share": "export",
        }
        key = aliases.get(key, key)
        if key == "clean":
            key = "prepare"
            if hasattr(self, "prepare_tabs"):
                self.prepare_tabs.setCurrentIndex(0)
        elif key == "process":
            key = "prepare"
            if hasattr(self, "prepare_tabs"):
                self.prepare_tabs.setCurrentIndex(1)
        elif key == "analyze":
            key = "insights"
            if hasattr(self, "insights_tabs"):
                self.insights_tabs.setCurrentIndex(0)
        elif key == "charts":
            key = "insights"
            if hasattr(self, "insights_tabs"):
                self.insights_tabs.setCurrentIndex(1)
        elif key == "dashboards":
            key = "insights"
            if hasattr(self, "insights_tabs"):
                self.insights_tabs.setCurrentIndex(2)
        order = ["home", "table", "prepare", "insights", "export"]
        self.pages.setCurrentIndex(order.index(key))
        for name, button in self.nav_buttons.items():
            button.setChecked(name == key)
        hints = {
            "home": "Open a file to begin - Excel workbooks keep every tab.",
            "table": "Click any cell to fix it by hand (Ctrl+Z undoes it). Ctrl+F searches.",
            "prepare": "Quick clean for common fixes; All steps for full processing.",

            "insights": "Pick an analysis or run the quick profile, then chart the result.",
            "export": "Choose where to save, or copy the summary to paste anywhere.",
        }
        self.statusBar().showMessage(hints[key])
        if key == "export" and hasattr(self, "summary_box"):
            self.refresh_summary()

    def _refresh_header(self, summary: dict[str, Any] | None = None) -> None:
        if not hasattr(self, "context_label"):
            return
        if self.current_file is not None:
            title = self.current_file.name
        elif self._workbook:
            title = "Sample data"
        else:
            title = "No data"
        if self._current_sheet:
            sheets = list(self._workbook)
            if len(sheets) > 1:
                position = sheets.index(self._current_sheet) + 1
                title += f"  ·  Tab “{self._current_sheet}” ({position}/{len(sheets)})"
            elif self.current_file is not None:
                title += f"  ·  {self._current_sheet}"
        self.context_label.setText(title)
        try:
            if summary is None:
                summary = core.quality_summary(self.model.peek_frame())
            self.context_stats.setText(
                f"{summary['rows']:,} rows · {summary['columns']} columns · "
                f"{summary['missing']} missing · {summary['duplicates']} duplicates"
            )
            self.context_stats.setToolTip("")
        except Exception as exc:  # header is cosmetic; keep the reason discoverable
            self.context_stats.setText("")
            self.context_stats.setToolTip(f"Could not summarise the table: {exc}")
        self.header_undo_btn.setEnabled(bool(self.undo_stack))
        depth = len(self.undo_stack)
        self.header_undo_btn.setText(f"Undo ({depth})" if depth else "Undo")

    # ------------------------------------------------------------- state

    def load_frame(
        self,
        df: pd.DataFrame,
        name: str,
        remember: bool = True,
        announce: bool = True,
        *,
        workbook: dict[str, pd.DataFrame] | None = None,
        sheet: str | None = None,
    ) -> None:
        self._streamed_table = None
        self._streamed_sheet = None
        self._streamed_rows = 0
        self._workbook = dict(workbook) if workbook else {name: df}
        self._current_sheet = sheet or next(iter(self._workbook), name)
        self._workbook[self._current_sheet] = df
        self._sync_sheet_combo()
        self.model.set_frame(df)
        self._apply_validation_delegates()
        self._undo_by_sheet = {self._current_sheet: []}
        self.undo_stack = self._undo_by_sheet[self._current_sheet]
        self._chart_drawn = False
        self.history.clear()
        self._last_analysis_result = None
        self._last_analysis_results = []
        self.current_file = Path(name) if remember and Path(name).suffix else None
        self._refresh_counts()
        self._refresh_columns()
        self._refresh_history()
        if announce:
            tab_note = (
                f" ({len(self._workbook)} tabs - use the Tab picker)"
                if len(self._workbook) > 1
                else ""
            )
            self.statusBar().showMessage(
                f"Opened {name} - {len(df):,} rows, {len(df.columns)} columns{tab_note}.",
                6000,
            )

    def _sync_sheet_combo(self) -> None:
        if not hasattr(self, "sheet_combo"):
            return
        self.sheet_combo.blockSignals(True)
        try:
            self.sheet_combo.clear()
            self.sheet_combo.addItems(list(self._workbook.keys()))
            if self._current_sheet in self._workbook:
                self.sheet_combo.setCurrentText(self._current_sheet)
            self.sheet_combo.setEnabled(len(self._workbook) > 1)
            visible = len(self._workbook) > 1
            self.sheet_combo.setVisible(visible)
            if hasattr(self, "sheet_label"):
                self.sheet_label.setVisible(visible)
        finally:
            self.sheet_combo.blockSignals(False)

    def _stash_current_sheet(self) -> None:
        if self._current_sheet is not None and hasattr(self, "model"):
            self._workbook[self._current_sheet] = self.model.frame()

    def _on_sheet_changed(self, sheet: str) -> None:
        if not sheet or sheet == self._current_sheet or sheet not in self._workbook:
            return
        if self._streamed_table is not None:
            # Never leave a preview behind as if it were the whole tab.
            self.materialize_streamed()
        self._stash_current_sheet()
        if self._current_sheet is not None:
            self._undo_by_sheet[self._current_sheet] = self.undo_stack
        self._current_sheet = sheet
        frame = self._workbook[sheet]
        # Per-tab undo: switching tabs never discards recovery for a tab.
        self.undo_stack = self._undo_by_sheet.setdefault(sheet, [])
        self._chart_drawn = False
        if hasattr(self, "history"):
            self.history.addItem(f"Switched to tab {sheet!r}")
        self._last_analysis_result = None
        self._last_analysis_results = []
        if hasattr(self, "save_report_btn"):
            self.save_report_btn.setEnabled(False)
        self.model.set_frame(frame)
        self._apply_validation_delegates()
        self._refresh_counts()
        self._refresh_columns()
        # Parameter forms were built for the previous tab's columns.
        item = self.analysis_list.currentItem() if hasattr(self, "analysis_list") else None
        if item is not None:
            self._build_parameter_widgets(str(item.data(Qt.ItemDataRole.UserRole) or ""))
        step_item = self.step_list.currentItem() if hasattr(self, "step_list") else None
        if step_item is not None:
            self._on_step_selected(step_item)
        self.statusBar().showMessage(
            f"Tab {sheet!r}: {len(frame):,} rows, {len(frame.columns)} columns. "
            "Edits are kept per tab; saving as Excel writes all tabs.",
            6000,
        )

    def current_frame(self) -> pd.DataFrame:
        return self.model.frame()

    def apply_change(self, df: pd.DataFrame, description: str) -> None:
        self.undo_stack.append((self.current_frame(), description))
        self.model.set_frame(df)
        if self._current_sheet is not None:
            self._workbook[self._current_sheet] = df
        self._apply_validation_delegates()
        self.history.addItem(f"- {description}")
        self._refresh_counts()
        self._refresh_columns()
        self.statusBar().showMessage(f"Done: {description}. (Ctrl+Z to undo)", 6000)

    def _on_cell_edited(self, row: int, column_index: int, previous: object) -> None:
        """Record a grid edit so Ctrl+Z can undo it (previously bypassed undo)."""
        if self._streamed_table is not None:
            # The grid only holds a preview: load every row first, then carry
            # the edit over so saving can never silently drop the rest.
            try:
                new_value = self.model.peek_frame().iat[row, column_index]
            except (IndexError, ValueError):
                return
            self.materialize_streamed()
            self.model.peek_frame().iat[row, column_index] = new_value
        frame_before = self.model.frame()
        try:
            frame_before.iat[row, column_index] = previous
            column = str(frame_before.columns[column_index])
        except (IndexError, ValueError, TypeError):
            return
        description = f"Edited {column} (row {row + 1})"
        self.undo_stack.append((frame_before, description))
        if self._current_sheet is not None:
            self._workbook[self._current_sheet] = self.model.frame()
        self.history.addItem(f"- {description}")
        self._refresh_counts()
        self._refresh_columns()

    def undo(self) -> None:
        if not self.undo_stack:
            self.statusBar().showMessage("Nothing to undo yet.", 4000)
            return
        frame, description = self.undo_stack.pop()
        self.model.set_frame(frame)
        if self._current_sheet is not None:
            self._workbook[self._current_sheet] = frame
        self._apply_validation_delegates()
        self.history.addItem(f"- Undid: {description}")
        self._refresh_counts()
        self._refresh_columns()
        self.statusBar().showMessage(f"Undid: {description}", 5000)

    def _refresh_counts(self) -> None:
        df = self.model.peek_frame()
        summary = core.quality_summary(df)
        stats_text = (
            f"{summary['rows']:,} rows  ·  {summary['columns']} columns  ·  "
            f"{summary['missing']} missing  ·  {summary['duplicates']} duplicates"
        )
        if self._streamed_table is not None:
            stats_text = (
                f"{self._streamed_rows:,} rows (streamed)  ·  "
                f"{summary['columns']} columns  ·  grid previews the first "
                f"{min(summary['rows'], PREVIEW_ROW_LIMIT):,} rows  ·  "
                "analyses use every row"
            )
        elif self.model.is_truncated:
            stats_text += (
                f"  ·  Preview: showing first {PREVIEW_ROW_LIMIT:,} of "
                f"{self.model.visible_rows:,} visible rows "
                f"({self.model.total_rows:,} total; analyses use the full table)"
            )
        self.table_stats.setText(stats_text)
        self.export_stats.setText(
            f"{summary['rows']:,} rows · {summary['columns']} columns · "
            f"{summary['completeness']}% complete"
        )
        self._refresh_header(summary)

    def _refresh_columns(self) -> None:
        df = self.model.peek_frame()
        numeric = list(df.columns)
        for combo in (self.x_combo, self.y_combo):
            current = combo.currentText()
            combo.clear()
            combo.addItems([str(c) for c in numeric])
            if current in [str(c) for c in numeric]:
                combo.setCurrentText(current)

    def _refresh_history(self) -> None:
        self.history.clear()
        self.history.addItem("Nothing changed yet")

    def _recent_files(self) -> list[str]:
        """Recently opened paths from settings, always as a list of strings."""
        stored = self.settings.value("recentFiles", [])
        if isinstance(stored, str):
            return [stored]
        if isinstance(stored, (list, tuple)):
            return [str(path) for path in stored]
        return []

    def _remember_recent(self, path: str) -> None:
        recents = [r for r in self._recent_files() if r != path][:9]
        recents.insert(0, path)
        self.settings.setValue("recentFiles", recents)
        self._fill_recents()

    # ------------------------------------------------------------- pages

    def _home_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(14)
        column = heading("Welcome to Data Studio",
                            "Three steps: open your data, tidy it, and save or chart it. "
                            "You are looking at sample data - click anything, nothing can break.")
        layout.addLayout(column)

        row = QHBoxLayout()
        for title, desc, action, tip, button_text in [
            ("Open my file", "CSV, Excel, JSON or Parquet from this computer", self.open_file,
             "Pick a file - it opens instantly in the Data screen", "Open file…"),
            ("Keep the sample", "Play with built-in machine sensor data", self.open_sample,
             "Reload the sample dataset", "Use sample data"),
            ("Tidy everything", "Fill gaps, drop duplicates, trim spaces - one click",
             self.clean_everything,
             "Runs all gentle fixes safely; nothing is deleted without undo", "Tidy now"),
        ]:
            card = QFrame()
            card.setObjectName("card")
            card.setMinimumSize(220, 130)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(16, 14, 16, 14)
            card_title = QLabel(title)
            card_title.setObjectName("cardTitle")
            card_desc = QLabel(desc)
            card_desc.setWordWrap(True)
            button = QPushButton(button_text)
            button.setObjectName("primary")
            button.setToolTip(tip)
            button.clicked.connect(action)
            card_layout.addWidget(card_title)
            card_layout.addWidget(card_desc)
            card_layout.addStretch(1)
            card_layout.addWidget(button)
            row.addWidget(card, 1)
        layout.addLayout(row)

        recent_label = QLabel("Recent files")
        recent_label.setObjectName("cardTitle")
        layout.addWidget(recent_label)
        self.recent_list = QListWidget()
        self.recent_list.setMaximumHeight(170)
        self.recent_list.setAccessibleName("Recent files")
        self.recent_list.itemDoubleClicked.connect(self._open_recent)
        self.recent_list.setToolTip("Double-click a file to reopen it, or use the buttons below")
        layout.addWidget(self.recent_list)
        recent_row = QHBoxLayout()
        open_recent_btn = QPushButton("Open selected")
        open_recent_btn.setToolTip("Open the selected recent file")
        open_recent_btn.clicked.connect(self._open_selected_recent)
        remove_recent_btn = QPushButton("Remove from list")
        remove_recent_btn.setToolTip("Remove the selected file from recent files")
        remove_recent_btn.clicked.connect(self._remove_selected_recent)
        recent_row.addWidget(open_recent_btn)
        recent_row.addWidget(remove_recent_btn)
        recent_row.addStretch(1)
        layout.addLayout(recent_row)
        self.open_project_btn = QPushButton("Open dataset from a project…")
        self.open_project_btn.setToolTip(
            "Load a dataset from a Data Studio project folder (created by the "
            "web workspace or CLI). Pipelines stay in the project; dashboards "
            "are on Insights → Dashboards."
        )
        self.open_project_btn.clicked.connect(self._open_from_project)
        layout.addWidget(self.open_project_btn)
        self._fill_recents()
        layout.addStretch(1)
        return page

    def _open_selected_recent(self) -> None:
        item = self.recent_list.currentItem()
        if item is not None:
            self._open_recent(item)

    def _remove_selected_recent(self) -> None:
        item = self.recent_list.currentItem()
        if item is None:
            return
        path = item.text()
        self.settings.setValue(
            "recentFiles", [r for r in self._recent_files() if r != path]
        )
        self._fill_recents()

    def _fill_recents(self) -> None:
        if not hasattr(self, "recent_list"):
            return
        self.recent_list.clear()
        recents = self._recent_files()
        if not recents:
            item = QListWidgetItem("No files opened yet - use 'Open my file' above.")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.recent_list.addItem(item)
            return
        for path in recents:
            self.recent_list.addItem(QListWidgetItem(path))

    def _open_recent(self, item: QListWidgetItem) -> None:
        path = Path(item.text())
        if path.exists():
            self._load_path(path)
        else:
            self.settings.setValue(
                "recentFiles", [r for r in self._recent_files() if r != str(path)]
            )
            self._fill_recents()
            QMessageBox.warning(
                self, "File not found",
                f"Could not find:\n{path}\n\nIt may have moved or been renamed. "
                "Removed it from Recent files.",
            )

    def _open_from_project(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Choose a Data Studio project folder"
        )
        if not folder:
            return
        try:
            datasets = core.list_project_datasets(folder)
        except Exception as exc:
            QMessageBox.critical(
                self, "Could not open that project",
                f"{exc}\n\nA project is a folder created by the web workspace "
                "or by: data-studio init <folder>",
            )
            return
        if not datasets:
            QMessageBox.information(
                self,
                "No datasets",
                "That project has no datasets yet. Import one in the web "
                "workspace or CLI first.",
            )
            return
        labels = [
            f"{item['id']} ({item['rows']} rows, {item['columns']} columns)"
            for item in datasets
        ]
        choice, ok = QInputDialog.getItem(
            self, "Dataset in project", "Open dataset:", labels, 0, False
        )
        if not ok or not choice:
            return
        dataset_id = str(datasets[labels.index(choice)]["id"])
        try:
            frame = core.load_project_dataset(folder, dataset_id)
        except Exception as exc:
            QMessageBox.critical(self, "Could not load the dataset", str(exc))
            return
        self.load_frame(
            frame,
            name=f"{folder}/{dataset_id}",
            remember=False,
            workbook={dataset_id: frame},
            sheet=dataset_id,
        )
        self.show_page("table")

    def _save_to_project(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Save into a Data Studio project folder"
        )
        if not folder:
            return
        default_id = self._current_sheet or "desktop_table"
        dataset_id, ok = QInputDialog.getText(
            self, "Dataset id", "Dataset id in the project:", text=default_id
        )
        if not ok or not dataset_id.strip():
            return
        try:
            final_id = core.save_frame_to_project(
                folder, self.current_frame(), dataset_id.strip()
            )
        except Exception as exc:
            QMessageBox.critical(
                self, "Could not save into the project",
                f"{exc}\n\nA project is a folder created by the web workspace "
                "or by: data-studio init <folder>",
            )
            return
        self.statusBar().showMessage(
            f"Saved into project as dataset '{final_id}'.", 8000
        )

    def _table_page(self) -> QWidget:
        from PySide6.QtWidgets import QTableView
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        column = heading(
            "Data",
            "Your data, front and centre. Click any cell to fix it (Ctrl+Z undoes);"
            " amber cells are missing values.",
        )
        layout.addLayout(column)

        toolbar = QHBoxLayout()
        open_button = QPushButton("Open file…")
        open_button.setToolTip("Open a CSV, Excel, JSON or Parquet file")
        open_button.clicked.connect(self.open_file)
        sample_button = QPushButton("Load sample")
        sample_button.setToolTip("Replace current data with the built-in sample")
        sample_button.clicked.connect(self.open_sample)
        save_button = QPushButton("Save a copy…")
        save_button.setToolTip("Save the current table as CSV, Excel or Parquet")
        save_button.clicked.connect(self.save_file)
        lists_button = QPushButton("Allowed values…")
        lists_button.setToolTip(
            "Restrict a column to a set of allowed values "
            "(e.g. region = North, South, East)"
        )
        lists_button.clicked.connect(self._validation_lists_dialog)
        self.sheet_label = QLabel("Tab:")
        sheet_label = self.sheet_label
        sheet_label.setToolTip("Excel tab to show. Edits are kept separately per tab.")
        self.sheet_combo = QComboBox()
        self.sheet_combo.setToolTip(
            "All tabs in the opened Excel file. Pick one to work on it; "
            "saving as Excel writes every tab back."
        )
        self.sheet_combo.currentTextChanged.connect(self._on_sheet_changed)
        self.search_box = QLineEdit()
        self.search_box.setMinimumWidth(230)
        self.search_box.setPlaceholderText("Search all columns… (Ctrl+F)")
        self.search_box.setAccessibleName("Search rows")
        self.search_box.setToolTip("Type to filter rows; clear to see everything again")
        self.search_box.textChanged.connect(self._on_search_text)
        clear_search_btn = QPushButton("Clear")
        clear_search_btn.setToolTip("Clear the search and show all rows")
        clear_search_btn.clicked.connect(lambda: self.search_box.clear())
        self.search_count = QLabel("")
        self.search_count.setObjectName("pageHint")
        for widget in (open_button, sample_button, save_button, lists_button):
            toolbar.addWidget(widget)
        toolbar.addWidget(sheet_label)
        toolbar.addWidget(self.sheet_combo)
        toolbar.addStretch(1)
        toolbar.addWidget(self.search_count)
        toolbar.addWidget(self.search_box)
        toolbar.addWidget(clear_search_btn)
        layout.addLayout(toolbar)

        self.model = DataFrameModel()
        self.model.rejected.connect(self._validation_rejected)
        self.model.edited.connect(self._on_cell_edited)
        self.view = QTableView()
        self.view.setModel(self.model)
        self.view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.view.setAlternatingRowColors(True)
        self.view.setToolTip(
            "Edit cells directly - headers stay pinned while you scroll.\n"
            "Changes stay in this window only until you save a copy"
        )
        self.validation_delegate = ValidationDelegate(self.model, self.view)
        layout.addWidget(self.view, 1)

        self.table_stats = QLabel()
        self.table_stats.setObjectName("pageHint")
        layout.addWidget(self.table_stats)
        return page

    def _on_search_text(self, text: str) -> None:
        self.model.set_filter(text)
        self._refresh_counts()
        total = self.model.total_rows
        shown = self.model.visible_rows
        if text.strip():
            label = f"{shown:,} of {total:,} rows"
            if self.model.is_truncated:
                label += f" (previewing first {PREVIEW_ROW_LIMIT:,})"
            self.search_count.setText(label)
        else:
            self.search_count.setText("")

    def _validation_rejected(self, message: str) -> None:
        self.statusBar().showMessage(message, 8000)

    def _apply_validation_delegates(self) -> None:
        names = self.model.column_names()
        for index, column in enumerate(names):
            if self.model.validation_for(column):
                self.view.setItemDelegateForColumn(index, self.validation_delegate)
            else:
                self.view.setItemDelegateForColumn(index, self.view.itemDelegate())

    def _validation_lists_dialog(self) -> None:
        names = self.model.column_names()
        if not names:
            QMessageBox.information(self, "Lists", "Open a file first.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Validation lists")
        dialog.setMinimumWidth(380)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(
            "Pick a column and the values it may contain. Cells in that column\n"
            "then edit through a dropdown, and anything else is rejected."
        ))
        column_combo = QComboBox()
        column_combo.addItems(names)
        layout.addWidget(column_combo)

        values_input = QLineEdit()
        values_input.setPlaceholderText("North, South, East, West")
        layout.addWidget(values_input)

        hint = QLabel("Comma-separated values. Leave empty to clear the list for the column.")
        hint.setObjectName("pageHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        def load_current(*_args: object) -> None:
            current = self.model.validation_for(column_combo.currentText())
            values_input.setText(", ".join(current))

        column_combo.currentTextChanged.connect(load_current)
        load_current()

        buttons = QHBoxLayout()
        clear_button = QPushButton("Clear")

        def clear_values() -> None:
            values_input.setText("")
            accept()

        clear_button.clicked.connect(clear_values)
        apply_button = QPushButton("OK")
        apply_button.setObjectName("primary")
        apply_button.clicked.connect(lambda: accept())
        cancel_button = QPushButton("Cancel")
        cancel_button.clicked.connect(dialog.reject)
        buttons.addWidget(clear_button)
        buttons.addStretch(1)
        buttons.addWidget(cancel_button)
        buttons.addWidget(apply_button)
        layout.addLayout(buttons)

        def accept() -> None:
            column = column_combo.currentText()
            raw = values_input.text().strip()
            values = [part.strip() for part in raw.split(",") if part.strip()]
            self.model.set_validation(column, values or None)
            self._apply_validation_delegates()
            if values:
                self.statusBar().showMessage(
                    f"{column} now only accepts: {', '.join(values)}", 6000
                )
            else:
                self.statusBar().showMessage(f"Validation list cleared for {column}.", 6000)
            dialog.accept()

        dialog.exec()

    def _clean_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        column = heading(
            "Quick clean",
            "One button per common problem. Every change can be undone, so experiment freely.",
        )
        layout.addLayout(column)

        tidy = QPushButton("Tidy everything for me")
        tidy.setObjectName("primary")
        tidy.setStyleSheet("padding: 14px 18px; font-size: 14px;")
        tidy.setToolTip(
            "Trims spaces, converts number-like text, removes duplicates and fills gaps "
            "- in that order"
        )
        tidy.clicked.connect(self.clean_everything)
        layout.addWidget(tidy)

        grid = QHBoxLayout()
        for label, tip, handler in [
            ("Fill in missing values",
             "Numbers get the median, text gets the most common value", self._fill_missing),
            ("Remove duplicate rows",
             "Keeps the first copy of each repeated row", self._drop_duplicates),
            ("Trim extra spaces",
             "Removes accidental spaces at the start and end of text", self._trim_text),
            ("Convert text to numbers",
             "Turns columns like '1,200' or '82.4' into real numbers", self._to_numbers),
        ]:
            button = QPushButton(label)
            button.setToolTip(tip)
            button.clicked.connect(handler)
            grid.addWidget(button)
        layout.addLayout(grid)

        row = QHBoxLayout()
        undo_button = QPushButton("Undo last change")
        undo_button.setToolTip("Go back one step (same as Ctrl+Z)")
        undo_button.clicked.connect(self.undo)
        row.addWidget(undo_button)
        row.addStretch(1)
        layout.addLayout(row)

        history_label = QLabel("What changed")
        history_label.setObjectName("cardTitle")
        layout.addWidget(history_label)
        self.history = QListWidget()
        self.history.setToolTip("A running list of everything you changed in this session")
        layout.addWidget(self.history, 1)
        return page

    def _process_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 18, 20, 18)
        column = heading(
            "All steps",
            "Pick a step on the left, set its options, press Apply. Every step can be undone.",
        )
        layout.addLayout(column)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self.step_search = QLineEdit()
        self.step_search.setPlaceholderText("Search steps…")
        self.step_search.setAccessibleName("Search steps")
        self.step_search.textChanged.connect(self._filter_step_list)
        left_layout.addWidget(self.step_search)
        list_label = QLabel("Available steps")
        list_label.setObjectName("cardTitle")
        left_layout.addWidget(list_label)
        self.step_list = QListWidget()
        self.step_list.setAccessibleName("Processing steps")
        self.step_list.setToolTip("Select a step, fill the options, press Apply")
        self.step_list.itemClicked.connect(self._on_step_selected)
        self.step_list.currentItemChanged.connect(
            lambda cur, _prev: self._on_step_selected(cur) if cur is not None else None
        )
        self._populate_step_list()
        left_layout.addWidget(self.step_list, 1)
        join_note = QLabel(
            "Join / Union / Intersect / Except use another open tab as the "
            "second table: open that file first, then pick it in the options."
        )
        join_note.setObjectName("pageHint")
        join_note.setWordWrap(True)
        left_layout.addWidget(join_note)
        left.setMinimumWidth(240)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        self._step_desc = QLabel("Choose a step on the left to see what it does.")
        self._step_desc.setObjectName("pageHint")
        self._step_desc.setWordWrap(True)
        right_layout.addWidget(self._step_desc)

        self.step_param_widget = QWidget()
        self.step_param_widget.setLayout(QVBoxLayout())
        param_scroll = QScrollArea()
        param_scroll.setWidgetResizable(True)
        param_scroll.setFrameShape(QFrame.Shape.NoFrame)
        param_scroll.setWidget(self.step_param_widget)
        right_layout.addWidget(param_scroll, 1)

        btn_layout = QHBoxLayout()
        self.apply_step_btn = QPushButton("Apply step")
        self.apply_step_btn.setObjectName("primary")
        self.apply_step_btn.setEnabled(False)
        self.apply_step_btn.setToolTip("Pick a step on the left first")
        self.apply_step_btn.clicked.connect(self._on_apply_step)
        btn_layout.addWidget(self.apply_step_btn)
        btn_layout.addStretch(1)
        undo_button = QPushButton("Undo (Ctrl+Z)")
        undo_button.setToolTip("Go back one processing step")
        undo_button.clicked.connect(self.undo)
        btn_layout.addWidget(undo_button)
        right_layout.addLayout(btn_layout)
        splitter.addWidget(right)
        splitter.setSizes([300, 700])
        layout.addWidget(splitter, 1)
        return page

    _STEP_CATEGORY_LABELS: ClassVar[dict[str, str]] = {
        "clean": "Clean up",
        "text": "Text",
        "transform": "Transform",
        "datetime": "Dates",
        "aggregate": "Group & count",
        "reshape": "Reshape",
        "window": "Window",
        "sample": "Sample",
        "join": "Join",
        "code": "Code",
    }

    def _populate_step_list(self) -> None:
        """Populate the steps list grouped by category, with friendly names."""
        self.step_list.clear()
        current_category: str | None = None
        for entry in list_steps():
            category = str(entry.get("category") or "")
            if category != current_category:
                current_category = category
                header = QListWidgetItem(
                    self._STEP_CATEGORY_LABELS.get(category, category.title())
                )
                header.setFlags(Qt.ItemFlag.NoItemFlags)
                font = QFont()
                font.setBold(True)
                header.setFont(font)
                header.setData(Qt.ItemDataRole.UserRole, "")
                self.step_list.addItem(header)
            item = QListWidgetItem(str(entry.get("friendly_name") or entry.get("title")))
            item.setData(Qt.ItemDataRole.UserRole, str(entry.get("name") or ""))
            item.setToolTip(str(entry.get("description") or ""))
            self.step_list.addItem(item)

    def _filter_step_list(self, text: str) -> None:
        needle = text.strip().lower()
        header: QListWidgetItem | None = None
        header_has_visible = False

        def flush_header() -> None:
            if header is not None:
                header.setHidden(bool(needle) and not header_has_visible)

        for index in range(self.step_list.count()):
            item = self.step_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) in (None, ""):
                flush_header()
                header = item
                header_has_visible = False
                continue
            visible = not needle or needle in item.text().lower()
            item.setHidden(not visible)
            header_has_visible = header_has_visible or visible
        flush_header()

    def _on_step_selected(self, item: QListWidgetItem) -> None:
        """Handle selection of a step - build its parameter widgets."""
        code = item.data(Qt.ItemDataRole.UserRole)
        if not code:
            return

        entries = list_steps()
        entry = next((e for e in entries if e.get("name") == code), None)
        self._build_params_from_entry(entry, self.step_param_widget, "_step_param_widgets")
        description = entry.get("description") if entry is not None else None
        self._step_desc.setText(str(description or ""))
        self.apply_step_btn.setEnabled(True)

    def _collect_step_params(self) -> dict[str, Any]:
        """Collect resolved parameter values from the step parameter widgets."""
        result: dict[str, Any] = {}
        for pname, widget in getattr(self, "_step_param_widgets", {}).items():
            if isinstance(widget, QCheckBox):
                result[pname] = bool(widget.isChecked())
            elif isinstance(widget, QComboBox):
                if not widget.isEnabled():
                    continue
                text = widget.currentText()
                result[pname] = text if text.strip() else None
            elif isinstance(widget, QLineEdit):
                text = widget.text().strip()
                if not text:
                    continue
                result[pname] = text
            elif isinstance(widget, QDoubleSpinBox) and widget.property("touched"):
                result[pname] = float(widget.value())
            elif isinstance(widget, QSpinBox) and widget.property("touched"):
                result[pname] = int(widget.value())
        return result

    def _on_apply_step(self) -> None:
        """Apply the selected processing step to the currently loaded DataFrame."""
        if self._streamed_table is not None:
            self.materialize_streamed()
        df = self.current_frame()
        if df.empty:
            QMessageBox.information(self, "No data", "Open a file first.")
            return

        item = self.step_list.currentItem()
        if not item:
            return
        step_name = item.data(Qt.ItemDataRole.UserRole)
        if not step_name:
            return

        raw = self._collect_step_params()

        # Look up declared kinds to know how to coerce structured params
        entries = list_steps()
        entry = next((e for e in entries if e.get("name") == step_name), None)
        params: dict[str, Any] = {}
        if entry:
            for param in entry.get("params", []):
                pname = param.get("name")
                kind = param.get("kind")
                value = raw.get(pname)
                if value is None:
                    continue
                try:
                    if kind == "mapping":
                        params[pname] = parse_mapping(str(value))
                    elif kind == "aggregations":
                        parsed = parse_aggregations(str(value))
                        if not parsed:
                            continue
                        params[pname] = parsed
                    else:
                        params[pname] = value
                except ValueError as exc:
                    self.statusBar().showMessage(f"Fix the options: {exc}", 10000)
                    if hasattr(self, "history"):
                        self.history.addItem(f"- Could not apply {step_name}: {exc}")
                    return

        friendly = str((entry or {}).get("friendly_name") or step_name)
        datasets: dict[str, pd.DataFrame] | None = None
        needs_datasets = any(
            param.get("kind") == "dataset" or param.get("name") == "datasets"
            for param in (entry or {}).get("params", [])
        )
        if needs_datasets:
            datasets = {
                name: frame
                for name, frame in self._workbook.items()
                if name != self._current_sheet
            }

        def done(updated: pd.DataFrame) -> None:
            self.apply_step_btn.setEnabled(True)
            self.apply_change(updated, f"Applied step: {friendly}")
            self.statusBar().showMessage(f"Applied {friendly}. Ctrl+Z to undo.", 6000)

        def failed(message: str) -> None:
            self.apply_step_btn.setEnabled(True)
            self.statusBar().showMessage(f"Could not apply step: {message}", 10000)
            if hasattr(self, "history"):
                self.history.addItem(f"- Could not apply {step_name}: {message}")

        self.apply_step_btn.setEnabled(False)
        self.run_in_background(
            apply_step,
            df,
            step_name,
            params,
            datasets,
            on_success=done,
            on_failure=failed,
            on_cancelled=lambda: self.apply_step_btn.setEnabled(True),
            busy_message=f"Applying {friendly}…",
        )

    def _analyze_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 18, 20, 18)
        column = heading(
            "Analyses",
            "Pick an analysis on the left, check its options on the right, then Run. "
            "Clean your data first for best results.",
        )
        layout.addLayout(column)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left: searchable, grouped catalogue + quick profile.
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self.analysis_search = QLineEdit()
        self.analysis_search.setPlaceholderText("Search analyses…")
        self.analysis_search.setAccessibleName("Search analyses")
        self.analysis_search.textChanged.connect(self._filter_analysis_list)
        left_layout.addWidget(self.analysis_search)
        list_label = QLabel("Available analyses")
        list_label.setObjectName("cardTitle")
        left_layout.addWidget(list_label)
        self.analysis_list = QListWidget()
        self.analysis_list.setAccessibleName("Analyses")
        self.analysis_list.setToolTip("Select an analysis, set its options, press Run analysis")
        self.analysis_list.itemClicked.connect(self._on_analysis_selected)
        self.analysis_list.itemDoubleClicked.connect(self._on_run_analysis)
        self.analysis_list.currentItemChanged.connect(
            lambda cur, _prev: self._on_analysis_selected(cur) if cur is not None else None
        )
        self._populate_analysis_list()
        left_layout.addWidget(self.analysis_list, 1)
        self.quick_profile_btn = QPushButton("Run quick profile")
        self.quick_profile_btn.setToolTip(
            "Run several safe descriptive analyses at once (summary, quality, "
            "value counts, crosstab, time series when possible). Anything the "
            "table cannot support is listed with the reason instead of failing."
        )
        self.quick_profile_btn.clicked.connect(self._on_run_quick_profile)
        left_layout.addWidget(self.quick_profile_btn)
        left.setMinimumWidth(240)
        splitter.addWidget(left)

        # Right: options + result in one scrolling column; actions stay pinned.
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(4, 0, 4, 0)

        self.param_widget = QWidget()
        self.param_layout = QVBoxLayout(self.param_widget)
        self.param_widget.setVisible(False)
        detail_layout.addWidget(self.param_widget)

        self._metrics_label = QLabel(
            "Choose an analysis on the left, then press “Run analysis”."
        )
        self._metrics_label.setObjectName("pageHint")
        self._metrics_label.setWordWrap(True)
        detail_layout.addWidget(self._metrics_label)

        self.result_box = QPlainTextEdit()
        self.result_box.setReadOnly(True)
        self.result_box.setMinimumHeight(110)
        self.result_box.setPlaceholderText(
            "Your plain-language result will appear here."
        )
        self.result_box.setToolTip("Plain-language result; copy with Ctrl+C")

        self.result_table_scroll = QScrollArea()
        self.result_table_scroll.setWidgetResizable(True)
        self.result_table_scroll.setMinimumHeight(150)
        self.result_table_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.result_table_container = QWidget()
        self.result_table_container_layout = QVBoxLayout(self.result_table_container)
        self.result_table_scroll.setWidget(self.result_table_container)

        self._diag_box = QPlainTextEdit()
        self._diag_box.setReadOnly(True)
        self._diag_box.setMinimumHeight(110)
        self._diag_box.setToolTip("Machine-readable diagnostics and warnings")

        self._charts_scroll = QScrollArea()
        self._charts_scroll.setWidgetResizable(True)
        self._charts_scroll.setMinimumHeight(160)
        self._charts_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._charts_container = QWidget()
        self._charts_layout = QVBoxLayout(self._charts_container)
        self._charts_scroll.setWidget(self._charts_container)

        self.result_tabs = QTabWidget()
        self.result_tabs.setAccessibleName("Analysis results")
        self.result_tabs.addTab(self.result_box, "Result")
        self.result_tabs.addTab(self.result_table_scroll, "Tables")
        self.result_tabs.addTab(self._charts_scroll, "Charts")
        self.result_tabs.addTab(self._diag_box, "Diagnostics")
        for tab_index in (1, 2, 3):
            self.result_tabs.setTabVisible(tab_index, False)
        detail_layout.addWidget(self.result_tabs, 1)
        detail_layout.addStretch(1)

        detail_scroll = QScrollArea()
        detail_scroll.setWidgetResizable(True)
        detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        detail.setMinimumWidth(0)
        detail_scroll.setWidget(detail)
        right_layout.addWidget(detail_scroll, 1)

        btn_layout = QHBoxLayout()
        self.run_analysis_btn = QPushButton("Run analysis")
        self.run_analysis_btn.setObjectName("primary")
        self.run_analysis_btn.setEnabled(False)
        self.run_analysis_btn.setToolTip("Pick an analysis on the left first")
        self.run_analysis_btn.clicked.connect(self._on_run_analysis)
        self.save_report_btn = QPushButton("Save report as HTML...")
        self.save_report_btn.setToolTip(
            "Save the result of the last analysis (or quick profile) as HTML"
        )
        self.save_report_btn.clicked.connect(self._on_save_analysis_report)
        self.save_report_btn.setEnabled(False)
        btn_layout.addWidget(self.run_analysis_btn)
        btn_layout.addWidget(self.save_report_btn)
        btn_layout.addStretch(1)
        right_layout.addLayout(btn_layout)
        splitter.addWidget(right)
        splitter.setSizes([300, 700])
        layout.addWidget(splitter, 1)
        return page

    _ANALYSIS_CATEGORY_LABELS: ClassVar[dict[str, str]] = {
        "summary": "Summaries",
        "distribution": "Counts & tables",
        "relationship": "Relationships",
        "quality": "Data quality",
        "inference": "Tests — are groups different?",
        "regression": "Regression — what predicts what?",
        "time_series": "Time series",
        "forecasting": "Forecasting",
    }

    def _populate_analysis_list(self) -> None:
        """Populate the analysis list grouped by category, with friendly names."""
        self.analysis_list.clear()
        current_category: str | None = None
        for entry in list_analyses():
            category = str(entry.get("category") or "")
            if category != current_category:
                current_category = category
                header = QListWidgetItem(
                    self._ANALYSIS_CATEGORY_LABELS.get(category, category.title())
                )
                header.setFlags(Qt.ItemFlag.NoItemFlags)
                font = QFont()
                font.setBold(True)
                header.setFont(font)
                header.setData(Qt.ItemDataRole.UserRole, "")
                self.analysis_list.addItem(header)
            item = QListWidgetItem(str(entry.get("title") or entry.get("name")))
            item.setData(Qt.ItemDataRole.UserRole, str(entry.get("name") or ""))
            item.setToolTip(str(entry.get("description") or ""))
            self.analysis_list.addItem(item)

    def _filter_analysis_list(self, text: str) -> None:
        needle = text.strip().lower()
        header: QListWidgetItem | None = None
        header_has_visible = False

        def flush_header() -> None:
            if header is not None:
                header.setHidden(bool(needle) and not header_has_visible)

        for index in range(self.analysis_list.count()):
            item = self.analysis_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) in (None, ""):
                flush_header()
                header = item
                header_has_visible = False
                continue
            visible = not needle or needle in item.text().lower()
            item.setHidden(not visible)
            header_has_visible = header_has_visible or visible
        flush_header()

    def _build_parameter_widgets(self, analysis_code: str) -> None:
        """Build parameter widgets for the selected analysis in the param_widget area."""
        entries = list_analyses()
        entry = next((e for e in entries if e.get("name") == analysis_code), None)
        self._param_for_analysis = analysis_code
        self._build_params_from_entry(entry, self.param_widget, "_param_widgets")
        # These options were previously built but never shown, so users ran
        # analyses blind with whatever defaults happened to be picked.
        self.param_widget.setVisible(bool(entry and entry.get("params")))

    def _build_params_from_entry(
        self,
        entry: dict[str, Any] | None,
        container_widget: QWidget,
        attr_name: str,
    ) -> None:
        """Build parameter widgets for one analysis/step entry into a container widget.

        Args:
            entry: The catalog entry with declared StepParam specs.
            container_widget: The QWidget whose layout holds the param rows.
            attr_name: Attribute name (on ``self``) to store the {name: widget} map.
        """
        # Clear existing widget children
        layout = container_widget.layout()
        if layout is None:
            layout = QVBoxLayout(container_widget)
        while layout.count():
            child = layout.takeAt(0)
            widget = child.widget() if child is not None else None
            if widget is not None:
                widget.deleteLater()

        setattr(self, attr_name, {})
        if not entry:
            return

        frame = self.model.peek_frame() if hasattr(self, "model") else pd.DataFrame()
        column_names = [str(column) for column in frame.columns]
        profile = inspect_columns(frame)
        suggestions = suggest_params(
            entry.get("params", []),
            profile,
            analysis_name=str(entry.get("name") or ""),
        )

        def default_for(param: dict[str, Any]) -> Any:
            """Role-aware suggestion (see ui.params) or the declared default."""
            pname = str(param.get("name", ""))
            if pname in suggestions:
                return suggestions[pname]
            return param.get("default")

        # Create a widget for each param
        for param in entry.get("params", []):
            pname = param.get("name", "")
            kind = param.get("kind", "any")
            choices = param.get("choices", ())
            description = param.get("description", "")
            default = default_for(param)

            # Build widget
            w: QWidget
            if kind == "integer":
                w = QSpinBox()
                w.setRange(-10_000_000, 10_000_000)
                required_no_default = default is None and bool(param.get("required"))
                w.setValue(default if default is not None else (1 if required_no_default else 0))
                # Required numbers without a declared default start touched at
                # a sane value, so the displayed value is what gets submitted.
                w.setProperty("touched", bool(required_no_default))
                w.valueChanged.connect(
                    lambda _v, widget=w: widget.setProperty("touched", True)
                )
            elif kind == "number":
                w = QDoubleSpinBox()
                w.setRange(-10_000_000.0, 10_000_000.0)
                w.setValue(default if default is not None else 0.0)
                w.setDecimals(4)
                required_no_default = default is None and bool(param.get("required"))
                w.setProperty("touched", bool(required_no_default))
                w.valueChanged.connect(
                    lambda _v, widget=w: widget.setProperty("touched", True)
                )
            elif kind == "boolean":
                w = QCheckBox()
                w.setChecked(bool(default) if default is not None else False)
            elif kind == "enum":
                w = QComboBox()
                w.addItems(list(choices))
                if default is not None and str(default) in choices:
                    w.setCurrentText(str(default))
                elif choices:
                    w.setCurrentIndex(0)
            elif kind == "dataset":
                w = QComboBox()
                others = [
                    name for name in self._workbook if name != self._current_sheet
                ]
                if others:
                    w.addItems(others)
                else:
                    w.addItem("(open another table first)")
                    w.setEnabled(False)
                w.setToolTip(description or "Table to combine with the current one")
            elif kind == "columns":
                w = QLineEdit()
                w.setPlaceholderText("Comma-separated column names (e.g. 'col1,col2')")
                if isinstance(default, (list, tuple)):
                    w.setText(", ".join(str(item) for item in default))
                elif default:
                    w.setText(str(default))
                w.setToolTip(description)
            elif kind == "column":
                w = QComboBox()
                optional = not bool(param.get("required", True))
                if optional:
                    # Blank first entry = "leave unset" (e.g. t-test 'other').
                    w.addItem("")
                w.addItems(column_names)
                if default and str(default) in column_names:
                    w.setCurrentText(str(default))
                elif optional:
                    w.setCurrentIndex(0)
                elif column_names:
                    w.setCurrentIndex(0 if not optional else 1)
            elif kind == "mapping":
                w = QLineEdit()
                w.setPlaceholderText("old=new, old2=new2  (comma-separated)")
                w.setToolTip(description or "old=new pairs separated by commas")
            elif kind == "aggregations":
                w = QLineEdit()
                w.setPlaceholderText("column:function, column2:function2")
                w.setToolTip(description or "Comma-separated pairs: col:sum, col2:mean")
            else:  # any, string, text, expression, etc.
                w = QLineEdit()
                if default:
                    w.setText(str(default))
                w.setPlaceholderText(description or "")

            # Accessible name/description for every control (checkboxes in
            # particular previously had no text at all).
            w.setAccessibleName(str(pname).replace("_", " ").title())
            if description:
                w.setAccessibleDescription(str(description))
                if not w.toolTip():
                    w.setToolTip(str(description))

            # The param name is tracked in the attr_name map
            setattr(self, attr_name, getattr(self, attr_name, {}) | {pname: w})

            # Add widget row to the container's layout
            row = QHBoxLayout()
            required_mark = " *" if param.get("required") else ""
            label = QLabel(f"{str(pname).replace('_', ' ').title()}{required_mark}")
            label.setFixedWidth(170)
            label.setBuddy(w)
            row.addWidget(label)
            row.addWidget(w, 1)
            row.setContentsMargins(0, 4, 0, 4)
            row_widget = QWidget()
            row_widget.setLayout(row)
            layout.addWidget(row_widget)

    def _collect_param_values(self) -> dict[str, Any]:
        """Collect resolved parameter values from the parameter widgets of the current analysis.

        Returns a mapping of StepParam name -> resolved value (or None if no widget).
        """
        return getattr(self, "_param_widgets", {})

    def _on_analysis_selected(self, item: QListWidgetItem) -> None:
        """Handle selection of an analysis item - build and show parameter widgets."""
        code = item.data(Qt.ItemDataRole.UserRole)
        if not code:
            return

        # Build parameter widgets for this analysis
        self._build_parameter_widgets(code)

        # Enable the run button
        self.run_analysis_btn.setEnabled(True)

    def _show_analysis_error(self, title: str, message: str) -> None:
        """Show an analysis failure inline (no modal), keeping prior results."""
        self.result_box.setPlainText(
            f"Could not run {title}.\n\n{message}\n\n"
            "Tip: check the options above, then press Run analysis again. "
            "Nothing was changed."
        )
        if hasattr(self, "_diag_box"):
            self._diag_box.setPlainText(message)
            if hasattr(self, "result_tabs"):
                self.result_tabs.setTabVisible(3, True)
        if hasattr(self, "_metrics_label"):
            self._metrics_label.setText("")
        self.statusBar().showMessage(f"{title} failed: {message}", 8000)

    def _on_run_analysis(self) -> None:
        """Run the selected analysis on the currently loaded data."""
        df = self.analysis_input()
        if self._streamed_table is None and df.empty:
            QMessageBox.information(self, "No data", "Open a file first.")
            return

        item = self.analysis_list.currentItem()
        if not item:
            return
        selected_name = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not selected_name:
            return
        if getattr(self, "_param_for_analysis", None) != selected_name:
            self._build_parameter_widgets(selected_name)

        # Collect parameters; blank fields are omitted so registry defaults
        # apply (sending None used to abort e.g. proportion tests outright).
        params: dict[str, Any] = {}
        for pname, w in getattr(self, "_param_widgets", {}).items():
            if isinstance(w, QCheckBox):
                params[pname] = bool(w.isChecked())
            elif isinstance(w, QComboBox):
                text = w.currentText().strip()
                if text:
                    params[pname] = text
            elif isinstance(w, QLineEdit):
                text = w.text().strip()
                if text:
                    params[pname] = text
            elif isinstance(w, QDoubleSpinBox) and w.property("touched"):
                params[pname] = float(w.value())
            elif isinstance(w, QSpinBox) and w.property("touched"):
                params[pname] = int(w.value())

        entries = list_analyses()
        entry = next((e for e in entries if e.get("name") == selected_name), {})
        title = str(entry.get("title") or selected_name)

        def done(result: Any) -> None:
            self._display_result(result)
            self._last_analysis_result = result
            self._last_analysis_results = [result]
            self.run_analysis_btn.setEnabled(True)
            self.save_report_btn.setEnabled(True)

        def failed(message: str) -> None:
            self._show_analysis_error(title, message)
            self.run_analysis_btn.setEnabled(True)

        self.run_analysis_btn.setEnabled(False)
        self.run_in_background(
            run_analysis,
            df,
            selected_name,
            params,
            on_success=done,
            on_failure=failed,
            on_cancelled=lambda: self.run_analysis_btn.setEnabled(True),
            busy_message=f"Running {title}…",
        )

    def _on_run_quick_profile(self) -> None:
        """Run the safe descriptive batch; report each outcome, never abort."""
        source = self.analysis_input()
        if self._streamed_table is None and source.empty:
            QMessageBox.information(self, "No data", "Open a file first.")
            return
        def failed(message: str) -> None:
            self._show_analysis_error("Quick profile", message)
            self.quick_profile_btn.setEnabled(True)

        self._quick_cancel_requested = False
        self.quick_profile_btn.setEnabled(False)
        self.run_in_background(
            run_quick_profile,
            source,
            on_success=self._show_quick_profile,
            on_failure=failed,
            # The profile stops between analyses and reports partial
            # outcomes, so its result is delivered rather than discarded.
            discard_on_cancel=False,
            busy_message="Running quick profile…",
            should_cancel=lambda: bool(
                getattr(self, "_quick_cancel_requested", False)
            ),
        )

    def _show_quick_profile(self, outcomes: list[dict[str, Any]]) -> None:
        """Render a finished quick-profile batch (runs on the UI thread)."""

        self.quick_profile_btn.setEnabled(True)
        lines: list[str] = []
        diag_lines: list[str] = []
        results: list[Any] = []
        for outcome in outcomes:
            name = str(outcome.get("analysis") or "")
            status = outcome.get("status")
            if status == "ok":
                result = outcome["result"]
                results.append(result)
                lines.append(f"OK  {result.title}\n{result.narrative}")
                for diag in result.diagnostics or []:
                    diag_lines.append(f"[{name}] [{diag.code}] {diag.message}")
            elif status == "skipped":
                lines.append(f"--  {name}: skipped ({outcome.get('error')})")
                diag_lines.append(f"[{name}] skipped: {outcome.get('error')}")
            elif status == "cancelled":
                lines.append(f"--  {name}: cancelled")
                diag_lines.append(f"[{name}] cancelled")
            else:
                lines.append(f"XX  {name}: {outcome.get('error')}")
                diag_lines.append(f"[{name}] error: {outcome.get('error')}")
        succeeded = sum(1 for item in outcomes if item.get("status") == "ok")
        self.result_box.setPlainText(
            f"Quick profile: {succeeded} of {len(outcomes)} analyses ran.\n\n"
            + "\n\n".join(lines)
        )
        if hasattr(self, "_metrics_label"):
            self._metrics_label.setText(
                f"Quick profile: {succeeded} ran, "
                f"{len(outcomes) - succeeded} skipped/failed"
            )
        if hasattr(self, "_diag_box"):
            self._diag_box.setPlainText("\n".join(diag_lines))
        self._last_analysis_results = results
        self._last_analysis_result = results[0] if results else None
        self.save_report_btn.setEnabled(bool(results))
        if results:
            # Show every quick-profile result's tables/charts, not just one.
            from types import SimpleNamespace

            all_tables = tuple(
                table for result in results for table in (result.tables or ())
            )
            self._render_result_tables(SimpleNamespace(tables=all_tables))
            charts: list[Any] = []
            for result in results:
                charts.extend(getattr(result, "charts", ()) or ())
            self._render_charts(tuple(charts))
            if diag_lines:
                self._diag_box.setPlainText("\n".join(diag_lines))
                if hasattr(self, "result_tabs"):
                    self.result_tabs.setTabVisible(3, True)
        self.statusBar().showMessage(
            f"Quick profile done: {succeeded}/{len(outcomes)} analyses ran.", 8000
        )

    def _display_result(self, result: Any) -> None:
        """Display an AnalysisResult in the UI widgets."""
        # Render the narrative
        self.result_box.setPlainText(result.narrative or "")

        # Render metrics
        metrics = result.metrics or {}
        metric_parts = []
        metric_keys = (
            "rows",
            "columns",
            "missing",
            "missing_pct",
            "duplicate_rows",
            "constant_columns",
            "strongest_pair",
            "strongest_value",
        )
        for key in metric_keys:
            if key in metrics:
                metric_parts.append(f"{key.replace('_', ' ').title()}: {metrics[key]}")
        if not metric_parts:
            # Fall back to whatever headline metrics this analysis produced
            # (p-values, R-squared, group counts...) instead of a blank line.
            for key, value in list(metrics.items())[:6]:
                metric_parts.append(f"{str(key).replace('_', ' ').title()}: {value}")
        if hasattr(self, "_metrics_label"):
            self._metrics_label.setText("  |  ".join(metric_parts) if metric_parts else "")

        # Render diagnostics
        diags = result.diagnostics or []
        diag_parts = []
        for d in diags:
            code = d.code or ""
            msg = d.message or ""
            detail = d.details or {}
            parts = [f"[{code}] {msg}"]
            for k, v in detail.items():
                parts.append(f"{k}={v}")
            diag_parts.append(" ".join(parts))
        if hasattr(self, "_diag_box"):
            self._diag_box.setPlainText("\n".join(diag_parts) if diag_parts else "")
            has_diags = bool(diag_parts)
            if hasattr(self, "result_tabs"):
                self.result_tabs.setTabVisible(3, has_diags)

        # Render tables if present
        self._render_result_tables(result)

        # Render charts emitted by the analysis
        self._render_charts(getattr(result, "charts", ()))

    def _render_result_tables(self, result: Any) -> None:
        """Render all ResultTable(s) from an AnalysisResult as scrollable widgets."""
        # Clear previous table widgets
        while self.result_table_container_layout.count():
            child = self.result_table_container_layout.takeAt(0)
            widget = child.widget() if child is not None else None
            if widget is not None:
                widget.deleteLater()

        tables = result.tables or ()
        if not tables:
            if hasattr(self, "result_tabs"):
                self.result_tabs.setTabVisible(1, False)
            return

        MAX_ROWS = 200

        for table in tables:
            title = getattr(table, "title", None) or "Table"
            columns = list(getattr(table, "columns", ()) or ())
            rows = list(getattr(table, "rows", ()) or ())
            note = getattr(table, "note", None)

            if not columns:
                continue

            table_widget = QLabel(str(title))
            table_widget.setObjectName("cardTitle")
            self.result_table_container_layout.addWidget(table_widget)

            qtable = QTableWidget()
            shown = rows[:MAX_ROWS]
            qtable.setRowCount(len(shown))
            qtable.setColumnCount(len(columns))
            qtable.setHorizontalHeaderLabels([str(c) for c in columns])
            qtable.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            qtable.setAlternatingRowColors(True)
            qtable.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            qtable.verticalHeader().setDefaultSectionSize(24)

            for r, row in enumerate(shown):
                for c, value in enumerate(row):
                    text = "" if value is None else str(value)
                    qtable.setItem(r, c, QTableWidgetItem(text))

            self.result_table_container_layout.addWidget(qtable)

            meta_parts = [f"{len(rows)} row(s)"]
            if len(rows) > MAX_ROWS:
                meta_parts.append(f"showing first {MAX_ROWS}")
            if note:
                meta_parts.append(str(note))
            meta = QLabel(" · ".join(meta_parts))
            meta.setObjectName("pageHint")
            meta.setWordWrap(True)
            self.result_table_container_layout.addWidget(meta)

        self.result_table_container_layout.addStretch(1)
        if hasattr(self, "result_tabs"):
            self.result_tabs.setTabVisible(1, True)

    def _render_charts(self, charts: Any) -> None:
        """Render kernel ChartSpec charts as images on the Analyze page."""
        if charts is None:
            charts = ()
        # Clear any existing chart widgets
        while self._charts_layout.count():
            child = self._charts_layout.takeAt(0)
            widget = child.widget() if child is not None else None
            if widget is not None:
                widget.deleteLater()

        rendered = 0
        chart_errors: list[str] = []
        for chart in list(charts)[:8]:  # cap to keep the page responsive
            try:
                svg = render_chart(chart, width=560, height=300)
                renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
                size = renderer.defaultSize()
                if size.width() <= 0 or size.height() <= 0:
                    continue
                image = QImage(size.width(), size.height(), QImage.Format.Format_ARGB32)
                image.fill(0xFFFFFFFF)
                painter = QPainter(image)
                renderer.render(painter)
                painter.end()

                title = getattr(chart, "title", None) or "Chart"
                caption = QLabel(str(title))
                caption.setObjectName("cardTitle")
                pixmap_label = QLabel()
                pixmap_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
                pixmap_label.setPixmap(QPixmap.fromImage(image))
                self._charts_layout.addWidget(caption)
                self._charts_layout.addWidget(pixmap_label)
                rendered += 1
            except Exception as exc:
                # Charts are helpful, not mandatory - but say which ones failed.
                chart_errors.append(str(exc))

        if chart_errors:
            note = QLabel(
                f"{len(chart_errors)} chart(s) could not be drawn: {chart_errors[0]}"
            )
            note.setObjectName("pageHint")
            note.setWordWrap(True)
            self._charts_layout.addWidget(note)
        self._charts_layout.addStretch(1)
        if hasattr(self, "result_tabs"):
            self.result_tabs.setTabVisible(2, rendered > 0)

    def _on_save_analysis_report(self) -> None:
        """Save the last analysis (or quick-profile batch) as an HTML report."""
        results = list(getattr(self, "_last_analysis_results", []) or [])
        if not results:
            result = getattr(self, "_last_analysis_result", None)
            results = [result] if result is not None else []
        if not results:
            QMessageBox.information(
                self, "No result yet", "Run an analysis first, then choose 'Save report'."
            )
            return
        first = results[0]
        suffix = "quick-profile" if len(results) > 1 else first.kind
        suggested = f"data-studio-report-{suffix}.html"
        path, _ = QFileDialog.getSaveFileName(
            self, "Save analysis report", suggested,
            "HTML report (*.html);;All files (*)",
        )
        if not path:
            return
        try:
            write_html_report(
                results,
                path,
                title=f"Data Studio report: {first.title}",
                subtitle=f"{first.title} on the current table",
                theme="light",
            )
        except Exception as exc:
            QMessageBox.critical(self, "Could not save the report", str(exc))
            return
        self.statusBar().showMessage(f"Saved report to {path}", 6000)

    def _charts_page(self) -> QWidget:
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
        from matplotlib.figure import Figure
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        column = heading(
            "Charts",
            "Pick a column for each axis and press Make the chart. "
            "Save it as an image when it looks right.",
        )
        layout.addLayout(column)

        controls = QHBoxLayout()
        self.chart_type = QComboBox()
        self.chart_type.addItems(["Bar chart", "Line chart", "Scatter plot", "Histogram"])
        self.chart_type.setToolTip(
            "Bar = compare categories, Line = trends over time, "
            "Scatter = relationship between two numbers"
        )
        self.x_combo = QComboBox()
        self.x_combo.setToolTip("Column to use on the horizontal axis")
        self.y_combo = QComboBox()
        self.y_combo.setToolTip("Column to use on the vertical axis (not needed for a histogram)")
        make = QPushButton("Make the chart")
        make.setObjectName("primary")
        make.clicked.connect(self.draw_chart)
        save = QPushButton("Save chart as image…")
        save.setToolTip("Save the current chart as a PNG file")
        save.clicked.connect(self.save_chart)
        combos = [("Type", self.chart_type), ("X axis / category", self.x_combo),
                    ("Y values", self.y_combo)]
        for label, widget in combos:
            box = QVBoxLayout()
            box.addWidget(QLabel(label))
            box.addWidget(widget)
            controls.addLayout(box)
        controls.addWidget(make)
        controls.addWidget(save)
        layout.addLayout(controls)

        self.figure = Figure(figsize=(8, 4.5))
        self.canvas = FigureCanvas(self.figure)
        layout.addWidget(self.canvas, 1)
        return page

    def _export_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        column = heading(
            "Share",
            "Keep a copy of the current table, or copy a plain-English summary of it.",
        )
        layout.addLayout(column)
        self.export_stats = QLabel()
        self.export_stats.setObjectName("pageHint")
        layout.addWidget(self.export_stats)

        row = QHBoxLayout()
        for label, tip, action in [
            ("Save as CSV…", "Best for Excel and most tools", lambda: self.save_file(".csv")),
            (
                "Save as Excel…",
                "If your file opened with several tabs, all are saved",
                lambda: self.save_file(".xlsx"),
            ),
            ("Save as Parquet…", "Compact format for big data", lambda: self.save_file(".parquet")),
        ]:
            button = QPushButton(label)
            button.setToolTip(tip)
            button.clicked.connect(action)
            row.addWidget(button)
        layout.addLayout(row)

        summary_label = QLabel("Summary you can paste anywhere")
        summary_label.setObjectName("cardTitle")
        layout.addWidget(summary_label)
        self.summary_box = QPlainTextEdit()
        self.summary_box.setReadOnly(True)
        self.summary_box.setToolTip("Refreshed automatically - select all and copy with Ctrl+C")
        layout.addWidget(self.summary_box, 1)
        row2 = QHBoxLayout()
        refresh = QPushButton("Refresh summary")
        refresh.clicked.connect(self.refresh_summary)
        copy = QPushButton("Copy summary")
        copy.setObjectName("primary")
        copy.clicked.connect(self.copy_summary)
        row2.addWidget(refresh)
        row2.addWidget(copy)
        self.save_project_btn = QPushButton("Save table into project…")
        self.save_project_btn.setToolTip(
            "Store the current table as a dataset in a Data Studio project folder, "
            "so the web workspace and CLI can use it in pipelines."
        )
        self.save_project_btn.clicked.connect(self._save_to_project)
        row2.addWidget(self.save_project_btn)
        row2.addStretch(1)
        layout.addLayout(row2)
        self.refresh_summary()
        return page

    # ------------------------------------------------------------- actions

    def open_file(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Open your data", "",
            "Data files (*.csv *.xlsx *.xls *.json *.parquet);;All files (*)",
        )
        if not paths:
            return
        if len(paths) == 1:
            self._load_path(Path(paths[0]))
            return
        try:
            frame = core.load_appended([Path(p) for p in paths])
        except Exception as exc:  # show the real reason, in plain words
            QMessageBox.critical(self, "Could not open the files", str(exc))
            return
        combined = f"{Path(paths[0]).stem}_combined"
        self.load_frame(
            frame,
            name=str(Path(paths[0])),
            remember=True,
            workbook={combined: frame},
            sheet=combined,
        )
        for path in paths:
            self._remember_recent(path)
        self.statusBar().showMessage(
            f"Appended {len(paths)} files into one table ({len(frame):,} rows). "
            "The _source_file column shows where each row came from.",
            8000,
        )
        self.show_page("table")

    def _load_path(self, path: Path) -> None:
        if path.suffix.casefold() in {".csv", ".tsv", ".txt"} and self._open_streamed(path):
            self._remember_recent(str(path))
            self.show_page("table")
            return
        try:
            workbook = core.load_workbook(path)
        except Exception as exc:  # show the real reason, in plain words
            QMessageBox.critical(self, "Could not open the file", str(exc))
            return
        first_sheet = next(iter(workbook))
        self.load_frame(
            workbook[first_sheet],
            name=str(path),
            remember=True,
            workbook=workbook,
            sheet=first_sheet,
        )
        self._remember_recent(str(path))
        self.show_page("table")

    def _open_streamed(self, path: Path) -> bool:
        """Open a delimited text file lazily: the grid previews, nothing is loaded.

        The file stays a DuckDB scan until something needs every row (an edit,
        a process step, a chart). Analyses run against the full scan, so
        numbers cover all rows while the window only ever holds the preview.
        """

        engine = DuckDBEngine(database=":memory:")
        try:
            table = engine.from_csv(path, name=path.stem)
            preview = table.preview(PREVIEW_ROW_LIMIT)
        except Exception as exc:  # fall back to the eager reader with a reason
            engine.close()
            self.statusBar().showMessage(
                f"Could not stream {path.name} ({exc}); opening it normally.",
                8000,
            )
            return False
        frame = pd.DataFrame(list(preview.rows), columns=list(preview.schema.names))
        sheet = path.name
        self.load_frame(
            frame,
            name=str(path),
            remember=True,
            workbook={sheet: frame},
            sheet=sheet,
            announce=False,
        )
        self._streamed_table = table
        self._streamed_sheet = sheet
        self._streamed_rows = table.count()
        self._refresh_counts()
        self.statusBar().showMessage(
            f"Opened {path.name}: {self._streamed_rows:,} rows, "
            f"{len(table.schema.names)} columns. The grid shows the first "
            f"{PREVIEW_ROW_LIMIT:,} rows; analyses use every row. Editing or "
            "applying a step loads the rest.",
            10000,
        )
        return True

    def materialize_streamed(self) -> None:
        """Load every row of the streamed source into the editable frame."""

        if self._streamed_table is None:
            return
        table = self._streamed_table
        frame = table.to_pandas()
        self._streamed_table = None
        self._streamed_sheet = None
        self._streamed_rows = 0
        self.model.set_frame(frame)
        if self._current_sheet is not None:
            self._workbook[self._current_sheet] = frame
        self._apply_validation_delegates()
        self.history.addItem(
            f"- Loaded all {len(frame):,} rows from the streamed source"
        )
        self._refresh_counts()
        self._refresh_columns()
        self.statusBar().showMessage(
            f"Loaded all {len(frame):,} rows into memory.", 6000
        )

    def analysis_input(self) -> Any:
        """The table analyses run against: the full lazy scan when streaming."""

        if self._streamed_table is not None:
            return self._streamed_table
        return self.current_frame()

    def open_sample(self) -> None:
        self.load_frame(
            core.SAMPLE,
            name="Sample data",
            remember=False,
            workbook={"Sample data": core.SAMPLE},
            sheet="Sample data",
        )
        self.show_page("table")

    def save_file(self, suffix: str = "") -> None:
        suggested = f"data-studio-export{suffix or '.csv'}"
        filters = "CSV (*.csv);;Excel (*.xlsx);;Parquet (*.parquet);;All files (*)"
        path, _ = QFileDialog.getSaveFileName(self, "Save a copy", suggested, filters)
        if not path:
            return
        try:
            streamed = self._streamed_table
            if (
                streamed is not None
                and Path(path).suffix.lower() not in {".xlsx", ".xlsm"}
            ):
                # Streamed sources are saved from the full scan, not the preview.
                from ..io.writers import write_table

                write_table(streamed.engine, streamed, Path(path))
                note = f" (all {self._streamed_rows:,} rows)"
            elif Path(path).suffix.lower() in {".xlsx", ".xlsm"} and len(self._workbook) > 1:
                self._stash_current_sheet()
                core.save_workbook(self._workbook, path)
                note = f" ({len(self._workbook)} tabs)"
            else:
                if streamed is not None:
                    # Excel needs a DataFrame: load every row first.
                    self.materialize_streamed()
                core.save_table(self.current_frame(), path)
                note = ""
        except Exception as exc:
            QMessageBox.critical(self, "Could not save", str(exc))
            return
        self.statusBar().showMessage(f"Saved {path}{note}", 6000)

    # cleaning actions ----------------------------------------------------

    def _apply_clean_result(self, df: pd.DataFrame, n: int, done: str, nothing: str) -> None:
        if not n:
            self.statusBar().showMessage(nothing, 6000)
            return
        self.apply_change(df, done)

    def _fill_missing(self) -> None:
        df, n = core.fill_missing(self.current_frame())
        self._apply_clean_result(
            df, n, f"Filled {n} missing value(s)", "Nothing to fill - no missing values."
        )

    def _drop_duplicates(self) -> None:
        df, n = core.drop_duplicates(self.current_frame())
        self._apply_clean_result(
            df, n, f"Removed {n} duplicate row(s)", "Nothing to remove - no duplicate rows."
        )

    def _trim_text(self) -> None:
        df, n = core.trim_text(self.current_frame())
        self._apply_clean_result(
            df, n, f"Trimmed spaces in {n} cell(s)", "Nothing to trim - text looks tidy."
        )

    def _to_numbers(self) -> None:
        df, n = core.to_numbers(self.current_frame())
        self._apply_clean_result(
            df,
            n,
            f"Converted {n} text column(s) to numbers",
            "Nothing converted - no text columns look like numbers.",
        )

    def clean_everything(self) -> None:
        df, steps = core.clean_all(self.current_frame())
        if steps == ["Nothing needed fixing - the table looks tidy already"]:
            self.statusBar().showMessage(
                "Nothing needed fixing - the table looks tidy already.", 6000
            )
            self.show_page("clean")
            return
        self.apply_change(df, "+".join(steps))
        self.show_page("clean")

    # charts ---------------------------------------------------------------

    def draw_chart(self) -> None:
        if self._streamed_table is not None:
            self.materialize_streamed()
        df = self.current_frame()
        if df.empty:
            QMessageBox.information(self, "No data", "Open a file first.")
            return
        kind = self.chart_type.currentText()
        x = self.x_combo.currentText()
        y = self.y_combo.currentText()
        self.figure.clear()
        ax = self.figure.add_subplot(111)
        try:
            if kind == "Bar chart":
                if df[y].dtype.kind in "biufc":
                    sample = df.groupby(x)[y].mean().head(30)
                else:
                    sample = df[x].value_counts().head(30)
                sample.plot.bar(ax=ax, color="#1d4ed8")
                ax.set_ylabel(f"Average {y}" if df[y].dtype.kind in "biufc" else "Count")
            elif kind == "Line chart":
                ax.plot(df[x], df[y], color="#1d4ed8", marker="o")
                ax.set_ylabel(y)
            elif kind == "Scatter plot":
                ax.scatter(df[x], df[y], color="#1d4ed8", alpha=0.75)
                ax.set_ylabel(y)
            else:  # Histogram
                ax.hist(pd.to_numeric(df[x], errors="coerce").dropna(), bins=20, color="#1d4ed8")
                ax.set_ylabel("Frequency")
        except Exception as exc:
            QMessageBox.warning(self, "Could not draw that chart",
                                f"Try different columns.\n\nDetails: {exc}")
            return
        ax.set_xlabel(x)
        ax.set_title(f"{kind}: {y if kind != 'Histogram' else x}")
        self.figure.tight_layout()
        self.canvas.draw()
        self._chart_drawn = True

    def save_chart(self) -> None:
        if not getattr(self, "_chart_drawn", False):
            QMessageBox.information(
                self, "No chart yet", "Press “Make the chart” first, then save it here."
            )
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save chart", "chart.png", "PNG image (*.png)")
        if path:
            self.figure.savefig(path, dpi=150, bbox_inches="tight")
            self.statusBar().showMessage(f"Chart saved to {path}", 5000)

    # export ----------------------------------------------------------------

    def refresh_summary(self) -> None:
        self.summary_box.setPlainText(core.describe(self.current_frame()))

    def copy_summary(self) -> None:
        self.refresh_summary()
        QApplication.clipboard().setText(self.summary_box.toPlainText())
        self.statusBar().showMessage("Summary copied - paste it anywhere with Ctrl+V.", 5000)

    # help -------------------------------------------------------------------

    def show_help(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("Help & shortcuts")
        dialog.resize(560, 480)
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(HELP_TEXT)
        layout.addWidget(text)
        close = QPushButton("Got it")
        close.setObjectName("primary")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.modifiers() == Qt.KeyboardModifier.ControlModifier and event.key() == Qt.Key.Key_Z:
            self.undo()
            return
        super().keyPressEvent(event)


HELP_TEXT = """QUICK GUIDE
===========

The header at the top always shows which file and tab you are working on,
plus Undo and Save a copy. Shortcuts: Ctrl+O open, Ctrl+S save, Ctrl+Z undo,
Ctrl+F search the table.

1. Open your data
   Start -> 'Open file…'. CSV, Excel, JSON and Parquet all work.
   Excel files with several tabs open with every tab kept: use the 'Tab'
   picker on Data to switch between them. Saving as Excel writes all
   tabs back into one workbook. No file handy? Use the built-in sample.

2. Look at it
   'Data' shows every row. Click any cell to fix it by hand - cell edits
   are undoable too. Amber cells are missing values. Ctrl+F searches.

3. Tidy it
   'Prepare -> Quick clean' has one button per common problem:
     - Fill in missing values  (numbers get the median, text the most common)
     - Remove duplicate rows
     - Trim extra spaces
     - Convert text to numbers (e.g. '1,200' -> 1200)
   Or press 'Tidy everything for me' to do them all in one safe pass.
   If nothing needs fixing, it says so and changes nothing.

   'Prepare -> All steps' is for real data processing:
      - Filter, cast, rename, select/drop columns, sort
      - Add calculated columns with expressions
      - Derive groups, split/join text, parse dates
      - Pivot/unpivot, sample, limit
   Every change can be undone with Ctrl+Z or the Undo button in the header.
   'Allowed values…' on Data restricts a column to a dropdown list.

4. Insights
   'Insights -> Analyses' picks from 20 built-in analyses (summary stats,
   tests, regression, time-series, survival, survey, mixed models).
   Pick one on the left, check its options on the right (sensible columns
   are already chosen), then Run analysis.
   'Run quick profile' runs several safe descriptive analyses in one go and
   lists anything your table cannot support, with the reason.
   'Insights -> Charts' picks a chart type and columns; 'Make the chart'
   draws it and 'Save chart as image…' exports a PNG.
   Clean your data first for best results.
   After a run, 'Save report as HTML…' writes a shareable report.

5. Keep it
   'Share' saves CSV / Excel / Parquet copies, or copies a
   plain-English summary of the table to paste into an email or chat.

COMMON QUESTIONS
================
Does my original file change?  No - only the copy in this window changes.
                               Your file on disk is never overwritten.
What if I make a mistake?      Ctrl+Z undoes the last change - including
                               cells you edited in the grid - per tab.
Where did my file go?          Recent files are listed on the Start screen.
It will not open my file        Make sure it is CSV/Excel/JSON/Parquet and not
                               password-protected. The error message says why.
"""


def run() -> int:
    app = QApplication(sys.argv)
    app.setFont(QFont("Segoe UI", 10))
    app.setApplicationName("Data Studio")
    app.setOrganizationName("Data Studio")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(run())
