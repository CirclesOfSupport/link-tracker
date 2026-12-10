"""The log's layout (ITDO-584 Amendment 5): Answers one row per person with 22 declared headings,
Conversations one row per run with the results in declared order, user type and org code on every
row, the formats set at every write, and the Sync row's people count."""
import pytest

import sync
from fake_bq import FakeBigQuery
from store import Store
from test_sync import FakeHTTP, FakeResp, FakeSheets, reader_for

FLOW = "4d7d70e3-6ed1-48e5-9a9c-084a664e8e36"
USERS = "p.d.users"

AMENDMENT_HEADINGS = [
    "uuid", "user type", "org code", "food confidence (0-10)", "confidence band", "confidence answered (ET)",
    "main concerns", "main concerns answered (ET)", "resources sent (ET)", "will reach out (students)",
    "will reach out answered (ET)", "next-day question sent (ET)", "tried a resource",
    "tried a resource (reply as typed)", "tried a resource answered (ET)", "got the help needed",
    "got the help answered (ET)", "what got in the way", "what got in the way answered (ET)",
    "first-day conversation", "next-day conversation", "last change (ET)",
]


def val(value, category, time, name=None):
    return {"name": name or "x", "value": value, "category": category, "time": time}


def frun(uuid, contact, created, values=None, modified=None, exit_type=None, exited=None):
    return {"uuid": uuid, "contact": {"uuid": contact}, "flow": {"uuid": FLOW, "name": "Food"},
            "created_on": created, "modified_on": modified or created, "exited_on": exited,
            "exit_type": exit_type, "values": values or {}}


FIRST = "Other"  # food_follow_up_due's category on a first-day run (it holds the follow-up time)


def first_day(uuid, contact, created, conf="5", band="0 - 8", concerns="rent", ut_time=None, reach=None,
              modified=None, exit_type="completed"):
    v = {"food_confidence": val(conf, "", created.replace("00:00", "01:00")),
         "food_confidence_band": val(conf, band, created.replace("00:00", "01:00")),
         "food_follow_up_due": val("2026-12-10T16:00:00Z", FIRST, created.replace("00:00", "01:00"))}
    if concerns is not None:
        v["food_concerns"] = val(concerns, "All Responses", created.replace("00:00", "02:00"))
    if ut_time:
        v["food_user_type"] = val("veteran", "Veteran", ut_time)
    if reach is not None:
        v["food_will_reach_out"] = val(reach, "All Responses", created.replace("00:00", "03:00"))
    return frun(uuid, contact, created, v, modified=modified, exit_type=exit_type)


def next_day(uuid, contact, created, tried=("No", "No"), helped=None, barrier=None, exit_type="completed",
             modified=None):
    v = {"food_follow_up_due": val("", "Next Day", created)}
    if tried is not None:
        v["food_tried"] = val(tried[0], tried[1], created.replace("00:00", "05:00"))
    if helped is not None:
        v["food_helped"] = val(helped, "All Responses", created.replace("00:00", "06:00"))
    if barrier is not None:
        v["food_barrier"] = val(barrier, "All Responses", created.replace("00:00", "07:00"))
    return frun(uuid, contact, created, v, modified=modified, exit_type=exit_type)


def store(users=()):
    bq = FakeBigQuery()
    bq.tables[bq.users_table] += list(users)
    return Store(bq, bq.tokens_table, bq.clicks_table, b"k" * 32), bq


VET = {"uuid": "c-vet", "userType": "veteran", "orgCode": "va-baa"}
STU = {"uuid": "c-stu", "userType": "student-med", "orgCode": "wsu"}


def sync_once(runs, users=(VET, STU), contacts=None, sheets=None, users_table=USERS):
    """One sync over `runs`; `contacts` answers TextIt's contact reads in order."""
    sheets = sheets or FakeSheets()
    reader, http = reader_for([[runs]])
    http.responses += [FakeResp(200, c) for c in (contacts or [])]
    st, bq = store(users)
    result = sync.run_sync(reader, st, sync.SheetWriter(sheets, "wb"), [FLOW], "food-week", users_table=users_table)
    return result, sheets, http, bq


