"""The food-week log: every run of the food flows and every tracked tap, written to a Google Sheet.

Each sync rebuilds the tabs from their sources, so a row is never duplicated and a run that
changes later (a reply the next day) is simply rewritten:

- `Answers` — one row per person (contact uuid) with at least one run of the flows in the list:
  who they are (user type, org code), the first-day answers and the next-day answers side by
  side, and where each conversation stands. The 22 headings are declared here
  (`PERSON_HEADERS`); nothing in the runs can add, remove or move one.
- `Conversations` — one row per run, the raw record: uuid, user type, org code, run, run start,
  last change, exited, exit type, flow, then value / category / time for each result in the
  declared order (`DECLARED_RESULTS`). A result the list does not declare goes after the
  declared ones, by name, never between them, and the Sync row names it. A run is keyed by its
  own uuid: if the runs read returns it twice, the later copy is the row.
- `Clicks` — one row per tap on a tracked link of this source, read from the clicks table.
- `Sync` — the latest sync: when it started, whether it is still running, worked or failed,
  and what it wrote. The row says `running` from the moment a sync starts until it ends, so
  a sync that was stopped part-way leaves `running` beside an old time.

User type and org code come from the person's record: one read of the users table for every
uuid in the sync, then TextIt's contacts read for a uuid that table does not hold (someone who
signed up today), paced like the runs read and capped at `CONTACT_LOOKUP_CAP` a sync. A person
neither source knows gets blanks and is counted on the Sync row.

A tab is written from A1 over what was there, in pieces of `ROW_BATCH` rows, and anything past
the new end is cleared last, so a reader never sees a half-empty tab. Values are written RAW: a
reply that starts with `=` stays text and is never run as a formula. Times are US Eastern, the
way Early Alert reads them. On `Answers` and `Conversations` the service also sets the formats
at every write: row 1 frozen, bold and wrapped, the typed-answer columns wrapped, every other
column clipped, every cell aligned to the top, and each column's width (a format set by hand
stays with the column position, so it would drift whenever a column moved). The formats are
sent in the same row pieces as the values.

Every Sheets call is tried up to three times when it fails the way a network or a busy server
fails (a timeout, a dropped connection, HTTP 429 or 5xx), on a new connection each time. Every
call of a sync is the same whole-row write or format, so sending one again changes nothing that
the first one did. The Sync row names the calls that needed another try.
"""
from __future__ import annotations

import http.client
import logging
import math
import re
import ssl
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("link-tracker")

ET = ZoneInfo("America/New_York")
TEXTIT_BASE = "https://textit.com/api/v2"

ANSWERS_TAB = "Answers"
CONVERSATIONS_TAB = "Conversations"
CLICKS_TAB = "Clicks"
SYNC_TAB = "Sync"

# The food flow's results, in conversation order. Conversations shows them in this order; a result
# not in this list goes after them.
DECLARED_RESULTS = ("food_confidence", "food_confidence_band", "food_concerns", "food_user_type",
                    "food_will_reach_out", "food_follow_up_due", "food_tried", "food_helped", "food_barrier")
# Results whose value is the person's own words: their value columns wrap.
TYPED_RESULTS = ("food_concerns", "food_will_reach_out", "food_tried", "food_helped", "food_barrier")

PERSON_HEADERS = [
    "uuid", "user type", "org code",
    "food confidence (0-10)", "confidence band", "confidence answered (ET)",
    "main concerns", "main concerns answered (ET)",
    "resources sent (ET)",
    "will reach out (students)", "will reach out answered (ET)",
    "next-day question sent (ET)",
    "tried a resource", "tried a resource (reply as typed)", "tried a resource answered (ET)",
    "got the help needed", "got the help answered (ET)",
    "what got in the way", "what got in the way answered (ET)",
    "first-day conversation", "next-day conversation", "last change (ET)",
]
PERSON_WRAP = (6, 9, 13, 15, 17)  # main concerns, will reach out, tried (as typed), got the help, what got in the way
CONVERSATION_BASE_HEADERS = ["uuid", "user type", "org code", "run", "run start (ET)", "last change (ET)",
                             "exited (ET)", "exit type", "flow"]
