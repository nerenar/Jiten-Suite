"""Qt5 and Qt6 compatible dialogs for suspending known cards and reordering new cards."""

from __future__ import annotations

import time
from typing import Any, Callable

from aqt.qt import (
    QAction,
    QCheckBox,
    QComboBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListView,
    QListWidget,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    Qt,
    QTimer,
    QVBoxLayout,
    QWidget,
)

from ..client import MEDIA_TYPE_LABELS, CustomFrequencyList
from ..qt_helpers import fit_combo, form_layout, qt_enum as _enum, set_form_row_visible, wrap_label
from ..settings import DeckToolsSettings
from .frequency import RepositionPlan, RepositionResult
from .sentence_order import SentenceProgress, reasons_text
from .suspend import (
    CATEGORY_LABELS,
    CATEGORY_ORDER,
    RevertResult,
    SuspendApplyResult,
    SuspendPlan,
)

_PLAIN_TEXT = _enum(Qt, "TextFormat", "PlainText")
_DELETE_ON_CLOSE = _enum(Qt, "WidgetAttribute", "WA_DeleteOnClose")
_MSG_YES = _enum(QMessageBox, "StandardButton", "Yes")

MAX_PREVIEW_ROWS = 500
MAX_REORDER_ROWS = 5_000  # Enough for the unsorted cards at the end to show in almost any deck.
MAX_PREVIEW_SENTENCE = 40
SORT_FREQUENCY = "frequency"
SORT_SENTENCE = "sentence"
_SORT_HINTS = {
    SORT_FREQUENCY: "Most common words first. Unmatched cards stay at the end.",
    SORT_SENTENCE: (
        "Fewest unknown words first, counting words from earlier cards as known. "
        "Your sentences are sent to Jiten, so sync your latest reviews there first."
    ),
}


def _wrap(text: str) -> QLabel:
    label = wrap_label(text)
    label.setTextFormat(_PLAIN_TEXT)
    return label


def _deck_has_subdecks(decks: list[tuple[int, str]], deck_id: int | None) -> bool:
    if deck_id is None:
        return False
    selected_name = next((name for did, name in decks if did == deck_id), "")
    if not selected_name:
        return False
    prefix = f"{selected_name}::"
    return any(name.startswith(prefix) for _did, name in decks)