def answers(sheets):
    g = sheets.grid("Answers")
    return g[0], {r[0]: dict(zip(g[0], r)) for r in g[1:]}, [r[0] for r in g[1:]]


# ---------------------------------------------------------------- item 19: the 22 headings, declared
def test_the_headings_are_the_amendments_22_in_order():
    assert sync.PERSON_HEADERS == AMENDMENT_HEADINGS


@pytest.mark.parametrize("runs", [
    [],
    [first_day("r1", "c-vet", "2026-12-09T16:00:00Z")],
    [first_day("r1", "c-vet", "2026-12-09T16:00:00Z", ut_time="2026-12-09T16:04:00Z"),
     next_day("r2", "c-vet", "2026-12-10T17:00:00Z", helped="yes", barrier="bus")],
])
def test_r5_1_the_answers_header_never_follows_the_data(runs):
    unknown = frun("r9", "c-stu", "2026-12-10T18:00:00Z",
                   {"aaa_new_result": val("x", "All Responses", "2026-12-10T18:01:00Z"),
                    "food_zzz": val("y", "All Responses", "2026-12-10T18:02:00Z")})
    result, sheets, _, _ = sync_once(runs + [unknown])
    assert sheets.grid("Answers")[0] == AMENDMENT_HEADINGS
    conv = sheets.grid("Conversations")[0]
    declared = [h for k in sync.DECLARED_RESULTS for h in (k, f"{k} category", f"{k} time (ET)")]
    assert conv[9:36] == declared  # never moved, whatever the runs carry
    assert conv[36:] == ["aaa_new_result", "aaa_new_result category", "aaa_new_result time (ET)",
                         "food_zzz", "food_zzz category", "food_zzz time (ET)"]
    assert "results not in the declared list (on Conversations after the declared ones): aaa_new_result, food_zzz" \
        in sheets.grid("Sync")[1][6]


def test_r5_1_a_new_result_first_seen_later_moves_nothing():
    sheets = FakeSheets()
    sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")], sheets=sheets)
    before = sheets.grid("Conversations")[0]
    sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z"),
               next_day("r2", "c-vet", "2026-12-10T17:00:00Z", barrier="bus")], sheets=sheets)
    after = sheets.grid("Conversations")[0]
    assert before == after  # food_barrier was declared from the start: its column was already there
    assert sheets.grid("Answers")[0] == AMENDMENT_HEADINGS


# ---------------------------------------------------------------- item 19: joining a person's runs (R5-2)
def test_r5_2_first_day_and_next_day_are_one_row():
    runs = [first_day("r1", "c-vet", "2026-12-09T16:00:00Z", conf="4", concerns="money for gas",
                      ut_time="2026-12-09T16:04:00Z", modified="2026-12-09T16:04:30Z"),
            next_day("r2", "c-vet", "2026-12-10T17:00:00Z", tried=("No", "No"), helped="not yet",
                     barrier="no ride", modified="2026-12-10T17:07:30Z")]
    _, sheets, _, _ = sync_once(runs)
    head, rows, order = answers(sheets)
    assert order == ["c-vet"]
    r = rows["c-vet"]
    assert r == dict(zip(AMENDMENT_HEADINGS, [
        "c-vet", "veteran", "va-baa", "4", "0 - 8", "2026-12-09 11:01:00", "money for gas", "2026-12-09 11:02:00",
        "2026-12-09 11:04:00", "", "", "2026-12-10 12:00:00", "No", "No", "2026-12-10 12:05:00",
        "not yet", "2026-12-10 12:06:00", "no ride", "2026-12-10 12:07:00", "completed", "completed",
        "2026-12-10 12:07:30"]))
    assert len(sheets.grid("Conversations")) == 3  # the two runs stay two rows there


