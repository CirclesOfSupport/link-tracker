"""The food-week log: rows from runs and clicks, whole-tab writes, and the Sync tab — Sheets and TextIt stood in."""
import pytest

import sync
from fake_bq import FakeBigQuery
from store import Store


# ---------------------------------------------------------------- stand-ins
class _Call:
    def __init__(self, fn, sheets=None):
        self.fn = fn
        self.sheets = sheets

    def execute(self, http=None):
        if self.sheets is not None:
            self.sheets.connections.append(http)
        return self.fn()


class FakeSheets:
    """Enough of the Sheets API: tabs with a grid size and a cell map."""

    def __init__(self, tabs=None):
        self.tabs = {}  # title -> {"sheetId", "rows", "cols", "cells": {(r, c): v}}
        for title, (rows, cols) in (tabs or {}).items():
            self.tabs[title] = {"sheetId": len(self.tabs) + 1, "rows": rows, "cols": cols, "cells": {}}
        self.calls = []
        self.fail = False
        self.format_cells = 0  # cells named by every format request sent
        self.connections = []  # the connection each executed call went over (None: the client's own)

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, spreadsheetId, fields):
        self.calls.append("get")
        return _Call(lambda: {"sheets": [{"properties": {
            "sheetId": t["sheetId"], "title": title,
            "gridProperties": {"rowCount": t["rows"], "columnCount": t["cols"]}}} for title, t in self.tabs.items()]}, self)

    def batchUpdate(self, spreadsheetId, body):
        self.calls.append("batchUpdate")

        def run():
            replies = []
            touched = set()

            def p_title(t):
                return next(title for title, x in self.tabs.items() if x is t)

            for req in body["requests"]:
                if "addSheet" in req:
                    p = req["addSheet"]["properties"]
                    if p["title"] in self.tabs:  # Google: HTTP 400, a sheet with that name already exists
                        raise ValueError(f"A sheet with the name \"{p['title']}\" already exists")
                    sid = len(self.tabs) + 1
                    self.tabs[p["title"]] = {"sheetId": sid, "rows": p["gridProperties"]["rowCount"],
                                             "cols": p["gridProperties"]["columnCount"], "cells": {},
                                             "frozen": p["gridProperties"].get("frozenRowCount", 0),
                                             "wrap": {}, "bold": set()}
                    replies.append({"addSheet": {"properties": {"sheetId": sid, "title": p["title"]}}})
                    continue
                if "repeatCell" in req:
                    rc = req["repeatCell"]
                    rng = rc["range"]
                    t = next(t for t in self.tabs.values() if t["sheetId"] == rng["sheetId"])
                    assert rng["endRowIndex"] <= t["rows"] and rng["endColumnIndex"] <= t["cols"], "format outside grid"
                    fmt = rc["cell"]["userEnteredFormat"]
                    self.format_cells += (rng["endRowIndex"] - rng["startRowIndex"]) * (
                        rng["endColumnIndex"] - rng["startColumnIndex"])
                    if rc["fields"] == "userEnteredFormat.textFormat.bold":
                        assert (rng["startRowIndex"], rng["endRowIndex"]) == (0, 1)
                        t.setdefault("bold", set()).update(range(rng["startColumnIndex"], rng["endColumnIndex"]))
                    else:
                        key = {"userEnteredFormat.wrapStrategy": ("wrap", "wrapStrategy"),
                               "userEnteredFormat.verticalAlignment": ("valign", "verticalAlignment")}[rc["fields"]]
                        cell_fmt = t.setdefault("cell_fmt", {})  # (row, col) 0-based -> {"wrap": .., "valign": ..}
                        for r in range(rng["startRowIndex"], rng["endRowIndex"]):
                            for c in range(rng["startColumnIndex"], rng["endColumnIndex"]):
                                cell_fmt.setdefault((r, c), {})[key[0]] = fmt[key[1]]
                        touched.add(p_title(t))
                    replies.append({})
                    continue
                if "updateDimensionProperties" in req:
                    u = req["updateDimensionProperties"]
                    rng = u["range"]
                    t = next(t for t in self.tabs.values() if t["sheetId"] == rng["sheetId"])
                    assert rng["dimension"] == "COLUMNS" and u["fields"] == "pixelSize"
                    assert rng["endIndex"] <= t["cols"], "width outside the grid"
                    for c in range(rng["startIndex"], rng["endIndex"]):
                        t.setdefault("widths", {})[c] = u["properties"]["pixelSize"]
                    replies.append({})
                    continue
                p = req["updateSheetProperties"]["properties"]
                t = next(t for t in self.tabs.values() if t["sheetId"] == p["sheetId"])
                if req["updateSheetProperties"]["fields"] == "gridProperties.frozenRowCount":
                    t["frozen"] = p["gridProperties"]["frozenRowCount"]
                else:
                    t["rows"], t["cols"] = p["gridProperties"]["rowCount"], p["gridProperties"]["columnCount"]
                replies.append({})
            for title in touched:
                self._summarise(self.tabs[title])
            return {"replies": replies}
        return _Call(run, self)

    @staticmethod
    def _summarise(t):
        """Per column, from the cell formats: `wrap` over the body (rows 2 on), `header_wrap` on row 1,
        `valign` over every row; "MIXED" where the rows of a column do not all carry the same one, or
        some carry none."""
        cell_fmt = t.get("cell_fmt", {})
        for c in range(t["cols"]):
            for name, key, rows in (("wrap", "wrap", range(1, t["rows"])), ("valign", "valign", range(t["rows"]))):
                got = {cell_fmt.get((r, c), {}).get(key) for r in rows}
                if got == {None}:
                    continue
                t.setdefault(name, {})[c] = got.pop() if len(got) == 1 else "MIXED"
            head = cell_fmt.get((0, c), {}).get("wrap")
            if head is not None:
                t.setdefault("header_wrap", {})[c] = head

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
        return _Call(run, self)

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
        return _Call(run, self)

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
WHO = {"c-1": ("veteran", "nova"), "c-2": ("student-med", "wsu")}


