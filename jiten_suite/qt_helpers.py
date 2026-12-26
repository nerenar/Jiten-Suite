"""Shared PyQt5/PyQt6 compatibility helpers for add-on dialogs and controllers."""

from __future__ import annotations

from typing import Any

from aqt.qt import (
    QComboBox,
    QDesktopServices,
    QFormLayout,
    QKeySequence,
    QLabel,
    QPalette,
    QSizePolicy,
    QStyledItemDelegate,
    Qt,
    QUrl,
    QWidget,
)


def qt_enum(owner: Any, group: str, name: str) -> Any:
    return getattr(getattr(owner, group, owner), name)


_POL_PREFERRED = qt_enum(QSizePolicy, "Policy", "Preferred")
_POL_MINIMUM = qt_enum(QSizePolicy, "Policy", "Minimum")
_ROLE_WINDOW = qt_enum(QPalette, "ColorRole", "Window")


def form_layout(parent: QWidget | None = None) -> QFormLayout:
    """A form that starts at the top left and fills its width. macOS centers forms and keeps fields narrow by default.

    macOS controls reach a few pixels outside their row, so a form that fills its own widget needs a bottom margin
    of at least 4 (8 if the last row is a button), or that row is cut off.
    """
    form = QFormLayout(parent) if parent is not None else QFormLayout()
    form.setFormAlignment(qt_enum(Qt, "AlignmentFlag", "AlignLeft") | qt_enum(Qt, "AlignmentFlag", "AlignTop"))
    form.setFieldGrowthPolicy(qt_enum(QFormLayout, "FieldGrowthPolicy", "AllNonFixedFieldsGrow"))
    return form


def native_shortcut(keys: str) -> str:
    """The shortcut as this system writes it, such as Ctrl+Z or ⌘Z."""
    return QKeySequence(keys).toString(qt_enum(QKeySequence, "SequenceFormat", "NativeText"))


def wrap_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    set_wrapped_policy(label, _POL_PREFERRED, _POL_MINIMUM)
    return label


def set_wrapped_policy(label: QLabel, horizontal: Any, vertical: Any) -> None:
    """Sets a wrapped label's size policy. Without height-for-width, Qt5 cuts off its last lines."""
    policy = QSizePolicy(horizontal, vertical)
    policy.setHeightForWidth(True)
    label.setSizePolicy(policy)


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


def hide_unless(widget: QWidget, condition: Any) -> None:
    """Use this instead of setVisible() while building a window.

    Showing a widget before it's placed in the window opens it as its own window for a moment. On macOS that can
    leave the real window behind Anki's.
    """
    if not condition:
        widget.hide()


def fit_combo(combo: QComboBox) -> QComboBox:
    """Stops long names from widening the box, which squeezes its form label out of view."""
    combo.setSizeAdjustPolicy(qt_enum(QComboBox, "SizeAdjustPolicy", "AdjustToMinimumContentsLengthWithIcon"))
    combo.setMinimumContentsLength(20)
    return limit_list_height(combo)


def limit_list_height(combo: QComboBox) -> QComboBox:
    """Makes a long list scroll. Without the stylesheet, Anki's style ignores the row limit and shows every item."""
    combo.setMaxVisibleItems(12)
    combo.setStyleSheet("QComboBox { combobox-popup: 0; } QComboBox QAbstractItemView::item { padding: 4px 6px; }")
    combo.setItemDelegate(QStyledItemDelegate(combo))  # The default one ignores the padding.
    combo.view().setVerticalScrollBarPolicy(qt_enum(Qt, "ScrollBarPolicy", "ScrollBarAsNeeded"))
    return combo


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
