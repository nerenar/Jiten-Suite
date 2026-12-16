# Jiten Suite for Anki

Anki addon for [jiten.moe](https://jiten.moe): deck importing, coverage tracking, card info, deck tools, and one way review sync. Every feature can be toggled independently.

[Install from AnkiWeb](https://ankiweb.net/shared/info/1125348728) · Code `1125348728` · Anki 23.10+

<p align="center">
  <a href="docs/screenshots/coverage.png"><img src="docs/screenshots/coverage.png" width="600" alt="Jiten Coverage panel on Anki's deck screen"></a>
</p>

## Setup

In Anki, go to Tools → Add-ons → Get Add-ons…, enter `1125348728`, and restart.

Deck importing, Card Info on Jiten decks, and frequency sorting work without an account. For Sync, Coverage, your Jiten lists, and suspending known cards, add a free API key from [jiten.moe/settings](https://jiten.moe/settings) (Advanced → API Key). Configure features and synced decks anytime in Tools → Jiten → Settings.

## Features

### Coverage
See your known word total and your coverage of decks in Anki and on your Jiten lists.

### Deck Importer
Browse and import from Jiten's catalog, your Jiten lists, and study decks inside Anki.

<p align="center">
  <a href="docs/screenshots/deck-importer.png"><img src="docs/screenshots/deck-importer.png" width="780" alt="Jiten Deck Importer dialog"></a>
</p>

### Card Info
Adds a Jiten Info bar on the back of Japanese cards. Click to load word status, customizable frequency ranks, example sentences, and TTS audio.

<p align="center">
  <a href="docs/screenshots/card-info.png"><img src="docs/screenshots/card-info.png" width="600" alt="Jiten Card Info expanded on the back of a card"></a>
</p>

### Deck Tools
- Suspend known cards: preview and suspend unreviewed new cards already known on Jiten, with undo and revert.
- Reorder new cards by frequency: sort new cards by global, media type, or custom frequency list.

### Sync
Keeps Jiten up to date with your Anki reviews, and automatically backs up your Jiten vocabulary.

## Backups

Restore a backup at [jiten.moe](https://jiten.moe/settings/vocabulary?option=complete-vocabulary) (check "Overwrite existing cards").

---

[Changelog](CHANGELOG.md) · [AGPL-3.0-or-later](LICENSE)