def test_conversation_rows_one_per_run_declared_results_first():
    headers, rows, extra = sync.conversation_rows([R1, R2], WHO)
    declared = [h for key in sync.DECLARED_RESULTS for h in (key, f"{key} category", f"{key} time (ET)")]
    assert headers[:9] == sync.CONVERSATION_BASE_HEADERS and headers[9:36] == declared
    assert headers[36:] == ["result", "result category", "result time (ET)",
                            "result_2", "result_2 category", "result_2 time (ET)",
                            "result_10", "result_10 category", "result_10 time (ET)"]
    assert extra == ["result", "result_2", "result_10"]
    assert rows[0][:9] == ["c-2", "student-med", "wsu", "run-2", "2026-12-09 09:00:00", "2026-12-09 09:00:00", "", "",
                           ""]
    assert rows[0][9:] == [""] * 36  # a run with no answers is still a row
    assert rows[1][:9] == ["c-1", "veteran", "nova", "run-1", "2026-12-09 10:00:00", "2026-12-09 10:00:00",
                           "2026-12-10 12:00:01", "completed", ""]
    assert rows[1][36:] == ["4", "Number Only", "2026-12-09 10:05:00", "=HYPERLINK(\"x\")", "All Responses",
                            "2026-12-10 11:00:00", "later", "All Responses", "2026-12-10 12:00:00"]


def test_contact_names_never_reach_the_log():
    headers, rows, _ = sync.conversation_rows([R1, R2], WHO)
    assert "Someone" not in str(rows) and "name" not in headers
    assert "Someone" not in str(sync.person_rows([R1, R2], WHO))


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
    bq.tables[bq.users_table] += [{"uuid": "c-1", "userType": "veteran", "orgCode": "nova"},
                                  {"uuid": "c-2", "userType": "student-med", "orgCode": "wsu"}]
    return Store(bq, bq.tokens_table, bq.clicks_table, b"k" * 32)


USERS = "p.d.users"


def test_run_sync_writes_three_tabs():
    sheets = FakeSheets()
    http = FakeHTTP([FakeResp(200, {"results": [R1, R2], "next": None})])
    result = sync.run_sync(sync.TextItReader("t", session=http, sleep=lambda s: None), _store_with_clicks(),
                           sync.SheetWriter(sheets, "wb"), "flow-1", "food-week",
                           users_table=USERS)
    assert result == {"status": "ok", "people": 2, "runs": 2, "clicks": 1, "result_columns": 12, "no_type_or_org": 0,
                      "detail": "[flow-1]: 2 runs; results not in the declared list (on Conversations after the "
                                "declared ones): result, result_2, result_10; people with no user type or org code: 0"}
    assert len(sheets.grid("Answers")) == 3 and sheets.grid("Answers")[0] == sync.PERSON_HEADERS
    assert len(sheets.grid("Conversations")) == 3
    assert sheets.grid("Clicks") == [sync.CLICK_HEADERS,
                                     ["2026-12-09 10:10:00", "c-1", "nova", "https://example.org/a", "Tok00001", "Phone"]]
    status = sheets.grid("Sync")
    assert status[0] == sync.SYNC_HEADERS and status[1][1:6] == ["ok", "2", "2", "1", "12"]


