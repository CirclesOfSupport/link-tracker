"""The food-week log: every run of the food flows and every tracked tap, written to a Google Sheet.

Each sync rebuilds the tabs from their sources, so a row is never duplicated and a run that
changes later (a reply the next day) is simply rewritten:

- `Answers` — one row per run of each flow in the list, read from the TextIt runs API (`flow=`
  only, one flow at a time). The columns are uuid, run, run start, last change, exited, exit
  type, flow, then for each result the flows saved, its value, its category and the time it
  was saved. The result columns are whatever the runs carry, in the order their names sort,
  so the tab follows the flows as they are finished without anyone editing a header. A run
  is keyed by its own uuid: if the runs read returns it twice, the later copy is the row.
- `Clicks` — one row per tap on a tracked link of this source, read from the clicks table.
- `Sync` — the latest sync: when it started, whether it is still running, worked or failed,
  and what it wrote. The row says `running` from the moment a sync starts until it ends, so
  a sync that was stopped part-way leaves `running` beside an old time.

The tab is written as one block from A1 and anything past the new end is cleared, so a
reader never sees a half-empty tab. Values are written RAW: a reply that starts with `=`
stays text and is never run as a formula. Times are US Eastern, the way Early Alert reads them.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("link-tracker")

ET = ZoneInfo("America/New_York")
TEXTIT_BASE = "https://textit.com/api/v2"

ANSWERS_TAB = "Answers"
CLICKS_TAB = "Clicks"
SYNC_TAB = "Sync"

ANSWER_BASE_HEADERS = ["uuid", "run", "run start (ET)", "last change (ET)", "exited (ET)", "exit type", "flow"]
CLICK_HEADERS = ["clicked (ET)", "uuid", "org", "link", "token", "user agent"]
SYNC_HEADERS = ["last sync (ET)", "status", "runs", "clicks", "result columns", "detail"]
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


def answer_rows(runs: list[dict]) -> tuple[list[str], list[list[str]]]:
    runs = merge_runs(runs)
    keys: dict[str, str] = {}
    for run in runs:
        for key, val in (run.get("values") or {}).items():
            keys.setdefault(key, (val or {}).get("name") or key)
    ordered = sorted(keys, key=_sort_key)
    headers = list(ANSWER_BASE_HEADERS)
    for key in ordered:
        name = keys[key]
        headers += [name, f"{name} category", f"{name} time (ET)"]
    rows = []
    for run in sorted(runs, key=lambda r: (r.get("created_on") or "", r.get("uuid") or "")):
        values = run.get("values") or {}
        flow = run.get("flow") or {}
        row = [
            (run.get("contact") or {}).get("uuid", ""),
            run.get("uuid", ""),
            to_et(run.get("created_on")),
            to_et(run.get("modified_on")),
            to_et(run.get("exited_on")),
            run.get("exit_type") or "",
            flow.get("name") or flow.get("uuid") or "",
        ]
        for key in ordered:
            v = values.get(key) or {}
            row += [str(v.get("value") or ""), str(v.get("category") or ""), to_et(v.get("time"))]
        rows.append(row)
    return headers, rows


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


class SheetWriter:
    """Writes whole tabs with the Sheets API (one workbook, the service's own account)."""

    def __init__(self, sheets_service, spreadsheet_id: str):
        self.api = sheets_service.spreadsheets()
        self.sid = spreadsheet_id

    def _tabs(self) -> dict[str, dict]:
        meta = self.api.get(spreadsheetId=self.sid,
                            fields="sheets(properties(sheetId,title,gridProperties))").execute()
        return {s["properties"]["title"]: s["properties"] for s in meta.get("sheets", [])}

    def write_tab(self, title: str, headers: list[str], rows: list[list[str]]) -> None:
        values = [headers] + rows
        n_rows = len(values)
        n_cols = max(len(r) for r in values)
        tabs = self._tabs()
        requests_ = []
        if title not in tabs:
            grid_rows, grid_cols = n_rows + 100, n_cols + 5
            requests_.append({"addSheet": {"properties": {
                "title": title,
                "gridProperties": {"rowCount": grid_rows, "columnCount": grid_cols, "frozenRowCount": 1},
            }}})
        else:
            props = tabs[title]
            grid = props.get("gridProperties", {})
            have_rows, have_cols = grid.get("rowCount", 0), grid.get("columnCount", 0)
            grid_rows, grid_cols = max(have_rows, n_rows + 100), max(have_cols, n_cols)
            if (grid_rows, grid_cols) != (have_rows, have_cols):
                requests_.append({"updateSheetProperties": {
                    "properties": {"sheetId": props["sheetId"],
                                   "gridProperties": {"rowCount": grid_rows, "columnCount": grid_cols}},
                    "fields": "gridProperties.rowCount,gridProperties.columnCount",
                }})
        if requests_:
            self.api.batchUpdate(spreadsheetId=self.sid, body={"requests": requests_}).execute()
        padded = [r + [""] * (n_cols - len(r)) for r in values]
        self.api.values().update(
            spreadsheetId=self.sid, range=f"'{title}'!A1", valueInputOption="RAW",
            body={"values": padded},
        ).execute()
        # clear what an earlier, longer or wider write left behind (ranges kept inside the grid)
        last_col = _col_letter(grid_cols)
        ranges = []
        if grid_rows > n_rows:
            ranges.append(f"'{title}'!A{n_rows + 1}:{last_col}{grid_rows}")
        if grid_cols > n_cols:
            ranges.append(f"'{title}'!{_col_letter(n_cols + 1)}1:{last_col}{n_rows}")
        if ranges:
            self.api.values().batchClear(spreadsheetId=self.sid, body={"ranges": ranges}).execute()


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


def run_sync(reader: TextItReader, store, writer: SheetWriter, flow_uuids,
             source: str, runs_after: str | None = None, now=None) -> dict:
    """`flow_uuids` is the list of flows whose runs fill Answers (one uuid as a string is a list of one)."""
    started = now or datetime.now(timezone.utc)
    flows = [flow_uuids] if isinstance(flow_uuids, str) else list(dict.fromkeys(flow_uuids))
    result = {"status": "ok", "runs": 0, "clicks": 0, "result_columns": 0}
    try:
        # first, so a sync that never reaches its end is still seen in the workbook
        writer.write_tab(SYNC_TAB, SYNC_HEADERS, [[to_et(started), "running", "", "", "", RUNNING_DETAIL]])
    except Exception:
        log.exception("sync: the running row was not written")
    try:
        runs = []
        for flow in flows:
            runs.extend(reader.runs(flow, after=runs_after))
        runs = merge_runs(runs)
        headers, rows = answer_rows(runs)
        writer.write_tab(ANSWERS_TAB, headers, rows)
        clicks = store.clicks_for_source(source)
        writer.write_tab(CLICKS_TAB, CLICK_HEADERS, click_rows(clicks))
        result.update(runs=len(rows), clicks=len(clicks),
                      result_columns=(len(headers) - len(ANSWER_BASE_HEADERS)) // 3)
        detail = flow_detail(flows, runs)
    except Exception as exc:
        log.exception("sync failed")
        result["status"] = "error"
        detail = f"{type(exc).__name__}: {exc}"[:500]
        result["error"] = detail
    try:
        writer.write_tab(SYNC_TAB, SYNC_HEADERS, [[
            to_et(started), result["status"], str(result["runs"]), str(result["clicks"]),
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