CLICK_HEADERS = ["clicked (ET)", "uuid", "org", "link", "token", "user agent"]
SYNC_HEADERS = ["last sync (ET)", "status", "people", "runs", "clicks", "result columns", "detail"]

NEXT_DAY = "Next Day"          # food_follow_up_due's category on a next-day run
NO_RESPONSE = "No Response"    # the category a wait that timed out saves, with no value
NO_REPLY = "no reply"          # what "tried a resource" reads then
STATUS = {"": "waiting", "completed": "completed", "interrupted": "interrupted", "expired": "expired"}
CONTACT_LOOKUP_CAP = 30        # TextIt contact reads a sync, 1.5 s apart: at most 45 s
RUNNING_DETAIL = ("This sync has started and has not finished. The row is replaced when it ends; if it still "
                  "says running an hour after its time, that sync was stopped before it finished.")

VALUE_FIELDS = ("name", "value", "category", "time")


def to_et(value) -> str:
    """An ISO time (or datetime) as 'YYYY-MM-DD HH:MM:SS' Eastern; blank stays blank."""
    if value in (None, ""):
        return ""
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return str(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------- TextIt
def slim(run: dict, flow_uuid: str = "") -> dict:
    """The parts of a run the log uses, and nothing else.

    A run comes with the contact's name and phone number and every step it took. None of that
    is written to the log, and with two flows a sync holds tens of thousands of runs at once,
    so it is dropped as each page arrives.
    """
    flow = run.get("flow") or {}
    return {
        "uuid": run.get("uuid") or "",
        "contact": {"uuid": (run.get("contact") or {}).get("uuid") or ""},
        "flow": {"uuid": flow.get("uuid") or flow_uuid, "name": flow.get("name") or ""},
        "created_on": run.get("created_on"),
        "modified_on": run.get("modified_on"),
        "exited_on": run.get("exited_on"),
        "exit_type": run.get("exit_type"),
        "values": {key: {f: (val or {}).get(f) for f in VALUE_FIELDS}
                   for key, val in (run.get("values") or {}).items()},
    }


class TextItReader:
    def __init__(self, token: str, session=None, sleep=time.sleep, max_retries: int = 5):
        self.token = token
        self.http = session or requests.Session()
        self.sleep = sleep
        self.max_retries = max_retries

    def _get(self, url, params=None) -> dict:
        errors = 0
        while True:
            try:
                r = self.http.get(url, params=params, timeout=60,
                                  headers={"Authorization": f"Token {self.token}"})
            except (requests.ConnectionError, requests.Timeout):
                errors += 1
                if errors > self.max_retries:
                    raise
                self.sleep(5 * 2 ** (errors - 1))
                continue
            if r.status_code == 429:
                m = re.search(r"available in (\d+)", r.text)
                self.sleep(int(m.group(1)) + 3 if m else 60)
                continue
            if r.status_code >= 500:
                errors += 1
                if errors > self.max_retries:
                    r.raise_for_status()
                self.sleep(5 * 2 ** (errors - 1))
                continue
            r.raise_for_status()
            return r.json()

    def runs(self, flow_uuid: str, after: str | None = None) -> list[dict]:
        params = {"flow": flow_uuid}
        if after:
            params["after"] = after
        url = f"{TEXTIT_BASE}/runs.json"
        out = []
        while url:
            data = self._get(url, params)
            out.extend(slim(r, flow_uuid) for r in data.get("results", []))
            url = data.get("next")
            params = None
            if url:
                self.sleep(1.5)  # the shared 2,500 an hour budget
        return out

    def contact_fields(self, contact_uuid: str) -> tuple[str, str] | None:
        """(user type, org code) from the contact's fields, or None when TextIt has no such contact.
        Only those two fields are kept; the contact's name and numbers are never held."""
        data = self._get(f"{TEXTIT_BASE}/contacts.json", {"uuid": contact_uuid})
        results = data.get("results") or []
        if not results:
            return None
        fields = results[0].get("fields") or {}
        return (str(fields.get("usertype") or "").strip(), str(fields.get("orgcode") or "").strip())


# ---------------------------------------------------------------------- rows
def _sort_key(key: str):
    """result, result_2, result_10 … in number order; other names after, by name."""
    m = re.fullmatch(r"(.*?)(?:_(\d+))?", key)
    return (m.group(1), int(m.group(2) or 1))


def merge_runs(runs: list[dict]) -> list[dict]:
    """One entry per run uuid: the copy that changed last. The runs read is ordered by last
    change, so a run that changes while its pages are being read can be returned twice."""
    by_uuid: dict[str, dict] = {}
    out = []
    for run in runs:
        key = run.get("uuid")
        if not key:
            out.append(run)
            continue
        held = by_uuid.get(key)
        if held is None or (run.get("modified_on") or "") >= (held.get("modified_on") or ""):
            by_uuid[key] = run
    return out + list(by_uuid.values())


def result_keys(runs: list[dict]) -> tuple[list[str], list[str]]:
    """(the result columns in order, the ones the list does not declare). Declared results come
    first, in conversation order; any other result after them, by name."""
    seen = {key for run in runs for key in (run.get("values") or {})}
    extra = sorted((k for k in seen if k not in DECLARED_RESULTS), key=_sort_key)
    return list(DECLARED_RESULTS) + extra, extra


def conversation_rows(runs: list[dict], people: dict[str, tuple[str, str]]
                      ) -> tuple[list[str], list[list[str]], list[str]]:
    """The Conversations tab: one row per run. Returns (headers, rows, undeclared result names)."""
    runs = merge_runs(runs)
    keys, extra = result_keys(runs)
    headers = list(CONVERSATION_BASE_HEADERS)
    for key in keys:
        headers += [key, f"{key} category", f"{key} time (ET)"]
    rows = []
    for run in sorted(runs, key=lambda r: (r.get("created_on") or "", r.get("uuid") or "")):
        values = run.get("values") or {}
        flow = run.get("flow") or {}
        contact = (run.get("contact") or {}).get("uuid", "")
        user_type, org_code = people.get(contact, ("", ""))
        row = [
            contact, user_type, org_code,
            run.get("uuid", ""),
            to_et(run.get("created_on")),
            to_et(run.get("modified_on")),
            to_et(run.get("exited_on")),
            run.get("exit_type") or "",
            flow.get("name") or flow.get("uuid") or "",
        ]
        for key in keys:
            v = values.get(key) or {}
            row += [str(v.get("value") or ""), str(v.get("category") or ""), to_et(v.get("time"))]
        rows.append(row)
    return headers, rows, extra


def conversation_wrap(headers: list[str]) -> list[int]:
    """The value columns of the typed results on Conversations."""
    return [headers.index(key) for key in TYPED_RESULTS if key in headers]


def is_next_day(run: dict) -> bool:
    return (((run.get("values") or {}).get("food_follow_up_due") or {}).get("category") or "") == NEXT_DAY


def _status(run: dict | None) -> str:
    if run is None:
        return ""
    exit_type = run.get("exit_type") or ""
    return STATUS.get(exit_type, exit_type)


def _latest_run(runs: list[dict]) -> dict | None:
    return max(runs, key=lambda r: (r.get("created_on") or "", r.get("modified_on") or ""), default=None)


def person_rows(runs: list[dict], people: dict[str, tuple[str, str]]) -> list[list[str]]:
    """The Answers tab: one row per contact uuid, in PERSON_HEADERS order.

    - A run whose food_follow_up_due category is "Next Day" is a next-day run; any other run is
      a first-day run.
    - For each result, the copy saved last by its own time wins, whichever of the person's runs
      holds it (a person restarted by hand, or the test contact, has more than one run of a kind).
    - A wait that timed out (category "No Response") leaves the answer and its time blank, and
      "tried a resource" reads "no reply".
    - The two conversation statuses and the next-day question time come from the latest run of
      that kind.
    - Rows in order of the time the confidence question was answered, then uuid; people who have
      not answered it come last, so the answered rows stay together at the top.
    """
    by_person: dict[str, list[dict]] = {}
    for run in merge_runs(runs):
        contact = (run.get("contact") or {}).get("uuid") or ""
        if contact:
            by_person.setdefault(contact, []).append(run)
    rows = []
    for contact, mine in by_person.items():
        latest: dict[str, dict] = {}
        for run in sorted(mine, key=lambda r: (r.get("created_on") or "", r.get("modified_on") or "")):
            for key, val in (run.get("values") or {}).items():
                val = val or {}
                held = latest.get(key)
                if held is None or (val.get("time") or "") >= (held.get("time") or ""):
                    latest[key] = val

        def answered(key):
            v = latest.get(key)
            if not v or (v.get("category") or "") == NO_RESPONSE:
                return None
            return v

        def value(key):
            v = answered(key)
            return str(v.get("value") or "") if v else ""

        def when(key):
            v = answered(key)
            return to_et(v.get("time")) if v else ""

        def category(key):
            v = answered(key)
            return str(v.get("category") or "") if v else ""

        tried = latest.get("food_tried") or {}
        tried_category = NO_REPLY if (tried.get("category") or "") == NO_RESPONSE else category("food_tried")
        first = _latest_run([r for r in mine if not is_next_day(r)])
        nxt = _latest_run([r for r in mine if is_next_day(r)])
        user_type, org_code = people.get(contact, ("", ""))
        rows.append([
            contact, user_type, org_code,
            value("food_confidence"), category("food_confidence_band"), when("food_confidence"),
            value("food_concerns"), when("food_concerns"),
            when("food_user_type"),
            value("food_will_reach_out"), when("food_will_reach_out"),
            to_et(nxt.get("created_on")) if nxt else "",
            tried_category, value("food_tried"), when("food_tried"),
            value("food_helped"), when("food_helped"),
            value("food_barrier"), when("food_barrier"),
            _status(first), _status(nxt),
            to_et(max((r.get("modified_on") or "" for r in mine), default="")),
        ])
    rows.sort(key=lambda r: (r[5] == "", r[5], r[0]))
    return rows


def click_rows(clicks: list[dict]) -> list[list[str]]:
    return [
        [to_et(c.get("clicked_at")), c.get("uuid") or "", c.get("org") or "", c.get("url") or "",
         c.get("token") or "", c.get("user_agent") or ""]
        for c in clicks
    ]


# ---------------------------------------------------------------------- sheet
def _col_letter(n: int) -> str:
    s = ""
    while n:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


ROW_BATCH = 1000          # rows per values write and per format request; a piece is 1/6 of today's Conversations
RETRY_WAITS = (5, 20)     # seconds before the second and the third try of a Sheets call
RATE_WAIT = 60            # seconds before trying again after HTTP 429 (60 requests a minute is Google's limit)
RETRY_STATUSES = {429, 500, 502, 503, 504}
SLOW_CALL = 10            # seconds: a Sheets call that takes longer is logged with its time


def _http_status(exc) -> int | None:
    """The HTTP status of a Sheets API error (googleapiclient's HttpError carries the response)."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def retryable(exc: BaseException) -> bool:
    """True for the failures a second try on a new connection can cure: the call timed out, the
    connection was dropped or never made, or Google answered 429 or 5xx. Anything else (a bad
    request, no permission, a bug) fails at once."""
    if isinstance(exc, (TimeoutError, ConnectionError)):  # socket.timeout; broken pipe, reset, aborted, refused
        return True
    if isinstance(exc, (ssl.SSLEOFError, ssl.SSLZeroReturnError, http.client.HTTPException)):
        return True
    if type(exc).__name__ == "ServerNotFoundError":  # httplib2's name lookup failure
        return True
    return _http_status(exc) in RETRY_STATUSES


class SheetWriter:
    """Writes whole tabs with the Sheets API (one workbook, the service's own account).

    `http_factory` makes the connection the calls go over. The service passes one so each sync
    gets its own new connection (an idle one held from the hour before is closed by then, and
    its first use broke with BrokenPipeError on every sync of 12-16 to 12-19), and a call that
    fails is tried again on another new one. Without it the client's own connection is used.
    """

    def __init__(self, sheets_service, spreadsheet_id: str, http_factory=None, sleep=time.sleep,
                 row_batch: int = ROW_BATCH, waits=RETRY_WAITS, clock=time.monotonic):
        self.api = sheets_service.spreadsheets()
        self.sid = spreadsheet_id
        self.http_factory = http_factory
        self.http = None
        self.sleep = sleep
        self.row_batch = row_batch
        self.waits = tuple(waits)
        self.retried: list[str] = []  # "<call>: <error>" for each call that needed another try
        self.clock = clock

    # ------------------------------------------------------------------ calls
    def _connection(self):
        if self.http is None and self.http_factory is not None:
            self.http = self.http_factory()
        return self.http

    def _drop_connection(self) -> None:
        if self.http is not None:
            try:
                self.http.close()
            except Exception:
                log.warning("sheets: the old connection did not close cleanly", exc_info=True)
            self.http = None

    def close(self) -> None:
        """Close the sync's connection (the service calls this when the sync ends)."""
        self._drop_connection()

    def _execute(self, request, what: str):
        """Run one Sheets call; on a failure `retryable` accepts, wait and try again on a new
        connection, up to len(waits) more times."""
        for attempt in range(len(self.waits) + 1):
            http = self._connection()
            started = self.clock()
            try:
                reply = request.execute(http=http) if http is not None else request.execute()
                took = self.clock() - started
                if took > SLOW_CALL:
                    log.info("sheets: %s took %.0f s (try %d)", what, took, attempt + 1)
                return reply
            except Exception as exc:
                if attempt == len(self.waits) or not retryable(exc):
                    raise
                wait = RATE_WAIT if _http_status(exc) == 429 else self.waits[attempt]
                self.retried.append(f"{what}: {type(exc).__name__}")
                log.warning("sheets: %s failed after %.0f s (%s: %s); try %d of %d in %d s on a new connection",
                            what, self.clock() - started, type(exc).__name__, str(exc)[:200], attempt + 2,
                            len(self.waits) + 1, wait)
                self._drop_connection()
                self.sleep(wait)

    def _tabs(self) -> dict[str, dict]:
        meta = self._execute(self.api.get(spreadsheetId=self.sid,
                                          fields="sheets(properties(sheetId,title,gridProperties))"),
                             "read the tabs")
        return {s["properties"]["title"]: s["properties"] for s in meta.get("sheets", [])}

    def _add_tab(self, title: str, grid_rows: int, grid_cols: int) -> int:
        try:
            reply = self._execute(self.api.batchUpdate(spreadsheetId=self.sid, body={"requests": [{"addSheet": {
                "properties": {"title": title, "gridProperties": {
                    "rowCount": grid_rows, "columnCount": grid_cols, "frozenRowCount": 1}},
            }}]}), f"add tab {title}")
        except Exception:
            # a try that timed out may still have added it; the next try is then refused as a duplicate
            props = self._tabs().get(title)
            if props is None:
                raise
            return props["sheetId"]
        return reply["replies"][0]["addSheet"]["properties"]["sheetId"]

    # ------------------------------------------------------------------ tabs
    def write_tab(self, title: str, headers: list[str], rows: list[list[str]], wrap: list[int] | None = None) -> None:
        """Write the tab whole, `row_batch` rows a call. With `wrap` (0-based columns), also set its
        formats, in the same row pieces: row 1 frozen and bold, those columns wrapped, every other
        column clipped, every cell at the top, one width per column."""
        values = [headers] + rows
        n_rows = len(values)
        n_cols = max(len(r) for r in values)
        tabs = self._tabs()
        grid_requests = []
        if title not in tabs:
            grid_rows, grid_cols = n_rows + 100, n_cols + 5
            sheet_id = self._add_tab(title, grid_rows, grid_cols)
        else:
            props = tabs[title]
            sheet_id = props["sheetId"]
            grid = props.get("gridProperties", {})
            have_rows, have_cols = grid.get("rowCount", 0), grid.get("columnCount", 0)
            grid_rows, grid_cols = max(have_rows, n_rows + 100), max(have_cols, n_cols)
            if (grid_rows, grid_cols) != (have_rows, have_cols):
                grid_requests.append({"updateSheetProperties": {
                    "properties": {"sheetId": sheet_id,
                                   "gridProperties": {"rowCount": grid_rows, "columnCount": grid_cols}},
                    "fields": "gridProperties.rowCount,gridProperties.columnCount",
                }})
        step = self.row_batch
        if wrap is not None:
            widths = column_widths(headers, wrap)
            for r1 in range(0, grid_rows, step):
                r2 = min(r1 + step, grid_rows)
                first = r1 == 0
                reqs = (grid_requests if first else []) + format_requests(
                    sheet_id, grid_rows, grid_cols, wrap, widths if first else None, rows=(r1, r2), heading=first)
                self._execute(self.api.batchUpdate(spreadsheetId=self.sid, body={"requests": reqs}),
                              f"{title} formats, rows {r1 + 1}-{r2}")
        elif grid_requests:
            self._execute(self.api.batchUpdate(spreadsheetId=self.sid, body={"requests": grid_requests}),
                          f"{title} grid size")
        padded = [r + [""] * (n_cols - len(r)) for r in values]
        for r1 in range(0, n_rows, step):
            piece = padded[r1:r1 + step]
            self._execute(self.api.values().update(
                spreadsheetId=self.sid, range=f"'{title}'!A{r1 + 1}", valueInputOption="RAW",
                body={"values": piece},
            ), f"{title} rows {r1 + 1}-{r1 + len(piece)}")
        # clear what an earlier, longer or wider write left behind (ranges kept inside the grid)
        last_col = _col_letter(grid_cols)
        ranges = []
        if grid_rows > n_rows:
            ranges.append(f"'{title}'!A{n_rows + 1}:{last_col}{grid_rows}")
        if grid_cols > n_cols:
            ranges.append(f"'{title}'!{_col_letter(n_cols + 1)}1:{last_col}{n_rows}")
        if ranges:
            self._execute(self.api.values().batchClear(spreadsheetId=self.sid, body={"ranges": ranges}),
                          f"{title} clear past the end")


# Column widths in pixels, for the default font (Arial 10): about 7.5 px a character in a bold heading.
UUID_PX = 270        # a uuid, 36 characters, whole
TIME_PX = 140        # YYYY-MM-DD HH:MM:SS whole
TYPED_PX = 260       # a typed answer: a short one on one line, a long one wraps to a few
NAME_PX = 140        # user type and org code ("student-pharmacy", "mcw-milwaukee-ume")
MIN_PX = 100         # nothing narrower ("interrupted", a score, a band)
CHAR_PX, PAD_PX = 7.5, 16
UUID_HEADINGS = ("uuid", "run")
NAME_HEADINGS = ("user type", "org code")


def heading_px(heading: str) -> int:
    """The narrowest width that shows the heading whole on at most two lines (words kept whole)."""
    words = heading.split() or [""]
    for chars in range(max(len(w) for w in words), len(heading) + 1):
        lines, line = 1, 0
        for w in words:
            need = len(w) if line == 0 else line + 1 + len(w)
            if need <= chars:
                line = need
            else:
                lines, line = lines + 1, len(w)
        if lines <= 2:
            return max(MIN_PX, math.ceil(chars * CHAR_PX + PAD_PX))
    return max(MIN_PX, math.ceil(len(heading) * CHAR_PX + PAD_PX))


def column_widths(headers: list[str], wrap: list[int]) -> list[int]:
    """One width per column: uuids and times whole, typed answers wide, every other column at
    least wide enough for its heading on two lines."""
    out = []
    for i, h in enumerate(headers):
        if i in wrap:
            px = TYPED_PX
        elif h in UUID_HEADINGS:
            px = UUID_PX
        elif h.endswith("(ET)"):
            px = max(TIME_PX, heading_px(h))
        elif h in NAME_HEADINGS:
            px = max(NAME_PX, heading_px(h))
        else:
            px = heading_px(h)
        out.append(px)
    return out


def format_requests(sheet_id: int, grid_rows: int, grid_cols: int, wrap: list[int],
                    widths: list[int] | None = None, rows: tuple[int, int] | None = None,
                    heading: bool = True) -> list[dict]:
    """Row 1 frozen, bold and wrapped; the `wrap` columns WRAP and every other column CLIP below it;
    every cell aligned to the top; one width per column given.

    `rows` (start, end; 0-based, end excluded) limits the body formats to that piece of the grid,
    the whole grid when not given. `heading` adds the frozen row and row 1's wrap and bold; the
    piece that holds row 1 sends them, after its body formats so row 1 keeps its wrap."""
    r_start, r_end = rows if rows is not None else (0, grid_rows)

    def cells(c1, c2, r1=None, r2=None):
        return {"sheetId": sheet_id, "startRowIndex": r_start if r1 is None else r1,
                "endRowIndex": r_end if r2 is None else r2, "startColumnIndex": c1, "endColumnIndex": c2}

    out = []
    if heading:
        out.append({"updateSheetProperties": {
            "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
            "fields": "gridProperties.frozenRowCount"}})
    out.append({"repeatCell": {"range": cells(0, grid_cols), "cell": {"userEnteredFormat": {"wrapStrategy": "CLIP"}},
                               "fields": "userEnteredFormat.wrapStrategy"}})
    for c in sorted(set(wrap)):
        out.append({"repeatCell": {"range": cells(c, c + 1), "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}},
                                   "fields": "userEnteredFormat.wrapStrategy"}})
    if heading:
        out += [
            # the heading row wraps, so a heading longer than its column shows whole on two lines
            {"repeatCell": {"range": cells(0, grid_cols, 0, 1),
                            "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}},
                            "fields": "userEnteredFormat.wrapStrategy"}},
            {"repeatCell": {"range": cells(0, grid_cols, 0, 1),
                            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                            "fields": "userEnteredFormat.textFormat.bold"}},
        ]
    out.append({"repeatCell": {"range": cells(0, grid_cols),
                               "cell": {"userEnteredFormat": {"verticalAlignment": "TOP"}},
                               "fields": "userEnteredFormat.verticalAlignment"}})
    for c, px in enumerate(widths or []):
        out.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": c, "endIndex": c + 1},
            "properties": {"pixelSize": px}, "fields": "pixelSize"}})
    return out


