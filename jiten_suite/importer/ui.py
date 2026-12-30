"""Qt5 and Qt6 compatible browse & import dialog for Jiten Deck Importer."""

from __future__ import annotations

import sys
from typing import Any, Callable

from aqt.qt import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPalette,
    QPixmap,
    QPushButton,
    QScrollArea,
    QSize,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    Qt,
    QTimer,
    QVBoxLayout,
    QWidget,
)

from ..client import (
    AUTH_ONLY_SOURCES,
    DECK_ORDER_LABELS,
    DOWNLOAD_TYPE_FULL,
    DOWNLOAD_TYPE_TOP_GLOBAL_FREQ,
    MANUAL_DOWNLOAD_TYPE_LABELS,
    MEDIA_LIST_STATUS_IDS,
    MEDIA_TYPE_LABELS,
    ORDER_CHRONOLOGICAL,
    ORDER_DECK_FREQ,
    ORDER_GLOBAL_FREQ,
    ORDER_IMPORT_ORDER,
    ORDER_RANDOM,
    ORDER_SENTENCE_UNLOCK,
    STUDY_DECK_TYPE_GLOBAL_DYNAMIC,
    STUDY_DECK_TYPE_MEDIA,
    STUDY_DECK_TYPE_MEDIA_GROUP,
    STUDY_DECK_TYPE_SMART,
    STUDY_DECK_TYPE_STATIC_LIST,
    DeckDetailPage,
    DeckPage,
    DownloadOptions,
    JitenError,
    MediaDeck,
    build_download_payload,
    exclusions_apply,
    join_titles,
    local_word_count,
    min_target_coverage_for,
    resolve_cover_url,
)
from ..qt_helpers import (
    fit_dialog_height,
    form_layout,
    hide_unless,
    limit_list_height,
    open_url_safely,
    qt_enum as _enum,
    set_form_row_visible as _set_form_row_visible,
    status_color as _status_color,
    wrap_label as _wrap,
)
from .field_map import (
    field_map_has_word,
    is_default_jiten_notetype,
    validate_saved_field_map,
)
from .field_map_ui import FieldMappingDialog
from ..settings import (
    DEFAULT_GLOBAL_MAX_FREQ,
    DEFAULT_GLOBAL_MIN_FREQ,
    DEFAULT_MAX_DECK_RANGE,
    DEFAULT_PAGE_SIZE,
    MAX_GLOBAL_FREQ,
    Settings,
    normalize_parent_deck,
    open_ended_max,
)

_PLAIN_TEXT = _enum(Qt, "TextFormat", "PlainText")
_DELETE_ON_CLOSE = _enum(Qt, "WidgetAttribute", "WA_DeleteOnClose")
_NO_FRAME = _enum(QFrame, "Shape", "NoFrame")
_HLINE = _enum(QFrame, "Shape", "HLine")
_POL_PREFERRED = _enum(QSizePolicy, "Policy", "Preferred")
_POL_MINIMUM = _enum(QSizePolicy, "Policy", "Minimum")
_POL_MAXIMUM = _enum(QSizePolicy, "Policy", "Maximum")
_POL_EXPANDING = _enum(QSizePolicy, "Policy", "Expanding")
_POL_FIXED = _enum(QSizePolicy, "Policy", "Fixed")
_POL_IGNORED = _enum(QSizePolicy, "Policy", "Ignored")
_ELIDE_RIGHT = _enum(Qt, "TextElideMode", "ElideRight")
_ORIENT_HORIZONTAL = _enum(Qt, "Orientation", "Horizontal")
_ALIGN_CENTER = _enum(Qt, "AlignmentFlag", "AlignCenter")
_ALIGN_RIGHT = _enum(Qt, "AlignmentFlag", "AlignRight")
_ALIGN_VCENTER = _enum(Qt, "AlignmentFlag", "AlignVCenter")
_FIELDS_AT_HINT = _enum(QFormLayout, "FieldGrowthPolicy", "FieldsStayAtSizeHint")
_ADJUST_TO_CONTENTS = _enum(QComboBox, "SizeAdjustPolicy", "AdjustToContents")
_ROLE_WINDOW = _enum(QPalette, "ColorRole", "Window")
_KEEP_ASPECT = _enum(Qt, "AspectRatioMode", "KeepAspectRatio")
_SMOOTH_TRANSFORM = _enum(Qt, "TransformationMode", "SmoothTransformation")
_USER_ROLE = _enum(Qt, "ItemDataRole", "UserRole")
_HBAR_OFF = _enum(Qt, "ScrollBarPolicy", "ScrollBarAlwaysOff")
_BTN_OK = _enum(QDialogButtonBox, "StandardButton", "Ok")
_BTN_CANCEL = _enum(QDialogButtonBox, "StandardButton", "Cancel")
_DIALOG_ACCEPTED = _enum(QDialog, "DialogCode", "Accepted")

SOURCE_TABS: tuple[tuple[str, str], ...] = (
    ("catalog", "Catalog"),
    ("ongoing", "Ongoing"),
    ("planning", "Planning"),
    ("paused", "Paused"),
    ("completed", "Completed"),
    ("favourites", "Favourites"),
    ("study_decks", "Study Decks"),
)

PUBLIC_SORTS: tuple[tuple[str, str, int], ...] = (
    ("popularity", "Popularity", 1),
    ("title", "Title", 0),
    ("difficulty", "Difficulty", 0),
    ("charCount", "Length", 1),
    ("releaseDate", "Release date", 1),
)

AUTH_EXTRA_SORTS: tuple[tuple[str, str, int], ...] = (
    ("totalCoverage", "Total coverage", 1),
    ("coverage", "Mature coverage", 1),
)


def _format_difficulty(value: float) -> str:
    if value < 0:
        return "N/A"
    return f"{value:.1f}"


def _scaled_pixmap(raw_bytes: bytes, width: int, height: int, ratio: float = 1.0) -> QPixmap | None:
    """``ratio`` is the screen's pixel ratio, so covers stay sharp on Retina and other scaled screens."""
    pix = QPixmap()
    if not pix.loadFromData(raw_bytes):
        return None
    if pix.isNull():
        return None
    pix = pix.scaled(round(width * ratio), round(height * ratio), _KEEP_ASPECT, _SMOOTH_TRANSFORM)
    pix.setDevicePixelRatio(ratio)
    return pix


class _CoverageBar(QWidget):
    """Flat two-tone coverage bar matching Jiten's Mature + Young colors."""

    def __init__(self, mature: float, young: float, parent: QWidget | None = None):
        super().__init__(parent)
        self._mature = max(0.0, min(100.0, mature))
        self._young = max(0.0, min(100.0 - self._mature, young))
        self.setFixedHeight(6)
        self.setMinimumWidth(50)
        self.setSizePolicy(_POL_EXPANDING, _POL_FIXED)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        from aqt.qt import QColor, QPainter

        painter = QPainter(self)
        w = self.width()
        h = self.height()
        dark = self.palette().color(_ROLE_WINDOW).lightness() < 128
        track_color = QColor(255, 255, 255, 33) if dark else QColor(0, 0, 0, 28)
        mature_color = QColor("#a855f7") if dark else QColor("#9333ea")
        young_color = QColor(168, 85, 247, 97) if dark else QColor(147, 51, 234, 92)
        painter.fillRect(0, 0, w, h, track_color)
        mature_w = int(round(w * (self._mature / 100.0)))
        young_w = int(round(w * (self._young / 100.0)))
        if mature_w > 0:
            painter.fillRect(0, 0, mature_w, h, mature_color)
        if young_w > 0:
            painter.fillRect(mature_w, 0, min(young_w, max(0, w - mature_w)), h, young_color)
        painter.end()


_DIALOG_STYLE = """
QPushButton#jimp-tab {
    min-width: 0px;
    padding: 4px 5px;
    border-radius: 4px;
    border: 1px solid transparent;
    background: transparent;
}
QPushButton#jimp-tab:hover {
    background: rgba(128, 128, 128, 0.14);
}
QPushButton#jimp-tab:checked {
    background: rgba(128, 128, 128, 0.24);
    border-color: rgba(128, 128, 128, 0.35);
    font-weight: 600;
}
QPushButton#jimp-tab:disabled {
    color: rgba(128, 128, 128, 0.45);
}
QPushButton#jimp-mode {
    padding: 5px 10px;
    border-radius: 4px;
    border: 1px solid rgba(128, 128, 128, 0.28);
    background: transparent;
}
QPushButton#jimp-mode:hover {
    background: rgba(128, 128, 128, 0.12);
}
QPushButton#jimp-mode:checked {
    background: rgba(128, 128, 128, 0.24);
    border-color: rgba(128, 128, 128, 0.45);
    font-weight: 600;
}
QPushButton#jimp-mode:disabled {
    color: rgba(128, 128, 128, 0.45);
}
QListWidget#jimp-list {
    border: 1px solid rgba(128, 128, 128, 0.28);
    border-radius: 4px;
    padding: 2px;
    outline: 0;
}
QListWidget#jimp-list::item {
    border-radius: 4px;
    margin: 1px 0;
}
QListWidget#jimp-list::item:hover {
    background: rgba(128, 128, 128, 0.10);
}
QListWidget#jimp-list::item:selected {
    background: rgba(128, 128, 128, 0.22);
    border: 1px solid rgba(128, 128, 128, 0.40);
}
QFrame#jimp-header {
    background: rgba(128, 128, 128, 0.06);
    border: 1px solid rgba(128, 128, 128, 0.20);
    border-radius: 4px;
}
QFrame#jimp-link-banner {
    background: rgba(147, 51, 234, 0.12);
    border: 1px solid rgba(147, 51, 234, 0.35);
    border-radius: 4px;
}
QGroupBox#jimp-group {
    border: 1px solid rgba(128, 128, 128, 0.24);
    border-radius: 4px;
    margin-top: 10px;
    padding: 10px 10px 8px 10px;
    font-weight: 600;
}
QGroupBox#jimp-group::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0 4px;
}
QPushButton#jimp-primary {
    font-weight: 600;
}
QPushButton#jimp-link {
    text-align: left;
    padding: 0;
    border: none;
    background: transparent;
    text-decoration: underline;
}
"""
if sys.platform != "darwin":  # Padding makes macOS draw square buttons instead of its own.
    _DIALOG_STYLE += """
QPushButton#jimp-primary { padding: 6px 16px; }
QPushButton#jimp-secondary { padding: 6px 12px; }
"""


class _DeckList(QListWidget):
    """Only a click picks a deck. By default, dragging picks and loads every deck the mouse passes."""

    def mouseMoveEvent(self, event: Any) -> None:
        event.accept()


class _DeckTitleLabel(QLabel):
    """Shortens a line in the deck list to the space it has, and shows all of it in the tooltip."""

    def __init__(self, title: str, parent_title: str = "", *, style: str = "font-size: 13px; font-weight: 600;"):
        super().__init__()
        self.setTextFormat(_PLAIN_TEXT)
        self.setStyleSheet(style)
        self.setSizePolicy(_POL_IGNORED, _POL_PREFERRED)
        self.set_title(title, parent_title)

    def set_title(self, title: str, parent_title: str = "") -> None:
        self._title = join_titles(parent_title, title)
        self._ending = self._title[len(parent_title):] if self._title != title else ""
        self.setAccessibleName(self._title)
        self._fit_title()

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self._fit_title()

    def _fit_title(self) -> None:
        # Leave room for rounding when Qt switches fonts for Japanese text.
        width = max(0, self.contentsRect().width() - 3)
        metrics = self.fontMetrics()
        text = metrics.elidedText(self._title, _ELIDE_RIGHT, width)
        if self._ending and text != self._title:
            # Shorten the parent title so the episode stays visible.
            left = width - metrics.horizontalAdvance(self._ending)
            if left > width // 4:
                parent_title = self._title[: -len(self._ending)]
                text = metrics.elidedText(parent_title, _ELIDE_RIGHT, left) + self._ending
        self.setText(text)
        self.setToolTip(self._title if text != self._title else "")