def test_run_sync_twice_is_the_same_tabs():
    sheets = FakeSheets()
    store = _store_with_clicks()
    for _ in range(2):
        http = FakeHTTP([FakeResp(200, {"results": [R1, R2], "next": None})])
        sync.run_sync(sync.TextItReader("t", session=http, sleep=lambda s: None), store,
                      sync.SheetWriter(sheets, "wb"), "flow-1", "food-week",
                           users_table=USERS)
    assert len(sheets.grid("Answers")) == 3 and len(sheets.grid("Conversations")) == 3
    assert len(sheets.grid("Clicks")) == 2


def test_a_failed_sync_says_so_in_the_sync_tab():
    sheets = FakeSheets()
    http = FakeHTTP([FakeResp(401)])
    result = sync.run_sync(sync.TextItReader("t", session=http, sleep=lambda s: None), _store_with_clicks(),
                           sync.SheetWriter(sheets, "wb"), "flow-1", "food-week",
                           users_table=USERS)
    assert result["status"] == "error" and "401" in result["error"]
    assert sheets.grid("Sync")[1][1] == "error" and "401" in sheets.grid("Sync")[1][6]
    assert "Answers" not in sheets.tabs and "Conversations" not in sheets.tabs  # nothing half-written


def test_a_sheet_that_cannot_be_written_is_an_error():
    sheets = FakeSheets()
    sheets.fail = True
    http = FakeHTTP([FakeResp(200, {"results": [R1], "next": None})])
    result = sync.run_sync(sync.TextItReader("t", session=http, sleep=lambda s: None), _store_with_clicks(),
                           sync.SheetWriter(sheets, "wb"), "flow-1", "food-week",
                           users_table=USERS)
    assert result["status"] == "error"


# ---------------------------------------------------------------- more than one flow, one row per run
FLOW_A = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
FLOW_B = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"


def flow_run(uuid, contact, created, flow_uuid, flow_name, values=None, modified=None):
    r = run(uuid, contact, created, values, modified=modified)
    r["flow"] = {"uuid": flow_uuid, "name": flow_name}
    r["contact"]["urn"] = "tel:+15555550100"
    r["contact"]["urn_display"] = "(555) 555-0100"
    r["path"] = [{"node": "n1", "time": created}] * 40
    r["start"] = None
    r["responded"] = True
    return r


A1 = flow_run("run-a1", "c-1", "2026-12-09T15:00:00.000000Z", FLOW_A, "Food Week Part 1",
              {"food_confidence": {"name": "food_confidence", "value": "6", "category": "0-8", "node": "x",
                                   "time": "2026-12-09T15:05:00Z"}})
B1 = flow_run("run-b1", "c-1", "2026-12-10T15:00:00.000000Z", FLOW_B, "Food Week Part 2",
              {"food_tried": {"name": "food_tried", "value": "Y", "category": "Yes", "node": "y",
                              "time": "2026-12-10T15:02:00Z"}})
A2 = flow_run("run-a2", "c-2", "2026-12-09T16:00:00.000000Z", FLOW_A, "Food Week Part 1")


def reader_for(pages_by_flow, slept=None):
    """A reader whose stand-in HTTP answers each flow's pages in the order the flows are asked for."""
    responses = []
    for pages in pages_by_flow:
        for i, results in enumerate(pages):
            nxt = "https://textit.com/api/v2/runs.json?cursor=next" if i + 1 < len(pages) else None
            responses.append(FakeResp(200, {"results": results, "next": nxt}))
    http = FakeHTTP(responses)
    return sync.TextItReader("t", session=http, sleep=(slept.append if slept is not None else (lambda s: None))), http


