"""Jiten add-on for Anki: Sync, Coverage, Deck Importer, Card Info, and Deck Tools."""

import sys

__version__ = "1.0.3"

# Only wire into Anki when running inside it, so the pure modules can be imported and tested on
# their own without pulling in Qt.
if "aqt" in sys.modules:
    from aqt import mw

    if mw is not None:
        from . import addon

        addon.setup(mw)
