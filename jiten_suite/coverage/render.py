"""Pure HTML/CSS renderer for the Deck Browser Jiten Coverage widget."""

from __future__ import annotations

import html
import re
import time
from typing import Callable

from ..client import KnownWordAmounts, MediaDeck
from ..settings import DEFAULT_WIDTH, CoverageSettings, Settings, normalize_width
from .cache import ProfileCache, parse_iso_timestamp

TAB_LABELS = (
    ("in_anki", "In Anki"),
    ("ongoing", "Ongoing"),
    ("planning", "Planning"),
    ("paused", "Paused"),
    ("completed", "Completed"),
    ("favourites", "Favourites"),
)

SORT_LABELS = (
    ("totalCoverage", "Coverage"),
    ("coverage", "Mature"),
    ("uTotalCoverage", "Unique"),
    ("title", "Title"),
    ("difficulty", "Difficulty"),
)

WIDTH_LABELS = {
    "narrow": "Narrow",
    "medium": "Medium",
}

_ICON_CHEV_DOWN = (
    '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" '
    'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M4 6l4 4 4-4"/></svg>'
)
_ICON_CHEV_RIGHT = (
    '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" '
    'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M6 4l4 4-4 4"/></svg>'
)
_ICON_REFRESH = (
    '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" '
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M13.5 8a5.5 5.5 0 1 1-1.4-3.7"/>'
    '<path d="M13.5 2.5v2.8h-2.8"/></svg>'
)
_ICON_SETTINGS = (
    '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" '
    'stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<circle cx="8" cy="8" r="2.1"/>'
    '<path d="M6.75 3.78L6.85 1.81L9.15 1.81L9.25 3.78L11.03 4.81L12.79 3.91L13.94 5.90'
    'L12.28 6.97L12.28 9.03L13.94 10.10L12.79 12.09L11.03 11.19L9.25 12.22L9.15 14.19'
    'L6.85 14.19L6.75 12.22L4.97 11.19L3.21 12.09L2.06 10.10L3.72 9.03L3.72 6.97'
    'L2.06 5.90L3.21 3.91L4.97 4.81Z"/>'
    "</svg>"
)
_ICON_PIN_OUTLINE = (
    '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M9.8 2.2l4 4-1.2 1.2-1-.2-2.4 2.4.4 2.2-1.1 1.1-2.5-2.5-3.2 3.2-.6-.6 3.2-3.2L3 7.3l1.1-1.1 2.2.4 2.4-2.4-.2-1z"/>'
    "</svg>"
)
_ICON_PIN_FILLED = (
    '<svg viewBox="0 0 16 16" width="12" height="12" fill="currentColor" stroke="currentColor" '
    'stroke-width="1.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M9.8 2.2l4 4-1.2 1.2-1-.2-2.4 2.4.4 2.2-1.1 1.1-2.5-2.5-3.2 3.2-.6-.6 3.2-3.2L3 7.3l1.1-1.1 2.2.4 2.4-2.4-.2-1z"/>'
    "</svg>"
)
_ICON_ARROW_DOWN = (
    '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" '
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M8 3v10"/><path d="M4.5 9.5L8 13l3.5-3.5"/></svg>'
)
_ICON_ARROW_UP = (
    '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" '
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M8 13V3"/><path d="M4.5 6.5L8 3l3.5 3.5"/></svg>'
)
_ICON_CHECK = (
    '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M3.5 8.5l3 3 6-6.5"/></svg>'
)
_ICON_WIDTH = (
    '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" '
    'stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="1.8" y="4.2" width="12.4" height="7.6" rx="1.6"/></svg>'
)

