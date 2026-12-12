"""Static accessibility checks for the workspace HTML.

These are structural invariants (names, labelling, live regions), not a substitute
for a manual screen-reader pass - but they catch the regressions that are easy to
introduce when adding controls.
"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path

import pytest

WORKSPACE = Path(__file__).resolve().parent.parent / "data_studio" / "api" / "static" / "index.html"


class WorkspaceAudit(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: dict[str, int] = {}
        self.label_targets: list[str] = []
        self.controls: list[dict[str, str | None]] = []
        self.buttons: list[dict[str, object]] = []
        self.dialogs: list[dict[str, str | None]] = []
        self.svgs: list[dict[str, str | None]] = []
        self.live_regions: list[dict[str, str | None]] = []
        self.html_attributes: dict[str, str | None] = {}
        self.skip_targets: list[str] = []
        self._label_depth = 0
        self.wrapped_controls: set[str] = set()
        self._button_text: list[str] | None = None
        self._button_entry: dict[str, object] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if values.get("id"):
            self.ids[values["id"]] = self.ids.get(values["id"], 0) + 1
        if tag == "html":
            self.html_attributes = values
        if tag == "label":
            self._label_depth += 1
            if values.get("for"):
                self.label_targets.append(values["for"])
        if tag in {"input", "select", "textarea"}:
            entry = {
                "tag": tag,
                "id": values.get("id"),
                "type": values.get("type"),
                "aria-label": values.get("aria-label"),
                "aria-labelledby": values.get("aria-labelledby"),
            }
            if self._label_depth and values.get("id"):
                self.wrapped_controls.add(values["id"])
            self.controls.append(entry)
        if tag == "button":
            self._button_text = []
            self._button_entry = dict(values)
        if tag == "dialog":
            self.dialogs.append(values)
        if tag == "svg":
            self.svgs.append(values)
        if tag == "a" and (values.get("href") or "").startswith("#"):
            self.skip_targets.append(values["href"][1:])
        if values.get("aria-live"):
            self.live_regions.append(values)

    def handle_endtag(self, tag: str) -> None:
        if tag == "label":
            self._label_depth -= 1
        if tag == "button" and self._button_entry is not None:
            text = "".join(self._button_text or []).strip()
            self.buttons.append({**self._button_entry, "text": text})
            self._button_entry = None
            self._button_text = None

    def handle_data(self, data: str) -> None:
        if self._button_text is not None:
            self._button_text.append(data)


@pytest.fixture(scope="module")
def audit() -> WorkspaceAudit:
    parser = WorkspaceAudit()
    parser.feed(WORKSPACE.read_text(encoding="utf-8"))
    return parser


def test_ids_are_unique(audit: WorkspaceAudit) -> None:
    duplicates = {key: value for key, value in audit.ids.items() if value > 1}
    assert duplicates == {}


def test_document_declares_language(audit: WorkspaceAudit) -> None:
    assert audit.html_attributes.get("lang") == "en"


def test_controls_have_accessible_names(audit: WorkspaceAudit) -> None:
    unlabelled = []
    for control in audit.controls:
        if control["type"] == "hidden":
            continue
        identified = control["id"] and (
            control["id"] in audit.label_targets
            or control["id"] in audit.wrapped_controls
        )
        if not identified and not control["aria-label"] and not control["aria-labelledby"]:
            unlabelled.append(control)
    assert unlabelled == []


def test_label_targets_exist(audit: WorkspaceAudit) -> None:
    missing = [target for target in audit.label_targets if target not in audit.ids]
    assert missing == []


def test_buttons_have_accessible_names(audit: WorkspaceAudit) -> None:
    unnamed = [
        button
        for button in audit.buttons
        if not button["text"] and not button.get("aria-label")
    ]
    assert unnamed == []


def test_dialogs_are_labelled_modals(audit: WorkspaceAudit) -> None:
    assert audit.dialogs
    for dialog in audit.dialogs:
        assert dialog.get("aria-modal") == "true"
        labelled = dialog.get("aria-labelledby")
        assert labelled and labelled in audit.ids, dialog


def test_icons_are_decorative(audit: WorkspaceAudit) -> None:
    assert audit.svgs
    assert all(svg.get("aria-hidden") == "true" for svg in audit.svgs)


def test_live_regions_and_skip_link(audit: WorkspaceAudit) -> None:
    assert any(region.get("id") == "toasts" for region in audit.live_regions)
    assert "mainContent" in audit.skip_targets
    assert "mainContent" in audit.ids