def test_r5_2_two_first_day_runs_the_later_answer_wins_and_the_earlier_blank_does_not():
    early = first_day("r1", "c-vet", "2026-12-09T16:00:00Z", conf="", band="", concerns=None, exit_type="interrupted")
    early["values"]["food_confidence"] = val("", "", "2026-12-09T16:01:00Z")  # restarted before a number was saved
    del early["values"]["food_confidence_band"]
    late = first_day("r3", "c-vet", "2026-12-10T15:00:00Z", conf="9", band="≥ 9", concerns=None, exit_type=None)
    _, sheets, _, _ = sync_once([late, early])
    _, rows, _ = answers(sheets)
    r = rows["c-vet"]
    assert (r["food confidence (0-10)"], r["confidence band"], r["confidence answered (ET)"]) == \
        ("9", "≥ 9", "2026-12-10 10:01:00")
    assert r["first-day conversation"] == "waiting"  # the latest first-day run has not exited
    assert r["next-day conversation"] == "" and r["next-day question sent (ET)"] == ""


def test_r5_2_the_copy_saved_last_by_its_own_time_wins_not_the_run_started_last():
    a = first_day("r1", "c-vet", "2026-12-09T16:00:00Z", concerns="first words")
    b = first_day("r2", "c-vet", "2026-12-09T15:00:00Z", concerns="later words")  # started earlier
    b["values"]["food_concerns"]["time"] = "2026-12-09T18:00:00Z"  # but saved later
    _, sheets, _, _ = sync_once([a, b])
    assert answers(sheets)[1]["c-vet"]["main concerns"] == "later words"


def test_r5_2_a_timed_out_wait_is_no_reply_with_blank_answer_and_time():
    runs = [first_day("r1", "c-vet", "2026-12-09T16:00:00Z"),
            next_day("r2", "c-vet", "2026-12-10T17:00:00Z", tried=("", "No Response"), exit_type="expired")]
    _, sheets, _, _ = sync_once(runs)
    r = answers(sheets)[1]["c-vet"]
    assert (r["tried a resource"], r["tried a resource (reply as typed)"], r["tried a resource answered (ET)"]) == \
        ("no reply", "", "")
    assert r["next-day conversation"] == "expired" and r["next-day question sent (ET)"] == "2026-12-10 12:00:00"


def test_r5_2_any_timed_out_answer_is_blank_with_its_time():
    run = first_day("r1", "c-vet", "2026-12-09T16:00:00Z", concerns=None)
    run["values"]["food_concerns"] = val("", "No Response", "2026-12-09T18:00:00Z")
    _, sheets, _, _ = sync_once([run])
    r = answers(sheets)[1]["c-vet"]
    assert (r["main concerns"], r["main concerns answered (ET)"]) == ("", "")


def test_r5_2_a_next_day_run_with_no_first_day_run():
    _, sheets, _, _ = sync_once([next_day("r2", "c-stu", "2026-12-10T17:00:00Z", tried=("yes i did", "Yes"))])
    r = answers(sheets)[1]["c-stu"]
    assert r["first-day conversation"] == "" and r["next-day conversation"] == "completed"
    assert (r["tried a resource"], r["tried a resource (reply as typed)"]) == ("Yes", "yes i did")
    assert r["food confidence (0-10)"] == "" and r["user type"] == "student-med"


def test_r5_2_statuses_and_next_day_time_come_from_the_latest_run_of_that_kind():
    runs = [first_day("r1", "c-vet", "2026-12-09T16:00:00Z", exit_type="interrupted"),
            first_day("r2", "c-vet", "2026-12-09T17:00:00Z", exit_type="completed"),
            next_day("r3", "c-vet", "2026-12-10T17:00:00Z", exit_type="interrupted"),
            next_day("r4", "c-vet", "2026-12-10T19:00:00Z", tried=None, exit_type=None)]
    _, sheets, _, _ = sync_once(runs)
    r = answers(sheets)[1]["c-vet"]
    assert (r["first-day conversation"], r["next-day conversation"]) == ("completed", "waiting")
    assert r["next-day question sent (ET)"] == "2026-12-10 14:00:00"
    assert r["tried a resource (reply as typed)"] == "No"  # the answer from r3 still stands


