"""Qt5 and Qt6 compatible preview dialog for updating a linked Anki deck from Jiten."""

from __future__ import annotations

from typing import Any, Callable

from aqt.qt import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSize,
    QSizePolicy,
    Qt,
    QVBoxLayout,
    QWidget,
)

from ..client import DOWNLOAD_TYPE_FULL, ORDER_IMPORT_ORDER, DownloadOptions, build_download_payload
from ..imported_decks import ImportedDeckLink
from ..qt_helpers import (
    fit_dialog_height,
    hide_unless,
    limit_list_height,
    qt_enum as _enum,
    set_wrapped_policy,
    wrap_label,
)
from ..settings import DEFAULT_ORDER, DownloadPreferences
from .field_map import (
    field_map_has_word,
    is_default_jiten_notetype,
    validate_saved_field_map,
)
from .field_map_ui import FieldMappingDialog
from .updater import DeckUpdatePlan, DeckUpdateResult, describe_download_payload

_PLAIN_TEXT = _enum(Qt, "TextFormat", "PlainText")
_DELETE_ON_CLOSE = _enum(Qt, "WidgetAttribute", "WA_DeleteOnClose")
_ADJUST_TO_CONTENTS = _enum(QComboBox, "SizeAdjustPolicy", "AdjustToContents")
_POL_EXPANDING = _enum(QSizePolicy, "Policy", "Expanding")
_POL_FIXED = _enum(QSizePolicy, "Policy", "Fixed")
_POL_PREFERRED = _enum(QSizePolicy, "Policy", "Preferred")
_POL_MAXIMUM = _enum(QSizePolicy, "Policy", "Maximum")
_POL_MINIMUM = _enum(QSizePolicy, "Policy", "Minimum")
_ALIGN_LEFT = _enum(Qt, "AlignmentFlag", "AlignLeft")
_ALIGN_TOP = _enum(Qt, "AlignmentFlag", "AlignTop")
_ITEM_IS_CHECKABLE = _enum(Qt, "ItemFlag", "ItemIsUserCheckable")
_ITEM_IS_ENABLED = _enum(Qt, "ItemFlag", "ItemIsEnabled")
_CHECKED = _enum(Qt, "CheckState", "Checked")
_USER_ROLE = _enum(Qt, "ItemDataRole", "UserRole")
_MSG_YES = _enum(QMessageBox, "StandardButton", "Yes")
_MSG_NO = _enum(QMessageBox, "StandardButton", "No")

MAX_PREVIEW_LINES = 200


