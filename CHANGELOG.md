# Changelog

## 1.0.5

- The i+1 sort now says why a card couldn't be sorted, instead of always "no sentence".
- The reorder window remembers your last sort and frequency list.
- Cards with no unknown words (i+0) are now sorted by frequency too.
- When linking a deck, you can now add it to Jiten Sync at the same time.
- Various bug fixes and minor UI improvements.

## 1.0.4

- Reorder new cards by fewest unknown words (i+1) in your own sentences.
- Show the anime or series name and cover for episodes in Study Decks, and include the name in the imported deck's name.
- Fix macOS layout and window focus issues across dialogs, and show sharp covers on high resolution screens.
- Various other bug fixes and minor UI improvements.

## 1.0.3

- Deck updates now place newly added words in Jiten's order (leaving your next 50 new words in place) unless you've reordered the deck yourself.
- Batch linked deck lookups to send fewer requests to Jiten and speed up Coverage and background update checks.
- Fix deck updates missing new words when a deck imported with the full range later grew on Jiten.
- Small performance improvements.
- Various reliability and bug fixes.

## 1.0.2

- Add an option in Deck Tools to automatically suspend duplicate new cards in other Jiten-connected decks when reviewing or syncing reviews from other devices.
- Improve rate limit handling when updating many linked decks at once.
- Various bug fixes and minor UI improvements.

## 1.0.1

- Fix Coverage above/below positioning.
- Refresh personal lists and Study Decks whenever Deck Importer opens.
- Support background checks and automatic updates for imported Jiten Study Decks.
- Support importing and updating Jiten decks directly into custom Anki note types with field mapping.
- Highlight the Jiten Sync toolbar button when reviews are waiting to sync.
- Minor UI and wording improvements.

## 1.0.0

Initial release of Jiten Suite for Anki (expanding Jiten Sync with Coverage, Deck Importer, Card Info, and Deck Tools).