_STYLE = """<style id="jiten-coverage-style">
#jcov-root {
    --jcov-panel-bg: var(--canvas-elevated, #ffffff);
    --jcov-menu-bg: #ffffff;
    --jcov-menu-shadow: 0 6px 18px rgba(0, 0, 0, 0.14);
    --jcov-border: rgba(0, 0, 0, 0.14);
    --jcov-border-soft: rgba(0, 0, 0, 0.08);
    --jcov-row-border: rgba(0, 0, 0, 0.05);
    --jcov-fg: #1f2328;
    --jcov-muted: #57606a;
    --jcov-hover-bg: rgba(0, 0, 0, 0.06);
    --jcov-row-hover: rgba(0, 0, 0, 0.035);
    --jcov-accent: #7c3aed;
    --jcov-err: #b91c1c;
}
.nightMode #jcov-root,
.night_mode #jcov-root,
:root.night-mode #jcov-root {
    --jcov-panel-bg: #303030;
    --jcov-menu-bg: #38383a;
    --jcov-menu-shadow: 0 8px 22px rgba(0, 0, 0, 0.38);
    --jcov-border: rgba(255, 255, 255, 0.08);
    --jcov-border-soft: rgba(255, 255, 255, 0.09);
    --jcov-row-border: rgba(255, 255, 255, 0.06);
    --jcov-fg: #ececef;
    --jcov-muted: #b4b8c2;
    --jcov-hover-bg: rgba(255, 255, 255, 0.09);
    --jcov-row-hover: rgba(255, 255, 255, 0.045);
    --jcov-accent: #a855f7;
    --jcov-err: #f87171;
}
.jcov-wrap {
    margin: 20px auto 12px auto;
    padding: 0 12px;
    direction: ltr;
    text-align: left;
    font-family: inherit;
    box-sizing: border-box;
}
.jcov-panel {
    max-width: 680px;
    margin: 0 auto;
    background: var(--jcov-panel-bg);
    border: 1px solid var(--jcov-border);
    border-radius: 8px;
    color: var(--jcov-fg);
}
.jcov-panel.jcov-w-narrow { max-width: 680px; }
.jcov-panel.jcov-w-medium { max-width: 840px; }
.jcov-panel.jcov-w-narrow .jcov-head { gap: 0 10px; }
.jcov-panel.jcov-w-narrow .jcov-tabs { gap: 10px; }
#jcov-root button {
    box-shadow: none;
    background-image: none;
    min-width: 0;
    margin: 0;
    border-radius: 4px;
    font-family: inherit;
    box-sizing: border-box;
}
#jcov-root button:hover,
#jcov-root button:active,
#jcov-root button:focus {
    box-shadow: none;
    background-image: none;
}
.jcov-head {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0 12px;
    padding: 0 12px;
    min-height: 36px;
}
#jcov-root .jcov-title-btn {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    background: transparent;
    border: none;
    border-radius: 0;
    outline: none;
    padding: 9px 0;
    margin: 0 6px 0 0;
    color: var(--jcov-fg);
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
    line-height: 1.2;
    white-space: nowrap;
    flex-shrink: 0;
}
#jcov-root .jcov-title-btn:hover {
    background: transparent;
    border: none;
    opacity: 0.8;
}
.jcov-chev {
    display: inline-flex;
    align-items: center;
    color: var(--jcov-muted);
}
.jcov-tabs {
    display: inline-flex;
    align-items: stretch;
    align-self: stretch;
    gap: 12px;
    flex-shrink: 0;
}
#jcov-root .jcov-tab {
    position: relative;
    display: inline-flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    background: transparent;
    border: none;
    border-radius: 0;
    outline: none;
    padding: 9px 1px;
    margin: 0;
    font-size: 13.5px;
    font-weight: 500;
    color: var(--jcov-muted);
    cursor: pointer;
    line-height: 1.2;
    white-space: nowrap;
}
#jcov-root .jcov-tab::before {
    content: attr(data-label);
    font-weight: 600;
    height: 0;
    overflow: hidden;
    visibility: hidden;
    user-select: none;
    pointer-events: none;
}
#jcov-root .jcov-tab:hover {
    background: transparent;
    border: none;
    color: var(--jcov-fg);
}
#jcov-root .jcov-tab.is-active {
    color: var(--jcov-fg);
    font-weight: 600;
}
#jcov-root .jcov-tab.is-active::after {
    content: "";
    position: absolute;
    left: 0;
    right: 0;
    bottom: 0;
    height: 2px;
    background: var(--jcov-accent);
}
.jcov-tab-dot {
    position: absolute;
    top: 7px;
    right: -6px;
    width: 5px;
    height: 5px;
    border-radius: 50%;
    background: var(--jcov-accent);
    pointer-events: none;
}
.jcov-footer-right {
    display: inline-flex;
    align-items: center;
    gap: 6px;
}
.jcov-actions {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 3px 0;
    margin-left: auto;
    flex-shrink: 0;
}
.jcov-sort-wrap {
    position: relative;
    display: inline-flex;
    align-items: center;
}
#jcov-root .jcov-sort-btn {
    display: inline-flex;
    align-items: center;
    gap: 3px;
    height: 24px;
    background: transparent;
    border: none;
    border-radius: 4px;
    outline: none;
    color: var(--jcov-muted);
    font-size: 13.5px;
    font-weight: 500;
    padding: 0 6px;
    margin: 0;
    cursor: pointer;
    line-height: 1.2;
    white-space: nowrap;
}
#jcov-root .jcov-sort-btn:hover,
#jcov-root .jcov-sort-wrap.is-open .jcov-sort-btn {
    border: none;
    padding: 0 6px;
    color: var(--jcov-fg);
    background: var(--jcov-hover-bg);
}
#jcov-root .jcov-sort-menu {
    position: absolute;
    top: calc(100% + 4px);
    right: 0;
    min-width: 140px;
    padding: 4px;
    border-radius: 7px;
    background: var(--jcov-menu-bg);
    border: 1px solid var(--jcov-border);
    box-shadow: var(--jcov-menu-shadow);
    z-index: 60;
    display: flex;
    flex-direction: column;
    gap: 1px;
    opacity: 0;
    transform: translateY(-4px);
    pointer-events: none;
    transition: opacity 110ms ease, transform 110ms ease;
}
#jcov-root .jcov-sort-wrap.is-open .jcov-sort-menu {
    opacity: 1;
    transform: translateY(0);
    pointer-events: auto;
}
#jcov-root .jcov-sort-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    width: 100%;
    padding: 6px 9px;
    background: transparent;
    border: none;
    border-radius: 5px;
    outline: none;
    color: var(--jcov-muted);
    font-size: 12.5px;
    font-weight: 500;
    line-height: 1.25;
    text-align: left;
    cursor: pointer;
    white-space: nowrap;
}
#jcov-root .jcov-sort-item:hover {
    background: var(--jcov-hover-bg);
    color: var(--jcov-fg);
    border: none;
}
#jcov-root .jcov-sort-item.is-active {
    color: var(--jcov-fg);
    font-weight: 600;
}
#jcov-root .jcov-sort-check {
    display: inline-flex;
    align-items: center;
    color: var(--jcov-accent);
}
.jcov-panel.jcov-tabs-stacked .jcov-head {
    flex-wrap: wrap;
    gap: 0 10px;
}
#jcov-root .jcov-panel.jcov-tabs-stacked .jcov-title-btn {
    order: 1;
}
.jcov-panel.jcov-tabs-stacked .jcov-actions {
    order: 2;
}
.jcov-panel.jcov-tabs-stacked .jcov-tabs {
    order: 3;
    flex: 0 0 100%;
    flex-wrap: wrap;
    justify-content: center;
    gap: 0 18px;
    margin: 0 -12px;
    padding: 0 12px;
    border-top: 1px solid var(--jcov-border-soft);
}
#jcov-root .jcov-panel.jcov-tabs-stacked .jcov-tab {
    padding: 7px 1px;
}
@media (max-width: 840px) {
    .jcov-panel.jcov-many-tabs .jcov-head {
        flex-wrap: wrap;
        gap: 0 10px;
    }
    #jcov-root .jcov-panel.jcov-many-tabs .jcov-title-btn {
        order: 1;
    }
    .jcov-panel.jcov-many-tabs .jcov-actions {
        order: 2;
    }
    .jcov-panel.jcov-many-tabs .jcov-tabs {
        order: 3;
        flex: 0 0 100%;
        flex-wrap: wrap;
        justify-content: center;
        gap: 0 18px;
        margin: 0 -12px;
        padding: 0 12px;
        border-top: 1px solid var(--jcov-border-soft);
    }
    #jcov-root .jcov-panel.jcov-many-tabs .jcov-tab {
        padding: 7px 1px;
    }
}
@media (max-width: 740px) {
    .jcov-panel.jcov-four-tabs .jcov-head {
        flex-wrap: wrap;
        gap: 0 10px;
    }
    #jcov-root .jcov-panel.jcov-four-tabs .jcov-title-btn {
        order: 1;
    }
    .jcov-panel.jcov-four-tabs .jcov-actions {
        order: 2;
    }
    .jcov-panel.jcov-four-tabs .jcov-tabs {
        order: 3;
        flex: 0 0 100%;
        flex-wrap: wrap;
        justify-content: center;
        gap: 0 18px;
        margin: 0 -12px;
        padding: 0 12px;
        border-top: 1px solid var(--jcov-border-soft);
    }
    #jcov-root .jcov-panel.jcov-four-tabs .jcov-tab {
        padding: 7px 1px;
    }
}
@media (max-width: 680px) {
    .jcov-panel.jcov-three-tabs .jcov-head {
        flex-wrap: wrap;
        gap: 0 10px;
    }
    #jcov-root .jcov-panel.jcov-three-tabs .jcov-title-btn {
        order: 1;
    }
    .jcov-panel.jcov-three-tabs .jcov-actions {
        order: 2;
    }
    .jcov-panel.jcov-three-tabs .jcov-tabs {
        order: 3;
        flex: 0 0 100%;
        flex-wrap: wrap;
        justify-content: center;
        gap: 0 18px;
        margin: 0 -12px;
        padding: 0 12px;
        border-top: 1px solid var(--jcov-border-soft);
    }
    #jcov-root .jcov-panel.jcov-three-tabs .jcov-tab {
        padding: 7px 1px;
    }
}
@media (max-width: 600px) {
    .jcov-head {
        flex-wrap: wrap;
        gap: 0 8px;
    }
    #jcov-root .jcov-title-btn {
        order: 1;
    }
    .jcov-actions {
        order: 2;
    }
    .jcov-tabs {
        order: 3;
        flex: 0 0 100%;
        flex-wrap: wrap;
        justify-content: center;
        gap: 0 18px;
        margin: 0 -12px;
        padding: 0 12px;
        border-top: 1px solid var(--jcov-border-soft);
    }
    #jcov-root .jcov-tab {
        padding: 7px 1px;
    }
}
@media (max-width: 560px) {
    .jcov-wrap {
        padding: 0 6px;
    }
}
@media (max-width: 480px) {
    .jcov-head {
        gap: 0 6px;
        padding: 0 10px;
    }
    #jcov-root .jcov-title-btn {
        margin-right: 0;
    }
    .jcov-actions {
        gap: 2px;
    }
    #jcov-root .jcov-sort-btn {
        padding: 0 4px;
        font-size: 13px;
    }
    .jcov-tabs,
    .jcov-panel.jcov-tabs-stacked .jcov-tabs,
    .jcov-panel.jcov-many-tabs .jcov-tabs,
    .jcov-panel.jcov-four-tabs .jcov-tabs,
    .jcov-panel.jcov-three-tabs .jcov-tabs {
        margin: 0 -10px;
        padding: 2px 10px;
        gap: 0 12px;
    }
    #jcov-root .jcov-tab,
    #jcov-root .jcov-panel.jcov-tabs-stacked .jcov-tab,
    #jcov-root .jcov-panel.jcov-many-tabs .jcov-tab,
    #jcov-root .jcov-panel.jcov-four-tabs .jcov-tab,
    #jcov-root .jcov-panel.jcov-three-tabs .jcov-tab {
        padding: 5px 1px;
        font-size: 13px;
    }
}
.jcov-collapsed-meta {
    font-size: 13px;
    color: var(--jcov-muted);
    margin-right: 6px;
    font-variant-numeric: tabular-nums;
}
#jcov-root .jcov-icon-btn {
    background: transparent;
    border: none;
    border-radius: 4px;
    outline: none;
    width: 24px;
    height: 24px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    color: var(--jcov-muted);
    cursor: pointer;
    padding: 0;
}
#jcov-root .jcov-icon-btn:hover {
    border: none;
    padding: 0;
    color: var(--jcov-fg);
    background: var(--jcov-hover-bg);
}
#jcov-root .jcov-icon-btn.is-busy {
    opacity: 0.45;
}
.jcov-known {
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 3px 12px;
    padding: 6px 12px;
    border-top: 1px solid var(--jcov-border-soft);
    font-size: 13px;
    font-variant-numeric: tabular-nums;
    color: var(--jcov-muted);
}
.jcov-known-head {
    display: inline-flex;
    align-items: baseline;
    gap: 8px;
    white-space: nowrap;
}
.jcov-known-breakdown {
    display: inline-flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 2px 8px;
}
.jcov-known-total {
    font-weight: 600;
    color: var(--jcov-fg);
}
.jcov-sep {
    opacity: 0.5;
}
.jcov-body {
    border-top: 1px solid var(--jcov-border-soft);
}
.jcov-row {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 8px 14px;
    cursor: pointer;
    border-top: 1px solid var(--jcov-row-border);
}
.jcov-row:first-child {
    border-top: none;
}
.jcov-row:hover {
    background: var(--jcov-row-hover);
}
.jcov-thumb {
    width: 48px;
    height: 68px;
    border-radius: 3px;
    object-fit: cover;
    flex-shrink: 0;
    background: rgba(0, 0, 0, 0.07);
    border: 1px solid var(--jcov-border-soft);
    display: block;
    box-sizing: border-box;
}
.nightMode .jcov-thumb,
.night_mode .jcov-thumb,
:root.night-mode .jcov-thumb {
    background: rgba(255, 255, 255, 0.06);
}
.jcov-thumb-ph {
    width: 48px;
    height: 68px;
    border-radius: 3px;
    flex-shrink: 0;
    background: rgba(0, 0, 0, 0.05);
    border: 1px solid var(--jcov-border-soft);
    color: var(--jcov-muted);
    font-size: 13px;
    font-weight: 600;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    box-sizing: border-box;
}
.nightMode .jcov-thumb-ph,
.night_mode .jcov-thumb-ph,
:root.night-mode .jcov-thumb-ph {
    background: rgba(255, 255, 255, 0.05);
}
.jcov-row-main {
    flex: 1;
    min-width: 0;
}
.jcov-row-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 5px;
}
.jcov-row-left {
    display: flex;
    align-items: baseline;
    gap: 6px;
    min-width: 0;
}
.jcov-deck-title {
    font-size: 14px;
    font-weight: 500;
    color: var(--jcov-fg);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}
.jcov-type {
    font-size: 12.5px;
    color: var(--jcov-muted);
    flex-shrink: 0;
}
.jcov-row-right {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
    font-variant-numeric: tabular-nums;
}
#jcov-root .jcov-update-btn {
    background: transparent;
    border: none;
    outline: none;
    padding: 2px 6px;
    border-radius: 4px;
    font-size: 11.5px;
    font-weight: 600;
    color: var(--jcov-accent);
    cursor: pointer;
    line-height: 1.2;
    white-space: nowrap;
}
#jcov-root .jcov-update-btn:hover {
    background: var(--jcov-hover-bg);
}
.jcov-deltas {
    display: inline-flex;
    align-items: baseline;
    gap: 6px;
    margin-left: 4px;
    flex-shrink: 0;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
}
.jcov-delta {
    font-size: 12px;
    font-weight: 500;
}
.jcov-delta-week {
    font-size: 12px;
    font-weight: 400;
    opacity: 0.85;
}
.jcov-delta-up {
    color: #15803d;
}
.nightMode .jcov-delta-up,
.night_mode .jcov-delta-up,
:root.night-mode .jcov-delta-up {
    color: #4ade80;
}
#jcov-root .jcov-pin-btn {
    background: transparent;
    border: none;
    border-radius: 3px;
    outline: none;
    width: 20px;
    height: 20px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 0;
    color: var(--jcov-muted);
    cursor: pointer;
    opacity: 0;
    flex-shrink: 0;
}
#jcov-root .jcov-row:hover .jcov-pin-btn,
#jcov-root .jcov-pin-btn:focus {
    opacity: 0.65;
}
#jcov-root .jcov-pin-btn:hover {
    background: transparent;
    border: none;
    opacity: 1;
    color: var(--jcov-fg);
}
#jcov-root .jcov-pin-btn.is-pinned {
    opacity: 0.95;
    color: var(--jcov-accent);
}
.jcov-bars {
    display: flex;
    flex-direction: column;
    gap: 4px;
}
.jcov-barrow {
    display: flex;
    align-items: center;
    gap: 8px;
}
.jcov-barlabel {
    font-size: 12px;
    color: var(--jcov-muted);
    width: 64px;
    flex-shrink: 0;
}
.jcov-track {
    position: relative;
    flex: 1;
    height: 6px;
    border-radius: 3px;
    background: rgba(0, 0, 0, 0.11);
    overflow: hidden;
}
.nightMode .jcov-track,
.night_mode .jcov-track,
:root.night-mode .jcov-track {
    background: rgba(255, 255, 255, 0.13);
}
.jcov-track-sub {
    height: 5px;
    border-radius: 2.5px;
}
.jcov-bar-young {
    position: absolute;
    left: 0;
    top: 0;
    bottom: 0;
    background: rgba(147, 51, 234, 0.36);
}
.jcov-bar-mature {
    position: absolute;
    left: 0;
    top: 0;
    bottom: 0;
    background: #9333ea;
}
.nightMode .jcov-bar-young,
.night_mode .jcov-bar-young,
:root.night-mode .jcov-bar-young {
    background: rgba(168, 85, 247, 0.38);
}
.nightMode .jcov-bar-mature,
.night_mode .jcov-bar-mature,
:root.night-mode .jcov-bar-mature {
    background: #a855f7;
}
.jcov-bar-sent-i1 {
    position: absolute;
    left: 0;
    top: 0;
    bottom: 0;
    background: rgba(34, 197, 94, 0.45);
}
.jcov-bar-sent {
    position: absolute;
    left: 0;
    top: 0;
    bottom: 0;
    background: #22c55e;
}
.jcov-pct {
    font-size: 13px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    width: 48px;
    text-align: right;
    flex-shrink: 0;
}
.jcov-pct-sub {
    font-size: 12px;
    font-weight: 500;
    color: var(--jcov-muted);
}
.jcov-empty {
    padding: 14px 12px;
    text-align: center;
    font-size: 13.5px;
    color: var(--jcov-muted);
}
.jcov-setup {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 9px 12px;
    flex-wrap: wrap;
}
.jcov-setup-left {
    display: flex;
    align-items: baseline;
    gap: 10px;
    flex-wrap: wrap;
    min-width: 0;
}
.jcov-setup-text {
    font-size: 13.5px;
    color: var(--jcov-muted);
}
#jcov-root .jcov-btn {
    background: transparent;
    color: var(--jcov-fg);
    border: 1px solid var(--jcov-border);
    border-radius: 4px;
    box-shadow: none;
    outline: none;
    min-width: 0;
    padding: 4px 10px;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
}
#jcov-root .jcov-btn:hover {
    background: var(--jcov-hover-bg);
}
.jcov-more-bar {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 16px;
    border-top: 1px solid var(--jcov-border-soft);
}
#jcov-root .jcov-more {
    display: inline-block;
    background: transparent;
    border: none;
    border-radius: 0;
    outline: none;
    padding: 7px 10px;
    font-size: 13px;
    color: var(--jcov-muted);
    cursor: pointer;
    text-align: center;
}
#jcov-root .jcov-more:hover {
    border: none;
    padding: 7px 10px;
    background: transparent;
    color: var(--jcov-fg);
    text-decoration: underline;
}
#jcov-root .jcov-more.is-busy {
    opacity: 0.5;
    cursor: default;
    text-decoration: none;
}
.jcov-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 6px 12px;
    border-top: 1px solid var(--jcov-border-soft);
    font-size: 12px;
    color: var(--jcov-muted);
}
.jcov-err {
    color: var(--jcov-err);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}
#jcov-root .jcov-link,
#jcov-root .jcov-link:visited {
    color: inherit;
    font-size: inherit;
    text-decoration: none;
    cursor: pointer;
    flex-shrink: 0;
    background: transparent;
    border: none;
    border-radius: 0;
    padding: 0;
}
#jcov-root .jcov-link:hover {
    text-decoration: underline;
    color: var(--jcov-fg);
    background: transparent;
    border: none;
    padding: 0;
}
#jcov-root button:focus-visible,
#jcov-root a:focus-visible {
    outline: 1px solid var(--jcov-accent);
    outline-offset: 1px;
}
</style>"""


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def ordered_decks(decks: list[MediaDeck], pinned_deck_ids: list[int]) -> list[MediaDeck]:
    """Places pinned decks first while keeping the existing order within pinned and unpinned groups."""
    if not pinned_deck_ids:
        return list(decks)
    pinned_set = set(pinned_deck_ids)
    pinned = [d for d in decks if d.deck_id in pinned_set]
    rest = [d for d in decks if d.deck_id not in pinned_set]
    return pinned + rest


