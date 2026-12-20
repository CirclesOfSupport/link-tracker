"""link-tracker: tracked links for resource messages, and the log of what people tapped and answered.

Endpoints
  POST /wrap        X-Link-Secret header. Body {"uuid", "text", "org", "source"}, every string
                    value url-encoded the way flow webhook bodies are. Returns {"text", "text_1" …
                    "text_N", "segments", "links"}: the same text with each web address replaced by a
                    link for that person (and, when CALL_LINK_NUMBERS says so, a call link added after
                    each calling number), whole and cut into pieces of at most 500 characters.
  GET  /<token>     Records the tap. A web link answers 302 to the address the token was made for;
                    a call link answers a small page that opens the phone's dialer. An unknown
                    token answers 302 to the Early Alert home page. A token is 8 letters and
                    digits; any other path is not one (404, or the endpoint of that name).
  GET  /<word>/<token>  The same; the word (a tracked destination's) is for the reader and is ignored.
  GET  /c/<token>   The same, for links made before links lost their /c/.
  POST /sync        Cloud Scheduler (OIDC). Rewrites the Answers, Conversations, Clicks and Sync tabs of the log.
  GET  /health      {"status": "ok", ...} with which settings are present (never their values).

Settings (environment; none has a default that points at real infrastructure):
  LINK_SECRET       shared secret for /wrap (mounted from Secret Manager); also keys the tokens
  SERVICE_URL       this service's address: the OIDC audience for /sync and the base of the links
  LINK_BASE_URL     optional other base for web links (Early Alert's own name for them)
  CALL_LINK_BASE_URL optional base for call links; empty: LINK_BASE_URL, then SERVICE_URL
  TRACKED_LINKS     which web addresses become links, each with its word: `word=host` or
                    `word=host/path-start`, separated by semicolons; empty: every address, no word
  CALL_LINK_NUMBERS which calling numbers get a call link: empty (none, the default), "all", or a
                    list of numbers (compared by their ten digits, any separator)
  TOKENS_TABLE      project.dataset.table for tokens
  CLICKS_TABLE      project.dataset.table for clicks
  SYNC_INVOKER      the service account Cloud Scheduler signs /sync calls as
  TEXTIT_TOKEN      API token used to read the food flow's runs (Secret Manager)
  FLOW_UUIDS        the flows whose runs fill Answers and Conversations: one uuid or several, separated by a
                    comma, a semicolon or a space
  FOOD_FLOW_UUID    the earlier, single-flow form of FLOW_UUIDS; read only when FLOW_UUIDS is empty
  LOG_SHEET_ID      the workbook the log is written to (shared with the runtime account as Editor)
  LINK_SOURCE       the source whose clicks fill the Clicks tab (default "food-week")
  RUNS_AFTER        optional ISO time: only runs changed after it
  USERS_TABLE       project.dataset.table of the people's records (uuid, userType, orgCode) that gives
                    user type and org code on the log; empty: only TextIt's contact read, 30 a sync
"""
from __future__ import annotations

import hashlib
import hmac
import gc
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from urllib.parse import unquote_plus

from flask import Flask, Response, jsonify, request
from werkzeug.routing import BaseConverter
from werkzeug.urls import iri_to_uri

import auth
import linkwrap
from store import Store

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("link-tracker")

app = Flask(__name__)


class TokenConverter(BaseConverter):
    """A path segment that is a token by the service's own pattern, optionally followed by the punctuation a
    phone can take into a link (")", ".", ",", ")."), and nothing else, so `/health`, `/wrap`, `/sync` and
    every other root path keep their own answers and a probe such as `/backup12.zip` is still not found."""

    regex = "[0-9A-Za-z]{%d}(?:%s)?" % (linkwrap.TOKEN_LENGTH, linkwrap.TRAILING_PUNCTUATION)


app.url_map.converters["token"] = TokenConverter


class WordConverter(BaseConverter):
    """The word in front of a token: letters, digits and hyphens, up to 32. It decides nothing."""

    regex = "[A-Za-z0-9][A-Za-z0-9-]{0,31}"


app.url_map.converters["word"] = WordConverter

FALLBACK_URL = "https://earlyalert.me"
FLOW_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
MAX_TEXT = 20000
MAX_LINKS = 25
MAX_LOGGED_TOKEN = 64
TEL_ADDRESS = re.compile(r"^tel:\+1[2-9]\d{2}[2-9]\d{6}$")
SETTING_NUMBER = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?([2-9]\d{2})\)?[\s.-]?([2-9]\d{2})[\s.-]?(\d{4})(?!\d)")