def test_two_flows_fill_the_tabs_and_each_conversation_names_its_flow():
    sheets = FakeSheets()
    reader, http = reader_for([[[A1, A2]], [[B1]]])
    result = sync.run_sync(reader, _store_with_clicks(), sync.SheetWriter(sheets, "wb"), [FLOW_A, FLOW_B], "food-week",
                           users_table=USERS)
    assert result["status"] == "ok" and result["runs"] == 3 and result["people"] == 2
    grid = sheets.grid("Conversations")
    assert grid[0][:12] == sync.CONVERSATION_BASE_HEADERS + ["food_confidence", "food_confidence category",
                                                             "food_confidence time (ET)"]
    assert [(r[3], r[8]) for r in grid[1:]] == [("run-a1", "Food Week Part 1"), ("run-a2", "Food Week Part 1"),
                                                ("run-b1", "Food Week Part 2")]
    tried = grid[0].index("food_tried")
    assert grid[1][9:12] == ["6", "0-8", "2026-12-09 10:05:00"] and grid[1][tried] == ""
    assert grid[3][tried:tried + 3] == ["Y", "Yes", "2026-12-10 10:02:00"]
    people = sheets.grid("Answers")
    assert [r[0] for r in people[1:]] == ["c-1", "c-2"]
    assert people[1][3] == "6" and people[1][13] == "Y" and people[1][12] == "Yes"


def test_each_flow_is_read_once_and_by_flow_only():
    reader, http = reader_for([[[A1]], [[B1]]])
    sync.run_sync(reader, _store_with_clicks(), sync.SheetWriter(FakeSheets(), "wb"),
                  [FLOW_A, FLOW_B, FLOW_A], "food-week", runs_after="2026-12-08T00:00:00Z", users_table=USERS)
    assert [c[1] for c in http.calls] == [{"flow": FLOW_A, "after": "2026-12-08T00:00:00Z"},
                                          {"flow": FLOW_B, "after": "2026-12-08T00:00:00Z"}]


def test_the_sync_row_counts_runs_per_flow_and_shows_a_flow_with_none():
    sheets = FakeSheets()
    reader, _ = reader_for([[[A1, A2]], [[]]])
    result = sync.run_sync(reader, _store_with_clicks(), sync.SheetWriter(sheets, "wb"), [FLOW_A, FLOW_B], "food-week",
                           users_table=USERS)
    detail = f"Food Week Part 1 [{FLOW_A}]: 2 runs; [{FLOW_B}]: 0 runs; people with no user type or org code: 0"
    assert sheets.grid("Sync")[1][1:] == ["ok", "2", "2", "1", "9", detail] and result["detail"] == detail


def test_a_run_with_no_flow_name_shows_the_flow_uuid():
    reader, _ = reader_for([[[run("run-9", "c-9", "2026-12-09T15:00:00Z")]]])
    _, rows, _ = sync.conversation_rows(reader.runs(FLOW_A), {})
    assert rows[0][8] == FLOW_A


def test_the_reader_keeps_only_what_the_log_uses():
    reader, _ = reader_for([[[A1]]])
    kept = reader.runs(FLOW_A)[0]
    assert set(kept) == {"uuid", "contact", "flow", "created_on", "modified_on", "exited_on", "exit_type", "values"}
    assert kept["contact"] == {"uuid": "c-1"} and kept["flow"] == {"uuid": FLOW_A, "name": "Food Week Part 1"}
    assert kept["values"] == {"food_confidence": {"name": "food_confidence", "value": "6", "category": "0-8",
                                                  "time": "2026-12-09T15:05:00Z"}}
    assert "Someone" not in str(kept) and "555" not in str(kept) and "path" not in kept