class _PreviewBox(QPlainTextEdit):
    """Read-only preview list whose sizeHint tracks the actual content height without blocking user resizing."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._preferred_height = 72
        self.setReadOnly(True)
        self.setMinimumHeight(72)

    def set_preferred_height(self, height: int) -> None:
        h = max(72, int(height))
        self._preferred_height = h
        self.setMinimumHeight(min(h, 96))
        self.updateGeometry()

    def minimumSizeHint(self) -> QSize:
        base = super().minimumSizeHint()
        return QSize(base.width(), min(self._preferred_height, 96))

    def sizeHint(self) -> QSize:
        base = super().sizeHint()
        return QSize(base.width(), self._preferred_height)


def _wrap(text: str, *, can_grow: bool = False) -> QLabel:
    """A wrapped label. Text that may need several lines must be able to grow, or its last lines are cut off."""
    label = wrap_label(text)
    label.setTextFormat(_PLAIN_TEXT)
    label.setAlignment(_ALIGN_LEFT | _ALIGN_TOP)
    set_wrapped_policy(label, _POL_EXPANDING, _POL_MINIMUM if can_grow else _POL_MAXIMUM)
    return label


def _format_preview_lines(plan: DeckUpdatePlan, include_removals: bool) -> str:
    lines: list[str] = []
    if plan.to_add:
        lines.append(f"New notes to add ({len(plan.to_add):,}):")
        for note in plan.to_add[:MAX_PREVIEW_LINES]:
            if note.reading and note.reading != note.word:
                lines.append(f"  + {note.word} ({note.reading})")
            else:
                lines.append(f"  + {note.word or '(blank)'}")
        if len(plan.to_add) > MAX_PREVIEW_LINES:
            lines.append(f"  … and {len(plan.to_add) - MAX_PREVIEW_LINES:,} more")
    if include_removals and plan.to_remove:
        if lines:
            lines.append("")
        lines.append(f"Untouched new notes to remove ({len(plan.to_remove):,}):")
        for item in plan.to_remove[:MAX_PREVIEW_LINES]:
            if item.reading and item.reading != item.word:
                lines.append(f"  - {item.word} ({item.reading})")
            else:
                lines.append(f"  - {item.word or f'Note {item.note_id}'}")
        if len(plan.to_remove) > MAX_PREVIEW_LINES:
            lines.append(f"  … and {len(plan.to_remove) - MAX_PREVIEW_LINES:,} more")
    return "\n".join(lines)


def build_preset_payload(
    preset: str,
    *,
    authenticated: bool,
    prefs: DownloadPreferences,
) -> dict[str, Any]:
    """Builds a Jiten download payload for a manually-linked deck without saved import options."""
    if preset == "importer_prefs":
        opts = DownloadOptions.from_preferences(prefs)
        if opts.order == ORDER_IMPORT_ORDER:
            opts.order = DEFAULT_ORDER
        return build_download_payload(opts, authenticated=authenticated)
    if preset == "full_all":
        opts = DownloadOptions(mode="manual", manual_type=DOWNLOAD_TYPE_FULL)
        return build_download_payload(opts, authenticated=authenticated)
    opts = DownloadOptions(
        mode="manual",
        manual_type=DOWNLOAD_TYPE_FULL,
        exclude_mature_mastered_blacklisted=authenticated,
    )
    return build_download_payload(opts, authenticated=authenticated)


def confirm_unlink(
    parent: QWidget | None,
    link: ImportedDeckLink,
    *,
    coverage_enabled: bool,
    updates_enabled: bool = True,
    in_sync: bool = False,
) -> bool:
    fallback_name = (
        f"Jiten Study Deck #{link.study_deck_id}"
        if link.is_study_deck
        else f"Jiten Deck #{link.jiten_deck_id}"
    )
    deck_name = link.anki_deck_name or fallback_name
    if not updates_enabled:
        in_coverage = coverage_enabled and not link.is_study_deck
        detail = "It will be removed from Jiten Coverage." if in_coverage else ""
    elif link.is_study_deck:
        detail = "Manual updates from this Jiten study deck will no longer appear in the deck menu."
    elif coverage_enabled:
        detail = "It will be removed from Jiten Coverage and deck update checks."
    else:
        detail = "Deck update checks will stop for this deck."
    details = " ".join(filter(None, (detail, "It will stay in Jiten Sync." if in_sync else "")))
    confirm = QDialog(parent)
    confirm.setWindowTitle("Unlink deck from Jiten")
    confirm.setMinimumWidth(380)
    c_layout = QVBoxLayout(confirm)
    c_layout.setContentsMargins(16, 14, 16, 14)
    c_layout.setSpacing(12)
    c_layout.addWidget(
        _wrap(
            f'Unlink "{deck_name}" from Jiten?' + (f"\n\n{details}" if details else ""),
            can_grow=True,
        )
    )
    c_btns = QHBoxLayout()
    c_btns.setSpacing(8)
    c_btns.addStretch(1)
    cancel_btn = QPushButton("Cancel")
    cancel_btn.setDefault(True)
    cancel_btn.clicked.connect(confirm.reject)
    unlink_btn = QPushButton("Unlink")
    unlink_btn.setAutoDefault(False)
    unlink_btn.clicked.connect(confirm.accept)
    c_btns.addWidget(cancel_btn)
    c_btns.addWidget(unlink_btn)
    c_layout.addLayout(c_btns)
    fit_dialog_height(confirm, min_width=380)
    cancel_btn.setFocus()
    accepted_code = _enum(QDialog, "DialogCode", "Accepted")
    res = confirm.exec() if hasattr(confirm, "exec") else confirm.exec_()
    return res == accepted_code


class DeckUpdateDialog(QDialog):
    """Preview-first dialog for pulling new cards (and optionally cleaning removed New cards) from Jiten."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        link: ImportedDeckLink,
        jiten_title: str,
        change_label: str,
        has_update_badge: bool,
        authenticated: bool,
        download_prefs: DownloadPreferences,
        default_remove_unstudied: bool,
        on_check: Callable[
            [dict[str, Any], Callable[[DeckUpdatePlan | None, Exception | None], None]],
            None,
        ],
        on_apply: Callable[
            [
                DeckUpdatePlan,
                bool,
                dict[str, Any],
                Callable[[DeckUpdateResult | None, Exception | None], None],
            ],
            None,
        ],
        on_skip: Callable[[], None],
        on_unlink: Callable[[], tuple[bool, str]] | None = None,
        on_set_ignore: Callable[[bool], None],
        coverage_enabled: bool = True,
        is_in_sync: Callable[[], bool] | None = None,
        notetypes: list[tuple[int, str, list[str]]] | None = None,
        saved_notetype_maps: dict[str, dict[str, str]] | None = None,
        on_set_notetype: Callable[[int | None, dict[str, str]], bool | None] | None = None,
    ):
        super().__init__(parent)
        self._link = link
        self._has_update_badge = bool(has_update_badge)
        self._authenticated = authenticated
        self._download_prefs = download_prefs
        self._on_check = on_check
        self._on_apply = on_apply
        self._on_skip = on_skip
        self._on_unlink = on_unlink
        self._on_set_ignore = on_set_ignore
        self._coverage_enabled = coverage_enabled
        self._is_in_sync = is_in_sync
        self._notetypes: list[tuple[int, str, list[str]]] = list(notetypes or [])
        self._notetype_by_id: dict[int, tuple[str, list[str]]] = {
            mid: (name, fields) for mid, name, fields in self._notetypes
        }
        self._saved_notetype_maps: dict[str, dict[str, str]] = {
            str(k): dict(v) for k, v in (saved_notetype_maps or {}).items()
        }
        self._on_set_notetype = on_set_notetype
        self._selected_notetype_id: int | None = (
            int(link.target_notetype_id) if link.has_custom_notetype and link.target_notetype_id else None
        )
        self._selected_field_map: dict[str, str] = dict(link.field_map) if link.has_custom_notetype else {}
        if self._selected_notetype_id is not None and self._selected_field_map:
            self._saved_notetype_maps.setdefault(str(self._selected_notetype_id), dict(self._selected_field_map))
        self._updating_notetype_ui = False
        self._plan: DeckUpdatePlan | None = None
        self._active_payload: dict[str, Any] | None = dict(link.download_payload) if link.download_payload else None
        self._plans_by_preset: dict[str, tuple[DeckUpdatePlan, dict[str, Any]]] = {}
        self._busy = False
        self._closed = False

        self.setAttribute(_DELETE_ON_CLOSE, True)
        self.setWindowTitle("Update linked Jiten deck")
        self.setMinimumWidth(580)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        fallback_title = (
            f"Jiten Study Deck #{link.study_deck_id}" if link.is_study_deck else f"Jiten Deck #{link.jiten_deck_id}"
        )
        deck_title = link.anki_deck_name or jiten_title or fallback_title
        heading = _wrap(f"Update {deck_title}")
        hfont = heading.font()
        hfont.setBold(True)
        hfont.setPointSize(hfont.pointSize() + 1)
        heading.setFont(hfont)
        layout.addWidget(heading)

        sub_parts: list[str] = []
        if jiten_title and jiten_title != deck_title:
            sub_parts.append(jiten_title)
        if change_label:
            sub_parts.append(change_label)
        if sub_parts:
            sub = _wrap(" · ".join(sub_parts))
            sub.setStyleSheet("color: palette(placeholder-text);")
            layout.addWidget(sub)

        if link.has_saved_options:
            opts_summary = describe_download_payload(link.download_payload)
            if opts_summary:
                opts_lbl = _wrap(f"Options: {opts_summary}")
                opts_lbl.setStyleSheet("color: palette(placeholder-text);")
                layout.addWidget(opts_lbl)

        # Fallback options picker when a linked deck has no saved download payload.
        self._preset_row = QWidget()
        preset_layout = QHBoxLayout(self._preset_row)
        preset_layout.setContentsMargins(0, 0, 0, 0)
        preset_layout.setSpacing(8)
        preset_label = QLabel("Download options:")
        self.preset_combo = QComboBox()
        self.preset_combo.setSizeAdjustPolicy(_ADJUST_TO_CONTENTS)
        self.preset_combo.setSizePolicy(_POL_EXPANDING, _POL_FIXED)
        if authenticated:
            self.preset_combo.addItem("Full deck (exclude known words)", "full_exclude_known")
        self.preset_combo.addItem("Full deck (all words)", "full_all")
        self.preset_combo.addItem("Last used Jiten Import options", "importer_prefs")
        self.preset_combo.setMinimumWidth(self.preset_combo.sizeHint().width() + 16)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        self.check_btn = QPushButton("Check for updates")
        self.check_btn.clicked.connect(self._on_check_clicked)
        preset_layout.addWidget(preset_label)
        preset_layout.addWidget(self.preset_combo, 1)
        preset_layout.addWidget(self.check_btn)
        hide_unless(self._preset_row, not link.has_saved_options)
        layout.addWidget(self._preset_row)

        if not link.has_saved_options:
            hint = _wrap("Linked without saved Jiten Import options. Pick which cards to compare against.")
            hint.setStyleSheet("color: palette(placeholder-text);")
            layout.addWidget(hint)

        self._notetype_row = QWidget()
        nt_outer = QVBoxLayout(self._notetype_row)
        nt_outer.setContentsMargins(0, 0, 0, 0)
        nt_outer.setSpacing(4)
        nt_line = QHBoxLayout()
        nt_line.setContentsMargins(0, 0, 0, 0)
        nt_line.setSpacing(8)
        nt_line.addWidget(QLabel("Note type:"))
        self.notetype_combo = limit_list_height(QComboBox())
        self.notetype_combo.setSizeAdjustPolicy(_ADJUST_TO_CONTENTS)
        self.notetype_combo.setMinimumWidth(160)
        self.notetype_combo.setMaximumWidth(280)
        self.notetype_combo.addItem("Jiten default", None)
        custom_notetypes_shown = 0
        for mid, name, _fields in self._notetypes:
            if is_default_jiten_notetype(name) and mid != self._selected_notetype_id:
                continue
            self.notetype_combo.addItem(name, mid)
            custom_notetypes_shown += 1
        if self._selected_notetype_id is not None and self._selected_notetype_id not in self._notetype_by_id:
            self.notetype_combo.addItem(f"Missing note type (#{self._selected_notetype_id})", self._selected_notetype_id)
            custom_notetypes_shown += 1
        nt_idx = self.notetype_combo.findData(self._selected_notetype_id)
        self.notetype_combo.setCurrentIndex(nt_idx if nt_idx >= 0 else 0)
        self.notetype_combo.currentIndexChanged.connect(self._on_notetype_changed)
        nt_line.addWidget(self.notetype_combo)
        self.map_fields_btn = QPushButton("Map fields…")
        self.map_fields_btn.setAutoDefault(False)
        self.map_fields_btn.setDefault(False)
        self.map_fields_btn.clicked.connect(self._on_map_fields_clicked)
        nt_line.addWidget(self.map_fields_btn)
        nt_line.addStretch(1)
        nt_outer.addLayout(nt_line)
        self.notetype_hint = _wrap("")
        self.notetype_hint.setStyleSheet("color: palette(placeholder-text);")
        nt_outer.addWidget(self.notetype_hint)
        hide_unless(self._notetype_row, self._on_set_notetype is not None and custom_notetypes_shown > 0)
        self._sync_notetype_controls()
        layout.addWidget(self._notetype_row)

        self.status_label = _wrap(
            "Checking Jiten for updates…" if link.has_saved_options else "Click Check for updates to preview changes.",
            can_grow=True,
        )
        layout.addWidget(self.status_label)

        self.preview_box = _PreviewBox()
        self.preview_box.setVisible(False)
        layout.addWidget(self.preview_box, 1)

        self.remove_check = QCheckBox("")
        self.remove_check.setChecked(bool(default_remove_unstudied))
        self.remove_check.setToolTip(
            "Only removes untouched new cards originally imported from Jiten. "
            "This can include words excluded by your import filters. "
            "You can undo this change in Anki."
        )
        self.remove_check.setVisible(False)
        self.remove_check.toggled.connect(self._on_remove_toggled)
        layout.addWidget(self.remove_check)

        self.ignore_check = QCheckBox("Ignore updates for this deck")
        self.ignore_check.setToolTip("Saved immediately.")
        self.ignore_check.setChecked(bool(link.ignore_updates))
        hide_unless(self.ignore_check, link.has_saved_options)
        self.ignore_check.toggled.connect(self._on_ignore_toggled)
        layout.addWidget(self.ignore_check)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.skip_btn = QPushButton("Skip this update")
        self.skip_btn.setToolTip("Dismiss this update notice until Jiten adds more changes to this deck.")
        hide_unless(self.skip_btn, self._has_update_badge and not link.ignore_updates)
        self.skip_btn.clicked.connect(self._on_skip_clicked)
        btn_row.addWidget(self.skip_btn)

        self.retry_btn = QPushButton("Retry")
        self.retry_btn.setVisible(False)
        self.retry_btn.clicked.connect(self._on_retry_clicked)
        btn_row.addWidget(self.retry_btn)

        self.unlink_btn = QPushButton("Unlink…")
        self.unlink_btn.setToolTip("Unlink this deck from Jiten.")
        hide_unless(self.unlink_btn, self._on_unlink is not None)
        self.unlink_btn.clicked.connect(self._on_unlink_clicked)
        btn_row.addWidget(self.unlink_btn)
        btn_row.addStretch(1)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.apply_btn = QPushButton("Update deck")
        self.apply_btn.setDefault(True)
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._on_apply_clicked)
        btn_row.addWidget(self.apply_btn)
        layout.addLayout(btn_row)
        self._fit_size()

        if self._active_payload is not None:
            self._start_check(self._active_payload)

    def _fit_size(self) -> None:
        layout = self.layout()
        if layout is None:
            return
        layout.invalidate()
        layout.activate()
        max_w = 820
        screen = self.screen() if hasattr(self, "screen") else None
        if screen is not None:
            try:
                avail_w = int(screen.availableGeometry().width())
                if avail_w > 0:
                    max_w = max(580, min(max_w, avail_w - 60))
            except Exception:
                pass
        desired_w = max(620, self.width(), self.minimumSizeHint().width(), layout.sizeHint().width())
        target_w = min(desired_w, max_w)
        if layout.hasHeightForWidth():
            target_h = layout.heightForWidth(target_w)
        else:
            target_h = layout.sizeHint().height()
        final_h = max(target_h, layout.minimumSize().height()) + 6
        self.resize(target_w, final_h)

    def _show_problem(self, text: str) -> None:
        """Shows an error, making the window taller if the text needs it. Never shrinks the window."""
        self.status_label.setText(text)
        layout = self.layout()
        layout.invalidate()
        layout.activate()
        needed = layout.heightForWidth(self.width()) + 6
        if needed > self.height():
            self.resize(self.width(), needed)

    def closeEvent(self, event: Any) -> None:
        self._closed = True
        super().closeEvent(event)

    def reject(self) -> None:
        self._closed = True
        super().reject()

    def _sync_notetype_controls(self, *, just_saved: bool = False) -> None:
        mid = self._selected_notetype_id
        if mid is None:
            self.map_fields_btn.setVisible(False)
            if just_saved:
                self.notetype_hint.setText("Saved (Jiten default). Changes apply to newly added cards only.")
                self.notetype_hint.setVisible(True)
            else:
                self.notetype_hint.setVisible(False)
            return
        info = self._notetype_by_id.get(mid)
        if info is None:
            self.map_fields_btn.setVisible(False)
            self.notetype_hint.setText(
                "This custom note type no longer exists in Anki. Pick another note type or Jiten default."
            )
            self.notetype_hint.setVisible(True)
            return
        self.map_fields_btn.setVisible(True)
        count = len(self._selected_field_map)
        noun = "field" if count == 1 else "fields"
        saved_tag = " (saved)" if just_saved else ""
        self.notetype_hint.setText(
            f"{count} {noun} mapped{saved_tag}. Changes apply to newly added cards only."
        )
        self.notetype_hint.setVisible(True)

    def _revert_notetype_combo(self) -> None:
        self._updating_notetype_ui = True
        try:
            idx = self.notetype_combo.findData(self._selected_notetype_id)
            self.notetype_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self._updating_notetype_ui = False

    def _commit_notetype(self, mid: int | None, field_map: dict[str, str]) -> None:
        new_map = dict(field_map) if (mid is not None and field_map) else {}
        if self._on_set_notetype is not None:
            if self._on_set_notetype(mid, dict(new_map)) is False:
                self._revert_notetype_combo()
                return
        self._selected_notetype_id = mid
        self._selected_field_map = new_map
        if mid is not None and self._selected_field_map:
            self._saved_notetype_maps[str(mid)] = dict(self._selected_field_map)
        self._sync_notetype_controls(just_saved=True)
        self._plans_by_preset.clear()
        needs_recheck = self._plan is None or bool(self._plan.to_add) or self._plan.missing_custom_notetype
        if needs_recheck and self._active_payload is not None and not self._busy:
            preset_key = None if self._link.has_saved_options else str(self.preset_combo.currentData() or "")
            self._start_check(self._active_payload, preset_key=preset_key)
        else:
            self._fit_size()

    def _open_field_mapper_for(self, mid: int, initial_map: dict[str, str] | None) -> dict[str, str] | None:
        info = self._notetype_by_id.get(mid)
        if info is None:
            return None
        nt_name, nt_fields = info
        dlg = FieldMappingDialog(
            self,
            notetype_name=nt_name,
            anki_fields=nt_fields,
            initial_map=initial_map,
            for_existing_deck=True,
        )
        if dlg.exec():
            return dict(dlg.result_map)
        return None

    def _on_notetype_changed(self, _index: int = 0) -> None:
        if self._updating_notetype_ui or self._busy:
            return
        chosen = self.notetype_combo.currentData()
        if chosen is None:
            if self._selected_notetype_id is not None:
                self._commit_notetype(None, {})
            return
        mid = int(chosen)
        info = self._notetype_by_id.get(mid)
        if info is None:
            self._revert_notetype_combo()
            return
        _nt_name, nt_fields = info
        raw_existing = (
            self._selected_field_map if mid == self._selected_notetype_id else self._saved_notetype_maps.get(str(mid))
        ) or {}
        cleaned, is_complete = validate_saved_field_map(raw_existing, nt_fields)
        if is_complete:
            self._commit_notetype(mid, cleaned)
            return
        picked = self._open_field_mapper_for(mid, cleaned)
        if picked is not None and field_map_has_word(picked):
            self._commit_notetype(mid, picked)
        else:
            self._revert_notetype_combo()

    def _on_map_fields_clicked(self) -> None:
        if self._busy or self._selected_notetype_id is None:
            return
        picked = self._open_field_mapper_for(self._selected_notetype_id, self._selected_field_map)
        if picked is not None and field_map_has_word(picked):
            self._commit_notetype(self._selected_notetype_id, picked)

    def _on_ignore_toggled(self, checked: bool) -> None:
        self._on_set_ignore(bool(checked))
        if checked:
            self.skip_btn.setVisible(False)
        elif self._has_update_badge and (self._plan is None or self._plan.has_changes):
            self.skip_btn.setVisible(True)

    def _on_retry_clicked(self) -> None:
        if self._busy:
            return
        if self._active_payload is not None:
            preset_key = None if self._link.has_saved_options else str(self.preset_combo.currentData() or "")
            self._start_check(self._active_payload, preset_key=preset_key)

    def _on_remove_toggled(self, _checked: bool) -> None:
        if self._plan is not None:
            self._render_plan(self._plan)

    def _on_preset_changed(self, _index: int = 0) -> None:
        if self._busy or self._link.has_saved_options:
            return
        preset = str(self.preset_combo.currentData() or "")
        cached = self._plans_by_preset.get(preset)
        if cached is not None:
            plan, payload = cached
            self._plan = plan
            self._active_payload = payload
            self._render_plan(plan)
            return
        self._plan = None
        self._active_payload = None
        self.apply_btn.setEnabled(False)
        self.preview_box.clear()
        self.preview_box.setVisible(False)
        self.remove_check.setVisible(False)
        self.status_label.setText("Click Check for updates to preview changes.")

    def _on_check_clicked(self) -> None:
        if self._busy:
            return
        preset = str(self.preset_combo.currentData() or "full_exclude_known")
        try:
            payload = build_preset_payload(
                preset,
                authenticated=self._authenticated,
                prefs=self._download_prefs,
            )
        except Exception as exc:
            self._show_problem(str(exc))
            return
        self._active_payload = payload
        self._start_check(payload, preset_key=preset)

    def _start_check(self, payload: dict[str, Any], *, preset_key: str | None = None) -> None:
        self._busy = True
        self._plan = None
        self.apply_btn.setEnabled(False)
        self.check_btn.setEnabled(False)
        self.preset_combo.setEnabled(False)
        self.notetype_combo.setEnabled(False)
        self.map_fields_btn.setEnabled(False)
        self.unlink_btn.setEnabled(False)
        self.skip_btn.setEnabled(False)
        self.retry_btn.setVisible(False)
        self.preview_box.setVisible(False)
        self.remove_check.setVisible(False)
        self.status_label.setText("Checking for deck updates on Jiten…")

        def done(plan: DeckUpdatePlan | None, error: Exception | None) -> None:
            if self._closed:
                return
            try:
                self._busy = False
                self.check_btn.setEnabled(True)
                self.preset_combo.setEnabled(True)
                self.notetype_combo.setEnabled(True)
                self.map_fields_btn.setEnabled(True)
                self.unlink_btn.setEnabled(True)
                self.skip_btn.setEnabled(True)
                if error is not None:
                    if self._link.has_saved_options:
                        self.retry_btn.setVisible(True)
                    self._show_problem(f"Could not check for updates: {error}")
                    return
                if plan is None:
                    if self._link.has_saved_options:
                        self.retry_btn.setVisible(True)
                    self._show_problem("Could not inspect deck updates.")
                    return
                if preset_key is not None:
                    self._plans_by_preset[preset_key] = (plan, payload)
                self._plan = plan
                self._render_plan(plan)
            except RuntimeError:
                pass

        self._on_check(payload, done)

    def _render_plan(self, plan: DeckUpdatePlan) -> None:
        add_n = len(plan.to_add)
        rem_n = len(plan.to_remove)
        include_rem = bool(rem_n and self.remove_check.isChecked())

        if rem_n:
            noun = "untouched new note" if rem_n == 1 else "untouched new notes"
            self.remove_check.setText(f"Remove {rem_n:,} {noun} no longer included by Jiten")
            self.remove_check.setVisible(True)
        else:
            self.remove_check.setVisible(False)

        if add_n == 0 and rem_n == 0:
            extras: list[str] = []
            if plan.already_present:
                extras.append(f"{plan.already_present:,} already in deck")
            if plan.skipped_deleted:
                c_noun = "note" if plan.skipped_deleted == 1 else "notes"
                extras.append(f"Skipped {plan.skipped_deleted:,} previously deleted {c_noun}")
            suffix = f" ({', '.join(extras)})" if extras else ""
            self.status_label.setText(f"Your Anki deck is already up to date with Jiten.{suffix}")
            self.preview_box.setVisible(False)
            self.apply_btn.setEnabled(False)
            self.skip_btn.setVisible(False)
            self.cancel_btn.setText("Close")
            self._fit_size()
            return

        parts: list[str] = []
        if add_n:
            noun = "new note" if add_n == 1 else "new notes"
            parts.append(f"{add_n:,} {noun} to add")
        if plan.already_present:
            parts.append(f"{plan.already_present:,} already in deck")
        if plan.deck_total_notes > plan.already_present and plan.incoming_total > 0:
            parts.append(f"{plan.deck_total_notes:,} total in Anki deck")
        if plan.skipped_deleted:
            c_noun = "note" if plan.skipped_deleted == 1 else "notes"
            parts.append(f"Skipped {plan.skipped_deleted:,} previously deleted {c_noun}")
        if plan.protected_removed:
            p_noun = "note" if plan.protected_removed == 1 else "notes"
            parts.append(f"{plan.protected_removed:,} studied/edited {p_noun} kept")
        missing_nt = bool(plan.missing_custom_notetype and add_n > 0)
        if missing_nt:
            parts.append("custom note type or mapped fields missing")
        self.status_label.setText(" · ".join(parts) if parts else "Ready to update.")

        preview_text = _format_preview_lines(plan, include_removals=include_rem)
        if preview_text:
            line_count = preview_text.count("\n") + 1
            line_h = max(20, self.preview_box.fontMetrics().lineSpacing())
            desired_h = max(76, min(280, line_count * line_h + 26))
            self.preview_box.setPlainText(preview_text)
            self.preview_box.setVisible(True)
            self.preview_box.set_preferred_height(desired_h)
        else:
            self.preview_box.setVisible(False)

        has_selected_work = (add_n > 0 or include_rem) and not missing_nt
        self.apply_btn.setEnabled(has_selected_work)
        self.cancel_btn.setText("Cancel")
        self._fit_size()

    def _on_skip_clicked(self) -> None:
        if self._busy:
            return
        self._on_skip()
        self._closed = True
        self.reject()

    def _on_unlink_clicked(self) -> None:
        if self._busy or self._on_unlink is None:
            return
        in_sync = self._is_in_sync is not None and self._is_in_sync()
        if not confirm_unlink(self, self._link, coverage_enabled=self._coverage_enabled, in_sync=in_sync):
            return
        ok, message = self._on_unlink()
        if not ok:
            self._show_problem(message)
            return
        self._closed = True
        self.reject()

    def _on_apply_clicked(self) -> None:
        if self._busy or self._plan is None or self._active_payload is None:
            return
        self._busy = True
        self.apply_btn.setEnabled(False)
        self.skip_btn.setEnabled(False)
        self.unlink_btn.setEnabled(False)
        self.cancel_btn.setEnabled(False)
        self.check_btn.setEnabled(False)
        self.notetype_combo.setEnabled(False)
        self.map_fields_btn.setEnabled(False)
        self.remove_check.setEnabled(False)
        self.status_label.setText("Applying deck update…")

        remove_unstudied = bool(self._plan.to_remove and self.remove_check.isChecked())

        def done(result: DeckUpdateResult | None, error: Exception | None) -> None:
            if self._closed:
                return
            try:
                self._busy = False
                self.cancel_btn.setEnabled(True)
                self.unlink_btn.setEnabled(True)
                self.check_btn.setEnabled(True)
                self.notetype_combo.setEnabled(True)
                self.map_fields_btn.setEnabled(True)
                self.remove_check.setEnabled(True)
                if error is not None:
                    self.apply_btn.setEnabled(True)
                    self.skip_btn.setEnabled(True)
                    self._show_problem(f"Update failed: {error}")
                    return
                self._closed = True
                self.accept()
            except RuntimeError:
                pass

        self._on_apply(self._plan, remove_unstudied, self._active_payload, done)