def format_relative_time(iso_timestamp: str | None, *, now: float | None = None) -> str:
    ts = parse_iso_timestamp(iso_timestamp)
    if ts is None:
        return "Never updated"
    current = time.time() if now is None else now
    diff = max(0, int(current - ts))
    if diff < 60:
        return "Updated just now"
    minutes = diff // 60
    if minutes < 60:
        return f"Updated {minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"Updated {hours}h ago"
    days = hours // 24
    return f"Updated {days}d ago"


def _row_tooltip(deck: MediaDeck, language: str, anki_name: str | None = None) -> str:
    title = deck.title_for(language)
    lines = [f"{title} ({deck.media_short_label})"]
    if anki_name:
        lines.append(f"Anki deck: {anki_name}")
    lines.append("Click to open on jiten.moe")
    return "\n".join(lines)


def _bar_tooltip(mature: float, young: float, total: float) -> str:
    return f"Mature {mature:.1f}% · Young {young:.1f}% · Total {total:.1f}%"


def _known_tooltip(known: KnownWordAmounts) -> str:
    total_mastered = known.mastered + known.word_set_mastered
    if known.word_set_mastered > 0:
        mastered_line = (
            f"Mastered: {total_mastered:,} "
            f"({known.mastered:,} cards, {known.word_set_mastered:,} from word sets)"
        )
    else:
        mastered_line = f"Mastered: {known.mastered:,} ({known.mastered_form:,} forms)"
    lines = [
        f"Mature: {known.mature:,} ({known.mature_form:,} forms)",
        f"Young: {known.young:,} ({known.young_form:,} forms)",
        mastered_line,
    ]
    return "\n".join(lines)