def test_r5_2_one_row_per_uuid_in_order_of_the_confidence_answer_unanswered_last():
    runs = [first_day("r1", "c-b", "2026-12-09T18:00:00Z"), first_day("r2", "c-a", "2026-12-09T16:00:00Z"),
            frun("r3", "c-0", "2026-12-09T15:00:00Z"),  # asked, never answered
            first_day("r4", "c-c", "2026-12-09T18:00:00Z"), first_day("r5", "c-a", "2026-12-09T19:00:00Z")]
    _, sheets, _, _ = sync_once(runs, users=())
    _, _, order = answers(sheets)
    assert order == ["c-b", "c-c", "c-a", "c-0"]  # c-a's later answer (19:01) is the one that stands


def test_r5_2_will_reach_out_and_resources_sent():
    run = first_day("r1", "c-stu", "2026-12-09T16:00:00Z", reach="yes this week", ut_time="2026-12-09T16:04:00Z")
    _, sheets, _, _ = sync_once([run])
    r = answers(sheets)[1]["c-stu"]
    assert (r["will reach out (students)"], r["will reach out answered (ET)"], r["resources sent (ET)"]) == \
        ("yes this week", "2026-12-09 11:03:00", "2026-12-09 11:04:00")


def test_rows_on_answers_equal_distinct_uuids_on_conversations():
    runs = [first_day(f"r{i}", f"c-{i % 4}", f"2026-12-09T1{i}:00:00Z") for i in range(8)]
    _, sheets, _, _ = sync_once(runs, users=())
    conv = sheets.grid("Conversations")
    assert len(sheets.grid("Answers")) - 1 == len({r[0] for r in conv[1:]}) == 4


# ---------------------------------------------------------------- item 21: who the person is (R5-3)
def test_r5_3_in_the_table_in_textit_in_neither():
    runs = [first_day("r1", "c-vet", "2026-12-09T16:00:00Z"), first_day("r2", "c-new", "2026-12-09T17:00:00Z"),
            first_day("r3", "c-gone", "2026-12-09T18:00:00Z")]
    contacts = [{"results": [{"uuid": "c-gone", "name": "Someone"}][:0]},  # c-gone: TextIt has no such contact
                {"results": [{"uuid": "c-new", "name": "Someone", "urns": ["tel:+15555550100"],
                              "fields": {"usertype": "student-pa", "orgcode": "baypath-pa", "zipcode": "01103"}}]}]
    result, sheets, http, _ = sync_once(runs, users=(VET,), contacts=contacts)
    _, rows, _ = answers(sheets)
    assert (rows["c-vet"]["user type"], rows["c-vet"]["org code"]) == ("veteran", "va-baa")
    assert (rows["c-new"]["user type"], rows["c-new"]["org code"]) == ("student-pa", "baypath-pa")
    assert (rows["c-gone"]["user type"], rows["c-gone"]["org code"]) == ("", "")
    contact_calls = [c for c in http.calls if c[0].endswith("/contacts.json")]
    assert [c[1] for c in contact_calls] == [{"uuid": "c-gone"}, {"uuid": "c-new"}]  # only those the table lacks
    detail = sheets.grid("Sync")[1][6]
    assert "people with no user type or org code: 1" in detail
    assert "read from TextIt for 1 of 2 people not in the users table" in detail
    assert result["no_type_or_org"] == 1
    conv = sheets.grid("Conversations")
    assert {(r[0], r[1], r[2]) for r in conv[1:]} == {("c-vet", "veteran", "va-baa"),
                                                      ("c-new", "student-pa", "baypath-pa"), ("c-gone", "", "")}
    assert "Someone" not in str(sheets.tabs) and "555" not in str(sheets.tabs) and "01103" not in str(sheets.tabs)


def test_r5_3_duplicate_uuids_in_the_table_take_any_non_empty():
    users = ({"uuid": "c-vet", "userType": "", "orgCode": None}, {"uuid": "c-vet", "userType": "veteran",
                                                                    "orgCode": "va-baa"})
    _, sheets, http, _ = sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")], users=users)
    r = answers(sheets)[1]["c-vet"]
    assert (r["user type"], r["org code"]) == ("veteran", "va-baa") and not any("contacts" in c[0] for c in http.calls)


