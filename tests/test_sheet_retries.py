"""The hourly sync's Sheets calls: a new connection each sync, every call tried again on a new
connection when the network or Google fails it, and the long tabs written in pieces of rows.

Google's own failures are stood in by raising, from a stand-in call, the exceptions the service
logged (BrokenPipeError on the first call of a sync, TimeoutError on the Conversations formats)
and googleapiclient's HttpError for an HTTP status."""
import http.client
import socket
import ssl

import httplib2
import pytest
from googleapiclient.errors import HttpError

import sync
from test_sync import FLOW_A, USERS, FakeSheets, _store_with_clicks, flow_run


def http_error(status):
    return HttpError(httplib2.Response({"status": status}), b'{"error": {"message": "stand-in"}}')


class FlakySheets(FakeSheets):
    """FakeSheets whose calls fail as planned: each fault is [test(kind, detail), exception, times,
    apply_first]. `kind` is get / batchUpdate / update / batchClear; `detail` is the request body
    for batchUpdate and the A1 range for update. With apply_first the call does its work and then
    raises, as a call whose answer never arrived."""

    def __init__(self, tabs=None, faults=()):
        super().__init__(tabs)
        self.faults = [list(f) + [False] * (4 - len(f)) for f in faults]
        self.tries = []  # (kind, detail) of every executed call, failed ones included

    def _flaky(self, kind, call, detail):
        work = call.fn

        def fn():
            self.tries.append((kind, detail))
            for f in self.faults:
                if f[2] > 0 and f[0](self, kind, detail):
                    f[2] -= 1
                    if f[3]:
                        work()
                    raise f[1]
            return work()
        call.fn = fn
        return call

    def get(self, spreadsheetId, fields):
        return self._flaky("get", super().get(spreadsheetId, fields), "")

    def batchUpdate(self, spreadsheetId, body):
        return self._flaky("batchUpdate", super().batchUpdate(spreadsheetId, body), body)

    def update(self, spreadsheetId, range, valueInputOption, body):
        return self._flaky("update", super().update(spreadsheetId, range, valueInputOption, body), range)

    def batchClear(self, spreadsheetId, body):
        return self._flaky("batchClear", super().batchClear(spreadsheetId, body), body)


class Conn:
    """A stand-in connection; the writer only opens it (by asking the factory) and closes it."""
    made = 0

    def __init__(self):
        Conn.made += 1
        self.n = Conn.made
        self.closed = False

    def close(self):
        self.closed = True


class Factory:
    def __init__(self):
        self.conns = []

    def __call__(self):
        c = Conn()
        self.conns.append(c)
        return c


class Reader:
    """Hands back the runs it was given; every person is known to the users table or to TextIt."""

    def __init__(self, runs, sheets=None):
        self._runs, self.sheets, self.sync_tab_seen = runs, sheets, []

    def runs(self, flow_uuid, after=None):
        if self.sheets is not None:
            self.sync_tab_seen.append(self.sheets.grid("Sync") if "Sync" in self.sheets.tabs else None)
        return list(self._runs)

    def sleep(self, s):
        pass

    def contact_fields(self, contact):
        return ("veteran", "nova")


def many_runs(n):
    return [flow_run(f"run-{i:05d}", "c-1" if i % 2 else "c-2", f"2026-12-09T15:{i // 3600 % 60:02d}:{i % 60:02d}.000000Z",
                     FLOW_A, "Food Week Part 1",
                     {"food_concerns": {"name": "food_concerns", "value": f"answer {i}", "category": "All Responses",
                                        "node": "x", "time": "2026-12-09T15:05:00Z"}})
            for i in range(n)]


def run_once(sheets, runs, factory=None, slept=None, row_batch=sync.ROW_BATCH):
    writer = sync.SheetWriter(sheets, "wb", http_factory=factory, row_batch=row_batch,
                              sleep=(slept.append if slept is not None else (lambda s: None)))
    reader = Reader(runs, sheets)
    result = sync.run_sync(reader, _store_with_clicks(), writer, [FLOW_A], "food-week", users_table=USERS)
    return result, writer, reader


