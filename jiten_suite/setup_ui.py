"""First-time setup for new users and those upgrading from Jiten Sync."""

from __future__ import annotations

from typing import Callable

from aqt.qt import (
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    Qt,
    QVBoxLayout,
    QWidget,
)

from .client import address_problem
from .qt_helpers import form_layout, qt_enum as _enum, set_form_row_visible as _set_form_row_visible, status_color as _status_color, wrap_label
from .settings import DEFAULT_API_BASE, Settings

_PLAIN_TEXT = _enum(Qt, "TextFormat", "PlainText")
_RICH_TEXT = _enum(Qt, "TextFormat", "RichText")
_DELETE_ON_CLOSE = _enum(Qt, "WidgetAttribute", "WA_DeleteOnClose")
_NO_FRAME = _enum(QFrame, "Shape", "NoFrame")
_ECHO_PASSWORD = _enum(QLineEdit, "EchoMode", "Password")
_ECHO_NORMAL = _enum(QLineEdit, "EchoMode", "Normal")
_CLICK_FOCUS = _enum(Qt, "FocusPolicy", "ClickFocus")

MODULE_DESCRIPTIONS: tuple[tuple[str, str, str], ...] = (
    (
        "sync",
        "Jiten Sync",
        "Sync your Anki reviews to Jiten, with optional automatic backups.",
    ),
    (
        "coverage",
        "Jiten Coverage",
        "See your vocabulary coverage across Japanese media, known words, and recent progress on the deck screen.",
    ),
    (
        "importer",
        "Jiten Deck Importer",
        "Browse Japanese media and your Jiten lists to import vocabulary decks directly into Anki.",
    ),
    (
        "card_info",
        "Jiten Card Info",
        "Show frequency ranks, example sentences from Japanese media, audio, and a Jiten link on the back of Japanese cards.",
    ),
    (
        "deck_tools",
        "Jiten Deck Tools",
        "Suspend cards you already know on Jiten and reorder new cards by frequency or unknown words.",
    ),
)


def _wrap(text: str) -> QLabel:
    label = wrap_label(text)
    label.setTextFormat(_PLAIN_TEXT)
    return label