CALL_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Early Alert</title>
<style>
body{margin:0;padding:48px 20px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;text-align:center;color:#1a1a1a;background:#fff}
p{margin:0 0 28px;font-size:20px}
a{display:block;max-width:420px;margin:0 auto;padding:22px 16px;border-radius:14px;background:#0b5394;color:#fff;font-size:26px;font-weight:600;text-decoration:none}
</style>
</head>
<body>
<p>Early Alert</p>
<a id="call" href="@TEL@">Call @SHOWN@</a>
<script>window.location.href=document.getElementById("call").getAttribute("href");</script>
</body>
</html>
"""


class RedirectResponse(Response):
    """A 302 whose Location is sent exactly as given.

    Werkzeug percent-encodes characters such as `|` in a Location header on the way out; the
    stored address `…/#googtrans(en|en)` must reach the phone unchanged.
    """

    def get_wsgi_headers(self, environ):
        headers = super().get_wsgi_headers(environ)
        headers["Location"] = self.headers["Location"]
        return headers


def setting(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


# ---------------------------------------------------------------------- shared clients
_lock = threading.Lock()
_store: Store | None = None


_sheets = None
_sheets_creds = None
_sync_lock = threading.Lock()
# Seconds a Sheets call may wait for its answer. 60 (the client's default) cut the first formats piece of
# Conversations on its first try at every sync after 12-20 05:49Z, while the same call sent again finished in
# seconds; three tries of 180 s, the waits and the rest of a sync stay inside the job's 900 s.
SHEETS_TIMEOUT = 180


def get_sheets():
    """The Sheets client, built once per process.

    Building it parses Google's Sheets API description into about 50 MiB of objects that only
    Python's occasional full collection frees, and the process keeps the memory even then. Built
    once an hour, that stopped a warm instance at its 512 MiB limit after about ten syncs. Only the
    client is kept: each sync talks to Google over a connection of its own (`sheets_http`).
    """
    global _sheets, _sheets_creds
    if _sheets is None:
        import google.auth
        from googleapiclient.discovery import build

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
        _sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
        _sheets_creds = creds
    return _sheets


def sheets_http():
    """A new, signed connection to the Sheets API, for one sync (or one more try of a call).

    The connection the client was built with sat idle for an hour between syncs; Google had
    closed it by then, and the first call of every sync broke on it (BrokenPipeError, 12-16 to
    12-19). A connection is a few kilobytes; the client above is what must not be rebuilt."""
    import google_auth_httplib2
    import httplib2

    get_sheets()
    return google_auth_httplib2.AuthorizedHttp(_sheets_creds, http=httplib2.Http(timeout=SHEETS_TIMEOUT))


def get_store() -> Store:
    global _store
    with _lock:
        if _store is None:
            from google.cloud import bigquery

            tokens, clicks, secret = setting("TOKENS_TABLE"), setting("CLICKS_TABLE"), setting("LINK_SECRET")
            if not (tokens and clicks and secret):
                raise RuntimeError("TOKENS_TABLE, CLICKS_TABLE and LINK_SECRET must be set")
            _store = Store(bigquery.Client(), tokens, clicks, token_key(secret))
        return _store


def token_key(secret: str) -> bytes:
    return hmac.new(secret.encode("utf-8"), b"link-tracker token key", hashlib.sha256).digest()


def link_base() -> str:
    """The base of web links."""
    return (setting("LINK_BASE_URL") or setting("SERVICE_URL")).rstrip("/")


def call_link_base() -> str:
    """The base of call links."""
    return (setting("CALL_LINK_BASE_URL") or link_base()).rstrip("/")


def call_link_numbers():
    """Which calling numbers get a call link: None for none (the setting empty), "all", or the set
    of ten-digit numbers the setting lists. A setting that is neither "all" nor holds a number
    gives an empty set: no call links, and /health shows 0 so the mistake can be seen."""
    raw = setting("CALL_LINK_NUMBERS")
    if not raw:
        return None
    if raw.lower() == "all":
        return "all"
    return {"".join(m.groups()) for m in SETTING_NUMBER.finditer(raw)}


def wants_call_link(numbers, digits: str) -> bool:
    return numbers == "all" or (isinstance(numbers, set) and digits in numbers)


def tracked():
    """The tracked destinations, or None when TRACKED_LINKS is empty (every address, no word)."""
    raw = setting("TRACKED_LINKS")
    return linkwrap.parse_tracked(raw)[0] if raw else None


def own_link(url: str) -> bool:
    """A link this service wrote (either base), which is never wrapped again."""
    low = url.lower()
    return any(b and low.startswith(b.lower() + "/") for b in (link_base(), call_link_base()))


def flow_uuids() -> list[str]:
    """Every flow uuid in FLOW_UUIDS, in order, each once. FOOD_FLOW_UUID is read only when
    FLOW_UUIDS is empty; a FLOW_UUIDS that holds no uuid is a mistake, not a reason to fall back."""
    raw = setting("FLOW_UUIDS") or setting("FOOD_FLOW_UUID")
    return list(dict.fromkeys(FLOW_UUID.findall(raw)))


def decoded(value) -> str:
    """Flow webhook bodies url-encode every string value; this undoes that (a space may arrive as %20 or +)."""
    if value is None:
        return ""
    return unquote_plus(str(value))


def answer(text: str, links: int):
    """The /wrap answer: the whole text, its pieces as text_1 … text_N (500 characters at most, the
    sheet-service rule, a link never cut), how many pieces, and how many links."""
    bases = [re.escape(b) for b in dict.fromkeys((link_base(), call_link_base())) if b]
    keep = re.compile("(?:" + "|".join(bases) + r")/(?:[A-Za-z0-9-]{1,32}/)?[0-9A-Za-z]+") if bases else None
    pieces = linkwrap.segment(text, keep_whole=keep)
    body = {"text": text, "segments": len(pieces), "links": links}
    for i, piece in enumerate(pieces, 1):
        body[f"text_{i}"] = piece
    return jsonify(body)


# ---------------------------------------------------------------------- routes
@app.get("/health")
def health():
    names = ["LINK_SECRET", "SERVICE_URL", "LINK_BASE_URL", "TRACKED_LINKS", "CALL_LINK_BASE_URL", "CALL_LINK_NUMBERS",
             "TOKENS_TABLE", "CLICKS_TABLE", "SYNC_INVOKER", "TEXTIT_TOKEN", "FLOW_UUIDS", "FOOD_FLOW_UUID",
             "LOG_SHEET_ID", "USERS_TABLE"]
    numbers = call_link_numbers()
    calls = "none" if numbers is None else ("all" if numbers == "all" else len(numbers))
    raw = setting("TRACKED_LINKS")
    entries, bad = linkwrap.parse_tracked(raw)
    return jsonify(status="ok", configured={n: bool(setting(n)) for n in names}, flows=len(flow_uuids()),
                   call_links=calls, tracked=(len(entries) if raw else "all"), tracked_unusable=bad)


@app.post("/wrap")
def wrap():
    secret = setting("LINK_SECRET")
    if not secret:
        return jsonify(error="not configured"), 503
    if not auth.secret_ok(secret, request.headers.get("X-Link-Secret", "")):
        return jsonify(error="unauthorized"), 401
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error="body must be a JSON object"), 400
    text = decoded(body.get("text"))
    uuid = decoded(body.get("uuid")).strip()
    org = decoded(body.get("org")).strip()
    source = decoded(body.get("source")).strip()

    if linkwrap.is_empty_text(text):
        return answer(text, 0)
    if len(text) > MAX_TEXT:
        return jsonify(error=f"text longer than {MAX_TEXT} characters"), 400
    base, call_base, numbers, entries = link_base(), call_link_base(), call_link_numbers(), tracked()
    urls = [u for _, _, u in linkwrap.find_urls(text) if not own_link(u)]
    if entries is not None:
        urls = [u for u in urls if linkwrap.tracked_word(u, entries)]
    calls = []
    if numbers is not None:
        call_lines = linkwrap.add_call_links(text, lambda d: "", lambda d: wants_call_link(numbers, d),
                                             link_prefix=call_base + "/" if call_base else "")
        if call_lines[1]:
            calls = [linkwrap.tel_address(d) for _, _, _, d in linkwrap.find_phones(text)
                     if wants_call_link(numbers, d)]
    if not urls and not calls:
        return answer(text, 0)
    if not uuid:
        return jsonify(error="uuid is required when the text has a web address or a call link"), 400
    if not base:
        return jsonify(error="not configured"), 503
    if len(set(urls)) + len(set(calls)) > MAX_LINKS:
        return jsonify(error=f"more than {MAX_LINKS} links"), 400
    try:
        tokens = get_store().tokens_for(uuid, urls + calls, org, source)
    except Exception as exc:
        log.exception("wrap: tokens not stored (uuid=%s)", uuid)
        return jsonify(error=f"tokens not stored: {type(exc).__name__}"), 502
    new_text = text
    count = 0
    if urls:
        def link_for(u):
            if u not in tokens:
                return None
            word = linkwrap.tracked_word(u, entries) if entries is not None else None
            return f"{base}/{word}/{tokens[u]}" if word else f"{base}/{tokens[u]}"

        new_text, count = linkwrap.wrap_text(text, link_for, skip_prefix=base + "/")
    if calls:
        new_text, added = linkwrap.add_call_links(
            new_text, lambda d: f"{call_base}/{tokens[linkwrap.tel_address(d)]}",
            lambda d: wants_call_link(numbers, d), link_prefix=call_base + "/")
        count += added
    log.info(json.dumps({"event": "wrap", "uuid": uuid, "org": org, "source": source, "links": count}))
    return answer(new_text, count)


@app.route("/<token:token>", methods=["GET", "HEAD"])
def tap(token):
    return click(token)


@app.route("/<word:word>/<token>", methods=["GET", "HEAD"])
def tap_with_word(word, token):
    """The word is for the reader; the token alone decides where the tap goes and what is recorded."""
    return click(token)


@app.route("/c/<path:token>", methods=["GET", "HEAD"])
def click(token):
    """The target is only ever the address stored for the token; nothing in the request can change it.
    The code is read as the leading run of the token alphabet; what follows it (a closing parenthesis, a
    full stop, a comma) is ignored, so `/hungerfree/CODE)` answers as `/hungerfree/CODE`."""
    target = FALLBACK_URL
    rec = None
    code = linkwrap.leading_token(token)
    if code:
        try:
            rec = get_store().lookup(code)
        except Exception:
            log.exception("click: lookup failed (token=%s)", code)
    stored = str(rec.get("url", "")) if rec else ""
    if stored.lower().startswith(("http://", "https://")) or TEL_ADDRESS.match(stored):
        target = stored
    else:
        rec = None

    if request.method == "GET":
        row = {
            "token": code if rec else token[:MAX_LOGGED_TOKEN],  # a known tap records its code alone
            "uuid": rec["uuid"] if rec else None,
            "url": rec["url"] if rec else None,
            "org": rec.get("org") if rec else None,
            "source": rec.get("source") if rec else None,
            "clicked_at": datetime.now(timezone.utc).isoformat(),
            "user_agent": (request.headers.get("User-Agent") or "")[:500],
            "known": rec is not None,
        }
        try:
            get_store().log_click(row)
        except Exception:
            log.exception("click row not stored: %s", json.dumps(row))
    if target.startswith("tel:"):
        return call_page(target)
    # the stored address goes out byte for byte; only one with non-ASCII characters is percent-encoded
    location = target if target.isascii() else iri_to_uri(target)
    resp = RedirectResponse(status=302, headers={"Location": location})
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def call_page(tel: str) -> Response:
    """A call link's answer: a page that hands the number to the dialer as it loads, and shows the
    number with one large link to the same `tel:` address for a phone that will not hand it off."""
    html = CALL_PAGE.replace("@TEL@", tel).replace("@SHOWN@", linkwrap.shown_number(tel[-10:]))
    resp = Response(html, status=200, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Robots-Tag"] = "noindex"
    resp.headers["Content-Security-Policy"] = ("default-src 'none'; style-src 'unsafe-inline'; "
                                               "script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'")
    return resp


@app.post("/sync")
def sync():
    invoker = setting("SYNC_INVOKER")
    caller = auth.oidc_caller(request.headers.get("Authorization", ""), setting("SERVICE_URL"))
    if caller is None:
        return jsonify(error="unauthorized"), 401
    if not invoker or caller != invoker:
        return jsonify(error="forbidden"), 403
    flows = flow_uuids()
    missing = [n for n in ("TEXTIT_TOKEN", "LOG_SHEET_ID") if not setting(n)]
    if not flows:
        missing.append("FLOW_UUIDS")
    if missing:
        return jsonify(error="not configured", missing=missing), 503

    import sync as sync_mod

    with _sync_lock:  # one sync at a time; the Sheets client is shared
        writer = sync_mod.SheetWriter(get_sheets(), setting("LOG_SHEET_ID"), http_factory=sheets_http)
        reader = sync_mod.TextItReader(setting("TEXTIT_TOKEN"))
        try:
            result = sync_mod.run_sync(reader, get_store(), writer, flows,
                                       setting("LINK_SOURCE", "food-week"), setting("RUNS_AFTER") or None,
                                       users_table=setting("USERS_TABLE") or None)
        finally:
            reader.http.close()
            writer.close()
            gc.collect()  # the runs just read are garbage now; free them before the next request
    log.info(json.dumps(dict(result, event="sync")))
    return jsonify(result), (200 if result["status"] == "ok" else 500)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
