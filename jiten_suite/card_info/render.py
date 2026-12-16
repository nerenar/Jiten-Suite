"""Pure HTML/CSS renderer for the Jiten Card Info answer-side footer and drawer."""

from __future__ import annotations

import html
import re

from ..client import (
    KNOWN_STATE_LABELS,
    MEDIA_TYPE_SHORT_LABELS,
    CustomExampleSentence,
    ExampleSentence,
    WordFrequencyRanks,
)
from ..settings import DEFAULT_MEDIA_RANK_ORDER

_MASK_RE = re.compile(
    r"<script\b[^>]*>.*?</script\s*>|<style\b[^>]*>.*?</style\s*>|<!--.*?-->",
    re.IGNORECASE | re.DOTALL,
)
_LAPIS_RE = re.compile(r"""<div\b[^>]*\bid\s*=\s*["']lapis["']""", re.IGNORECASE)
_MAIN_CLOSE_RE = re.compile(r"</main\s*>", re.IGNORECASE)
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")

_ICON_SPEAKER = (
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" '
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M2.5 6v4h3l3.5 3V3L5.5 6h-3z"/>'
    '<path d="M11.5 5.5a3.5 3.5 0 0 1 0 5"/>'
    '<path d="M13.5 3.8a6 6 0 0 1 0 8.4"/>'
    "</svg>"
)
_ICON_STOP = (
    '<svg viewBox="0 0 16 16" width="14" height="14" fill="currentColor" aria-hidden="true">'
    '<rect x="3.5" y="3.5" width="9" height="9" rx="1.5"/>'
    "</svg>"
)
_ICON_SETTINGS = (
    '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" '
    'stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<circle cx="8" cy="8" r="2.1"/>'
    '<path d="M6.75 3.78L6.85 1.81L9.15 1.81L9.25 3.78L11.03 4.81L12.79 3.91L13.94 5.90'
    'L12.28 6.97L12.28 9.03L13.94 10.10L12.79 12.09L11.03 11.19L9.25 12.22L9.15 14.19'
    'L6.85 14.19L6.75 12.22L4.97 11.19L3.21 12.09L2.06 10.10L3.72 9.03L3.72 6.97'
    'L2.06 5.90L3.21 3.91L4.97 4.81Z"/>'
    "</svg>"
)
_ICON_STAR_OUTLINE = (
    '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" '
    'stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M8 1.9l1.85 3.75 4.15.6-3 2.92.71 4.13L8 11.35l-3.71 1.95.71-4.13-3-2.92 4.15-.6L8 1.9z"/>'
    "</svg>"
)
_ICON_STAR_FILLED = (
    '<svg viewBox="0 0 16 16" width="15" height="15" fill="currentColor" stroke="currentColor" '
    'stroke-width="1.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M8 1.9l1.85 3.75 4.15.6-3 2.92.71 4.13L8 11.35l-3.71 1.95.71-4.13-3-2.92 4.15-.6L8 1.9z"/>'
    "</svg>"
)
_ICON_SLIDERS = (
    '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" '
    'stroke-width="1.4" stroke-linecap="round" aria-hidden="true">'
    '<line x1="2.5" y1="4.5" x2="13.5" y2="4.5"/>'
    '<circle cx="5.5" cy="4.5" r="1.5" fill="currentColor"/>'
    '<line x1="2.5" y1="11.5" x2="13.5" y2="11.5"/>'
    '<circle cx="10.5" cy="11.5" r="1.5" fill="currentColor"/>'
    "</svg>"
)

