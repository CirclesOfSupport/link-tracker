"""A stand-in for the BigQuery client: the two tables as lists, the queries the service makes answered in Python."""
from __future__ import annotations


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def result(self):
        return list(self._rows)


class FakeBigQuery:
    def __init__(self, tokens_table="p.d.link_tokens", clicks_table="p.d.link_clicks", users_table="p.d.users"):
        self.tables = {tokens_table: [], clicks_table: [], users_table: []}
        self.tokens_table = tokens_table
        self.clicks_table = clicks_table
        self.users_table = users_table  # rows: {"uuid", "userType", "orgCode"}; a uuid may repeat
        self.queries = []
        self.inserts = []
        self.fail_inserts_into = set()
        self.fail_queries = False

    def query(self, sql, job_config=None):
        self.queries.append(sql)
        if self.fail_queries:
            raise RuntimeError("query failed")
        params = {p.name: (p.values if hasattr(p, "values") else p.value)
                  for p in (job_config.query_parameters if job_config else [])}
        if self.users_table in sql:
            assert "IN UNNEST(@uuids)" in sql and "GROUP BY uuid" in sql
            out = {}
            for r in self.tables[self.users_table]:
                if r["uuid"] not in params["uuids"]:
                    continue
                held = out.setdefault(r["uuid"], {"uuid": r["uuid"], "user_type": None, "org_code": None})
                for col, key in (("userType", "user_type"), ("orgCode", "org_code")):
                    v = (str(r.get(col)) if r.get(col) is not None else "").strip()
                    if v and not held[key]:
                        held[key] = v
            return _Result(list(out.values()))
        if self.tokens_table in sql:
            rows = self.tables[self.tokens_table]
            if "uuid = @uuid OR token IN UNNEST(@tokens)" in sql:
                hit = [r for r in rows if r["uuid"] == params["uuid"] or r["token"] in params["tokens"]]
            elif "token = @token" in sql:
                hit = [r for r in rows if r["token"] == params["token"]][:1]
            else:
                raise AssertionError(f"unexpected query: {sql}")
            keep = ("token", "uuid", "url", "org", "source")
            return _Result([{k: r[k] for k in keep} for r in hit])
        if self.clicks_table in sql:
            hit = [r for r in self.tables[self.clicks_table] if r["known"] and r["source"] == params["source"]]
            hit.sort(key=lambda r: r["clicked_at"])
            keep = ("clicked_at", "uuid", "org", "url", "token", "user_agent")
            return _Result([{k: r[k] for k in keep} for r in hit])
        raise AssertionError(f"unexpected query: {sql}")

    def insert_rows_json(self, table, rows, row_ids=None):
        self.inserts.append((table, list(rows)))
        if table in self.fail_inserts_into:
            return [{"index": 0, "errors": ["fake failure"]}]
        self.tables[table].extend(dict(r) for r in rows)
        return []