_RATE_LIMIT_PREFIX = "rate_limit:"


def format_rate_limit_error(hint: str = "") -> str:
    return f"{_RATE_LIMIT_PREFIX}{(hint or '').strip()}"


def _rate_limit_hint(err: str | None) -> str | None:
    if err is not None and err.startswith(_RATE_LIMIT_PREFIX):
        return err[len(_RATE_LIMIT_PREFIX) :].strip()
    return None


class UpdateAllDecksDialog(QDialog):
    """Single preview dialog for checking and updating multiple linked Jiten decks at once."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        deck_count: int,
        default_remove_unstudied: bool,
        on_check_all: Callable[
            [
                Callable[[str], None],
                Callable[[list[tuple[ImportedDeckLink, DeckUpdatePlan | None, str | None]]], None],
            ],
            None,
        ],
        on_apply_all: Callable[
            [
                list[tuple[ImportedDeckLink, DeckUpdatePlan]],
                bool,
                Callable[[str | None, Exception | None], None],
            ],
            None,
        ],
        on_skip_all: Callable[[], None],
    ):
        super().__init__(parent)
        self._on_check_all = on_check_all
        self._on_apply_all = on_apply_all
        self._on_skip_all = on_skip_all
        self._plans_by_deck: dict[int, tuple[ImportedDeckLink, DeckUpdatePlan]] = {}
        self._failed_count = 0
        self._rate_limited_count = 0
        self._rate_limit_hint_text = ""
        self._busy = False
        self._closed = False

        self.setAttribute(_DELETE_ON_CLOSE, True)
        self.setWindowTitle("Update linked Jiten decks")
        self.setMinimumWidth(600)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        noun = "deck" if deck_count == 1 else "decks"
        heading = _wrap(f"Update {deck_count} linked Jiten {noun}")
        hfont = heading.font()
        hfont.setBold(True)
        hfont.setPointSize(hfont.pointSize() + 1)
        heading.setFont(hfont)
        layout.addWidget(heading)

        self.status_label = _wrap("Checking linked decks on Jiten…", can_grow=True)
        layout.addWidget(self.status_label)

        self.list_widget = QListWidget()
        self.list_widget.setMinimumHeight(200)
        self.list_widget.itemChanged.connect(self._sync_selection_state)
        layout.addWidget(self.list_widget, 1)

        self.remove_check = QCheckBox("")
        self.remove_check.setChecked(bool(default_remove_unstudied))
        self.remove_check.setToolTip(
            "Only removes untouched new cards originally imported from Jiten. "
            "This can include words excluded by your import filters. "
            "You can undo this change in Anki."
        )
        self.remove_check.setVisible(False)
        self.remove_check.toggled.connect(self._on_remove_toggled)
        layout.addWidget(self.remove_check)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.skip_all_btn = QPushButton("Skip all")
        self.skip_all_btn.setToolTip("Dismiss update notices for all of these decks until Jiten changes them again.")
        self.skip_all_btn.clicked.connect(self._on_skip_all_clicked)
        btn_row.addWidget(self.skip_all_btn)
        btn_row.addStretch(1)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.apply_btn = QPushButton("Update selected")
        self.apply_btn.setDefault(True)
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._on_apply_clicked)
        btn_row.addWidget(self.apply_btn)
        layout.addLayout(btn_row)

        self.resize(620, 420)
        self._start_check()

    def closeEvent(self, event: Any) -> None:
        self._closed = True
        super().closeEvent(event)

    def reject(self) -> None:
        self._closed = True
        super().reject()

    def _on_remove_toggled(self, _checked: bool) -> None:
        self._sync_selection_state()

    def _start_check(self) -> None:
        self._busy = True
        self.apply_btn.setEnabled(False)
        self.skip_all_btn.setEnabled(False)
        self.list_widget.clear()
        self._plans_by_deck.clear()

        def on_progress(text: str) -> None:
            if self._closed:
                return
            try:
                self.status_label.setText(text)
            except RuntimeError:
                pass

        def on_done(results: list[tuple[ImportedDeckLink, DeckUpdatePlan | None, str | None]]) -> None:
            if self._closed:
                return
            try:
                self._busy = False
                self.skip_all_btn.setEnabled(True)
                self._populate(results)
            except RuntimeError:
                pass

        self._on_check_all(on_progress, on_done)

    def _format_deck_row_text(self, link: ImportedDeckLink, plan: DeckUpdatePlan, include_rem: bool) -> str:
        name = link.anki_deck_name or f"Jiten Deck #{link.jiten_deck_id}"
        parts: list[str] = []
        if plan.to_add:
            parts.append(f"+{len(plan.to_add):,} new")
        if include_rem and plan.to_remove:
            parts.append(f"-{len(plan.to_remove):,} untouched")
        if not parts:
            return f"{name}  (no changes selected)"
        return f"{name}  ({', '.join(parts)})"

    def _populate(self, results: list[tuple[ImportedDeckLink, DeckUpdatePlan | None, str | None]]) -> None:
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        self._plans_by_deck.clear()

        actionable = 0
        failed = 0
        rate_limited = 0
        rate_limit_hint = ""
        include_rem = bool(self.remove_check.isChecked())
        for link, plan, err in results:
            name = link.anki_deck_name or f"Jiten Deck #{link.jiten_deck_id}"
            item = QListWidgetItem()
            rl_hint = _rate_limit_hint(err)
            if rl_hint is not None:
                item.setText(f"{name}  (not checked: Jiten rate limit)")
                item.setFlags(item.flags() & ~_ITEM_IS_ENABLED)
                rate_limited += 1
                if rl_hint and not rate_limit_hint:
                    rate_limit_hint = rl_hint
            elif err is not None:
                item.setText(f"{name}  (failed: {err})")
                item.setFlags(item.flags() & ~_ITEM_IS_ENABLED)
                failed += 1
            elif plan is None or not plan.has_changes:
                item.setText(f"{name}  (already up to date)")
                item.setFlags(item.flags() & ~_ITEM_IS_ENABLED)
            else:
                item.setText(self._format_deck_row_text(link, plan, include_rem))
                item.setFlags(item.flags() | _ITEM_IS_CHECKABLE | _ITEM_IS_ENABLED)
                item.setCheckState(_CHECKED)
                item.setData(_USER_ROLE, int(link.anki_deck_id))
                self._plans_by_deck[int(link.anki_deck_id)] = (link, plan)
                actionable += 1
            self.list_widget.addItem(item)

        self._failed_count = failed
        self._rate_limited_count = rate_limited
        self._rate_limit_hint_text = rate_limit_hint

        self.list_widget.blockSignals(False)
        if actionable == 0:
            if failed == 0 and rate_limited == 0:
                self.status_label.setText("All decks are up to date.")
            elif rate_limited == 0:
                if failed >= len(results):
                    self.status_label.setText("Couldn't check any decks for updates.")
                else:
                    noun = "deck" if failed == 1 else "decks"
                    self.status_label.setText(f"No updates found. {failed:,} {noun} couldn't be checked.")
            else:
                hint = (self._rate_limit_hint_text or "run Update all again in ~1 min").rstrip(".")
                if failed + rate_limited >= len(results):
                    if failed == 0:
                        if hint.startswith("run "):
                            self.status_label.setText(f"Paused at Jiten's rate limit ({hint}).")
                        else:
                            self.status_label.setText(self._rate_limit_hint_text or f"Paused at Jiten's rate limit ({hint}).")
                    else:
                        noun = "deck" if rate_limited == 1 else "decks"
                        self.status_label.setText(
                            f"Couldn't check any decks ({rate_limited:,} {noun} skipped by Jiten's rate limit)."
                        )
                else:
                    noun = "deck" if rate_limited == 1 else "decks"
                    msg = f"No updates found in checked decks. {rate_limited:,} {noun} not checked due to Jiten's rate limit ({hint})."
                    if failed:
                        f_noun = "deck" if failed == 1 else "decks"
                        msg += f" {failed:,} {f_noun} couldn't be checked."
                    self.status_label.setText(msg)
            self.skip_all_btn.setVisible(False)
            self.cancel_btn.setText("Close")
        self._sync_selection_state()

    def _on_skip_all_clicked(self) -> None:
        if self._busy:
            return
        self._on_skip_all()
        self._closed = True
        self.reject()

    def _selected_entries(self) -> list[tuple[ImportedDeckLink, DeckUpdatePlan]]:
        chosen: list[tuple[ImportedDeckLink, DeckUpdatePlan]] = []
        for idx in range(self.list_widget.count()):
            item = self.list_widget.item(idx)
            if item is None or item.checkState() != _CHECKED:
                continue
            did = item.data(_USER_ROLE)
            if did in self._plans_by_deck:
                chosen.append(self._plans_by_deck[did])
        return chosen

    def _sync_selection_state(self, _item: Any = None) -> None:
        if self._busy:
            return
        include_rem_flag = bool(self.remove_check.isChecked())
        self.list_widget.blockSignals(True)
        for idx in range(self.list_widget.count()):
            item = self.list_widget.item(idx)
            if item is None:
                continue
            did = item.data(_USER_ROLE)
            if did in self._plans_by_deck:
                link, plan = self._plans_by_deck[did]
                item.setText(self._format_deck_row_text(link, plan, include_rem_flag))
        self.list_widget.blockSignals(False)

        selected = self._selected_entries()
        total_add = sum(len(plan.to_add) for _, plan in selected)
        total_rem = sum(len(plan.to_remove) for _, plan in selected)
        include_rem = bool(total_rem and include_rem_flag)

        if total_rem:
            noun = "untouched new note" if total_rem == 1 else "untouched new notes"
            self.remove_check.setText(f"Remove {total_rem:,} {noun} no longer included by Jiten")
            self.remove_check.setVisible(True)
        else:
            self.remove_check.setVisible(False)

        if self._plans_by_deck:
            parts: list[str] = []
            if total_add:
                noun = "new note" if total_add == 1 else "new notes"
                parts.append(f"{total_add:,} {noun} to add")
            if include_rem:
                noun = "untouched new note" if total_rem == 1 else "untouched new notes"
                parts.append(f"{total_rem:,} {noun} to remove")
            if parts:
                deck_word = "deck" if len(selected) == 1 else "decks"
                summary = f"{len(selected)} {deck_word} selected: {' · '.join(parts)}"
                if self._rate_limited_count:
                    hint = (self._rate_limit_hint_text or "run Update all again in ~1 min").rstrip(".")
                    summary += f" · {self._rate_limited_count:,} not checked due to Jiten's rate limit ({hint})"
                self.status_label.setText(summary)
            else:
                if self._rate_limited_count:
                    hint = (self._rate_limit_hint_text or "run Update all again in ~1 min").rstrip(".")
                    self.status_label.setText(
                        f"Select at least one deck with changes to update. "
                        f"{self._rate_limited_count:,} not checked due to Jiten's rate limit ({hint})."
                    )
                else:
                    self.status_label.setText("Select at least one deck with changes to update.")

        can_apply = bool(selected) and (total_add > 0 or include_rem)
        self.apply_btn.setEnabled(can_apply)
        if selected:
            deck_word = "deck" if len(selected) == 1 else "decks"
            self.apply_btn.setText(f"Update {len(selected)} {deck_word}")
        else:
            self.apply_btn.setText("Update selected")

    def _on_apply_clicked(self) -> None:
        if self._busy:
            return
        selected = self._selected_entries()
        if not selected:
            return
        remove_unstudied = bool(self.remove_check.isVisible() and self.remove_check.isChecked())
        self._busy = True
        self.apply_btn.setEnabled(False)
        self.skip_all_btn.setEnabled(False)
        self.cancel_btn.setEnabled(False)
        self.remove_check.setEnabled(False)
        self.list_widget.setEnabled(False)
        deck_word = "deck" if len(selected) == 1 else "decks"
        self.status_label.setText(f"Updating {len(selected)} {deck_word}…")

        def done(_summary: str | None, error: Exception | None) -> None:
            if self._closed:
                return
            try:
                self._busy = False
                self.cancel_btn.setEnabled(True)
                self.skip_all_btn.setEnabled(True)
                self.remove_check.setEnabled(True)
                self.list_widget.setEnabled(True)
                if error is not None:
                    self.apply_btn.setEnabled(True)
                    self.status_label.setText(f"Update failed: {error}")
                    return
                self._closed = True
                self.accept()
            except RuntimeError:
                pass

        self._on_apply_all(selected, remove_unstudied, done)
