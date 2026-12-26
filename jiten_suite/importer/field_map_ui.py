"""Custom Anki note type field mapping dialog and helpers for Jiten Deck Importer."""

from __future__ import annotations

from aqt.qt import (
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    Qt,
    QVBoxLayout,
    QWidget,
)

from ..qt_helpers import fit_dialog_height, qt_enum, set_wrapped_policy, status_color, wrap_label
from .field_map import (
    JITEN_APKG_FIELD_EXAMPLES,
    JITEN_APKG_FIELDS,
    clean_field_map_for_notetype,
    field_map_has_word,
)

_NO_FRAME = qt_enum(QFrame, "Shape", "NoFrame")
_ADJUST_TO_CONTENTS = qt_enum(QComboBox, "SizeAdjustPolicy", "AdjustToContents")
_PLAIN_TEXT = qt_enum(Qt, "TextFormat", "PlainText")
_POL_EXPANDING = qt_enum(QSizePolicy, "Policy", "Expanding")
_POL_FIXED = qt_enum(QSizePolicy, "Policy", "Fixed")
_POL_MINIMUM = qt_enum(QSizePolicy, "Policy", "Minimum")
_POL_PREFERRED = qt_enum(QSizePolicy, "Policy", "Preferred")
_POL_MAXIMUM = qt_enum(QSizePolicy, "Policy", "Maximum")


