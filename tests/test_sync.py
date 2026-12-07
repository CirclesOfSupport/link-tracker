"""The food-week log: rows from runs and clicks, whole-tab writes, and the Sync tab — Sheets and TextIt stood in."""
import pytest

import sync
from fake_bq import FakeBigQuery
from store import Store


# ---------------------------------------------------------------- stand-ins
class _Call:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class FakeSheets:
    """Enough of the Sheets API: tabs with a grid size and a cell map."""

    def __init__(self, tabs=None):
        self.tabs = {}  # title -> {"sheetId", "rows", "cols", "cells": {(r, c): v}}
        for title, (rows, cols) in (tabs or {}).items():
            self.tabs[title] = {"sheetId": len(self.tabs) + 1, "rows": rows, "cols": cols, "cells": {}}
        self.calls = []
        self.fail = False

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, spreadsheetId, fields):
        self.calls.append("get")
        return _Call(lambda: {"sheets": [{"properties": {
            "sheetId": t["sheetId"], "title": title,
            "gridProperties": {"rowCount": t["rows"], "columnCount": t["cols"]}}} for title, t in self.tabs.items()]})

    def batchUpdate(self, spreadsheetId, body):
        self.calls.append("batchUpdate")

        def run():
            for req in body["requests"]:
                if "addSheet" in req:
                    p = req["addSheet"]["properties"]
                    self.tabs[p["title"]] = {"sheetId": len(self.tabs) + 1, "rows": p["gridProperties"]["rowCount"],
                                             "cols": p["gridProperties"]["columnCount"], "cells": {}}
                else:
                    p = req["updateSheetProperties"]["properties"]
                    t = next(t for t in self.tabs.values() if t["sheetId"] == p["sheetId"])
                    t["rows"], t["cols"] = p["gridProperties"]["rowCount"], p["gridProperties"]["columnCount"]
            return {}
        return _Call(run)

    @staticmethod
    def _parse(a1):
        import re
        title, rng = a1.rsplit("!", 1)
        title = title.strip("'")
        m = re.fullmatch(r"([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?", rng)
        def col(s):
            n = 0
            for ch in s:
                n = n * 26 + ord(ch) - 64
            return n
        r1, c1 = int(m.group(2)), col(m.group(1))
        r2, c2 = (int(m.group(4)), col(m.group(3))) if m.group(3) else (r1, c1)
        return title, r1, c1, r2, c2

    def update(self, spreadsheetId, range, valueInputOption, body):
        self.calls.append("update")
        assert valueInputOption == "RAW"

        def run():
            if self.fail:
                raise RuntimeError("sheets down")
            title, r1, c1, _, _ = self._parse(range)
            t = self.tabs[title]
            for i, row in enumerate(body["values"]):
                for j, v in enumerate(row):
                    r, c = r1 + i, c1 + j
                    assert r <= t["rows"] and c <= t["cols"], "write outside the grid"
                    t["cells"][(r, c)] = v
            return {}
        return _Call(run)

    def batchClear(self, spreadsheetId, body):
        self.calls.append("batchClear")

        def run():
            for a1 in body["ranges"]:
                title, r1, c1, r2, c2 = self._parse(a1)
                t = self.tabs[title]
                assert r2 <= t["rows"] and c2 <= t["cols"], "clear outside the grid"
                for key in [k for k in t["cells"] if r1 <= k[0] <= r2 and c1 <= k[1] <= c2]:
                    del t["cells"][key]
            return {}
        return _Call(run)

    def grid(self, title):
        t = self.tabs[title]
        cells = {k: v for k, v in t["cells"].items() if v != ""}
        if not cells:
            return []
        rows = max(k[0] for k in cells)
        cols = max(k[1] for k in cells)
        return [[t["cells"].get((r, c), "") for c in range(1, cols + 1)] for r in range(1, rows + 1)]


class FakeResp:
    def __init__(self, status, body=None, text=""):
        self.status_code = status
        self._body = body
        self.text = text

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, timeout=None, headers=None):
        self.calls.append((url, params, headers))
        return self.responses.pop(0)


def run(uuid, contact, created, values=None, modified=None, exited=None, exit_type=None):
    return {"uuid": uuid, "contact": {"uuid": contact, "name": "Someone"}, "created_on": created,
            "modified_on": modified or created, "exited_on": exited, "exit_type": exit_type, "values": values or {}}