_STYLE = """<style id="jiten-card-info-style">
#jci-root {
    --jci-bg: rgba(0, 0, 0, 0.035);
    --jci-border: rgba(0, 0, 0, 0.11);
    --jci-divider: rgba(0, 0, 0, 0.08);
    --jci-fg: #1f2328;
    --jci-fg-muted: #57606a;
    --jci-link: #1d4ed8;
    --jci-hover-bg: rgba(0, 0, 0, 0.06);
    --jci-hl: #7e22ce;
    --jci-fav: #d97706;
    --jci-err: #b91c1c;
    --jci-st-new-bg: rgba(0, 0, 0, 0.06);
    --jci-st-new-fg: #57606a;
    --jci-st-young-bg: rgba(217, 119, 6, 0.14);
    --jci-st-young-fg: #92400e;
    --jci-st-mature-bg: rgba(22, 163, 74, 0.14);
    --jci-st-mature-fg: #166534;
    --jci-st-mastered-bg: rgba(37, 99, 235, 0.14);
    --jci-st-mastered-fg: #1e40af;
    --jci-st-due-bg: rgba(234, 88, 12, 0.14);
    --jci-st-due-fg: #9a3412;
    --jci-st-muted-bg: rgba(0, 0, 0, 0.06);
    --jci-st-muted-fg: #6b7280;

    width: 100%;
    max-width: 720px;
    margin: 16px auto 8px auto;
    padding: 0 8px;
    direction: ltr;
    writing-mode: horizontal-tb;
    text-align: left;
    font-family: var(--font-sans, inherit);
    box-sizing: border-box;
    font-size: 16px;
    line-height: 1.55;
    color: var(--jci-fg);
}
.nightMode #jci-root,
.night_mode #jci-root,
:root.night-mode #jci-root {
    --jci-bg: rgba(0, 0, 0, 0.14);
    --jci-border: rgba(255, 255, 255, 0.08);
    --jci-divider: rgba(255, 255, 255, 0.08);
    --jci-fg: #ececef;
    --jci-fg-muted: #b4b8c2;
    --jci-link: #7cc4fa;
    --jci-hover-bg: rgba(255, 255, 255, 0.08);
    --jci-hl: #c084fc;
    --jci-fav: #fbbf24;
    --jci-err: #f87171;
    --jci-st-new-bg: rgba(255, 255, 255, 0.09);
    --jci-st-new-fg: #c8ccd6;
    --jci-st-young-bg: rgba(251, 191, 36, 0.16);
    --jci-st-young-fg: #fcd34d;
    --jci-st-mature-bg: rgba(74, 222, 128, 0.16);
    --jci-st-mature-fg: #86efac;
    --jci-st-mastered-bg: rgba(96, 165, 250, 0.18);
    --jci-st-mastered-fg: #93c5fd;
    --jci-st-due-bg: rgba(251, 146, 60, 0.18);
    --jci-st-due-fg: #fdba74;
    --jci-st-muted-bg: rgba(255, 255, 255, 0.08);
    --jci-st-muted-fg: #9ca3af;
}
#lapis main #jci-root {
    max-width: 100%;
    padding: 0;
    margin: 14px auto 8px auto;
}
#lapis main #jci-root .jci-card {
    background: var(--bg-elevated, var(--jci-bg));
    border-color: transparent;
}
#jci-root .jci-card {
    background: var(--jci-bg);
    border: 1px solid var(--jci-border);
    border-radius: 5px;
    color: var(--jci-fg);
}
#jci-root button {
    box-shadow: none;
    background-image: none;
    min-width: 0;
    margin: 0;
    font-family: inherit;
    box-sizing: border-box;
}
#jci-root button:hover,
#jci-root button:active,
#jci-root button:focus {
    box-shadow: none;
    background-image: none;
}
#jci-root .jci-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 10px;
    padding: 10px 14px;
}
#jci-root .jci-bar-left {
    display: inline-flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
    min-width: 0;
}
#jci-root .jci-bar-right {
    display: inline-flex;
    align-items: center;
    gap: 8px;
}
#jci-root svg {
    display: block;
}
#jci-root .jci-title {
    display: inline-flex;
    align-items: center;
    height: 28px;
    padding: 0 4px;
    color: var(--jci-fg);
    font-size: 15.5px;
    font-weight: 600;
    line-height: 1;
}
#jci-root .jci-toggle-btn {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    height: 28px;
    background: transparent;
    border: none;
    border-radius: 4px;
    outline: none;
    padding: 0 4px;
    color: var(--jci-fg);
    font-size: 15.5px;
    font-weight: 600;
    line-height: 1;
    cursor: pointer;
}
#jci-root .jci-toggle-btn:hover {
    background: var(--jci-hover-bg);
}
#jci-root .jci-audio-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 28px;
    height: 28px;
    padding: 0;
    background: transparent;
    border: none;
    border-radius: 4px;
    outline: none;
    color: var(--jci-fg-muted);
    font-size: 14px;
    line-height: 1;
    cursor: pointer;
    flex-shrink: 0;
}
#jci-root .jci-audio-btn:hover {
    background: var(--jci-hover-bg);
    color: var(--jci-fg);
}
#jci-root .jci-audio-btn:disabled {
    opacity: 0.5;
    cursor: default;
}
#jci-root .jci-ext-btn {
    display: inline-flex;
    align-items: center;
    height: 28px;
    background: transparent;
    border: none;
    border-radius: 4px;
    outline: none;
    padding: 0 5px;
    color: var(--jci-fg-muted);
    font-size: 14px;
    font-weight: 500;
    line-height: 1;
    cursor: pointer;
    text-decoration: none;
}
#jci-root .jci-ext-btn:hover {
    color: var(--jci-fg);
    text-decoration: underline;
    background: transparent;
}
#jci-root .jci-body {
    border-top: 1px solid var(--jci-divider);
    padding: 10px 16px 12px 16px;
}
#jci-root .jci-ranks {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
    font-size: 14.5px;
    color: var(--jci-fg-muted);
    padding-bottom: 10px;
}
#jci-root .jci-ranks.jci-ranks-only {
    padding-bottom: 0;
}
#jci-root .jci-rank-items {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 12px;
    flex: 1;
    min-width: 0;
}
#jci-root .jci-rank-items > span {
    white-space: nowrap;
    font-weight: 500;
    color: var(--jci-fg);
}
#jci-root .jci-ranks-right {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
    margin-left: auto;
}
#jci-root .jci-ranks-right-solo {
    margin-left: 0;
}
#jci-root .jci-ranks-edit-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 22px;
    height: 22px;
    padding: 0;
    border: none;
    border-radius: 4px;
    background: transparent;
    color: var(--jci-fg-muted);
    opacity: 0.72;
    cursor: pointer;
    flex-shrink: 0;
}
#jci-root .jci-ranks-edit-btn:hover {
    opacity: 1;
    color: var(--jci-fg);
    background: var(--jci-hover-bg);
}
#jci-root .jci-status-group {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    flex-shrink: 0;
}
#jci-root .jci-status-group-solo {
    margin-left: 0;
}
#jci-root .jci-status-pill {
    display: inline-flex;
    align-items: center;
    padding: 1px 7px;
    border-radius: 3px;
    font-size: 12.5px;
    font-weight: 600;
    line-height: 1.45;
    background: var(--jci-st-new-bg);
    color: var(--jci-st-new-fg);
}
#jci-root .jci-st-1 {
    background: var(--jci-st-young-bg);
    color: var(--jci-st-young-fg);
}
#jci-root .jci-st-2 {
    background: var(--jci-st-mature-bg);
    color: var(--jci-st-mature-fg);
}
#jci-root .jci-st-4 {
    background: var(--jci-st-due-bg);
    color: var(--jci-st-due-fg);
}
#jci-root .jci-st-5 {
    background: var(--jci-st-mastered-bg);
    color: var(--jci-st-mastered-fg);
}
#jci-root .jci-st-3,
#jci-root .jci-st-6,
#jci-root .jci-st-7 {
    background: var(--jci-st-muted-bg);
    color: var(--jci-st-muted-fg);
}
#jci-root .jci-rank-primary,
#jci-root .jci-rank-list {
    font-weight: 500;
    color: var(--jci-fg);
}
#jci-root .jci-sent-list {
    display: flex;
    flex-direction: column;
}
#jci-root .jci-sent {
    padding: 11px 0;
    border-top: 1px solid var(--jci-divider);
}
#jci-root .jci-sent-list-first .jci-sent:first-child {
    border-top: none;
    padding-top: 2px;
}
#jci-root .jci-sent-row {
    display: flex;
    align-items: flex-start;
    gap: 8px;
}
#jci-root .jci-sent-actions {
    display: inline-flex;
    align-items: center;
    gap: 2px;
    flex-shrink: 0;
    margin-top: 4px;
}
#jci-root .jci-star-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 28px;
    height: 28px;
    padding: 0;
    background: transparent;
    border: none;
    border-radius: 4px;
    outline: none;
    color: var(--jci-fg-muted);
    font-size: 14px;
    line-height: 1;
    cursor: pointer;
    flex-shrink: 0;
}
#jci-root .jci-star-btn:hover {
    background: var(--jci-hover-bg);
    color: var(--jci-fav);
}
#jci-root .jci-star-btn.is-fav {
    color: var(--jci-fav);
}
#jci-root .jci-star-btn:disabled {
    opacity: 0.5;
    cursor: default;
}
#jci-root .jci-sent-text {
    flex: 1;
    min-width: 0;
    font-size: var(--main-def-size, 19px);
    line-height: 1.85;
    color: var(--jci-fg);
    word-break: break-word;
}
#jci-root .jci-sent-text ruby {
    ruby-align: center;
}
#jci-root .jci-sent-text ruby rt {
    display: ruby-text;
    opacity: 1;
    visibility: visible;
    font-size: 0.52em;
    line-height: 1;
    color: var(--jci-fg-muted);
}
#jci-root .jci-hl {
    font-weight: 700;
    color: var(--jci-hl);
}
#jci-root .jci-sent-src {
    margin-top: 5px;
    display: flex;
    align-items: baseline;
    justify-content: flex-end;
    gap: 5px;
    min-width: 0;
    font-size: 13.5px;
    line-height: 1.45;
    color: var(--jci-fg-muted);
    overflow: hidden;
}
#jci-root .jci-src-btn {
    background: transparent;
    border: none;
    border-radius: 0;
    outline: none;
    padding: 0;
    color: var(--jci-link);
    font-size: inherit;
    font-weight: 400;
    cursor: pointer;
    text-decoration: none;
    text-align: left;
    min-width: 0;
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}
#jci-root .jci-src-btn:hover {
    text-decoration: underline;
    background: transparent;
}
#jci-root .jci-src-sep,
#jci-root .jci-src-media {
    color: var(--jci-fg-muted);
    flex-shrink: 0;
    white-space: nowrap;
}
#jci-root .jci-more-row {
    padding-top: 8px;
    border-top: 1px solid var(--jci-divider);
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 10px;
}
#jci-root .jci-more-btn {
    background: transparent;
    border: none;
    border-radius: 4px;
    outline: none;
    padding: 3px 6px;
    font-size: 14px;
    font-weight: 500;
    color: var(--jci-fg-muted);
    cursor: pointer;
}
#jci-root .jci-more-btn:hover {
    color: var(--jci-fg);
    background: var(--jci-hover-bg);
}
#jci-root .jci-more-btn:disabled {
    opacity: 0.5;
    cursor: default;
}
#jci-root .jci-msg {
    font-size: 14.5px;
    color: var(--jci-fg-muted);
}
#jci-root .jci-note {
    font-size: 13px;
    color: var(--jci-fg-muted);
    padding-bottom: 6px;
}
#jci-root .jci-err {
    font-size: 14.5px;
    color: var(--jci-err);
}
</style>"""


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def render_sentence_html(sentence: ExampleSentence, *, show_furigana: bool = True) -> str:
    """Renders an example sentence with safe HTML escaping, target-word bolding, and optional ruby."""
    text = sentence.text or ""
    if not text:
        return ""
    n = len(text)
    hl_start = max(0, min(n, sentence.word_position))
    hl_end = max(hl_start, min(n, hl_start + max(0, sentence.word_length)))

    def _render_plain(start: int, end: int) -> str:
        if start >= end:
            return ""
        if hl_end <= start or hl_start >= end:
            return _esc(text[start:end])
        parts: list[str] = []
        if start < hl_start:
            parts.append(_esc(text[start:hl_start]))
        a = max(start, hl_start)
        b = min(end, hl_end)
        if a < b:
            parts.append(f'<strong class="jci-hl">{_esc(text[a:b])}</strong>')
        if hl_end < end:
            parts.append(_esc(text[hl_end:end]))
        return "".join(parts)

    if not show_furigana or not sentence.furigana:
        return _render_plain(0, n)

    spans = sorted(
        (f for f in sentence.furigana if 0 <= f.position < n and f.length > 0 and f.position + f.length <= n),
        key=lambda f: (f.position, -f.length),
    )
    out: list[str] = []
    cursor = 0
    for span in spans:
        if span.position < cursor:
            continue
        if span.position > cursor:
            out.append(_render_plain(cursor, span.position))
        end = span.position + span.length
        base = _esc(text[span.position:end])
        rt = _esc(span.reading)
        ruby = f"<ruby>{base}<rt>{rt}</rt></ruby>"
        if span.position < hl_end and end > hl_start:
            out.append(f'<strong class="jci-hl">{ruby}</strong>')
        else:
            out.append(ruby)
        cursor = end
    if cursor < n:
        out.append(_render_plain(cursor, n))
    return "".join(out)


