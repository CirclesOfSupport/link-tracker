"""Where tokens and clicks are kept: two BigQuery tables, with an in-memory copy for speed.

`link_tokens` (token, uuid, url, org, source, created_at) holds one row per person and address.
`link_clicks` (token, uuid, url, org, source, clicked_at, user_agent, known) holds one row per tap.

Rows are written with streaming inserts, which a query sees at once. Each instance keeps the
tokens it has seen in memory, so a repeat tap or a repeat wrap needs no query; a token an
instance has not seen is read from the table once and kept. A token found not to exist is
remembered for a few minutes so a burst of bad links cannot become a burst of queries.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from linkwrap import make_token

log = logging.getLogger("link-tracker")

UNKNOWN_TTL_SECONDS = 300


class TokenRecord(dict):
    """token, uuid, url, org, source"""


class Store:
    def __init__(self, bq_client, tokens_table: str, clicks_table: str, token_key: bytes):
        self.bq = bq_client
        self.tokens_table = tokens_table
        self.clicks_table = clicks_table
        self.token_key = token_key
        self._lock = threading.Lock()
        self._by_token: dict[str, TokenRecord] = {}
        self._by_person_url: dict[tuple[str, str], str] = {}
        self._unknown: dict[str, float] = {}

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
    def lookup(self, token: str) -> TokenRecord | None:
        with self._lock:
            rec = self._by_token.get(token)
            if rec:
                return rec
            seen = self._unknown.get(token)
            if seen and time.monotonic() - seen < UNKNOWN_TTL_SECONDS:
                return None
        from google.cloud import bigquery

        rows = self._query(
            f"SELECT token, uuid, url, org, source FROM `{self.tokens_table}` WHERE token = @token LIMIT 1",
            [bigquery.ScalarQueryParameter("token", "STRING", token)],
        )
        if rows:
            rec = TokenRecord(rows[0])
            self._remember(rec)
            return rec
        with self._lock:
            self._unknown[token] = time.monotonic()
        return None

    def log_click(self, row: dict) -> None:
        errors = self.bq.insert_rows_json(self.clicks_table, [row])
        if errors:
            raise RuntimeError(f"click row not stored: {errors}")

    # ------------------------------------------------------------------ sync
    def clicks_for_source(self, source: str) -> list[dict]:
        from google.cloud import bigquery

        return self._query(
            f"SELECT clicked_at, uuid, org, url, token, user_agent FROM `{self.clicks_table}` "
            "WHERE known AND source = @source ORDER BY clicked_at",
            [bigquery.ScalarQueryParameter("source", "STRING", source)],
        )
