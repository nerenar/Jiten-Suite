"""Unified Qt5 and Qt6 compatible Settings dialog for Jiten Suite."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable

from aqt.qt import (
    QAction,
    QApplication,
    QCheckBox,
    QComboBox,
    QDesktopServices,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    Qt,
    QUrl,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .card_info.ranks_ui import FrequencyRanksDialog
from .client import MEDIA_TYPE_LABELS, READABLE_STATUS_LABELS, CustomFrequencyList, address_problem
from .coverage.render import TAB_LABELS
from .qt_helpers import form_layout, native_shortcut, qt_enum as _enum, set_form_row_visible as _set_form_row_visible, status_color as _status_color, wrap_label as _wrap
from .settings import (
    DEFAULT_API_BASE,
    DEFAULT_SENTENCE_MODE,
    DEFAULT_TITLE_LANGUAGE,
    MAX_BACKUP_KEEP,
    MAX_MAX_DECKS,
    MIN_BACKUP_KEEP,
    MIN_MAX_DECKS,
    CardInfoSettings,
    CoverageSettings,
    DeckSync,
    DeckToolsSettings,
    DownloadPreferences,
    ImporterSettings,
    Settings,
    clamp_auto_refresh_minutes,
    clamp_backup_keep,
    clamp_max_decks,
    default_sort_order,
    normalize_enabled_tabs,
    normalize_hidden_list_ids,
    normalize_parent_deck,
    normalize_rank_order,
    normalize_readable_statuses,
    normalize_sentence_media_types,
    normalize_sentence_mode,
)
from .sync.ui import (
    SKIP_LABELS,
    DeckDialog,
    _default_backup_path,
    _local_time,
    _n,
    _RESTORE_STEPS,
    _status_notes,
)


_ECHO_PASSWORD = _enum(QLineEdit, "EchoMode", "Password")
_ECHO_NORMAL = _enum(QLineEdit, "EchoMode", "Normal")
_PLAIN_TEXT = _enum(Qt, "TextFormat", "PlainText")
_USER_ROLE = _enum(Qt, "ItemDataRole", "UserRole")
_DELETE_ON_CLOSE = _enum(Qt, "WidgetAttribute", "WA_DeleteOnClose")
_NO_FRAME = _enum(QFrame, "Shape", "NoFrame")
_FIELDS_AT_SIZE_HINT = _enum(QFormLayout, "FieldGrowthPolicy", "FieldsStayAtSizeHint")
_BTN_SAVE = _enum(QDialogButtonBox, "StandardButton", "Save")
_BTN_CANCEL = _enum(QDialogButtonBox, "StandardButton", "Cancel")
_MSG_YES = _enum(QMessageBox, "StandardButton", "Yes")
_POINTING_HAND = _enum(Qt, "CursorShape", "PointingHandCursor")
_KEY_SPACE = _enum(Qt, "Key", "Key_Space")
_KEY_RETURN = _enum(Qt, "Key", "Key_Return")
_KEY_ENTER = _enum(Qt, "Key", "Key_Enter")

CHANGELOG_URL = "https://github.com/nerenar/Jiten-Suite/blob/main/CHANGELOG.md"


class _StayOpenMenu(QMenu):
    """Multi-select menu that stays open when toggling checkable items."""

    def mouseReleaseEvent(self, event: Any) -> None:
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        action = self.actionAt(pos)
        if action is not None and action.isEnabled() and action.isCheckable():
            action.trigger()
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: Any) -> None:
        if event.key() in (_KEY_SPACE, _KEY_RETURN, _KEY_ENTER):
            action = self.activeAction()
            if action is not None and action.isEnabled() and action.isCheckable():
                action.trigger()
                self.update()
                event.accept()
                return
        super().keyPressEvent(event)

REFRESH_CHOICES = (
    ("Off", 0),
    ("15 minutes", 15),
    ("30 minutes", 30),
    ("1 hour", 60),
    ("6 hours", 360),
    ("1 day", 1440),
)

SENTENCE_MODE_CHOICES = (
    ("Random", "random"),
    ("Easiest first", "easiest"),
    ("Hardest first", "hardest"),
    ("Readable / i+1 (Jiten+)", "readable"),
)

TAB_KEYS = ("sync", "coverage", "importer", "card_info", "deck_tools")


def _make_scroll_tab(content: QWidget) -> QScrollArea:
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(_NO_FRAME)
    scroll.setWidget(content)
    return scroll


def _tab_subtitle(text: str) -> QLabel:
    label = _wrap(text)
    label.setTextFormat(_PLAIN_TEXT)
    label.setStyleSheet("color: palette(placeholder-text); margin-left: 20px; margin-bottom: 2px;")
    return label


def _merge_outside_decks(
    current: list[DeckSync], saved: list[dict[str, Any]], outside: list[DeckSync]
) -> list[DeckSync]:
    """Applies deck changes made outside Settings and keeps the unsaved ones made in it."""
    if [d.to_config() for d in current] == saved:
        return list(outside)
    saved_by_id = {d["deck_id"]: d for d in saved}
    outside_by_id = {d.deck_id: d for d in outside}
    merged = []
    for deck in current:
        before = saved_by_id.get(deck.deck_id)
        theirs = outside_by_id.get(deck.deck_id)
        if theirs is None:
            if before is None:
                merged.append(deck)
        elif deck.to_config() == before:
            merged.append(theirs)
        elif theirs.to_config() == before:
            merged.append(deck)
        else:
            # Both changed it, so add the note types that are new outside to the version edited here.
            known = before["note_types"] if before else {}
            added = {
                mid: m for mid, m in theirs.note_types.items() if str(mid) not in known and mid not in deck.note_types
            }
            merged.append(replace(deck, note_types={**deck.note_types, **added}))
    current_ids = {d.deck_id for d in current}
    # A deck missing here was removed in Settings, unless it's new or was changed again outside.
    merged += [d for d in outside if d.deck_id not in current_ids and d.to_config() != saved_by_id.get(d.deck_id)]
    return merged


class SettingsDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None,
        col: Any,
        settings: Settings,
        on_save: Callable[[Settings], None],
        on_sync: Callable[[bool], None],
        on_test: Callable[[str, str, Callable[[bool, str], None]], None],
        get_status: Callable[[], dict],
        *,
        on_backup: Callable[[str, str, str, Callable[[bool, str], None]], None] | None = None,
        on_open_backups: Callable[[], None] | None = None,
        on_refresh_coverage: Callable[[], None] | None = None,
        get_coverage_status: Callable[[], str] | None = None,
        on_clear_covers: Callable[[], str] | None = None,
        on_clear_history: Callable[[], str] | None = None,
        on_open_importer: Callable[[], None] | None = None,
        on_fetch_frequency_lists: Callable[[str, str, Callable[[bool, Any], None]], None] | None = None,
        on_open_suspend_known: Callable[[], None] | None = None,
        on_open_reorder_freq: Callable[[], None] | None = None,
        on_revert_last_suspend: Callable[[], str] | None = None,
        on_unsuspend_all_jiten: Callable[[], str] | None = None,
        get_suspend_status: Callable[[], str] | None = None,
        on_preview: Callable[[Settings | None], None] | None = None,
        initial_tab: str = "sync",
    ):
        super().__init__(parent)
        self.col = col
        self.settings = settings
        self.on_save = on_save
        self.on_sync = on_sync
        self.on_test = on_test
        self.get_status = get_status
        self.on_backup = on_backup
        self.on_open_backups = on_open_backups
        self.on_refresh_coverage = on_refresh_coverage
        self.get_coverage_status = get_coverage_status
        self.on_clear_covers = on_clear_covers
        self.on_clear_history = on_clear_history
        self.on_open_importer = on_open_importer
        self.on_fetch_frequency_lists = on_fetch_frequency_lists
        self.on_open_suspend_known = on_open_suspend_known
        self.on_open_reorder_freq = on_open_reorder_freq
        self.on_revert_last_suspend = on_revert_last_suspend
        self.on_unsuspend_all_jiten = on_unsuspend_all_jiten
        self.get_suspend_status = get_suspend_status
        self.on_preview = on_preview
        self._loaded = False

        self._ci_show_overall: bool = True
        self._ci_hidden_list_ids: set[int] = set()
        self._ci_hidden_media_types: set[int] = set()
        self._ci_rank_order: list[str] = []
        self._ci_loaded_lists: list[CustomFrequencyList] | None = None
        self._ci_loaded_lists_cred: tuple[str, str] | None = None
        self._ci_ranks_dialog: FrequencyRanksDialog | None = None

        self.setWindowTitle("Jiten Settings")
        self.setMinimumWidth(540)
        target_w, target_h = max(620, self.fontMetrics().averageCharWidth() * 78), 720
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            target_w = min(target_w, max(540, avail.width() - 48))
            target_h = min(target_h, max(520, avail.height() - 64))
        self.setMinimumHeight(min(400, target_h))
        self.resize(target_w, target_h)
        self.setAttribute(_DELETE_ON_CLOSE, True)
        self._force_closing = False

        self._build()
        self._load()
        self._connect_live_preview()
        self._loaded = True
        self.select_tab(initial_tab)
        self._saved_config = self._collect().to_config()
        self.refresh_status()
        self.key_edit.deselect()
        self.tabs.setFocus()

    def select_tab(self, key: str) -> None:
        if key in TAB_KEYS:
            self.tabs.setCurrentIndex(TAB_KEYS.index(key))

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(8)
        root.addWidget(self._build_account())

        general_row = QHBoxLayout()
        general_row.setContentsMargins(2, 0, 2, 0)
        general_row.addWidget(QLabel("Media titles"))
        self.title_combo = QComboBox()
        self.title_combo.addItem("Japanese", "original")
        self.title_combo.addItem("Romaji", "romaji")
        self.title_combo.addItem("English", "english")
        self.title_combo.setToolTip("Title language used in Jiten Coverage, Deck Importer, and Card Info.")
        general_row.addWidget(self.title_combo)
        general_row.addStretch(1)
        root.addLayout(general_row)

        self.tabs = QTabWidget()
        self.tabs.addTab(_make_scroll_tab(self._build_sync_tab()), "Sync")
        self.tabs.addTab(_make_scroll_tab(self._build_coverage_tab()), "Coverage")
        self.tabs.addTab(_make_scroll_tab(self._build_importer_tab()), "Deck Importer")
        self.tabs.addTab(_make_scroll_tab(self._build_card_info_tab()), "Card Info")
        self.tabs.addTab(_make_scroll_tab(self._build_deck_tools_tab()), "Deck Tools")
        root.addWidget(self.tabs, 1)

        footer = QHBoxLayout()
        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(4)
        self.version_label = QLabel(f"Jiten Suite v{__version__} ·")
        self.version_label.setStyleSheet("color: palette(placeholder-text);")
        meta_row.addWidget(self.version_label)

        self.changelog_button = QPushButton("Changelog")
        self.changelog_button.setFlat(True)
        self.changelog_button.setAutoDefault(False)
        self.changelog_button.setCursor(_POINTING_HAND)
        self.changelog_button.setToolTip(CHANGELOG_URL)
        self.changelog_button.setStyleSheet(
            "QPushButton {"
            "  border: none;"
            "  background: transparent;"
            "  padding: 0;"
            "  color: palette(placeholder-text);"
            "  text-decoration: underline;"
            "}"
            "QPushButton:hover {"
            "  color: palette(text);"
            "}"
        )
        self.changelog_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(CHANGELOG_URL)))
        meta_row.addWidget(self.changelog_button)
        footer.addLayout(meta_row)
        footer.addStretch(1)
        buttons = QDialogButtonBox(_BTN_SAVE | _BTN_CANCEL)
        buttons.accepted.connect(self._save_clicked)
        buttons.rejected.connect(self.reject)
        footer.addWidget(buttons)
        root.addLayout(footer)

    def _build_account(self) -> QWidget:
        account = QWidget()
        layout = QVBoxLayout(account)
        layout.setContentsMargins(2, 0, 2, 0)
        header = QHBoxLayout()
        header.addWidget(QLabel("<b>Jiten account</b>"))
        self.account_summary = QLabel()
        self.account_summary.setStyleSheet("color: palette(placeholder-text); margin-left: 4px;")
        header.addWidget(self.account_summary)
        header.addStretch(1)
        self.backup_button: QPushButton | None = None
        if self.on_backup is not None:
            self.backup_button = QPushButton("Download Jiten backup…")
            self.backup_button.setAutoDefault(False)
            self.backup_button.setToolTip(
                "Download a JSON copy of your Jiten cards and\n"
                "review history to restore later if needed."
            )
            self.backup_button.clicked.connect(self._backup)
            header.addWidget(self.backup_button)
        self.account_toggle = QPushButton("Edit API key")
        self.account_toggle.setAutoDefault(False)
        self.account_toggle.clicked.connect(
            lambda: self._set_account_expanded(self.account_details.isHidden())
        )
        header.addWidget(self.account_toggle)
        layout.addLayout(header)

        self.account_details = QWidget()
        layout.addWidget(self.account_details)
        form = form_layout(self.account_details)
        form.setContentsMargins(0, 0, 0, 4)
        self._account_form = form

        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(_ECHO_PASSWORD)
        self.key_edit.setPlaceholderText("ak_…")
        self.show_key = QCheckBox("Show")
        self.show_key.toggled.connect(lambda on: self.key_edit.setEchoMode(_ECHO_NORMAL if on else _ECHO_PASSWORD))
        key_row = QHBoxLayout()
        key_row.addWidget(self.key_edit)
        key_row.addWidget(self.show_key)
        form.addRow("API key", key_row)

        self._key_hint_label = QLabel("")
        self._key_hint = _wrap(
            'Get a key at <a href="https://jiten.moe/settings">jiten.moe → Settings</a> → Advanced → API Key.'
        )
        self._key_hint.setOpenExternalLinks(True)
        form.addRow(self._key_hint_label, self._key_hint)

        action_row = QHBoxLayout()
        self.test_button = QPushButton("Test connection")
        self.test_button.clicked.connect(self._test)
        action_row.addWidget(self.test_button)
        action_row.addStretch(1)
        self.custom_url_check = QCheckBox("Custom server")
        action_row.addWidget(self.custom_url_check)
        form.addRow("", action_row)

        self._url_label = QLabel("URL")
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText(f"Leave blank for {DEFAULT_API_BASE}")
        form.addRow(self._url_label, self.url_edit)
        self.custom_url_check.toggled.connect(self._on_custom_url_toggled)

        # Backup and connection results stay visible when the fields are collapsed.
        self.test_label = _wrap("")
        self.test_label.setTextFormat(_PLAIN_TEXT)
        self.backup_label: QLabel | None = self.test_label if self.on_backup is not None else None
        layout.addWidget(self.test_label)
        self.test_label.hide()
        return account

    def _set_account_expanded(self, expanded: bool) -> None:
        self.account_details.setVisible(expanded)
        self.account_toggle.setText("Hide" if expanded else "Edit API key")
        summary = ""
        if not expanded:
            self.show_key.setChecked(False)
            if self._current_api_base() != DEFAULT_API_BASE:
                summary = "Custom server"
            elif not self.key_edit.text().strip():
                summary = "No API key"
            elif self.key_edit.text().strip() != self.settings.api_key.strip():
                summary = "Key edited"
            self.account_summary.setText(summary)
        self.account_summary.setVisible(not expanded and bool(summary))

    def _build_sync_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(8)

        self.sync_enabled_check = QCheckBox("Enable Jiten Sync")
        font = self.sync_enabled_check.font()
        font.setBold(True)
        self.sync_enabled_check.setFont(font)
        self.sync_enabled_check.toggled.connect(self._on_sync_module_toggled)
        layout.addWidget(self.sync_enabled_check)
        layout.addWidget(
            _tab_subtitle("Sends your Anki reviews to Jiten automatically to keep your known words and coverage up to date.")
        )

        self.sync_body = QWidget()
        body_layout = QVBoxLayout(self.sync_body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(8)

        decks = QGroupBox("Decks to sync")
        decks_layout = QVBoxLayout(decks)
        decks_layout.addWidget(_wrap("Selected decks (and their subdecks) sync to Jiten."))
        self.deck_list = QListWidget()
        self.deck_list.setMaximumHeight(115)
        self.deck_list.itemDoubleClicked.connect(lambda _item: self._edit_deck())
        self.deck_list.currentRowChanged.connect(self._update_deck_buttons)
        decks_layout.addWidget(self.deck_list)
        deck_buttons = QHBoxLayout()
        add_btn = QPushButton("Add deck…")
        add_btn.clicked.connect(self._add_deck)
        self.edit_deck_button = QPushButton("Edit…")
        self.edit_deck_button.clicked.connect(self._edit_deck)
        self.remove_deck_button = QPushButton("Remove")
        self.remove_deck_button.clicked.connect(self._remove_deck)
        deck_buttons.addWidget(add_btn)
        deck_buttons.addWidget(self.edit_deck_button)
        deck_buttons.addWidget(self.remove_deck_button)
        deck_buttons.addStretch(1)
        decks_layout.addLayout(deck_buttons)
        body_layout.addWidget(decks)

        options = QGroupBox("Options")
        options_layout = QVBoxLayout(options)
        self.auto_check = QCheckBox("Sync automatically (after reviews, Anki syncs, and when Anki opens)")
        options_layout.addWidget(self.auto_check)
        self.toolbar_check = QCheckBox("Show Jiten Sync button in top bar")
        options_layout.addWidget(self.toolbar_check)

        backup_row = QHBoxLayout()
        backup_row.addWidget(QLabel("Auto-backup"))
        self.backup_combo = QComboBox()
        self.backup_combo.addItem("Off", "off")
        self.backup_combo.addItem("Daily", "daily")
        self.backup_combo.addItem("Every 3 days", "3days")
        self.backup_combo.addItem("Weekly", "weekly")
        backup_tip = "Saves a backup of your Jiten vocabulary on this schedule."
        self.backup_combo.setToolTip(backup_tip)
        backup_row.addWidget(self.backup_combo)
        self._backup_keep_label = QLabel("Keep")
        backup_row.addWidget(self._backup_keep_label)
        self.backup_keep_spin = QSpinBox()
        self.backup_keep_spin.setRange(MIN_BACKUP_KEEP, MAX_BACKUP_KEEP)
        self.backup_keep_spin.setToolTip("Number of automatic backups to keep for this profile.")
        backup_row.addWidget(self.backup_keep_spin)
        self._backup_unit_label = QLabel("backups")
        self.backup_keep_spin.valueChanged.connect(
            lambda v: self._backup_unit_label.setText("backup" if int(v) == 1 else "backups")
        )
        backup_row.addWidget(self._backup_unit_label)
        self.open_backups_button: QPushButton | None = None
        if self.on_open_backups is not None:
            self.open_backups_button = QPushButton("Open folder")
            self.open_backups_button.clicked.connect(self.on_open_backups)
            backup_row.addWidget(self.open_backups_button)
        backup_row.addStretch(1)
        options_layout.addLayout(backup_row)

        restore_hint = _wrap(f"To restore a backup, {_RESTORE_STEPS}")
        restore_hint.setOpenExternalLinks(True)
        options_layout.addWidget(restore_hint)
        body_layout.addWidget(options)

        status = QGroupBox("Last sync")
        status_layout = QVBoxLayout(status)
        self.status_label = _wrap("")
        self.status_label.setTextFormat(_PLAIN_TEXT)
        status_layout.addWidget(self.status_label)
        self.unmatched_box = QPlainTextEdit()
        self.unmatched_box.setReadOnly(True)
        self.unmatched_box.setMaximumHeight(85)
        status_layout.addWidget(self.unmatched_box)

        sync_actions = QHBoxLayout()
        self.sync_button = QPushButton("Sync to Jiten now")
        self.sync_button.clicked.connect(lambda: self._sync(False))
        self.full_button = QPushButton("Full resync")
        self.full_button.clicked.connect(lambda: self._sync(True))
        sync_actions.addWidget(self.sync_button)
        sync_actions.addWidget(self.full_button)
        sync_actions.addStretch(1)
        status_layout.addLayout(sync_actions)
        body_layout.addWidget(status)

        layout.addWidget(self.sync_body)
        layout.addStretch(1)
        return page

    def _build_coverage_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(8)

        self.cov_enabled_check = QCheckBox("Enable Jiten Coverage")
        font = self.cov_enabled_check.font()
        font.setBold(True)
        self.cov_enabled_check.setFont(font)
        self.cov_enabled_check.toggled.connect(self._on_cov_module_toggled)
        layout.addWidget(self.cov_enabled_check)
        layout.addWidget(
            _tab_subtitle("Shows your known words and Japanese media coverage on the main deck screen.")
        )

        self.cov_body = QWidget()
        body_layout = QVBoxLayout(self.cov_body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(8)

        display = QGroupBox("Display")
        display_layout = QVBoxLayout(display)
        form = form_layout()
        form.setFieldGrowthPolicy(_FIELDS_AT_SIZE_HINT)

        self._tab_checks: dict[str, QCheckBox] = {}
        tabs_grid = QGridLayout()
        tabs_grid.setContentsMargins(0, 0, 0, 0)
        tabs_grid.setHorizontalSpacing(14)
        tabs_grid.setVerticalSpacing(6)
        for idx, (key, label) in enumerate(TAB_LABELS):
            check = QCheckBox(label)
            check.toggled.connect(self._sync_cov_tab_controls)
            self._tab_checks[key] = check
            tabs_grid.addWidget(check, idx // 3, idx % 3)
        tabs_grid.setColumnStretch(3, 1)
        form.addRow("Lists shown", tabs_grid)

        self.cov_tab_combo = QComboBox()
        self.cov_tab_combo.setToolTip(
            "In Anki is available when you have linked or imported Jiten decks."
        )
        form.addRow("Default list", self.cov_tab_combo)

        self.cov_sort_combo = QComboBox()
        self.cov_sort_combo.addItem("Total coverage (Mature + Young)", "totalCoverage")
        self.cov_sort_combo.addItem("Mature coverage", "coverage")
        self.cov_sort_combo.addItem("Unique coverage", "uTotalCoverage")
        self.cov_sort_combo.addItem("Title (A to Z)", "title")
        self.cov_sort_combo.addItem("Difficulty (easiest first)", "difficulty")
        form.addRow("Sort by", self.cov_sort_combo)

        self.cov_position_combo = QComboBox()
        self.cov_position_combo.addItem("Above other widgets", "above")
        self.cov_position_combo.addItem("Below other widgets", "below")
        self.cov_position_combo.setToolTip(
            "Where Jiten Coverage appears relative to other\n"
            "deck screen addons like Review Heatmap."
        )
        form.addRow("Position", self.cov_position_combo)

        self.cov_max_decks_spin = QSpinBox()
        self.cov_max_decks_spin.setRange(MIN_MAX_DECKS, MAX_MAX_DECKS)
        self.cov_max_decks_spin.setFixedWidth(max(72, self.cov_max_decks_spin.sizeHint().width() + 14))
        self.cov_max_decks_spin.setToolTip(
            "Maximum number of decks shown before collapsing\n"
            "the rest behind a Show all button."
        )
        form.addRow("Decks shown", self.cov_max_decks_spin)
        cov_combo_w = max(240, self.cov_sort_combo.sizeHint().width() + 12)
        for combo in (self.cov_tab_combo, self.cov_sort_combo, self.cov_position_combo):
            combo.setMinimumWidth(cov_combo_w)
            combo.setMaximumWidth(cov_combo_w)
        display_layout.addLayout(form)

        self.cov_known_check = QCheckBox("Show Known Words summary")
        display_layout.addWidget(self.cov_known_check)

        self.cov_thumbs_check = QCheckBox("Show cover thumbnails")
        self.cov_thumbs_check.setToolTip("Show cover art next to each deck.")
        display_layout.addWidget(self.cov_thumbs_check)

        self.cov_delta_check = QCheckBox("Show progress changes")
        self.cov_delta_check.setToolTip(
            "Show daily and 7-day changes in known words and 7-day changes in deck coverage."
        )
        display_layout.addWidget(self.cov_delta_check)

        self.cov_unique_check = QCheckBox("Show unique word coverage")
        display_layout.addWidget(self.cov_unique_check)

        self.cov_sentences_check = QCheckBox("Show readable sentences bar (Jiten+)")
        self.cov_sentences_check.setToolTip(
            "Only appears for decks that include sentence\n"
            "readability stats on your Jiten account."
        )
        display_layout.addWidget(self.cov_sentences_check)
        body_layout.addWidget(display)

        refresh_box = QGroupBox("Refresh")
        refresh_layout = QVBoxLayout(refresh_box)
        r_form = form_layout()
        r_form.setFieldGrowthPolicy(_FIELDS_AT_SIZE_HINT)

        self.cov_refresh_combo = QComboBox()
        for label, minutes in REFRESH_CHOICES:
            self.cov_refresh_combo.addItem(label, minutes)
        refresh_w = max(120, self.cov_refresh_combo.sizeHint().width() + 12)
        self.cov_refresh_combo.setMinimumWidth(refresh_w)
        self.cov_refresh_combo.setMaximumWidth(refresh_w)
        self.cov_refresh_combo.setToolTip(
            "Refresh coverage when opening Anki or switching tabs\n"
            "if cached data is older than this."
        )
        r_form.addRow("Auto-refresh", self.cov_refresh_combo)
        refresh_layout.addLayout(r_form)

        self.cov_after_review_check = QCheckBox("Refresh after reviews and syncs")
        self.cov_after_review_check.setToolTip(
            "Checks for updated coverage after syncing reviews\n"
            "or returning to the deck screen after reviewing."
        )
        refresh_layout.addWidget(self.cov_after_review_check)

        self.cov_status_label = _wrap("")
        self.cov_status_label.setTextFormat(_PLAIN_TEXT)
        refresh_layout.addWidget(self.cov_status_label)

        cov_actions = QHBoxLayout()
        self.cov_refresh_button = QPushButton("Refresh now")
        self.cov_refresh_button.clicked.connect(self._refresh_coverage_clicked)
        cov_actions.addWidget(self.cov_refresh_button)
        if self.on_clear_covers is not None:
            clear_covers_btn = QPushButton("Clear cover cache")
            clear_covers_btn.setToolTip("Delete locally cached cover thumbnails.")
            clear_covers_btn.clicked.connect(self._clear_covers_clicked)
            cov_actions.addWidget(clear_covers_btn)
        if self.on_clear_history is not None:
            clear_hist_btn = QPushButton("Reset coverage history")
            clear_hist_btn.setToolTip("Clear saved daily and 7-day progress history for this profile.")
            clear_hist_btn.clicked.connect(self._clear_history_clicked)
            cov_actions.addWidget(clear_hist_btn)
        cov_actions.addStretch(1)
        refresh_layout.addLayout(cov_actions)
        body_layout.addWidget(refresh_box)

        layout.addWidget(self.cov_body)
        layout.addStretch(1)
        return page

    def _build_importer_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(8)

        self.imp_enabled_check = QCheckBox("Enable Jiten Deck Importer")
        font = self.imp_enabled_check.font()
        font.setBold(True)
        self.imp_enabled_check.setFont(font)
        self.imp_enabled_check.toggled.connect(self._on_imp_module_toggled)
        layout.addWidget(self.imp_enabled_check)
        layout.addWidget(
            _tab_subtitle("Browse, import, and update Jiten decks directly inside Anki.")
        )

        self.imp_body = QWidget()
        body_layout = QVBoxLayout(self.imp_body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(8)

        box = QGroupBox("Import defaults")
        box_layout = QVBoxLayout(box)
        form = form_layout()

        parent_row = QHBoxLayout()
        self.imp_use_parent_check = QCheckBox("Under parent deck:")
        self.imp_parent_edit = QLineEdit()
        self.imp_parent_edit.setPlaceholderText("Jiten")
        self.imp_parent_edit.setMinimumWidth(140)
        self.imp_parent_edit.setMaximumWidth(260)
        self.imp_use_parent_check.toggled.connect(self.imp_parent_edit.setEnabled)
        parent_row.addWidget(self.imp_use_parent_check)
        parent_row.addWidget(self.imp_parent_edit)
        parent_row.addStretch(1)
        form.addRow("Destination", parent_row)
        box_layout.addLayout(form)

        self.imp_remember_check = QCheckBox("Remember last used download options")
        box_layout.addWidget(self.imp_remember_check)

        self.imp_toolbar_check = QCheckBox("Show Jiten Import button in top bar")
        box_layout.addWidget(self.imp_toolbar_check)

        self.imp_add_sync_check = QCheckBox("Add newly imported decks to Jiten Sync by default")
        box_layout.addWidget(self.imp_add_sync_check)

        action_row = QHBoxLayout()
        self.open_importer_button: QPushButton | None = None
        if self.on_open_importer is not None:
            self.open_importer_button = QPushButton("Open Deck Importer…")
            self.open_importer_button.clicked.connect(self._open_importer_clicked)
            action_row.addWidget(self.open_importer_button)
        if self.on_clear_covers is not None:
            clear_btn = QPushButton("Clear cover cache")
            clear_btn.setToolTip("Delete locally cached cover thumbnails.")
            clear_btn.clicked.connect(self._clear_covers_clicked)
            action_row.addWidget(clear_btn)
        action_row.addStretch(1)
        box_layout.addLayout(action_row)

        self.imp_cache_status = _wrap("")
        self.imp_cache_status.setTextFormat(_PLAIN_TEXT)
        box_layout.addWidget(self.imp_cache_status)
        body_layout.addWidget(box)

        updates_box = QGroupBox("Linked deck updates")
        updates_layout = QVBoxLayout(updates_box)
        updates_layout.setSpacing(6)

        self.imp_updates_enabled_check = QCheckBox("Enable linked deck updates")
        self.imp_updates_enabled_check.setToolTip(
            "Check linked decks for updates, show Update badges in Coverage,\n"
            "and show Update from Jiten in each deck's gear menu."
        )
        updates_layout.addWidget(self.imp_updates_enabled_check)

        self._imp_update_opts = QWidget()
        update_opts_layout = QVBoxLayout(self._imp_update_opts)
        update_opts_layout.setContentsMargins(20, 0, 0, 0)
        update_opts_layout.setSpacing(6)

        self.imp_auto_update_check = QCheckBox("Update automatically")
        self.imp_auto_update_check.setToolTip(
            "Checks for updates on the main deck screen and adds new cards automatically.\n"
            "If removal is enabled below, updates also remove untouched new cards\n"
            "imported from Jiten that are no longer in the linked Jiten deck."
        )
        update_opts_layout.addWidget(self.imp_auto_update_check)

        self.imp_remove_unstudied_check = QCheckBox("Remove untouched new cards that Jiten no longer includes")
        self.imp_remove_unstudied_check.setToolTip(
            "Only removes untouched new cards originally imported from Jiten."
        )
        update_opts_layout.addWidget(self.imp_remove_unstudied_check)
        updates_layout.addWidget(self._imp_update_opts)
        self.imp_updates_enabled_check.toggled.connect(self._imp_update_opts.setVisible)
        body_layout.addWidget(updates_box)

        layout.addWidget(self.imp_body)
        layout.addStretch(1)
        return page

    def _build_card_info_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(8)

        self.ci_enabled_check = QCheckBox("Enable Jiten Card Info")
        font = self.ci_enabled_check.font()
        font.setBold(True)
        self.ci_enabled_check.setFont(font)
        self.ci_enabled_check.toggled.connect(self._on_ci_module_toggled)
        layout.addWidget(self.ci_enabled_check)
        layout.addWidget(
            _tab_subtitle("Shows Jiten word status, frequency ranks, audio, and example sentences on the answer side while reviewing.")
        )

        self.ci_body = QWidget()
        body_layout = QVBoxLayout(self.ci_body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(8)

        box = QGroupBox("Card answer bar")
        box_layout = QVBoxLayout(box)
        box_layout.setSpacing(6)

        self.ci_status_check = QCheckBox("Show Jiten word status")
        self.ci_status_check.setToolTip("Requires a Jiten API key.")
        box_layout.addWidget(self.ci_status_check)

        self.ci_ranks_check = QCheckBox("Show frequency ranks")
        self.ci_ranks_check.toggled.connect(self._update_ci_rank_controls)
        box_layout.addWidget(self.ci_ranks_check)

        self._ci_rank_opts = QWidget()
        rank_opts_layout = QVBoxLayout(self._ci_rank_opts)
        rank_opts_layout.setContentsMargins(20, 0, 0, 2)
        rank_opts_layout.setSpacing(6)

        self.ci_custom_lists_check = QCheckBox("Show saved custom frequency lists (Jiten+)")
        self.ci_custom_lists_check.setToolTip("Show ranks from custom frequency lists saved on your Jiten account.")
        self.ci_custom_lists_check.toggled.connect(self._update_ci_rank_controls)
        rank_opts_layout.addWidget(self.ci_custom_lists_check)

        ranks_row = QHBoxLayout()
        ranks_row.setContentsMargins(0, 2, 0, 0)
        ranks_row.setSpacing(8)
        self.ci_customize_ranks_btn = QPushButton("Customize ranks…")
        self.ci_customize_ranks_btn.setToolTip(
            "Choose which frequency ranks to show (Global, custom lists, and media types) and set their order."
        )
        self.ci_customize_ranks_btn.clicked.connect(self._open_ci_ranks_dialog)
        ranks_row.addWidget(self.ci_customize_ranks_btn)
        ranks_row.addStretch(1)
        rank_opts_layout.addLayout(ranks_row)
        box_layout.addWidget(self._ci_rank_opts)

        self.ci_sentences_check = QCheckBox("Show example sentences from Japanese media")
        self.ci_sentences_check.toggled.connect(self._update_ci_sentence_controls)
        box_layout.addWidget(self.ci_sentences_check)

        self._ci_sent_opts = QWidget()
        sent_opts_layout = QVBoxLayout(self._ci_sent_opts)
        sent_opts_layout.setContentsMargins(20, 0, 0, 0)
        sent_opts_layout.setSpacing(6)
        self.ci_furigana_check = QCheckBox("Show furigana on example sentences")
        sent_opts_layout.addWidget(self.ci_furigana_check)

        sent_form_box = QWidget()
        self._ci_sent_form = form_layout(sent_form_box)
        self._ci_sent_form.setContentsMargins(0, 2, 0, 8)
        self._ci_sent_form.setSpacing(6)
        self._ci_sent_form.setFieldGrowthPolicy(_FIELDS_AT_SIZE_HINT)

        self.ci_sent_mode_combo = QComboBox()
        for label, mode in SENTENCE_MODE_CHOICES:
            self.ci_sent_mode_combo.addItem(label, mode)
        self.ci_sent_mode_combo.setToolTip(
            "How example sentences are ordered.\n"
            "Readable / i+1 needs Jiten+ (uses Random without it)."
        )
        self.ci_sent_mode_combo.currentIndexChanged.connect(self._update_ci_readable_status_visible)
        self._ci_sent_form.addRow("Sentence order", self.ci_sent_mode_combo)

        self.ci_media_btn = QPushButton("All media")
        self.ci_media_btn.setMaximumWidth(260)
        self._ci_media_menu = _StayOpenMenu(self.ci_media_btn)
        self._ci_media_all_action = QAction("All media", self._ci_media_menu)
        self._ci_media_all_action.setCheckable(True)
        self._ci_media_all_action.triggered.connect(self._on_ci_media_all)
        self._ci_media_menu.addAction(self._ci_media_all_action)
        self._ci_media_menu.addSeparator()
        self._ci_media_actions: dict[int, QAction] = {}
        for mt_id, mt_label in MEDIA_TYPE_LABELS.items():
            act = QAction(mt_label, self._ci_media_menu)
            act.setCheckable(True)
            act.triggered.connect(self._on_ci_media_toggled)
            self._ci_media_menu.addAction(act)
            self._ci_media_actions[mt_id] = act
        self.ci_media_btn.setMenu(self._ci_media_menu)
        self.ci_media_btn.setToolTip("Limit example sentences to specific media types.")
        self._ci_sent_form.addRow("Media filter", self.ci_media_btn)

        self._ci_status_label = QLabel("Media lists")
        self.ci_status_btn = QPushButton("All lists")
        self.ci_status_btn.setMaximumWidth(260)
        self._ci_status_menu = _StayOpenMenu(self.ci_status_btn)
        self._ci_status_all_action = QAction("All lists", self._ci_status_menu)
        self._ci_status_all_action.setCheckable(True)
        self._ci_status_all_action.triggered.connect(self._on_ci_status_all)
        self._ci_status_menu.addAction(self._ci_status_all_action)
        self._ci_status_menu.addSeparator()
        self._ci_status_actions: dict[int, QAction] = {}
        for st_id, st_label in READABLE_STATUS_LABELS.items():
            act = QAction(st_label, self._ci_status_menu)
            act.setCheckable(True)
            act.triggered.connect(self._on_ci_status_toggled)
            self._ci_status_menu.addAction(act)
            self._ci_status_actions[st_id] = act
        self.ci_status_btn.setMenu(self._ci_status_menu)
        self.ci_status_btn.setToolTip("Limit Readable / i+1 sentences to media in your chosen Jiten lists.")
        self._ci_sent_form.addRow(self._ci_status_label, self.ci_status_btn)
        sent_opts_layout.addWidget(sent_form_box)
        box_layout.addWidget(self._ci_sent_opts)

        self.ci_tts_check = QCheckBox("Show Jiten TTS play buttons")
        self.ci_tts_check.setToolTip("Uses your Jiten TTS voice settings. Audio only plays when you click.")
        box_layout.addWidget(self.ci_tts_check)
        body_layout.addWidget(box)

        layout.addWidget(self.ci_body)
        layout.addStretch(1)
        return page

    def _build_deck_tools_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(8)

        self.dt_enabled_check = QCheckBox("Enable Jiten Deck Tools")
        font = self.dt_enabled_check.font()
        font.setBold(True)
        self.dt_enabled_check.setFont(font)
        self.dt_enabled_check.toggled.connect(self._on_dt_module_toggled)
        layout.addWidget(self.dt_enabled_check)
        layout.addWidget(
            _tab_subtitle("Suspend cards you already know on Jiten and reorder new cards by frequency or unknown words.")
        )

        self.dt_body = QWidget()
        body_layout = QVBoxLayout(self.dt_body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(8)

        box = QGroupBox("Suspend cards you already know")
        box_layout = QVBoxLayout(box)
        box_layout.setSpacing(6)

        box_layout.addWidget(QLabel("Suspend words that are:"))
        states_row = QHBoxLayout()
        states_row.setContentsMargins(12, 0, 0, 0)
        states_row.setSpacing(16)
        self.dt_mastered_check = QCheckBox("Mastered")
        states_row.addWidget(self.dt_mastered_check)
        self.dt_mature_check = QCheckBox("Mature")
        states_row.addWidget(self.dt_mature_check)
        self.dt_blacklisted_check = QCheckBox("Blacklisted")
        states_row.addWidget(self.dt_blacklisted_check)
        self.dt_young_check = QCheckBox("Young")
        states_row.addWidget(self.dt_young_check)
        states_row.addStretch(1)
        box_layout.addLayout(states_row)

        action_row = QHBoxLayout()
        self.dt_open_suspend_btn: QPushButton | None = None
        if self.on_open_suspend_known is not None:
            self.dt_open_suspend_btn = QPushButton("Suspend known cards…")
            self.dt_open_suspend_btn.clicked.connect(self._open_suspend_clicked)
            action_row.addWidget(self.dt_open_suspend_btn)
        self.dt_revert_btn: QPushButton | None = None
        if self.on_revert_last_suspend is not None:
            self.dt_revert_btn = QPushButton("Undo last suspension…")
            self.dt_revert_btn.clicked.connect(self._revert_last_suspend_clicked)
            action_row.addWidget(self.dt_revert_btn)
        self.dt_unsuspend_all_btn: QPushButton | None = None
        if self.on_unsuspend_all_jiten is not None:
            self.dt_unsuspend_all_btn = QPushButton("Unsuspend all…")
            self.dt_unsuspend_all_btn.setToolTip(
                "Unsuspend all cards suspended by Jiten Deck Tools.\n"
                "Cards you suspended yourself won't be changed."
            )
            self.dt_unsuspend_all_btn.clicked.connect(self._unsuspend_all_jiten_clicked)
            action_row.addWidget(self.dt_unsuspend_all_btn)
        action_row.addStretch(1)
        box_layout.addLayout(action_row)

        self.dt_status_label = _wrap("")
        self.dt_status_label.setTextFormat(_PLAIN_TEXT)
        box_layout.addWidget(self.dt_status_label)
        body_layout.addWidget(box)

        dup_box = QGroupBox("Duplicate new cards")
        dup_layout = QVBoxLayout(dup_box)
        dup_layout.setSpacing(6)
        self.dt_auto_suspend_dups_check = QCheckBox("Automatically suspend duplicate new cards when reviewing")
        self.dt_auto_suspend_dups_check.setToolTip(
            "Suspends duplicate new cards in other Jiten-connected decks after non-Again reviews or AnkiWeb sync. "
            f"Undo with {native_shortcut('Ctrl+Z')} or Unsuspend all."
        )
        self.dt_auto_suspend_dups_check.toggled.connect(self._update_dt_auto_suspend_controls)
        dup_layout.addWidget(self.dt_auto_suspend_dups_check)

        self.dt_auto_suspend_cross_wrap = QWidget()
        cross_layout = QHBoxLayout(self.dt_auto_suspend_cross_wrap)
        cross_layout.setContentsMargins(18, 0, 0, 0)
        cross_layout.setSpacing(6)
        self.dt_auto_suspend_cross_check = QCheckBox("Also match across different note types")
        self.dt_auto_suspend_cross_check.setToolTip(
            "By default, only the same note type and card template match."
        )
        cross_layout.addWidget(self.dt_auto_suspend_cross_check)
        cross_layout.addStretch(1)
        self.dt_auto_suspend_cross_wrap.setVisible(False)
        dup_layout.addWidget(self.dt_auto_suspend_cross_wrap)
        body_layout.addWidget(dup_box)

        reorder_box = QGroupBox("Reorder new cards")
        reorder_layout = QVBoxLayout(reorder_box)
        reorder_layout.setSpacing(6)
        reorder_row = QHBoxLayout()
        self.dt_open_reorder_btn: QPushButton | None = None
        if self.on_open_reorder_freq is not None:
            self.dt_open_reorder_btn = QPushButton("Reorder new cards…")
            self.dt_open_reorder_btn.clicked.connect(self._open_reorder_clicked)
            reorder_row.addWidget(self.dt_open_reorder_btn)
        reorder_row.addStretch(1)
        reorder_layout.addLayout(reorder_row)
        body_layout.addWidget(reorder_box)

        layout.addWidget(self.dt_body)
        layout.addStretch(1)
        return page

    def _on_custom_url_toggled(self, visible: bool) -> None:
        self._set_url_visible(visible)
        self._reset_ci_loaded_lists()

    def _set_url_visible(self, visible: bool) -> None:
        _set_form_row_visible(self._account_form, self._url_label, self.url_edit, visible)
        if not visible:
            self._set_account_status("")

    def _set_account_status(self, text: str, ok: bool | None = None, tip: str = "") -> None:
        self.test_label.setText(text)
        self.test_label.setToolTip(tip)
        if ok is True:
            self.test_label.setStyleSheet(f"color: {_status_color(self, 'ok')};")
        elif ok is False:
            self.test_label.setStyleSheet(f"color: {_status_color(self, 'error')};")
        else:
            self.test_label.setStyleSheet("")
        self.test_label.setVisible(bool(text))

    def _update_key_hint(self) -> None:
        has_key = bool(self.key_edit.text().strip())
        _set_form_row_visible(self._account_form, self._key_hint_label, self._key_hint, not has_key)
        self.cov_refresh_button.setEnabled(has_key and self.cov_enabled_check.isChecked())
        self.cov_refresh_button.setToolTip("" if has_key else "Enter your Jiten API key first.")

    def _on_account_edited(self, _text: str = "") -> None:
        self._set_account_status("")
        self._reset_ci_loaded_lists()
        self._update_key_hint()
        self._update_sync_buttons()

    def _on_sync_module_toggled(self, enabled: bool) -> None:
        self.sync_body.setEnabled(enabled)
        self._update_sync_buttons()
        self._update_imp_sync_checkbox()

    def _on_cov_module_toggled(self, enabled: bool) -> None:
        self.cov_body.setEnabled(enabled)
        self._update_key_hint()

    def _on_imp_module_toggled(self, enabled: bool) -> None:
        self.imp_body.setEnabled(enabled)

    def _on_ci_module_toggled(self, enabled: bool) -> None:
        self.ci_body.setEnabled(enabled)

    def _on_dt_module_toggled(self, enabled: bool) -> None:
        self.dt_body.setEnabled(enabled)

    def _update_dt_auto_suspend_controls(self, enabled: bool) -> None:
        self.dt_auto_suspend_cross_wrap.setVisible(bool(enabled))

    def _confirm_save_before_action(self, action_name: str) -> bool:
        """Prompts before saving unsaved Settings changes so action buttons never silently commit edits."""
        if self._collect().to_config() == self._saved_config:
            return True
        answer = QMessageBox.question(
            self,
            "Save settings?",
            f"You have unsaved settings changes.\n\nSave them before {action_name}?",
        )
        if answer != _MSG_YES or self._force_closing:
            return False
        self._save()
        return True

    def _open_suspend_clicked(self) -> None:
        if self.on_open_suspend_known is None:
            return
        if not self._validate_url():
            return
        if not self._confirm_save_before_action("opening Suspend known cards"):
            return
        self.on_open_suspend_known()

    def _open_reorder_clicked(self) -> None:
        if self.on_open_reorder_freq is None:
            return
        if not self._validate_url():
            return
        if not self._confirm_save_before_action("opening Reorder new cards"):
            return
        self.on_open_reorder_freq()

    def _revert_last_suspend_clicked(self) -> None:
        if self.on_revert_last_suspend is None:
            return
        answer = QMessageBox.question(
            self,
            "Undo last suspension",
            "Unsuspend the last group of cards Jiten suspended?\n\n"
            "Cards you've studied or suspended yourself won't be changed.",
        )
        if answer != _MSG_YES or self._force_closing:
            return
        msg = self.on_revert_last_suspend()
        self._refresh_dt_status()
        self.dt_status_label.setText(msg)
        self.dt_status_label.setVisible(bool(msg))

    def _unsuspend_all_jiten_clicked(self) -> None:
        if self.on_unsuspend_all_jiten is None:
            return
        answer = QMessageBox.question(
            self,
            "Unsuspend cards suspended by Jiten",
            "Unsuspend all cards suspended by Jiten Deck Tools?\n\n"
            "Cards you suspended yourself won't be changed.",
        )
        if answer != _MSG_YES or self._force_closing:
            return
        msg = self.on_unsuspend_all_jiten()
        self._refresh_dt_status()
        self.dt_status_label.setText(msg)
        self.dt_status_label.setVisible(bool(msg))

    def _refresh_dt_status(self) -> None:
        if self.get_suspend_status is not None:
            raw = self.get_suspend_status()
            if isinstance(raw, tuple) and len(raw) == 3:
                text, can_undo, can_unsuspend_all = str(raw[0]), bool(raw[1]), bool(raw[2])
            else:
                text = str(raw or "")
                can_undo = "Last suspension:" in text or "Last suspend:" in text
                can_unsuspend_all = "suspended by Jiten" in text or "jiten::suspended" in text
            self.dt_status_label.setText(text)
            self.dt_status_label.setVisible(bool(text))
            if self.dt_revert_btn is not None:
                self.dt_revert_btn.setEnabled(can_undo)
            if self.dt_unsuspend_all_btn is not None:
                self.dt_unsuspend_all_btn.setEnabled(can_unsuspend_all)

    def _update_ci_rank_controls(self, _checked: bool = True) -> None:
        self._ci_rank_opts.setVisible(self.ci_ranks_check.isChecked())

    def _reset_ci_loaded_lists(self) -> None:
        self._ci_loaded_lists = None
        self._ci_loaded_lists_cred = None

    def _open_ci_ranks_dialog(self) -> None:
        api_base = self._current_api_base()
        api_key = self.key_edit.text().strip()
        cred = (api_base, api_key)
        loaded_for_cred = (
            self._ci_loaded_lists
            if (self._ci_loaded_lists is not None and self._ci_loaded_lists_cred == cred)
            else None
        )

        def fetch_lists(force: bool, done: Callable[[bool, Any], None]) -> None:
            if not api_key:
                done(False, "Enter your Jiten API key first.")
                return
            if not self._validate_url():
                done(False, "Check your custom server URL first.")
                return
            if self.on_fetch_frequency_lists is None:
                done(False, "Couldn't load custom frequency lists.")
                return
            if not force and self._ci_loaded_lists is not None and self._ci_loaded_lists_cred == cred:
                done(True, list(self._ci_loaded_lists))
                return

            def _cb(ok: bool, payload: Any) -> None:
                if self._force_closing:
                    return
                if ok and (self._current_api_base(), self.key_edit.text().strip()) == cred:
                    self._ci_loaded_lists = list(payload or [])
                    self._ci_loaded_lists_cred = cred
                done(ok, payload)

            self.on_fetch_frequency_lists(api_base, api_key, _cb)

        def on_ranks_preview(
            show_overall: bool,
            hidden_lists: list[int],
            hidden_media: list[int],
            rank_order: list[str],
        ) -> None:
            if self.on_preview is None or self._force_closing:
                return
            draft = self._collect()
            draft.card_info.show_overall_rank = show_overall
            draft.card_info.hidden_frequency_list_ids = list(hidden_lists)
            draft.card_info.hidden_rank_media_types = list(hidden_media)
            draft.card_info.rank_order = list(rank_order)
            self.on_preview(draft)

        dlg = FrequencyRanksDialog(
            self,
            show_overall=self._ci_show_overall,
            show_custom_lists=self.ci_custom_lists_check.isChecked(),
            hidden_list_ids=self._ci_hidden_list_ids,
            hidden_media_types=self._ci_hidden_media_types,
            rank_order=self._ci_rank_order,
            loaded_lists=loaded_for_cred,
            has_api_key=bool(api_key),
            on_fetch_lists=fetch_lists if self.on_fetch_frequency_lists is not None else None,
            on_preview=on_ranks_preview if self.on_preview is not None else None,
        )
        self._ci_ranks_dialog = dlg
        try:
            accepted = dlg.exec() if hasattr(dlg, "exec") else dlg.exec_()
        finally:
            self._ci_ranks_dialog = None
        if accepted:
            self._ci_show_overall = dlg.result_show_overall
            self._ci_hidden_list_ids = set(dlg.result_hidden_list_ids)
            self._ci_hidden_media_types = set(dlg.result_hidden_media_types)
            self._ci_rank_order = list(dlg.result_rank_order)
            if dlg.result_loaded_lists is not None:
                self._ci_loaded_lists = list(dlg.result_loaded_lists)
                self._ci_loaded_lists_cred = cred
            self._emit_preview()
        else:
            self._emit_preview()

    def _update_ci_sentence_controls(self, checked: bool = True) -> None:
        self._ci_sent_opts.setVisible(bool(checked))
        self._update_ci_readable_status_visible()

    def _update_ci_readable_status_visible(self, _index: int = 0) -> None:
        is_readable = self.ci_sent_mode_combo.currentData() == "readable"
        _set_form_row_visible(self._ci_sent_form, self._ci_status_label, self.ci_status_btn, is_readable)

    def _set_ci_readable_statuses(self, statuses: list[int]) -> None:
        chosen = set(normalize_readable_statuses(statuses))
        self._ci_status_all_action.blockSignals(True)
        self._ci_status_all_action.setChecked(not chosen)
        self._ci_status_all_action.blockSignals(False)
        for st_id, act in self._ci_status_actions.items():
            act.blockSignals(True)
            act.setChecked(st_id in chosen)
            act.blockSignals(False)
        self._refresh_ci_status_button_text()

    def _selected_ci_readable_statuses(self) -> list[int]:
        chosen = [st_id for st_id, act in self._ci_status_actions.items() if act.isChecked()]
        if len(chosen) == len(self._ci_status_actions):
            return []
        return chosen

    def _on_ci_status_all(self, _checked: bool = False) -> None:
        self._set_ci_readable_statuses([])
        self._emit_preview()

    def _on_ci_status_toggled(self, _checked: bool = False) -> None:
        chosen = self._selected_ci_readable_statuses()
        if not chosen:
            self._set_ci_readable_statuses([])
            self._emit_preview()
            return
        self._ci_status_all_action.blockSignals(True)
        self._ci_status_all_action.setChecked(False)
        self._ci_status_all_action.blockSignals(False)
        self._refresh_ci_status_button_text()
        self._emit_preview()

    def _refresh_ci_status_button_text(self) -> None:
        chosen = self._selected_ci_readable_statuses()
        if not chosen:
            self.ci_status_btn.setText("All lists")
            return
        labels = [READABLE_STATUS_LABELS[st_id] for st_id in chosen if st_id in READABLE_STATUS_LABELS]
        self.ci_status_btn.setText(", ".join(labels))

    def _set_ci_media_types(self, media_types: list[int]) -> None:
        chosen = set(normalize_sentence_media_types(media_types))
        self._ci_media_all_action.blockSignals(True)
        self._ci_media_all_action.setChecked(not chosen)
        self._ci_media_all_action.blockSignals(False)
        for mt_id, act in self._ci_media_actions.items():
            act.blockSignals(True)
            act.setChecked(mt_id in chosen)
            act.blockSignals(False)
        self._refresh_ci_media_button_text()

    def _selected_ci_media_types(self) -> list[int]:
        chosen = [mt_id for mt_id, act in self._ci_media_actions.items() if act.isChecked()]
        if len(chosen) == len(self._ci_media_actions):
            return []
        return chosen

    def _on_ci_media_all(self, _checked: bool = False) -> None:
        self._set_ci_media_types([])
        self._emit_preview()

    def _on_ci_media_toggled(self, _checked: bool = False) -> None:
        chosen = self._selected_ci_media_types()
        if not chosen:
            self._set_ci_media_types([])
            self._emit_preview()
            return
        self._ci_media_all_action.blockSignals(True)
        self._ci_media_all_action.setChecked(False)
        self._ci_media_all_action.blockSignals(False)
        self._refresh_ci_media_button_text()
        self._emit_preview()

    def _refresh_ci_media_button_text(self) -> None:
        chosen = self._selected_ci_media_types()
        if not chosen or len(chosen) == len(self._ci_media_actions):
            self.ci_media_btn.setText("All media")
            return
        labels = [MEDIA_TYPE_LABELS[mt_id] for mt_id in chosen if mt_id in MEDIA_TYPE_LABELS]
        if len(labels) <= 3:
            self.ci_media_btn.setText(", ".join(labels))
        else:
            self.ci_media_btn.setText(f"{len(labels)} media types")

    def _update_imp_sync_checkbox(self) -> None:
        sync_on = self.sync_enabled_check.isChecked()
        self.imp_add_sync_check.setEnabled(sync_on)
        if sync_on:
            self.imp_add_sync_check.setToolTip(
                "Automatically add newly imported Jiten decks to Jiten Sync."
            )
        else:
            self.imp_add_sync_check.setToolTip("Enable Jiten Sync to add imported decks automatically.")

    def _update_sync_buttons(self) -> None:
        sync_on = self.sync_enabled_check.isChecked()
        ready = sync_on and bool(self.key_edit.text().strip() and self.settings.decks)
        tip = "" if ready else (
            "Enable Jiten Sync first." if not sync_on
            else "Enter your API key and add at least one deck first."
        )
        self.sync_button.setEnabled(ready)
        self.full_button.setEnabled(ready)
        self.sync_button.setToolTip(tip)
        self.full_button.setToolTip(tip)

    def _update_backup_keep_visible(self, _index: int = 0) -> None:
        backups_on = self.backup_combo.currentData() != "off"
        for widget in (self._backup_keep_label, self.backup_keep_spin, self._backup_unit_label):
            widget.setVisible(backups_on)

    def _update_deck_buttons(self, row: int = -1) -> None:
        selected = row >= 0
        self.edit_deck_button.setEnabled(selected)
        self.remove_deck_button.setEnabled(selected)

    def _enabled_tabs_from_ui(self) -> list[str]:
        return [key for key, _label in TAB_LABELS if self._tab_checks[key].isChecked()]

    def _sync_cov_tab_controls(self, _checked: bool = False) -> None:
        enabled = self._enabled_tabs_from_ui()
        lock_single = len(enabled) == 1
        for key, check in self._tab_checks.items():
            locked = lock_single and check.isChecked()
            check.setEnabled(not locked)
            check.setToolTip("At least one list must stay enabled." if locked else "")

        previous = self.cov_tab_combo.currentData()
        self.cov_tab_combo.blockSignals(True)
        self.cov_tab_combo.clear()
        for key, label in TAB_LABELS:
            if key in enabled:
                self.cov_tab_combo.addItem(label, key)
        idx = self.cov_tab_combo.findData(previous)
        self.cov_tab_combo.setCurrentIndex(max(0, idx))
        self.cov_tab_combo.blockSignals(False)

    def _load(self) -> None:
        self.key_edit.setText(self.settings.api_key)
        self.key_edit.textChanged.connect(self._on_account_edited)
        custom_url = self.settings.api_base != DEFAULT_API_BASE
        self.url_edit.setText("" if not custom_url else self.settings.api_base)
        self.url_edit.textChanged.connect(lambda _t: (self._set_account_status(""), self._reset_ci_loaded_lists()))
        self.custom_url_check.setChecked(custom_url)
        self._set_url_visible(custom_url)
        self._set_account_expanded(not self.settings.api_key.strip())
        self.title_combo.setCurrentIndex(max(0, self.title_combo.findData(self.settings.title_language)))

        self.sync_enabled_check.setChecked(self.settings.sync_enabled)
        self.sync_body.setEnabled(self.settings.sync_enabled)
        self.auto_check.setChecked(self.settings.auto_sync)
        self.toolbar_check.setChecked(self.settings.show_toolbar_button)
        self.backup_combo.setCurrentIndex(max(0, self.backup_combo.findData(self.settings.auto_backup)))
        self.backup_keep_spin.setValue(self.settings.backup_keep)
        self._backup_unit_label.setText("backup" if int(self.settings.backup_keep) == 1 else "backups")
        self._update_backup_keep_visible()
        self.backup_combo.currentIndexChanged.connect(self._update_backup_keep_visible)
        self._refresh_decks()

        cov = self.settings.coverage
        self.cov_enabled_check.setChecked(cov.enabled)
        self.cov_body.setEnabled(cov.enabled)
        enabled_set = set(cov.enabled_tabs)
        for key, check in self._tab_checks.items():
            check.blockSignals(True)
            check.setChecked(key in enabled_set)
            check.blockSignals(False)
        self._sync_cov_tab_controls()
        self.cov_tab_combo.setCurrentIndex(max(0, self.cov_tab_combo.findData(cov.default_tab)))
        self.cov_sort_combo.setCurrentIndex(max(0, self.cov_sort_combo.findData(cov.sort_by)))
        self.cov_position_combo.setCurrentIndex(max(0, self.cov_position_combo.findData(cov.position)))
        self.cov_max_decks_spin.setValue(cov.max_decks)
        self.cov_known_check.setChecked(cov.show_known_words)
        self.cov_thumbs_check.setChecked(cov.show_thumbnails)
        self.cov_delta_check.setChecked(cov.show_daily_delta)
        self.cov_unique_check.setChecked(cov.show_unique_coverage)
        self.cov_sentences_check.setChecked(cov.show_sentence_stats)
        refresh_idx = self.cov_refresh_combo.findData(cov.auto_refresh_minutes)
        if refresh_idx < 0:
            unit = "minute" if cov.auto_refresh_minutes == 1 else "minutes"
            self.cov_refresh_combo.addItem(f"{cov.auto_refresh_minutes} {unit}", cov.auto_refresh_minutes)
            refresh_idx = self.cov_refresh_combo.count() - 1
        self.cov_refresh_combo.setCurrentIndex(refresh_idx)
        self.cov_after_review_check.setChecked(cov.refresh_after_review)

        imp = self.settings.importer
        self.imp_enabled_check.setChecked(imp.enabled)
        self.imp_body.setEnabled(imp.enabled)
        self.imp_use_parent_check.setChecked(imp.use_parent_deck)
        self.imp_parent_edit.setText(imp.parent_deck)
        self.imp_parent_edit.setEnabled(imp.use_parent_deck)
        self.imp_remember_check.setChecked(imp.remember_download_options)
        self.imp_toolbar_check.setChecked(imp.show_toolbar_button)
        self.imp_add_sync_check.setChecked(imp.add_to_jiten_sync)
        updates_on = bool(getattr(imp, "enable_deck_updates", True))
        self.imp_updates_enabled_check.setChecked(updates_on)
        self._imp_update_opts.setVisible(updates_on)
        self.imp_auto_update_check.setChecked(bool(getattr(imp, "auto_update_linked_decks", False)))
        self.imp_remove_unstudied_check.setChecked(bool(getattr(imp, "remove_removed_new_cards", True)))
        self._update_imp_sync_checkbox()

        ci = self.settings.card_info
        self.ci_enabled_check.setChecked(ci.enabled)
        self.ci_body.setEnabled(ci.enabled)
        self.ci_status_check.setChecked(ci.show_word_status)
        self.ci_ranks_check.setChecked(ci.show_frequency_ranks)
        self.ci_custom_lists_check.setChecked(ci.show_custom_frequency_lists)
        self._ci_show_overall = ci.show_overall_rank
        self._ci_hidden_list_ids = set(normalize_hidden_list_ids(ci.hidden_frequency_list_ids))
        self._ci_hidden_media_types = set(normalize_sentence_media_types(ci.hidden_rank_media_types))
        self._ci_rank_order = normalize_rank_order(ci.rank_order)
        self._update_ci_rank_controls()
        self.ci_sentences_check.setChecked(ci.show_example_sentences)
        self.ci_furigana_check.setChecked(ci.show_furigana)
        self.ci_tts_check.setChecked(ci.show_tts_audio)
        self.ci_sent_mode_combo.setCurrentIndex(max(0, self.ci_sent_mode_combo.findData(ci.sentence_mode)))
        self._set_ci_media_types(ci.sentence_media_types)
        self._set_ci_readable_statuses(ci.readable_statuses)
        self._update_ci_sentence_controls(ci.show_example_sentences)

        dt = self.settings.deck_tools
        self.dt_enabled_check.setChecked(dt.enabled)
        self.dt_body.setEnabled(dt.enabled)
        self.dt_mastered_check.setChecked(dt.suspend_include_mastered)
        self.dt_mature_check.setChecked(dt.suspend_include_mature)
        self.dt_blacklisted_check.setChecked(dt.suspend_include_blacklisted)
        self.dt_young_check.setChecked(dt.suspend_include_young)
        self.dt_auto_suspend_dups_check.setChecked(dt.auto_suspend_duplicates)
        self.dt_auto_suspend_cross_check.setChecked(dt.auto_suspend_cross_notetype)
        self._update_dt_auto_suspend_controls(dt.auto_suspend_duplicates)
        self._refresh_dt_status()

        self._update_key_hint()

    def _live_deck_name(self, deck: DeckSync) -> str:
        live = self.col.decks.get(deck.deck_id, default=False)
        return live["name"] if isinstance(live, dict) and live.get("name") else deck.deck_name

    def _refresh_decks(self) -> None:
        self.deck_list.clear()
        for deck in self.settings.decks:
            parts = [
                f"{m.name} → {m.word_field}" + (" [parsed]" if m.parse_words else "")
                for m in deck.note_types.values()
            ]
            missing = "" if self.col.decks.get(deck.deck_id, default=False) else "  [missing]"
            item = QListWidgetItem(f"{self._live_deck_name(deck)}  ({', '.join(parts)}){missing}")
            item.setData(_USER_ROLE, deck.deck_id)
            self.deck_list.addItem(item)
        self._update_deck_buttons(self.deck_list.currentRow())
        self._update_sync_buttons()

    def _current_api_base(self) -> str:
        if not self.custom_url_check.isChecked():
            return DEFAULT_API_BASE
        return self.url_edit.text().strip().rstrip("/") or DEFAULT_API_BASE

    def _collect(self) -> Settings:
        enabled_tabs = normalize_enabled_tabs(self._enabled_tabs_from_ui())
        default_tab = str(self.cov_tab_combo.currentData() or enabled_tabs[0])
        if default_tab not in enabled_tabs:
            default_tab = enabled_tabs[0]
        sort_by = str(self.cov_sort_combo.currentData() or "totalCoverage")
        sort_order = (
            self.settings.coverage.effective_sort_order
            if sort_by == self.settings.coverage.sort_by
            else default_sort_order(sort_by)
        )
        cov = CoverageSettings(
            enabled=self.cov_enabled_check.isChecked(),
            enabled_tabs=enabled_tabs,
            default_tab=default_tab,
            sort_by=sort_by,
            sort_order=sort_order,
            position=str(self.cov_position_combo.currentData() or "above"),
            width=self.settings.coverage.width,
            max_decks=clamp_max_decks(self.cov_max_decks_spin.value()),
            show_known_words=self.cov_known_check.isChecked(),
            show_thumbnails=self.cov_thumbs_check.isChecked(),
            show_daily_delta=self.cov_delta_check.isChecked(),
            show_unique_coverage=self.cov_unique_check.isChecked(),
            show_sentence_stats=self.cov_sentences_check.isChecked(),
            auto_refresh_minutes=clamp_auto_refresh_minutes(self.cov_refresh_combo.currentData()),
            refresh_after_review=self.cov_after_review_check.isChecked(),
            collapsed=self.settings.coverage.collapsed,
            pinned_deck_ids=list(self.settings.coverage.pinned_deck_ids),
        )
        imp = ImporterSettings(
            enabled=self.imp_enabled_check.isChecked(),
            show_toolbar_button=self.imp_toolbar_check.isChecked(),
            use_parent_deck=self.imp_use_parent_check.isChecked(),
            parent_deck=normalize_parent_deck(self.imp_parent_edit.text()),
            add_to_jiten_sync=self.imp_add_sync_check.isChecked(),
            remember_download_options=self.imp_remember_check.isChecked(),
            enable_deck_updates=self.imp_updates_enabled_check.isChecked(),
            auto_update_linked_decks=self.imp_auto_update_check.isChecked(),
            remove_removed_new_cards=self.imp_remove_unstudied_check.isChecked(),
            download_prefs=self.settings.importer.download_prefs,
            custom_note_type_maps={
                k: dict(v) for k, v in self.settings.importer.custom_note_type_maps.items()
            },
        )
        ci = CardInfoSettings(
            enabled=self.ci_enabled_check.isChecked(),
            show_word_status=self.ci_status_check.isChecked(),
            show_frequency_ranks=self.ci_ranks_check.isChecked(),
            show_overall_rank=self._ci_show_overall,
            show_custom_frequency_lists=self.ci_custom_lists_check.isChecked(),
            hidden_frequency_list_ids=normalize_hidden_list_ids(list(self._ci_hidden_list_ids)),
            hidden_rank_media_types=normalize_sentence_media_types(list(self._ci_hidden_media_types)),
            rank_order=normalize_rank_order(self._ci_rank_order),
            show_example_sentences=self.ci_sentences_check.isChecked(),
            show_furigana=self.ci_furigana_check.isChecked(),
            show_tts_audio=self.ci_tts_check.isChecked(),
            sentence_mode=normalize_sentence_mode(self.ci_sent_mode_combo.currentData() or DEFAULT_SENTENCE_MODE),
            sentence_media_types=normalize_sentence_media_types(self._selected_ci_media_types()),
            readable_statuses=normalize_readable_statuses(self._selected_ci_readable_statuses()),
        )
        dt = DeckToolsSettings(
            enabled=self.dt_enabled_check.isChecked(),
            suspend_include_mastered=self.dt_mastered_check.isChecked(),
            suspend_include_mature=self.dt_mature_check.isChecked(),
            suspend_include_blacklisted=self.dt_blacklisted_check.isChecked(),
            suspend_include_young=self.dt_young_check.isChecked(),
            auto_suspend_duplicates=self.dt_auto_suspend_dups_check.isChecked(),
            auto_suspend_cross_notetype=self.dt_auto_suspend_cross_check.isChecked(),
        )
        return Settings(
            api_key=self.key_edit.text().strip(),
            api_base=self._current_api_base(),
            title_language=str(self.title_combo.currentData() or DEFAULT_TITLE_LANGUAGE),
            setup_done=True,
            sync_enabled=self.sync_enabled_check.isChecked(),
            auto_sync=self.auto_check.isChecked(),
            show_toolbar_button=self.toolbar_check.isChecked(),
            auto_backup=self.backup_combo.currentData() or "off",
            backup_keep=clamp_backup_keep(self.backup_keep_spin.value()),
            decks=list(self.settings.decks),
            coverage=cov,
            importer=imp,
            card_info=ci,
            deck_tools=dt,
        )

    def _validate_url(self) -> bool:
        problem = address_problem(self._current_api_base())
        if problem:
            self._set_account_expanded(True)
            self._set_account_status(problem, ok=False)
            return False
        return True

    def _save(self) -> None:
        self.settings = self._collect()
        self._saved_config = self.settings.to_config()
        if self.account_details.isHidden():
            self._set_account_expanded(not self.settings.api_key)
        self.on_save(self.settings)

    def _save_clicked(self) -> None:
        if not self._validate_url():
            return
        sync_on = self.sync_enabled_check.isChecked()
        cov_on = self.cov_enabled_check.isChecked()
        imp_on = self.imp_enabled_check.isChecked()
        ci_on = self.ci_enabled_check.isChecked()
        dt_on = self.dt_enabled_check.isChecked()
        has_key = bool(self.key_edit.text().strip())
        if sync_on and has_key and not self.settings.decks and not cov_on and not imp_on and not ci_on and not dt_on:
            answer = QMessageBox.question(
                self,
                "No decks added",
                "You haven't added any decks yet. Nothing will sync until you add one.\n\n"
                "Save anyway?",
            )
            if answer != _MSG_YES or self._force_closing:
                return
        elif sync_on and self.settings.decks and not has_key:
            answer = QMessageBox.question(
                self,
                "No API key",
                "You haven't entered an API key yet. Nothing will sync until you add one.\n\n"
                "Save anyway?",
            )
            if answer != _MSG_YES or self._force_closing:
                return
        self._save()
        self.accept()

    def _connect_live_preview(self) -> None:
        if self.on_preview is None:
            return
        self.title_combo.currentIndexChanged.connect(self._emit_preview)
        self.sync_enabled_check.toggled.connect(self._emit_preview)
        self.toolbar_check.toggled.connect(self._emit_preview)
        self.cov_enabled_check.toggled.connect(self._emit_preview)
        for check in self._tab_checks.values():
            check.toggled.connect(self._emit_preview)
        self.cov_tab_combo.currentIndexChanged.connect(self._emit_preview)
        self.cov_sort_combo.currentIndexChanged.connect(self._emit_preview)
        self.cov_position_combo.currentIndexChanged.connect(self._emit_preview)
        self.cov_max_decks_spin.valueChanged.connect(self._emit_preview)
        self.cov_known_check.toggled.connect(self._emit_preview)
        self.cov_thumbs_check.toggled.connect(self._emit_preview)
        self.cov_delta_check.toggled.connect(self._emit_preview)
        self.cov_unique_check.toggled.connect(self._emit_preview)
        self.cov_sentences_check.toggled.connect(self._emit_preview)
        self.imp_enabled_check.toggled.connect(self._emit_preview)
        self.imp_toolbar_check.toggled.connect(self._emit_preview)
        self.imp_updates_enabled_check.toggled.connect(self._emit_preview)
        self.ci_enabled_check.toggled.connect(self._emit_preview)
        self.ci_status_check.toggled.connect(self._emit_preview)
        self.ci_ranks_check.toggled.connect(self._emit_preview)
        self.ci_custom_lists_check.toggled.connect(self._emit_preview)
        self.ci_sentences_check.toggled.connect(self._emit_preview)
        self.ci_furigana_check.toggled.connect(self._emit_preview)
        self.ci_sent_mode_combo.currentIndexChanged.connect(self._emit_preview)
        self.ci_tts_check.toggled.connect(self._emit_preview)

    def _emit_preview(self, *_args: Any) -> None:
        if self.on_preview is None or not self._loaded or self._force_closing:
            return
        self.on_preview(self._collect())

    def force_close(self) -> None:
        """Closes without prompting, used when Anki is switching or closing the profile."""
        self._force_closing = True
        if self._ci_ranks_dialog is not None:
            try:
                self._ci_ranks_dialog.reject()
            except RuntimeError:
                pass
            self._ci_ranks_dialog = None
        if self.on_preview is not None:
            self.on_preview(None)
        super().reject()

    def reject(self) -> None:
        if not self._force_closing and self._collect().to_config() != self._saved_config:
            answer = QMessageBox.question(self, "Unsaved changes", "Discard your unsaved changes?")
            if answer != _MSG_YES or self._force_closing:
                return
        if self.on_preview is not None:
            self.on_preview(None)
        super().reject()

    def _test(self) -> None:
        api_key = self.key_edit.text().strip()
        if not api_key:
            self._set_account_status("Enter a Jiten API key first.", ok=False)
            return
        if not self._validate_url():
            return
        api_base = self._current_api_base()
        cred = (api_base, api_key)
        self.test_button.setEnabled(False)
        self._set_account_status("Checking…")

        def done(ok: bool, message: str) -> None:
            if self._force_closing:
                return
            try:
                self.test_button.setEnabled(True)
                if (self._current_api_base(), self.key_edit.text().strip()) != cred:
                    return
                self._set_account_status(message, ok=ok)
            except RuntimeError:
                pass

        self.on_test(api_base, api_key, done)

    def _backup(self) -> None:
        if self.on_backup is None or self.backup_button is None or self.backup_label is None:
            return
        api_base = self._current_api_base()
        api_key = self.key_edit.text().strip()
        if not api_key:
            self._set_account_expanded(True)
            self._set_account_status("Enter a Jiten API key first.", ok=False)
            return
        if not self._validate_url():
            return
        path, _ = QFileDialog.getSaveFileName(self, "Download Jiten backup", _default_backup_path(), "JSON (*.json)")
        if not path or self._force_closing:
            return
        cred = (api_base, api_key)
        button = self.backup_button
        button.setEnabled(False)
        self._set_account_status("Downloading…")

        def done(ok: bool, message: str) -> None:
            if self._force_closing:
                return
            try:
                button.setEnabled(True)
                if (self._current_api_base(), self.key_edit.text().strip()) != cred:
                    return
                self._set_account_status(message, ok=ok, tip=path if ok else "")
            except RuntimeError:
                pass

        self.on_backup(api_base, api_key, path, done)

    def _sync(self, full: bool) -> None:
        if not self._validate_url():
            return
        if full:
            answer = QMessageBox.question(
                self,
                "Full resync",
                "Resend all eligible reviews from your configured decks?\n\n"
                "This is safe: Jiten skips reviews it already has. It's useful after a word gains a "
                "dictionary entry, or if something looks out of date.",
            )
            if answer != _MSG_YES or self._force_closing:
                return
        if not self._confirm_save_before_action("syncing"):
            return
        self.on_sync(full)

    def _refresh_coverage_clicked(self) -> None:
        if self.on_refresh_coverage is None or not self._validate_url():
            return
        if not self._confirm_save_before_action("refreshing coverage"):
            return
        self.on_refresh_coverage()

    def _clear_covers_clicked(self) -> None:
        if self.on_clear_covers is None:
            return
        message = self.on_clear_covers()
        if message:
            self.cov_status_label.setText(message)
            self.imp_cache_status.setText(message)

    def _clear_history_clicked(self) -> None:
        if self.on_clear_history is None:
            return
        answer = QMessageBox.question(
            self,
            "Reset coverage history",
            "Clear your saved daily and 7-day progress history for this profile?",
        )
        if answer != _MSG_YES or self._force_closing:
            return
        message = self.on_clear_history()
        if message:
            self.cov_status_label.setText(message)

    def _open_importer_clicked(self) -> None:
        if self.on_open_importer is None or not self._validate_url():
            return
        if not self._confirm_save_before_action("opening Jiten Deck Importer"):
            return
        self.on_open_importer()

    def _add_deck(self) -> None:
        taken = {d.deck_id for d in self.settings.decks}
        available = [
            d for d in self.col.decks.all_names_and_ids(skip_empty_default=True, include_filtered=False)
            if d.id not in taken
        ]
        if not available:
            msg = (
                "No decks with cards in this profile yet."
                if not self.settings.decks
                else "All decks in this profile are already added."
            )
            QMessageBox.information(self, "Add deck", msg)
            return
        dialog = DeckDialog(
            self,
            self.col,
            None,
            taken,
            existing_names=[self._live_deck_name(d) for d in self.settings.decks],
        )
        if dialog.exec() and not self._force_closing and dialog.result_deck:
            self.settings.decks.append(dialog.result_deck)
            self._refresh_decks()
            self.deck_list.setCurrentRow(len(self.settings.decks) - 1)

    def _edit_deck(self) -> None:
        row = self.deck_list.currentRow()
        if row < 0 or row >= len(self.settings.decks):
            return
        current = self.settings.decks[row]
        if not self.col.decks.get(current.deck_id, default=False):
            QMessageBox.information(
                self,
                "Missing deck",
                f"The deck “{current.deck_name}” no longer exists in this profile. "
                "Remove it from the list, or add a replacement deck.",
            )
            return
        taken = {d.deck_id for d in self.settings.decks if d.deck_id != current.deck_id}
        existing_names = [self._live_deck_name(d) for d in self.settings.decks if d.deck_id != current.deck_id]
        dialog = DeckDialog(self, self.col, current, taken, existing_names=existing_names)
        if dialog.exec() and not self._force_closing and dialog.result_deck:
            idx = next((i for i, d in enumerate(self.settings.decks) if d.deck_id == current.deck_id), None)
            if idx is not None:
                self.settings.decks[idx] = dialog.result_deck
            else:
                self.settings.decks.append(dialog.result_deck)
            self._refresh_decks()

    def _remove_deck(self) -> None:
        row = self.deck_list.currentRow()
        if row < 0 or row >= len(self.settings.decks):
            return
        deck = self.settings.decks[row]
        answer = QMessageBox.question(
            self,
            "Remove deck",
            f"Stop syncing “{self._live_deck_name(deck)}”?\n\nCards already on Jiten stay there.",
        )
        if answer == _MSG_YES and not self._force_closing:
            idx = next((i for i, d in enumerate(self.settings.decks) if d.deck_id == deck.deck_id), None)
            if idx is not None:
                del self.settings.decks[idx]
                self._refresh_decks()

    def sync_external_state(self, settings: Settings) -> None:
        """Keeps state fresh when modified outside Settings (pins, collapse, sort, width, prefs).

        Coverage changes land here too, so the sort, update checkbox and rank choices are only replaced when their
        saved value changed. Otherwise unsaved edits would be lost.
        """
        self.settings.coverage.collapsed = settings.coverage.collapsed
        self.settings.coverage.pinned_deck_ids = list(settings.coverage.pinned_deck_ids)
        self.settings.coverage.sort_by = settings.coverage.sort_by
        self.settings.coverage.sort_order = settings.coverage.effective_sort_order
        self.settings.coverage.width = settings.coverage.width
        cov_saved = self._saved_config.get("coverage")
        sort_changed = not isinstance(cov_saved, dict) or (cov_saved.get("sort_by"), cov_saved.get("sort_order")) != (
            settings.coverage.sort_by, settings.coverage.effective_sort_order
        )
        idx = self.cov_sort_combo.findData(settings.coverage.sort_by)
        if sort_changed and idx >= 0 and self.cov_sort_combo.currentIndex() != idx:
            self.cov_sort_combo.blockSignals(True)
            self.cov_sort_combo.setCurrentIndex(idx)
            self.cov_sort_combo.blockSignals(False)

        prefs_dict = settings.importer.download_prefs.to_config()
        self.settings.importer.download_prefs = DownloadPreferences.from_config(prefs_dict)
        remove_new = bool(getattr(settings.importer, "remove_removed_new_cards", True))
        self.settings.importer.remove_removed_new_cards = remove_new
        nt_maps = {
            str(k): dict(v) for k, v in (getattr(settings.importer, "custom_note_type_maps", None) or {}).items()
        }
        self.settings.importer.custom_note_type_maps = nt_maps
        imp_saved = self._saved_config.get("importer")
        remove_changed = not isinstance(imp_saved, dict) or imp_saved.get("remove_removed_new_cards") != remove_new
        if remove_changed and self.imp_remove_unstudied_check.isChecked() != remove_new:
            self.imp_remove_unstudied_check.blockSignals(True)
            self.imp_remove_unstudied_check.setChecked(remove_new)
            self.imp_remove_unstudied_check.blockSignals(False)

        if isinstance(cov_saved, dict):
            cov_saved["collapsed"] = settings.coverage.collapsed
            cov_saved["pinned_deck_ids"] = list(settings.coverage.pinned_deck_ids)
            cov_saved["sort_by"] = settings.coverage.sort_by
            cov_saved["sort_order"] = settings.coverage.effective_sort_order
            cov_saved["width"] = settings.coverage.width
        if isinstance(imp_saved, dict):
            imp_saved["download_prefs"] = prefs_dict
            imp_saved["remove_removed_new_cards"] = remove_new
            # to_config leaves the maps out when there are none, so this has to as well.
            maps = self.settings.importer.to_config().get("custom_note_type_maps")
            if maps:
                imp_saved["custom_note_type_maps"] = maps
            else:
                imp_saved.pop("custom_note_type_maps", None)

        ci_ext = settings.card_info
        self.settings.card_info.show_overall_rank = ci_ext.show_overall_rank
        self.settings.card_info.hidden_frequency_list_ids = list(ci_ext.hidden_frequency_list_ids)
        self.settings.card_info.hidden_rank_media_types = list(ci_ext.hidden_rank_media_types)
        self.settings.card_info.rank_order = list(ci_ext.rank_order)
        ranks = {
            "show_overall_rank": ci_ext.show_overall_rank,
            "hidden_frequency_list_ids": normalize_hidden_list_ids(ci_ext.hidden_frequency_list_ids),
            "hidden_rank_media_types": normalize_sentence_media_types(ci_ext.hidden_rank_media_types),
            "rank_order": normalize_rank_order(ci_ext.rank_order),
        }
        ci_saved = self._saved_config.get("card_info")
        if not isinstance(ci_saved, dict) or any(ci_saved.get(key) != value for key, value in ranks.items()):
            self._ci_show_overall = ranks["show_overall_rank"]
            self._ci_hidden_list_ids = set(ranks["hidden_frequency_list_ids"])
            self._ci_hidden_media_types = set(ranks["hidden_rank_media_types"])
            self._ci_rank_order = list(ranks["rank_order"])
        if isinstance(ci_saved, dict):
            ci_saved.update(ranks)

    def reload_decks(self, decks: list[DeckSync]) -> None:
        """Updates the deck list when Deck Importer or auto-pruning changes decks while Settings is open."""
        self.settings.decks = _merge_outside_decks(self.settings.decks, self._saved_config.get("decks") or [], decks)
        self._refresh_decks()
        self._saved_config["decks"] = [d.to_config() for d in decks]

    def refresh_status(self) -> None:
        meta = self.get_status() or {}
        notes = _status_notes(meta)
        if not meta.get("finished_at"):
            self.status_label.setText("\n".join(["Not synced yet."] + notes))
            self.unmatched_box.hide()
        else:
            lines = []
            when = _local_time(meta.get("finished_at", ""))
            who = f" as {meta['username']}" if meta.get("username") else ""
            if meta.get("ok"):
                kind = "Full resync" if meta.get("full") else ("Automatic sync" if meta.get("automatic") else "Sync")
                lines.append(f"{kind} finished {when}{who}.")
                sent = meta.get("cards_sent", 0)
                if sent == 0:
                    lines.append("Up to date (0 cards sent).")
                else:
                    reviews = meta.get("review_logs", 0)
                    lines.append(
                        f"Sent {_n(sent, 'card')}: {meta.get('imported', 0)} new, "
                        f"{meta.get('updated', 0)} updated, {_n(reviews, 'review')} added."
                    )
            elif meta.get("error_kind") in ("confirm", "cancelled", "stopped"):
                lines.append(meta.get("error", ""))
            else:
                lines.append(f"Last sync failed {when}{who}: {meta.get('error', '')}")
                if meta.get("cards_sent"):
                    lines.append(f"{_n(meta['cards_sent'], 'card')} sent before it stopped. The rest will go next sync.")
            not_sent = {
                k: v
                for k, v in (meta.get("not_sent") or {}).items()
                if not (k == "shares a Jiten word" and meta.get("shared_cards"))
            }
            if not_sent:
                parts = []
                for reason, count in sorted(not_sent.items()):
                    forms = SKIP_LABELS.get(reason)
                    parts.append(_n(count, forms[0], forms[1]) if forms else f"{count} {reason}")
                lines.append("Not sent: " + ", ".join(parts) + ".")
            if meta.get("missing_decks"):
                label = "Missing deck" if len(meta["missing_decks"]) == 1 else "Missing decks"
                lines.append(f"{label}: " + ", ".join(meta["missing_decks"]) + ".")
            if meta.get("unmapped_note_types"):
                lines.append(
                    "Note types not synced (click Edit… under Decks to sync to include): "
                    + ", ".join(meta["unmapped_note_types"])
                    + "."
                )
            for problem in meta.get("config_problems") or []:
                lines.insert(0, "⚠ " + problem)
            if meta.get("shared_cards"):
                lines.append(f"{_n(meta['shared_cards'], 'duplicate card')} skipped.")
            self.status_label.setText("\n".join(lines + notes))
            unmatched = meta.get("unmatched_words") or []
            unmatched_total = max(int(meta.get("unmatched_total") or 0), len(unmatched))
            if unmatched:
                count_text = (
                    f"showing {len(unmatched)} of {unmatched_total}"
                    if unmatched_total > len(unmatched)
                    else str(unmatched_total)
                )
                self.unmatched_box.setPlainText(
                    f"Not found in Jiten's dictionary ({count_text}):\n" + "、".join(unmatched)
                )
                self.unmatched_box.show()
            else:
                self.unmatched_box.hide()

        if self.get_coverage_status is not None:
            self.cov_status_label.setText(self.get_coverage_status())
        self._refresh_dt_status()
