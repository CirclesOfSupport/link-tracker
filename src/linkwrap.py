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

Phone numbers are never changed. When call links are switched on, a call link is ADDED at the
end of the line that holds a calling number (see `add_call_links`). A phone number here is:

- ten digits in one of two shapes, `NXX-NXX-XXXX` or `(NXX) NXX-XXXX` (the space after the
  bracket may be left out), where N is 2-9; optionally led by `1` or `+1` and a space or a
  hyphen (`1-866-348-6479`, `+1 (866) 348-6479`);
- not touching another letter, digit, `+` or hyphen-and-digit on either side, so nothing shorter
  (`211`, `247211`), nothing longer and no zip code or room number is one;
- not inside a web address.

A number on a line that tells the reader to text it (the line begins with the word "Text", after
any list marker such as `-`, `*`, `(3)` or `3.`) is for texting, not calling, and gets no link.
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
# A tapped code: exactly TOKEN_LENGTH characters of the alphabet at the start, not followed by another one.
LEADING_TOKEN = re.compile(r"([0-9A-Za-z]{%d})(?![0-9A-Za-z])" % TOKEN_LENGTH)
# What a phone may take into a link after the code when the text puts the link in brackets or ends a sentence.
TRAILING_PUNCTUATION = r"[)\].,;:!?'\"]+"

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


def leading_token(value: str) -> str | None:
    """The code in a tapped path segment: the leading run of the service's own alphabet, when it is exactly
    the length the service issues; anything after it is ignored. Some phones take the closing parenthesis
    of "(https://go.../word/CODE)" into the link, or a full stop or comma after it. None when the segment
    does not start with a code ("ZZZZ999", a 9-character run, "-abc")."""
    m = LEADING_TOKEN.match(value or "")
    return m.group(1) if m else None


def wrap_text(text: str, link_for, skip_prefix: str = "") -> tuple[str, int]:
    """Replace each address in `text` with `link_for(address)`.

    Addresses that already start with `skip_prefix` (a tracked link) are left as they are, and so
    is any address `link_for` answers None for (one that is not tracked).
    Returns the new text and how many addresses were replaced.
    """
    out = []
    last = 0
    count = 0
    for start, end, url in find_urls(text):
        if skip_prefix and url.lower().startswith(skip_prefix.lower()):
            continue
        link = link_for(url)
        if link is None:
            continue
        out.append(text[last:start])
        out.append(link)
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


# ---------------------------------------------------------------------- phone numbers
PHONE = re.compile(
    r"(?<![\w+])"
    r"(?:\+?1[ -])?"
    r"(?:\(([2-9]\d{2})\) ?|([2-9]\d{2})-)"
    r"([2-9]\d{2})-(\d{4})"
    r"(?![\w+]|-\d)"
)
TEXT_LINE = re.compile(r"^[ \t]*(?:(?:[-*\u2022\u2013]|\(\d+\)|\d+[.)])[ \t]*)*text\b", re.IGNORECASE)


def tel_address(digits: str) -> str:
    """The address a call link is stored under: `tel:+1` and the ten digits."""
    return "tel:+1" + digits


def shown_number(digits: str) -> str:
    """Ten digits the way people write them: 866-348-6479."""
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"


def _line_bounds(text: str, pos: int) -> tuple[int, int]:
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    return start, (len(text) if end < 0 else end)


def find_phones(text: str) -> list[tuple[int, int, str, str]]:
    """Every calling number in `text` as (start, end, as typed, ten digits), in order.

    Numbers inside a web address and numbers on a line that says to text them are left out.
    """
    url_spans = [(a, b) for a, b, _ in find_urls(text)]
    found = []
    for m in PHONE.finditer(text):
        if any(a < m.end() and m.start() < b for a, b in url_spans):
            continue
        line_start, line_end = _line_bounds(text, m.start())
        if TEXT_LINE.match(text[line_start:line_end]):
            continue
        digits = (m.group(1) or m.group(2)) + m.group(3) + m.group(4)
        found.append((m.start(), m.end(), m.group(0), digits))
    return found


def add_call_links(text: str, link_for, wanted, link_prefix: str = "") -> tuple[str, int]:
    """Add a call link at the end of each line that holds a wanted calling number.

    `link_for(digits)` gives the link for a number; `wanted(digits)` says whether it gets one. The
    link goes after the line's last character that is not a space or a tab. One number on a line:
    ` Tap to call: <link>`. Two or more: ` Tap to call <number as typed>: <link>` for each, in
    order. A line that already holds a link starting with `link_prefix` is left as it is, so a text
    wrapped twice does not get a second set. Returns the new text and how many links were added.
    """
    by_line: dict[int, list[tuple[str, str]]] = {}
    ends: dict[int, int] = {}
    for start, _, typed, digits in find_phones(text):
        if not wanted(digits):
            continue
        line_start, line_end = _line_bounds(text, start)
        if link_prefix and link_prefix.lower() in text[line_start:line_end].lower():
            continue
        by_line.setdefault(line_start, []).append((typed, digits))
        ends[line_start] = line_end
    out, last, count = [], 0, 0
    for line_start in sorted(by_line):
        end = ends[line_start]
        while end > line_start and text[end - 1] in " \t\r":
            end -= 1
        numbers = by_line[line_start]
        if len(numbers) == 1:
            added = f" Tap to call: {link_for(numbers[0][1])}"
        else:
            added = "".join(f" Tap to call {typed}: {link_for(digits)}" for typed, digits in numbers)
        out.append(text[last:end])
        out.append(added)
        last = end
        count += len(numbers)
    out.append(text[last:])
    return "".join(out), count


# ---------------------------------------------------------------------- tracked destinations
WORD = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def _bare_host(host: str) -> str:
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def parse_tracked(raw: str) -> tuple[list[tuple[str, str, str]], int]:
    """The tracked destinations a TRACKED_LINKS value names, and how many of its entries were unusable.

    Entries are separated by semicolons, commas or white space. Each is `word=destination`, where the
    word is 1 to 32 lower-case letters, digits and hyphens (not starting with a hyphen) and the
    destination is a host (`feedingamerica.org`; a leading `www.` is ignored) or a host and the start of
    a path (`earlyalert.me/share-veteran-stories`). Returns [(word, host, path start)] in the order given.
    """
    entries, bad = [], 0
    for item in re.split(r"[;,\s]+", raw or ""):
        if not item:
            continue
        word, sep, dest = item.partition("=")
        dest = re.sub(r"^https?://", "", dest.strip(), flags=re.IGNORECASE)
        host, slash, path = dest.partition("/")
        host = _bare_host(host)
        if not sep or not WORD.match(word) or not _HOST.match(host):
            bad += 1
            continue
        entries.append((word, host, ("/" + path) if slash and path else ""))
    return entries, bad


def tracked_word(url: str, entries) -> str | None:
    """The word of the tracked destination `url` falls under, or None when it is not tracked.

    A url matches an entry when its host, less a leading `www.`, is the entry's host and its path starts
    with the entry's path start (case as typed). When several entries match, the longest path start wins.
    """
    m = re.match(r"^https?://([^/?#:]+)(?::\d+)?([^?#]*)", url, re.IGNORECASE)
    if not m:
        return None
    host, path = _bare_host(m.group(1)), m.group(2) or "/"
    best = None
    for word, e_host, e_path in entries:
        if host == e_host and path.startswith(e_path) and (best is None or len(e_path) > len(best[1])):
            best = (word, e_path)
    return best[0] if best else None
