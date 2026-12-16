"""Shared PyQt5/PyQt6 compatibility helpers for add-on dialogs and controllers."""

from __future__ import annotations

from typing import Any

from aqt.qt import QDesktopServices, QFormLayout, QLabel, QPalette, QSizePolicy, QUrl, QWidget


def qt_enum(owner: Any, group: str, name: str) -> Any:
    return getattr(getattr(owner, group, owner), name)


_POL_PREFERRED = qt_enum(QSizePolicy, "Policy", "Preferred")
_POL_MINIMUM = qt_enum(QSizePolicy, "Policy", "Minimum")
_ROLE_WINDOW = qt_enum(QPalette, "ColorRole", "Window")


def wrap_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setSizePolicy(_POL_PREFERRED, _POL_MINIMUM)
    return label


def fit_dialog_height(dialog: Any, min_width: int = 380, max_width: int = 480) -> None:
    """Sizes a dialog to fit wrapped QLabel text without vertical clipping."""
    layout = dialog.layout()
    if layout is None:
        return
    layout.invalidate()
    layout.activate()
    natural_w = max(min_width, dialog.minimumWidth(), layout.minimumSize().width())
    target_w = min(max(natural_w, min_width), max(max_width, natural_w))
    h_for_w = layout.heightForWidth(target_w) if layout.hasHeightForWidth() else 0
    target_h = max(h_for_w, layout.minimumSize().height()) + 8
    dialog.setMinimumSize(target_w, target_h)
    dialog.resize(target_w, target_h)


def status_color(widget: QWidget, kind: str) -> str:
    dark = widget.palette().color(_ROLE_WINDOW).lightness() < 128
    if kind == "error":
        return "#f87171" if dark else "#c0392b"
    if kind == "warn":
        return "#fbbf24" if dark else "#b7791f"
    if kind == "ok":
        return "#4ade80" if dark else "#27ae60"
    return ""


def set_form_row_visible(form: QFormLayout, label: QWidget, field: QWidget, visible: bool) -> None:
    if hasattr(form, "setRowVisible"):
        form.setRowVisible(field, visible)
    else:
        label.setVisible(visible)
        field.setVisible(visible)


def open_url_safely(url: str) -> bool:
    if isinstance(url, str) and url.startswith(("https://", "http://")):
        QDesktopServices.openUrl(QUrl(url))
        return True
    return False
