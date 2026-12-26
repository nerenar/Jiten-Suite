# Jiten Suite for Anki

Anki add-on for [jiten.moe](https://jiten.moe): deck importing and updates, coverage tracking, card info, deck tools, and one-way review sync. Every feature can be toggled independently.

[Install from AnkiWeb](https://ankiweb.net/shared/info/1125348728) · Code `1125348728` · Anki 23.10+

<p align="center">
  <a href="docs/screenshots/coverage.png"><img src="docs/screenshots/coverage.png" width="680" alt="Jiten Coverage panel on Anki's deck screen"></a>
</p>

## Setup

In Anki, go to Tools → Add-ons → Get Add-ons…, enter `1125348728`, and restart.

Deck importing, Card Info on Jiten decks, and frequency sorting work without an account. For Sync, Coverage, your Jiten lists, and suspending known cards, add a free API key from [jiten.moe/settings](https://jiten.moe/settings) (Advanced → API Key). Configure features and synced decks anytime in Tools → Jiten → Settings.

## Features

### Sync
Sends your Anki reviews to Jiten, one way, and backs up your Jiten vocabulary automatically (daily by default).

### Coverage
Track your known word total (with daily and 7-day progress) and media coverage for decks in Anki and on your Jiten lists, including sentence coverage with Jiten+.

### Deck Importer
Browse and import from Jiten's catalog, your Jiten lists, and Study Decks inside Anki, with optional custom note type field mapping. Keep linked decks up to date manually or automatically. Updates place new words in Jiten's order and never change studied cards. They can also remove untouched new cards that Jiten no longer includes, which you can turn off in Settings.

<p align="center">
  <a href="docs/screenshots/deck-importer.png"><img src="docs/screenshots/deck-importer.png" width="780" alt="Jiten Deck Importer dialog"></a>
</p>

### Card Info
Adds a Jiten Info bar on the back of Japanese cards. Click to load word status (with an account), customizable frequency ranks, example sentences from real media, and audio.

<p align="center">
  <a href="docs/screenshots/card-info.png"><img src="docs/screenshots/card-info.png" width="600" alt="Jiten Card Info expanded on the back of a card"></a>
</p>

### Deck Tools
- **Suspend known cards:** Preview and suspend unreviewed new cards already known on Jiten, with undo and revert.
- **Auto-suspend duplicate new cards:** Optionally suspend matching new cards in your other Jiten-connected decks as you review, or after syncing reviews from other devices.
- **Reorder new cards:** Sort by global, media type, or custom Jiten+ frequency lists, or by unknown words in your own sentences (i+1). Sentence sorting needs an account and sends your sentences to Jiten.

## Backups

Restore a backup at [jiten.moe](https://jiten.moe/settings/vocabulary?option=complete-vocabulary) (check "Overwrite existing cards").

---

[Changelog](CHANGELOG.md) · [AGPL-3.0-or-later](LICENSE)