def format_pct_delta(value: float) -> str:
    """Formats a coverage change, keeping two decimals for tiny daily moves under 0.1%."""
    sign = "+" if value > 0 else ""
    if abs(value) < 0.1:
        return f"{sign}{value:.2f}%"
    return f"{sign}{value:.1f}%"


def _render_known_strip(
    known: KnownWordAmounts,
    daily_delta: int | None,
    week_delta: int | None,
    show_delta: bool,
    week_days: int = 7,
) -> str:
    delta_parts: list[str] = []
    if show_delta:
        if daily_delta is not None and daily_delta > 0:
            delta_parts.append(f'<span class="jcov-delta jcov-delta-up" title="Today">+{daily_delta:,}</span>')
        if week_delta is not None and week_delta > 0 and week_delta != daily_delta:
            delta_parts.append(
                f'<span class="jcov-delta-week jcov-delta-up">+{week_delta:,} {week_days}d</span>'
            )
    delta_html = f'<span class="jcov-deltas">{"".join(delta_parts)}</span>' if delta_parts else ""
    tip = _esc(_known_tooltip(known))
    return (
        f'<div class="jcov-known" title="{tip}">'
        '<span class="jcov-known-head">'
        f'<span class="jcov-known-total">{known.total_known:,} known</span>'
        f"{delta_html}"
        "</span>"
        '<span class="jcov-known-breakdown">'
        f"<span>{known.mature:,} mature</span>"
        '<span class="jcov-sep">·</span>'
        f"<span>{known.young:,} young</span>"
        '<span class="jcov-sep">·</span>'
        f"<span>{known.mastered + known.word_set_mastered:,} mastered</span>"
        "</span>"
        "</div>"
    )