# ---------------------------------------------------------------------- the sync
def flow_detail(flows: list[str], runs: list[dict]) -> str:
    """Runs per flow in the list, by uuid, with the flow's name when a run carried it. A flow
    that returned nothing shows 0, so a mistyped uuid in the settings can be seen."""
    counts = {f: 0 for f in flows}
    names: dict[str, str] = {}
    for run in runs:
        flow = run.get("flow") or {}
        uuid = flow.get("uuid") or ""
        counts[uuid] = counts.get(uuid, 0) + 1
        if flow.get("name"):
            names.setdefault(uuid, flow["name"])
    return "; ".join(f"{names[f] + ' ' if f in names else ''}[{f}]: {n} runs" for f, n in counts.items())


def who(store, reader, uuids: list[str], users_table: str | None, cap: int | None = None
        ) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """User type and org code for each uuid: the users table first (one read), then TextIt's
    contact read for a uuid that table does not hold, at most `cap` a sync. Returns the map and
    notes for the Sync row."""
    cap = CONTACT_LOOKUP_CAP if cap is None else cap
    notes = []
    people: dict[str, tuple[str, str]] = {}
    if not users_table:
        notes.append("USERS_TABLE not set: the users table was not read")
    else:
        try:
            people.update(store.user_records(users_table, uuids))
        except Exception as exc:
            log.exception("sync: the users table was not read")
            notes.append(f"users table not read ({type(exc).__name__}: {str(exc)[:150]})")
    missing = [u for u in uuids if u not in people]
    asked = found = 0
    for contact in missing[:cap]:
        reader.sleep(1.5)  # the shared 2,500 an hour budget
        asked += 1
        try:
            fields = reader.contact_fields(contact)
        except Exception:
            log.exception("sync: contact read failed")
            continue
        if fields is not None:
            people[contact] = fields
            found += 1
    if asked:
        notes.append(f"user type and org code read from TextIt for {found} of {asked} people not in the users table")
    if len(missing) > cap:
        notes.append(f"{len(missing) - cap} more people not in the users table were not looked up (cap {cap} a sync)")
    return people, notes