R1 = run("run-1", "c-1", "2026-12-09T15:00:00.000000Z",
         {"result": {"name": "Result", "value": "4", "category": "Number Only", "time": "2026-12-09T15:05:00Z"},
          "result_2": {"name": "Result 2", "value": "=HYPERLINK(\"x\")", "category": "All Responses",
                       "time": "2026-12-10T16:00:00Z"},
          "result_10": {"name": "Result 10", "value": "later", "category": "All Responses",
                        "time": "2026-12-10T17:00:00Z"}},
         exited="2026-12-10T17:00:01Z", exit_type="completed")
R2 = run("run-2", "c-2", "2026-12-09T14:00:00.000000Z")


# ---------------------------------------------------------------- rows
def test_answer_rows_one_per_run_with_every_result():
    headers, rows = sync.answer_rows([R1, R2])
    assert headers == ["uuid", "run", "run start (ET)", "last change (ET)", "exited (ET)", "exit type",
                       "Result", "Result category", "Result time (ET)",
                       "Result 2", "Result 2 category", "Result 2 time (ET)",
                       "Result 10", "Result 10 category", "Result 10 time (ET)"]
    assert rows[0][:6] == ["c-2", "run-2", "2026-12-09 09:00:00", "2026-12-09 09:00:00", "", ""]
    assert rows[0][6:] == [""] * 9  # a run with no answers is still a row
    assert rows[1] == ["c-1", "run-1", "2026-12-09 10:00:00", "2026-12-09 10:00:00", "2026-12-10 12:00:01",
                       "completed", "4", "Number Only", "2026-12-09 10:05:00",
                       "=HYPERLINK(\"x\")", "All Responses", "2026-12-10 11:00:00",
                       "later", "All Responses", "2026-12-10 12:00:00"]


def test_contact_names_never_reach_the_log():
    headers, rows = sync.answer_rows([R1, R2])
    assert "Someone" not in str(rows) and "name" not in headers


def test_eastern_time_through_daylight_saving():
    assert sync.to_et("2026-07-01T16:00:00Z") == "2026-07-01 12:00:00"
    assert sync.to_et("2026-12-01T16:00:00Z") == "2026-12-01 11:00:00"
    assert sync.to_et("") == "" and sync.to_et(None) == ""


# ---------------------------------------------------------------- sheet writes
def test_write_tab_adds_a_missing_tab_and_writes_raw():
    sheets = FakeSheets()
    w = sync.SheetWriter(sheets, "wb")
    w.write_tab("Answers", ["a", "b"], [["1", "=2"]])
    assert sheets.grid("Answers") == [["a", "b"], ["1", "=2"]]


def test_write_tab_grows_the_grid():
    sheets = FakeSheets({"Answers": (5, 2)})
    w = sync.SheetWriter(sheets, "wb")
    rows = [[str(i), "x", "y"] for i in range(50)]
    w.write_tab("Answers", ["n", "a", "b"], rows)
    assert len(sheets.grid("Answers")) == 51 and sheets.tabs["Answers"]["cols"] == 3


def test_write_tab_clears_what_a_longer_wider_write_left():
    sheets = FakeSheets()
    w = sync.SheetWriter(sheets, "wb")
    w.write_tab("Answers", ["a", "b", "c"], [["1", "2", "3"], ["4", "5", "6"], ["7", "8", "9"]])
    w.write_tab("Answers", ["a", "b"], [["1", "2"]])
    assert sheets.grid("Answers") == [["a", "b"], ["1", "2"]]


def test_write_tab_order_is_write_then_clear():
    sheets = FakeSheets({"Answers": (200, 10)})
    sync.SheetWriter(sheets, "wb").write_tab("Answers", ["a"], [["1"]])
    assert sheets.calls == ["get", "update", "batchClear"]