def _sheet_ids(body):
    out = set()
    for r in body["requests"]:
        for key in ("repeatCell", "updateDimensionProperties"):
            if key in r:
                out.add(r[key]["range"]["sheetId"])
        if "updateSheetProperties" in r:
            out.add(r["updateSheetProperties"]["properties"]["sheetId"])
    return out


def is_conversations(sheets, kind, detail):
    """A formats call or a values piece of the Conversations tab."""
    if kind == "batchUpdate":
        tab = sheets.tabs.get("Conversations")
        return tab is not None and tab["sheetId"] in _sheet_ids(detail) and \
            any("repeatCell" in r for r in detail["requests"])
    return kind == "update" and detail.startswith("'Conversations'")


def conv_tries(sheets, kind="batchUpdate"):
    return [d for k, d in sheets.tries if k == kind and is_conversations(sheets, k, d)]


# ---------------------------------------------------------------- what may be tried again
@pytest.mark.parametrize("exc", [BrokenPipeError(32, "Broken pipe"), TimeoutError("The read operation timed out"),
                                 socket.timeout("timed out"), ConnectionResetError(104, "reset"),
                                 http.client.RemoteDisconnected("closed"), http.client.IncompleteRead(b""),
                                 ssl.SSLEOFError(8, "EOF"), httplib2.ServerNotFoundError("no dns"),
                                 http_error(429), http_error(500), http_error(502), http_error(503), http_error(504)])
def test_r7_network_and_busy_server_failures_are_tried_again(exc):
    assert sync.retryable(exc)


@pytest.mark.parametrize("exc", [http_error(400), http_error(403), http_error(404), ValueError("bug"),
                                 KeyError("replies"), RuntimeError("sheets down")])
def test_r7_other_failures_are_not(exc):
    assert not sync.retryable(exc)


# ---------------------------------------------------------------- (1) the running row
def test_r7_1_the_running_row_is_written_when_the_first_call_finds_the_connection_dead():
    """12-16 to 12-19: every sync's first call (reading the tabs) broke with BrokenPipeError."""
    sheets = FlakySheets(faults=[(lambda s, k, d: k == "get", BrokenPipeError(32, "Broken pipe"), 1)])
    factory = Factory()
    result, writer, reader = run_once(sheets, many_runs(3), factory)
    assert reader.sync_tab_seen[0][1][1] == "running"
    assert result["status"] == "ok" and result["sheets_retries"] == 1
    assert sheets.grid("Sync")[1][1] == "ok"
    assert "Sheets calls tried again: 1 (read the tabs: BrokenPipeError)" in sheets.grid("Sync")[1][6]
    first, second = factory.conns[:2]
    assert first.closed and sheets.connections[0] is first and sheets.connections[1] is second


def test_r7_1_every_call_of_a_sync_goes_over_the_sync_s_own_connection():
    sheets = FlakySheets()
    factory = Factory()
    run_once(sheets, many_runs(3), factory)
    assert len(factory.conns) == 1 and set(sheets.connections) == {factory.conns[0]}


def test_r7_1_each_sync_has_a_new_connection():
    sheets, factory = FlakySheets(), Factory()
    for _ in range(3):
        _, writer, _ = run_once(sheets, many_runs(3), factory)
        writer.close()
    assert len(factory.conns) == 3 and all(c.closed for c in factory.conns)
    assert len({id(c) for c in sheets.connections}) == 3


def test_r7_1_without_a_factory_the_client_s_own_connection_is_used():
    sheets = FlakySheets()
    run_once(sheets, many_runs(3))
    assert set(sheets.connections) == {None}


# ---------------------------------------------------------------- (2) the Conversations write in pieces
def test_r7_2_conversations_values_go_in_pieces_of_row_batch_rows():
    sheets = FlakySheets()
    result, _, _ = run_once(sheets, many_runs(2500), Factory(), row_batch=1000)
    ranges = [d for k, d in sheets.tries if k == "update" and d.startswith("'Conversations'")]
    assert ranges == ["'Conversations'!A1", "'Conversations'!A1001", "'Conversations'!A2001"]
    assert result["status"] == "ok" and result["runs"] == 2500


