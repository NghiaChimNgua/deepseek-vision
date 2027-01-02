"""Deterministic, pure-stdlib quote verification with original-text offsets."""

from __future__ import annotations

import re
import unicodedata
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any, NamedTuple

_SOFT_HYPHEN = "\u00ad"
_EOL_HYPHENS = frozenset({"-", "\u2010", "\u2011"})
_LINE_BREAKS = frozenset({"\n", "\r"})
_SUPERSCRIPT_SIGNS = frozenset("\u207a\u207b\u208a\u208b")
# Stands for a line-end hyphen between letters. A noncharacter, so it cannot be confused with page text.
_EOL_MARK = "\ufffe"
# Stands for a line-end hyphen next to a digit, which is always kept: "30-" / "day" is "30-day" or "30- day".
_EOL_DIGIT_MARK = "\uffff"
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))

# Currency codes shared with extract.py, plus RM, Rs. and currency symbols.
CURRENCY_CODES: tuple[str, ...] = (
    "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN", "BAM", "BBD", "BDT", "BGN", "BHD",
    "BIF", "BMD", "BND", "BOB", "BRL", "BSD", "BTN", "BWP", "BYN", "BZD", "CAD", "CDF", "CHF", "CLP", "CNH",
    "CNY", "COP", "CRC", "CUP", "CVE", "CZK", "DJF", "DKK", "DOP", "DZD", "EGP", "ERN", "ETB", "EUR", "FJD",
    "FKP", "GBP", "GEL", "GHS", "GIP", "GMD", "GNF", "GTQ", "GYD", "HKD", "HNL", "HTG", "HUF", "IDR", "ILS",
    "INR", "IQD", "IRR", "ISK", "JMD", "JOD", "JPY", "KES", "KGS", "KHR", "KMF", "KPW", "KRW", "KWD", "KYD",
    "KZT", "LAK", "LBP", "LKR", "LRD", "LSL", "LYD", "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP", "MRU",
    "MUR", "MVR", "MWK", "MXN", "MYR", "MZN", "NAD", "NGN", "NIO", "NOK", "NPR", "NZD", "OMR", "PAB", "PEN",
    "PGK", "PHP", "PKR", "PLN", "PYG", "QAR", "RMB", "RON", "RSD", "RUB", "RWF", "SAR", "SBD", "SCR", "SDG",
    "SEK", "SGD", "SHP", "SLE", "SOS", "SRD", "SSP", "STN", "SVC", "SYP", "SZL", "THB", "TJS", "TMT", "TND",
    "TOP", "TRY", "TTD", "TWD", "TZS", "UAH", "UGX", "USD", "UYU", "UZS", "VED", "VES", "VND", "VN\u0110",
    "VUV", "WST", "XAF", "XCD", "XOF", "XPF", "YER", "ZAR", "ZMW", "ZWG",
)  # fmt: skip
_CODES_PATTERN = "|".join(CURRENCY_CODES)
_SYMBOL = r"[$\u00a3\u00a5\u0e3f\u20a0-\u20cf]"
_CURRENCY = rf"(?:[A-Z]{{0,3}}{_SYMBOL}|\b(?:{_CODES_PATTERN}|RM)(?![A-Za-z])|\bRs\.(?![A-Za-z]))"
_SYMBOL_RE = re.compile(_SYMBOL)
_AMOUNT_RE = re.compile(rf"(?:{_CURRENCY} ?)?\.?\d(?:[\d.,]{{0,64}}\d)?(?: ?{_CURRENCY})?")
_SIGN_RE = re.compile(rf"(?P<sign>[-+])(?P<space> ?)(?:{_CURRENCY} ?)?$")
# A bracket may stand in another cell than its amount, with empty cells between them: "(1,234 |  | )".
_GAP = r"(?: ?\|){0,6} ?"
_OPEN_BRACKET_RE = re.compile(rf"\({_GAP}(?:{_CURRENCY}{_GAP})?$")
_CLOSE_BRACKET_RE = re.compile(rf"{_GAP}(?:{_CURRENCY}{_GAP})?\)")
# What a quote may start with before the amount: "| 1,234" or "$ | 1,234".
_CELLS_BEFORE_RE = re.compile(rf"(?:{_GAP}{_CURRENCY}(?= ?\|))?{_GAP}")
_OPEN_AMOUNT_END_RE = re.compile(rf"(?P<open>\({_GAP})(?:{_CURRENCY}{_GAP})?{_AMOUNT_RE.pattern}$")
_TRAILING_CURRENCY_RE = re.compile(rf" ?{_CURRENCY}")
_ENDS_WITH_AMOUNT_RE = re.compile(rf"\d(?: ?{_CURRENCY})?$")
_ENDS_WITH_CURRENCY_RE = re.compile(rf"{_CURRENCY} ?$")
_ENDS_WITH_NUMBER_RE = re.compile(rf"\d ?(?:%|{_CURRENCY})? ?$")
_SIGN_WINDOW = 16
_MAX_CLUSTER = 32