def test_r5_3_the_table_read_is_one_query_for_every_uuid():
    runs = [first_day(f"r{i}", f"c-{i}", "2026-12-09T16:00:00Z") for i in range(5)]
    users = [{"uuid": f"c-{i}", "userType": "veteran", "orgCode": "nova"} for i in range(5)]
    _, _, _, bq = sync_once(runs, users=users)
    assert sum(USERS in q for q in bq.queries) == 1


def test_r5_3_textit_reads_are_paced_and_capped(monkeypatch):
    runs = [first_day(f"r{i}", f"c-{i}", "2026-12-09T16:00:00Z") for i in range(5)]
    contacts = [{"results": [{"fields": {"usertype": "veteran", "orgcode": "nova"}}]}] * 2
    slept = []
    reader, http = reader_for([[runs]], slept)
    http.responses += [FakeResp(200, c) for c in contacts]
    st, _ = store(())
    sheets = FakeSheets()
    sync.run_sync(reader, st, sync.SheetWriter(sheets, "wb"), [FLOW], "food-week", users_table=USERS)
    calls = [c for c in http.calls if c[0].endswith("/contacts.json")]
    assert len(calls) == 5 and slept.count(1.5) == 5  # cap 30 not reached; each read 1.5 s after the last
    monkeypatch.setattr(sync, "CONTACT_LOOKUP_CAP", 2)
    result, sheets, http, _ = sync_once(runs, users=(), contacts=contacts)
    assert len([c for c in http.calls if c[0].endswith("/contacts.json")]) == 2
    detail = sheets.grid("Sync")[1][6]
    assert "3 more people not in the users table were not looked up (cap 2 a sync)" in detail
    assert "people with no user type or org code: 3" in detail


def test_r5_3_users_table_failure_alone_keeps_the_sync_ok():
    runs = [first_day("r1", "c-vet", "2026-12-09T16:00:00Z")]
    reader, http = reader_for([[runs]])
    http.responses.append(FakeResp(200, {"results": [{"fields": {"usertype": "veteran", "orgcode": "va-baa"}}]}))
    st, bq = store((VET,))

    def failing(table, uuids):
        raise RuntimeError("Access Denied: Table early-alert-responses:RESPONSES.users")
    st.user_records = failing
    sheets = FakeSheets()
    result = sync.run_sync(reader, st, sync.SheetWriter(sheets, "wb"), [FLOW], "food-week", users_table=USERS)
    assert result["status"] == "ok"
    assert answers(sheets)[1]["c-vet"]["user type"] == "veteran"
    assert "users table not read (RuntimeError: Access Denied" in sheets.grid("Sync")[1][6]


def test_r5_3_no_users_table_setting_reads_textit_only_and_says_so():
    runs = [first_day("r1", "c-vet", "2026-12-09T16:00:00Z")]
    result, sheets, http, bq = sync_once(runs, contacts=[{"results": []}], users_table=None)
    assert not any(USERS in q for q in bq.queries)
    assert "USERS_TABLE not set" in sheets.grid("Sync")[1][6] and result["no_type_or_org"] == 1


def test_r5_3_the_contact_read_keeps_two_fields_only():
    http = FakeHTTP([FakeResp(200, {"results": [{"name": "Someone", "urns": ["tel:+1555"],
                                                 "fields": {"usertype": " veteran ", "orgcode": "nova", "x": "y"}}]})])
    reader = sync.TextItReader("tok", session=http, sleep=lambda s: None)
    assert reader.contact_fields("c-1") == ("veteran", "nova")
    assert http.calls[0][0] == "https://textit.com/api/v2/contacts.json" and http.calls[0][1] == {"uuid": "c-1"}


# ---------------------------------------------------------------- item 22: formats
def _formats(sheets, title):
    t = sheets.tabs[title]
    return t.get("frozen"), t.get("bold", set()), t.get("wrap", {})


def test_formats_on_answers_frozen_bold_wrap_typed_clip_the_rest():
    _, sheets, _, _ = sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")])
    frozen, bold, wrap = _formats(sheets, "Answers")
    cols = sheets.tabs["Answers"]["cols"]
    assert frozen == 1 and bold == set(range(cols))
    wrapped = {c for c, w in wrap.items() if w == "WRAP"}
    assert wrapped == {6, 9, 13, 15, 17}
    assert [AMENDMENT_HEADINGS[c] for c in sorted(wrapped)] == [
        "main concerns", "will reach out (students)", "tried a resource (reply as typed)", "got the help needed",
        "what got in the way"]
    assert all(wrap[c] == "CLIP" for c in range(cols) if c not in wrapped)


