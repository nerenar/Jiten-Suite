"""Dialog for enabling, disabling, and reordering Card Info frequency ranks."""

from __future__ import annotations

from typing import Any, Callable

from aqt.qt import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    Qt,
    QVBoxLayout,
    QWidget,
)

from ..client import MEDIA_TYPE_LABELS, CustomFrequencyList
from ..qt_helpers import hide_unless, qt_enum as _enum, wrap_label as _wrap
from ..settings import DEFAULT_HIDDEN_RANK_MEDIA_TYPES, DEFAULT_MEDIA_RANK_ORDER, normalize_rank_order

_PLAIN_TEXT = _enum(Qt, "TextFormat", "PlainText")
_USER_ROLE = _enum(Qt, "ItemDataRole", "UserRole")
_CHECKED = _enum(Qt, "CheckState", "Checked")
_UNCHECKED = _enum(Qt, "CheckState", "Unchecked")
_FLAG_USER_CHECKABLE = _enum(Qt, "ItemFlag", "ItemIsUserCheckable")
_FLAG_SELECTABLE = _enum(Qt, "ItemFlag", "ItemIsSelectable")
_FLAG_ENABLED = _enum(Qt, "ItemFlag", "ItemIsEnabled")
_FLAG_DRAG = _enum(Qt, "ItemFlag", "ItemIsDragEnabled")
_DRAG_INTERNAL = _enum(QAbstractItemView, "DragDropMode", "InternalMove")
_MOVE_ACTION = _enum(Qt, "DropAction", "MoveAction")
_SEL_SINGLE = _enum(QAbstractItemView, "SelectionMode", "SingleSelection")
_BTN_OK = _enum(QDialogButtonBox, "StandardButton", "Ok")
_BTN_CANCEL = _enum(QDialogButtonBox, "StandardButton", "Cancel")

_DEFAULT_MEDIA_ORDER: tuple[int, ...] = DEFAULT_MEDIA_RANK_ORDER
_ALL_MEDIA_IDS: tuple[int, ...] = _DEFAULT_MEDIA_ORDER
_ITEM_FLAGS = _FLAG_ENABLED | _FLAG_SELECTABLE | _FLAG_USER_CHECKABLE | _FLAG_DRAG


class _RankListWidget(QListWidget):
    """QListWidget that reliably notifies after drag-and-drop reordering."""

    def __init__(self, on_reordered: Callable[[], None], parent: QWidget | None = None):
        super().__init__(parent)
        self._on_reordered = on_reordered

    def dropEvent(self, event: Any) -> None:
        super().dropEvent(event)
        self._on_reordered()


def default_rank_tokens(custom_lists: list[CustomFrequencyList] | None = None) -> list[str]:
    tokens: list[str] = []
    for item in custom_lists or []:
        if item.list_id > 0:
            tokens.append(f"list:{int(item.list_id)}")
    tokens.append("overall")
    for mt in _DEFAULT_MEDIA_ORDER:
        tokens.append(f"media:{int(mt)}")
    return tokens