def format_favourite_text(sentence: ExampleSentence, fallback_word: str = "") -> str:
    """Formats a corpus ExampleSentence with **word** highlight markers (clamped to 150 chars)."""
    raw = sentence.text or ""
    lead_ws = len(raw) - len(raw.lstrip())
    text = raw.strip()
    if not text:
        return ""
    pos = sentence.word_position - lead_ws
    length = sentence.word_length
    if 0 <= pos < len(text) and length > 0 and pos + length <= len(text):
        start, end = pos, pos + length
    elif fallback_word and fallback_word in text:
        start = text.index(fallback_word)
        end = start + len(fallback_word)
    else:
        return ""

    before = text[:start]
    target = text[start:end]
    after = text[end:]
    marked = f"{before}**{target}**{after}"
    if len(marked) <= 150:
        return marked

    core = f"**{target}**"
    if len(core) > 150:
        return ""
    budget = 150 - len(core)
    left_budget = budget // 2
    right_budget = budget - left_budget
    if len(before) < left_budget:
        right_budget += left_budget - len(before)
        left_budget = len(before)
    elif len(after) < right_budget:
        left_budget += right_budget - len(after)
        right_budget = len(after)
    trim_left = before if len(before) <= left_budget else ("…" + before[-(max(0, left_budget - 1)):] if left_budget > 1 else "")
    trim_right = after if len(after) <= right_budget else (after[:max(0, right_budget - 1)] + "…" if right_budget > 1 else "")
    return f"{trim_left}{core}{trim_right}"