_CHAR_TRANSLATION = {
    # Curly single quotes
    "\u2018": "'",
    "\u2019": "'",
    "\u201a": "'",
    "\u201b": "'",
    "\u02bc": "'",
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


_HYPHEN_RE = re.compile(f"[-{_EOL_MARK}{_EOL_DIGIT_MARK}] ?")


class _Normalized(NamedTuple):
    """Normalized text, and the original (start, end) offsets of each of its characters."""

    text: str
    starts: array[int]
    ends: array[int]
    bare: str  # without hyphens; a quote whose bare text is not in the page's cannot match


def _fold(cluster: str) -> str:
    """Apply NFKC, except where it would turn another character into digits or a sign ("10²" is not "102")."""
    if len(cluster) > _MAX_CLUSTER:
        return cluster  # normalizing a long run of marks takes quadratic time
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
        cluster = text[start:i].translate(_ZERO_WIDTH)
        for ch in _fold(cluster) if cluster else "":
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

        if ch in (_EOL_MARK, _EOL_DIGIT_MARK):
            i += 1  # not text; kept, it could make a quote match the empty string
            continue

        if ch == _SOFT_HYPHEN:
            after_lb = _skip_one_linebreak(nfkc_tokens, i + 1)
            if after_lb is not None:
                i = after_lb
            else:
                i += 1
            continue

        if ch in _EOL_HYPHENS and dehyphenated and dehyphenated[-1][0].isalnum():
            after_lb = _skip_one_linebreak(nfkc_tokens, i + 1)
            if after_lb is not None and after_lb < m and nfkc_tokens[after_lb][0].isalnum():
                between_letters = dehyphenated[-1][0].isalpha() and nfkc_tokens[after_lb][0].isalpha()
                dehyphenated.append((_EOL_MARK if between_letters else _EOL_DIGIT_MARK, start, end))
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

    normalized = "".join(out_chars)
    return _Normalized(normalized, starts, ends, _HYPHEN_RE.sub("", normalized))


# Quotes arrive in batches for the same pages. Without a limit, because a document with more pages than that would
# never find one again; page_cache empties it.
_normalize_page = lru_cache(maxsize=None)(_normalize)


@contextmanager
def page_cache() -> Iterator[None]:
    """Forget the page texts at the end. Calls that run at the same time only have to read their pages again."""
    try:
        yield
    finally:
        _normalize_page.cache_clear()


@lru_cache(maxsize=8)
def _quote_pattern(norm_quote: str) -> re.Pattern[str]:
    """Match the quote exactly, but let a line-end hyphen on either side be kept or, between letters, removed."""
    # The lookbehind only saves time; _has_valid_boundaries decides.
    parts: list[str] = [r"(?<!\w)" if _is_word_char(norm_quote[0]) else ""]
    previous = ""
    for ch, following in zip(norm_quote, norm_quote[1:] + "\n"):
        if ch == _EOL_MARK:
            parts.append(f"[-{_EOL_MARK}]?")
        elif ch == _EOL_DIGIT_MARK:
            parts.append(f"(?:- ?|{_EOL_DIGIT_MARK})")
        elif ch == "-" and following == " ":
            parts.append(f"(?:- |{_EOL_DIGIT_MARK})")
        elif ch == "-":
            parts.append(f"[-{_EOL_MARK}{_EOL_DIGIT_MARK}]")
        elif ch == " " and previous == "-":
            pass  # matched together with the hyphen
        else:
            parts.append(re.escape(ch))
            if ch.isalpha() and following.isalpha():
                parts.append(f"{_EOL_MARK}?")
        previous = ch
    return re.compile("".join(parts))


def _spans_line_break(page: _Normalized, page_text: str, index: int) -> bool:
    """Whether the normalized character at index is whitespace that holds a line break."""
    return page.text[index : index + 1] == " " and any(
        ch in _LINE_BREAKS for ch in page_text[page.starts[index] : page.ends[index]]
    )


def _drops_sign(page: _Normalized, page_text: str, start: int, end: int) -> bool:
    """Whether the match leaves out a sign or accounting brackets that belong to its amount.

    A minus or plus before an amount is its sign, with or without a space or a currency between them, unless it
    joins two words or numbers ("10-100", "CI-2026"), follows a number on its line ("10 - 100"), or is a spaced
    bullet that starts a line and introduces a counted thing ("- 500 units"). A minus attached to the end of a
    number is its sign unless it joins ("10-100", "30-day"). Brackets around nothing but an amount make it negative,
    unless it is a percentage ("(8%)") or a plain integer followed by a lowercase word ("thirty (30) days").
    """
    text = page.text

    def is_count(inner_start: int, inner_end: int, open_text: str, close_match: re.Match[str]) -> bool:
        after = close_match.end()
        return (
            text[inner_start:inner_end].isdecimal()
            and open_text == "("
            and close_match[0] == ")"
            and text[after : after + 1] == " "
            and text[after + 1 : after + 2].islower()
            and not _spans_line_break(page, page_text, after)
        )

    tail_window = text[max(0, end - _SIGN_WINDOW) : end]
    if text[end - 1].isdigit():
        after_curr = _TRAILING_CURRENCY_RE.match(text, end)
        tail: int | None = after_curr.end() if after_curr else end
    elif _ENDS_WITH_AMOUNT_RE.search(tail_window):
        tail = end
    else:
        tail = None
    if tail is not None:
        following = text[tail : tail + 2]
        if following[:1] == _EOL_DIGIT_MARK:
            return True  # "500-" at a line end: a trailing minus or a joining hyphen?
        if following[:1] == "-" and not (
            _is_word_char(following[1:]) or _SYMBOL_RE.match(following[1:])
        ):
            return True

    closing = _CLOSE_BRACKET_RE.match(text, end)
    if closing:
        open_end = _OPEN_AMOUNT_END_RE.search(text, max(start, end - _SIGN_WINDOW - 32), end)
        if open_end and not is_count(open_end.end("open"), end, open_end["open"], closing):
            return True

    begin = _CELLS_BEFORE_RE.match(text, start, end).end()
    amount = _AMOUNT_RE.match(text, begin)
    if amount is None:
        return False
    window = max(0, start - _SIGN_WINDOW)
    # With the match's own currency symbol, so that "$500" in "-US$500" is seen.
    head = text[window : start + (_SYMBOL_RE.match(text, start) is not None)]

    opening = _OPEN_BRACKET_RE.search(head)
    if opening:
        if closing and _AMOUNT_RE.fullmatch(text, begin, end):
            if not is_count(begin, end, opening[0], closing):
                return True
        closing_at_amount = _CLOSE_BRACKET_RE.match(text, amount.end())
        if closing_at_amount and closing_at_amount.end() <= end:
            if not is_count(begin, amount.end(), opening[0], closing_at_amount):
                return True

    sign = _SIGN_RE.search(head)
    # In a cell before the amount only an attached minus is a sign: "-$ | 5", but not "Cash - USD | 5" or "-| 5".
    if sign is None or (begin > start and (sign["space"] or (text[start] == "|" and len(sign[0]) == 1))):
        return False
    at = window + sign.start("sign")
    before = text[max(0, at - _SIGN_WINDOW) : at]
    if _ENDS_WITH_CURRENCY_RE.search(before):
        # "USD -500" and "10 USD -20 USD" are signed, but "10 USD - 20 USD" and "10 USD-20 USD" are ranges.
        return not (_ENDS_WITH_NUMBER_RE.search(before) and (sign["space"] or before[-1] != " "))
    if before and _is_word_char(before[-1]) and not sign["space"]:
        return False
    if not before or _spans_line_break(page, page_text, at - 1):
        after = amount.end()
        return not (
            sign["space"]
            and text[after : after + 1] == " "
            and text[after + 1 : after + 2].isalpha()
            and not _ENDS_WITH_CURRENCY_RE.match(text, after + 1)
            and not _spans_line_break(page, page_text, after)
        )
    return not (sign["space"] and _ENDS_WITH_NUMBER_RE.search(before))


def _has_valid_boundaries(page: _Normalized, page_text: str, start: int, end: int) -> bool:
    """Reject matches that begin or end inside a word, a number or a signed amount."""
    text = page.text
    first = text[start]
    last = text[end - 1]

    if text[start - 1 : start] == _EOL_MARK or text[end : end + 1] == _EOL_MARK:
        return False
    if first == _EOL_DIGIT_MARK:
        return False  # "-20" is not in "10-" / "20"

    if start > 0:
        prev = text[start - 1]
        if _is_word_char(first) and _is_word_char(prev):
            return False

        if first.isdigit():
            if prev == ".":
                return False
            if prev == "," and start >= 2 and text[start - 2].isdigit():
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

    return not _drops_sign(page, page_text, start, end)


def _find_matches_on_page(
    quote: _Normalized, page_num: int, page_text: str
) -> list[dict[str, int]]:
    page = _normalize_page(page_text)
    matches: list[dict[str, int]] = []
    if quote.bare not in page.bare:
        return matches
    pattern = _quote_pattern(quote.text)
    pos = 0
    while found := pattern.search(page.text, pos):
        start, end = found.span()
        if _has_valid_boundaries(page, page_text, start, end):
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
    norm_quote = _normalize(quote)
    if not norm_quote.text:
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

        status = "no_text" if page in pages and not claimed_text.strip() else "not_found"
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


# --- the words around a match -----------------------------------------------

CONTEXT_CHARS = 60  # on each side
MAX_MATCHED_CHARS = 2000


def _split_word(word: str) -> str:
    """A pattern for the word that also finds it split by a line-end hyphen."""
    return f"{_EOL_MARK}?".join(word)


# "not limited to" and "not only" do not limit what stands next to them, and "not-for-profit" is a name.
# "cannot" always counts: "cannot only" forbids something.
_CONDITION_RE = re.compile(
    rf"(?<![\w{_EOL_MARK}])(?:{_split_word('cannot')}|{_split_word('not')}(?! only\b| limited to\b|-for-profit\b)"
    rf"|(?P<other>{'|'.join(map(_split_word, ('except', 'unless', 'excluding', 'subject to', 'provided that')))}))"
    rf"(?![\w{_EOL_MARK}])|(?<=[^\W\d_]|{_EOL_MARK})n't(?!\w)",
    re.IGNORECASE,
)
_LOOKAHEAD = 16  # longer than any text that _CONDITION_RE looks for after a word
_LIST_MARKER_RE = re.compile(
    r"[\u2022\u2023\u25aa\u25cf\u25e6\u00b7]|(?:[-*]|#{1,6}|\(?(?:\d{1,2}|[a-z]|[ivx]{2,5})[.)]) ", re.I
)
_INLINE_MARKER_RE = re.compile(r"\((?:\d{1,3}|[a-z]|[ivx]{2,5})\) ", re.I)
_LAST_WORD_RE = re.compile(r"[^\W\d_]+(?:\.[^\W\d_]+)*$")
_INITIALS_RE = re.compile(r"[^\W\d_](?:\.[^\W\d_])+")  # "e.g", "U.S"
_ABBREVIATIONS = frozenset("approx art arts cf cl cls dr fig figs mr mrs ms para paras prof ref sec secs vs".split())
_ABBREVIATIONS_BEFORE_NUMBER = frozenset("ch no nos p pp vol jan feb mar apr jun jul aug sep sept oct nov dec".split())


def _sentence_break(page: _Normalized, page_text: str, index: int) -> str:
    """ "." if a sentence, list item or cell ends at this character, ";" if a clause ends there, otherwise ""."""
    text = page.text
    if text[index] == "|":
        return "."
    if text[index] != " ":
        return ""
    # A cut gap can only hide a blank line, which adds a hint; it never hides a word.
    gap = page_text[page.starts[index] : min(page.ends[index], page.starts[index] + 1000)]
    line_breaks = len((gap + "x").splitlines()) - 1
    if line_breaks > 1 or (line_breaks and _LIST_MARKER_RE.match(text, index + 1)):
        return "."
    before, following = text[max(0, index - 20) : index].lower(), text[index + 1 : index + 2]
    if before.removesuffix(" and").removesuffix(" or").endswith(";"):
        if _INLINE_MARKER_RE.match(text, index + 1):
            return "."
        if before.endswith(";"):
            return ";"
    before = before.rstrip("\"')]*_")
    if before.endswith(("!", "?")):
        return "."
    if not before.endswith(".") or following.islower():
        return ""
    word = _LAST_WORD_RE.search(before[:-1])
    if word and (
        _INITIALS_RE.fullmatch(word[0])
        or word[0] in _ABBREVIATIONS
        or (word[0] in _ABBREVIATIONS_BEFORE_NUMBER and following.isdigit())
    ):
        return ""
    return "."


def _nearest_breaks(page: _Normalized, page_text: str, indexes: range, default: int) -> tuple[int, int]:
    """The first sentence end among the indexes, and the first clause or sentence end."""
    clause = None
    for index in indexes:
        kind = _sentence_break(page, page_text, index)
        if kind and clause is None:
            clause = index
        if kind == ".":
            return index, clause
    return default, default if clause is None else clause


def match_context(page_text: str, start: int, end: int, low: int = 0, high: int | None = None) -> dict[str, Any]:
    """The words around a match of ``verify_quote``, and a hint if one of them may limit the quote.

    The hint only looks between ``low`` and ``high``, the cell or paragraph of the match, and only at listed words
    in the same sentence. It does not know what the text means.
    """
    page = _normalize_page(page_text)
    text = page.text
    first, last = bisect_left(page.starts, start), bisect_right(page.ends, end)

    left, right = max(0, first - CONTEXT_CHARS), min(len(text), last + CONTEXT_CHARS)
    if left and text[left - 1] != " ":  # do not start inside a word, unless there is nothing else
        space = text.find(" ", left, first - 1)
        left = left if space < 0 else space + 1
    if right < len(text) and text[right] != " ":
        space = text.rfind(" ", last + 1, right)
        right = right if space < 0 else space

    scan_from = max(left, bisect_left(page.starts, low))
    limit = len(text) if high is None else bisect_left(page.starts, high)
    scan_to = min(right, limit)
    sentence_from, clause_from = _nearest_breaks(page, page_text, range(first - 1, scan_from - 1, -1), scan_from - 1)
    sentence_to, clause_to = _nearest_breaks(page, page_text, range(last, scan_to), scan_to)
    reach = sentence_to
    if sentence_to == scan_to:  # cut by the window: "not" may go on as "not only" behind it
        reach = min(limit, scan_to + _LOOKAHEAD)
        reach, _ = _nearest_breaks(page, page_text, range(scan_to, reach), reach)

    quoted: set[str] = set()
    near: dict[tuple[str, str], None] = {}  # ordered, without repetition
    for found in _CONDITION_RE.finditer(text, sentence_from + 1, reach):
        name = found["other"].replace(_EOL_MARK, "").lower() if found["other"] else "not"
        if found.start() >= first and found.end() <= last:
            quoted.add(name)
        elif found.end() <= sentence_to and (
            name != "not" or (found.start() > clause_from and found.end() <= clause_to)
        ):
            near[name, "before" if found.start() < first else "after"] = None
    words = ", ".join(f'"{name}" ({side})' for name, side in near if name not in quoted)

    def shown(part: str) -> str:
        return part.replace(_EOL_MARK, "-").replace(_EOL_DIGIT_MARK, "-").strip()

    context = {
        "context_before": shown(text[left:first]),
        "matched_text": page_text[start : min(end, start + MAX_MATCHED_CHARS)],
        "context_after": shown(text[last:right]),
        "condition_warning": f"In the same sentence, outside the quote: {words}. Check whether it limits the quote."
        if words
        else None,
    }
    if end - start > MAX_MATCHED_CHARS:
        context["matched_text_truncated"] = True
    return context