class WelcomeDialog(QDialog):
    """Lets new and upgraded users choose which Jiten Suite modules to enable (and optionally connect an account)."""

    def __init__(
        self,
        parent: QWidget | None,
        settings: Settings,
        on_complete: Callable[[bool, bool, bool, bool, bool, bool], None],
        *,
        on_test: Callable[[str, str, Callable[[bool, str], None]], None] | None = None,
    ):
        super().__init__(parent)
        self.settings = settings
        self.on_complete = on_complete
        self._on_test = on_test
        self._upgraded = settings.is_upgraded_sync_profile
        self._has_key = bool(settings.api_key.strip())
        self._use_connect_step = (not self._has_key) and (on_test is not None)
        self._completed = False
        self._force_closing = False
        self._testing = False
        self._test_gen = 0
        self._connected = False

        self.result_api_key: str = ""
        self.result_api_base: str = ""

        self.setWindowTitle("Jiten Sync is now Jiten Suite" if self._upgraded else "Welcome to Jiten Suite")
        self.setMinimumWidth(460)
        self.setMaximumWidth(560)
        self.setAttribute(_DELETE_ON_CLOSE, True)
        self._build()
        self._target_width = max(500, min(560, self.fontMetrics().averageCharWidth() * 62))
        self._fit_height(self._content)
        self._pages.setFocusPolicy(_CLICK_FOCUS)
        self._pages.setFocus()

    def _fit_height(self, content: QWidget, *, extra: int = 0) -> None:
        width = max(self._target_width, min(560, self.width() or self._target_width))
        outer = self.layout()
        margins = outer.contentsMargins()
        layout = content.layout()
        if layout is not None:
            layout.activate()
            content_h = layout.heightForWidth(width - margins.left() - margins.right())
            if content_h <= 0:
                content_h = layout.sizeHint().height()
        else:
            content_h = content.sizeHint().height()
        # Account for native layout margins and spacing (larger on macOS) plus 12 px padding.
        chrome = margins.top() + margins.bottom() + max(0, outer.spacing()) + self._footer_stack.sizeHint().height() + 12
        height = content_h + chrome + extra
        screen = QApplication.primaryScreen()
        if screen is not None:
            height = min(height, screen.availableGeometry().height() - 64)
        self.setMinimumHeight(min(260, max(200, height)))
        self.resize(width, height)

    def _build(self) -> None:
        outer = QVBoxLayout(self)

        self._pages = QStackedWidget()
        self._pages.addWidget(self._build_modules_page())
        if self._use_connect_step:
            self._pages.addWidget(self._build_connect_page())
        outer.addWidget(self._pages, 1)

        self._footer_stack = QStackedWidget()
        self._footer_stack.addWidget(self._build_modules_footer())
        if self._use_connect_step:
            self._footer_stack.addWidget(self._build_connect_footer())
        outer.addWidget(self._footer_stack)

    def _build_modules_page(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setFrameShape(_NO_FRAME)
        scroll.setWidgetResizable(True)
        self._content = QWidget()
        # Let Qt use the height of the wrapped text at the actual viewport width.
        self._content.setMinimumHeight(1)
        scroll.setWidget(self._content)

        root = QVBoxLayout(self._content)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        heading = _wrap("Jiten Sync is now Jiten Suite" if self._upgraded else "Welcome to Jiten Suite")
        heading_font = heading.font()
        heading_font.setBold(True)
        heading_font.setPointSize(max(12, heading_font.pointSize() + 2))
        heading.setFont(heading_font)
        root.addWidget(heading)

        if self._upgraded:
            intro = _wrap(
                "Your Jiten Sync settings and history are unchanged. "
                "Choose which features to turn on below. "
                "You can change this anytime in Tools → Jiten → Settings."
            )
        else:
            intro = wrap_label(
                'Choose which <a href="https://jiten.moe">Jiten</a> features to turn on for this profile. '
                "You can change this anytime in Tools → Jiten → Settings."
            )
            intro.setTextFormat(_RICH_TEXT)
            intro.setOpenExternalLinks(True)
        root.addWidget(intro)

        self._checks: dict[str, QCheckBox] = {}
        defaults = {
            "sync": self.settings.sync_enabled,
            "coverage": self.settings.coverage.enabled,
            "importer": self.settings.importer.enabled,
            "card_info": self.settings.card_info.enabled,
            "deck_tools": self.settings.deck_tools.enabled,
        }
        for key, title, desc in MODULE_DESCRIPTIONS:
            box = QGroupBox()
            box_layout = QVBoxLayout(box)
            box_layout.setSpacing(4)
            check = QCheckBox(title)
            font = check.font()
            font.setBold(True)
            check.setFont(font)
            check.setChecked(defaults[key])
            box_layout.addWidget(check)

            desc_label = _wrap(desc)
            box_layout.addWidget(desc_label)

            self._checks[key] = check
            root.addWidget(box)

        self.sync_check = self._checks["sync"]
        self.coverage_check = self._checks["coverage"]
        self.importer_check = self._checks["importer"]
        self.card_info_check = self._checks["card_info"]
        self.deck_tools_check = self._checks["deck_tools"]
        root.addStretch(1)
        return scroll

    def _build_modules_footer(self) -> QWidget:
        footer = QWidget()
        actions = QHBoxLayout(footer)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.addStretch(1)
        if self._has_key:
            self.secondary_button = QPushButton("Open Settings…")
            self.secondary_button.setAutoDefault(False)
            self.secondary_button.setDefault(False)
            self.secondary_button.clicked.connect(lambda: self._finish(open_settings=True))
            self.primary_button = QPushButton("Done")
            self.primary_button.setAutoDefault(False)
            self.primary_button.setDefault(False)
            self.primary_button.clicked.connect(lambda: self._finish(open_settings=False))
        else:
            self.secondary_button = QPushButton("Continue without an account")
            self.secondary_button.setAutoDefault(False)
            self.secondary_button.setDefault(False)
            self.secondary_button.clicked.connect(self._continue_without_account)
            self.primary_button = QPushButton("Connect Jiten account…")
            self.primary_button.setAutoDefault(False)
            self.primary_button.setDefault(False)
            if self._use_connect_step:
                self.primary_button.clicked.connect(self._show_connect_step)
            else:
                self.primary_button.clicked.connect(lambda: self._finish(open_settings=True))
        actions.addWidget(self.secondary_button)
        actions.addWidget(self.primary_button)
        return footer

    def _build_connect_page(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setFrameShape(_NO_FRAME)
        scroll.setWidgetResizable(True)
        content = QWidget()
        content.setMinimumHeight(1)
        self._connect_content = content
        scroll.setWidget(content)

        root = QVBoxLayout(content)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        heading = _wrap("Connect your Jiten account")
        heading_font = heading.font()
        heading_font.setBold(True)
        heading_font.setPointSize(max(12, heading_font.pointSize() + 2))
        heading.setFont(heading_font)
        root.addWidget(heading)

        steps_box = QGroupBox("How to get your API key")
        steps_layout = QVBoxLayout(steps_box)
        steps_layout.setSpacing(6)
        steps_label = wrap_label(
            '1. Open <a href="https://jiten.moe/settings">jiten.moe → Settings</a> and sign in (or create a free account).<br>'
            "2. Scroll to <b>Advanced → API Key</b> and copy your key.<br>"
            "3. Paste it below and click <b>Connect</b>."
        )
        steps_label.setTextFormat(_RICH_TEXT)
        steps_label.setOpenExternalLinks(True)
        steps_layout.addWidget(steps_label)
        root.addWidget(steps_box)

        self._connect_form = form_layout()
        self._connect_form.setContentsMargins(0, 0, 0, 0)
        self._connect_form.setSpacing(8)

        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(_ECHO_PASSWORD)
        self.key_edit.setPlaceholderText("ak_…")
        self.key_edit.textChanged.connect(self._on_connect_input_changed)
        self.key_edit.returnPressed.connect(self._on_connect_clicked)
        self.show_key_check = QCheckBox("Show")
        self.show_key_check.toggled.connect(
            lambda on: self.key_edit.setEchoMode(_ECHO_NORMAL if on else _ECHO_PASSWORD)
        )
        key_row = QHBoxLayout()
        key_row.addWidget(self.key_edit)
        key_row.addWidget(self.show_key_check)
        self._connect_form.addRow("API key", key_row)

        self.custom_url_check = QCheckBox("Custom server")
        self.custom_url_check.toggled.connect(self._on_custom_url_toggled)
        self._connect_form.addRow("", self.custom_url_check)

        self._url_label = QLabel("URL")
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText(f"Leave blank for {DEFAULT_API_BASE}")
        self.url_edit.textChanged.connect(self._on_connect_input_changed)
        self._connect_form.addRow(self._url_label, self.url_edit)
        _set_form_row_visible(self._connect_form, self._url_label, self.url_edit, False)
        root.addLayout(self._connect_form)

        self.connect_status_label = _wrap("")
        self.connect_status_label.hide()
        root.addWidget(self.connect_status_label)

        self.connect_hint_label = _wrap("")
        self.connect_hint_label.hide()
        root.addWidget(self.connect_hint_label)

        root.addStretch(1)
        return scroll

    def _build_connect_footer(self) -> QWidget:
        footer = QWidget()
        actions = QHBoxLayout(footer)
        actions.setContentsMargins(0, 0, 0, 0)

        self.back_button = QPushButton("Back")
        self.back_button.setAutoDefault(False)
        self.back_button.clicked.connect(self._show_modules_step)
        actions.addWidget(self.back_button)
        actions.addStretch(1)

        self.connect_settings_button = QPushButton("Open Settings…")
        self.connect_settings_button.setAutoDefault(False)
        self.connect_settings_button.clicked.connect(lambda: self._finish(open_settings=True))
        self.connect_settings_button.hide()
        actions.addWidget(self.connect_settings_button)

        self.connect_button = QPushButton("Connect")
        self.connect_button.setAutoDefault(False)
        self.connect_button.setDefault(False)
        self.connect_button.clicked.connect(self._on_connect_clicked)
        actions.addWidget(self.connect_button)

        self.done_button = QPushButton("Done")
        self.done_button.setAutoDefault(False)
        self.done_button.setDefault(False)
        self.done_button.clicked.connect(lambda: self._finish(open_settings=False))
        self.done_button.hide()
        actions.addWidget(self.done_button)
        return footer

    def _show_connect_step(self) -> None:
        self._pages.setCurrentIndex(1)
        self._footer_stack.setCurrentIndex(1)
        self._update_connect_hint()
        self._fit_height(self._connect_content, extra=28)
        if self._connected:
            self._pages.setFocus()
        else:
            self.key_edit.setFocus()

    def _show_modules_step(self) -> None:
        self._test_gen += 1
        self._set_testing(False)
        self._pages.setCurrentIndex(0)
        self._footer_stack.setCurrentIndex(0)
        self._fit_height(self._content)
        self._pages.setFocus()

    def _current_api_base(self) -> str:
        if not self.custom_url_check.isChecked():
            return ""
        return self.url_edit.text().strip()

    def _on_custom_url_toggled(self, visible: bool) -> None:
        _set_form_row_visible(self._connect_form, self._url_label, self.url_edit, visible)
        self._on_connect_input_changed()
        if self._pages.currentIndex() == 1:
            self._fit_height(self._connect_content, extra=28)

    def _on_connect_input_changed(self, _text: str = "") -> None:
        if self._connected:
            self._connected = False
            self.result_api_key = ""
            self.result_api_base = ""
            self.connect_button.show()
            self.connect_settings_button.hide()
            self.done_button.hide()
            self.connect_hint_label.hide()
        self._set_connect_status("")

    def _set_connect_status(self, text: str, ok: bool | None = None) -> None:
        self.connect_status_label.setText(text)
        if ok is True:
            self.connect_status_label.setStyleSheet(f"color: {_status_color(self, 'ok')};")
        elif ok is False:
            self.connect_status_label.setStyleSheet(f"color: {_status_color(self, 'error')};")
        else:
            self.connect_status_label.setStyleSheet("")
        self.connect_status_label.setVisible(bool(text))

    def _update_connect_hint(self) -> None:
        if not self._connected:
            self.connect_hint_label.hide()
            return
        if self.sync_check.isChecked():
            self.connect_hint_label.setText(
                "Click Open Settings to choose which Anki decks to sync "
                "(or do it anytime later in Tools → Jiten → Settings)."
            )
            self.connect_hint_label.show()
        else:
            self.connect_hint_label.hide()

    def _set_testing(self, testing: bool) -> None:
        self._testing = testing
        self.key_edit.setEnabled(not testing)
        self.show_key_check.setEnabled(not testing)
        self.custom_url_check.setEnabled(not testing)
        self.url_edit.setEnabled(not testing)
        self.connect_button.setEnabled(not testing)
        self.connect_button.setText("Connecting…" if testing else "Connect")

    def _on_connect_clicked(self) -> None:
        if self._testing or self._on_test is None:
            return
        api_key = self.key_edit.text().strip()
        if not api_key:
            self._set_connect_status("Paste your Jiten API key above first.", ok=False)
            self.key_edit.setFocus()
            return
        api_base = self._current_api_base()
        problem = address_problem(Settings(api_base=api_base).base_url)
        if problem:
            self._set_connect_status(problem, ok=False)
            if self.custom_url_check.isChecked():
                self.url_edit.setFocus()
            return

        self._test_gen += 1
        req_gen = self._test_gen
        self._set_testing(True)
        self._set_connect_status("Checking your key…")

        def done(ok: bool, message: str) -> None:
            if self._force_closing or self._completed or req_gen != self._test_gen:
                return
            try:
                self._set_testing(False)
                if not ok:
                    self._set_connect_status(message or "Couldn't connect to Jiten.", ok=False)
                    self._fit_height(self._connect_content, extra=16)
                    return
                self._connected = True
                self.result_api_key = api_key
                self.result_api_base = api_base
                self._set_connect_status(message or "Connected.", ok=True)
                self._update_connect_hint()
                self.connect_button.hide()
                self.connect_settings_button.show()
                self.done_button.show()
                self._fit_height(self._connect_content, extra=16)
                self._pages.setFocus()
            except RuntimeError:
                pass

        self._on_test(api_base, api_key, done)

    def _continue_without_account(self) -> None:
        self._connected = False
        self.result_api_key = ""
        self.result_api_base = ""
        self._finish(open_settings=False)

    def _finish(self, *, open_settings: bool) -> None:
        if self._completed:
            return
        self._completed = True
        self._test_gen += 1
        sync_on = self.sync_check.isChecked()
        cov_on = self.coverage_check.isChecked()
        imp_on = self.importer_check.isChecked()
        ci_on = self.card_info_check.isChecked()
        dt_on = self.deck_tools_check.isChecked()
        self.accept()
        self.on_complete(sync_on, cov_on, imp_on, ci_on, dt_on, open_settings)

    def reject(self) -> None:
        should_complete = not self._force_closing and not self._completed
        if should_complete:
            if self._pages.currentIndex() == 0:
                self._connected = False
                self.result_api_key = ""
                self.result_api_base = ""
            self._completed = True
            self._test_gen += 1
            sync_on = self.sync_check.isChecked()
            cov_on = self.coverage_check.isChecked()
            imp_on = self.importer_check.isChecked()
            ci_on = self.card_info_check.isChecked()
            dt_on = self.deck_tools_check.isChecked()
        super().reject()
        if should_complete:
            self.on_complete(sync_on, cov_on, imp_on, ci_on, dt_on, False)

    def force_close(self) -> None:
        """Closes without marking setup done, used when Anki switches or closes the profile."""
        self._force_closing = True
        self._test_gen += 1
        super().reject()