def render_custom_sentence_html(text: str) -> str:
    """Renders a user/favourite sentence with safe HTML escaping and **word** highlighting."""
    if not text:
        return ""
    out: list[str] = []
    cursor = 0
    for match in _BOLD_RE.finditer(text):
        if match.start() > cursor:
            out.append(_esc(text[cursor:match.start()]))
        out.append(f'<strong class="jci-hl">{_esc(match.group(1))}</strong>')
        cursor = match.end()
    if cursor < len(text):
        out.append(_esc(text[cursor:]))
    return "".join(out)


def _render_status_pills_html(known_states: list[int] | None, *, solo: bool = False) -> str:
    if not known_states:
        return ""
    pills: list[str] = []
    for st in known_states:
        label = KNOWN_STATE_LABELS.get(int(st))
        if not label:
            continue
        pills.append(
            f'<span class="jci-status-pill jci-st-{int(st)}" '
            f'title="Jiten word status: {_esc(label)}">{_esc(label)}</span>'
        )
    if not pills:
        return ""
    cls = "jci-status-group jci-status-group-solo" if solo else "jci-status-group"
    return f'<span class="{cls}">{"".join(pills)}</span>'


def _render_rank_items(
    ranks: WordFrequencyRanks,
    *,
    show_overall_rank: bool = True,
    show_custom_lists: bool = True,
    hidden_list_ids: list[int] | set[int] | None = None,
    hidden_media_types: list[int] | set[int] | None = None,
    rank_order: list[str] | None = None,
) -> list[str]:
    overall_html: str | None = None
    if show_overall_rank and ranks.global_rank.rank > 0:
        if ranks.global_rank.amount > 0:
            title = f"Appears in {ranks.global_rank.amount:,} titles on Jiten"
        else:
            title = f"Global frequency rank #{ranks.global_rank.rank:,}"
        overall_html = (
            f'<span class="jci-rank-primary" title="{_esc(title)}">Global #{ranks.global_rank.rank:,}</span>'
        )

    custom_entries: list[tuple[str, str]] = []
    if show_custom_lists:
        hidden_lists = {int(x) for x in (hidden_list_ids or [])}
        seen_list_names: set[str] = set()
        for lst in ranks.lists:
            if lst.name:
                seen_list_names.add(lst.name.lower())
            if lst.list_id in hidden_lists:
                continue
            if lst.name and lst.rank > 0:
                shown = _truncate_title(lst.name, 22)
                tip = f"Custom frequency list: {lst.name} (#{lst.rank:,})"
                key = f"list:{int(lst.list_id)}" if lst.list_id > 0 else f"list:name:{lst.name.lower()}"
                custom_entries.append(
                    (key, f'<span class="jci-rank-list" title="{_esc(tip)}">{_esc(shown)} #{lst.rank:,}</span>')
                )
        if (
            ranks.resolved_list_name
            and ranks.resolved_rank > 0
            and ranks.resolved_list_id not in hidden_lists
            and ranks.resolved_list_name.lower() not in seen_list_names
        ):
            shown = _truncate_title(ranks.resolved_list_name, 22)
            tip = f"Custom frequency list: {ranks.resolved_list_name} (#{ranks.resolved_rank:,})"
            key = f"list:{int(ranks.resolved_list_id)}" if ranks.resolved_list_id > 0 else "list:resolved"
            custom_entries.append(
                (key, f'<span class="jci-rank-list" title="{_esc(tip)}">{_esc(shown)} #{ranks.resolved_rank:,}</span>')
            )

    hidden_media = {int(x) for x in (hidden_media_types or [])}
    media_entries: dict[int, tuple[int, str]] = {}
    for mt, entry in ranks.by_type.items():
        if entry.rank > 0 and mt in MEDIA_TYPE_SHORT_LABELS and mt not in hidden_media:
            label = MEDIA_TYPE_SHORT_LABELS[mt]
            if entry.amount > 0:
                tip = f"Appears in {entry.amount:,} {label} titles"
            else:
                tip = f"{label} frequency rank #{entry.rank:,}"
            media_entries[int(mt)] = (entry.rank, f'<span title="{_esc(tip)}">{_esc(label)} #{entry.rank:,}</span>')

    default_mt_pos = {mt: idx for idx, mt in enumerate(DEFAULT_MEDIA_RANK_ORDER)}
    order = [str(k).strip().lower() for k in (rank_order or []) if str(k).strip()]
    if not order:
        items: list[str] = []
        items.extend(frag for _key, frag in custom_entries)
        if overall_html is not None:
            items.append(overall_html)
        for mt in sorted(media_entries.keys(), key=lambda m: (default_mt_pos.get(m, 999), m)):
            items.append(media_entries[mt][1])
        return items

    custom_by_key = {k: frag for k, frag in custom_entries}
    used_keys: set[str] = set()
    items = []

    for token in order:
        if token in ("overall", "global"):
            if overall_html is not None and "overall" not in used_keys:
                items.append(overall_html)
                used_keys.add("overall")
        elif token.startswith("list:"):
            frag = custom_by_key.get(token)
            if frag is not None and token not in used_keys:
                items.append(frag)
                used_keys.add(token)
        elif token.startswith("media:"):
            try:
                mt = int(token[6:])
            except ValueError:
                continue
            mkey = f"media:{mt}"
            if mkey in used_keys or mt not in media_entries:
                continue
            items.append(media_entries[mt][1])
            used_keys.add(mkey)

    # Append any newly added custom lists or enabled media types not yet present in rank_order.
    if overall_html is not None and "overall" not in used_keys:
        items.append(overall_html)
    for key, frag in custom_entries:
        if key not in used_keys:
            items.append(frag)
            used_keys.add(key)
    for mt in sorted(
        (m for m in media_entries.keys() if f"media:{m}" not in used_keys),
        key=lambda m: (default_mt_pos.get(m, 999), m),
    ):
        items.append(media_entries[mt][1])
    return items


