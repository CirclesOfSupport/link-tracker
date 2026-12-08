"""link-tracker: tracked links for resource messages, and the log of what people tapped and answered.

Endpoints
  POST /wrap        X-Link-Secret header. Body {"uuid", "text", "org", "source"}, every string
                    value url-encoded the way flow webhook bodies are. Returns {"text", "text_1" …
                    "text_N", "segments", "links"}: the same text with each web address replaced by a
                    tracked link for that person, whole and cut into pieces of at most 500 characters.
  GET  /c/<token>   Records the tap and answers 302 to the address the token was made for.
                    An unknown token answers 302 to the Early Alert home page.
  POST /sync        Cloud Scheduler (OIDC). Rewrites the Answers, Clicks and Sync tabs of the log.
  GET  /health      {"status": "ok", ...} with which settings are present (never their values).

Settings (environment; none has a default that points at real infrastructure):
  LINK_SECRET       shared secret for /wrap (mounted from Secret Manager); also keys the tokens
  SERVICE_URL       this service's address: the OIDC audience for /sync and the base of the links
  LINK_BASE_URL     optional other base for the links (a short custom address later)
  TOKENS_TABLE      project.dataset.table for tokens
  CLICKS_TABLE      project.dataset.table for clicks
  SYNC_INVOKER      the service account Cloud Scheduler signs /sync calls as
  TEXTIT_TOKEN      API token used to read the food flow's runs (Secret Manager)
  FLOW_UUIDS        the flows whose runs fill the Answers tab: one uuid or several, separated by a
                    comma, a semicolon or a space
  FOOD_FLOW_UUID    the earlier, single-flow form of FLOW_UUIDS; read only when FLOW_UUIDS is empty
  LOG_SHEET_ID      the workbook the log is written to (shared with the runtime account as Editor)
  LINK_SOURCE       the source whose clicks fill the Clicks tab (default "food-week")
  RUNS_AFTER        optional ISO time: only runs changed after it
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from urllib.parse import unquote_plus

from flask import Flask, Response, jsonify, request
from werkzeug.urls import iri_to_uri

import auth
import linkwrap
from store import Store

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("link-tracker")

app = Flask(__name__)

FALLBACK_URL = "https://earlyalert.me"
FLOW_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
MAX_TEXT = 20000
MAX_LINKS = 25
MAX_LOGGED_TOKEN = 64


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
    return (setting("LINK_BASE_URL") or setting("SERVICE_URL")).rstrip("/")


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
    sheet-service rule, a tracked link never cut), how many pieces, and how many links."""
    base = link_base()
    keep = re.compile(re.escape(base) + r"/c/[0-9A-Za-z]+") if base else None
    pieces = linkwrap.segment(text, keep_whole=keep)
    body = {"text": text, "segments": len(pieces), "links": links}
    for i, piece in enumerate(pieces, 1):
        body[f"text_{i}"] = piece
    return jsonify(body)


# ---------------------------------------------------------------------- routes
@app.get("/health")
def health():
    names = ["LINK_SECRET", "SERVICE_URL", "TOKENS_TABLE", "CLICKS_TABLE", "SYNC_INVOKER",
             "TEXTIT_TOKEN", "FLOW_UUIDS", "FOOD_FLOW_UUID", "LOG_SHEET_ID"]
    return jsonify(status="ok", configured={n: bool(setting(n)) for n in names}, flows=len(flow_uuids()))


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
    base = link_base()
    urls = [u for _, _, u in linkwrap.find_urls(text) if not (base and u.lower().startswith(base.lower()))]
    if not urls:
        return answer(text, 0)
    if not uuid:
        return jsonify(error="uuid is required when the text has a web address"), 400
    if not base:
        return jsonify(error="not configured"), 503
    if len(set(urls)) > MAX_LINKS:
        return jsonify(error=f"more than {MAX_LINKS} web addresses"), 400
    try:
        tokens = get_store().tokens_for(uuid, urls, org, source)
    except Exception as exc:
        log.exception("wrap: tokens not stored (uuid=%s)", uuid)
        return jsonify(error=f"tokens not stored: {type(exc).__name__}"), 502
    new_text, count = linkwrap.wrap_text(text, lambda u: f"{base}/c/{tokens[u]}", skip_prefix=base)
    log.info(json.dumps({"event": "wrap", "uuid": uuid, "org": org, "source": source, "links": count}))
    return answer(new_text, count)


@app.route("/c/<path:token>", methods=["GET", "HEAD"])
def click(token):
    """The target is only ever the address stored for the token; nothing in the request can change it."""
    target = FALLBACK_URL
    rec = None
    if linkwrap.is_token(token):
        try:
            rec = get_store().lookup(token)
        except Exception:
            log.exception("click: lookup failed (token=%s)", token)
    if rec and str(rec.get("url", "")).lower().startswith(("http://", "https://")):
        target = rec["url"]
    else:
        rec = None

    if request.method == "GET":
        row = {
            "token": token[:MAX_LOGGED_TOKEN],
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
    # the stored address goes out byte for byte; only one with non-ASCII characters is percent-encoded
    location = target if target.isascii() else iri_to_uri(target)
    resp = RedirectResponse(status=302, headers={"Location": location})
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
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

    import google.auth
    from googleapiclient.discovery import build

    import sync as sync_mod

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
    writer = sync_mod.SheetWriter(build("sheets", "v4", credentials=creds, cache_discovery=False),
                                  setting("LOG_SHEET_ID"))
    reader = sync_mod.TextItReader(setting("TEXTIT_TOKEN"))
    result = sync_mod.run_sync(reader, get_store(), writer, flows,
                               setting("LINK_SOURCE", "food-week"), setting("RUNS_AFTER") or None)
    log.info(json.dumps(dict(result, event="sync")))
    return jsonify(result), (200 if result["status"] == "ok" else 500)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
