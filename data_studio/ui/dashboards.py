"""Dashboards in the desktop app.

Open a project folder, pick one of its dashboards, change its slicers and
what-if parameters, and read every tile (KPI, table or chart) without
leaving the desktop. Rendering reuses the same semantic engine and
:class:`DashboardRenderer` the web workspace and CLI use, so the numbers
match across surfaces.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..dashboard import (
    Dashboard,
    DashboardParameter,
    DashboardRenderer,
    DashboardSlicer,
    DashboardStore,
    DashboardView,
    write_dashboard_report,
)
from ..project.store import Project
from ..semantic import SemanticEngine, SemanticModelStore, SemanticResult

#: Signature of :meth:`data_studio.ui.app.MainWindow.run_in_background`.
Runner = Callable[..., Any]

_TABLE_ROW_LIMIT = 200
_FILTER_VALUE_LIMIT = 100


@dataclass(frozen=True, slots=True)
class DashboardRender:
    """Everything one render produces, ready for the UI thread."""

    view: DashboardView
    slicer_values: Mapping[str, tuple[Any, ...]]


# --------------------------------------------------------------- kernel work


def list_dashboards(folder: str | Path) -> list[tuple[str, str]]:
    """Return ``(id, title)`` for every dashboard in a project folder."""

    project = Project.open(folder)
    try:
        return [(item.id, item.title) for item in DashboardStore(project).list()]
    finally:
        project.close()


def render_dashboard(
    folder: str | Path,
    dashboard_id: str,
    selections: Mapping[str, Sequence[Any]],
    parameters: Mapping[str, Any],
) -> DashboardRender:
    """Run one dashboard against its project, opening the project privately.

    Called from a worker thread by the desktop; everything it returns is
    plain data, so the project (and its DuckDB connection) can close here.
    """

    project = Project.open(folder)
    try:
        model = SemanticModelStore(project).get()
        engine = SemanticEngine(project, model)
        dashboard = DashboardStore(project).get(dashboard_id)
        slicer_values = {
            slicer.id: _slicer_choices(engine, slicer) for slicer in dashboard.slicers
        }
        view = DashboardRenderer(engine).render(
            dashboard,
            selections=selections,
            parameters=parameters,
        )
        return DashboardRender(view=view, slicer_values=slicer_values)
    finally:
        project.close()


def _slicer_choices(engine: SemanticEngine, slicer: DashboardSlicer) -> tuple[Any, ...]:
    """Distinct values for a slicer; a broken slicer must not hide the tiles."""

    try:
        payload = engine.dimension_values(slicer.dimension, limit=_FILTER_VALUE_LIMIT)
    except Exception:  # the tiles are still worth showing
        return ()
    return tuple(payload.get("values", ()))


def _format_value(value: Any) -> str:
    if value is None:
        return "–"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.2f}"
    return str(value)


def _svg_pixmap(svg: str) -> QPixmap | None:
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    size = renderer.defaultSize()
    if size.width() <= 0 or size.height() <= 0:
        return None
    image = QImage(size.width(), size.height(), QImage.Format.Format_ARGB32)
    image.fill(0xFFFFFFFF)
    painter = QPainter(image)
    try:
        renderer.render(painter)
    finally:
        painter.end()
    return QPixmap.fromImage(image)


# ------------------------------------------------------------------- widget


class DashboardPanel(QWidget):
    """A project dashboard viewer with slicers, parameters and tiles."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        run_in_background: Runner | None = None,
    ) -> None:
        super().__init__(parent)
        self._runner = run_in_background
        self._folder: Path | None = None
        self._dashboard_id: str | None = None
        self.slicer_widgets: dict[str, QWidget] = {}
        self.parameter_widgets: dict[str, tuple[str, QWidget]] = {}
        self.bookmark_combo: QComboBox | None = None
        self.bookmark_button: QPushButton | None = None
        self.last_view: DashboardView | None = None
        self._filters_built_for: str | None = None
        self._build()

    # -- construction ------------------------------------------------------

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        opener = QHBoxLayout()
        self.open_button = QPushButton("Open project folder…")
        self.open_button.setToolTip(
            "Pick a Data Studio project (created by the web workspace or CLI)"
        )
        self.open_button.clicked.connect(self._choose_folder)
        opener.addWidget(self.open_button)
        self.project_label = QLabel("No project open.")
        self.project_label.setObjectName("pageHint")
        opener.addWidget(self.project_label, 1)
        layout.addLayout(opener)

        picker = QHBoxLayout()
        picker.addWidget(QLabel("Dashboard"))
        self.dashboard_combo = QComboBox()
        self.dashboard_combo.setMinimumWidth(220)
        self.dashboard_combo.currentIndexChanged.connect(self._on_dashboard_changed)
        picker.addWidget(self.dashboard_combo, 1)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setObjectName("primary")
        self.refresh_button.setEnabled(False)
        self.refresh_button.clicked.connect(self.refresh)
        picker.addWidget(self.refresh_button)
        self.report_button = QPushButton("Save report…")
        self.report_button.setToolTip("Write the rendered dashboard to a standalone HTML file")
        self.report_button.setEnabled(False)
        self.report_button.clicked.connect(self._save_report)
        picker.addWidget(self.report_button)
        layout.addLayout(picker)

        self.filters_box = QGroupBox("Filters and parameters")
        self.filters_form = QFormLayout(self.filters_box)
        self.filters_box.setVisible(False)
        layout.addWidget(self.filters_box)

        self.status_label = QLabel("Open a project folder to see its dashboards.")
        self.status_label.setObjectName("pageHint")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.tiles_scroll = QScrollArea()
        self.tiles_scroll.setWidgetResizable(True)
        self.tiles_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.tiles_host = QWidget()
        self.tiles_layout = QVBoxLayout(self.tiles_host)
        self.tiles_layout.setContentsMargins(0, 0, 0, 0)
        self.tiles_layout.setSpacing(12)
        self.tiles_scroll.setWidget(self.tiles_host)
        layout.addWidget(self.tiles_scroll, 1)

    # -- project and dashboard selection -----------------------------------

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Choose a Data Studio project folder"
        )
        if folder:
            self.open_folder(folder)

    def open_folder(self, folder: str | Path) -> None:
        """List a project's dashboards and load the first one."""

        self._folder = Path(folder)
        self.project_label.setText(str(self._folder))
        try:
            dashboards = list_dashboards(self._folder)
        except Exception as exc:  # report, never crash the app
            self.dashboard_combo.blockSignals(True)
            self.dashboard_combo.clear()
            self.dashboard_combo.blockSignals(False)
            self.status_label.setText(f"Could not open that project: {exc}")
            return
        self.dashboard_combo.blockSignals(True)
        self.dashboard_combo.clear()
        for dashboard_id, title in dashboards:
            self.dashboard_combo.addItem(f"{title} ({dashboard_id})", dashboard_id)
        if dashboards:
            self.dashboard_combo.setCurrentIndex(0)
        self.dashboard_combo.blockSignals(False)
        if not dashboards:
            self.status_label.setText(
                "That project has no dashboards yet. Create one in the web "
                "workspace or with: data-studio dashboard add"
            )
            return
        self._slicer_widgets_reset()
        self._load()

    def _slicer_widgets_reset(self) -> None:
        self.slicer_widgets = {}
        self.parameter_widgets = {}
        self.bookmark_combo = None
        self.bookmark_button = None
        self._filters_built_for = None

    def _on_dashboard_changed(self) -> None:
        self._slicer_widgets_reset()
        self._load()

    # -- rendering ---------------------------------------------------------

    def _load(self) -> None:
        dashboard_id = self.dashboard_combo.currentData()
        if self._folder is None or not dashboard_id:
            return
        self._dashboard_id = str(dashboard_id)
        self._render({}, {})

    def refresh(self) -> None:
        """Re-render with the current slicer and parameter choices."""

        if self._folder is None or self._dashboard_id is None:
            return
        self._render(self._collect_selections(), self._collect_parameters())

    def _save_report(self) -> None:
        """Write the current view as a standalone HTML report."""

        if self.last_view is None:
            return
        dashboard = self.last_view.dashboard
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save dashboard report",
            f"dashboard-{dashboard.id}.html",
            "HTML (*.html)",
        )
        if not path:
            return
        try:
            written = write_dashboard_report(self.last_view, path, title=dashboard.title)
        except Exception as exc:  # shown inline
            self._failed(str(exc))
            return
        self.status_label.setText(f"Saved report to {written}.")

    def _render(
        self,
        selections: Mapping[str, Sequence[Any]],
        parameters: Mapping[str, Any],
    ) -> None:
        assert self._folder is not None and self._dashboard_id is not None
        self.refresh_button.setEnabled(False)
        self.status_label.setText("Rendering dashboard…")
        if self._runner is not None:
            self._runner(
                render_dashboard,
                self._folder,
                self._dashboard_id,
                selections,
                parameters,
                on_success=self._show,
                on_failure=self._failed,
                busy_message="Rendering dashboard…",
            )
        else:
            try:
                outcome = render_dashboard(
                    self._folder, self._dashboard_id, selections, parameters
                )
            except Exception as exc:  # shown inline
                self._failed(str(exc))
            else:
                self._show(outcome)

    def _failed(self, message: str) -> None:
        self.refresh_button.setEnabled(True)
        self.status_label.setText(f"Could not render the dashboard: {message}")

    def _show(self, outcome: DashboardRender) -> None:
        self.last_view = outcome.view
        if self._filters_built_for != outcome.view.dashboard.id:
            self._build_filters(outcome.view.dashboard, outcome.slicer_values)
            self._filters_built_for = outcome.view.dashboard.id
        self._show_tiles(outcome.view)
        self.refresh_button.setEnabled(True)
        self.report_button.setEnabled(True)
        count = len(outcome.view.tiles)
        self.status_label.setText(
            f"{count} tile{'s' if count != 1 else ''} rendered at "
            f"{outcome.view.generated_at}."
        )

    # -- filters and parameters -------------------------------------------

    def _build_filters(
        self,
        dashboard: Dashboard,
        slicer_values: Mapping[str, tuple[Any, ...]],
    ) -> None:
        while self.filters_form.count():
            item = self.filters_form.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()
        self._slicer_widgets_reset()

        for slicer in dashboard.slicers:
            widget = self._slicer_widget(slicer, slicer_values.get(slicer.id, ()))
            self.slicer_widgets[slicer.id] = widget
            self.filters_form.addRow(slicer.title or slicer.dimension, widget)

        for parameter in dashboard.parameters:
            widget, kind = self._parameter_widget(parameter)
            self.parameter_widgets[parameter.name] = (kind, widget)
            self.filters_form.addRow(parameter.title or parameter.name, widget)

        if dashboard.bookmarks:
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            self.bookmark_combo = QComboBox()
            for bookmark in dashboard.bookmarks:
                self.bookmark_combo.addItem(bookmark.title, bookmark.id)
            self.bookmark_button = QPushButton("Apply")
            self.bookmark_button.setToolTip("Restore this saved selection")
            self.bookmark_button.clicked.connect(self._apply_bookmark)
            row_layout.addWidget(self.bookmark_combo, 1)
            row_layout.addWidget(self.bookmark_button)
            self.filters_form.addRow("Bookmark", row)

        self.filters_box.setVisible(
            bool(self.slicer_widgets or self.parameter_widgets or dashboard.bookmarks)
        )

    def _apply_bookmark(self) -> None:
        """Restore a saved slicer selection, then re-render."""

        if self.last_view is None or self.bookmark_combo is None:
            return
        bookmark_id = self.bookmark_combo.currentData()
        bookmark = next(
            (
                item
                for item in self.last_view.dashboard.bookmarks
                if item.id == bookmark_id
            ),
            None,
        )
        if bookmark is None:
            return
        for slicer_id, values in bookmark.selections.items():
            widget = self.slicer_widgets.get(slicer_id)
            if widget is None:
                continue
            wanted = [str(value) for value in values]
            if isinstance(widget, QListWidget):
                for index in range(widget.count()):
                    item = widget.item(index)
                    item.setSelected(str(item.text()) in wanted)
            elif isinstance(widget, QComboBox):
                index = widget.findData(values[0]) if values else 0
                if index < 0 and values:
                    index = widget.findText(str(values[0]))
                widget.setCurrentIndex(index if index >= 0 else 0)
        self.refresh()

    def _slicer_widget(
        self, slicer: DashboardSlicer, values: Sequence[Any]
    ) -> QWidget:
        if slicer.multi:
            listing = QListWidget()
            listing.setSelectionMode(
                QAbstractItemView.SelectionMode.ExtendedSelection
            )
            listing.setMaximumHeight(90)
            listing.setToolTip("Ctrl-click to pick several values; none means all")
            for value in values:
                item = QListWidgetItem(str(value))
                item.setData(Qt.ItemDataRole.UserRole, value)
                listing.addItem(item)
            return listing
        combo = QComboBox()
        combo.addItem("(all)", None)
        for value in values:
            combo.addItem(str(value), value)
        return combo

    def _parameter_widget(
        self, parameter: DashboardParameter
    ) -> tuple[QWidget, str]:
        kind = parameter.type
        if kind == "number":
            number = QDoubleSpinBox()
            number.setDecimals(2)
            number.setRange(
                parameter.minimum if parameter.minimum is not None else -1_000_000_000.0,
                parameter.maximum if parameter.maximum is not None else 1_000_000_000.0,
            )
            if parameter.step is not None:
                number.setSingleStep(parameter.step)
            number.setValue(float(parameter.default or 0.0))
            return number, kind
        if kind == "boolean":
            check = QCheckBox()
            check.setChecked(bool(parameter.default))
            return check, kind
        if kind == "choice":
            choice = QComboBox()
            for option in parameter.options:
                choice.addItem(str(option), option)
            if parameter.default is not None:
                index = choice.findData(parameter.default)
                if index >= 0:
                    choice.setCurrentIndex(index)
            return choice, kind
        text = QLineEdit(
            "" if parameter.default is None else str(parameter.default)
        )
        return text, kind

    def _collect_selections(self) -> dict[str, list[Any]]:
        selections: dict[str, list[Any]] = {}
        for slicer_id, widget in self.slicer_widgets.items():
            values: list[Any] = []
            if isinstance(widget, QListWidget):
                values = [
                    item.data(Qt.ItemDataRole.UserRole)
                    for item in widget.selectedItems()
                ]
            elif isinstance(widget, QComboBox):
                data = widget.currentData()
                if data is not None:
                    values = [data]
            if values:
                selections[slicer_id] = values
        return selections

    def _collect_parameters(self) -> dict[str, Any]:
        parameters: dict[str, Any] = {}
        for name, (kind, widget) in self.parameter_widgets.items():
            if kind == "number" and isinstance(widget, QDoubleSpinBox):
                parameters[name] = widget.value()
            elif kind == "boolean" and isinstance(widget, QCheckBox):
                parameters[name] = widget.isChecked()
            elif kind == "choice" and isinstance(widget, QComboBox):
                parameters[name] = widget.currentData()
            elif kind == "text" and isinstance(widget, QLineEdit):
                parameters[name] = widget.text()
        return parameters

    # -- tiles -------------------------------------------------------------

    def _show_tiles(self, view: DashboardView) -> None:
        while self.tiles_layout.count():
            item = self.tiles_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()

        for tile_view in view.tiles:
            card = QFrame()
            card.setObjectName("card")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(14, 12, 14, 12)

            title = QLabel(tile_view.tile.title)
            title.setObjectName("cardTitle")
            card_layout.addWidget(title)
            if tile_view.tile.subtitle:
                subtitle = QLabel(tile_view.tile.subtitle)
                subtitle.setObjectName("pageHint")
                subtitle.setWordWrap(True)
                card_layout.addWidget(subtitle)

            result = tile_view.result
            if tile_view.error:
                error = QLabel(f"Could not render: {tile_view.error}")
                error.setWordWrap(True)
                error.setStyleSheet("color: #b91c1c;")
                card_layout.addWidget(error)
            elif result is not None:
                if tile_view.tile.kind == "kpi":
                    card_layout.addLayout(self._kpi_row(result))
                elif tile_view.tile.kind == "chart" and tile_view.svg:
                    pixmap = _svg_pixmap(tile_view.svg)
                    if pixmap is not None:
                        image = QLabel()
                        image.setPixmap(pixmap)
                        image.setAlignment(Qt.AlignmentFlag.AlignCenter)
                        card_layout.addWidget(image)
                    else:
                        card_layout.addWidget(self._result_table(result))
                else:
                    card_layout.addWidget(self._result_table(result))
                if tile_view.tile.kind == "chart":
                    note = QLabel(f"{result.row_count} row(s)")
                    note.setObjectName("pageHint")
                    card_layout.addWidget(note)

            self.tiles_layout.addWidget(card)
        self.tiles_layout.addStretch(1)

    def _kpi_row(self, result: SemanticResult) -> QHBoxLayout:
        row = result.rows[0] if result.rows else {}
        metrics = QHBoxLayout()
        for column in result.columns:
            box = QVBoxLayout()
            name = QLabel(column.title or column.name)
            name.setObjectName("pageHint")
            value = QLabel(_format_value(row.get(column.name)))
            value.setObjectName("cardTitle")
            box.addWidget(name)
            box.addWidget(value)
            metrics.addLayout(box)
        metrics.addStretch(1)
        return metrics

    def _result_table(self, result: SemanticResult) -> QTableWidget:
        rows = result.rows[:_TABLE_ROW_LIMIT]
        table = QTableWidget(len(rows), len(result.columns))
        table.setHorizontalHeaderLabels(
            [column.title or column.name for column in result.columns]
        )
        table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        table.verticalHeader().setVisible(False)
        for row_index, row in enumerate(rows):
            for column_index, column in enumerate(result.columns):
                table.setItem(
                    row_index,
                    column_index,
                    QTableWidgetItem(_format_value(row.get(column.name))),
                )
        table.resizeColumnsToContents()
        table.setMaximumHeight(320)
        return table


__all__ = ["DashboardPanel", "DashboardRender", "list_dashboards", "render_dashboard"]
