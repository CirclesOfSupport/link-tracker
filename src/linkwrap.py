"""Finding the web addresses in a resource text and putting a tracked link in each one's place.

Resource texts are typed by hand into the resource sheet, so a web address can sit inside
parentheses, end a sentence, or carry parentheses of its own
(`https://www.unitedfoodbank.org/get-help/find-food/#googtrans(en|en)`). The rules here:

- An address starts at `http://` or `https://` (any letter case) and runs to the next
  whitespace or one of `<>"`, or the end of the text.
- Trailing punctuation that ends a sentence or a clause is not part of the address:
  `. , ; : ! ? ' ’ ”` and a straight double quote.
- A closing `)`, `]` or `}` at the end is part of the address only when the address opened
  one of its own; an unmatched closing bracket belongs to the text around it.
- An address with nothing after the scheme is left alone.
- Everything that is not an address (phone numbers, email addresses, plain domains with no
  scheme, spacing, line breaks) is returned byte for byte.
"""
from __future__ import annotations

import hashlib
import hmac
import re

SCHEME = re.compile(r"https?://", re.IGNORECASE)
STOP_CHARS = set('<>"')
TRAILING_PUNCT = set(".,;:!?'’”")
PAIRS = {")": "(", "]": "[", "}": "{"}

TOKEN_LENGTH = 8
ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
TOKEN_PATTERN = re.compile(r"^[0-9A-Za-z]{%d}$" % TOKEN_LENGTH)

EMPTY_TEXTS = {"", "n/a"}


def is_empty_text(text: str) -> bool:
    """True for text that carries no resource: empty, whitespace, or "N/A" (any case)."""
    return text.strip().lower() in EMPTY_TEXTS


def _trim(candidate: str) -> str:
    """Remove trailing punctuation and unmatched closing brackets from a raw address run."""
    while candidate:
        last = candidate[-1]
        if last in TRAILING_PUNCT:
            candidate = candidate[:-1]
            continue
        if last in PAIRS:
            opener = PAIRS[last]
            if candidate.count(last) > candidate.count(opener):
                candidate = candidate[:-1]
                continue
        break
    return candidate


def find_urls(text: str) -> list[tuple[int, int, str]]:
    """Every web address in `text` as (start, end, address), in order of appearance."""
    found = []
    pos = 0
    while True:
        m = SCHEME.search(text, pos)
        if not m:
            break
        start = m.start()
        end = m.end()
        while end < len(text) and not text[end].isspace() and text[end] not in STOP_CHARS:
            end += 1
        url = _trim(text[start:end])
        if len(url) > (m.end() - m.start()):
            found.append((start, start + len(url), url))
            pos = start + len(url)
        else:
            pos = m.end()
    return found


def make_token(key: bytes, uuid: str, url: str, attempt: int = 0) -> str:
    """The token for one person and one address: the same inputs always give the same token.

    `attempt` moves to the next token when a token is already held by another person or address.
    """
    msg = f"{uuid}\n{url}\n{attempt}".encode("utf-8")
    number = int.from_bytes(hmac.new(key, msg, hashlib.sha256).digest(), "big")
    chars = []
    for _ in range(TOKEN_LENGTH):
        number, rem = divmod(number, len(ALPHABET))
        chars.append(ALPHABET[rem])
    return "".join(chars)


def is_token(value: str) -> bool:
    return bool(TOKEN_PATTERN.match(value or ""))


def wrap_text(text: str, link_for, skip_prefix: str = "") -> tuple[str, int]:
    """Replace each address in `text` with `link_for(address)`.

    Addresses that already start with `skip_prefix` (a tracked link) are left as they are.
    Returns the new text and how many addresses were replaced.
    """
    out = []
    last = 0
    count = 0
    for start, end, url in find_urls(text):
        if skip_prefix and url.lower().startswith(skip_prefix.lower()):
            continue
        out.append(text[last:start])
        out.append(link_for(url))
        last = end
        count += 1
    out.append(text[last:])
    return "".join(out), count


SEGMENT_MAX = 500
_SECTION_SPLIT = re.compile(r"\n\s*\n|(?=\(\d+\)\s)")


def segment(text: str, keep_whole=None, max_chars: int = SEGMENT_MAX) -> list[str]:
    """Cut a message into pieces of at most `max_chars`, the way sheet-service does for resource cells.

    The same rule as sheet-service's `segment_value()`: split on blank lines and before `(N) ` item
    markers, trim each section and drop empty ones, pack sections joined by a blank line into pieces of
    at most `max_chars`, and cut a section longer than that into `max_chars` pieces. One difference: a
    piece is never cut inside a match of `keep_whole` (a tracked link); the cut moves to just before it.
    """
    sections = [p.strip() for p in _SECTION_SPLIT.split(text or "")]
    sections = [p for p in sections if p]
    segments: list[str] = []
    current = ""

    def hard_split(t: str) -> None:
        while len(t) > max_chars:
            cut = max_chars
            if keep_whole is not None:
                for m in keep_whole.finditer(t):
                    if m.start() < cut < m.end():
                        cut = m.start() or max_chars
                        break
            segments.append(t[:cut].strip())
            t = t[cut:]
        if t.strip():
            segments.append(t.strip())

    for section in sections:
        if len(section) > max_chars:
            if current.strip():
                segments.append(current.strip())
            current = ""
            hard_split(section)
            continue
        candidate = (current + "\n\n" + section) if current else section
        if len(candidate) > max_chars:
            if current.strip():
                segments.append(current.strip())
            current = section
        else:
            current = candidate
    if current.strip():
        segments.append(current.strip())
    return segments
