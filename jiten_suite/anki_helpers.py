"""Pure-Python helpers shared across add-on modules (no Qt imports)."""

from __future__ import annotations

import hashlib
from typing import Any, Iterator, Sequence, TypeVar

from .settings import NoteTypeMapping, Settings

_T = TypeVar("_T")


def iter_chunks(items: Sequence[_T], size: int = 900) -> Iterator[Sequence[_T]]:
    step = max(1, int(size))
    for i in range(0, len(items), step):
        yield items[i : i + step]


def profile_slug(profile_name: str) -> str:
    return hashlib.sha1((profile_name or "default").encode("utf-8")).hexdigest()[:16]


def safe_deck_and_child_ids(col: Any, deck_id: int) -> set[int]:
    target = int(deck_id)
    if col is None:
        return {target}
    try:
        ids = {int(x) for x in col.decks.deck_and_child_ids(target)}
        return ids or {target}
    except Exception:
        return {target}


def kata_to_hira(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:
            out.append(chr(code - 0x60))
        else:
            out.append(ch)
    return "".join(out)


def list_selectable_decks(col: Any) -> list[tuple[int, str]]:
    if col is None:
        return []
    decks_mgr = getattr(col, "decks", None)
    if decks_mgr is None:
        return []
    if hasattr(decks_mgr, "all_names_and_ids"):
        try:
            raw = decks_mgr.all_names_and_ids(skip_empty_default=True, include_filtered=False)
        except TypeError:
            raw = decks_mgr.all_names_and_ids()
        except Exception:
            raw = []
        out: list[tuple[int, str]] = []
        for entry in raw:
            did = getattr(entry, "id", None)
            name = getattr(entry, "name", None)
            if did is None and isinstance(entry, dict):
                did = entry.get("id")
                name = entry.get("name")
            if did and name:
                out.append((int(did), str(name)))
        out.sort(key=lambda pair: pair[1].lower())
        return out

    all_decks = [d for d in decks_mgr.all() if isinstance(d, dict) and not d.get("dyn")]
    has_default_children = any(str(d.get("name") or "").startswith("Default::") for d in all_decks)
    out = []
    for deck in all_decks:
        try:
            did = int(deck["id"])
        except (KeyError, TypeError, ValueError):
            continue
        name = str(deck.get("name") or "")
        if did <= 0 or not name:
            continue
        # Anki keeps deck id 1 ("Default") in the DB even when empty and hidden from the deck list.
        if did == 1 and name == "Default" and not has_default_children:
            has_card = col.db.scalar("select 1 from cards where did = 1 limit 1")
            if not has_card:
                continue
        out.append((did, name))
    out.sort(key=lambda item: item[1].lower())
    return out


def find_sync_mapping(
    col: Any,
    deck_id: int,
    mid: int,
    settings: Settings,
    *,
    deck_children_cache: dict[int, set[int]] | None = None,
) -> tuple[bool, NoteTypeMapping | None]:
    if not settings.decks:
        return False, None
    did = int(deck_id)
    model_id = int(mid)
    for deck_cfg in settings.decks:
        cfg_did = int(deck_cfg.deck_id)
        if cfg_did == did:
            return True, deck_cfg.note_types.get(model_id)
        if col is not None:
            if deck_children_cache is not None:
                children = deck_children_cache.get(cfg_did)
                if children is None:
                    children = safe_deck_and_child_ids(col, cfg_did)
                    deck_children_cache[cfg_did] = children
            else:
                children = safe_deck_and_child_ids(col, cfg_did)
            if did in children:
                return True, deck_cfg.note_types.get(model_id)
    return False, None


def is_cram_filtered_card(col: Any, card: Any) -> bool:
    """Returns True when a card is in a filtered deck with rescheduling disabled."""
    if col is None or card is None:
        return False
    raw_odid = int(getattr(card, "odid", 0) or 0)
    raw_did = int(getattr(card, "did", 0) or 0)
    if not (raw_odid and raw_did):
        return False
    try:
        fdeck = col.decks.get(raw_did, default=False)
        return isinstance(fdeck, dict) and not fdeck.get("resched", True)
    except Exception:
        return False