class _DeckRowWidget(QWidget):
    """Compact row widget for one media deck in the left browse list."""

    def __init__(
        self,
        deck: MediaDeck,
        *,
        title_language: str,
        show_coverage: bool,
        in_anki: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._deck = deck
        layout = QHBoxLayout(self)
        layout.setContentsMargins(7, 6, 7, 6)
        layout.setSpacing(9)

        self.cover_label = QLabel()
        self.cover_label.setFixedSize(38, 54)
        self.cover_label.setAlignment(_ALIGN_CENTER)
        self.cover_label.setStyleSheet(
            "border: 1px solid rgba(128, 128, 128, 0.32); border-radius: 4px; "
            "background: rgba(128, 128, 128, 0.10); font-size: 10px; font-weight: 600;"
        )
        self.cover_label.setText(deck.media_label[:3].upper())
        layout.addWidget(self.cover_label)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(3)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(6)
        title = deck.title_for(title_language) or f"Deck {deck.deck_id}"
        self.title_label = _DeckTitleLabel(title, deck.parent_title_for(title_language))
        title_row.addWidget(self.title_label, 1)

        self.in_anki_badge = QLabel("In Anki")
        self.in_anki_badge.setTextFormat(_PLAIN_TEXT)
        self.in_anki_badge.setStyleSheet("font-size: 11px; font-weight: 600; color: #2f9e44;")
        hide_unless(self.in_anki_badge, in_anki)
        title_row.addWidget(self.in_anki_badge)
        text_col.addLayout(title_row)

        meta_parts = [deck.media_label]
        if deck.study_deck_id is None:
            meta_parts.append(f"Diff {_format_difficulty(deck.difficulty)}")
            meta_parts.append(f"{deck.unique_word_count:,} unique")
        else:
            meta_parts.append(f"{deck.unique_word_count:,} words")
        if deck.children_deck_count > 0:
            sub_word = "subdeck" if deck.children_deck_count == 1 else "subdecks"
            meta_parts.append(f"{deck.children_deck_count} {sub_word}")
        self.meta_label = _DeckTitleLabel(
            " · ".join(meta_parts), style="font-size: 11px; color: palette(placeholder-text);"
        )
        text_col.addWidget(self.meta_label)

        if show_coverage:
            cov_row = QHBoxLayout()
            cov_row.setContentsMargins(0, 2, 0, 0)
            cov_row.setSpacing(6)
            bar = _CoverageBar(deck.coverage, deck.young_coverage)
            cov_row.addWidget(bar, 1)
            pct = QLabel(f"{deck.total_coverage:.1f}%")
            pct.setTextFormat(_PLAIN_TEXT)
            pct.setStyleSheet("font-size: 11px; font-weight: 600;")
            pct.setFixedWidth(42)
            pct.setAlignment(_ALIGN_RIGHT | _ALIGN_VCENTER)
            cov_row.addWidget(pct)
            text_col.addLayout(cov_row)

        layout.addLayout(text_col, 1)

    def set_title_language(self, title_language: str) -> None:
        title = self._deck.title_for(title_language) or f"Deck {self._deck.deck_id}"
        self.title_label.set_title(title, self._deck.parent_title_for(title_language))

    def set_cover_bytes(self, data: bytes) -> None:
        pix = _scaled_pixmap(data, 38, 54, self.devicePixelRatioF())
        if pix is not None:
            self.cover_label.setText("")
            self.cover_label.setPixmap(pix)

    def set_in_anki(self, in_anki: bool) -> None:
        self.in_anki_badge.setVisible(in_anki)


def best_matching_deck_index(
    decks: list[tuple[int, str]],
    target: MediaDeck,
    root: MediaDeck | None = None,
    desired_name: str = "",
) -> int:
    """Returns the index in ``decks`` whose name best matches ``target``, or 0."""
    if not decks:
        return 0
    if target.parent_title_for("original"):
        root = MediaDeck(
            deck_id=0,
            media_type=target.media_type,
            original_title=target.parent_original_title,
            romaji_title=target.parent_romaji_title,
            english_title=target.parent_english_title,
        )
    is_subdeck = root is not None and root.deck_id != target.deck_id
    strong_candidates: list[str] = []
    sub_only_candidates: list[str] = []

    def _add(bucket: list[str], raw: str) -> None:
        cleaned = " ".join((raw or "").replace("::", " - ").split()).strip().lower()
        if cleaned and cleaned not in bucket:
            bucket.append(cleaned)

    _add(strong_candidates, desired_name)
    if is_subdeck and root is not None:
        for r_raw, t_raw in (
            (root.original_title, target.original_title),
            (root.english_title, target.english_title),
            (root.romaji_title, target.romaji_title),
        ):
            r_clean = " ".join((r_raw or "").replace("::", " - ").split()).strip().lower()
            t_clean = " ".join((t_raw or "").replace("::", " - ").split()).strip().lower()
            if r_clean and t_clean:
                combined = t_clean if t_clean.startswith(r_clean) else f"{r_clean} - {t_clean}"
                if combined not in strong_candidates:
                    strong_candidates.append(combined)
                colon_pair = f"{r_clean}::{t_clean}"
                if colon_pair not in strong_candidates:
                    strong_candidates.append(colon_pair)
        for raw in (target.original_title, target.english_title, target.romaji_title):
            _add(sub_only_candidates, raw)
    else:
        for raw in (target.original_title, target.english_title, target.romaji_title):
            _add(strong_candidates, raw)

    best_idx = 0
    best_score = 0
    for idx, (_deck_id, deck_name) in enumerate(decks):
        full = (deck_name or "").strip().lower()
        leaf = full.split("::")[-1].strip()
        score = 0
        for cand in strong_candidates:
            if "::" in cand:
                if full == cand or full.endswith("::" + cand):
                    score = max(score, 5)
            elif leaf == cand or full == cand:
                score = max(score, 5)
            elif cand in leaf:
                score = max(score, 3)
            elif len(leaf) >= 4 and leaf in cand:
                score = max(score, 1)
        for cand in sub_only_candidates:
            if leaf == cand or full == cand:
                score = max(score, 2)
            elif len(cand) >= 4 and cand in leaf:
                score = max(score, 1)
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


class _LinkSyncCheck(QCheckBox):
    """Offers to add a deck that's being linked to Jiten Sync, since linking alone doesn't sync its reviews."""

    def __init__(self) -> None:
        super().__init__("Also add to Jiten Sync")
        self._state = ""
        self.hide()  # Until set_state, which needs it to be placed in its window first.

    def set_state(self, state: str) -> None:
        """State is "available" (checked at first), "synced" if already in Jiten Sync, or "" to hide."""
        synced = state == "synced"
        if state != self._state:
            self.setChecked(bool(state))
        self._state = state
        self.setEnabled(not synced)
        self.setText("Already in Jiten Sync" if synced else "Also add to Jiten Sync")
        self.setToolTip("" if synced else "Include this deck when syncing your Anki reviews to Jiten.")
        self.setVisible(bool(state))

    def wanted(self) -> bool:
        return self.isEnabled() and self.isChecked() and not self.isHidden()


class _LinkDeckDialog(QDialog):
    """Small picker dialog to pair a Jiten deck with an existing Anki deck."""

    def __init__(
        self,
        parent: QWidget | None,
        jiten_label: str,
        decks: list[tuple[int, str]],
        initial_index: int = 0,
        current_link_name: str = "",
        allow_unlink: bool = False,
        coverage_in_anki_enabled: bool = True,
        deck_updates_enabled: bool = True,
        get_sync_state: Callable[[int], str] | None = None,
    ):
        super().__init__(parent)
        self._get_sync_state = get_sync_state
        self.setWindowTitle("Link existing Anki deck")
        self.setMinimumWidth(420)
        self.unlinked = False

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        if current_link_name:
            current = _wrap(f'Currently linked to: {current_link_name}')
            current.setTextFormat(_PLAIN_TEXT)
            current.setStyleSheet("font-weight: 600;")
            layout.addWidget(current)

        prompt = _wrap(f'Pair "{jiten_label}" with an existing deck in Anki:')
        prompt.setTextFormat(_PLAIN_TEXT)
        layout.addWidget(prompt)

        self.deck_combo = limit_list_height(QComboBox())
        for deck_id, deck_name in decks:
            self.deck_combo.addItem(deck_name, int(deck_id))
        if 0 <= initial_index < len(decks):
            self.deck_combo.setCurrentIndex(initial_index)
        if not decks:
            self.deck_combo.setEnabled(False)
        layout.addWidget(self.deck_combo)

        if coverage_in_anki_enabled and deck_updates_enabled:
            note_text = (
                "This deck will appear in Jiten Coverage's In Anki tab and can be updated from Jiten. "
                "Deleting the deck in Anki unlinks it automatically."
            )
        elif coverage_in_anki_enabled:
            note_text = (
                "This deck will appear in Jiten Coverage's In Anki tab. "
                "Deleting the deck in Anki unlinks it automatically."
            )
        elif deck_updates_enabled:
            note_text = (
                "You can update this deck from Jiten via its gear menu. "
                "Deleting the deck in Anki unlinks it automatically."
            )
        else:
            note_text = (
                "This deck will be linked to Jiten. "
                "Deleting the deck in Anki unlinks it automatically."
            )
        note = _wrap(note_text)
        note.setTextFormat(_PLAIN_TEXT)
        note.setStyleSheet("color: palette(placeholder-text); padding: 2px 0;")
        layout.addWidget(note)

        self.sync_check = _LinkSyncCheck()
        layout.addWidget(self.sync_check)
        self._update_sync_check()
        self.deck_combo.currentIndexChanged.connect(self._update_sync_check)

        layout.addStretch(1)

        btn_row = QHBoxLayout()
        if allow_unlink:
            self.unlink_btn = QPushButton("Unlink")
            self.unlink_btn.setAutoDefault(False)
            self.unlink_btn.clicked.connect(self._on_unlink)
            btn_row.addWidget(self.unlink_btn)
        btn_row.addStretch(1)

        buttons = QDialogButtonBox(_BTN_OK | _BTN_CANCEL)
        ok_btn = buttons.button(_BTN_OK)
        if ok_btn is not None:
            ok_btn.setText("Save link" if current_link_name else "Link deck")
            if not decks:
                ok_btn.setEnabled(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        btn_row.addWidget(buttons)
        layout.addLayout(btn_row)
        self.adjustSize()
        self.resize(max(440, self.width()), self.sizeHint().height() + 12)

    def _update_sync_check(self, *_args: Any) -> None:
        deck_id = self.deck_combo.currentData()
        known = self._get_sync_state is not None and deck_id is not None
        self.sync_check.set_state(self._get_sync_state(int(deck_id)) if known else "")

    def _on_unlink(self) -> None:
        self.unlinked = True
        self.accept()

    def selected_deck(self) -> tuple[int, str] | None:
        idx = self.deck_combo.currentIndex()
        if idx < 0:
            return None
        deck_id = self.deck_combo.currentData()
        if deck_id is None:
            return None
        return int(deck_id), self.deck_combo.currentText()


class ImporterDialog(QDialog):
    """Two-pane dialog for browsing Jiten decks and importing them into Anki."""

    def __init__(
        self,
        parent: QWidget | None,
        settings: Settings,
        *,
        on_open_settings: Callable[[], None],
        on_fetch_decks: Callable[[dict[str, Any], Callable[[DeckPage | None, Exception | None], None]], None],
        on_fetch_detail: Callable[[int, int, Callable[[DeckDetailPage | None, Exception | None], None]], None],
        on_count: Callable[[int, dict[str, Any], Callable[[int | None, Exception | None], None]], None],
        on_get_cached_count: Callable[[int, dict[str, Any]], int | None],
        on_get_cached_detail: Callable[[int], DeckDetailPage | None],
        on_load_cover: Callable[[str, Callable[[bytes | None], None]], None],
        on_import: Callable[
            [
                int,
                dict[str, Any],
                str,
                str,
                str,
                bool,
                int | None,
                Callable[[str], None],
                Callable[[Any, Exception | None], None],
            ],
            None,
        ],
        on_save_prefs: Callable[..., None],
        on_list_anki_decks: Callable[[int | None], tuple[list[tuple[int, str]], Any, bool]] | None = None,
        on_link_deck: Callable[[int, int, str, int | None], tuple[bool, str]] | None = None,
        on_unlink_deck: Callable[[int], tuple[bool, str]] | None = None,
        on_get_sync_state: Callable[[int], str] | None = None,
        on_add_to_sync: Callable[[int, QWidget], str] | None = None,
        on_get_link: Callable[[int], Any] | None = None,
        on_get_study_link: Callable[[int], Any] | None = None,
        on_count_destination: Callable[..., tuple[str, int]] | None = None,
        on_open_update: Callable[[Any, MediaDeck | None], None] | None = None,
        on_get_linked_ids: Callable[[], set[int]] | None = None,
        on_get_linked_study_ids: Callable[[], set[int]] | None = None,
        on_list_notetypes: Callable[[], list[tuple[int, str, list[str]]]] | None = None,
        on_save_notetype_map: Callable[[int, dict[str, str]], None] | None = None,
        on_notify: Callable[[str, int], None] | None = None,
        on_check_plus: Callable[[Callable[[bool], None]], None] | None = None,
        initial_search: str = "",
        preferred_link_deck_id: int | None = None,
        preferred_link_deck_name: str = "",
    ):
        super().__init__(parent)
        self.settings = settings
        self.on_open_settings = on_open_settings
        self.on_fetch_decks = on_fetch_decks
        self.on_fetch_detail = on_fetch_detail
        self.on_count = on_count
        self.on_get_cached_count = on_get_cached_count
        self.on_get_cached_detail = on_get_cached_detail
        self.on_load_cover = on_load_cover
        self.on_import = on_import
        self.on_save_prefs = on_save_prefs
        self.on_list_anki_decks = on_list_anki_decks
        self.on_link_deck = on_link_deck
        self.on_unlink_deck = on_unlink_deck
        self.on_get_sync_state = on_get_sync_state
        self.on_add_to_sync = on_add_to_sync
        self.on_get_link = on_get_link
        self.on_get_study_link = on_get_study_link
        self.on_count_destination = on_count_destination
        self.on_open_update = on_open_update
        self.on_get_linked_ids = on_get_linked_ids
        self.on_get_linked_study_ids = on_get_linked_study_ids
        self.on_list_notetypes = on_list_notetypes
        self.on_save_notetype_map = on_save_notetype_map
        self.on_notify = on_notify
        self.on_check_plus = on_check_plus
        self._has_plus = True  # Until Jiten says otherwise, so a failed check never locks anyone out.
        self._notetypes: list[tuple[int, str, list[str]]] = (
            list(on_list_notetypes()) if on_list_notetypes is not None else []
        )
        self._notetype_by_id: dict[int, tuple[str, list[str]]] = {
            mid: (name, fields) for mid, name, fields in self._notetypes
        }
        self._saved_notetype_maps: dict[str, dict[str, str]] = {
            str(k): dict(v) for k, v in settings.importer.custom_note_type_maps.items()
        }
        self._selected_notetype_id: int | None = None
        self._selected_field_map: dict[str, str] = {}
        self._updating_notetype_ui = False

        self.setWindowTitle("Import from Jiten")
        self.setMinimumSize(800, 540)
        target_w, target_h = 1000, 820
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            target_w = min(target_w, max(800, avail.width() - 48))
            target_h = min(target_h, max(540, avail.height() - 64))
        self.resize(target_w, target_h)
        self.setAttribute(_DELETE_ON_CLOSE, True)
        self.setStyleSheet(_DIALOG_STYLE)

        self._source = "catalog"
        self._sort_order = 1
        self._offset = 0
        self._total_items = 0
        self._page_size = DEFAULT_PAGE_SIZE
        self._decks: list[MediaDeck] = []
        self._row_widgets: dict[int, _DeckRowWidget] = {}
        self._selected_root: MediaDeck | None = None
        self._subdecks: list[MediaDeck] = []
        self._subdecks_total = 0
        self._subdecks_loaded = False
        self._subdecks_loading = False
        self._selected_target: MediaDeck | None = None
        self._busy_import = False
        self._current_count: int | None = None
        self._list_req_id = 0
        self._detail_req_id = 0
        self._count_req_id = 0
        self._updating_controls = False
        self._preview_title_language: str | None = None
        self._saved_media_manual_type: int | None = None
        self._preferred_link_deck_id: int | None = (
            int(preferred_link_deck_id) if preferred_link_deck_id is not None else None
        )
        self._preferred_link_deck_name: str = (preferred_link_deck_name or "").strip()

        self._options = (
            DownloadOptions.from_preferences(settings.importer.download_prefs)
            if settings.importer.remember_download_options
            else DownloadOptions()
        )
        self._desired_min_freq = self._options.min_frequency
        self._desired_max_freq = self._options.max_frequency
        self._desired_target_pct = self._options.target_percentage
        self._desired_order = self._options.order
        self._desired_list_order: int | None = None  # Word lists have their own orders.

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(450)
        self._search_timer.timeout.connect(self._reset_and_load)

        self._count_timer = QTimer(self)
        self._count_timer.setSingleShot(True)
        self._count_timer.setInterval(500)
        self._count_timer.timeout.connect(self._run_server_count)

        self._subdeck_timer = QTimer(self)
        self._subdeck_timer.setSingleShot(True)
        self._subdeck_timer.setInterval(350)
        self._subdeck_timer.timeout.connect(lambda: self._fetch_subdecks(open_popup=False))

        self._build()
        self._apply_settings_to_ui()
        self._apply_link_mode_ui()
        if initial_search.strip():
            self.search_edit.blockSignals(True)
            self.search_edit.setText(initial_search.strip())
            self.search_edit.blockSignals(False)
        if self.width() < self.minimumWidth():
            self.resize(self.minimumWidth(), self.height())
        self._load_decks()
        self._check_plus()

    def _check_plus(self) -> None:
        if self.on_check_plus is not None:
            self.on_check_plus(self._set_has_plus)

    def _set_has_plus(self, has_plus: bool) -> None:
        try:
            if has_plus == self._has_plus:
                return
            self._has_plus = has_plus
            self._rebuild_order_combo(self._selected_target)
            self._options = self._read_options_from_widgets()
            self._sync_strategy_visibility()
        except RuntimeError:
            pass  # The window was closed.

    def _in_link_mode(self) -> bool:
        return self._preferred_link_deck_id is not None and bool(self._preferred_link_deck_name)

    def _apply_link_mode_ui(self) -> None:
        in_link = self._in_link_mode()
        self.setWindowTitle("Link Anki deck to Jiten" if in_link else "Import from Jiten")
        self._link_banner.setVisible(in_link)
        if in_link:
            self._link_banner_label.setText(
                f'Linking Anki deck "{self._preferred_link_deck_name}". '
                "Select the matching Jiten title (or subdeck), then click Link deck."
            )
        self._opt_group.setVisible(not in_link)
        self._dest_group.setVisible(not in_link)
        can_sync = in_link and self.on_get_sync_state is not None
        self.link_sync_check.set_state(self.on_get_sync_state(int(self._preferred_link_deck_id)) if can_sync else "")
        self.count_label.setVisible(not in_link)
        self.import_btn.setVisible(not in_link)
        self.import_btn.setDefault(False)
        self.import_btn.setAutoDefault(False)
        self.link_btn.setObjectName("jimp-primary" if in_link else "jimp-secondary")
        self.link_btn.setDefault(False)
        self.link_btn.setAutoDefault(False)
        st = self.link_btn.style()
        if st is not None:
            st.unpolish(self.link_btn)
            st.polish(self.link_btn)
        self._sync_strategy_visibility()
        self._sync_link_button_label()
        self._sync_import_button()

    def exit_link_mode(self) -> None:
        if not self._in_link_mode() and self._preferred_link_deck_id is None:
            return
        self._preferred_link_deck_id = None
        self._preferred_link_deck_name = ""
        self._apply_link_mode_ui()
        self._refresh_count()

    def focus_for_link(
        self,
        *,
        search_text: str = "",
        anki_deck_id: int | None = None,
        anki_deck_name: str = "",
    ) -> None:
        self._preferred_link_deck_id = int(anki_deck_id) if anki_deck_id is not None else None
        self._preferred_link_deck_name = (anki_deck_name or "").strip()
        self._search_timer.stop()
        if self._source != "catalog":
            self._source = "catalog"
            for key, btn in self._source_buttons.items():
                btn.blockSignals(True)
                btn.setChecked(key == "catalog")
                btn.blockSignals(False)
            self._sync_source_controls()
            self.combined_list_btn.setVisible(False)
        self._apply_link_mode_ui()
        self.search_edit.blockSignals(True)
        self.search_edit.setText(search_text.strip())
        self.search_edit.blockSignals(False)
        self._reset_and_load()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(2)
        self._source_buttons: dict[str, QPushButton] = {}
        for key, label in SOURCE_TABS:
            btn = QPushButton(label)
            btn.setObjectName("jimp-tab")
            btn.setCheckable(True)
            btn.setAutoDefault(False)
            btn.setSizePolicy(_POL_MINIMUM, _POL_FIXED)
            btn.clicked.connect(lambda _checked=False, k=key: self._select_source(k))
            self._source_buttons[key] = btn
            top_row.addWidget(btn)
        top_row.addStretch(1)
        self.settings_btn = QPushButton("Settings")
        self.settings_btn.setAutoDefault(False)
        self.settings_btn.setSizePolicy(_POL_MINIMUM, _POL_FIXED)
        self.settings_btn.clicked.connect(self.on_open_settings)
        top_row.addWidget(self.settings_btn)
        root.addLayout(top_row)

        self._link_banner = QFrame()
        self._link_banner.setObjectName("jimp-link-banner")
        banner_row = QHBoxLayout(self._link_banner)
        banner_row.setContentsMargins(10, 6, 10, 6)
        banner_row.setSpacing(8)
        self._link_banner_label = _wrap("")
        self._link_banner_label.setTextFormat(_PLAIN_TEXT)
        self._link_banner_label.setStyleSheet("font-weight: 600;")
        banner_row.addWidget(self._link_banner_label, 1)
        self._exit_link_btn = QPushButton("Switch to import")
        self._exit_link_btn.setAutoDefault(False)
        self._exit_link_btn.clicked.connect(self.exit_link_mode)
        banner_row.addWidget(self._exit_link_btn)
        self._link_banner.setVisible(False)
        root.addWidget(self._link_banner)
        min_top_w = top_row.sizeHint().width() + 28
        screen = QApplication.primaryScreen()
        max_min_w = screen.availableGeometry().width() - 48 if screen is not None else 1200
        self.setMinimumWidth(min(max(800, min_top_w), max(800, max_min_w)))

        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search Jiten titles…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_search_changed)
        self.search_edit.returnPressed.connect(self._on_search_enter)
        filter_row.addWidget(self.search_edit, 1)

        self.media_combo = limit_list_height(QComboBox())
        self.media_combo.addItem("All media", None)
        for mt_id, mt_label in MEDIA_TYPE_LABELS.items():
            self.media_combo.addItem(mt_label, mt_id)
        self.media_combo.currentIndexChanged.connect(self._reset_and_load)
        filter_row.addWidget(self.media_combo)

        self.sort_combo = QComboBox()
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        filter_row.addWidget(self.sort_combo)

        self.sort_dir_btn = QPushButton("Desc ↓")
        self.sort_dir_btn.setAutoDefault(False)
        self.sort_dir_btn.setToolTip("Toggle sort order (ascending or descending).")
        self.sort_dir_btn.clicked.connect(self._toggle_sort_order)
        filter_row.addWidget(self.sort_dir_btn)
        root.addLayout(filter_row)

        splitter = QSplitter(_ORIENT_HORIZONTAL)
        splitter.setChildrenCollapsible(False)
        left_pane = self._build_left_pane()
        left_pane.setMinimumWidth(240)
        right_pane = self._build_right_pane()
        right_pane.setMinimumWidth(380)
        splitter.addWidget(left_pane)
        splitter.addWidget(right_pane)
        splitter.setSizes([330, 610])
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 6)
        root.addWidget(splitter, 1)

    def _build_left_pane(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 4, 0)
        layout.setSpacing(6)

        self.combined_list_btn = QPushButton("")
        self.combined_list_btn.setAutoDefault(False)
        self.combined_list_btn.setVisible(False)
        self.combined_list_btn.setToolTip("Import all titles in this list as one combined deck.")
        self.combined_list_btn.clicked.connect(self._select_combined_list)
        layout.addWidget(self.combined_list_btn)

        self.deck_list = _DeckList()
        self.deck_list.setObjectName("jimp-list")
        self.deck_list.setHorizontalScrollBarPolicy(_HBAR_OFF)
        self.deck_list.currentRowChanged.connect(self._on_deck_row_selected)
        layout.addWidget(self.deck_list, 1)

        self.list_status_label = _wrap("")
        self.list_status_label.setTextFormat(_PLAIN_TEXT)
        self.list_status_label.setStyleSheet("font-size: 11px; color: palette(placeholder-text);")
        self.list_status_label.setContentsMargins(0, 0, 0, 3)  # macOS cuts off the last line without it.
        layout.addWidget(self.list_status_label)

        self.pager_widget = QWidget()
        pager = QHBoxLayout(self.pager_widget)
        pager.setContentsMargins(0, 0, 0, 0)
        pager.setSpacing(6)
        self.prev_btn = QPushButton("Prev")
        self.prev_btn.setAutoDefault(False)
        self.prev_btn.clicked.connect(self._prev_page)
        pager.addWidget(self.prev_btn)
        self.page_label = QLabel("Page 1")
        self.page_label.setTextFormat(_PLAIN_TEXT)
        self.page_label.setAlignment(_ALIGN_CENTER)
        pager.addWidget(self.page_label, 1)
        self.next_btn = QPushButton("Next")
        self.next_btn.setAutoDefault(False)
        self.next_btn.clicked.connect(self._next_page)
        pager.addWidget(self.next_btn)
        layout.addWidget(self.pager_widget)
        return panel

    def _build_right_pane(self) -> QWidget:
        container = QWidget()
        outer = QVBoxLayout(container)
        outer.setContentsMargins(6, 0, 0, 0)
        outer.setSpacing(8)

        self.empty_detail_label = _wrap("Pick a deck on the left to set up your import.")
        self.empty_detail_label.setAlignment(_ALIGN_CENTER)
        self.empty_detail_label.setStyleSheet("color: palette(placeholder-text); padding: 24px;")
        outer.addWidget(self.empty_detail_label)

        self.detail_scroll = QScrollArea()
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setFrameShape(_NO_FRAME)

        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 4, 0)
        body_layout.setSpacing(8)

        header_card = QFrame()
        header_card.setObjectName("jimp-header")
        header_row = QHBoxLayout(header_card)
        header_row.setContentsMargins(10, 8, 10, 8)
        header_row.setSpacing(10)
        self.detail_cover = QLabel()
        self.detail_cover.setFixedSize(56, 78)
        self.detail_cover.setAlignment(_ALIGN_CENTER)
        self.detail_cover.setStyleSheet(
            "border: 1px solid rgba(128, 128, 128, 0.32); border-radius: 4px; "
            "background: rgba(128, 128, 128, 0.10); font-size: 11px; font-weight: 600;"
        )
        header_row.addWidget(self.detail_cover)

        header_info = QVBoxLayout()
        header_info.setSpacing(2)
        self.detail_title = _wrap("")
        self.detail_title.setTextFormat(_PLAIN_TEXT)
        self.detail_title.setStyleSheet("font-size: 15px; font-weight: 600;")
        header_info.addWidget(self.detail_title)

        self.detail_subtitle = _wrap("")
        self.detail_subtitle.setTextFormat(_PLAIN_TEXT)
        self.detail_subtitle.setStyleSheet("font-size: 12px; color: palette(placeholder-text);")
        header_info.addWidget(self.detail_subtitle)

        self.detail_stats = _wrap("")
        self.detail_stats.setTextFormat(_PLAIN_TEXT)
        self.detail_stats.setStyleSheet("font-size: 12px;")
        header_info.addWidget(self.detail_stats)

        link_row = QHBoxLayout()
        link_row.setContentsMargins(0, 2, 0, 0)
        self.open_jiten_btn = QPushButton("View on jiten.moe ↗")
        self.open_jiten_btn.setObjectName("jimp-link")
        self.open_jiten_btn.setFlat(True)
        self.open_jiten_btn.setAutoDefault(False)
        self.open_jiten_btn.clicked.connect(self._open_on_jiten)
        link_row.addWidget(self.open_jiten_btn)
        link_row.addStretch(1)
        header_info.addLayout(link_row)
        header_row.addLayout(header_info, 1)
        body_layout.addWidget(header_card)

        self.subdeck_box = QWidget()
        sub_layout = QVBoxLayout(self.subdeck_box)
        sub_layout.setContentsMargins(0, 0, 0, 0)
        sub_layout.setSpacing(4)
        self.subdeck_title_label = QLabel("Deck or subdeck")
        self.subdeck_title_label.setTextFormat(_PLAIN_TEXT)
        self.subdeck_title_label.setStyleSheet("font-weight: 600;")
        sub_layout.addWidget(self.subdeck_title_label)
        sub_row = QHBoxLayout()
        sub_row.setSpacing(6)
        self.subdeck_combo = limit_list_height(QComboBox())
        self.subdeck_combo.currentIndexChanged.connect(self._on_subdeck_changed)
        sub_row.addWidget(self.subdeck_combo, 1)
        self.load_subdecks_btn = QPushButton("Load subdecks")
        self.load_subdecks_btn.setAutoDefault(False)
        self.load_subdecks_btn.clicked.connect(self._load_subdecks_clicked)
        sub_row.addWidget(self.load_subdecks_btn)
        sub_layout.addLayout(sub_row)
        body_layout.addWidget(self.subdeck_box)

        strat_group = QGroupBox("Words to include")
        strat_group.setObjectName("jimp-group")
        self._strat_group = strat_group
        strat_layout = QVBoxLayout(strat_group)
        strat_layout.setSpacing(7)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(6)
        self._mode_buttons: dict[str, QPushButton] = {}
        for mode_key, mode_label in (
            ("manual", "Manual"),
            ("occurrence", "Occurrences"),
            ("target", "Coverage %"),
        ):
            btn = QPushButton(mode_label)
            btn.setObjectName("jimp-mode")
            btn.setCheckable(True)
            btn.setAutoDefault(False)
            btn.clicked.connect(lambda _checked=False, mk=mode_key: self._select_mode(mk))
            self._mode_buttons[mode_key] = btn
            mode_row.addWidget(btn)
        strat_layout.addLayout(mode_row)

        self.manual_panel = QWidget()
        manual_form = form_layout(self.manual_panel)
        manual_form.setContentsMargins(0, 0, 0, 4)
        manual_form.setFieldGrowthPolicy(_FIELDS_AT_HINT)
        self.manual_type_combo = QComboBox()
        self.manual_type_combo.setSizeAdjustPolicy(_ADJUST_TO_CONTENTS)
        for dtype, dlabel in MANUAL_DOWNLOAD_TYPE_LABELS:
            self.manual_type_combo.addItem(dlabel, dtype)
        self.manual_type_combo.currentIndexChanged.connect(self._on_manual_type_changed)
        manual_form.addRow("Filter by", self.manual_type_combo)

        self._range_row_label = QLabel("Range")
        self.range_widget = QWidget()
        range_row = QHBoxLayout(self.range_widget)
        range_row.setContentsMargins(0, 0, 0, 0)
        range_row.setSpacing(6)
        self.min_freq_spin = QSpinBox()
        self.min_freq_spin.setRange(0, MAX_GLOBAL_FREQ)
        self.min_freq_spin.valueChanged.connect(self._on_option_changed)
        self.max_freq_spin = QSpinBox()
        self.max_freq_spin.setRange(0, MAX_GLOBAL_FREQ)
        self.max_freq_spin.valueChanged.connect(self._on_option_changed)
        range_row.addWidget(self.min_freq_spin)
        range_row.addWidget(QLabel("to"))
        range_row.addWidget(self.max_freq_spin)
        range_row.addStretch(1)
        manual_form.addRow(self._range_row_label, self.range_widget)
        self._manual_form = manual_form
        strat_layout.addWidget(self.manual_panel)

        self.occ_panel = QWidget()
        occ_form = form_layout(self.occ_panel)
        occ_form.setContentsMargins(0, 0, 0, 4)
        occ_form.setFieldGrowthPolicy(_FIELDS_AT_HINT)
        self.occ_op_combo = QComboBox()
        self.occ_op_combo.setSizeAdjustPolicy(_ADJUST_TO_CONTENTS)
        self.occ_op_combo.addItem("At least (≥)", "gte")
        self.occ_op_combo.addItem("At most (≤)", "lte")
        self.occ_op_combo.currentIndexChanged.connect(self._on_option_changed)
        occ_form.addRow("Condition", self.occ_op_combo)

        self.occ_threshold_spin = QSpinBox()
        self.occ_threshold_spin.setRange(1, 100000)
        self.occ_threshold_spin.valueChanged.connect(self._on_option_changed)
        occ_form.addRow("Occurrences", self.occ_threshold_spin)
        strat_layout.addWidget(self.occ_panel)

        self.target_panel = QWidget()
        target_form = form_layout(self.target_panel)
        target_form.setContentsMargins(0, 0, 0, 4)
        target_form.setFieldGrowthPolicy(_FIELDS_AT_HINT)
        self.target_pct_spin = QDoubleSpinBox()
        self.target_pct_spin.setRange(1.0, 100.0)
        self.target_pct_spin.setSingleStep(1.0)
        self.target_pct_spin.setDecimals(1)
        self.target_pct_spin.setSuffix("%")
        self.target_pct_spin.valueChanged.connect(self._on_option_changed)
        target_form.addRow("Target coverage", self.target_pct_spin)

        self.start_from_known_check = QCheckBox("Start from my mature coverage")
        self.start_from_known_check.toggled.connect(self._on_start_from_known_toggled)
        target_form.addRow(self.start_from_known_check)
        strat_layout.addWidget(self.target_panel)

        order_form = form_layout()
        order_form.setContentsMargins(0, 0, 0, 0)
        order_form.setFieldGrowthPolicy(_FIELDS_AT_HINT)
        self.order_combo = QComboBox()
        self.order_combo.setSizeAdjustPolicy(_ADJUST_TO_CONTENTS)
        for oid, olabel in DECK_ORDER_LABELS:
            self.order_combo.addItem(olabel, oid)
        self.order_combo.currentIndexChanged.connect(self._on_order_changed)
        order_form.addRow("Card order", self.order_combo)

        self._freq_source_label = QLabel("Frequency source")
        self.freq_source_combo = limit_list_height(QComboBox())
        self.freq_source_combo.setSizeAdjustPolicy(_ADJUST_TO_CONTENTS)
        self.freq_source_combo.addItem("Global", None)
        for mt_id, mt_label in MEDIA_TYPE_LABELS.items():
            self.freq_source_combo.addItem(mt_label, mt_id)
        self.freq_source_combo.currentIndexChanged.connect(self._on_option_changed)
        order_form.addRow(self._freq_source_label, self.freq_source_combo)
        self._order_form = order_form
        strat_layout.addLayout(order_form)
        body_layout.addWidget(strat_group)

        opt_group = QGroupBox("Options")
        opt_group.setObjectName("jimp-group")
        self._opt_group = opt_group
        opt_layout = QVBoxLayout(opt_group)
        opt_layout.setSpacing(7)  # macOS checkboxes have no space of their own.

        self.exclude_kana_check = QCheckBox("Exclude kana-only words")
        self.exclude_kana_check.toggled.connect(self._on_option_changed)
        opt_layout.addWidget(self.exclude_kana_check)

        self.exclude_sentences_check = QCheckBox("Exclude example sentences")
        self.exclude_sentences_check.toggled.connect(self._on_option_changed)
        opt_layout.addWidget(self.exclude_sentences_check)

        self.exclude_mature_check = QCheckBox("Exclude mature, mastered, and blacklisted words")
        self.exclude_mature_check.toggled.connect(self._on_option_changed)
        opt_layout.addWidget(self.exclude_mature_check)

        self.exclude_tracked_check = QCheckBox("Exclude all tracked words")
        self.exclude_tracked_check.toggled.connect(self._on_option_changed)
        opt_layout.addWidget(self.exclude_tracked_check)

        self.known_auto_note = _wrap(
            "Word exclusions are unavailable when starting from mature coverage."
        )
        self.known_auto_note.setStyleSheet("font-size: 11px; color: palette(placeholder-text);")
        opt_layout.addWidget(self.known_auto_note)
        body_layout.addWidget(opt_group)

        dest_group = QGroupBox("Anki options")
        dest_group.setObjectName("jimp-group")
        self._dest_group = dest_group
        dest_layout = QVBoxLayout(dest_group)
        dest_layout.setSpacing(5)

        parent_row = QHBoxLayout()
        self.use_parent_check = QCheckBox("Place under parent deck:")
        self.use_parent_check.toggled.connect(self._on_parent_changed)
        self.parent_edit = QLineEdit()
        self.parent_edit.setPlaceholderText("Jiten")
        self.parent_edit.setMinimumWidth(140)
        self.parent_edit.setMaximumWidth(260)
        self.parent_edit.textChanged.connect(self._update_destination_preview)
        parent_row.addWidget(self.use_parent_check)
        parent_row.addWidget(self.parent_edit)
        parent_row.addStretch(1)
        dest_layout.addLayout(parent_row)

        self.dest_preview_label = _wrap("")
        self.dest_preview_label.setTextFormat(_PLAIN_TEXT)
        self.dest_preview_label.setStyleSheet("font-size: 11px; color: palette(placeholder-text);")
        dest_layout.addWidget(self.dest_preview_label)

        self._notetype_box = QWidget()
        nt_outer = QVBoxLayout(self._notetype_box)
        nt_outer.setContentsMargins(0, 2, 0, 0)
        nt_outer.setSpacing(3)
        nt_row = QHBoxLayout()
        nt_row.setContentsMargins(0, 0, 0, 0)
        nt_row.setSpacing(6)
        nt_row.addWidget(QLabel("Note type:"))
        self.notetype_combo = limit_list_height(QComboBox())
        self.notetype_combo.setSizeAdjustPolicy(_ADJUST_TO_CONTENTS)
        self.notetype_combo.setMinimumWidth(140)
        self.notetype_combo.setMaximumWidth(260)
        self.notetype_combo.addItem("Jiten default", None)
        custom_notetypes_shown = 0
        for mid, name, _fields in self._notetypes:
            if is_default_jiten_notetype(name):
                continue
            self.notetype_combo.addItem(name, mid)
            custom_notetypes_shown += 1
        self.notetype_combo.currentIndexChanged.connect(self._on_notetype_changed)
        nt_row.addWidget(self.notetype_combo)
        self.map_fields_btn = QPushButton("Map fields…")
        self.map_fields_btn.setObjectName("jimp-secondary")
        self.map_fields_btn.setAutoDefault(False)
        self.map_fields_btn.setDefault(False)
        self.map_fields_btn.clicked.connect(self._on_map_fields_clicked)
        nt_row.addWidget(self.map_fields_btn)
        nt_row.addStretch(1)
        nt_outer.addLayout(nt_row)
        self.notetype_hint_label = _wrap("")
        self.notetype_hint_label.setTextFormat(_PLAIN_TEXT)
        self.notetype_hint_label.setStyleSheet("font-size: 11px; color: palette(placeholder-text);")
        nt_outer.addWidget(self.notetype_hint_label)
        hide_unless(self._notetype_box, custom_notetypes_shown > 0)
        self._sync_notetype_controls()
        dest_layout.addWidget(self._notetype_box)

        self.add_sync_check = QCheckBox("Add imported deck to Jiten Sync")
        self.add_sync_check.setToolTip(
            "Automatically add this deck to Jiten Sync after importing."
        )
        hide_unless(self.add_sync_check, self.settings.sync_enabled)
        dest_layout.addWidget(self.add_sync_check)
        body_layout.addWidget(dest_group)

        self.link_sync_check = _LinkSyncCheck()
        body_layout.addWidget(self.link_sync_check)

        body_layout.addStretch(1)
        self.detail_scroll.setWidget(body)
        outer.addWidget(self.detail_scroll, 1)

        line = QFrame()
        line.setFrameShape(_HLINE)
        outer.addWidget(line)

        footer_row = QHBoxLayout()
        footer_row.setSpacing(8)
        self.count_label = _wrap("Preview: -")
        self.count_label.setTextFormat(_PLAIN_TEXT)
        self.count_label.setStyleSheet("font-weight: 600;")
        footer_row.addWidget(self.count_label, 1)

        self.link_btn = QPushButton("Link existing deck…")
        self.link_btn.setObjectName("jimp-secondary")
        self.link_btn.setAutoDefault(False)
        self.link_btn.setToolTip(self._default_link_tooltip())
        self.link_btn.clicked.connect(self._link_clicked)
        hide_unless(self.link_btn, self.on_link_deck is not None and self.on_list_anki_decks is not None)
        footer_row.addWidget(self.link_btn)

        self.import_btn = QPushButton("Import deck")
        self.import_btn.setObjectName("jimp-primary")
        self.import_btn.setDefault(False)
        self.import_btn.setAutoDefault(False)
        self.import_btn.clicked.connect(self._import_clicked)
        footer_row.addWidget(self.import_btn)
        outer.addLayout(footer_row)

        self.import_status_label = _wrap("")
        self.import_status_label.setTextFormat(_PLAIN_TEXT)
        self.import_status_label.setStyleSheet("font-size: 11px;")
        outer.addWidget(self.import_status_label)

        self.detail_scroll.setVisible(False)
        self.link_btn.setEnabled(False)
        self.import_btn.setEnabled(False)
        return container

    def _effective_title_language(self) -> str:
        return self._preview_title_language or self.settings.title_language

    def _refresh_displayed_titles(self) -> None:
        title_lang = self._effective_title_language()
        for widget in self._row_widgets.values():
            widget.set_title_language(title_lang)
        self._rebuild_subdeck_combo()
        target = self._selected_target
        if target is not None:
            self._show_detail_titles(target)
            self._update_destination_preview()

    def _show_detail_titles(self, target: MediaDeck) -> None:
        title_lang = self._effective_title_language()
        root_deck = self._selected_root or target
        title = target.full_title_for(title_lang)
        if target.deck_id != root_deck.deck_id:
            title = join_titles(root_deck.title_for(title_lang), target.title_for(title_lang))
            subtitle = root_deck.secondary_title_for(title_lang)
        elif target.media_list_status is not None:
            subtitle = target.media_label
        else:
            subtitle = target.secondary_title_for(title_lang)
        self.detail_title.setText(title or f"Deck {target.deck_id}")
        self.detail_subtitle.setText(subtitle)
        self.detail_subtitle.setVisible(bool(subtitle))

    def set_preview_title_language(self, title_language: str | None) -> None:
        """Previews Media titles language live across deck rows, subdecks, and detail pane."""
        old_lang = self._effective_title_language()
        self._preview_title_language = title_language
        new_lang = self._effective_title_language()
        if old_lang != new_lang:
            self._refresh_displayed_titles()

    def update_settings(self, settings: Settings) -> None:
        prev_key = self.settings.account_key_id
        prev_lang = self._effective_title_language()
        self._preview_title_language = None
        self.settings = settings
        self._apply_settings_to_ui()
        if prev_key != settings.account_key_id:
            self._has_plus = True
            self._check_plus()
            self._clear_selection()
            self._offset = 0
            self._load_decks(offset=0)
        elif prev_lang != settings.title_language:
            self._refresh_displayed_titles()

    def _clear_selection(self) -> None:
        self._subdeck_timer.stop()
        self._detail_req_id += 1
        self._selected_root = None
        self._selected_target = None
        self.detail_scroll.setVisible(False)
        self.empty_detail_label.setVisible(True)
        self._refresh_count()
        self._set_import_status("")

    def _has_key(self) -> bool:
        return bool(self.settings.api_key.strip())

    def _sync_source_controls(self) -> None:
        is_study = self._source == "study_decks"
        self.media_combo.setVisible(not is_study)
        self.sort_combo.setVisible(not is_study)
        self.sort_dir_btn.setVisible(not is_study)
        self.pager_widget.setVisible(not is_study)
        self.search_edit.setPlaceholderText("Filter Study Decks…" if is_study else "Search Jiten titles…")

    def _apply_settings_to_ui(self) -> None:
        self._updating_controls = True
        try:
            has_key = self._has_key()
            imp = self.settings.importer
            for key, btn in self._source_buttons.items():
                if key in AUTH_ONLY_SOURCES:
                    btn.setEnabled(has_key)
                    btn.setToolTip(
                        "" if has_key else "Add a Jiten API key in Settings to browse your personal lists."
                    )
                else:
                    btn.setEnabled(True)
            if not has_key and self._source in AUTH_ONLY_SOURCES:
                self._source = "catalog"
            for key, btn in self._source_buttons.items():
                btn.setChecked(key == self._source)
            self._sync_source_controls()

            current_sort = self.sort_combo.currentData() or "popularity"
            self.sort_combo.clear()
            sort_choices = list(PUBLIC_SORTS) + (list(AUTH_EXTRA_SORTS) if has_key else [])
            for sort_key, sort_label, _default_dir in sort_choices:
                self.sort_combo.addItem(f"Sort: {sort_label}", sort_key)
            idx = self.sort_combo.findData(current_sort)
            if idx >= 0:
                self.sort_combo.setCurrentIndex(idx)
            else:
                self.sort_combo.setCurrentIndex(0)
                self._sort_order = sort_choices[0][2]
            self._sync_sort_dir_button()

            if not has_key and self._options.mode == "target":
                self._options.mode = "manual"
            self._mode_buttons["target"].setEnabled(has_key)
            self._mode_buttons["target"].setToolTip(
                "" if has_key else "Add a Jiten API key in Settings to use target coverage mode."
            )

            self._load_options_into_widgets()

            self.use_parent_check.setChecked(imp.use_parent_deck)
            self.parent_edit.setText(imp.parent_deck)
            self.parent_edit.setEnabled(imp.use_parent_deck)
            self.add_sync_check.setChecked(imp.add_to_jiten_sync)
            self.add_sync_check.setVisible(self.settings.sync_enabled)
        finally:
            self._updating_controls = False

        self._sync_strategy_visibility()
        self._sync_link_button_label()
        self._update_destination_preview()
        if self._selected_target is not None:
            self._refresh_count()

    def _load_options_into_widgets(self) -> None:
        opt = self._options
        for mk, btn in self._mode_buttons.items():
            btn.setChecked(mk == opt.mode)
        idx = self.manual_type_combo.findData(opt.manual_type)
        if idx >= 0:
            self.manual_type_combo.setCurrentIndex(idx)
        self.min_freq_spin.setValue(opt.min_frequency)
        self.max_freq_spin.setValue(opt.max_frequency)
        fs_idx = self.freq_source_combo.findData(opt.frequency_source)
        self.freq_source_combo.setCurrentIndex(fs_idx if fs_idx >= 0 else 0)

        op_idx = self.occ_op_combo.findData(opt.occurrence_op)
        self.occ_op_combo.setCurrentIndex(op_idx if op_idx >= 0 else 0)
        self.occ_threshold_spin.setValue(opt.occurrence_threshold)

        self.target_pct_spin.setValue(opt.target_percentage)
        self.start_from_known_check.setChecked(opt.start_from_known)

        ord_idx = self.order_combo.findData(opt.order)
        if ord_idx >= 0:
            self.order_combo.setCurrentIndex(ord_idx)

        self.exclude_kana_check.setChecked(opt.exclude_kana)
        self.exclude_sentences_check.setChecked(opt.exclude_example_sentences)
        self.exclude_mature_check.setChecked(opt.exclude_mature_mastered_blacklisted)
        self.exclude_tracked_check.setChecked(opt.exclude_all_tracked_words)

    def _chosen_max_freq(self) -> int:
        """The top of the range to save, which can be higher than the deck's current size shown in the box."""
        shown = self.max_freq_spin.value()
        if shown < self.max_freq_spin.maximum():
            return shown
        if self._desired_max_freq > shown:
            return self._desired_max_freq
        return open_ended_max(shown)

    def _read_options_from_widgets(self) -> DownloadOptions:
        is_static_study = (
            self._selected_target is not None
            and self._selected_target.study_deck_type in (STUDY_DECK_TYPE_STATIC_LIST, STUDY_DECK_TYPE_SMART)
        )
        return DownloadOptions(
            mode=self._options.mode,
            manual_type=int(self.manual_type_combo.currentData() or DOWNLOAD_TYPE_FULL),
            order=int(self.order_combo.currentData() or 3),
            min_frequency=self.min_freq_spin.value(),
            max_frequency=self._chosen_max_freq(),
            frequency_source=None if is_static_study else self.freq_source_combo.currentData(),
            occurrence_op=str(self.occ_op_combo.currentData() or "gte"),
            occurrence_threshold=self.occ_threshold_spin.value(),
            target_percentage=round(self.target_pct_spin.value(), 1),
            start_from_known=self.start_from_known_check.isChecked(),
            exclude_kana=self.exclude_kana_check.isChecked(),
            exclude_example_sentences=self.exclude_sentences_check.isChecked(),
            exclude_mature_mastered_blacklisted=self.exclude_mature_check.isChecked(),
            exclude_all_tracked_words=self.exclude_tracked_check.isChecked(),
        )

    def _sync_sort_dir_button(self) -> None:
        self.sort_dir_btn.setText("Desc ↓" if self._sort_order == 1 else "Asc ↑")

    def _select_source(self, source: str) -> None:
        if source in AUTH_ONLY_SOURCES and not self._has_key():
            return
        self._search_timer.stop()
        self._source = source
        for key, btn in self._source_buttons.items():
            btn.setChecked(key == source)
        self._sync_source_controls()
        self.combined_list_btn.setVisible(False)
        self._load_decks(offset=0)

    def _on_search_changed(self) -> None:
        self._search_timer.start()

    def _on_search_enter(self) -> None:
        self._search_timer.stop()
        self._reset_and_load()

    def _on_sort_changed(self) -> None:
        if self._updating_controls:
            return
        sort_key = str(self.sort_combo.currentData() or "popularity")
        for key, _label, default_dir in list(PUBLIC_SORTS) + list(AUTH_EXTRA_SORTS):
            if key == sort_key:
                self._sort_order = default_dir
                break
        self._sync_sort_dir_button()
        self._reset_and_load()

    def _toggle_sort_order(self) -> None:
        self._sort_order = 0 if self._sort_order == 1 else 1
        self._sync_sort_dir_button()
        self._reset_and_load()

    def _reset_and_load(self) -> None:
        if self._updating_controls:
            return
        self._search_timer.stop()
        self._load_decks(offset=0)

    def _prev_page(self) -> None:
        if self._offset <= 0:
            return
        if self._search_timer.isActive():
            self._reset_and_load()
            return
        self._load_decks(offset=max(0, self._offset - self._page_size))

    def _next_page(self) -> None:
        if self._offset + len(self._decks) >= self._total_items:
            return
        # The search text just changed, so show its first page instead of skipping to the second.
        if self._search_timer.isActive():
            self._reset_and_load()
            return
        self._load_decks(offset=self._offset + self._page_size)

    def _load_decks(self, *, offset: int | None = None) -> None:
        self._list_req_id += 1
        req_id = self._list_req_id
        req_offset = self._offset if offset is None else max(0, int(offset))
        self.list_status_label.setText("Loading decks…")
        self.prev_btn.setEnabled(False)
        self.next_btn.setEnabled(False)

        query = {
            "source": self._source,
            "title_filter": self.search_edit.text().strip(),
            "media_type": self.media_combo.currentData(),
            "sort_by": str(self.sort_combo.currentData() or "popularity"),
            "sort_order": self._sort_order,
            "limit": self._page_size,
            "offset": req_offset,
        }

        def done(page: DeckPage | None, error: Exception | None) -> None:
            try:
                if req_id != self._list_req_id:
                    return
                if error is not None or page is None:
                    msg = str(error) if isinstance(error, JitenError) else f"Could not load decks: {error}"
                    self._populate_deck_list(DeckPage(decks=[], total_items=0, page_size=self._page_size, offset=0))
                    self.list_status_label.setText(msg)
                    self._update_pager()
                    return
                self._populate_deck_list(page)
            except RuntimeError:
                pass

        self.on_fetch_decks(query, done)

    def _populate_deck_list(self, page: DeckPage) -> None:
        prev_selected_id = self._selected_root.deck_id if self._selected_root is not None else None
        self._decks = page.decks
        self._total_items = page.total_items
        self._offset = page.offset
        self._row_widgets.clear()

        self.deck_list.blockSignals(True)
        self.deck_list.clear()
        show_cov = self._has_key()
        title_lang = self._effective_title_language()
        linked_ids = self.on_get_linked_ids() if self.on_get_linked_ids is not None else set()
        linked_study_ids = self.on_get_linked_study_ids() if self.on_get_linked_study_ids is not None else None
        selected_row = -1
        for idx, deck in enumerate(self._decks):
            item = QListWidgetItem()
            widget = _DeckRowWidget(
                deck,
                title_language=title_lang,
                show_coverage=show_cov,
                in_anki=self._is_deck_in_anki(deck, linked_ids, linked_study_ids),
            )
            item.setSizeHint(QSize(0, 74 if show_cov else 64))
            item.setData(_USER_ROLE, deck.deck_id)
            self.deck_list.addItem(item)
            self.deck_list.setItemWidget(item, widget)
            self._row_widgets[deck.deck_id] = widget
            if deck.deck_id == prev_selected_id:
                selected_row = idx
            if deck.cover_name:
                self._request_row_cover(deck.deck_id, deck.cover_name)
        self.deck_list.blockSignals(False)

        self._update_pager()
        self._update_combined_list_button()
        if not self._decks:
            self._clear_selection()
            if self._source == "study_decks" and not self.search_edit.text().strip():
                self.list_status_label.setText("No Study Decks found on your Jiten account.")
            else:
                self.list_status_label.setText("No matching decks found.")
            return
        start = self._offset + 1
        end = self._offset + len(self._decks)
        self.list_status_label.setText(f"Showing {start:,}-{end:,} of {self._total_items:,}")

        if selected_row >= 0:
            self.deck_list.setCurrentRow(selected_row)
        else:
            self.deck_list.setCurrentRow(0)

    def _request_row_cover(self, deck_id: int, cover_name: str) -> None:
        def loaded(data: bytes | None) -> None:
            if not data:
                return
            try:
                widget = self._row_widgets.get(deck_id)
                if widget is not None:
                    widget.set_cover_bytes(data)
            except RuntimeError:
                pass

        self.on_load_cover(cover_name, loaded)

    def _request_detail_cover(self, target_deck_id: int, cover_name: str) -> None:
        def loaded(data: bytes | None) -> None:
            if not data:
                return
            try:
                if self._selected_target is not None and self._selected_target.deck_id == target_deck_id:
                    pix = _scaled_pixmap(data, 56, 78, self.devicePixelRatioF())
                    if pix is not None:
                        self.detail_cover.setText("")
                        self.detail_cover.setPixmap(pix)
            except RuntimeError:
                pass

        self.on_load_cover(cover_name, loaded)

    def _update_pager(self) -> None:
        if self._source == "study_decks":
            self.pager_widget.setVisible(False)
            self.page_label.setText("Page 1 / 1")
            self.prev_btn.setEnabled(False)
            self.next_btn.setEnabled(False)
            return
        self.pager_widget.setVisible(True)
        current_page = (self._offset // self._page_size) + 1
        total_pages = max(1, (self._total_items + self._page_size - 1) // self._page_size)
        self.page_label.setText(f"Page {current_page} / {total_pages}")
        self.prev_btn.setEnabled(self._offset > 0)
        self.next_btn.setEnabled(self._offset + len(self._decks) < self._total_items)

    def _has_active_list_filters(self) -> bool:
        return bool(self.search_edit.text().strip()) or self.media_combo.currentData() is not None

    def _update_combined_list_button(self) -> None:
        status_id = MEDIA_LIST_STATUS_IDS.get(self._source)
        if status_id is None or not self._has_key():
            self.combined_list_btn.setVisible(False)
            return
        filtered = self._has_active_list_filters()
        if not filtered and self._total_items <= 0:
            self.combined_list_btn.setVisible(False)
            return
        label = dict(SOURCE_TABS).get(self._source, self._source.title())
        if filtered:
            self.combined_list_btn.setText(f"Select combined {label} deck (all decks)")
        else:
            noun = "deck" if self._total_items == 1 else "decks"
            self.combined_list_btn.setText(f"Select combined {label} deck ({self._total_items:,} {noun})")
        self.combined_list_btn.setVisible(True)

    def _select_combined_list(self) -> None:
        status_id = MEDIA_LIST_STATUS_IDS.get(self._source)
        if status_id is None or not self._has_key():
            return
        label = dict(SOURCE_TABS).get(self._source, self._source.title())
        if self._has_active_list_filters():
            type_label = f"Combined {label} list (all decks)"
        else:
            deck_count = max(1, self._total_items)
            noun = "deck" if deck_count == 1 else "decks"
            type_label = f"Combined {label} list ({deck_count:,} {noun})"
        combined = MediaDeck(
            deck_id=-status_id,
            media_type=0,
            original_title=f"Jiten - {label}",
            romaji_title=f"Jiten - {label}",
            english_title=f"Jiten - {label}",
            unique_word_count=0,
            difficulty=-1.0,
            children_deck_count=0,
            media_list_status=status_id,
            study_deck_type_label=type_label,
        )
        self.deck_list.blockSignals(True)
        self.deck_list.clearSelection()
        self.deck_list.setCurrentRow(-1)
        self.deck_list.blockSignals(False)
        self._select_root_deck(combined)

    def _on_deck_row_selected(self, row: int) -> None:
        if row < 0 or row >= len(self._decks):
            return
        self._select_root_deck(self._decks[row])

    def _select_root_deck(self, deck: MediaDeck) -> None:
        self._subdeck_timer.stop()
        self._selected_root = deck
        self._subdecks = []
        self._subdecks_total = deck.children_deck_count
        self._subdecks_loaded = False
        self._subdecks_loading = False
        self._detail_req_id += 1
        self._set_import_status("", ok=None)

        cached_detail = self.on_get_cached_detail(deck.deck_id) if deck.children_deck_count > 0 else None
        if cached_detail is not None:
            self._subdecks = list(cached_detail.subdecks)
            self._subdecks_total = cached_detail.total_items
            self._subdecks_loaded = True
        elif deck.children_deck_count > 0:
            self._subdecks_loading = True
            self._subdeck_timer.start()

        self._rebuild_subdeck_combo()
        self._select_target_deck(deck)

    def _rebuild_subdeck_combo(self) -> None:
        deck = self._selected_root
        if deck is None or deck.children_deck_count <= 0:
            self.subdeck_box.setVisible(False)
            return

        title_lang = self._effective_title_language()
        selected_id = self._selected_target.deck_id if self._selected_target is not None else deck.deck_id
        self.subdeck_box.setVisible(True)
        self.subdeck_combo.blockSignals(True)
        self.subdeck_combo.clear()
        u_word = "unique word" if deck.unique_word_count == 1 else "unique words"
        self.subdeck_combo.addItem(f"Full deck ({deck.unique_word_count:,} {u_word})", deck.deck_id)
        for sub in self._subdecks:
            sub_title = sub.title_for(title_lang) or sub.original_title or f"Subdeck {sub.deck_id}"
            self.subdeck_combo.addItem(f"{sub_title} ({sub.unique_word_count:,} unique)", sub.deck_id)
        restore_idx = self.subdeck_combo.findData(selected_id)
        self.subdeck_combo.setCurrentIndex(restore_idx if restore_idx >= 0 else 0)
        self.subdeck_combo.blockSignals(False)

        if self._subdecks_loading and not self._subdecks_loaded:
            sub_word = "subdeck" if deck.children_deck_count == 1 else "subdecks"
            self.subdeck_title_label.setText(f"Deck or subdeck (loading {deck.children_deck_count} {sub_word}…)")
            self.load_subdecks_btn.setVisible(False)
        elif not self._subdecks_loaded:
            self.subdeck_title_label.setText("Deck or subdeck")
            self.load_subdecks_btn.setText("Retry subdecks")
            self.load_subdecks_btn.setEnabled(True)
            self.load_subdecks_btn.setVisible(True)
        elif len(self._subdecks) < self._subdecks_total:
            self.subdeck_title_label.setText(f"Deck or subdeck ({len(self._subdecks)} of {self._subdecks_total} subdecks)")
            self.load_subdecks_btn.setText(f"Load more ({len(self._subdecks)}/{self._subdecks_total})")
            self.load_subdecks_btn.setEnabled(not self._subdecks_loading)
            self.load_subdecks_btn.setVisible(True)
        else:
            count = len(self._subdecks)
            sub_word = "subdeck" if count == 1 else "subdecks"
            self.subdeck_title_label.setText(f"Deck or subdeck ({count} {sub_word})")
            self.load_subdecks_btn.setVisible(False)

    def _load_subdecks_clicked(self) -> None:
        self._subdeck_timer.stop()
        self._fetch_subdecks(open_popup=True)

    def _fetch_subdecks(self, *, open_popup: bool) -> None:
        if self._selected_root is None:
            return
        deck_id = self._selected_root.deck_id
        offset = len(self._subdecks) if self._subdecks_loaded else 0
        self._detail_req_id += 1
        req_id = self._detail_req_id
        self._subdecks_loading = True
        if self.load_subdecks_btn.isVisible():
            self.load_subdecks_btn.setEnabled(False)
            self.load_subdecks_btn.setText("Loading…")

        def done(page: DeckDetailPage | None, error: Exception | None) -> None:
            try:
                if req_id != self._detail_req_id:
                    return
                self._subdecks_loading = False
                if error is not None or page is None:
                    if open_popup:
                        self._set_import_status(str(error or "Could not load subdecks."), ok=False)
                    self._rebuild_subdeck_combo()
                    return
                seen = {d.deck_id for d in self._subdecks}
                added = 0
                for sub in page.subdecks:
                    if sub.deck_id not in seen:
                        seen.add(sub.deck_id)
                        self._subdecks.append(sub)
                        added += 1
                if offset > 0 and added == 0:
                    self._subdecks_total = len(self._subdecks)
                else:
                    self._subdecks_total = max(page.total_items, len(self._subdecks))
                self._subdecks_loaded = True
                self._rebuild_subdeck_combo()
                if open_popup and self.isVisible() and self._subdecks:
                    self.subdeck_combo.showPopup()
            except RuntimeError:
                pass

        self.on_fetch_detail(deck_id, offset, done)

    def _on_subdeck_changed(self, idx: int) -> None:
        if self._selected_root is None or idx < 0:
            return
        if idx == 0:
            self._select_target_deck(self._selected_root)
            return
        sub_idx = idx - 1
        if 0 <= sub_idx < len(self._subdecks):
            self._select_target_deck(self._subdecks[sub_idx])

    def _select_target_deck(self, target: MediaDeck) -> None:
        self._selected_target = target
        self.empty_detail_label.setVisible(False)
        self.detail_scroll.setVisible(True)

        root_deck = self._selected_root or target
        self._show_detail_titles(target)

        if target.media_list_status is not None:
            stats_parts: list[str] = []
        elif target.study_deck_id is not None:
            w_noun = "word" if target.unique_word_count == 1 else "words"
            stats_parts = [target.media_label, f"{target.unique_word_count:,} {w_noun}"]
        else:
            u_word = "unique word" if target.unique_word_count == 1 else "unique words"
            stats_parts = [
                target.media_label,
                f"Difficulty {_format_difficulty(target.difficulty)}",
                f"{target.unique_word_count:,} {u_word}",
            ]
            if target.word_count:
                stats_parts.append(f"{target.word_count:,} total")
        if self._has_key() and target.media_list_status is None:
            stats_parts.append(f"Coverage {target.total_coverage:.1f}%")
        self.detail_stats.setText(" · ".join(stats_parts))
        self.detail_stats.setVisible(bool(stats_parts))

        cover_name = (
            target.cover_name
            if resolve_cover_url(target.cover_name, self.settings.base_url)
            else root_deck.cover_name
        )
        self.detail_cover.setPixmap(QPixmap())
        self.detail_cover.setText(target.media_label[:3].upper())
        if cover_name:
            self._request_detail_cover(target.deck_id, cover_name)

        self._updating_controls = True
        try:
            is_static_study = target.study_deck_type in (STUDY_DECK_TYPE_STATIC_LIST, STUDY_DECK_TYPE_SMART)
            cur_dtype = int(self.manual_type_combo.currentData() or DOWNLOAD_TYPE_FULL)
            if is_static_study:
                if self._saved_media_manual_type is None:
                    self._saved_media_manual_type = cur_dtype
                full_idx = self.manual_type_combo.findData(DOWNLOAD_TYPE_FULL)
                if full_idx >= 0:
                    self.manual_type_combo.setCurrentIndex(full_idx)
            elif self._saved_media_manual_type is not None:
                restore_idx = self.manual_type_combo.findData(self._saved_media_manual_type)
                self._saved_media_manual_type = None
                if restore_idx >= 0:
                    self.manual_type_combo.setCurrentIndex(restore_idx)

            dtype = int(self.manual_type_combo.currentData() or DOWNLOAD_TYPE_FULL)
            if dtype != DOWNLOAD_TYPE_TOP_GLOBAL_FREQ:
                use_unbounded = (
                    target.media_list_status is not None
                    or target.study_deck_type in (STUDY_DECK_TYPE_MEDIA, STUDY_DECK_TYPE_MEDIA_GROUP)
                    or target.unique_word_count <= 0
                )
                max_val = MAX_GLOBAL_FREQ if use_unbounded else max(1, target.unique_word_count)
                desired_min = self._desired_min_freq
                desired_max = self._desired_max_freq or min(max_val, DEFAULT_MAX_DECK_RANGE)
                self.min_freq_spin.setRange(0, max_val)
                self.max_freq_spin.setRange(0, max_val)
                display_max = min(max_val, desired_max) if desired_max > 0 else min(max_val, DEFAULT_MAX_DECK_RANGE)
                display_min = desired_min if 0 <= desired_min < display_max else 0
                self.min_freq_spin.setValue(display_min)
                self.max_freq_spin.setValue(display_max)
            else:
                self.min_freq_spin.setRange(1, MAX_GLOBAL_FREQ)
                self.max_freq_spin.setRange(1, MAX_GLOBAL_FREQ)
                self.min_freq_spin.setValue(max(1, min(MAX_GLOBAL_FREQ, self._desired_min_freq or DEFAULT_GLOBAL_MIN_FREQ)))
                self.max_freq_spin.setValue(max(1, min(MAX_GLOBAL_FREQ, self._desired_max_freq or DEFAULT_GLOBAL_MAX_FREQ)))

            self._sync_target_coverage_bounds()
            if target.media_list_status is None and target.study_deck_id is None:
                self.start_from_known_check.setText(f"Start from my mature coverage ({target.coverage:.1f}%)")
            else:
                self.start_from_known_check.setText("Start from my mature coverage")

            has_sent = target.has_example_sentences
            self.exclude_sentences_check.setEnabled(has_sent)
            no_sent_reason = "none for this deck" if target.study_deck_id is not None else "none for this media type"
            self.exclude_sentences_check.setText(
                "Exclude example sentences"
                if has_sent
                else f"Exclude example sentences ({no_sent_reason})"
            )
            self._rebuild_order_combo(target)
        finally:
            self._updating_controls = False

        self._options = self._read_options_from_widgets()
        self._sync_strategy_visibility()
        self._sync_link_button_label()
        self._update_destination_preview()
        self._refresh_count()

    def _rebuild_order_combo(self, target: MediaDeck | None) -> None:
        is_smart = target is not None and target.study_deck_type == STUDY_DECK_TYPE_SMART
        is_static = target is not None and target.study_deck_type in (
            STUDY_DECK_TYPE_STATIC_LIST,
            STUDY_DECK_TYPE_SMART,
        )
        offers_sentence_unlock = target is None or (
            target.media_list_status is None
            and (target.study_deck_id is None or target.study_deck_type == STUDY_DECK_TYPE_MEDIA)
        )
        wanted = self._desired_order
        if is_static:
            items: list[tuple[int, str]] = [
                (ORDER_IMPORT_ORDER, "Smart order" if is_smart else "Import order"),
                (ORDER_DECK_FREQ, "Deck frequency"),
                (ORDER_GLOBAL_FREQ, "Global frequency"),
                (ORDER_RANDOM, "Random"),
            ]
        else:
            items = [
                (ORDER_DECK_FREQ, "Deck frequency"),
                (ORDER_CHRONOLOGICAL, "Chronological"),
                (ORDER_GLOBAL_FREQ, "Global frequency"),
            ]
            if offers_sentence_unlock:
                items.append((ORDER_SENTENCE_UNLOCK, "Sentence unlock (Jiten+)"))
            items.append((ORDER_RANDOM, "Random"))

        self.order_combo.blockSignals(True)
        self.order_combo.clear()
        for oid, olabel in items:
            self.order_combo.addItem(olabel, oid)
        unlock_idx = self.order_combo.findData(ORDER_SENTENCE_UNLOCK)
        if unlock_idx >= 0 and not self._has_plus:
            self.order_combo.model().item(unlock_idx).setEnabled(False)
            if wanted == ORDER_SENTENCE_UNLOCK:
                wanted = ORDER_DECK_FREQ
        if is_static and self._desired_list_order is not None:
            wanted = self._desired_list_order
        elif is_static and wanted in (ORDER_DECK_FREQ, ORDER_CHRONOLOGICAL, ORDER_SENTENCE_UNLOCK):
            wanted = ORDER_IMPORT_ORDER
        idx = self.order_combo.findData(wanted)
        self.order_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.order_combo.blockSignals(False)

    def _sync_target_coverage_bounds(self) -> None:
        if self._selected_target is None:
            return
        min_cov = min_target_coverage_for(self._selected_target, self.start_from_known_check.isChecked())
        desired = self._desired_target_pct
        self.target_pct_spin.setMinimum(min_cov)
        if desired <= min_cov:
            self.target_pct_spin.setValue(min(100.0, max(min_cov, round(min_cov + 5.0, 1))))
        else:
            self.target_pct_spin.setValue(min(100.0, desired))

    def _select_mode(self, mode: str) -> None:
        if mode == "target" and not self._has_key():
            return
        self._options.mode = mode
        for mk, btn in self._mode_buttons.items():
            btn.setChecked(mk == mode)
        self._sync_strategy_visibility()
        self._on_option_changed()

    def _on_manual_type_changed(self) -> None:
        if self._updating_controls:
            return
        dtype = int(self.manual_type_combo.currentData() or DOWNLOAD_TYPE_FULL)
        self._updating_controls = True
        try:
            if dtype == DOWNLOAD_TYPE_TOP_GLOBAL_FREQ:
                self.min_freq_spin.setRange(1, MAX_GLOBAL_FREQ)
                self.max_freq_spin.setRange(1, MAX_GLOBAL_FREQ)
                self.min_freq_spin.setValue(DEFAULT_GLOBAL_MIN_FREQ)
                self.max_freq_spin.setValue(DEFAULT_GLOBAL_MAX_FREQ)
                self._desired_max_freq = DEFAULT_GLOBAL_MAX_FREQ
            elif self._selected_target is not None:
                use_unbounded = (
                    self._selected_target.media_list_status is not None
                    or self._selected_target.study_deck_type in (STUDY_DECK_TYPE_MEDIA, STUDY_DECK_TYPE_MEDIA_GROUP)
                    or self._selected_target.unique_word_count <= 0
                )
                max_val = MAX_GLOBAL_FREQ if use_unbounded else max(1, self._selected_target.unique_word_count)
                self.min_freq_spin.setRange(0, max_val)
                self.max_freq_spin.setRange(0, max_val)
                self.min_freq_spin.setValue(0)
                self.max_freq_spin.setValue(min(max_val, DEFAULT_MAX_DECK_RANGE))
                self._desired_max_freq = DEFAULT_MAX_DECK_RANGE
        finally:
            self._updating_controls = False
        self._sync_strategy_visibility()
        self._on_option_changed()

    def _on_start_from_known_toggled(self) -> None:
        if self._updating_controls:
            return
        self._updating_controls = True
        try:
            self._sync_target_coverage_bounds()
        finally:
            self._updating_controls = False
        self._sync_strategy_visibility()
        self._options = self._read_options_from_widgets()
        self._refresh_count()

    def _on_order_changed(self) -> None:
        if self._updating_controls:
            return
        order = int(self.order_combo.currentData() or ORDER_DECK_FREQ)
        if self.order_combo.findData(ORDER_IMPORT_ORDER) >= 0:
            self._desired_list_order = order
        else:
            self._desired_order = order
        self._sync_strategy_visibility()
        self._on_option_changed()

    def _sync_strategy_visibility(self) -> None:
        is_global_dyn = (
            self._selected_target is not None
            and self._selected_target.study_deck_type == STUDY_DECK_TYPE_GLOBAL_DYNAMIC
        )
        self._strat_group.setVisible((not is_global_dyn) and (not self._in_link_mode()))
        mode = self._options.mode
        self.manual_panel.setVisible(mode == "manual")
        self.occ_panel.setVisible(mode == "occurrence")
        self.target_panel.setVisible(mode == "target")

        dtype = int(self.manual_type_combo.currentData() or DOWNLOAD_TYPE_FULL)
        order = int(self.order_combo.currentData() or 3)
        is_static_study = (
            self._selected_target is not None
            and self._selected_target.study_deck_type in (STUDY_DECK_TYPE_STATIC_LIST, STUDY_DECK_TYPE_SMART)
        )
        show_range = mode == "manual" and dtype != DOWNLOAD_TYPE_FULL
        show_freq_source = (not is_static_study) and (
            (mode == "manual" and dtype == DOWNLOAD_TYPE_TOP_GLOBAL_FREQ) or order == ORDER_GLOBAL_FREQ
        )
        _set_form_row_visible(self._manual_form, self._range_row_label, self.range_widget, show_range)
        _set_form_row_visible(self._order_form, self._freq_source_label, self.freq_source_combo, show_freq_source)

        has_key = self._has_key()
        opt_for_check = self._read_options_from_widgets()
        apply_excl = True if is_global_dyn else exclusions_apply(opt_for_check)

        self.exclude_kana_check.setVisible(apply_excl)
        self.exclude_mature_check.setVisible(apply_excl)
        self.exclude_tracked_check.setVisible(apply_excl)
        self.known_auto_note.setVisible(not apply_excl)

        self.exclude_mature_check.setEnabled(has_key)
        self.exclude_tracked_check.setEnabled(has_key)
        if not has_key:
            self.exclude_mature_check.setToolTip("Requires a Jiten API key in Settings.")
            self.exclude_tracked_check.setToolTip("Requires a Jiten API key in Settings.")
        else:
            self.exclude_mature_check.setToolTip("")
            self.exclude_tracked_check.setToolTip("")

    def _on_option_changed(self) -> None:
        if self._updating_controls:
            return
        self._options = self._read_options_from_widgets()
        self._desired_min_freq = self._options.min_frequency
        self._desired_max_freq = self._options.max_frequency
        self._desired_target_pct = self._options.target_percentage
        self._refresh_count()

    def _on_parent_changed(self, checked: bool) -> None:
        self.parent_edit.setEnabled(checked)
        self._update_destination_preview()

    def _effective_parent_deck(self) -> str:
        if not self.use_parent_check.isChecked():
            return ""
        return normalize_parent_deck(self.parent_edit.text())

    def _subdeck_name_prefix(self) -> str:
        if (
            self._selected_root is not None
            and self._selected_target is not None
            and self._selected_target.deck_id != self._selected_root.deck_id
        ):
            return self._selected_root.title_for(self._effective_title_language())
        if self._selected_target is not None:
            return self._selected_target.parent_title_for(self._effective_title_language())
        return ""

    def _desired_deck_name(self) -> str:
        if self._selected_target is None:
            return ""
        lang = self._effective_title_language()
        raw_leaf = self._selected_target.title_for(lang) or self._selected_target.original_title
        deck_name = " ".join(raw_leaf.replace("::", " - ").split()).strip()
        prefix = " ".join(self._subdeck_name_prefix().replace("::", " - ").split()).strip()
        if prefix and not deck_name.lower().startswith(prefix.lower()):
            deck_name = f"{prefix} - {deck_name}"
        return deck_name

    def _update_destination_preview(self) -> None:
        if self._selected_target is None:
            self.dest_preview_label.setText("")
            return
        deck_name = self._desired_deck_name()
        parent = self._effective_parent_deck()
        dest = f"{parent}::{deck_name}" if parent else deck_name
        self.dest_preview_label.setText(f"Deck name in Anki: {dest}")

    def _refresh_count(self) -> None:
        self._count_timer.stop()
        self._count_req_id += 1
        if self._in_link_mode():
            self._current_count = None
            self._sync_import_button()
            return
        if self._selected_target is None:
            self._current_count = None
            self.count_label.setText("Preview: -")
            self._sync_import_button()
            return

        local = (
            None
            if (self._selected_target.study_deck_id is not None or self._selected_target.media_list_status is not None)
            else local_word_count(self._selected_target, self._options, authenticated=self._has_key())
        )
        if local is not None:
            self._current_count = local
            self._set_count_display(local)
            return

        try:
            payload = build_download_payload(
                self._options,
                authenticated=self._has_key(),
                has_example_sentences=self._selected_target.has_example_sentences,
                is_global_dynamic=(self._selected_target.study_deck_type == STUDY_DECK_TYPE_GLOBAL_DYNAMIC),
            )
        except JitenError as exc:
            self._current_count = None
            self.count_label.setText(str(exc))
            self._sync_import_button()
            return

        study_id = self._selected_target.study_deck_id
        list_status = self._selected_target.media_list_status
        if list_status is not None:
            cached = self.on_get_cached_count(self._selected_target.deck_id, payload, media_list_status=list_status)
        elif study_id is not None:
            cached = self.on_get_cached_count(self._selected_target.deck_id, payload, study_deck_id=study_id)
        else:
            cached = self.on_get_cached_count(self._selected_target.deck_id, payload)
        if cached is not None:
            self._current_count = cached
            self._set_count_display(cached)
            return

        self._current_count = None
        self.count_label.setText("Preview: counting…")
        self._sync_import_button()
        self._count_timer.start()

    def _run_server_count(self) -> None:
        if self._selected_target is None:
            return
        try:
            payload = build_download_payload(
                self._options,
                authenticated=self._has_key(),
                has_example_sentences=self._selected_target.has_example_sentences,
                is_global_dynamic=(self._selected_target.study_deck_type == STUDY_DECK_TYPE_GLOBAL_DYNAMIC),
            )
        except JitenError as exc:
            self.count_label.setText(str(exc))
            self._sync_import_button()
            return

        self._count_req_id += 1
        req_id = self._count_req_id
        deck_id = self._selected_target.deck_id
        study_id = self._selected_target.study_deck_id
        list_status = self._selected_target.media_list_status

        def done(count: int | None, error: Exception | None) -> None:
            try:
                if req_id != self._count_req_id:
                    return
                if error is not None or count is None:
                    self._current_count = None
                    msg = str(error) if isinstance(error, JitenError) else "Count unavailable"
                    self.count_label.setText(msg)
                    self._sync_import_button()
                    return
                self._current_count = count
                self._set_count_display(count)
            except RuntimeError:
                pass

        if list_status is not None:
            self.on_count(deck_id, payload, done, media_list_status=list_status)
        elif study_id is not None:
            self.on_count(deck_id, payload, done, study_deck_id=study_id)
        else:
            self.on_count(deck_id, payload, done)

    def _set_count_display(self, count: int) -> None:
        word = "word" if count == 1 else "words"
        self.count_label.setText(f"Preview: {count:,} {word}")
        self._sync_import_button()

    def _coverage_in_anki_active(self) -> bool:
        return bool(self.settings.coverage.enabled and "in_anki" in self.settings.coverage.enabled_tabs)

    def _default_link_tooltip(self) -> str:
        cov_on = self._coverage_in_anki_active()
        upd_on = bool(self.settings.importer.enable_deck_updates)
        if cov_on and upd_on:
            return (
                "Pair this Jiten deck with a deck already in Anki\n"
                "to track it in Jiten Coverage and check for deck updates."
            )
        if cov_on:
            return "Pair this Jiten deck with a deck already in Anki\nto track it in Jiten Coverage."
        if upd_on:
            return (
                "Pair this Jiten deck with a deck already in Anki\n"
                "so you can update it from Jiten via its gear menu."
            )
        return "Pair this Jiten deck with a deck already in Anki."

    def _sync_link_button_label(self) -> None:
        if self._in_link_mode():
            target_name = self._preferred_link_deck_name
            self.link_btn.setText("Link deck")
            if self._selected_target is not None and self.on_get_link is not None:
                link = self.on_get_link(self._selected_target.deck_id)
                if link is not None and int(getattr(link, "anki_deck_id", 0)) != self._preferred_link_deck_id:
                    existing_name = getattr(link, "anki_deck_name", "") or "another Anki deck"
                    self.link_btn.setToolTip(
                        f'Currently linked to "{existing_name}".\nClick to link to "{target_name}" instead.'
                    )
                    return
            self.link_btn.setToolTip(f'Link "{target_name}" to this Jiten title.')
            return
        if self._selected_target is None or self.on_get_link is None:
            self.link_btn.setText("Link existing deck…")
            self.link_btn.setToolTip(self._default_link_tooltip())
            return
        link = self.on_get_link(self._selected_target.deck_id)
        if link is not None:
            name = getattr(link, "anki_deck_name", "") or "an Anki deck"
            self.link_btn.setText("Linked deck…")
            self.link_btn.setToolTip(f"Currently linked to {name}.\nClick to change or unlink.")
        else:
            self.link_btn.setText("Link existing deck…")
            self.link_btn.setToolTip(self._default_link_tooltip())

    def _is_target_linkable(self) -> bool:
        t = self._selected_target
        if t is None:
            return False
        if t.media_list_status is not None:
            return False
        return t.study_deck_id is None or t.study_deck_type == STUDY_DECK_TYPE_MEDIA

    def _is_known_empty_target(self) -> bool:
        target = self._selected_target
        if target is None or target.media_list_status is not None:
            return False
        return target.unique_word_count <= 0 and target.word_count <= 0

    def _sync_import_button(self) -> None:
        has_target = not self._busy_import and self._selected_target is not None
        linkable = has_target and self._is_target_linkable()
        self.link_btn.setVisible(self._is_target_linkable() if self._selected_target is not None else True)
        self.link_btn.setEnabled(linkable)
        if not has_target or self._is_known_empty_target():
            enabled = False
        else:
            enabled = self._current_count is None or self._current_count > 0
        self.import_btn.setEnabled(enabled)
        self.deck_list.setEnabled(not self._busy_import)
        self.subdeck_combo.setEnabled(not self._busy_import)
        self.notetype_combo.setEnabled(not self._busy_import)
        self.map_fields_btn.setEnabled(not self._busy_import)
        for key, btn in self._source_buttons.items():
            can_use = key not in AUTH_ONLY_SOURCES or self._has_key()
            btn.setEnabled(not self._busy_import and can_use)

    def _is_deck_in_anki(
        self,
        deck: MediaDeck,
        linked_ids: set[int],
        linked_study_ids: set[int] | None = None,
    ) -> bool:
        if deck.study_deck_id is None or deck.study_deck_type == STUDY_DECK_TYPE_MEDIA:
            return deck.deck_id in linked_ids
        if linked_study_ids is not None:
            return deck.study_deck_id in linked_study_ids
        return self.on_get_study_link is not None and self.on_get_study_link(deck.study_deck_id) is not None

    def refresh_links(self) -> None:
        """Updates the link button and In Anki badges after a deck was linked or unlinked."""
        self._sync_link_button_label()
        self._refresh_in_anki_badges()

    def _refresh_in_anki_badges(self) -> None:
        if (
            self.on_get_linked_ids is None
            and self.on_get_linked_study_ids is None
            and self.on_get_study_link is None
        ):
            return
        linked_ids = self.on_get_linked_ids() if self.on_get_linked_ids is not None else set()
        linked_study_ids = self.on_get_linked_study_ids() if self.on_get_linked_study_ids is not None else None
        for deck in self._decks:
            widget = self._row_widgets.get(deck.deck_id)
            if widget is not None:
                widget.set_in_anki(self._is_deck_in_anki(deck, linked_ids, linked_study_ids))

    def _link_clicked(self) -> None:
        if self._busy_import or self._selected_target is None:
            return
        if self.on_link_deck is None:
            return
        if self._in_link_mode():
            anki_id = int(self._preferred_link_deck_id or 0)
            anki_name = self._preferred_link_deck_name
            jiten_label = self._desired_deck_name() or f"Deck {self._selected_target.deck_id}"
            existing = self.on_get_link(self._selected_target.deck_id) if self.on_get_link is not None else None
            if existing is not None and int(getattr(existing, "anki_deck_id", 0)) != anki_id:
                existing_name = getattr(existing, "anki_deck_name", "") or "another Anki deck"
                yes_btn = _enum(QMessageBox, "StandardButton", "Yes")
                no_btn = _enum(QMessageBox, "StandardButton", "No")
                ans = QMessageBox.question(
                    self,
                    "Replace existing link",
                    f'"{jiten_label}" is already linked to "{existing_name}".\n\n'
                    f'Link it to "{anki_name}" instead?',
                    yes_btn | no_btn,
                    no_btn,
                )
                if ans != yes_btn:
                    return
            parent_jiten_id = (
                self._selected_root.deck_id
                if self._selected_root is not None and self._selected_root.deck_id != self._selected_target.deck_id
                else None
            )
            ok, message = self.on_link_deck(self._selected_target.deck_id, anki_id, anki_name, parent_jiten_id)
            if ok:
                if self.link_sync_check.wanted():
                    message = self._add_linked_deck_to_sync(anki_id, message)
                self._preferred_link_deck_id = None
                self._preferred_link_deck_name = ""
                if self.on_notify is not None:
                    self.on_notify(message, 4500)
                self.accept()
            else:
                self._set_import_status(message, ok=False)
            return
        if self.on_list_anki_decks is None:
            return
        decks, current_link, had_any_decks = self.on_list_anki_decks(self._selected_target.deck_id)
        if not decks and current_link is None:
            msg = (
                "All Anki decks in this profile are already linked to Jiten decks."
                if had_any_decks
                else "No decks found in this Anki profile."
            )
            QMessageBox.information(self, "Link existing deck", msg)
            return
        jiten_label = self._desired_deck_name() or f"Deck {self._selected_target.deck_id}"
        if current_link is not None:
            initial = next(
                (i for i, (did, _name) in enumerate(decks) if did == current_link.anki_deck_id),
                0,
            )
        elif self._preferred_link_deck_id is not None and any(did == self._preferred_link_deck_id for did, _ in decks):
            initial = next(
                (i for i, (did, _name) in enumerate(decks) if did == self._preferred_link_deck_id),
                0,
            )
        else:
            initial = best_matching_deck_index(decks, self._selected_target, self._selected_root, jiten_label)
        picker = _LinkDeckDialog(
            self,
            jiten_label,
            decks,
            initial_index=initial,
            current_link_name=(current_link.anki_deck_name if current_link is not None else ""),
            allow_unlink=(current_link is not None and self.on_unlink_deck is not None),
            coverage_in_anki_enabled=self._coverage_in_anki_active(),
            deck_updates_enabled=bool(self.settings.importer.enable_deck_updates),
            get_sync_state=self.on_get_sync_state,
        )
        exec_fn = getattr(picker, "exec", None) or getattr(picker, "exec_")
        if exec_fn() != _DIALOG_ACCEPTED:
            return
        if picker.unlinked and self.on_unlink_deck is not None:
            ok, message = self.on_unlink_deck(self._selected_target.deck_id)
            self._set_import_status(message, ok=ok)
            self.refresh_links()
            return
        chosen = picker.selected_deck()
        if chosen is None:
            return
        anki_id, anki_name = chosen
        parent_jiten_id = (
            self._selected_root.deck_id
            if self._selected_root is not None and self._selected_root.deck_id != self._selected_target.deck_id
            else None
        )
        ok, message = self.on_link_deck(self._selected_target.deck_id, anki_id, anki_name, parent_jiten_id)
        if ok and picker.sync_check.wanted():
            message = self._add_linked_deck_to_sync(anki_id, message)
        if ok and self._preferred_link_deck_id == anki_id:
            self._preferred_link_deck_id = None
        self._set_import_status(message, ok=ok)
        self.refresh_links()

    def _add_linked_deck_to_sync(self, anki_deck_id: int, message: str) -> str:
        """Adds a deck that was just linked to Jiten Sync and returns the message with the result."""
        result = self.on_add_to_sync(anki_deck_id, self) if self.on_add_to_sync is not None else ""
        return f"{message} {result}".strip()

    def _set_import_status(self, text: str, ok: bool | None = None) -> None:
        self.import_status_label.setText(text)
        if ok is True:
            self.import_status_label.setStyleSheet(f"font-size: 11px; color: {_status_color(self, 'ok')};")
        elif ok is False:
            self.import_status_label.setStyleSheet(f"font-size: 11px; color: {_status_color(self, 'error')};")
        else:
            self.import_status_label.setStyleSheet("font-size: 11px; color: palette(placeholder-text);")

    def _open_on_jiten(self) -> None:
        if self._selected_target is None:
            return
        if self._selected_target.media_list_status is not None:
            status_token = next(
                (name for name, sid in MEDIA_LIST_STATUS_IDS.items() if sid == self._selected_target.media_list_status),
                "",
            )
            url = (
                f"{self.settings.web_url}/decks/media?status={status_token}"
                if status_token
                else f"{self.settings.web_url}/decks/media"
            )
        elif self._selected_target.study_deck_id is not None and self._selected_target.study_deck_type != STUDY_DECK_TYPE_MEDIA:
            url = f"{self.settings.web_url}/srs/decks"
        else:
            url = f"{self.settings.web_url}/decks/media/{self._selected_target.deck_id}/detail"
        open_url_safely(url)

    def _existing_link_for_target(self) -> Any:
        target = self._selected_target
        if target is None or target.media_list_status is not None:
            return None
        if self._is_target_linkable() and self.on_get_link is not None:
            return self.on_get_link(target.deck_id)
        if target.study_deck_id is not None and self.on_get_study_link is not None:
            return self.on_get_study_link(target.study_deck_id)
        return None

    def _confirm_reimport(self, existing_link: Any) -> str:
        """Asks what to do when importing a deck already linked in Anki ('update', 'import', or 'cancel')."""
        title = self._desired_deck_name() or getattr(existing_link, "anki_deck_name", "") or "This deck"
        anki_name = getattr(existing_link, "anki_deck_name", "") or title
        dlg = QDialog(self)
        dlg.setWindowTitle("Deck already in Anki")
        dlg.setMinimumWidth(420)
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
        can_update = bool(self.on_open_update is not None and self.settings.importer.enable_deck_updates)
        detail = (
            "Importing again creates a duplicate deck with the options you chose here. "
            "Later updates will go to that deck instead."
        )
        if can_update:
            saved = " with its saved options" if getattr(existing_link, "download_payload", None) else ""
            detail = f"Updating adds new words to the existing deck{saved}.\n\n{detail}"
        layout.addWidget(_wrap(f'"{title}" is already linked to "{anki_name}" in Anki.\n\n{detail}'))
        choice = ["cancel"]
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(dlg.reject)
        row.addWidget(cancel_btn)
        import_btn = QPushButton("Import duplicate deck")
        import_btn.setAutoDefault(False)

        def pick_import() -> None:
            choice[0] = "import"
            dlg.accept()

        import_btn.clicked.connect(pick_import)
        row.addWidget(import_btn)
        if can_update:
            update_btn = QPushButton("Update existing deck")
            update_btn.setDefault(True)

            def pick_update() -> None:
                choice[0] = "update"
                dlg.accept()

            update_btn.clicked.connect(pick_update)
            row.addWidget(update_btn)
            update_btn.setFocus()
        else:
            cancel_btn.setDefault(True)
            cancel_btn.setFocus()
        layout.addLayout(row)
        fit_dialog_height(dlg, min_width=420)
        exec_fn = getattr(dlg, "exec", None) or getattr(dlg, "exec_")
        exec_fn()
        return choice[0]

    def _uses_custom_notetype(self) -> bool:
        return self._selected_notetype_id is not None and field_map_has_word(self._selected_field_map)

    def _confirm_existing_destination(self) -> bool:
        """Asks before importing into an unlinked deck that already has cards, such as a combined list's."""
        target = self._selected_target
        # Custom note type imports already skip words that are in the deck.
        if target is None or self.on_count_destination is None or self._uses_custom_notetype():
            return True
        linkable = self._is_target_linkable()
        name, count = self.on_count_destination(
            self._desired_deck_name(),
            self._effective_parent_deck(),
            jiten_deck_id=target.deck_id if linkable else 0,
            study_deck_id=int(target.study_deck_id or 0) if not linkable else 0,
        )
        if count <= 0:
            return True
        noun = "card" if count == 1 else "cards"
        yes_btn = _enum(QMessageBox, "StandardButton", "Yes")
        no_btn = _enum(QMessageBox, "StandardButton", "No")
        answer = QMessageBox.question(
            self,
            "Deck already has cards",
            f'"{name}" already has {count:,} {noun} in Anki.\n\n'
            "Words that are already there will be added again as duplicates. Import anyway?",
            yes_btn | no_btn,
            no_btn,
        )
        return answer == yes_btn

    def _import_clicked(self) -> None:
        if self._busy_import or self._selected_target is None:
            return
        existing_link = self._existing_link_for_target()
        if existing_link is not None:
            action = self._confirm_reimport(existing_link)
            if action == "cancel":
                return
            if action == "update" and self.on_open_update is not None:
                self.on_open_update(existing_link, self._selected_target)
                return
        elif not self._confirm_existing_destination():
            return
        self._options = self._read_options_from_widgets()
        try:
            payload = build_download_payload(
                self._options,
                authenticated=self._has_key(),
                has_example_sentences=self._selected_target.has_example_sentences,
                is_global_dynamic=(self._selected_target.study_deck_type == STUDY_DECK_TYPE_GLOBAL_DYNAMIC),
            )
        except JitenError as exc:
            self._set_import_status(str(exc), ok=False)
            return

        parent_deck = self._effective_parent_deck()
        name_prefix = self._subdeck_name_prefix()
        target_deck_name = self._desired_deck_name()
        add_to_sync = self.settings.sync_enabled and self.add_sync_check.isChecked()
        parent_jiten_id = (
            self._selected_root.deck_id
            if self._selected_root is not None and self._selected_root.deck_id != self._selected_target.deck_id
            else None
        )

        prefs_to_save = self._options
        if prefs_to_save.order == ORDER_IMPORT_ORDER:
            saved_order = self.settings.importer.download_prefs.order
            fallback_order = saved_order if saved_order != ORDER_IMPORT_ORDER else ORDER_DECK_FREQ
            prefs_to_save = DownloadOptions(**{**prefs_to_save.__dict__, "order": fallback_order})
        self.on_save_prefs(prefs_to_save)

        self._busy_import = True
        self._sync_import_button()
        self.import_btn.setText("Importing…")
        self._set_import_status("Downloading deck from Jiten…", ok=None)

        def on_progress(msg: str) -> None:
            try:
                self._set_import_status(msg, ok=None)
            except RuntimeError:
                pass

        def on_done(result: Any, error: Exception | None) -> None:
            try:
                self._busy_import = False
                self.import_btn.setText("Import deck")
                self._sync_import_button()
                self.refresh_links()
                if error is not None:
                    self._set_import_status(str(error), ok=False)
                elif result is not None:
                    self._set_import_status(result.summary(), ok=True)
            except RuntimeError:
                pass

        study_id = self._selected_target.study_deck_id
        list_status = self._selected_target.media_list_status
        linkable = self._is_target_linkable()
        extra: dict[str, Any] = {}
        if existing_link is not None:
            extra["separate_deck"] = True
        if self._uses_custom_notetype():
            extra["target_notetype_id"] = self._selected_notetype_id
            extra["custom_field_map"] = dict(self._selected_field_map)
        if list_status is not None:
            self.on_import(
                self._selected_target.deck_id,
                payload,
                parent_deck,
                name_prefix,
                target_deck_name,
                add_to_sync,
                parent_jiten_id,
                on_progress,
                on_done,
                media_list_status=list_status,
                link_media_deck=False,
                **extra,
            )
        elif study_id is not None:
            self.on_import(
                self._selected_target.deck_id,
                payload,
                parent_deck,
                name_prefix,
                target_deck_name,
                add_to_sync,
                parent_jiten_id,
                on_progress,
                on_done,
                study_deck_id=study_id,
                link_media_deck=linkable,
                unique_word_count=self._selected_target.unique_word_count,
                word_count=self._selected_target.word_count,
                children_deck_count=self._selected_target.children_deck_count,
                **extra,
            )
        else:
            self.on_import(
                self._selected_target.deck_id,
                payload,
                parent_deck,
                name_prefix,
                target_deck_name,
                add_to_sync,
                parent_jiten_id,
                on_progress,
                on_done,
                unique_word_count=self._selected_target.unique_word_count,
                word_count=self._selected_target.word_count,
                children_deck_count=self._selected_target.children_deck_count,
                **extra,
            )

    def _sync_notetype_controls(self) -> None:
        if self._selected_notetype_id is None:
            self.map_fields_btn.setVisible(False)
            self.notetype_hint_label.setVisible(False)
            return
        self.map_fields_btn.setVisible(True)
        count = len(self._selected_field_map)
        noun = "field" if count == 1 else "fields"
        self.notetype_hint_label.setText(f"Custom note type: {count} {noun} mapped from Jiten.")
        self.notetype_hint_label.setVisible(True)

    def _revert_notetype_combo(self) -> None:
        self._updating_notetype_ui = True
        try:
            idx = self.notetype_combo.findData(self._selected_notetype_id)
            self.notetype_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self._updating_notetype_ui = False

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
            for_existing_deck=False,
        )
        if dlg.exec():
            return dict(dlg.result_map)
        return None

    def _on_notetype_changed(self, _index: int = 0) -> None:
        if self._updating_notetype_ui or self._busy_import:
            return
        chosen = self.notetype_combo.currentData()
        if chosen is None:
            self._selected_notetype_id = None
            self._selected_field_map = {}
            self._sync_notetype_controls()
            return
        mid = int(chosen)
        info = self._notetype_by_id.get(mid)
        if info is None:
            return
        _nt_name, nt_fields = info
        raw_saved = self._saved_notetype_maps.get(str(mid)) or {}
        saved, is_complete = validate_saved_field_map(raw_saved, nt_fields)
        if is_complete:
            self._selected_notetype_id = mid
            self._selected_field_map = saved
            self._sync_notetype_controls()
            return
        picked = self._open_field_mapper_for(mid, saved)
        if picked is not None and field_map_has_word(picked):
            self._selected_notetype_id = mid
            self._selected_field_map = picked
            self._saved_notetype_maps[str(mid)] = dict(picked)
            if self.on_save_notetype_map is not None:
                self.on_save_notetype_map(mid, picked)
            self._sync_notetype_controls()
        else:
            self._revert_notetype_combo()

    def _on_map_fields_clicked(self) -> None:
        if self._busy_import or self._selected_notetype_id is None:
            return
        picked = self._open_field_mapper_for(self._selected_notetype_id, self._selected_field_map)
        if picked is not None and field_map_has_word(picked):
            self._selected_field_map = picked
            self._saved_notetype_maps[str(self._selected_notetype_id)] = dict(picked)
            if self.on_save_notetype_map is not None:
                self.on_save_notetype_map(self._selected_notetype_id, picked)
            self._sync_notetype_controls()

    def _stop_timers(self) -> None:
        self._search_timer.stop()
        self._count_timer.stop()
        self._subdeck_timer.stop()

    def reject(self) -> None:
        self._stop_timers()
        super().reject()

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        self._stop_timers()
        super().closeEvent(event)

    def force_close(self) -> None:
        self._stop_timers()
        self.close()
