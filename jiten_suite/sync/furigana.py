"""Normalizes Anki field HTML/furigana into Jiten word and reading strings."""

from __future__ import annotations

import html
import re

_TAG = re.compile(r"<[^>]*>")
_BLOCK_BREAK = re.compile(r"</(?:li|div|p)\s*>|<br\s*/?>", re.I)
_STYLE_SCRIPT = re.compile(r"<(style|script)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_SVG = re.compile(r"<svg\b[^>]*>.*?</svg\s*>", re.I | re.S)
_SVG_TAG = re.compile(r"</?svg\b[^>]*>", re.I)
_RUBY_GROUP = re.compile(r"\[.*?\]")
_FURIGANA_PAIR = re.compile(r"([^\[\]\s・、,/／;；]+)\[([^\[\]]*)\]")
_WHITESPACE = re.compile(r"\s+")
_RT = re.compile(r"<rt\b[^>]*>(.*?)</rt\s*>", re.I | re.S)
_RP = re.compile(r"<rp\b[^>]*>.*?</rp\s*>", re.I | re.S)
_RUBY = re.compile(r"<ruby\b[^>]*>(.*?)</ruby\s*>", re.I | re.S)
_SOUND = re.compile(r"\[(?:sound:|/?anki:tts\b)[^\]]*\]", re.I)
_PITCH_BRACKET = re.compile(r"\[\s*\d+(?:\s*[,・/]\s*\d+)*\s*\]")
_PITCH_MARK = re.compile(r"[↓↑＼ꜜꜛ￣‾\u24ea\u2460-\u2473]")
_PAREN_FURIGANA = re.compile(r"^(.+?)\s*[（(]([ぁ-ゖァ-ヺー・、,/／;；\s]+)[）)]$")
_READING_SEP = re.compile(r"[、,/／;；]")
_HIRAGANA = re.compile(r"[ぁ-ゖ]")
_MIGAKU_CURLY = re.compile(r"\{([^{}]*?)(?:;[^{}]*)?\}")
_MIGAKU_PIPE = re.compile(r"\[([^\[\]|]+)\|([^\[\]|]*)\]")
_MIGAKU_EMPTY_BRACKET = re.compile(r"\[;[^\[\]]*\]")
_MIGAKU_IN_BRACKET = re.compile(r"(?:;[^\[\]]*|,[A-Za-z][A-Za-z0-9,]*)\]")
_MIGAKU_TRAILING = re.compile(r";[A-Za-z0-9,]+(?=\s|$)")
_INVISIBLE = re.compile(r"[\u200b-\u200d\ufeff\u00ad]")
_KANJI = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff々〆ヵヶ]")


def _strip_markers(value: str) -> str:
    value = _SOUND.sub("", value)
    value = _PITCH_BRACKET.sub("", value)
    value = _PITCH_MARK.sub("", value)
    value = _MIGAKU_CURLY.sub(r"\1", value)
    value = _MIGAKU_EMPTY_BRACKET.sub("", value)
    value = _MIGAKU_IN_BRACKET.sub("]", value)
    return _MIGAKU_TRAILING.sub("", value)


def field_text(value: str | None) -> str:
    text = _RT.sub("", _RP.sub("", value or ""))
    return _strip_markers(_plain(text))


_KANA_ONLY = re.compile(r"^[ぁ-ゟァ-ヿ]+$")


def _plain(text: str, *, drop_svg: bool = True) -> str:
    text = _STYLE_SCRIPT.sub("", text)
    if drop_svg:
        text = _SVG.sub("", text)
    return _INVISIBLE.sub("", html.unescape(_TAG.sub("", text)).replace("\xa0", " "))


def _ruby_reading(match: re.Match) -> str:
    parts = _RT.split(match.group(1))
    if len(parts) == 1:
        return parts[0]
    out = [rt if _TAG.sub("", rt).strip() else base for base, rt in zip(parts[0::2], parts[1::2])]
    out.append(parts[-1])
    return "".join(out)


def strip_ruby(text: str) -> str:
    return _RUBY_GROUP.sub("", text)


def word_from_field(value: str | None) -> str:
    text = field_text(value).strip()
    text = _MIGAKU_PIPE.sub(r"\1", text)
    had_ruby = "[" in text
    text = strip_ruby(text)
    if had_ruby:
        text = _WHITESPACE.sub("", text)
    text = text.strip()
    m = _PAREN_FURIGANA.match(text)
    if m and _KANJI.search(m.group(1)):
        return m.group(1).strip()
    return text


def _first_reading(reading: str) -> str:
    first = next((p for p in _READING_SEP.split(reading) if p), "")
    # Only split on '・' when hiragana is present so katakana compounds stay intact.
    if "・" in first and _HIRAGANA.search(first):
        first = next((p for p in first.split("・") if p), "")
    return first


def furigana_to_reading(value: str | None) -> str:
    text = _RUBY.sub(_ruby_reading, _RP.sub("", value or ""))
    text = _BLOCK_BREAK.sub("、", text)
    text = _strip_markers(_plain(_RT.sub(r"\1", text)))
    text = _MIGAKU_PIPE.sub(r"\2", text)
    text = _FURIGANA_PAIR.sub(r"\2", text).strip()
    m = _PAREN_FURIGANA.match(text)
    if m and _KANJI.search(m.group(1)):
        text = m.group(2)
    reading = _first_reading(_WHITESPACE.sub("", text).strip())
    if reading:
        return "" if _KANJI.search(reading) else reading
    # Fallback for SVG pitch graphs: use only the first graph.
    if value:
        svg_match = _SVG.search(value)
        if svg_match:
            graph = _WHITESPACE.sub("", _strip_markers(_plain(_SVG_TAG.sub("", svg_match.group(0)), drop_svg=False))).strip()
            if _KANA_ONLY.match(graph):
                return graph
    return ""