def _render_tts_button(
    safe_nonce: str,
    audio_key: str,
    action: str,
    title: str,
    aria_label: str,
    *,
    busy: bool,
) -> str:
    disabled_attr = " disabled" if busy else ""
    icon = "…" if busy else _ICON_SPEAKER
    safe_key = _esc(audio_key)
    safe_title = _esc(title)
    safe_aria = _esc(aria_label)
    return (
        f'<button type="button" class="jci-audio-btn" data-jci-audio-key="{safe_key}" '
        f'data-jci-audio-title="{safe_title}"{disabled_attr} '
        f'title="{safe_title}" aria-label="{safe_aria}" '
        f"onclick=\"if(this.getAttribute('data-jci-playing')==='1'){{if(window.__jciStopAudio)window.__jciStopAudio();}}else{{pycmd('jiten_ci:{safe_nonce}:{action}');}}\">{icon}</button>"
    )


def _truncate_title(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _render_source_link(safe_nonce: str, deck_id: int | None, full_label: str, limit: int, action_tip: str) -> str:
    shown = _truncate_title(full_label, limit)
    tip = f"{full_label} ({action_tip})" if shown != full_label else action_tip
    if deck_id and deck_id > 0:
        return (
            f'<button type="button" class="jci-src-btn" title="{_esc(tip)}" '
            f"onclick=\"pycmd('jiten_ci:{safe_nonce}:open_deck:{int(deck_id)}')\">"
            f"{_esc(shown)}</button>"
        )
    return f'<span title="{_esc(full_label)}">{_esc(shown)}</span>'


def _render_source_html(safe_nonce: str, sent: ExampleSentence, title_language: str) -> str:
    parent_title, child_title = sent.source_parts_for(title_language)
    if not parent_title and not child_title:
        return ""

    parts: list[str] = []
    if parent_title and child_title and parent_title.lower() != child_title.lower():
        parts.append(
            _render_source_link(safe_nonce, sent.source_parent_deck_id, parent_title, 38, "Open series on jiten.moe")
        )
        parts.append('<span class="jci-src-sep">-</span>')
        parts.append(
            _render_source_link(safe_nonce, sent.source_deck_id, child_title, 42, "Open deck on jiten.moe")
        )
    elif parent_title:
        target = sent.source_parent_deck_id or sent.source_deck_id
        parts.append(_render_source_link(safe_nonce, target, parent_title, 65, "Open on jiten.moe"))
    else:
        target = sent.source_deck_id or sent.source_parent_deck_id
        parts.append(_render_source_link(safe_nonce, target, child_title, 65, "Open on jiten.moe"))

    if sent.media_label:
        parts.append(f'<span class="jci-src-media">({_esc(sent.media_label)})</span>')
    return f'<div class="jci-sent-src">{"".join(parts)}</div>'


def render_card_info_inner(
    nonce: str,
    *,
    expanded: bool = False,
    loading: bool = False,
    loading_more: bool = False,
    audio_loading_key: str = "",
    fav_busy_key: str = "",
    error: str = "",
    info_note: str = "",
    known_states: list[int] | None = None,
    ranks: WordFrequencyRanks | None = None,
    custom_sentences: list[CustomExampleSentence] | None = None,
    sentences: list[ExampleSentence] | None = None,
    exhausted: bool = False,
    show_word_status: bool = True,
    show_ranks: bool = True,
    show_overall_rank: bool = True,
    show_custom_lists: bool = True,
    hidden_list_ids: list[int] | set[int] | None = None,
    hidden_media_types: list[int] | set[int] | None = None,
    rank_order: list[str] | None = None,
    can_customize_ranks: bool = True,
    show_sentences: bool = True,
    show_furigana: bool = True,
    show_tts_audio: bool = True,
    can_favourite: bool = False,
    word_text: str = "",
    title_language: str = "original",
) -> str:
    safe_nonce = _esc(nonce)
    has_drawer = show_ranks or show_sentences
    status_html = _render_status_pills_html(known_states) if show_word_status else ""
    can_expand = has_drawer or (show_word_status and not status_html) or loading or bool(error) or bool(info_note)
    chev = "▾" if expanded else "▸"
    if can_expand:
        left_html = (
            f'<button type="button" class="jci-toggle-btn" onclick="pycmd(\'jiten_ci:{safe_nonce}:toggle\')">'
            f"<span>{chev}</span><span>Jiten Info</span></button>"
        )
    else:
        left_html = '<span class="jci-title">Jiten Info</span>'
    word_audio_html = (
        _render_tts_button(
            safe_nonce,
            "word",
            "play_word",
            "Play word audio from Jiten",
            "Play word audio",
            busy=(audio_loading_key == "word"),
        )
        if show_tts_audio
        else ""
    )
    bar_html = (
        '<div class="jci-bar">'
        f'<div class="jci-bar-left">{left_html}{status_html}</div>'
        '<div class="jci-bar-right">'
        f"{word_audio_html}"
        f'<button type="button" class="jci-ext-btn" title="Open this word on jiten.moe" '
        f"onclick=\"pycmd('jiten_ci:{safe_nonce}:open_word')\">jiten.moe ↗</button>"
        '<button type="button" class="jci-audio-btn" title="Jiten Card Info settings" '
        'aria-label="Jiten Card Info settings" '
        f"onclick=\"pycmd('jiten_ci:{safe_nonce}:settings')\">{_ICON_SETTINGS}</button>"
        "</div>"
        "</div>"
    )

    if not expanded or not can_expand:
        return f'<div class="jci-card">{bar_html}</div>'

    body_parts: list[str] = []
    has_meta = False
    has_any_data = (
        bool(known_states)
        or ranks is not None
        or bool(custom_sentences)
        or bool(sentences)
    )
    if loading:
        body_parts.append('<div class="jci-msg">Loading Jiten info…</div>')
    elif error and not has_any_data:
        body_parts.append(f'<div class="jci-err">{_esc(error)}</div>')
    else:
        rank_items = (
            _render_rank_items(
                ranks,
                show_overall_rank=show_overall_rank,
                show_custom_lists=show_custom_lists,
                hidden_list_ids=hidden_list_ids,
                hidden_media_types=hidden_media_types,
                rank_order=rank_order,
            )
            if (show_ranks and ranks is not None)
            else []
        )
        edit_ranks_html = (
            '<button type="button" class="jci-ranks-edit-btn" '
            'title="Customize frequency ranks" aria-label="Customize frequency ranks" '
            f"onclick=\"pycmd('jiten_ci:{safe_nonce}:customize_ranks')\">{_ICON_SLIDERS}</button>"
            if (can_customize_ranks and show_ranks and ranks is not None)
            else ""
        )
        if rank_items or edit_ranks_html:
            ranks_cls = "jci-ranks" if show_sentences else "jci-ranks jci-ranks-only"
            ranks_html = f'<div class="jci-rank-items">{"".join(rank_items)}</div>' if rank_items else ""
            right_html = f'<div class="jci-ranks-right">{edit_ranks_html}</div>' if edit_ranks_html else ""
            body_parts.append(f'<div class="{ranks_cls}">{ranks_html}{right_html}</div>')
            has_meta = True

        if show_sentences:
            favs = custom_sentences or []
            corpus = sentences or []
            fav_plain_texts: set[str] = set()
            fav_marked_texts: set[str] = set()
            for cs in favs:
                t = (cs.text or "").strip()
                if t:
                    fav_marked_texts.add(t)
                    fav_plain_texts.add(t.replace("**", "").strip())

            sent_cards: list[str] = []
            for cs in favs:
                sent_html = render_custom_sentence_html(cs.text)
                actions: list[str] = []
                if can_favourite and cs.sentence_id > 0:
                    cid = int(cs.sentence_id)
                    busy = fav_busy_key == f"custom:{cid}"
                    disabled_attr = " disabled" if busy else ""
                    star_icon = "…" if busy else _ICON_STAR_FILLED
                    actions.append(
                        f'<button type="button" class="jci-star-btn is-fav"{disabled_attr} '
                        'title="Delete saved sentence from Jiten" aria-label="Delete saved sentence from Jiten" '
                        f"onclick=\"pycmd('jiten_ci:{safe_nonce}:unfavourite:{cid}')\">{star_icon}</button>"
                    )
                if show_tts_audio and cs.sentence_id > 0:
                    cid = int(cs.sentence_id)
                    ckey = f"custom:{cid}"
                    actions.append(
                        _render_tts_button(
                            safe_nonce,
                            ckey,
                            f"play_custom_sentence:{cid}",
                            "Play sentence audio from Jiten",
                            "Play sentence audio",
                            busy=(audio_loading_key == ckey),
                        )
                    )
                actions_html = f'<div class="jci-sent-actions">{"".join(actions)}</div>' if actions else ""
                src_html = ""
                if cs.source:
                    shown_src = _truncate_title(cs.source, 65)
                    src_html = f'<div class="jci-sent-src"><span title="{_esc(cs.source)}">{_esc(shown_src)}</span></div>'
                sent_cards.append(
                    f'<div class="jci-sent">'
                    f'<div class="jci-sent-row"><div class="jci-sent-text">{sent_html}</div>{actions_html}</div>'
                    f"{src_html}</div>"
                )

            for sent in corpus:
                plain = (sent.text or "").strip()
                marked = format_favourite_text(sent, fallback_word=word_text)
                if plain in fav_plain_texts or (marked and marked in fav_marked_texts):
                    continue
                sent_html = render_sentence_html(sent, show_furigana=show_furigana)
                src_html = _render_source_html(safe_nonce, sent, title_language)
                actions = []
                if can_favourite and sent.sentence_id > 0 and marked:
                    sid = int(sent.sentence_id)
                    busy = fav_busy_key == f"sentence:{sid}"
                    disabled_attr = " disabled" if busy else ""
                    star_icon = "…" if busy else _ICON_STAR_OUTLINE
                    actions.append(
                        f'<button type="button" class="jci-star-btn"{disabled_attr} '
                        'title="Save to Jiten favourites" aria-label="Save to Jiten favourites" '
                        f"onclick=\"pycmd('jiten_ci:{safe_nonce}:favourite:{sid}')\">{star_icon}</button>"
                    )
                if show_tts_audio and sent.sentence_id > 0:
                    sid = int(sent.sentence_id)
                    skey = f"sentence:{sid}"
                    actions.append(
                        _render_tts_button(
                            safe_nonce,
                            skey,
                            f"play_sentence:{sid}",
                            "Play sentence audio from Jiten",
                            "Play sentence audio",
                            busy=(audio_loading_key == skey),
                        )
                    )
                actions_html = f'<div class="jci-sent-actions">{"".join(actions)}</div>' if actions else ""
                sent_cards.append(
                    f'<div class="jci-sent">'
                    f'<div class="jci-sent-row"><div class="jci-sent-text">{sent_html}</div>{actions_html}</div>'
                    f"{src_html}</div>"
                )

            if info_note:
                body_parts.append(f'<div class="jci-note">{_esc(info_note)}</div>')

            if sent_cards:
                more_label = "Loading…" if loading_more else "More sentences"
                if not exhausted:
                    disabled_attr = " disabled" if loading_more else ""
                    more_btn = (
                        f'<button type="button" class="jci-more-btn"{disabled_attr} '
                        f"onclick=\"pycmd('jiten_ci:{safe_nonce}:more')\">{more_label}</button>"
                    )
                else:
                    more_btn = '<span class="jci-msg">No more example sentences.</span>'
                err_note = f'<span class="jci-err">{_esc(error)}</span>' if error else ""
                list_cls = "jci-sent-list" if (has_meta or info_note) else "jci-sent-list jci-sent-list-first"
                body_parts.append(
                    f'<div class="{list_cls}">{"".join(sent_cards)}</div>'
                    f'<div class="jci-more-row">{more_btn}{err_note}</div>'
                )
            elif not error:
                if not exhausted and sentences is not None:
                    more_label = "Searching…" if loading_more else "Search more"
                    disabled_attr = " disabled" if loading_more else ""
                    body_parts.append(
                        '<div class="jci-msg">No readable sentences found in this batch.</div>'
                        '<div class="jci-more-row">'
                        f'<button type="button" class="jci-more-btn"{disabled_attr} '
                        f"onclick=\"pycmd('jiten_ci:{safe_nonce}:more')\">{more_label}</button>"
                        "</div>"
                    )
                else:
                    body_parts.append('<div class="jci-msg">No example sentences found on Jiten.</div>')
        if error and has_any_data:
            if not show_sentences or (not sentences and not custom_sentences):
                body_parts.append(f'<div class="jci-err">{_esc(error)}</div>')
        if not body_parts:
            if status_html:
                return f'<div class="jci-card">{bar_html}</div>'
            body_parts.append('<div class="jci-msg">No Jiten info available for this word.</div>')

    return f'<div class="jci-card">{bar_html}<div class="jci-body">{"".join(body_parts)}</div></div>'


def render_card_info(nonce: str, **kwargs) -> str:
    inner = render_card_info_inner(nonce, **kwargs)
    return _STYLE + f'<div id="jci-root" data-jci-nonce="{_esc(nonce)}">{inner}</div>'


def place_card_info(card_html: str, footer: str) -> str:
    """Places the Card Info bar inside Lapis's <main> column when present, else appends it.

    Lapis wraps cards in `#lapis { min-height: calc(100vh - 40px) }`, so appending after
    `#lapis` pushes the bar off the bottom of tall Anki windows.
    """
    if not card_html:
        return footer
    masked = _MASK_RE.sub(lambda m: " " * (m.end() - m.start()), card_html)
    lapis_match = _LAPIS_RE.search(masked)
    if lapis_match is not None:
        main_close = _MAIN_CLOSE_RE.search(masked, lapis_match.end())
        if main_close is not None:
            idx = main_close.start()
            return card_html[:idx] + footer + card_html[idx:]
    return card_html + footer