def _render_deck_row(
    deck: MediaDeck,
    cov: CoverageSettings,
    title_language: str,
    week_delta: float | None,
    thumb_uri: str | None,
    is_pinned: bool,
    show_labels: bool,
    anki_name: str | None = None,
    update_label: str | None = None,
    week_days: int = 7,
) -> str:
    deck_id = int(deck.deck_id)
    title = _esc(deck.title_for(title_language))
    media_type = _esc(deck.media_short_label)
    row_tip = _esc(_row_tooltip(deck, title_language, anki_name=anki_name))

    thumb_html = ""
    if cov.show_thumbnails:
        if thumb_uri and thumb_uri.startswith("data:image/"):
            thumb_html = f'<img class="jcov-thumb" src="{_esc(thumb_uri)}" alt="" />'
        else:
            initial = _esc((deck.media_short_label[:1] or "M").upper())
            thumb_html = f'<span class="jcov-thumb-ph">{initial}</span>'

    delta_html = ""
    if cov.show_daily_delta and week_delta is not None and week_delta >= 0.01:
        suffix = f" {week_days}d" if week_days > 0 else ""
        title_attr = ' title="Today"' if week_days <= 0 else ""
        delta_html = (
            '<span class="jcov-deltas">'
            f'<span class="jcov-delta-week jcov-delta-up"{title_attr}>{format_pct_delta(week_delta)}{suffix}</span>'
            "</span>"
        )

    pin_cls = "jcov-pin-btn is-pinned" if is_pinned else "jcov-pin-btn"
    pin_tip = "Unpin" if is_pinned else "Pin to top"
    pin_icon = _ICON_PIN_FILLED if is_pinned else _ICON_PIN_OUTLINE

    mature_w = max(0.0, min(100.0, deck.coverage))
    total_w = max(mature_w, min(100.0, deck.total_coverage))
    bar_tip = _esc(_bar_tooltip(deck.coverage, deck.young_coverage, total_w))

    has_unique = cov.show_unique_coverage
    has_sentences = cov.show_sentence_stats and deck.readable_sentences is not None

    bar_rows: list[str] = []
    cov_label = '<span class="jcov-barlabel">Coverage</span>' if show_labels else ""
    bar_rows.append(
        f'<div class="jcov-barrow" title="{bar_tip}">'
        f"{cov_label}"
        '<div class="jcov-track">'
        f'<div class="jcov-bar-young" style="width:{total_w:.1f}%"></div>'
        f'<div class="jcov-bar-mature" style="width:{mature_w:.1f}%"></div>'
        "</div>"
        f'<span class="jcov-pct">{total_w:.1f}%</span>'
        "</div>"
    )
    if has_unique:
        u_mature = max(0.0, min(100.0, deck.unique_coverage))
        u_total = max(u_mature, min(100.0, deck.total_unique_coverage))
        u_tip = _esc(_bar_tooltip(deck.unique_coverage, deck.young_unique_coverage, u_total))
        bar_rows.append(
            f'<div class="jcov-barrow" title="{u_tip}">'
            '<span class="jcov-barlabel">Unique</span>'
            '<div class="jcov-track jcov-track-sub">'
            f'<div class="jcov-bar-young" style="width:{u_total:.1f}%"></div>'
            f'<div class="jcov-bar-mature" style="width:{u_mature:.1f}%"></div>'
            "</div>"
            f'<span class="jcov-pct jcov-pct-sub">{u_total:.1f}%</span>'
            "</div>"
        )
    if has_sentences and deck.readable_sentences is not None:
        readable = max(0.0, min(100.0, deck.readable_sentences))
        with_one = max(readable, min(100.0, readable + max(0.0, deck.i_plus_one_sentences or 0.0)))
        s_tip = _esc(f"{int(readable)}% readable · {int(with_one)}% with at most 1 unknown")
        bar_rows.append(
            f'<div class="jcov-barrow" title="{s_tip}">'
            '<span class="jcov-barlabel">Sentences</span>'
            '<div class="jcov-track jcov-track-sub">'
            f'<div class="jcov-bar-sent-i1" style="width:{with_one:.1f}%"></div>'
            f'<div class="jcov-bar-sent" style="width:{readable:.1f}%"></div>'
            "</div>"
            f'<span class="jcov-pct jcov-pct-sub">{int(readable)}%</span>'
            "</div>"
        )

    update_btn_html = ""
    if update_label:
        update_tip = f"Update available ({update_label})"
        update_btn_html = (
            f'<button type="button" class="jcov-update-btn" title="{_esc(update_tip)}" '
            f"onclick=\"event.stopPropagation();pycmd('jiten_cov:update:{deck_id}')\">Update</button>"
        )

    return (
        f'<div class="jcov-row" role="button" tabindex="0" title="{row_tip}" '
        f"onclick=\"pycmd('jiten_cov:open:{deck_id}')\" "
        f"onkeydown=\"if(event.target.closest('button,a'))return;if(event.key==='Enter'||event.key===' '){{event.preventDefault();pycmd('jiten_cov:open:{deck_id}');}}\">"
        f"{thumb_html}"
        '<div class="jcov-row-main">'
        '<div class="jcov-row-top">'
        '<div class="jcov-row-left">'
        f'<span class="jcov-deck-title">{title}</span>'
        f'<span class="jcov-type">{media_type}</span>'
        f"{delta_html}"
        "</div>"
        '<div class="jcov-row-right">'
        f"{update_btn_html}"
        f'<button type="button" class="{pin_cls}" title="{_esc(pin_tip)}" '
        f"onclick=\"event.stopPropagation();pycmd('jiten_cov:pin:{deck_id}')\">{pin_icon}</button>"
        "</div>"
        "</div>"
        f'<div class="jcov-bars">{"".join(bar_rows)}</div>'
        "</div>"
        "</div>"
    )