# finding 7: a run the runs read returns twice is one row
@pytest.mark.parametrize("order", ["newer first", "older first"])
def test_f7_a_run_returned_twice_is_one_row(order):
    older = flow_run("run-a1", "c-1", "2026-12-09T15:00:00.000000Z", FLOW_A, "Food Week Part 1",
                     modified="2026-12-09T15:00:00.000000Z")
    newer = flow_run("run-a1", "c-1", "2026-12-09T15:00:00.000000Z", FLOW_A, "Food Week Part 1",
                     {"food_confidence": {"name": "food_confidence", "value": "9", "category": "9-10", "node": "x",
                                          "time": "2026-12-09T15:07:00Z"}}, modified="2026-12-09T15:07:00.000000Z")
    pages = [[newer, A2], [older]] if order == "newer first" else [[older, A2], [newer]]
    sheets = FakeSheets()
    reader, _ = reader_for([pages])
    result = sync.run_sync(reader, _store_with_clicks(), sync.SheetWriter(sheets, "wb"), [FLOW_A], "food-week",
                           users_table=USERS)
    grid = sheets.grid("Conversations")
    assert result["runs"] == 2 and [r[3] for r in grid[1:]] == ["run-a1", "run-a2"]
    assert grid[1][5] == "2026-12-09 10:07:00" and grid[1][9] == "9"  # the copy that changed last
    assert sheets.grid("Sync")[1][6].startswith(f"Food Week Part 1 [{FLOW_A}]: 2 runs;")


def test_f7_the_same_run_twice_is_one_row_on_both_tabs():
    assert len(sync.conversation_rows([R1, R1, R2], {})[1]) == 2 and len(sync.person_rows([R1, R1, R2], {})) == 2


# finding 2: a sync that is running, or was stopped, can be seen in the workbook
class WatchingReader:
    """Reads nothing; notes what the Sync tab said at the moment the sync asked TextIt for runs."""

    def __init__(self, sheets, then=None):
        self.sheets, self.then, self.seen = sheets, then, []

    def runs(self, flow_uuid, after=None):
        self.seen.append(self.sheets.grid("Sync") if "Sync" in self.sheets.tabs else None)
        if self.then:
            raise self.then
        return []


def test_f2_the_sync_tab_says_running_before_the_first_read():
    sheets = FakeSheets()
    reader = WatchingReader(sheets)
    from datetime import datetime, timezone
    sync.run_sync(reader, _store_with_clicks(), sync.SheetWriter(sheets, "wb"), [FLOW_A], "food-week",
                  now=datetime(2026, 12, 9, 15, 20, tzinfo=timezone.utc))
    assert reader.seen == [[sync.SYNC_HEADERS, ["2026-12-09 10:20:00", "running", "", "", "", "", sync.RUNNING_DETAIL]]]
    assert sheets.grid("Sync")[1][:6] == ["2026-12-09 10:20:00", "ok", "0", "0", "1", "9"]  # replaced at the end
    assert len(sheets.grid("Sync")) == 2


def test_f2_a_sync_stopped_part_way_leaves_running():
    sheets = FakeSheets()
    sync.run_sync(WatchingReader(sheets), _store_with_clicks(), sync.SheetWriter(sheets, "wb"), [FLOW_A], "food-week")
    assert sheets.grid("Sync")[1][1] == "ok"

    class Stopped(BaseException):  # what the code cannot catch: the instance or the request being ended
        pass

    with pytest.raises(Stopped):
        sync.run_sync(WatchingReader(sheets, then=Stopped()), _store_with_clicks(), sync.SheetWriter(sheets, "wb"),
                      [FLOW_A], "food-week")
    assert sheets.grid("Sync")[1][1] == "running" and sheets.grid("Sync")[1][6] == sync.RUNNING_DETAIL


def test_f2_a_failed_sync_replaces_running_with_the_reason():
    sheets = FakeSheets()
    result = sync.run_sync(WatchingReader(sheets, then=RuntimeError("HTTP 401")), _store_with_clicks(),
                           sync.SheetWriter(sheets, "wb"), [FLOW_A], "food-week")
    assert result["status"] == "error" and sheets.grid("Sync")[1][1] == "error"
    assert "HTTP 401" in sheets.grid("Sync")[1][6] and "detail" not in result


def test_f2_the_sync_goes_on_when_the_running_row_cannot_be_written():
    sheets = FakeSheets()
    real_update, calls = sheets.update, []

    def first_update_fails(**kw):
        calls.append(kw["range"])
        if len(calls) == 1:
            return _Call(lambda: (_ for _ in ()).throw(RuntimeError("sheets blip")))
        return real_update(**kw)

    sheets.update = first_update_fails
    reader, _ = reader_for([[[A1]]])
    result = sync.run_sync(reader, _store_with_clicks(), sync.SheetWriter(sheets, "wb"), [FLOW_A], "food-week",
                           users_table=USERS)
    assert result["status"] == "ok" and len(sheets.grid("Answers")) == 2 and sheets.grid("Sync")[1][1] == "ok"
