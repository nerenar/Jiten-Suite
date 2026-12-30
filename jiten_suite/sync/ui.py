"""Per-deck field mapping dialog and the preview shown before a first sync."""

from __future__ import annotations

import html
import os
from datetime import datetime
from typing import Any, Callable

from aqt.qt import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStandardPaths,
    Qt,
    QVBoxLayout,
    QWidget,
)

from . import collect
from .furigana import furigana_to_reading, word_from_field
from .preview import Preview
from ..qt_helpers import fit_combo, form_layout, qt_enum as _enum, set_form_row_visible as _set_form_row_visible, status_color as _status_color, wrap_label as _wrap
from ..settings import DeckSync, NoteTypeMapping

_PLAIN_TEXT = _enum(Qt, "TextFormat", "PlainText")
_DELETE_ON_CLOSE = _enum(Qt, "WidgetAttribute", "WA_DeleteOnClose")
_NO_FRAME = _enum(QFrame, "Shape", "NoFrame")
_BTN_OK = _enum(QDialogButtonBox, "StandardButton", "Ok")
_BTN_CANCEL = _enum(QDialogButtonBox, "StandardButton", "Cancel")
_ROLE_ACCEPT = _enum(QDialogButtonBox, "ButtonRole", "AcceptRole")
_MSG_YES = _enum(QMessageBox, "StandardButton", "Yes")
_DOWNLOAD_DIR = _enum(QStandardPaths, "StandardLocation", "DownloadLocation")

CHOOSE_FIELD = "(choose field…)"
NO_READING = "(none)"
EXAMPLES_SHOWN = 8
RESTORE_URL = "https://jiten.moe/settings/vocabulary?option=complete-vocabulary"
_RESTORE_STEPS = (
    f'open <a href="{RESTORE_URL}">Jiten</a> → '
    'Import → Complete Backup → check "Overwrite existing cards" → select your file.'
)

SKIP_LABELS = {
    "new": ("new", "new"),
    "suspended": ("suspended", "suspended"),
    "empty word": ("with empty word", "with empty word"),
    "word field missing": ("with missing word field", "with missing word field"),
    "note type not mapped": ("with unmapped note type", "with unmapped note type"),
    "duplicate word": ("duplicate card", "duplicate cards"),
    "shares a Jiten word": ("duplicate card", "duplicate cards"),
    "changed during sync": ("card changed during sync", "cards changed during sync"),
}


def _n(count: int, singular: str, plural: str | None = None) -> str:
    if plural is None:
        plural = singular + "s"
    return f"{count} {singular if count == 1 else plural}"


def _default_backup_path() -> str:
    folder = QStandardPaths.writableLocation(_DOWNLOAD_DIR)
    if not folder or not os.path.isdir(folder):
        folder = os.path.expanduser("~")
    return os.path.join(folder, f"jiten-backup-{datetime.now():%Y-%m-%d}.json")


def _guess_template(fronts: dict[int, list[str]], word_field: str) -> int:
    """The card whose front shows the word field, which is the card you recognise the word with.
    Falls back to the first card."""
    for ord_ in sorted(fronts):
        if word_field in fronts[ord_]:
            return ord_
    return min(fronts) if fronts else 0


def _known_fields(note_type_name: str, fields: list[str]) -> NoteTypeMapping | None:
    """The fields of Jiten's own note type, or None for any other note type."""
    from ..importer.field_map import is_default_jiten_notetype

    word, reading = "Expression", "ExpressionReading"
    if not is_default_jiten_notetype(note_type_name) or word not in fields or reading not in fields:
        return None
    return NoteTypeMapping(mid=0, name=note_type_name, word_field=word, reading_field=reading,
                           template_ord=0, template_name="")


def _first_value(samples: list[list[str]], index: int, clean: Callable[[str], str]) -> str:
    for values in samples:
        if index < len(values):
            value = clean(values[index])
            if value:
                return value
    return ""


def _option_label(field_name: str, sample: str) -> str:
    return f"{field_name} ({_trim(sample, 20)})" if sample else field_name


