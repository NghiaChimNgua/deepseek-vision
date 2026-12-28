"""Deterministic, pure-stdlib quote verification with original-text offsets."""

from __future__ import annotations

import re
import unicodedata
from array import array
from functools import lru_cache
from typing import NamedTuple

_SOFT_HYPHEN = "\u00ad"
_EOL_HYPHENS = frozenset({"-", "\u2010", "\u2011"})
_LINE_BREAKS = frozenset({"\n", "\r"})
_SUPERSCRIPT_SIGNS = frozenset("\u207a\u207b\u208a\u208b")
# Stands for a line-end hyphen between letters. A noncharacter, so it cannot be confused with page text.
_EOL_MARK = "\ufffe"
_CURRENCY_CHARS = frozenset({"$", "\u20ac", "\u00a3", "\u00a5"})

_CHAR_TRANSLATION = {
    # Curly single quotes
    "\u2018": "'",
    "\u2019": "'",
    "\u201a": "'",
    "\u201b": "'",
    # Curly double quotes
    "\u201c": '"',
    "\u201d": '"',
    "\u201e": '"',
    "\u201f": '"',
    # Dash and minus variants
    "\u2010": "-",
    "\u2011": "-",
    "\u2012": "-",
    "\u2013": "-",
    "\u2014": "-",
    "\u2015": "-",
    "\u2212": "-",
}


def _is_horizontal_space(ch: str) -> bool:
    return ch.isspace() and ch not in _LINE_BREAKS and ch not in ("\v", "\f")


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _skip_one_linebreak(tokens: list[tuple[str, int, int]], idx: int) -> int | None:
    """If a single line break (with optional horizontal padding) starts at idx, return index after it."""
    n = len(tokens)
    j = idx
    while j < n and _is_horizontal_space(tokens[j][0]):
        j += 1
    if j >= n or tokens[j][0] not in _LINE_BREAKS:
        return None
    if tokens[j][0] == "\r" and j + 1 < n and tokens[j + 1][0] == "\n":
        j += 2
    else:
        j += 1
    while j < n and _is_horizontal_space(tokens[j][0]):
        j += 1
    return j


class _Normalized(NamedTuple):
    """Normalized text, and the original (start, end) offsets of each of its characters."""

    text: str
    starts: array[int]
    ends: array[int]


def _fold(cluster: str) -> str:
    """Apply NFKC, except where it would turn another character into digits or a sign ("10²" is not "102")."""
    folded = unicodedata.normalize("NFKC", cluster)
    if cluster[0] in _SUPERSCRIPT_SIGNS or (
        not cluster[0].isdecimal() and any(ch.isdecimal() for ch in folded)
    ):
        return cluster
    return folded