def retried_note(writer) -> list[str]:
    """The Sync row's note on the Sheets calls that needed another try (empty when none did)."""
    retried = list(getattr(writer, "retried", []))
    if not retried:
        return []
    shown = ", ".join(retried[:5]) + (f" and {len(retried) - 5} more" if len(retried) > 5 else "")
    return [f"Sheets calls tried again: {len(retried)} ({shown})"]


def run_sync(reader: TextItReader, store, writer: SheetWriter, flow_uuids,
             source: str, runs_after: str | None = None, now=None,
             users_table: str | None = None) -> dict:
    """`flow_uuids` is the list of flows whose runs fill Answers and Conversations (one uuid as a
    string is a list of one)."""
    started = now or datetime.now(timezone.utc)
    flows = [flow_uuids] if isinstance(flow_uuids, str) else list(dict.fromkeys(flow_uuids))
    result = {"status": "ok", "people": 0, "runs": 0, "clicks": 0, "result_columns": 0}
    try:
        # first, so a sync that never reaches its end is still seen in the workbook
        writer.write_tab(SYNC_TAB, SYNC_HEADERS, [[to_et(started), "running", "", "", "", "", RUNNING_DETAIL]])
    except Exception:
        log.exception("sync: the running row was not written")
    try:
        runs = []
        for flow in flows:
            runs.extend(reader.runs(flow, after=runs_after))
        runs = merge_runs(runs)
        uuids = sorted({(r.get("contact") or {}).get("uuid") for r in runs} - {None, ""})
        people, notes = who(store, reader, uuids, users_table)
        headers, conv, extra = conversation_rows(runs, people)
        persons = person_rows(runs, people)
        writer.write_tab(ANSWERS_TAB, PERSON_HEADERS, persons, wrap=list(PERSON_WRAP))
        writer.write_tab(CONVERSATIONS_TAB, headers, conv, wrap=conversation_wrap(headers))
        clicks = store.clicks_for_source(source)
        writer.write_tab(CLICKS_TAB, CLICK_HEADERS, click_rows(clicks))
        blank = sum(1 for u in uuids if not all(people.get(u, ("", ""))))
        result.update(people=len(persons), runs=len(conv), clicks=len(clicks),
                      result_columns=(len(headers) - len(CONVERSATION_BASE_HEADERS)) // 3, no_type_or_org=blank)
        parts = [flow_detail(flows, runs)]
        if extra:
            parts.append("results not in the declared list (on Conversations after the declared ones): "
                         + ", ".join(extra))
        parts.append(f"people with no user type or org code: {blank}")
        detail = "; ".join(parts + notes + retried_note(writer))
    except Exception as exc:
        log.exception("sync failed")
        result["status"] = "error"
        detail = f"{type(exc).__name__}: {exc}"[:500]
        result["error"] = detail
        detail = "; ".join([detail] + retried_note(writer))[:1000]
    retried = list(getattr(writer, "retried", []))
    if retried:
        result["sheets_retries"] = len(retried)
    try:
        writer.write_tab(SYNC_TAB, SYNC_HEADERS, [[
            to_et(started), result["status"], str(result["people"]), str(result["runs"]), str(result["clicks"]),
            str(result["result_columns"]), detail,
        ]])
    except Exception as exc:
        log.exception("sync status not written")
        if result["status"] == "ok":
            result["status"] = "error"
            result["error"] = f"sync status not written: {type(exc).__name__}: {exc}"[:500]
    if result["status"] == "ok":
        result["detail"] = detail
    return result