def _format_batch_time(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (OSError, ValueError):
        return ""


class SuspendKnownDialog(QDialog):
    """Preview-first dialog to suspend unreviewed New cards already known on Jiten."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        decks: list[tuple[int, str]],
        defaults: DeckToolsSettings,
        initial_deck_id: int | None = None,
        auto_scan: bool = False,
        on_scan: Callable[
            [int, bool, bool, bool, bool, bool, Callable[[bool, Any], None]],
            None,
        ],
        on_apply: Callable[[SuspendPlan, bool], SuspendApplyResult],
        get_batches: Callable[[], list[dict]],
        on_revert: Callable[[int], RevertResult],
        get_tagged_counts: Callable[[], tuple[int, int]] | None = None,
        on_unsuspend_all: Callable[[], RevertResult] | None = None,
    ):
        super().__init__(parent)
        self._decks = decks
        self._defaults = defaults
        self._on_scan = on_scan
        self._on_apply = on_apply
        self._get_batches = get_batches
        self._on_revert = on_revert
        self._get_tagged_counts = get_tagged_counts
        self._on_unsuspend_all = on_unsuspend_all

        self._plan: SuspendPlan | None = None
        self._scanning = False
        self._request_gen = 0
        self._force_closing = False

        self.setWindowTitle("Suspend cards already known on Jiten")
        self.setMinimumWidth(520)
        self.resize(580, 520)
        self.setAttribute(_DELETE_ON_CLOSE, True)

        self._build(initial_deck_id)
        self._refresh_revert_menu()

        if auto_scan and self._current_deck_id() is not None:
            self._scan_clicked()

    def _build(self, initial_deck_id: int | None) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        intro = _wrap("Suspend new cards in a deck for words you already know on Jiten.")
        root.addWidget(intro)

        opts_box = QGroupBox("Deck and matching options")
        opts_layout = QVBoxLayout(opts_box)
        opts_layout.setSpacing(6)

        form = form_layout()
        self.deck_combo = fit_combo(QComboBox())
        for did, name in self._decks:
            self.deck_combo.addItem(name, did)
        if initial_deck_id is not None:
            idx = self.deck_combo.findData(int(initial_deck_id))
            if idx >= 0:
                self.deck_combo.setCurrentIndex(idx)
        self.deck_combo.currentIndexChanged.connect(self._invalidate_plan)
        form.addRow("Deck", self.deck_combo)
        opts_layout.addLayout(form)

        self.subdecks_check = QCheckBox("Include subdecks")
        self.subdecks_check.setChecked(True)
        self.subdecks_check.toggled.connect(self._invalidate_plan)
        opts_layout.addWidget(self.subdecks_check)
        self._update_subdecks_visible()

        opts_layout.addWidget(QLabel("Match these Jiten states:"))
        states_row = QHBoxLayout()
        states_row.setContentsMargins(12, 0, 0, 0)
        states_row.setSpacing(16)

        self.mastered_check = QCheckBox("Mastered")
        self.mastered_check.setChecked(self._defaults.suspend_include_mastered)
        self.mastered_check.toggled.connect(self._invalidate_plan)
        states_row.addWidget(self.mastered_check)

        self.mature_check = QCheckBox("Mature")
        self.mature_check.setChecked(self._defaults.suspend_include_mature)
        self.mature_check.toggled.connect(self._invalidate_plan)
        states_row.addWidget(self.mature_check)

        self.blacklisted_check = QCheckBox("Blacklisted")
        self.blacklisted_check.setChecked(self._defaults.suspend_include_blacklisted)
        self.blacklisted_check.toggled.connect(self._invalidate_plan)
        states_row.addWidget(self.blacklisted_check)

        self.young_check = QCheckBox("Young")
        self.young_check.setChecked(self._defaults.suspend_include_young)
        self.young_check.toggled.connect(self._invalidate_plan)
        states_row.addWidget(self.young_check)
        states_row.addStretch(1)
        opts_layout.addLayout(states_row)

        scan_row = QHBoxLayout()
        self.scan_btn = QPushButton("Scan deck")
        self.scan_btn.setEnabled(bool(self._decks))
        self.scan_btn.clicked.connect(self._scan_clicked)
        scan_row.addWidget(self.scan_btn)
        scan_row.addStretch(1)
        opts_layout.addLayout(scan_row)
        root.addWidget(opts_box)

        self.status_label = _wrap("Click Scan deck to preview matching cards." if self._decks else "No Anki decks found.")
        root.addWidget(self.status_label)

        self.preview_list = QListWidget()
        root.addWidget(self.preview_list, 1)

        footer = QHBoxLayout()
        self.revert_btn = QPushButton("Undo suspension…")
        self._revert_menu = QMenu(self.revert_btn)
        self.revert_btn.setMenu(self._revert_menu)
        footer.addWidget(self.revert_btn)

        footer.addStretch(1)

        self.apply_btn = QPushButton("Suspend cards")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._apply_clicked)
        footer.addWidget(self.apply_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        footer.addWidget(close_btn)
        root.addLayout(footer)

    def select_deck(
        self,
        deck_id: int,
        *,
        auto_scan: bool = False,
        decks: list[tuple[int, str]] | None = None,
    ) -> None:
        previous_id = self._current_deck_id()
        if decks is not None:
            self._decks = list(decks)
            self.deck_combo.blockSignals(True)
            self.deck_combo.clear()
            for did, name in self._decks:
                self.deck_combo.addItem(name, did)
            self.deck_combo.blockSignals(False)
        idx = self.deck_combo.findData(int(deck_id))
        if idx >= 0:
            self.deck_combo.setCurrentIndex(idx)
        self._update_subdecks_visible()
        # Refilling the list can change the deck without a signal, so drop the old deck's preview here.
        if self._current_deck_id() != previous_id:
            self._invalidate_plan()
        if idx < 0:
            return
        if auto_scan and not self._scanning:
            self._scan_clicked()

    def _current_deck_id(self) -> int | None:
        val = self.deck_combo.currentData()
        return int(val) if val is not None else None

    def _update_subdecks_visible(self) -> None:
        self.subdecks_check.setVisible(_deck_has_subdecks(self._decks, self._current_deck_id()))

    def _invalidate_plan(self, *_args: Any) -> None:
        self._update_subdecks_visible()
        self._request_gen += 1
        self._scanning = False
        self.scan_btn.setEnabled(bool(self._decks))
        self._plan = None
        self.preview_list.clear()
        self.apply_btn.setText("Suspend cards")
        self.apply_btn.setEnabled(False)
        if self._decks:
            self.status_label.setText("Options changed. Click Scan deck to preview matching cards.")

    def _refresh_revert_menu(self) -> None:
        self._revert_menu.clear()
        batches = self._get_batches()
        susp_cards, tagged_notes = self._get_tagged_counts() if self._get_tagged_counts is not None else (0, 0)
        has_tagged = (susp_cards > 0 or tagged_notes > 0) and self._on_unsuspend_all is not None
        if not batches and not has_tagged:
            self.revert_btn.setEnabled(False)
            self.revert_btn.setToolTip("No previous suspensions to undo.")
            return
        self.revert_btn.setEnabled(True)
        self.revert_btn.setToolTip("Restore cards from a previous suspension.")
        for batch in batches:
            count = len(batch["card_ids"])
            noun = "card" if count == 1 else "cards"
            when = _format_batch_time(batch["created_at"])
            label = f"{batch['deck_name']} ({count} {noun}, {when})" if when else f"{batch['deck_name']} ({count} {noun})"
            act = QAction(label, self._revert_menu)
            act.triggered.connect(lambda _checked=False, b=batch: self._revert_batch_clicked(b))
            self._revert_menu.addAction(act)
        if has_tagged:
            if batches:
                self._revert_menu.addSeparator()
            if susp_cards > 0:
                c_noun = "card" if susp_cards == 1 else "cards"
                all_label = f"Unsuspend all cards suspended by Jiten ({susp_cards:,} {c_noun})…"
            else:
                n_noun = "note" if tagged_notes == 1 else "notes"
                all_label = f"Clear leftover Jiten suspend tags ({tagged_notes:,} {n_noun})…"
            all_act = QAction(all_label, self._revert_menu)
            all_act.triggered.connect(lambda _checked=False: self._unsuspend_all_clicked(susp_cards, tagged_notes))
            self._revert_menu.addAction(all_act)

    def _scan_clicked(self) -> None:
        if self._scanning:
            return
        deck_id = self._current_deck_id()
        if deck_id is None:
            return
        inc_mastered = self.mastered_check.isChecked()
        inc_mature = self.mature_check.isChecked()
        inc_blacklisted = self.blacklisted_check.isChecked()
        inc_young = self.young_check.isChecked()
        if not (inc_mastered or inc_mature or inc_blacklisted or inc_young):
            self.status_label.setText("Select at least one Jiten state to match.")
            return

        self._request_gen += 1
        req_gen = self._request_gen
        self._scanning = True
        self._plan = None
        self.preview_list.clear()
        self.scan_btn.setEnabled(False)
        self.apply_btn.setEnabled(False)
        self.apply_btn.setText("Suspend cards")
        self.status_label.setText("Scanning deck and checking your Jiten vocabulary…")

        def _done(ok: bool, payload: Any) -> None:
            if self._force_closing or req_gen != self._request_gen:
                return
            try:
                self._scanning = False
                self.scan_btn.setEnabled(True)
                if not ok:
                    self.status_label.setText(str(payload or "Scan failed."))
                    return
                plan: SuspendPlan = payload
                self._plan = plan
                self._populate_preview(plan)
            except RuntimeError:
                pass

        self._on_scan(
            deck_id,
            self.subdecks_check.isChecked(),
            inc_mastered,
            inc_mature,
            inc_blacklisted,
            inc_young,
            _done,
        )

    def _populate_preview(self, plan: SuspendPlan) -> None:
        self.preview_list.clear()
        if plan.total_new_cards == 0:
            self.status_label.setText(f'No new cards found in "{plan.deck_name}".')
            self.apply_btn.setEnabled(False)
            return
        if plan.japanese_new_cards == 0:
            total_noun = "card" if plan.total_new_cards == 1 else "cards"
            self.status_label.setText(
                f'Scanned {plan.total_new_cards:,} new {total_noun} in "{plan.deck_name}", '
                "but none looked like Japanese vocabulary cards."
            )
            self.apply_btn.setEnabled(False)
            return
        if not plan.matches:
            jp_noun = "card" if plan.japanese_new_cards == 1 else "cards"
            self.status_label.setText(
                f'Scanned {plan.japanese_new_cards:,} new {jp_noun} in "{plan.deck_name}", '
                "but none match your selected Jiten states."
            )
            self.apply_btn.setEnabled(False)
            return

        parts = [
            f"{plan.counts_by_category[cat]:,} {CATEGORY_LABELS[cat]}"
            for cat in CATEGORY_ORDER
            if plan.counts_by_category.get(cat, 0) > 0
        ]
        breakdown = f" ({', '.join(parts)})" if parts else ""
        count = len(plan.matches)
        noun = "card" if count == 1 else "cards"
        self.status_label.setText(
            f"{count:,} of {plan.total_new_cards:,} new cards match your selected Jiten states{breakdown}."
        )

        for match in plan.matches[:MAX_PREVIEW_ROWS]:
            cat_label = CATEGORY_LABELS.get(match.category, match.category)
            reading_part = f" ({match.reading})" if match.reading and match.reading != match.word else ""
            self.preview_list.addItem(f"{match.word}{reading_part} · {cat_label}")
        if count > MAX_PREVIEW_ROWS:
            extra = count - MAX_PREVIEW_ROWS
            extra_noun = "card" if extra == 1 else "cards"
            self.preview_list.addItem(f"…and {extra:,} more matching {extra_noun}")

        self.apply_btn.setText(f"Suspend {count:,} {noun}")
        self.apply_btn.setEnabled(True)

    def _apply_clicked(self) -> None:
        if self._plan is None or not self._plan.matches:
            return
        result = self._on_apply(self._plan, True)
        self._plan = None
        self.preview_list.clear()
        self.apply_btn.setText("Suspend cards")
        self.apply_btn.setEnabled(False)
        self._refresh_revert_menu()

        if result.suspended_count == 0:
            self.status_label.setText("No cards were suspended (they may already have been studied or suspended).")
            return
        noun = "card" if result.suspended_count == 1 else "cards"
        skip_note = f" ({result.skipped_count} skipped)" if result.skipped_count else ""
        self.status_label.setText(f"Suspended {result.suspended_count:,} new {noun}{skip_note}.")

    def _revert_batch_clicked(self, batch: dict) -> None:
        count = len(batch["card_ids"])
        noun = "card" if count == 1 else "cards"
        answer = QMessageBox.question(
            self,
            "Undo suspension",
            f"Unsuspend up to {count:,} {noun} in \"{batch['deck_name']}\"?"
            "\n\nCards you've studied or suspended yourself won't be changed.",
        )
        if answer != _MSG_YES or self._force_closing:
            return
        result = self._on_revert(int(batch["batch_id"]))
        self._refresh_revert_menu()
        self._plan = None
        self.preview_list.clear()
        self.apply_btn.setText("Suspend cards")
        self.apply_btn.setEnabled(False)
        if result.unsuspended_count == 0:
            if result.tags_removed > 0:
                t_noun = "note" if result.tags_removed == 1 else "notes"
                self.status_label.setText(f"Removed jiten::suspended tag from {result.tags_removed:,} {t_noun}.")
            else:
                self.status_label.setText("No suspended cards left to restore.")
        else:
            r_noun = "card" if result.unsuspended_count == 1 else "cards"
            skip = f" ({result.skipped_count} already active or deleted)" if result.skipped_count else ""
            self.status_label.setText(
                f"Restored {result.unsuspended_count:,} {r_noun} in \"{result.deck_name}\"{skip}."
            )

    def _unsuspend_all_clicked(self, susp_cards: int, tagged_notes: int) -> None:
        if self._on_unsuspend_all is None:
            return
        if susp_cards > 0:
            c_noun = "card" if susp_cards == 1 else "cards"
            msg = (
                f"Unsuspend all {susp_cards:,} {c_noun} suspended by Jiten Deck Tools?\n\n"
                "Cards you suspended yourself won't be changed."
            )
            title = "Unsuspend cards suspended by Jiten"
        else:
            n_noun = "note" if tagged_notes == 1 else "notes"
            msg = f"Clear leftover Jiten suspend tags from {tagged_notes:,} {n_noun}?"
            title = "Clear Jiten suspend tags"
        answer = QMessageBox.question(self, title, msg)
        if answer != _MSG_YES or self._force_closing:
            return
        result = self._on_unsuspend_all()
        self._refresh_revert_menu()
        self._plan = None
        self.preview_list.clear()
        self.apply_btn.setText("Suspend cards")
        self.apply_btn.setEnabled(False)
        extra = ""
        if result.skipped_count > 0:
            s_noun = "card" if result.skipped_count == 1 else "cards"
            extra = f" Left {result.skipped_count:,} tagged {s_noun} without local Jiten history suspended."
        if result.unsuspended_count > 0:
            r_noun = "card" if result.unsuspended_count == 1 else "cards"
            self.status_label.setText(
                f"Restored {result.unsuspended_count:,} {r_noun} suspended by Jiten Deck Tools.{extra}"
            )
        elif result.tags_removed > 0:
            n_noun = "note" if result.tags_removed == 1 else "notes"
            self.status_label.setText(
                f"Cleared leftover Jiten suspend tags from {result.tags_removed:,} {n_noun}.{extra}"
            )
        elif extra:
            self.status_label.setText(extra.strip())
        else:
            self.status_label.setText("No cards suspended by Jiten Deck Tools.")

    def force_close(self) -> None:
        self._force_closing = True
        self.close()


def _duration(seconds: int) -> str:
    minutes, rest = divmod(seconds, 60)
    return " ".join(part for part in (f"{minutes} min" if minutes else "", f"{rest} s" if rest else "") if part)


def _progress_text(progress: SentenceProgress) -> str:
    if progress.checked >= progress.total:
        return "Putting the cards in order…" if progress.total else "Reading the sentences…"
    text = f"Checked {progress.checked:,} of {progress.total:,} sentences"
    left = progress.seconds_left()
    text += f" · about {_duration(left)} left" if left else "…"
    wait = progress.wait_left()
    if wait:
        text += f"\nWaiting {wait} s before the next batch…"
    return text


class ReorderFrequencyDialog(QDialog):
    """Preview-first dialog to reposition unreviewed New cards by frequency or unknown words."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        decks: list[tuple[int, str]],
        initial_deck_id: int | None = None,
        has_api_key: bool = False,
        on_fetch_custom_lists: Callable[[Callable[[bool, Any], None]], None] | None = None,
        on_preview: Callable[[int, bool, str, str, Callable[[bool, Any], None]], None],
        on_apply: Callable[[RepositionPlan], RepositionResult],
        on_list_fields: Callable[[int, bool], list[str]] | None = None,
        get_sentence_field: Callable[[int], str] | None = None,
        on_field_chosen: Callable[[int, str], None] | None = None,
        on_cancel_preview: Callable[[], None] | None = None,
        get_progress: Callable[[], SentenceProgress | None] | None = None,
        saved_order: dict[str, str] | None = None,
        on_order_chosen: Callable[[str, str], None] | None = None,
    ):
        super().__init__(parent)
        self._decks = decks
        self._has_api_key = has_api_key
        self._on_fetch_custom_lists = on_fetch_custom_lists
        self._on_preview = on_preview
        self._on_apply = on_apply
        self._on_list_fields = on_list_fields
        self._get_sentence_field = get_sentence_field
        self._on_field_chosen = on_field_chosen
        self._on_cancel_preview = on_cancel_preview
        self._get_progress = get_progress
        self._on_order_chosen = on_order_chosen
        self._wanted_custom_list = ""  # The last used custom list, until the lists have loaded.
        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(250)
        self._progress_timer.timeout.connect(self._show_progress)
        self._fields_deck_id: int | None = None

        self._plan: RepositionPlan | None = None
        self._loading = False
        self._request_gen = 0
        self._custom_lists_loaded = False
        self._force_closing = False

        self.setWindowTitle("Reorder new cards")
        self.setMinimumWidth(520)
        self.resize(580, 500)
        self.setAttribute(_DELETE_ON_CLOSE, True)

        self._build(initial_deck_id)
        self._restore_order(saved_order or {})
        self.sort_combo.currentIndexChanged.connect(self._save_sort)
        self.source_combo.currentIndexChanged.connect(self._save_source)
        if self._has_api_key and self._on_fetch_custom_lists is not None:
            self._load_custom_lists()

    def _build(self, initial_deck_id: int | None) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        opts_box = QGroupBox("Deck and order")
        opts_layout = QVBoxLayout(opts_box)
        opts_layout.setSpacing(6)

        form = self._form = form_layout()
        self.deck_combo = fit_combo(QComboBox())
        for did, name in self._decks:
            self.deck_combo.addItem(name, did)
        if initial_deck_id is not None:
            idx = self.deck_combo.findData(int(initial_deck_id))
            if idx >= 0:
                self.deck_combo.setCurrentIndex(idx)
        self.deck_combo.currentIndexChanged.connect(self._deck_changed)
        form.addRow("Deck", self.deck_combo)

        self.sort_combo = QComboBox()
        self.sort_combo.addItem("Frequency", SORT_FREQUENCY)
        self.sort_combo.addItem("Fewest unknown words (i+1)", SORT_SENTENCE)
        self.sort_combo.currentIndexChanged.connect(self._sort_changed)
        form.addRow("Sort by", self.sort_combo)

        self.source_combo = fit_combo(QComboBox())
        self.source_combo.addItem("Global (all Jiten)", "global")
        for mt_id, mt_label in MEDIA_TYPE_LABELS.items():
            self.source_combo.addItem(mt_label, f"media:{mt_id}")
        self.source_combo.currentIndexChanged.connect(self._invalidate_plan)
        self._source_label = QLabel("Frequency list")
        form.addRow(self._source_label, self.source_combo)

        self.field_combo = fit_combo(QComboBox())
        self.field_combo.addItem("Choose a field…", "")
        self.field_combo.currentIndexChanged.connect(self._field_changed)
        self._field_label = QLabel("Sentence field")
        form.addRow(self._field_label, self.field_combo)
        opts_layout.addLayout(form)

        self.sort_hint = _wrap(_SORT_HINTS[SORT_FREQUENCY])
        opts_layout.addWidget(self.sort_hint)
        set_form_row_visible(form, self._field_label, self.field_combo, False)

        self.subdecks_check = QCheckBox("Include subdecks")
        self.subdecks_check.setChecked(True)
        self.subdecks_check.toggled.connect(self._deck_changed)
        opts_layout.addWidget(self.subdecks_check)
        self.gather_hint = _wrap(
            "Anki studies subdecks one at a time unless New card gather order is set to Ascending position in deck options."
        )
        opts_layout.addWidget(self.gather_hint)
        self._update_subdecks_visible()

        preview_row = QHBoxLayout()
        self.preview_btn = QPushButton("Preview order")
        self.preview_btn.setEnabled(bool(self._decks))
        self.preview_btn.clicked.connect(self._preview_clicked)
        preview_row.addWidget(self.preview_btn)
        preview_row.addStretch(1)
        opts_layout.addLayout(preview_row)
        root.addWidget(opts_box)

        self.status_label = _wrap(
            "Click Preview order to check how cards will be sorted." if self._decks else "No Anki decks found."
        )
        root.addWidget(self.status_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.progress_bar.hide()
        root.addWidget(self.progress_bar)

        self.preview_list = QListWidget()
        # Wraps long rows, since the unknown words are at the end.
        self.preview_list.setWordWrap(True)
        self.preview_list.setHorizontalScrollBarPolicy(_enum(Qt, "ScrollBarPolicy", "ScrollBarAlwaysOff"))
        self.preview_list.setResizeMode(_enum(QListView, "ResizeMode", "Adjust"))
        root.addWidget(self.preview_list, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)

        self.apply_btn = QPushButton("Reorder cards")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._apply_clicked)
        footer.addWidget(self.apply_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        footer.addWidget(close_btn)
        root.addLayout(footer)

    def select_deck(self, deck_id: int, *, decks: list[tuple[int, str]] | None = None) -> None:
        previous_id = self._current_deck_id()
        if decks is not None:
            self._decks = list(decks)
            self.deck_combo.blockSignals(True)
            self.deck_combo.clear()
            for did, name in self._decks:
                self.deck_combo.addItem(name, did)
            self.deck_combo.blockSignals(False)
        idx = self.deck_combo.findData(int(deck_id))
        if idx >= 0:
            self.deck_combo.setCurrentIndex(idx)
        self._update_subdecks_visible()
        # Refilling the list can change the deck without a signal, so drop the old deck's preview here.
        if self._current_deck_id() != previous_id:
            self._deck_changed()

    def _current_deck_id(self) -> int | None:
        val = self.deck_combo.currentData()
        return int(val) if val is not None else None

    def _update_subdecks_visible(self) -> None:
        has_subdecks = _deck_has_subdecks(self._decks, self._current_deck_id())
        self.subdecks_check.setVisible(has_subdecks)
        self.gather_hint.setVisible(has_subdecks and self.subdecks_check.isChecked())

    def _restore_order(self, saved: dict[str, str]) -> None:
        """Selects the sort order and frequency list used last time."""
        source = str(saved.get("source") or "")
        if source.startswith("custom:"):
            self._wanted_custom_list = source
        status = self.status_label.text()
        self.source_combo.setCurrentIndex(max(0, self.source_combo.findData(source)))
        self.sort_combo.setCurrentIndex(max(0, self.sort_combo.findData(saved.get("sort"))))
        if self._can_preview():
            self.status_label.setText(status)  # Not "Options changed", since the user hasn't changed anything yet.

    def _save_sort(self, *_args: Any) -> None:
        if self._on_order_chosen is not None:
            self._on_order_chosen("sort", str(self.sort_combo.currentData()))

    def _save_source(self, *_args: Any) -> None:
        self._wanted_custom_list = ""
        if self._on_order_chosen is not None:
            self._on_order_chosen("source", str(self.source_combo.currentData()))

    def _sorts_by_sentence(self) -> bool:
        return self.sort_combo.currentData() == SORT_SENTENCE

    def _can_preview(self) -> bool:
        return bool(self._decks) and not (self._sorts_by_sentence() and not self.field_combo.currentData())

    def _sort_changed(self, *_args: Any) -> None:
        by_sentence = self._sorts_by_sentence()
        set_form_row_visible(self._form, self._source_label, self.source_combo, not by_sentence)
        set_form_row_visible(self._form, self._field_label, self.field_combo, by_sentence)
        self.sort_hint.setText(_SORT_HINTS[self.sort_combo.currentData()])
        self._deck_changed()

    def _deck_changed(self, *_args: Any) -> None:
        self._refresh_fields()
        self._invalidate_plan()

    def _refresh_fields(self) -> None:
        """Lists the deck's fields and selects the one last chosen or certain for this deck, if there is one."""
        deck_id = self._current_deck_id()
        if not self._sorts_by_sentence() or self._on_list_fields is None or deck_id is None:
            return
        chosen = self.field_combo.currentData() if deck_id == self._fields_deck_id else ""
        if not chosen and self._get_sentence_field is not None:
            chosen = self._get_sentence_field(deck_id)
        self._fields_deck_id = deck_id
        self.field_combo.blockSignals(True)
        self.field_combo.clear()
        self.field_combo.addItem("Choose a field…", "")
        for name in self._on_list_fields(deck_id, self.subdecks_check.isChecked()):
            self.field_combo.addItem(name, name)
        self.field_combo.setCurrentIndex(max(0, self.field_combo.findData(chosen)))
        self.field_combo.blockSignals(False)

    def _field_changed(self, *_args: Any) -> None:
        deck_id = self._current_deck_id()
        if self._on_field_chosen is not None and deck_id is not None:
            self._on_field_chosen(deck_id, str(self.field_combo.currentData() or ""))
        self._invalidate_plan()

    def _invalidate_plan(self, *_args: Any) -> None:
        self._update_subdecks_visible()
        self._request_gen += 1
        if self._loading and self._on_cancel_preview is not None:
            self._on_cancel_preview()
        self._set_loading(False)
        self.preview_btn.setEnabled(self._can_preview())
        self._plan = None
        self.preview_list.clear()
        self.apply_btn.setText("Reorder cards")
        self.apply_btn.setEnabled(False)
        if self._decks and not self._can_preview():
            self.status_label.setText("Choose the field that has your sentences.")
        elif self._decks:
            self.status_label.setText("Options changed. Click Preview order to see the updated order.")

    def account_changed(self) -> None:
        """Drops the old account's preview and custom lists, and loads the new account's lists."""
        self.source_combo.blockSignals(True)
        for idx in reversed(range(self.source_combo.count())):
            if str(self.source_combo.itemData(idx)).startswith("custom:"):
                self.source_combo.removeItem(idx)
        self.source_combo.blockSignals(False)
        self._custom_lists_loaded = False
        self._wanted_custom_list = ""
        self._invalidate_plan()
        self._load_custom_lists()

    def _load_custom_lists(self) -> None:
        if self._on_fetch_custom_lists is None or self._custom_lists_loaded:
            return

        def _done(ok: bool, payload: Any) -> None:
            if self._force_closing:
                return
            try:
                if not ok:
                    return
                lists: list[CustomFrequencyList] = list(payload or [])
                self._custom_lists_loaded = True
                if not lists:
                    return
                prev_data = self.source_combo.currentData()
                self.source_combo.blockSignals(True)
                for idx, item in enumerate(lists):
                    self.source_combo.insertItem(idx, item.name, f"custom:{item.list_id}")
                restore_idx = self.source_combo.findData(self._wanted_custom_list or prev_data)
                if restore_idx < 0 or self._loading or self._plan is not None:  # Don't change a preview's list.
                    restore_idx = self.source_combo.findData(prev_data)
                self._wanted_custom_list = ""
                if restore_idx >= 0:
                    self.source_combo.setCurrentIndex(restore_idx)
                self.source_combo.blockSignals(False)
            except RuntimeError:
                pass

        self._on_fetch_custom_lists(_done)

    def _set_loading(self, loading: bool) -> None:
        self._loading = loading
        self.progress_bar.setRange(0, 0)  # Moves by itself until the size is known.
        self.progress_bar.setVisible(loading)
        if loading and self._sorts_by_sentence():
            self._progress_timer.start()
        else:
            self._progress_timer.stop()

    def closed_while_loading(self) -> bool:
        """True if the user closed the window before the preview was ready."""
        return self._loading and not self._force_closing

    def _show_progress(self) -> None:
        progress = self._get_progress() if self._get_progress is not None else None
        if progress is None:
            return
        self.status_label.setText(_progress_text(progress))
        if progress.total:
            self.progress_bar.setRange(0, progress.total)
            self.progress_bar.setValue(progress.checked)

    def _preview_clicked(self) -> None:
        if self._loading:
            return
        deck_id = self._current_deck_id()
        if deck_id is None:
            return
        if self._sorts_by_sentence():
            source_key = f"sentence:{self.field_combo.currentData()}"
            source_label = self.sort_combo.currentText()
            loading = "Reading the sentences…"
        else:
            source_key = str(self.source_combo.currentData() or "global")
            source_label = self.source_combo.currentText()
            loading = f"Loading {source_label} frequency list…"

        self._request_gen += 1
        req_gen = self._request_gen
        self._set_loading(True)
        self._plan = None
        self.preview_list.clear()
        self.preview_btn.setEnabled(False)
        self.apply_btn.setEnabled(False)
        self.apply_btn.setText("Reorder cards")
        self.status_label.setText(loading)

        def _done(ok: bool, payload: Any) -> None:
            if self._force_closing or req_gen != self._request_gen:
                return
            try:
                self._set_loading(False)
                self.preview_btn.setEnabled(True)
                if not ok:
                    self.status_label.setText(str(payload or "Preview failed."))
                    return
                plan: RepositionPlan = payload
                self._plan = plan
                self._populate_preview(plan)
            except RuntimeError:
                pass

        self._on_preview(deck_id, self.subdecks_check.isChecked(), source_key, source_label, _done)

    def _populate_preview(self, plan: RepositionPlan) -> None:
        self.preview_list.clear()
        if plan.total_new_cards == 0:
            self.status_label.setText(f'No new cards found in "{plan.deck_name}".')
            self.apply_btn.setEnabled(False)
            return
        total_noun = "card" if plan.total_new_cards == 1 else "cards"
        if plan.matched_count == 0 and plan.summary:
            self.status_label.setText(
                f"No Japanese words found in this field{reasons_text(plan.unmatched_reasons)}. Try another one."
            )
            self._list_cards(plan)
            self.apply_btn.setEnabled(False)
            return
        if plan.matched_count == 0:
            self.status_label.setText(
                f'Scanned {plan.total_new_cards:,} new {total_noun} in "{plan.deck_name}", '
                f"but none matched {plan.source_label}."
            )
            self._list_cards(plan)
            self.apply_btn.setEnabled(False)
            return

        if plan.unmatched_count > 0:
            stay_verb = "stays" if plan.unmatched_count == 1 else "stay"
            unmatched_part = f" ({plan.unmatched_count:,} unmatched {stay_verb} at the end)"
        else:
            unmatched_part = ""
        self.status_label.setText(
            plan.summary
            or f"Matched {plan.matched_count:,} of {plan.total_new_cards:,} new {total_noun} using {plan.source_label}{unmatched_part}."
        )

        self._list_cards(plan)
        self.apply_btn.setText(f"Reorder {plan.total_new_cards:,} {total_noun}")
        self.apply_btn.setEnabled(True)

    def _list_cards(self, plan: RepositionPlan) -> None:
        rows = []
        for idx, item in enumerate(plan.ordered[:MAX_REORDER_ROWS], start=1):
            label = item.word or f"Card {item.card_id}"
            if plan.summary and len(label) > MAX_PREVIEW_SENTENCE:
                label = label[:MAX_PREVIEW_SENTENCE] + "…"
            reading_part = f" ({item.reading})" if item.reading and item.reading != item.word else ""
            tmpl_part = f" [{item.template_name}]" if item.template_name else ""
            rank_part = item.detail or (f"Jiten #{item.rank:,}" if item.rank is not None else "unmatched")
            rows.append(f"New #{idx:,} · {label}{reading_part}{tmpl_part} ({rank_part})")
        if len(plan.ordered) > MAX_REORDER_ROWS:
            extra = len(plan.ordered) - MAX_REORDER_ROWS
            extra_noun = "card" if extra == 1 else "cards"
            rows.append(f"…and {extra:,} more {extra_noun}")
        self.preview_list.addItems(rows)

    def _apply_clicked(self) -> None:
        if self._plan is None or not self._plan.ordered:
            return
        result = self._on_apply(self._plan)
        self._plan = None
        self.preview_list.clear()
        self.apply_btn.setText("Reorder cards")
        self.apply_btn.setEnabled(False)
        if result.repositioned_count == 0:
            self.status_label.setText("No new cards were reordered.")
            return
        noun = "card" if result.repositioned_count == 1 else "cards"
        skip_note = f" ({result.skipped_count} skipped)" if result.skipped_count else ""
        self.status_label.setText(f"Reordered {result.repositioned_count:,} new {noun}{skip_note}.")

    def force_close(self) -> None:
        self._force_closing = True
        self.close()