def test_r7_2_the_pieces_make_the_same_tab_as_one_write():
    whole, pieces = FlakySheets(), FlakySheets()
    runs = many_runs(2500)
    run_once(whole, runs, row_batch=10 ** 6)
    run_once(pieces, runs, row_batch=1000)
    for title in ("Answers", "Conversations", "Clicks"):
        assert pieces.grid(title) == whole.grid(title), title
        for key in ("wrap", "valign", "header_wrap", "widths", "bold", "frozen", "rows", "cols"):
            assert pieces.tabs[title].get(key) == whole.tabs[title].get(key), (title, key)


def test_r7_2_formats_cover_every_row_once_and_each_request_names_at_most_row_batch_rows():
    sheets = FlakySheets()
    run_once(sheets, many_runs(2500), row_batch=1000)
    t = sheets.tabs["Conversations"]
    assert set(t["valign"].values()) == {"TOP"} and len(t["valign"]) == t["cols"]  # no column MIXED
    assert "MIXED" not in t["wrap"].values() and len(t["wrap"]) == t["cols"]
    bodies = conv_tries(sheets)
    assert len(bodies) == 3  # rows 1-1000, 1001-2000, 2001-2601 (2,501 rows and the 100 spare)
    bands = []
    for body in bodies:
        rng = {(r["repeatCell"]["range"]["startRowIndex"], r["repeatCell"]["range"]["endRowIndex"])
               for r in body["requests"] if "repeatCell" in r} - {(0, 1)}
        assert len(rng) == 1
        (r1, r2), = rng
        assert r2 - r1 <= 1000
        bands.append((r1, r2))
    assert bands == [(0, 1000), (1000, 2000), (2000, t["rows"])]


def test_r7_2_heading_frozen_row_widths_and_grid_size_only_in_the_first_piece():
    sheets = FlakySheets({"Conversations": (1500, 20)})  # an older, smaller tab: the grid must grow
    run_once(sheets, many_runs(2500), row_batch=1000)
    bodies = [d["requests"] for d in conv_tries(sheets)]
    first, rest = bodies[0], bodies[1:]
    assert len(rest) == 2
    assert "rowCount" in first[0]["updateSheetProperties"]["fields"]  # the grid grows before anything is set
    assert sum(1 for r in first if "updateDimensionProperties" in r) == len(sheets.grid("Conversations")[0])
    assert sum(1 for r in first if "frozenRowCount" in r.get("updateSheetProperties", {}).get("fields", "")) == 1
    for body in rest:
        assert all("repeatCell" in r for r in body)
        assert all(r["repeatCell"]["range"]["startRowIndex"] >= 1000 for r in body)


def test_r7_2_format_requests_unchanged_for_the_whole_grid():
    """The R6 requests, called without a piece, are what they were."""
    whole = sync.format_requests(7, 120, 25, [6], [100] * 22)
    piece = sync.format_requests(7, 120, 25, [6], [100] * 22, rows=(0, 120), heading=True)
    assert whole == piece
    assert [next(iter(r)) for r in whole][:2] == ["updateSheetProperties", "repeatCell"]


def test_r7_2_a_piece_that_times_out_once_is_sent_again_and_the_sync_is_ok():
    """12-16 to 12-19: the Conversations formats call timed out about 100 s into the sync."""
    sheets = FlakySheets(faults=[(is_conversations, TimeoutError("The read operation timed out"), 1)])
    slept = []
    result, _, _ = run_once(sheets, many_runs(2500), Factory(), slept=slept, row_batch=1000)
    assert result["status"] == "ok" and result["sheets_retries"] == 1 and slept == [5]
    clean = FlakySheets()
    run_once(clean, many_runs(2500), row_batch=1000)
    assert sheets.grid("Conversations") == clean.grid("Conversations")
    assert sheets.tabs["Conversations"]["valign"] == clean.tabs["Conversations"]["valign"]
    assert "Conversations formats, rows 1-1000: TimeoutError" in sheets.grid("Sync")[1][6]


def test_r7_2_a_values_piece_whose_answer_was_lost_is_sent_again_harmlessly():
    fault = (lambda s, k, d: k == "update" and d == "'Conversations'!A1001", TimeoutError("read timed out"), 1, True)
    sheets = FlakySheets(faults=[fault])
    result, _, _ = run_once(sheets, many_runs(2500), Factory(), row_batch=1000)
    clean = FlakySheets()
    run_once(clean, many_runs(2500), row_batch=1000)
    assert result["status"] == "ok" and sheets.grid("Conversations") == clean.grid("Conversations")