def render_widget_inner(
    settings: Settings,
    cache: ProfileCache,
    *,
    active_tab: str,
    expanded: bool = False,
    visible_limit: int | None = None,
    loading: bool = False,
    loading_more: bool = False,
    cover_uri_for: Callable[[str], str | None] | None = None,
    has_in_anki: bool = False,
    anki_names: dict[int, str] | None = None,
    update_labels: dict[int, str] | None = None,
    now: float | None = None,
    today: str | None = None,
) -> str:
    """Builds the inner panel HTML placed inside #jcov-root for both full renders and in-place updates."""
    cov = settings.coverage
    width_key = normalize_width(getattr(cov, "width", DEFAULT_WIDTH))
    panel_cls = f"jcov-panel jcov-w-{width_key}"
    if not settings.api_key:
        return (
            f'<div class="{panel_cls}"><div class="jcov-setup">'
            '<div class="jcov-setup-left">'
            "<strong>Jiten Coverage</strong>"
            '<span class="jcov-setup-text">Add your Jiten API key to show media coverage here.</span>'
            "</div>"
            "<button type=\"button\" class=\"jcov-btn\" onclick=\"pycmd('jiten_cov:settings')\">"
            "Set up"
            "</button>"
            "</div></div>"
        )

    chev = _ICON_CHEV_RIGHT if cov.collapsed else _ICON_CHEV_DOWN
    collapse_tip = "Expand Jiten Coverage" if cov.collapsed else "Collapse Jiten Coverage"

    tabs_html = ""
    visible_tab_count = 0
    if not cov.collapsed:
        enabled_set = set(cov.enabled_tabs)
        visible_tab_items = [
            (key, label)
            for key, label in TAB_LABELS
            if key in enabled_set and (key != "in_anki" or has_in_anki)
        ]
        if not visible_tab_items:
            visible_tab_items = [(key, label) for key, label in TAB_LABELS if key in enabled_set]
        visible_tab_count = len(visible_tab_items)
        if visible_tab_count >= 6:
            panel_cls += " jcov-many-tabs jcov-tabs-stacked"
        elif visible_tab_count == 5:
            panel_cls += " jcov-many-tabs"
            if width_key == "narrow":
                panel_cls += " jcov-tabs-stacked"
        elif visible_tab_count == 4:
            panel_cls += " jcov-four-tabs"
        elif visible_tab_count == 3:
            panel_cls += " jcov-three-tabs"
        tab_buttons = []
        has_in_anki_updates = bool(update_labels)
        for key, label in visible_tab_items:
            active_cls = " is-active" if key == active_tab else ""
            esc_label = _esc(label)
            dot_html = ""
            tab_tip_attr = ""
            if key == "in_anki" and has_in_anki_updates and active_tab != "in_anki":
                cnt = len(update_labels or {})
                noun = "deck update" if cnt == 1 else "deck updates"
                dot_html = '<span class="jcov-tab-dot" aria-hidden="true"></span>'
                tab_tip_attr = f' title="{cnt} {noun} available"'
            tab_buttons.append(
                f'<button type="button" class="jcov-tab{active_cls}" data-label="{esc_label}"{tab_tip_attr} '
                f"onclick=\"pycmd('jiten_cov:tab:{key}')\">{esc_label}{dot_html}</button>"
            )
        tabs_html = f'<div class="jcov-tabs">{"".join(tab_buttons)}</div>'

    sort_html = ""
    if not cov.collapsed:
        sort_label = dict(SORT_LABELS).get(cov.sort_by, "Coverage")
        is_asc = cov.effective_sort_order == "asc"
        order_icon = _ICON_ARROW_UP if is_asc else _ICON_ARROW_DOWN
        order_tip = "Ascending" if is_asc else "Descending"
        menu_items = []
        for key, label in SORT_LABELS:
            active = key == cov.sort_by
            cls = "jcov-sort-item is-active" if active else "jcov-sort-item"
            check = f'<span class="jcov-sort-check">{_ICON_CHECK}</span>' if active else ""
            menu_items.append(
                f'<button type="button" class="{cls}" '
                "onclick=\"event.stopPropagation();"
                "var w=this.closest('.jcov-sort-wrap');if(w)w.classList.remove('is-open');"
                f"pycmd('jiten_cov:sort:{key}')\">"
                f"<span>{_esc(label)}</span>{check}</button>"
            )
        toggle_menu_js = (
            "event.stopPropagation();"
            "var w=this.closest('.jcov-sort-wrap');"
            "if(w){w.classList.toggle('is-open');}"
            "if(!window.__jcovMenuBound){window.__jcovMenuBound=true;"
            "document.addEventListener('click',function(){"
            "var m=document.querySelector('#jcov-root .jcov-sort-wrap.is-open');if(m)m.classList.remove('is-open');"
            "});"
            "document.addEventListener('keydown',function(e){"
            "if(e.key==='Escape'){var m=document.querySelector('#jcov-root .jcov-sort-wrap.is-open');if(m)m.classList.remove('is-open');}"
            "});}"
        )
        sort_html = (
            '<div class="jcov-sort-wrap">'
            f'<button type="button" class="jcov-sort-btn" title="Change sort order" onclick="{toggle_menu_js}">'
            f"<span>{_esc(sort_label)}</span>"
            f"{_ICON_CHEV_DOWN}"
            "</button>"
            f'<div class="jcov-sort-menu" role="menu">{"".join(menu_items)}</div>'
            "</div>"
            f'<button type="button" class="jcov-icon-btn" title="{_esc(order_tip)}" '
            f"onclick=\"pycmd('jiten_cov:toggle_sort_order')\">{order_icon}</button>"
        )

    collapsed_meta = ""
    if cov.collapsed and cache.known_words is not None and cov.show_known_words:
        collapsed_meta = f'<span class="jcov-collapsed-meta">{cache.known_words.total_known:,} known</span>'

    busy_cls = " is-busy" if loading else ""
    refresh_tip = "Refreshing Jiten coverage…" if loading else "Refresh Jiten coverage"

    width_btn_html = ""
    if not cov.collapsed:
        width_tip = f"Width: {WIDTH_LABELS[width_key]}"
        width_btn_html = (
            f'<button type="button" class="jcov-icon-btn" title="{_esc(width_tip)}" '
            f"onclick=\"pycmd('jiten_cov:cycle_width')\">{_ICON_WIDTH}</button>"
        )

    header_html = (
        '<div class="jcov-head">'
        f'<button type="button" class="jcov-title-btn" title="{_esc(collapse_tip)}" '
        "onclick=\"pycmd('jiten_cov:toggle_collapse')\">"
        f'<span class="jcov-chev">{chev}</span>'
        "<span>Jiten Coverage</span>"
        "</button>"
        f"{tabs_html}"
        '<div class="jcov-actions">'
        f"{collapsed_meta}"
        f"{sort_html}"
        f"{width_btn_html}"
        f'<button type="button" class="jcov-icon-btn{busy_cls}" title="{_esc(refresh_tip)}" '
        f"onclick=\"pycmd('jiten_cov:refresh')\">{_ICON_REFRESH}</button>"
        '<button type="button" class="jcov-icon-btn" title="Jiten Coverage settings" '
        f"onclick=\"pycmd('jiten_cov:settings')\">{_ICON_SETTINGS}</button>"
        "</div>"
        "</div>"
    )

    if cov.collapsed:
        return f'<div class="{panel_cls}">{header_html}</div>'

    known_html = ""
    if cov.show_known_words and cache.known_words is not None:
        known_week = cache.known_week_delta_with_days(today=today)
        known_html = _render_known_strip(
            cache.known_words,
            cache.known_delta(today=today),
            known_week[0] if known_week is not None else None,
            cov.show_daily_delta,
            week_days=known_week[1] if known_week is not None else 7,
        )

    tab_cache = cache.tabs.get(active_tab)
    if tab_cache is None:
        if loading:
            body_inner = '<div class="jcov-empty">Loading Jiten coverage…</div>'
        elif cache.last_error is not None:
            body_inner = f'<div class="jcov-empty jcov-err">{_esc(cache.last_error.message)}</div>'
        else:
            body_inner = '<div class="jcov-empty">No coverage loaded yet. Click Refresh to load.</div>'
    elif not tab_cache.decks:
        empty_labels = {
            "in_anki": "No Jiten decks in Anki yet. Use Jiten Import to import or link one.",
            "ongoing": "No ongoing decks on Jiten yet. Mark titles as Ongoing on jiten.moe or switch lists above.",
            "planning": "No planning decks on Jiten yet.",
            "paused": "No paused decks on Jiten yet.",
            "completed": "No completed decks on Jiten yet.",
            "favourites": "No favourite decks on Jiten yet.",
        }
        body_inner = f'<div class="jcov-empty">{_esc(empty_labels.get(active_tab, "No decks found."))}</div>'
    else:
        sorted_decks = ordered_decks(tab_cache.decks, cov.pinned_deck_ids)
        pinned_set = set(cov.pinned_deck_ids)
        if visible_limit is not None:
            shown_limit = max(cov.max_decks, int(visible_limit))
        elif expanded:
            shown_limit = len(sorted_decks)
        else:
            shown_limit = cov.max_decks
        visible = sorted_decks[:shown_limit]
        show_labels = cov.show_unique_coverage or (
            cov.show_sentence_stats and any(d.readable_sentences is not None for d in visible)
        )
        rows = []
        for deck in visible:
            thumb_uri = cover_uri_for(deck.cover_name) if (cov.show_thumbnails and cover_uri_for) else None
            deck_week = cache.deck_week_delta_with_days(deck, today=today)
            if deck_week is not None:
                week_delta, week_days = deck_week
            else:
                week_delta = cache.deck_delta(deck, today=today)
                week_days = 0
            rows.append(
                _render_deck_row(
                    deck,
                    cov,
                    settings.title_language,
                    week_delta,
                    thumb_uri,
                    deck.deck_id in pinned_set,
                    show_labels,
                    anki_name=(anki_names.get(deck.deck_id) if (anki_names and active_tab == "in_anki") else None),
                    update_label=(update_labels.get(deck.deck_id) if (update_labels and active_tab == "in_anki") else None),
                    week_days=week_days,
                )
            )
        more_buttons: list[str] = []
        shown_count = len(visible)
        total_count = max(len(sorted_decks), int(tab_cache.total_items or 0))
        hidden_cached = len(sorted_decks) - shown_count
        if hidden_cached > 0:
            if not tab_cache.has_more and hidden_cached <= 10:
                label = f"Show all {total_count}"
            else:
                label = f"Show more ({shown_count} of {total_count})"
            more_buttons.append(
                f'<button type="button" class="jcov-more" '
                f"onclick=\"pycmd('jiten_cov:show_more')\">{_esc(label)}</button>"
            )
        elif tab_cache.has_more:
            if loading_more:
                more_buttons.append('<button type="button" class="jcov-more is-busy">Loading more…</button>')
            else:
                label = f"Load more ({shown_count} of {total_count})"
                more_buttons.append(
                    f'<button type="button" class="jcov-more" '
                    f"onclick=\"pycmd('jiten_cov:load_more')\">{_esc(label)}</button>"
                )
        if shown_count > cov.max_decks:
            more_buttons.append(
                '<button type="button" class="jcov-more" '
                "onclick=\"pycmd('jiten_cov:show_fewer')\">Show fewer</button>"
            )
        if more_buttons:
            rows.append(f'<div class="jcov-more-bar">{"".join(more_buttons)}</div>')
        body_inner = "".join(rows)

    body_html = f'<div class="jcov-body">{body_inner}</div>'

    if loading:
        footer_left = "<span>Refreshing…</span>"
    elif cache.last_error is not None and tab_cache is not None:
        err_text = _esc(cache.last_error.message)
        rel = _esc(format_relative_time(cache.last_updated_at(active_tab), now=now))
        footer_left = f'<span class="jcov-err" title="{err_text}">{rel} · {err_text}</span>'
    else:
        rel = _esc(format_relative_time(cache.last_updated_at(active_tab), now=now))
        footer_left = f"<span>{rel}</span>"

    update_all_html = ""
    if active_tab == "in_anki" and update_labels and len(update_labels) >= 2:
        cnt = len(update_labels)
        update_all_html = (
            f'<button type="button" class="jcov-update-btn" title="Review and update all {cnt} decks" '
            f"onclick=\"pycmd('jiten_cov:update_all')\">Update all ({cnt})</button>"
            '<span class="jcov-sep">·</span>'
        )

    footer_html = (
        '<div class="jcov-footer">'
        f"{footer_left}"
        '<div class="jcov-footer-right">'
        f"{update_all_html}"
        "<a href=\"#\" class=\"jcov-link\" "
        "onclick=\"event.preventDefault();pycmd('jiten_cov:open_site')\">"
        "jiten.moe ↗"
        "</a>"
        "</div>"
        "</div>"
    )

    return f'<div class="{panel_cls}">{header_html}{known_html}{body_html}{footer_html}</div>'