class FieldMappingDialog(QDialog):
    """Modal dialog for mapping Jiten .apkg fields into a chosen Anki note type."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        notetype_name: str,
        anki_fields: list[str],
        initial_map: dict[str, str] | None = None,
        for_existing_deck: bool = False,
    ):
        super().__init__(parent)
        self._anki_fields = list(anki_fields)
        self._combos: dict[str, QComboBox] = {}
        self._previews: dict[str, QLabel] = {}
        self.result_map: dict[str, str] = {}

        self.setWindowTitle(f"Map Jiten fields: {notetype_name}")
        self.setMinimumWidth(680)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        intro = wrap_label(
            f'Choose which Jiten fields to copy into each field of "{notetype_name}".'
        )
        set_wrapped_policy(intro, _POL_PREFERRED, _POL_MAXIMUM)
        layout.addWidget(intro)

        if for_existing_deck:
            note = wrap_label("Changes apply to newly added cards only.")
            set_wrapped_policy(note, _POL_PREFERRED, _POL_MAXIMUM)
            note.setStyleSheet("color: palette(placeholder-text);")
            layout.addWidget(note)

        form_host = QWidget()
        form = QGridLayout(form_host)
        form.setContentsMargins(2, 4, 2, 4)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
        form.setColumnStretch(1, 1)

        cleaned = clean_field_map_for_notetype(initial_map, self._anki_fields)
        for row_idx, field_name in enumerate(self._anki_fields):
            combo = QComboBox()
            combo.setSizeAdjustPolicy(_ADJUST_TO_CONTENTS)
            combo.setMaxVisibleItems(len(JITEN_APKG_FIELDS))
            combo.setSizePolicy(_POL_EXPANDING, _POL_FIXED)
            for jiten_key, label in JITEN_APKG_FIELDS:
                combo.addItem(label, jiten_key)
            chosen = cleaned.get(field_name, "")
            idx = combo.findData(chosen)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.currentIndexChanged.connect(self._update_validation)
            self._combos[field_name] = combo

            preview = QLabel("")
            preview.setTextFormat(_PLAIN_TEXT)
            preview.setStyleSheet("color: palette(placeholder-text);")
            preview.setMinimumWidth(210)
            preview.setMaximumWidth(260)
            self._previews[field_name] = preview

            form.addWidget(QLabel(f"{field_name}:"), row_idx, 0)
            form.addWidget(combo, row_idx, 1)
            form.addWidget(preview, row_idx, 2)

        form.activate()
        if form_host.sizeHint().height() > 420:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(_NO_FRAME)
            scroll.setWidget(form_host)
            scroll.setFixedHeight(420)
            layout.addWidget(scroll)
        else:
            form_host.setSizePolicy(_POL_EXPANDING, _POL_FIXED)
            layout.addWidget(form_host)

        self.status_label = wrap_label("")
        set_wrapped_policy(self.status_label, _POL_PREFERRED, _POL_MAXIMUM)
        layout.addWidget(self.status_label)
        layout.addStretch(1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.clear_btn = QPushButton("Clear all")
        self.clear_btn.setAutoDefault(False)
        self.clear_btn.setDefault(False)
        self.clear_btn.clicked.connect(self._on_clear_all)
        btn_row.addWidget(self.clear_btn)
        btn_row.addStretch(1)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.setDefault(False)
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.save_btn = QPushButton("Save")
        self.save_btn.setAutoDefault(False)
        self.save_btn.setDefault(False)
        self.save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(self.save_btn)
        layout.addLayout(btn_row)

        self._show_missing_error = False
        self._ready = False
        self._update_validation()
        fit_dialog_height(self, min_width=680, max_width=820)
        self._ready = True

    def _refit_height(self) -> None:
        if not self._ready:
            return
        layout = self.layout()
        if layout is None:
            return
        layout.invalidate()
        layout.activate()
        width = max(680, self.width())
        h_for_w = layout.heightForWidth(width) if layout.hasHeightForWidth() else 0
        target_h = max(h_for_w, layout.minimumSize().height()) + 8
        self.setMinimumHeight(target_h)
        self.resize(width, target_h)
        self.update()

    def current_map(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for field_name, combo in self._combos.items():
            val = str(combo.currentData() or "").strip()
            if val:
                out[field_name] = val
        return out

    def _on_clear_all(self) -> None:
        self._show_missing_error = False
        for combo in self._combos.values():
            combo.setCurrentIndex(0)
        self._update_validation()

    def _refresh_previews(self) -> None:
        for field_name, combo in self._combos.items():
            preview = self._previews.get(field_name)
            if preview is None:
                continue
            jiten_key = str(combo.currentData() or "").strip()
            sample = JITEN_APKG_FIELD_EXAMPLES.get(jiten_key)
            if sample is None:
                preview.setText("")
                preview.setToolTip("")
            else:
                short, tip = sample
                preview.setText(short)
                preview.setToolTip(f"Example: {tip}")

    def _update_validation(self) -> None:
        self._refresh_previews()
        was_state = (self.status_label.isVisible(), self.status_label.text())
        mapping = self.current_map()
        has_word = field_map_has_word(mapping)
        if not has_word:
            if self._show_missing_error:
                self.status_label.setStyleSheet(f"color: {status_color(self, 'error')};")
                self.status_label.setText(
                    "Map at least one field to Word (Expression) or Word with furigana (ExpressionFurigana) before saving."
                )
                self.status_label.setVisible(True)
            else:
                self.status_label.setText("")
                self.status_label.setVisible(False)
            if (self.status_label.isVisible(), self.status_label.text()) != was_state:
                self._refit_height()
            return
        self._show_missing_error = False
        first_field = self._anki_fields[0] if self._anki_fields else ""
        if first_field and first_field not in mapping:
            self.status_label.setStyleSheet("color: palette(placeholder-text);")
            self.status_label.setText(
                f"Note: the first field (\"{first_field}\") is blank, so Anki's Browser may show blank entries."
            )
            self.status_label.setVisible(True)
        else:
            self.status_label.setText("")
            self.status_label.setVisible(False)
        if (self.status_label.isVisible(), self.status_label.text()) != was_state:
            self._refit_height()

    def _on_save(self) -> None:
        mapping = self.current_map()
        if not field_map_has_word(mapping):
            self._show_missing_error = True
            self._update_validation()
            return
        self.result_map = mapping
        self.accept()