class FrequencyRanksDialog(QDialog):
    """Lets users choose which frequency ranks appear on Card Info and in what order."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        show_overall: bool,
        show_custom_lists: bool,
        hidden_list_ids: set[int] | list[int],
        hidden_media_types: set[int] | list[int],
        rank_order: list[str],
        loaded_lists: list[CustomFrequencyList] | None = None,
        initial_lists: list[CustomFrequencyList] | None = None,
        has_api_key: bool = False,
        on_fetch_lists: Callable[[bool, Callable[[bool, Any], None]], None] | None = None,
        on_preview: Callable[[bool, list[int], list[int], list[str]], None] | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Customize frequency ranks")
        self.setMinimumSize(460, 420)
        self.resize(500, 480)

        self._show_custom_lists = bool(show_custom_lists)
        self._has_api_key = bool(has_api_key)
        self._on_fetch_lists = on_fetch_lists
        self._on_preview = on_preview
        self._loaded_lists: list[CustomFrequencyList] = list(
            loaded_lists if loaded_lists is not None else (initial_lists or [])
        )
        self._lists_were_loaded = loaded_lists is not None
        self._loading_lists = False
        self._closed = False

        self._show_overall = bool(show_overall)
        self._hidden_list_ids: set[int] = {int(x) for x in hidden_list_ids if int(x) > 0}
        self._hidden_media_types: set[int] = {int(x) for x in hidden_media_types if int(x) in MEDIA_TYPE_LABELS}
        self._rank_order: list[str] = normalize_rank_order(rank_order)
        self._order_customized: bool = bool(self._rank_order)

        # Populated on accept()
        self.result_show_overall: bool = self._show_overall
        self.result_hidden_list_ids: list[int] = sorted(self._hidden_list_ids)
        self.result_hidden_media_types: list[int] = sorted(self._hidden_media_types)
        self.result_rank_order: list[str] = list(self._rank_order)
        self.result_loaded_lists: list[CustomFrequencyList] | None = (
            list(self._loaded_lists) if self._lists_were_loaded else None
        )

        self._build()
        self._populate_list()
        self._update_buttons()

        if self._show_custom_lists and self._has_api_key and not self._lists_were_loaded and self._on_fetch_lists:
            self._fetch_lists(force=False)

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        intro = _wrap("Check which ranks to show on cards. Drag items or use Move up / Move down to set their order.")
        intro.setTextFormat(_PLAIN_TEXT)
        root.addWidget(intro)

        main_row = QHBoxLayout()
        main_row.setSpacing(8)

        self.list_widget = _RankListWidget(self._on_rows_moved)
        self.list_widget.setSelectionMode(_SEL_SINGLE)
        self.list_widget.setDragDropMode(_DRAG_INTERNAL)
        self.list_widget.setDefaultDropAction(_MOVE_ACTION)
        self.list_widget.setAlternatingRowColors(False)
        self.list_widget.currentRowChanged.connect(lambda _row: self._update_buttons())
        self.list_widget.itemChanged.connect(lambda _item: self._emit_preview())
        model = self.list_widget.model()
        if model is not None:
            model.rowsMoved.connect(self._on_rows_moved)
        main_row.addWidget(self.list_widget, 1)

        side = QVBoxLayout()
        side.setSpacing(6)
        self.up_btn = QPushButton("Move up")
        self.up_btn.clicked.connect(lambda: self._move_selected(-1))
        side.addWidget(self.up_btn)

        self.down_btn = QPushButton("Move down")
        self.down_btn.clicked.connect(lambda: self._move_selected(1))
        side.addWidget(self.down_btn)

        side.addSpacing(8)

        self.show_all_btn = QPushButton("Show all")
        self.show_all_btn.clicked.connect(self._show_all)
        side.addWidget(self.show_all_btn)

        self.hide_media_btn = QPushButton("Hide media")
        self.hide_media_btn.setToolTip("Uncheck all individual media-type ranks.")
        self.hide_media_btn.clicked.connect(self._hide_media)
        side.addWidget(self.hide_media_btn)

        self.refresh_btn = QPushButton("Refresh lists")
        self.refresh_btn.setToolTip(
            "Reload your saved custom frequency lists from Jiten."
            if self._has_api_key
            else "Add a Jiten API key to load saved custom frequency lists."
        )
        self.refresh_btn.clicked.connect(lambda: self._fetch_lists(force=True))
        hide_unless(self.refresh_btn, self._show_custom_lists and self._on_fetch_lists is not None)
        side.addWidget(self.refresh_btn)

        side.addStretch(1)

        self.reset_btn = QPushButton("Reset defaults")
        self.reset_btn.clicked.connect(self._reset_defaults)
        side.addWidget(self.reset_btn)

        main_row.addLayout(side)
        root.addLayout(main_row, 1)

        self.status_label = _wrap("")
        self.status_label.setTextFormat(_PLAIN_TEXT)
        self.status_label.setStyleSheet("color: palette(placeholder-text);")
        self.status_label.setVisible(False)
        root.addWidget(self.status_label)

        buttons = QDialogButtonBox(_BTN_OK | _BTN_CANCEL)
        buttons.accepted.connect(self._accept_changes)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _set_status(self, text: str) -> None:
        self.status_label.setText(text)
        self.status_label.setVisible(bool(text))

    def _label_for_token(self, token: str, list_names: dict[int, str]) -> str:
        if token == "overall":
            return "Global"
        if token.startswith("list:"):
            lid = int(token[5:])
            return list_names.get(lid) or f"List #{lid}"
        if token.startswith("media:"):
            mt = int(token[6:])
            return MEDIA_TYPE_LABELS.get(mt, f"Media #{mt}")
        return token

    def _is_checked(self, token: str) -> bool:
        if token == "overall":
            return self._show_overall
        if token.startswith("list:"):
            return int(token[5:]) not in self._hidden_list_ids
        if token.startswith("media:"):
            return int(token[6:]) not in self._hidden_media_types
        return True

    def _visible_tokens(self) -> list[str]:
        active_lists = self._loaded_lists if self._show_custom_lists else []
        list_ids = {int(lst.list_id) for lst in active_lists if lst.list_id > 0}
        defaults = default_rank_tokens(active_lists)
        if not self._rank_order:
            return defaults

        tokens: list[str] = []
        seen: set[str] = set()
        for tok in self._rank_order:
            if tok == "overall":
                pass
            elif tok.startswith("list:"):
                if not self._show_custom_lists or int(tok[5:]) not in list_ids:
                    continue
            elif tok.startswith("media:"):
                if int(tok[6:]) not in MEDIA_TYPE_LABELS:
                    continue
            else:
                continue
            if tok not in seen:
                seen.add(tok)
                tokens.append(tok)
        for tok in defaults:
            if tok not in seen:
                seen.add(tok)
                tokens.append(tok)
        return tokens

    def _populate_list(self, select_token: str = "") -> None:
        list_names = {int(lst.list_id): lst.name for lst in self._loaded_lists if lst.list_id > 0}
        tokens = self._visible_tokens()
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        select_row = -1
        for idx, tok in enumerate(tokens):
            item = QListWidgetItem(self._label_for_token(tok, list_names))
            item.setData(_USER_ROLE, tok)
            item.setFlags(_ITEM_FLAGS)
            item.setCheckState(_CHECKED if self._is_checked(tok) else _UNCHECKED)
            self.list_widget.addItem(item)
            if tok == select_token:
                select_row = idx
        self.list_widget.blockSignals(False)
        if select_row >= 0:
            self.list_widget.setCurrentRow(select_row)
        elif self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(0)

    def _snapshot_ui_state(self) -> list[str]:
        """Captures current check states and visible order from the QListWidget."""
        visible_order: list[str] = []
        for idx in range(self.list_widget.count()):
            item = self.list_widget.item(idx)
            if item is None:
                continue
            tok = str(item.data(_USER_ROLE) or "")
            checked = item.checkState() == _CHECKED
            visible_order.append(tok)
            if tok == "overall":
                self._show_overall = checked
            elif tok.startswith("list:"):
                lid = int(tok[5:])
                if checked:
                    self._hidden_list_ids.discard(lid)
                else:
                    self._hidden_list_ids.add(lid)
            elif tok.startswith("media:"):
                mt = int(tok[6:])
                if checked:
                    self._hidden_media_types.discard(mt)
                else:
                    self._hidden_media_types.add(mt)
        return visible_order

    def _merge_order(self, visible_order: list[str]) -> list[str]:
        """Keep unloaded lists in their saved positions while visible ranks can move."""
        if self._show_custom_lists and self._lists_were_loaded:
            # The widget already contains every current list, including unchecked ones.
            return visible_order
        merged = visible_order.copy()
        for index, token in enumerate(self._rank_order):
            if token.startswith("list:") and token not in merged:
                merged.insert(index, token)
        return merged

    def _compute_current_state(self) -> tuple[bool, list[int], list[int], list[str]]:
        visible_order = self._snapshot_ui_state()
        defaults = default_rank_tokens(self._loaded_lists if self._show_custom_lists else [])
        merged = self._merge_order(visible_order)
        final_order = [] if merged == defaults else normalize_rank_order(merged)
        return (
            self._show_overall,
            sorted(self._hidden_list_ids),
            sorted(self._hidden_media_types),
            final_order,
        )

    def _emit_preview(self) -> None:
        if self._on_preview is None or self._closed:
            return
        self._on_preview(*self._compute_current_state())

    def _on_rows_moved(self, *_args: Any) -> None:
        self._order_customized = True
        self._update_buttons()
        self._emit_preview()

    def _move_selected(self, delta: int) -> None:
        row = self.list_widget.currentRow()
        target = row + delta
        if row < 0 or target < 0 or target >= self.list_widget.count():
            return
        item = self.list_widget.takeItem(row)
        if item is None:
            return
        self.list_widget.insertItem(target, item)
        self.list_widget.setCurrentRow(target)
        self._order_customized = True
        self._update_buttons()
        self._emit_preview()

    def _show_all(self) -> None:
        self.list_widget.blockSignals(True)
        for idx in range(self.list_widget.count()):
            item = self.list_widget.item(idx)
            if item is not None:
                item.setCheckState(_CHECKED)
        self.list_widget.blockSignals(False)
        self._emit_preview()

    def _hide_media(self) -> None:
        self.list_widget.blockSignals(True)
        for idx in range(self.list_widget.count()):
            item = self.list_widget.item(idx)
            if item is not None and str(item.data(_USER_ROLE) or "").startswith("media:"):
                item.setCheckState(_UNCHECKED)
        self.list_widget.blockSignals(False)
        self._emit_preview()

    def _reset_defaults(self) -> None:
        self._show_overall = True
        self._hidden_list_ids.clear()
        self._hidden_media_types = set(DEFAULT_HIDDEN_RANK_MEDIA_TYPES)
        self._rank_order = []
        self._order_customized = False
        self._populate_list()
        self._update_buttons()
        self._emit_preview()

    def _update_buttons(self) -> None:
        row = self.list_widget.currentRow()
        count = self.list_widget.count()
        self.up_btn.setEnabled(row > 0)
        self.down_btn.setEnabled(0 <= row < count - 1)
        self.refresh_btn.setEnabled(self._has_api_key and not self._loading_lists)

    def _fetch_lists(self, *, force: bool) -> None:
        if self._loading_lists or self._on_fetch_lists is None or not self._has_api_key:
            return
        self._loading_lists = True
        if force or not self._loaded_lists:
            self._set_status("Loading saved custom frequency lists…")
        self._update_buttons()

        def done(ok: bool, payload: Any) -> None:
            if self._closed:
                return
            try:
                self._loading_lists = False
                if not ok:
                    msg = str(payload or "Couldn't load custom frequency lists.")
                    if not force and "jiten+" in msg.lower():
                        self._set_status("")
                    else:
                        self._set_status(msg)
                    self._update_buttons()
                    return
                new_lists = list(payload or [])
                same_lists = [(x.list_id, x.name) for x in new_lists] == [
                    (x.list_id, x.name) for x in self._loaded_lists
                ]
                if not same_lists:
                    visible_order = self._snapshot_ui_state()
                    if self._order_customized:
                        self._rank_order = self._merge_order(visible_order)
                    self._loaded_lists = new_lists
                    self._lists_were_loaded = True
                    cur_item = self.list_widget.currentItem()
                    cur_tok = str(cur_item.data(_USER_ROLE) or "") if cur_item is not None else ""
                    self._populate_list(select_token=cur_tok)
                else:
                    self._lists_were_loaded = True
                if not new_lists and force:
                    self._set_status("No saved custom frequency lists found on your Jiten account.")
                else:
                    self._set_status("")
                self._update_buttons()
            except RuntimeError:
                pass

        self._on_fetch_lists(force, done)

    def _accept_changes(self) -> None:
        show_overall, hidden_lists, hidden_media, final_order = self._compute_current_state()
        self.result_show_overall = show_overall
        self.result_hidden_list_ids = hidden_lists
        self.result_hidden_media_types = hidden_media
        self.result_rank_order = final_order
        self.result_loaded_lists = list(self._loaded_lists) if self._lists_were_loaded else None
        self.accept()

    def closeEvent(self, event: Any) -> None:
        self._closed = True
        super().closeEvent(event)

    def reject(self) -> None:
        self._closed = True
        super().reject()
