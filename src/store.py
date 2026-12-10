"""Where tokens and clicks are kept: two BigQuery tables, with an in-memory copy for speed.

`link_tokens` (token, uuid, url, org, source, created_at) holds one row per person and address.
`link_clicks` (token, uuid, url, org, source, clicked_at, user_agent, known) holds one row per tap.

Rows are written with streaming inserts, which a query sees at once. Each instance keeps the
tokens it has seen in memory, so a repeat tap or a repeat wrap needs no query; a token an
instance has not seen is read from the table once and kept.

Codes that do not exist are held to a fixed cost, because anyone can ask for any code:
- a code found not to exist is remembered for five minutes, so asking for it again needs no query;
- the remembered codes are dropped when they are older than that, and never number more than
  `UNKNOWN_MAX_REMEMBERED` (the oldest go first);
- a code this instance has not seen is looked up only while fewer than `UNKNOWN_LOOKUP_LIMIT`
  lookups in the last `UNKNOWN_LOOKUP_WINDOW_SECONDS` are in flight or came back unknown. Past
  that the answer is "unknown" with no query, and nothing is remembered. A code already in
  memory is never limited.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone

from linkwrap import make_token

log = logging.getLogger("link-tracker")

UNKNOWN_TTL_SECONDS = 300
UNKNOWN_MAX_REMEMBERED = 1000
# Kept above the eight worker threads an instance runs, so real taps arriving together on a
# new instance are never turned away when no unknown code has been asked for.
UNKNOWN_LOOKUP_LIMIT = 10
UNKNOWN_LOOKUP_WINDOW_SECONDS = 60


class TokenRecord(dict):
    """token, uuid, url, org, source"""


class Store:
    def __init__(self, bq_client, tokens_table: str, clicks_table: str, token_key: bytes,
                 clock=None):
        self.bq = bq_client
        self.tokens_table = tokens_table
        self.clicks_table = clicks_table
        self.token_key = token_key
        self._clock = clock or (lambda: time.monotonic())
        self._lock = threading.Lock()
        self._by_token: dict[str, TokenRecord] = {}
        self._by_person_url: dict[tuple[str, str], str] = {}
        self._unknown: OrderedDict[str, float] = OrderedDict()  # code -> when it was found unknown, oldest first
        self._unknown_lookups: deque[float] = deque()  # when each lookup came back unknown, oldest first
        self._lookups_in_flight = 0
        self._limit_logged_at: float | None = None

    # ------------------------------------------------------------------ cache
    def _remember(self, rec: TokenRecord) -> None:
        with self._lock:
            self._by_token.setdefault(rec["token"], rec)
            self._by_person_url.setdefault((rec["uuid"], rec["url"]), rec["token"])
            self._unknown.pop(rec["token"], None)

    # ------------------------------------------------------------------ queries
    def _query(self, sql: str, params: list) -> list[dict]:
        from google.cloud import bigquery

        job_config = bigquery.QueryJobConfig(query_parameters=params)
        return [dict(r) for r in self.bq.query(sql, job_config=job_config).result()]

    def _load_for(self, uuid: str, tokens: list[str]) -> None:
        """Read every row for this person and every row holding one of `tokens`."""
        from google.cloud import bigquery

        sql = (
            f"SELECT token, uuid, url, org, source FROM `{self.tokens_table}` "
            "WHERE uuid = @uuid OR token IN UNNEST(@tokens)"
        )
        rows = self._query(sql, [
            bigquery.ScalarQueryParameter("uuid", "STRING", uuid),
            bigquery.ArrayQueryParameter("tokens", "STRING", tokens),
        ])
        for row in rows:
            self._remember(TokenRecord(row))

    # ------------------------------------------------------------------ wrap
    def tokens_for(self, uuid: str, urls: list[str], org: str, source: str) -> dict[str, str]:
        """The token for each address for this person, creating and storing the ones that are new."""
        wanted = list(dict.fromkeys(urls))
        with self._lock:
            missing = [u for u in wanted if (uuid, u) not in self._by_person_url]
        if missing:
            first_choice = [make_token(self.token_key, uuid, u) for u in missing]
            self._load_for(uuid, first_choice)

        result: dict[str, str] = {}
        new_rows = []
        now = datetime.now(timezone.utc).isoformat()
        for url in wanted:
            with self._lock:
                token = self._by_person_url.get((uuid, url))
            if token:
                result[url] = token
                continue
            attempt = 0
            while True:
                token = make_token(self.token_key, uuid, url, attempt)
                with self._lock:
                    held = self._by_token.get(token)
                if held is None and attempt > 0:
                    # a later choice was never part of the lookup; check it before taking it
                    self._load_for(uuid, [token])
                    with self._lock:
                        held = self._by_token.get(token)
                if held is None:
                    break
                if held["uuid"] == uuid and held["url"] == url:
                    break
                attempt += 1
            if held is None:
                rec = TokenRecord(token=token, uuid=uuid, url=url, org=org, source=source)
                new_rows.append(dict(rec, created_at=now))
                self._remember(rec)
            result[url] = token

        if new_rows:
            try:
                errors = self.bq.insert_rows_json(
                    self.tokens_table, new_rows, row_ids=[r["token"] for r in new_rows]
                )
            except Exception as exc:  # network or API failure: nothing may point at an unstored token
                errors = [str(exc)]
            if errors:
                with self._lock:
                    for r in new_rows:
                        self._by_token.pop(r["token"], None)
                        self._by_person_url.pop((r["uuid"], r["url"]), None)
                raise RuntimeError(f"token rows not stored: {errors}")
        return result

    # ------------------------------------------------------------------ redirect
    def _drop_expired(self, now: float) -> None:
        """Forget unknown codes older than five minutes and unknown lookups older than the window. Lock held."""
        while self._unknown and now - next(iter(self._unknown.values())) >= UNKNOWN_TTL_SECONDS:
            self._unknown.popitem(last=False)
        while self._unknown_lookups and now - self._unknown_lookups[0] >= UNKNOWN_LOOKUP_WINDOW_SECONDS:
            self._unknown_lookups.popleft()

    def lookup(self, token: str) -> TokenRecord | None:
        with self._lock:
            rec = self._by_token.get(token)
            if rec:
                return rec
            now = self._clock()
            self._drop_expired(now)
            if token in self._unknown:
                return None
            if len(self._unknown_lookups) + self._lookups_in_flight >= UNKNOWN_LOOKUP_LIMIT:
                if self._limit_logged_at is None or now - self._limit_logged_at >= UNKNOWN_LOOKUP_WINDOW_SECONDS:
                    self._limit_logged_at = now
                    log.warning(json.dumps({"event": "unknown_limit", "limit": UNKNOWN_LOOKUP_LIMIT,
                                            "window_seconds": UNKNOWN_LOOKUP_WINDOW_SECONDS}))
                return None
            self._lookups_in_flight += 1
        from google.cloud import bigquery

        rows = None
        try:
            rows = self._query(
                f"SELECT token, uuid, url, org, source FROM `{self.tokens_table}` WHERE token = @token LIMIT 1",
                [bigquery.ScalarQueryParameter("token", "STRING", token)],
            )
        finally:
            with self._lock:
                self._lookups_in_flight -= 1
                if rows is not None and not rows:  # the table answered, and the code is not in it
                    now = self._clock()
                    self._unknown_lookups.append(now)
                    self._unknown.pop(token, None)
                    self._unknown[token] = now
                    while len(self._unknown) > UNKNOWN_MAX_REMEMBERED:
                        self._unknown.popitem(last=False)
        if rows:
            rec = TokenRecord(rows[0])
            self._remember(rec)
            return rec
        return None

    def log_click(self, row: dict) -> None:
        errors = self.bq.insert_rows_json(self.clicks_table, [row])
        if errors:
            raise RuntimeError(f"click row not stored: {errors}")

    # ------------------------------------------------------------------ sync
    def user_records(self, users_table: str, uuids: list[str]) -> dict[str, tuple[str, str]]:
        """{uuid: (user type, org code)} for the uuids the users table holds. The table can hold a
        uuid more than once: any non-empty value is taken."""
        from google.cloud import bigquery

        if not uuids:
            return {}
        rows = self._query(
            "SELECT uuid, "
            "ARRAY_AGG(NULLIF(TRIM(CAST(userType AS STRING)), '') IGNORE NULLS LIMIT 1)[SAFE_OFFSET(0)] AS user_type, "
            "ARRAY_AGG(NULLIF(TRIM(CAST(orgCode AS STRING)), '') IGNORE NULLS LIMIT 1)[SAFE_OFFSET(0)] AS org_code "
            f"FROM `{users_table}` WHERE uuid IN UNNEST(@uuids) GROUP BY uuid",
            [bigquery.ArrayQueryParameter("uuids", "STRING", list(uuids))],
        )
        return {r["uuid"]: (r.get("user_type") or "", r.get("org_code") or "") for r in rows}

    def clicks_for_source(self, source: str) -> list[dict]:
        from google.cloud import bigquery

        return self._query(
            f"SELECT clicked_at, uuid, org, url, token, user_agent FROM `{self.clicks_table}` "
            "WHERE known AND source = @source ORDER BY clicked_at",
            [bigquery.ScalarQueryParameter("source", "STRING", source)],
        )