def test_formats_on_conversations_wrap_the_typed_value_columns():
    _, sheets, _, _ = sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")])
    head = sheets.grid("Conversations")[0]
    frozen, bold, wrap = _formats(sheets, "Conversations")
    wrapped = sorted(head[c] for c, w in wrap.items() if w == "WRAP")
    assert frozen == 1 and wrapped == sorted(sync.TYPED_RESULTS)
    assert set(wrap) == set(range(sheets.tabs["Conversations"]["cols"]))


def test_formats_are_set_again_at_every_write_over_an_old_tab_set_by_hand():
    sheets = FakeSheets({"Answers": (900, 34)})
    t = sheets.tabs["Answers"]
    t.update(frozen=0, wrap={6: "CLIP", 7: "WRAP"}, bold=set())
    for c in range(34):  # the old 34-column layout
        t["cells"][(1, c + 1)] = f"old{c}"
    _, sheets, _, _ = sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")], sheets=sheets)
    frozen, _, wrap = _formats(sheets, "Answers")
    assert frozen == 1 and wrap[6] == "WRAP" and wrap[7] == "CLIP" and wrap[33] == "CLIP"
    assert sheets.grid("Answers")[0] == AMENDMENT_HEADINGS  # the old wider header is cleared


def test_clicks_and_sync_tabs_keep_their_formats_untouched():
    _, sheets, _, _ = sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")])
    for title in ("Clicks", "Sync"):
        assert not sheets.tabs[title].get("wrap") and not sheets.tabs[title].get("bold")


# ---------------------------------------------------------------- item 23 and 24
def test_values_stay_raw_and_eastern():
    run = first_day("r1", "c-vet", "2026-12-09T16:00:00Z", concerns="=IMPORTRANGE(\"x\")")
    _, sheets, _, _ = sync_once([run])
    r = answers(sheets)[1]["c-vet"]
    assert r["main concerns"] == "=IMPORTRANGE(\"x\")" and r["main concerns answered (ET)"] == "2026-12-09 11:02:00"


def test_the_sync_row_counts_people_and_runs():
    runs = [first_day("r1", "c-vet", "2026-12-09T16:00:00Z"), next_day("r2", "c-vet", "2026-12-10T17:00:00Z"),
            first_day("r3", "c-stu", "2026-12-09T17:00:00Z")]
    result, sheets, _, _ = sync_once(runs)
    assert sheets.grid("Sync")[0] == ["last sync (ET)", "status", "people", "runs", "clicks", "result columns",
                                      "detail"]
    assert sheets.grid("Sync")[1][1:6] == ["ok", "2", "3", "0", "9"]
    assert (result["people"], result["runs"]) == (2, 3)


# ---------------------------------------------------------------- Amendment 6: alignment and widths (R6-1)
ANSWER_WIDTHS = {  # the widths named in the log, one per heading
    "uuid": 270, "user type": 140, "org code": 140, "food confidence (0-10)": 129, "confidence band": 100,
    "confidence answered (ET)": 140, "main concerns": 260, "main concerns answered (ET)": 140,
    "resources sent (ET)": 140, "will reach out (students)": 260, "will reach out answered (ET)": 140,
    "next-day question sent (ET)": 144, "tried a resource": 100, "tried a resource (reply as typed)": 260,
    "tried a resource answered (ET)": 140, "got the help needed": 260, "got the help answered (ET)": 140,
    "what got in the way": 260, "what got in the way answered (ET)": 144, "first-day conversation": 106,
    "next-day conversation": 106, "last change (ET)": 140,
}


def _two_lines_fit(heading, px):
    chars = (px - sync.PAD_PX) / sync.CHAR_PX
    lines, line = 1, 0
    for w in heading.split():
        if len(w) > chars:
            return False
        need = len(w) if line == 0 else line + 1 + len(w)
        if need <= chars:
            line = need
        else:
            lines, line = lines + 1, len(w)
    return lines <= 2