# ---------------------------------------------------------------- TextIt reader
def test_runs_reads_every_page_flow_only_and_honours_429():
    page2 = "https://textit.com/api/v2/runs.json?cursor=abc"
    http = FakeHTTP([
        FakeResp(200, {"results": [R1], "next": page2}),
        FakeResp(429, text='{"detail":"Request was throttled. Expected available in 7 seconds."}'),
        FakeResp(200, {"results": [R2], "next": None}),
    ])
    slept = []
    reader = sync.TextItReader("tok", session=http, sleep=slept.append)
    assert [r["uuid"] for r in reader.runs("flow-1", after="2026-12-08T00:00:00Z")] == ["run-1", "run-2"]
    assert http.calls[0][1] == {"flow": "flow-1", "after": "2026-12-08T00:00:00Z"}
    assert "contact" not in http.calls[0][1]
    assert http.calls[0][2] == {"Authorization": "Token tok"}
    assert http.calls[1][1] is None and http.calls[1][0] == page2
    assert 10 in slept  # 7 + 3


def test_runs_gives_up_after_repeated_5xx():
    http = FakeHTTP([FakeResp(500)] * 6)
    reader = sync.TextItReader("tok", session=http, sleep=lambda s: None, max_retries=5)
    with pytest.raises(RuntimeError):
        reader.runs("flow-1")


# ---------------------------------------------------------------- the whole sync
def _store_with_clicks():
    bq = FakeBigQuery()
    bq.tables[bq.clicks_table] += [
        {"token": "Tok00001", "uuid": "c-1", "url": "https://example.org/a", "org": "nova", "source": "food-week",
         "clicked_at": "2026-12-09T15:10:00+00:00", "user_agent": "Phone", "known": True},
        {"token": "Tok00002", "uuid": "c-9", "url": "https://example.org/b", "org": "x", "source": "other-week",
         "clicked_at": "2026-12-09T15:11:00+00:00", "user_agent": "Phone", "known": True},
        {"token": "Junk0000", "uuid": None, "url": None, "org": None, "source": None,
         "clicked_at": "2026-12-09T15:12:00+00:00", "user_agent": "Bot", "known": False},
    ]
    return Store(bq, bq.tokens_table, bq.clicks_table, b"k" * 32)


def test_run_sync_writes_three_tabs():
    sheets = FakeSheets()
    http = FakeHTTP([FakeResp(200, {"results": [R1, R2], "next": None})])
    result = sync.run_sync(sync.TextItReader("t", session=http, sleep=lambda s: None), _store_with_clicks(),
                           sync.SheetWriter(sheets, "wb"), "flow-1", "food-week")
    assert result == {"status": "ok", "runs": 2, "clicks": 1, "result_columns": 3}
    assert len(sheets.grid("Answers")) == 3
    assert sheets.grid("Clicks") == [sync.CLICK_HEADERS,
                                     ["2026-12-09 10:10:00", "c-1", "nova", "https://example.org/a", "Tok00001", "Phone"]]
    status = sheets.grid("Sync")
    assert status[0] == sync.SYNC_HEADERS and status[1][1:5] == ["ok", "2", "1", "3"]


def test_run_sync_twice_is_the_same_tabs():
    sheets = FakeSheets()
    store = _store_with_clicks()
    for _ in range(2):
        http = FakeHTTP([FakeResp(200, {"results": [R1, R2], "next": None})])
        sync.run_sync(sync.TextItReader("t", session=http, sleep=lambda s: None), store,
                      sync.SheetWriter(sheets, "wb"), "flow-1", "food-week")
    assert len(sheets.grid("Answers")) == 3 and len(sheets.grid("Clicks")) == 2


def test_a_failed_sync_says_so_in_the_sync_tab():
    sheets = FakeSheets()
    http = FakeHTTP([FakeResp(401)])
    result = sync.run_sync(sync.TextItReader("t", session=http, sleep=lambda s: None), _store_with_clicks(),
                           sync.SheetWriter(sheets, "wb"), "flow-1", "food-week")
    assert result["status"] == "error" and "401" in result["error"]
    assert sheets.grid("Sync")[1][1] == "error" and "401" in sheets.grid("Sync")[1][5]
    assert "Answers" not in sheets.tabs  # nothing half-written


def test_a_sheet_that_cannot_be_written_is_an_error():
    sheets = FakeSheets()
    sheets.fail = True
    http = FakeHTTP([FakeResp(200, {"results": [R1], "next": None})])
    result = sync.run_sync(sync.TextItReader("t", session=http, sleep=lambda s: None), _store_with_clicks(),
                           sync.SheetWriter(sheets, "wb"), "flow-1", "food-week")
    assert result["status"] == "error"