def test_r7_2_three_failures_of_one_call_end_the_sync_as_an_error_with_the_reason():
    sheets = FlakySheets(faults=[(is_conversations, TimeoutError("The read operation timed out"), 3)])
    slept = []
    result, _, _ = run_once(sheets, many_runs(2500), Factory(), slept=slept, row_batch=1000)
    assert result["status"] == "error" and result["error"] == "TimeoutError: The read operation timed out"
    assert slept == [5, 20]
    assert len(conv_tries(sheets)) == 3
    row = sheets.grid("Sync")[1]
    assert row[1] == "error" and row[6].startswith("TimeoutError") and "tried again: 2" in row[6]


def test_r7_2_a_refused_request_is_not_sent_again():
    sheets = FlakySheets(faults=[(is_conversations, http_error(400), 1)])
    slept = []
    result, _, _ = run_once(sheets, many_runs(10), Factory(), slept=slept)
    assert result["status"] == "error" and slept == []
    assert len(conv_tries(sheets)) == 1


def test_r7_2_google_s_rate_limit_waits_a_minute_and_a_busy_server_five_then_twenty_seconds():
    sheets = FlakySheets(faults=[(lambda s, k, d: k == "update" and d.startswith("'Answers'"), http_error(429), 1),
                                 (is_conversations, http_error(503), 2)])
    slept = []
    result, _, _ = run_once(sheets, many_runs(10), Factory(), slept=slept)
    assert result["status"] == "ok" and slept == [sync.RATE_WAIT, 5, 20]


def test_r7_2_a_new_tab_whose_answer_was_lost_is_not_added_twice():
    is_add = (lambda s, k, d: k == "batchUpdate" and any("addSheet" in r for r in d["requests"])
              and d["requests"][0]["addSheet"]["properties"]["title"] == "Conversations")
    sheets = FlakySheets(faults=[(is_add, TimeoutError("timed out"), 1, True)])
    result, _, _ = run_once(sheets, many_runs(10), Factory())
    assert result["status"] == "ok" and list(sheets.tabs).count("Conversations") == 1
    assert len(sheets.grid("Conversations")) == 11
    adds = [d for k, d in sheets.tries if is_add(sheets, k, d)]
    assert len(adds) == 2  # the lost answer, then the refused duplicate; the tab read back and used


def test_r7_the_retry_waits_and_tries_are_what_the_handoff_says():
    assert sync.RETRY_WAITS == (5, 20) and sync.ROW_BATCH == 1000 and sync.RATE_WAIT == 60


# ---------------------------------------------------------------- the time a call takes, in the log
class Clock:
    def __init__(self, step):
        self.now, self.step = 0.0, step

    def __call__(self):
        self.now += self.step
        return self.now


def test_r7_a_slow_call_is_logged_with_its_time_and_a_quick_one_is_not(caplog):
    caplog.set_level("INFO", logger="link-tracker")
    slow = sync.SheetWriter(FlakySheets(), "wb", clock=Clock(30.0))
    slow.write_tab("Answers", ["a"], [["1"]])
    assert any("sheets: Answers rows 1-2 took 30 s (try 1)" in r.getMessage() for r in caplog.records)
    caplog.clear()
    quick = sync.SheetWriter(FlakySheets(), "wb", clock=Clock(1.0))
    quick.write_tab("Answers", ["a"], [["1"]])
    assert not any("took" in r.getMessage() for r in caplog.records)


def test_r7_a_failed_try_logs_how_long_it_waited(caplog):
    caplog.set_level("INFO", logger="link-tracker")
    sheets = FlakySheets(faults=[(lambda s, k, d: k == "get", TimeoutError("The read operation timed out"), 1)])
    sync.SheetWriter(sheets, "wb", sleep=lambda s: None, clock=Clock(60.0)).write_tab("Answers", ["a"], [["1"]])
    assert any("read the tabs failed after 60 s (TimeoutError" in r.getMessage() for r in caplog.records)


def test_r7_the_wait_for_a_sheets_answer_is_180_seconds():
    import main
    assert main.SHEETS_TIMEOUT == 180