def _group_and_fold(text: str) -> list[tuple[str, int, int]]:
    """Fold each base character together with its combining marks."""
    tokens: list[tuple[str, int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        start = i
        i += 1
        while i < n and unicodedata.combining(text[i]) != 0:
            i += 1
        for ch in _fold(text[start:i]):
            tokens.append((ch, start, i))
    return tokens


def _normalize(text: str) -> _Normalized:
    # Step 1: Fold compatibility forms.
    nfkc_tokens = _group_and_fold(text)

    # Step 2: Strip soft hyphens and mark end-of-line word hyphenation.
    dehyphenated: list[tuple[str, int, int]] = []
    i = 0
    m = len(nfkc_tokens)
    while i < m:
        ch, start, end = nfkc_tokens[i]

        if ch == _EOL_MARK:
            i += 1  # not text; kept, it could make a quote match the empty string
            continue

        if ch == _SOFT_HYPHEN:
            after_lb = _skip_one_linebreak(nfkc_tokens, i + 1)
            if after_lb is not None:
                i = after_lb
            else:
                i += 1
            continue

        if ch in _EOL_HYPHENS and dehyphenated and dehyphenated[-1][0].isalpha():
            after_lb = _skip_one_linebreak(nfkc_tokens, i + 1)
            if after_lb is not None and after_lb < m and nfkc_tokens[after_lb][0].isalpha():
                dehyphenated.append((_EOL_MARK, start, end))
                i = after_lb
                continue

        dehyphenated.append((ch, start, end))
        i += 1

    # Step 3: Normalize curly quotes, dash variants, and collapse whitespace runs.
    out_chars: list[str] = []
    starts, ends = array("Q"), array("Q")
    for ch, start, end in dehyphenated:
        if ch.isspace():
            if not out_chars:
                continue
            if out_chars[-1] == " ":
                ends[-1] = end
                continue
            ch = " "
        out_chars.append(_CHAR_TRANSLATION.get(ch, ch))
        starts.append(start)
        ends.append(end)

    if out_chars and out_chars[-1] == " ":
        out_chars.pop()
        starts.pop()
        ends.pop()

    return _Normalized("".join(out_chars), starts, ends)


# Quotes arrive in batches for the same pages.
_normalize_page = lru_cache(maxsize=2048)(_normalize)


def _quote_pattern(norm_quote: str) -> re.Pattern[str]:
    """Match the quote exactly, but let a line-end hyphen on either side be kept or removed."""
    parts: list[str] = []
    for ch, following in zip(norm_quote, norm_quote[1:] + " "):
        if ch == _EOL_MARK:
            parts.append(f"[-{_EOL_MARK}]?")
        elif ch == "-":
            parts.append(f"[-{_EOL_MARK}]")
        else:
            parts.append(re.escape(ch))
            if ch.isalpha() and following.isalpha():
                parts.append(f"{_EOL_MARK}?")
    return re.compile("".join(parts))


def _has_valid_boundaries(text: str, start: int, end: int) -> bool:
    """Reject matches that begin or end inside a word or number."""
    first = text[start]
    last = text[end - 1]

    if text[start - 1 : start] == _EOL_MARK or text[end : end + 1] == _EOL_MARK:
        return False

    if start > 0:
        prev = text[start - 1]
        if _is_word_char(first) and _is_word_char(prev):
            return False

        if first.isdigit():
            if prev == ".":
                return False
            if prev == "," and start >= 2 and text[start - 2].isdigit():
                return False
            if prev in ("+", "-") and (start < 2 or not _is_word_char(text[start - 2])):
                return False
            if (
                prev in _CURRENCY_CHARS
                and start >= 2
                and text[start - 2] in ("+", "-")
                and (start < 3 or not _is_word_char(text[start - 3]))
            ):
                return False

        if (
            first in _CURRENCY_CHARS
            and start + 1 < end
            and text[start + 1].isdigit()
            and prev in ("+", "-")
            and (start < 2 or not _is_word_char(text[start - 2]))
        ):
            return False

        if (
            first in (".", ",")
            and start + 1 < end
            and text[start + 1].isdigit()
            and prev.isdigit()
        ):
            return False

    if end < len(text):
        nxt = text[end]
        if _is_word_char(last) and _is_word_char(nxt):
            return False

        if last.isdigit():
            if nxt in _SUPERSCRIPT_SIGNS:
                return False
            if nxt in (".", ",") and end + 1 < len(text) and text[end + 1].isdigit():
                return False

        if (
            last in (".", ",")
            and end - 2 >= start
            and text[end - 2].isdigit()
            and nxt.isdigit()
        ):
            return False

    return True


def _find_matches_on_page(
    pattern: re.Pattern[str], page_num: int, page_text: str
) -> list[dict[str, int]]:
    page = _normalize_page(page_text)
    matches: list[dict[str, int]] = []
    pos = 0
    while found := pattern.search(page.text, pos):
        start, end = found.span()
        if _has_valid_boundaries(page.text, start, end):
            matches.append(
                {"page": page_num, "start": page.starts[start], "end": page.ends[end - 1]}
            )
            pos = end
        else:
            pos = start + 1
    return matches


def verify_quote(
    quote: str, pages: dict[int, str], page: int | None = None
) -> dict[str, object]:
    """Verify a verbatim quote against extracted page texts.

    Returns ``{"quote": str, "status": ..., "claimed_page": int | None, "matches": [...]}``
    where ``start`` and ``end`` are character offsets into the original page text.
    """
    norm_quote = _normalize(quote).text
    if not norm_quote:
        return {
            "quote": quote,
            "status": "not_found",
            "claimed_page": page,
            "matches": [],
        }
    pattern = _quote_pattern(norm_quote)

    if page is not None:
        claimed_text = pages.get(page, "")
        claimed_matches = _find_matches_on_page(pattern, page, claimed_text)
        if claimed_matches:
            return {
                "quote": quote,
                "status": "verified",
                "claimed_page": page,
                "matches": claimed_matches,
            }

        other_matches: list[dict[str, int]] = []
        for p_num in sorted(pages):
            if p_num == page:
                continue
            other_matches.extend(_find_matches_on_page(pattern, p_num, pages[p_num]))

        if other_matches:
            return {
                "quote": quote,
                "status": "wrong_page",
                "claimed_page": page,
                "matches": other_matches,
            }

        status = "no_text" if not claimed_text.strip() else "not_found"
        return {
            "quote": quote,
            "status": status,
            "claimed_page": page,
            "matches": [],
        }

    all_matches: list[dict[str, int]] = []
    has_any_text = False
    for p_num in sorted(pages):
        text = pages[p_num]
        if text.strip():
            has_any_text = True
        all_matches.extend(_find_matches_on_page(pattern, p_num, text))

    if all_matches:
        return {
            "quote": quote,
            "status": "verified",
            "claimed_page": None,
            "matches": all_matches,
        }

    return {
        "quote": quote,
        "status": "no_text" if not has_any_text else "not_found",
        "claimed_page": None,
        "matches": [],
    }
