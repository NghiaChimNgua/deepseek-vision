"""Deterministic, pure-stdlib quote verification with original-text offsets."""

from __future__ import annotations

import unicodedata

_SOFT_HYPHEN = "\u00ad"
_EOL_HYPHENS = frozenset({"-", "\u2010", "\u2011"})
_LINE_BREAKS = frozenset({"\n", "\r"})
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


def _normalize_with_spans(
    text: str, keep_eol_hyphens: bool = False
) -> tuple[str, list[tuple[int, int]]]:
    """Normalize text while mapping every output character back to original (start, end) spans."""
    if not text:
        return "", []

    # Step 1: Group base characters with following combining marks and apply NFKC.
    nfkc_tokens: list[tuple[str, int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        start = i
        i += 1
        while i < n and unicodedata.combining(text[i]) != 0:
            i += 1
        norm_cluster = unicodedata.normalize("NFKC", text[start:i])
        for ch in norm_cluster:
            nfkc_tokens.append((ch, start, i))

    # Step 2: Strip soft hyphens and rejoin end-of-line word hyphenation.
    dehyphenated: list[tuple[str, int, int]] = []
    i = 0
    m = len(nfkc_tokens)
    while i < m:
        ch, start, end = nfkc_tokens[i]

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
                if keep_eol_hyphens:
                    dehyphenated.append((ch, start, end))
                i = after_lb
                continue

        dehyphenated.append((ch, start, end))
        i += 1

    # Step 3: Normalize curly quotes, dash variants, and collapse whitespace runs.
    out_chars: list[str] = []
    out_spans: list[tuple[int, int]] = []
    in_space = False

    for ch, start, end in dehyphenated:
        if ch.isspace():
            if not out_chars:
                continue
            if in_space:
                prev_start, _ = out_spans[-1]
                out_spans[-1] = (prev_start, end)
            else:
                out_chars.append(" ")
                out_spans.append((start, end))
                in_space = True
            continue

        mapped = _CHAR_TRANSLATION.get(ch, ch)
        out_chars.append(mapped)
        out_spans.append((start, end))
        in_space = False

    if out_chars and out_chars[-1] == " ":
        out_chars.pop()
        out_spans.pop()

    return "".join(out_chars), out_spans


def _has_valid_boundaries(text: str, start: int, end: int) -> bool:
    """Reject matches that begin or end inside a word or number."""
    first = text[start]
    last = text[end - 1]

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
    norm_quote: str, page_num: int, page_text: str
) -> list[dict[str, int]]:
    # A line-end hyphen may be a word break ("agree-/ment") or part of the word ("long-/term").
    matches = _find_matches(norm_quote, page_num, *_normalize_with_spans(page_text))
    if not matches and "-" in norm_quote:
        kept = _normalize_with_spans(page_text, keep_eol_hyphens=True)
        matches = _find_matches(norm_quote, page_num, *kept)
    return matches


def _is_kept_eol_hyphen(
    norm_text: str, spans: list[tuple[int, int]], idx: int
) -> bool:
    """A hyphen whose line break was skipped leaves a gap before the next character's span."""
    return (
        0 <= idx < len(spans) - 1
        and norm_text[idx] == "-"
        and spans[idx][1] < spans[idx + 1][0]
    )


def _find_matches(
    norm_quote: str, page_num: int, norm_text: str, spans: list[tuple[int, int]]
) -> list[dict[str, int]]:

    matches: list[dict[str, int]] = []
    q_len = len(norm_quote)
    pos = 0
    while True:
        idx = norm_text.find(norm_quote, pos)
        if idx == -1:
            break
        end_idx = idx + q_len
        if (
            _has_valid_boundaries(norm_text, idx, end_idx)
            and not _is_kept_eol_hyphen(norm_text, spans, idx - 1)
            and not _is_kept_eol_hyphen(norm_text, spans, end_idx)
        ):
            orig_start = spans[idx][0]
            orig_end = spans[end_idx - 1][1]
            matches.append({"page": page_num, "start": orig_start, "end": orig_end})
            pos = end_idx
        else:
            pos = idx + 1
    return matches


def verify_quote(
    quote: str, pages: dict[int, str], page: int | None = None
) -> dict[str, object]:
    """Verify a verbatim quote against extracted page texts.

    Returns ``{"quote": str, "status": ..., "claimed_page": int | None, "matches": [...]}``
    where ``start`` and ``end`` are character offsets into the original page text.
    """
    norm_quote, _ = _normalize_with_spans(quote)
    if not norm_quote:
        return {
            "quote": quote,
            "status": "not_found",
            "claimed_page": page,
            "matches": [],
        }

    if page is not None:
        claimed_text = pages.get(page, "")
        claimed_matches = _find_matches_on_page(norm_quote, page, claimed_text)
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
            other_matches.extend(_find_matches_on_page(norm_quote, p_num, pages[p_num]))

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
        all_matches.extend(_find_matches_on_page(norm_quote, p_num, text))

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