def _trim(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


class DeckDialog(QDialog):
    """Pick a deck and, for each note type in it, the word field, reading field and card template."""

    def __init__(
        self,
        parent: QWidget | None,
        col: Any,
        existing: DeckSync | None,
        taken_deck_ids: set[int],
        existing_names: list[str] | None = None,
        only_deck_id: int | None = None,
        only_note_types: set[int] | None = None,
    ):
        """`only_deck_id` and `only_note_types` are for a deck that's being linked, so it can't be swapped for another."""
        super().__init__(parent)
        self.col = col
        self._only_deck_id = only_deck_id
        self._only_note_types = only_note_types
        self.existing = existing
        self._existing_names = existing_names or []
        self.result_deck: DeckSync | None = None
        self.setWindowTitle("Deck to sync")
        self.setMinimumWidth(460)
        self.resize(520, 360)
        self._rows: list[dict] = []

        root = QVBoxLayout(self)
        form = form_layout()
        self.deck_combo = fit_combo(QComboBox())
        for d in col.decks.all_names_and_ids(skip_empty_default=True, include_filtered=False):
            if d.id in taken_deck_ids or (only_deck_id is not None and d.id != only_deck_id):
                continue
            self.deck_combo.addItem(d.name, d.id)
        self.deck_combo.setEnabled(only_deck_id is None)
        if existing is not None:
            index = self.deck_combo.findData(existing.deck_id)
            if index >= 0:
                self.deck_combo.setCurrentIndex(index)
        self.deck_combo.currentIndexChanged.connect(lambda _i: self._populate())
        form.addRow("Deck", self.deck_combo)
        root.addLayout(form)

        self.overlap_label = _wrap("")
        self.overlap_label.setTextFormat(_PLAIN_TEXT)
        self.overlap_label.setStyleSheet(f"color: {_status_color(self, 'warn')};")
        self.overlap_label.hide()
        root.addWidget(self.overlap_label)

        self.stale_label = _wrap("")
        self.stale_label.setTextFormat(_PLAIN_TEXT)
        self.stale_label.setStyleSheet(f"color: {_status_color(self, 'error')};")
        self.stale_label.hide()
        root.addWidget(self.stale_label)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(_NO_FRAME)
        self._cards_host = QWidget()
        self._cards_layout = QVBoxLayout(self._cards_host)
        self._cards_layout.setContentsMargins(0, 0, 0, 0)
        self._scroll.setWidget(self._cards_host)
        root.addWidget(self._scroll, 1)

        buttons = QDialogButtonBox(_BTN_OK | _BTN_CANCEL)
        self._ok_button = buttons.button(_BTN_OK)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self._populate()

    def _update_overlap(self, deck_name: str) -> None:
        parent_hit = next((p for p in self._existing_names if deck_name.startswith(p + "::")), None)
        child_hits = [c for c in self._existing_names if c.startswith(deck_name + "::")]
        if parent_hit:
            self.overlap_label.setText(
                f"“{parent_hit}” is already in Jiten Sync, but has no fields for these cards."
                if self._only_deck_id is not None
                else f"Already included under parent deck “{parent_hit}”."
            )
            self.overlap_label.show()
        elif child_hits:
            if len(child_hits) == 1:
                self.overlap_label.setText(f"Also covers already added subdeck “{child_hits[0]}”.")
            else:
                listed = ", ".join(f"“{c}”" for c in child_hits[:2])
                extra = f" and {len(child_hits) - 2} more" if len(child_hits) > 2 else ""
                self.overlap_label.setText(f"Also covers already added subdecks: {listed}{extra}.")
            self.overlap_label.show()
        else:
            self.overlap_label.hide()

    def _build_note_type_box(
        self, deck_id: int, mid: int, name: str, count: int, model: dict, fields: list[str],
        prior: NoteTypeMapping | None, new_deck: bool,
    ) -> tuple[QGroupBox, dict, list[str]]:
        samples = collect.sample_notes(self.col, deck_id, mid)
        stale: list[str] = []
        if prior:
            for label, fname in (("word", prior.word_field), ("reading", prior.reading_field)):
                if fname and fname not in fields and not (label == "reading" and prior.parse_words):
                    stale.append(f"{name}: saved {label} field \"{fname}\" is missing. Pick a replacement.")
            if not any(t["ord"] == prior.template_ord for t in model["tmpls"]):
                if len(model["tmpls"]) > 1:
                    stale.append(f"{name}: saved card type \"{prior.template_name}\" was removed. Check the Card dropdown.")
                else:
                    fallback = model["tmpls"][0]["name"]
                    stale.append(f"{name}: saved card type \"{prior.template_name}\" was removed. Will use \"{fallback}\".")

        known = prior or _known_fields(name, fields)
        box = QGroupBox()
        box_layout = QVBoxLayout(box)
        header = QHBoxLayout()
        check = QCheckBox(name.replace("&", "&&"))
        check.setChecked(prior is not None or (new_deck and known is not None))
        font = check.font()
        font.setBold(True)
        check.setFont(font)
        header.addWidget(check)
        header.addStretch(1)
        header.addWidget(QLabel(_n(count, "card")))
        box_layout.addLayout(header)

        fields_form = form_layout()

        # Never guess fields: the user picks them, so a wrong field can't slip through. Only Jiten's own are known.
        word_label = QLabel("Word")
        word_combo = fit_combo(QComboBox())
        word_combo.addItem(CHOOSE_FIELD, "")
        for index, field_name in enumerate(fields):
            word_combo.addItem(_option_label(field_name, _first_value(samples, index, word_from_field)), field_name)
        word_value = known.word_field if known and known.word_field in fields else ""
        word_combo.setCurrentIndex(max(0, word_combo.findData(word_value)))
        fields_form.addRow(word_label, word_combo)

        reading_label = QLabel("Reading")
        reading_combo = fit_combo(QComboBox())
        reading_combo.setToolTip(
            "Optional. Helps tell apart words that share the same kanji.\n"
            "If furigana is in your Word field (e.g. 食[た]べる),\n"
            "you can pick that same field here."
        )
        reading_combo.addItem(NO_READING, "")
        for index, field_name in enumerate(fields):
            reading_combo.addItem(_option_label(field_name, _first_value(samples, index, furigana_to_reading)),
                                  field_name)
        reading_value = known.reading_field if known and known.reading_field in fields else ""
        reading_combo.setCurrentIndex(max(0, reading_combo.findData(reading_value)))
        fields_form.addRow(reading_label, reading_combo)

        parse_check = QCheckBox("Parse conjugated words")
        parse_check.setToolTip(
            "Only turn this on if this note type's Word field\n"
            "holds conjugated forms like 食べた.\n"
            "Jiten ignores Reading when this is on."
        )
        parse_check.setChecked(bool(prior.parse_words) if prior else False)
        fields_form.addRow("", parse_check)

        template_combo = fit_combo(QComboBox(box))
        template_combo.setToolTip(
            "Only one card per note is synced to Jiten\n"
            "(usually the recognition card)."
        )
        fronts = {}
        for t in model["tmpls"]:
            fronts[t["ord"]] = collect.front_fields(t.get("qfmt", ""))
            front = _trim(", ".join(fronts[t["ord"]]), 30)
            template_combo.addItem(f"{t['name']} (front: {front})" if front else t["name"], t["ord"])
        if prior:
            template_combo.setCurrentIndex(max(0, template_combo.findData(prior.template_ord)))
        else:
            template_combo.setCurrentIndex(max(0, template_combo.findData(_guess_template(fronts, word_value))))
        card_label = QLabel("Card")
        if len(model["tmpls"]) > 1:
            fields_form.addRow(card_label, template_combo)
        else:
            template_combo.hide()

        example_label = QLabel("Example")
        example = _wrap("")
        example.setTextFormat(_PLAIN_TEXT)
        fields_form.addRow(example_label, example)
        # Lock the left column width so hiding Reading never shifts the controls sideways.
        min_label_w = max(lbl.sizeHint().width() for lbl in (word_label, reading_label, card_label, example_label))
        word_label.setMinimumWidth(min_label_w)

        box_layout.addLayout(fields_form)
        entry = {"mid": mid, "name": name, "check": check, "word": word_combo,
                 "reading_label": reading_label, "reading": reading_combo, "parse": parse_check,
                 "form": fields_form, "template": template_combo, "example": example,
                 "fields": fields, "samples": samples, "fronts": fronts, "template_touched": prior is not None}
        word_combo.currentIndexChanged.connect(lambda _i, e=entry: self._word_changed(e))
        word_combo.activated.connect(lambda _i, e=entry: self._word_picked(e))
        reading_combo.currentIndexChanged.connect(lambda _i, e=entry: self._update_example(e))
        parse_check.toggled.connect(lambda _on, e=entry: self._parse_toggled(e))
        template_combo.activated.connect(lambda _i, e=entry: e.update(template_touched=True))
        self._parse_toggled(entry)
        return box, entry, stale

    def _populate(self) -> None:
        while self._cards_layout.count():
            item = self._cards_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._rows = []
        deck_id = self.deck_combo.currentData()
        if deck_id is None:
            self.overlap_label.hide()
            self.stale_label.hide()
            if self._ok_button is not None:
                self._ok_button.setEnabled(False)
            return
        self._update_overlap(self.deck_combo.currentText())
        previous = self.existing.note_types if self.existing and self.existing.deck_id == deck_id else {}
        stale: list[str] = []
        seen_mids: set[int] = set()
        for mid, name, count in collect.note_types_in_deck(self.col, deck_id):
            seen_mids.add(mid)
            if self._only_note_types is not None and mid not in self._only_note_types:
                continue
            model = self.col.models.get(mid)
            fields = self.col.models.field_names(model) if model else []
            if not fields or not (model and model.get("tmpls")):
                continue
            box, entry, row_stale = self._build_note_type_box(
                deck_id, mid, name, count, model, fields, previous.get(mid), not previous,
            )
            stale.extend(row_stale)
            self._cards_layout.addWidget(box)
            self._rows.append(entry)

        for mid, prior in previous.items():
            if mid not in seen_mids and not self.col.models.get(mid):
                stale.append(f"Note type \"{prior.name}\" no longer exists. Click OK to remove it from this deck.")
        if not self._rows:
            self._cards_layout.addWidget(_wrap("This deck has no cards yet."))
        if self._ok_button is not None:
            self._ok_button.setEnabled(bool(self._rows))
        self._cards_layout.addStretch(1)
        if stale:
            self.stale_label.setText("\n".join(stale))
            self.stale_label.show()
        else:
            self.stale_label.hide()

    def _word_picked(self, entry: dict) -> None:
        if entry["word"].currentData():
            entry["check"].setChecked(True)

    def _word_changed(self, entry: dict) -> None:
        # Follow the word field with the card choice until the user picks a card themselves.
        word_name = entry["word"].currentData()
        if word_name and not entry["template_touched"]:
            guess = _guess_template(entry["fronts"], word_name)
            entry["template"].setCurrentIndex(max(0, entry["template"].findData(guess)))
        self._update_example(entry)

    def _parse_toggled(self, entry: dict) -> None:
        _set_form_row_visible(entry["form"], entry["reading_label"], entry["reading"], not entry["parse"].isChecked())
        self._update_example(entry)

    def _update_example(self, entry: dict) -> None:
        """Shows what would be sent for a few real notes, after the same cleanup the sync uses."""
        fields = entry["fields"]
        word_name = entry["word"].currentData()
        if not word_name:
            entry["example"].setText("(choose a word field)")
            entry["example"].setToolTip("")
            return
        word_index = fields.index(word_name)
        reading_name = "" if entry["parse"].isChecked() else entry["reading"].currentData()
        reading_index = fields.index(reading_name) if reading_name else None
        shown = []
        for values in entry["samples"]:
            word = word_from_field(values[word_index] if word_index < len(values) else "")
            if not word:
                continue
            reading = ""
            if reading_index is not None and reading_index < len(values):
                reading = furigana_to_reading(values[reading_index])
            shown.append(f"{word} ({reading})" if reading else word)
            if len(shown) == EXAMPLES_SHOWN:
                break
        if shown:
            entry["example"].setText("、".join(_trim(s, 24) for s in shown[:3]))
            entry["example"].setToolTip(
                "What will be sent to Jiten:<br>" + "<br>".join(html.escape(s) for s in shown)
            )
        else:
            entry["example"].setText("(word field is empty)")
            entry["example"].setToolTip("")

    def _accept(self) -> None:
        deck_id = self.deck_combo.currentData()
        if deck_id is None:
            return
        note_types: dict[int, NoteTypeMapping] = {}
        missing_word = []
        for r in self._rows:
            if not r["check"].isChecked():
                continue
            word_field = r["word"].currentData()
            if not word_field:
                missing_word.append(r["name"])
                continue
            template_ord = int(r["template"].currentData())
            model_obj = self.col.models.get(r["mid"])
            if not model_obj:
                continue
            template_name = next((t["name"] for t in model_obj.get("tmpls", [])
                                  if t["ord"] == template_ord), "")
            parse_words = r["parse"].isChecked()
            reading_field = "" if parse_words else (r["reading"].currentData() or "")
            note_types[r["mid"]] = NoteTypeMapping(
                mid=r["mid"], name=r["name"], word_field=word_field, reading_field=reading_field,
                template_ord=template_ord, template_name=template_name, parse_words=parse_words,
                word_ord=r["fields"].index(word_field),
                reading_ord=r["fields"].index(reading_field) if reading_field else None,
            )
        if missing_word:
            QMessageBox.warning(
                self, "Deck to sync",
                "Choose a Word field for: " + ", ".join(missing_word) + ".")
            return
        if not note_types:
            QMessageBox.warning(self, "Deck to sync", "Select at least one note type to sync.")
            return

        # Review logs are merged on Jiten and never removed, so switching cards mixes two histories.
        if self.existing and self.existing.deck_id == deck_id:
            changed = [m.name for mid, m in note_types.items()
                       if mid in self.existing.note_types
                       and self.existing.note_types[mid].template_ord != m.template_ord]
            if changed:
                answer = QMessageBox.question(
                    self, "Change synced card",
                    "You changed which card is synced for: " + ", ".join(changed) + ".\n\n"
                    "Jiten keeps review history it already has, so the old card's reviews stay on Jiten and the "
                    "new card's reviews are added to them. Continue?")
                if answer != _MSG_YES:
                    return

        self.result_deck = DeckSync(
            deck_id=int(deck_id),
            deck_name=self.deck_combo.currentText(),
            note_types=note_types,
        )
        self.accept()


def _status_notes(meta: dict) -> list[str]:
    """Lines about automatic syncing and backups, shown under the last result."""
    notes = []
    auto = meta.get("auto") or {}
    if auto.get("enabled", True):
        if auto.get("paused_for_key"):
            notes.append("Automatic syncing is paused because Jiten rejected this API key. Enter a working key, "
                         "or click \"Sync to Jiten now\" once it's fixed.")
        elif auto.get("retry_after"):
            until = datetime.fromtimestamp(auto["retry_after"]).strftime("%H:%M")
            if auto.get("failures"):
                notes.append(f"Automatic syncing resumes after {until}. "
                             "Click \"Sync to Jiten now\" to retry right away.")
            else:
                notes.append(f"Jiten asked to slow down. Automatic syncing resumes after {until}.")
    backup = meta.get("backup") or {}
    if backup.get("last_error"):
        notes.append(f"Last auto-backup failed: {backup['last_error']}")
    elif backup.get("last_at"):
        when = datetime.fromtimestamp(float(backup["last_at"])).strftime("%Y-%m-%d %H:%M")
        fname = backup.get("last_file")
        notes.append(f"Last auto-backup: {when} ({fname})." if fname else f"Last auto-backup: {when}.")
    return notes


def _local_time(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso


class PreviewDialog(QDialog):
    """What a sync is about to do on Jiten, with a backup download, before anything is sent.

    ``download_backup(path, done)`` saves the account's backup to ``path`` in the background and calls
    ``done(ok, message)``. The dialog's result is accepted when the user starts the sync.
    """

    def __init__(self, parent: Any, p: Preview, download_backup: Callable[[str, Callable[[bool, str], None]], None]):
        super().__init__(parent)
        self.p = p
        self.download_backup = download_backup
        self.backed_up = False
        self._force_closing = False
        self.setWindowTitle("Jiten Sync: check before syncing")
        self.setMinimumWidth(420)
        self.setMaximumWidth(560)
        self.setAttribute(_DELETE_ON_CLOSE, True)
        root = QVBoxLayout(self)
        root.setSpacing(8)

        lines = [f"This sync will send {_n(p.cards_to_send, 'card')} to Jiten"
                 + (f" ({', '.join(p.decks)})." if p.decks else ".")]
        if p.new_on_jiten:
            lines.append(f"• {_n(p.new_on_jiten, 'new card')} will be added.")
        existing_updates = p.anki_schedule + p.jiten_schedule
        if existing_updates:
            lines.append(f"• {_n(existing_updates, 'existing card')} will be updated.")
        if p.unmatched:
            lines.append(f"• {_n(p.unmatched, 'card')} wasn't found in Jiten's dictionary (skipped)."
                         if p.unmatched == 1 else
                         f"• {p.unmatched} cards weren't found in Jiten's dictionary (skipped).")
        if p.shared:
            lines.append(f"• {_n(p.shared, 'duplicate card')} skipped.")
        summary = _wrap("\n".join(lines))
        summary.setTextFormat(_PLAIN_TEXT)
        root.addWidget(summary)

        if p.sample_matched:
            matched_line = _wrap("Matched examples: " + "、".join(_trim(s, 30) for s in p.sample_matched))
            matched_line.setTextFormat(_PLAIN_TEXT)
            root.addWidget(matched_line)

        self.unmatched_warning = None
        if p.high_unmatched:
            total = p.cards_to_send + p.unmatched
            if p.cards_to_send == 0:
                msg = "None of these cards matched Jiten's dictionary. Cancel and check your Word and Reading fields."
            else:
                msg = (f"Many cards didn't match Jiten's dictionary ({p.unmatched} of {total}). "
                       "Check your Word and Reading fields before syncing.")
            warn = _wrap(msg)
            warn.setTextFormat(_PLAIN_TEXT)
            warn.setStyleSheet(f"color: {_status_color(self, 'error')}; font-weight: bold;")
            root.addWidget(warn)
            self.unmatched_warning = warn
            if p.sample_unmatched:
                samples = QPlainTextEdit()
                samples.setReadOnly(True)
                samples.setMaximumHeight(75)
                samples.setPlainText("Unmatched examples:\n" + "、".join(_trim(s, 40) for s in p.sample_unmatched))
                root.addWidget(samples)

        if p.special_count:
            if p.special_count == 1:
                warn_text = "1 marked card on Jiten will become a normal review card:"
            else:
                warn_text = f"{p.special_count} marked cards on Jiten will become normal review cards:"
            warn = _wrap(warn_text)
            warn.setStyleSheet(f"color: {_status_color(self, 'error')}; font-weight: bold;")
            root.addWidget(warn)
            words = QPlainTextEdit()
            words.setReadOnly(True)
            words.setMaximumHeight(95)
            special_lines = []
            for label, ws in p.special.items():
                total = p.special_counts.get(label, len(ws))
                extra = f" … and {total - len(ws)} more" if total > len(ws) else ""
                special_lines.append(f"{label} ({total}): " + "、".join(ws) + extra)
            words.setPlainText("\n".join(special_lines))
            root.addWidget(words)

        self.backup_box = None
        if p.jiten_cards:
            box = QGroupBox("Backup")
            v = QVBoxLayout(box)
            v.setSpacing(6)
            backup_note = _wrap(f"Recommended: download a backup first. To restore later, {_RESTORE_STEPS}")
            backup_note.setOpenExternalLinks(True)
            v.addWidget(backup_note)
            row = QHBoxLayout()
            self.backup_button = QPushButton("Download Jiten backup…")
            self.backup_button.clicked.connect(self._backup)
            self.backup_status = _wrap("")
            self.backup_status.setTextFormat(_PLAIN_TEXT)
            row.addWidget(self.backup_button)
            row.addWidget(self.backup_status, 1)
            v.addLayout(row)
            root.addWidget(box)
            self.backup_box = box

        buttons = QDialogButtonBox()
        buttons.addButton("Start sync", _ROLE_ACCEPT)
        cancel_button = buttons.addButton(_BTN_CANCEL)
        if p.high_unmatched:
            cancel_button.setDefault(True)
            cancel_button.setFocus()
        buttons.accepted.connect(self._start)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self.adjustSize()

    def force_close(self) -> None:
        self._force_closing = True
        self.reject()

    def _backup(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Download Jiten backup", _default_backup_path(), "JSON (*.json)")
        if not path or self._force_closing:
            return
        try:
            self.backup_button.setEnabled(False)
            self.backup_status.setStyleSheet("")
            self.backup_status.setText("Downloading…")
        except RuntimeError:
            return

        def done(ok: bool, message: str) -> None:
            if self._force_closing:
                return
            try:
                self.backup_button.setEnabled(True)
                self.backup_status.setStyleSheet(f"color: {_status_color(self, 'ok' if ok else 'error')};")
                self.backup_status.setText(message)
                self.backup_status.setToolTip(path if ok else "")
                if ok:
                    self.backed_up = True
            except RuntimeError:
                pass

        self.download_backup(path, done)

    def _start(self) -> None:
        if self.p.cards_to_send == 0 and self.p.unmatched > 0:
            answer = QMessageBox.question(
                self, "No matching cards",
                "None of these cards matched Jiten's dictionary. Sync anyway?")
            if answer != _MSG_YES or self._force_closing:
                return
        if self.p.jiten_cards and (self.p.anki_schedule or self.p.special_count) and not self.backed_up:
            answer = QMessageBox.question(
                self, "No backup", "You haven't downloaded a backup of your Jiten account. Sync anyway?")
            if answer != _MSG_YES or self._force_closing:
                return
        if self._force_closing:
            return
        self.accept()