def render_widget(
    settings: Settings,
    cache: ProfileCache,
    *,
    active_tab: str,
    expanded: bool = False,
    visible_limit: int | None = None,
    loading: bool = False,
    loading_more: bool = False,
    cover_uri_for: Callable[[str], str | None] | None = None,
    has_in_anki: bool = False,
    anki_names: dict[int, str] | None = None,
    update_labels: dict[int, str] | None = None,
    now: float | None = None,
    today: str | None = None,
) -> str:
    """Builds the full HTML + scoped CSS for the Deck Browser widget."""
    inner = render_widget_inner(
        settings,
        cache,
        active_tab=active_tab,
        expanded=expanded,
        visible_limit=visible_limit,
        loading=loading,
        loading_more=loading_more,
        cover_uri_for=cover_uri_for,
        has_in_anki=has_in_anki,
        anki_names=anki_names,
        update_labels=update_labels,
        now=now,
        today=today,
    )
    return _STYLE + f'<div id="jcov-root" class="jcov-wrap">{inner}</div>'


_SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>.*?</script\s*>", re.IGNORECASE | re.DOTALL)
_STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>.*?</style\s*>", re.IGNORECASE | re.DOTALL)
_COMMENT_BLOCK_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TOKEN_RE = re.compile(
    r"<!--.*?-->"
    r"|<script\b[^>]*>.*?</script\s*>"
    r"|<style\b[^>]*>.*?</style\s*>"
    r"|<div\b[^>]*>"
    r"|</div\s*>",
    re.IGNORECASE | re.DOTALL,
)
_DIV_ID_RE = re.compile(r"(?<![-\w])id\s*=", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def _has_visible_text(fragment: str) -> bool:
    cleaned = _COMMENT_BLOCK_RE.sub("", _SCRIPT_BLOCK_RE.sub("", _STYLE_BLOCK_RE.sub("", fragment)))
    return bool(_TAG_RE.sub("", cleaned).strip())


def place_in_stats(stats_html: str, widget_html: str, position: str) -> str:
    """Places the widget inside content.stats without moving it above the Studied today line."""
    if position == "above":
        div_depth = 0
        for match in _TOKEN_RE.finditer(stats_html):
            token = match.group(0)
            lower = token.lstrip().lower()
            if lower.startswith("<!--") or lower.startswith("<script"):
                continue
            if lower.startswith("</div"):
                div_depth = max(0, div_depth - 1)
                continue
            if div_depth == 0:
                idx = match.start()
                if lower.startswith("<style") or (lower.startswith("<div") and _DIV_ID_RE.search(token)):
                    if _has_visible_text(stats_html[:idx]):
                        return stats_html[:idx] + widget_html + stats_html[idx:]
            if lower.startswith("<div"):
                div_depth += 1
    return stats_html + widget_html