@pytest.mark.parametrize("title", ["Answers", "Conversations"])
def test_r6_1_every_cell_top_aligned_and_the_heading_row_wraps(title):
    _, sheets, _, _ = sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")])
    t = sheets.tabs[title]
    assert t["valign"] == {c: "TOP" for c in range(t["cols"])}  # every column of the grid, every row
    assert t["header_wrap"] == {c: "WRAP" for c in range(t["cols"])}
    wrapped = {c for c, w in t["wrap"].items() if w == "WRAP"}  # the body keeps item 22's wrap and clip
    assert wrapped == ({6, 9, 13, 15, 17} if title == "Answers" else
                       {sheets.grid(title)[0].index(k) for k in sync.TYPED_RESULTS})


def test_r6_1_answers_widths_one_per_column_as_named():
    _, sheets, _, _ = sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")])
    widths = sheets.tabs["Answers"]["widths"]
    assert widths == {i: ANSWER_WIDTHS[h] for i, h in enumerate(AMENDMENT_HEADINGS)}


def test_r6_1_conversations_widths_follow_the_same_rules():
    _, sheets, _, _ = sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")])
    head = sheets.grid("Conversations")[0]
    widths = sheets.tabs["Conversations"]["widths"]
    assert set(widths) == set(range(len(head)))
    for i, h in enumerate(head):
        if h in sync.TYPED_RESULTS:
            assert widths[i] == sync.TYPED_PX, h
        elif h in ("uuid", "run"):
            assert widths[i] == sync.UUID_PX, h
        elif h.endswith("(ET)"):
            assert widths[i] >= sync.TIME_PX, h
        assert _two_lines_fit(h, widths[i]) or h in sync.TYPED_RESULTS, h


@pytest.mark.parametrize("heading", AMENDMENT_HEADINGS)
def test_r6_1_every_heading_fits_on_two_lines_and_nothing_is_narrower_than_the_floor(heading):
    px = ANSWER_WIDTHS[heading]
    assert px >= sync.MIN_PX and _two_lines_fit(heading, px)


def test_r6_1_uuids_and_times_have_room_to_show_whole():
    # 36 characters of a uuid and the 19 of YYYY-MM-DD HH:MM:SS at about 7.4 px a digit, plus the cell's padding
    assert sync.UUID_PX >= 36 * 7.4 and sync.TIME_PX >= 19 * 7.0


def test_r6_1_re_set_over_an_old_tab_set_by_hand():
    sheets = FakeSheets({"Answers": (900, 34)})
    t = sheets.tabs["Answers"]
    t.update(valign={c: "BOTTOM" for c in range(34)}, widths={c: 100 for c in range(34)}, header_wrap={})
    _, sheets, _, _ = sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")], sheets=sheets)
    t = sheets.tabs["Answers"]
    assert t["valign"] == {c: "TOP" for c in range(34)}  # the old wider columns too
    assert [t["widths"][c] for c in range(22)] == [ANSWER_WIDTHS[h] for h in AMENDMENT_HEADINGS]
    assert all(t["header_wrap"][c] == "WRAP" for c in range(34))


def test_r6_1_clicks_and_sync_are_untouched():
    _, sheets, _, _ = sync_once([first_day("r1", "c-vet", "2026-12-09T16:00:00Z")])
    for title in ("Clicks", "Sync"):
        t = sheets.tabs[title]
        assert not t.get("valign") and not t.get("widths") and not t.get("header_wrap")


def test_r6_1_the_heading_row_wrap_comes_after_the_body_formats():
    reqs = sync.format_requests(7, 120, 25, [6], [100] * 22)
    order = [(r["repeatCell"]["range"]["startRowIndex"], r["repeatCell"]["range"]["endRowIndex"],
              r["repeatCell"]["fields"]) for r in reqs if "repeatCell" in r]
    header_wrap = order.index((0, 1, "userEnteredFormat.wrapStrategy"))
    assert all(o[2] != "userEnteredFormat.wrapStrategy" for o in order[header_wrap + 1:])
