"""Sticky per-word ownership so only one Anki note feeds each Jiten card."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

JitenKey = tuple[int, int]

OWNER, SHARED = "o", "s"


@dataclass
class Plan:
    signatures: dict[int, str] = field(default_factory=dict)
    shared: set[int] = field(default_factory=set)
    owners: dict[JitenKey, int] = field(default_factory=dict)
    owner_of: dict[int, int] = field(default_factory=dict)


def plan(
    signatures: dict[int, str],
    texts: dict[int, tuple[str, str]],
    review_counts: dict[int, int],
    resolved: dict[Any, JitenKey | None],
    previous_owners: dict[JitenKey, int],
    parse_of: dict[int, bool] | None = None,
    embedded_ids: dict[int, JitenKey] | None = None,
) -> Plan:
    # Include owner/shared role in signature so newly promoted owners get re-sent.
    groups: dict[JitenKey, list[int]] = {}
    for card_id, text in texts.items():
        key = embedded_ids.get(card_id) if embedded_ids is not None else None
        if key is None:
            lookup = (parse_of.get(card_id, False), text[0], text[1]) if parse_of is not None else text
            key = resolved.get(lookup)
        if key is not None:
            groups.setdefault(key, []).append(card_id)

    result = Plan(owners=dict(previous_owners))
    for key, cards in groups.items():
        owner = previous_owners.get(key)
        if owner not in cards:
            owner = max(cards, key=lambda c: (review_counts.get(c, 0), -c))
        result.owners[key] = owner
        for card_id in cards:
            if card_id != owner:
                result.shared.add(card_id)
                result.owner_of[card_id] = owner

    for card_id, sig in signatures.items():
        result.signatures[card_id] = f"{sig}:{SHARED if card_id in result.shared else OWNER}"
    return result
