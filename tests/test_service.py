"""The endpoints against a stand-in BigQuery: wrapping, the redirect and its log, and who may call what."""
from urllib.parse import quote

import pytest

from conftest import BASE, SECRET, wrap

STD = ("I’ve located some resources that help people with food.\n\n(1) National Hunger Hotline can connect "
       "you to meal sites and food banks near you. Call 866-348-6479, Monday-Friday 8AM-8PM EST.\n\n(2) Hunger Free "
       "America Directory lists food assistance locations near you - just enter your address. "
       "(https://findfood.hungerfreeamerica.org) \n\n(3) Feeding America Directory can help you find free food and "
       "groceries today. (https://www.feedingamerica.org/need-help-find-food) ")
A = "https://findfood.hungerfreeamerica.org"
B = "https://www.feedingamerica.org/need-help-find-food"


def tokens_in(text):
    import re
    return re.findall(re.escape(BASE) + r"/([0-9A-Za-z]{8})(?![0-9A-Za-z])", text)


# ---------------------------------------------------------------- /wrap
def test_wrap_replaces_each_address_and_nothing_else(app_client, bq):
    r = wrap(app_client, STD)
    assert r.status_code == 200
    body = r.get_json()
    assert body["links"] == 2
    t = tokens_in(body["text"])
    assert len(t) == 2
    assert body["text"] == STD.replace(A, f"{BASE}/{t[0]}").replace(B, f"{BASE}/{t[1]}")
    rows = bq.tables[bq.tokens_table]
    assert sorted((r["uuid"], r["url"], r["org"], r["source"]) for r in rows) == sorted(
        [("contact-1", A, "nova", "food-week"), ("contact-1", B, "nova", "food-week")])
    assert all(r["created_at"] for r in rows)


def test_same_person_same_address_reuses_the_token(app_client, bq):
    t1 = tokens_in(wrap(app_client, STD).get_json()["text"])
    t2 = tokens_in(wrap(app_client, STD).get_json()["text"])
    assert t1 == t2
    assert len(bq.tables[bq.tokens_table]) == 2


def test_reuse_survives_a_new_instance(app_client, bq):
    import main
    from store import Store

    t1 = tokens_in(wrap(app_client, STD).get_json()["text"])
    main._store = Store(bq, bq.tokens_table, bq.clicks_table, main.token_key(SECRET))
    t2 = tokens_in(wrap(app_client, STD).get_json()["text"])
    assert t1 == t2 and len(bq.tables[bq.tokens_table]) == 2


def test_reuse_survives_a_changed_secret(app_client, bq, monkeypatch):
    import main
    from store import Store

    t1 = tokens_in(wrap(app_client, STD).get_json()["text"])
    monkeypatch.setenv("LINK_SECRET", "rotated")
    main._store = Store(bq, bq.tokens_table, bq.clicks_table, main.token_key("rotated"))
    t2 = tokens_in(wrap(app_client, STD, secret="rotated").get_json()["text"])
    assert t1 == t2 and len(bq.tables[bq.tokens_table]) == 2


def test_two_people_get_two_tokens(app_client, bq):
    t1 = tokens_in(wrap(app_client, STD, uuid="contact-1").get_json()["text"])
    t2 = tokens_in(wrap(app_client, STD, uuid="contact-2").get_json()["text"])
    assert not set(t1) & set(t2)
    assert len(bq.tables[bq.tokens_table]) == 4


def test_the_same_address_twice_in_one_text_gets_one_token(app_client, bq):
    text = f"First {A} then again ({A})."
    body = wrap(app_client, text).get_json()
    t = tokens_in(body["text"])
    assert body["links"] == 2 and t[0] == t[1]
    assert len(bq.tables[bq.tokens_table]) == 1


def test_a_held_token_moves_to_the_next_one(app_client, bq):
    import linkwrap
    import main

    key = main.token_key(SECRET)
    taken = linkwrap.make_token(key, "contact-1", A)
    bq.tables[bq.tokens_table].append(dict(token=taken, uuid="someone-else", url="https://other.example.org",
                                           org="x", source="food-week", created_at="2026-12-01T00:00:00+00:00"))
    t = tokens_in(wrap(app_client, f"see {A}").get_json()["text"])
    assert t == [linkwrap.make_token(key, "contact-1", A, attempt=1)]
    assert app_client.get(f"/c/{taken}").headers["Location"] == "https://other.example.org"


@pytest.mark.parametrize("text", ["", "N/A", "  n/a ", "Contact your guidance counselor"])
def test_nothing_to_wrap_returns_the_text_and_touches_nothing(app_client, bq, text):
    body = wrap(app_client, text, uuid="").get_json()
    assert body["text"] == text and body["links"] == 0
    pieces = [body[f"text_{i}"] for i in range(1, body["segments"] + 1)]
    assert pieces == ([] if not text.strip() else [text.strip()])
    assert bq.queries == [] and bq.inserts == []


def test_values_are_url_decoded(app_client):
    body = wrap(app_client, STD, encode=True).get_json()
    assert body["text"].startswith("I’ve located") and "\n\n(1) National" in body["text"]


def test_plus_as_space_is_decoded(app_client):
    raw = "Call 866-348-6479. See https://example.org/a"
    r = app_client.post("/wrap", json={"uuid": "c1", "text": raw.replace(" ", "+"), "org": "nova",
                                        "source": "food-week"}, headers={"X-Link-Secret": SECRET})
    assert r.get_json()["text"].startswith("Call 866-348-6479. See " + BASE + "/")


def test_a_literal_plus_survives_when_encoded(app_client):
    raw = "Call +1 866-348-6479 or https://example.org/a"
    out = wrap(app_client, raw).get_json()["text"]
    assert out.startswith("Call +1 866-348-6479 or " + BASE + "/")


def test_wrap_needs_the_secret(app_client):
    assert wrap(app_client, STD, secret="").status_code == 401
    assert wrap(app_client, STD, secret="wrong").status_code == 401


def test_wrap_refuses_when_no_secret_is_configured(app_client, monkeypatch):
    monkeypatch.delenv("LINK_SECRET")
    assert wrap(app_client, STD, secret="").status_code == 503


def test_wrap_bad_bodies(app_client):
    h = {"X-Link-Secret": SECRET}
    assert app_client.post("/wrap", data="not json", headers=h, content_type="application/json").status_code == 400
    assert app_client.post("/wrap", json=["a"], headers=h).status_code == 400
    assert wrap(app_client, STD, uuid="").status_code == 400
    assert wrap(app_client, "x" * 20001 + " https://example.org").status_code == 400


def test_wrap_storage_failure_is_a_502_and_leaves_no_half_state(app_client, bq):
    bq.fail_inserts_into.add(bq.tokens_table)
    assert wrap(app_client, STD).status_code == 502
    bq.fail_inserts_into.clear()
    body = wrap(app_client, STD).get_json()
    assert body["links"] == 2 and len(bq.tables[bq.tokens_table]) == 2


def test_a_tracked_link_in_the_text_is_left_alone(app_client, bq):
    first = wrap(app_client, f"see {A}").get_json()["text"]
    again = wrap(app_client, first).get_json()
    assert again["text"] == first and again["links"] == 0


# ---------------------------------------------------------------- /c/<token>
def test_known_token_redirects_and_logs_one_click(app_client, bq):
    t = tokens_in(wrap(app_client, STD).get_json()["text"])[0]
    r = app_client.get(f"/c/{t}", headers={"User-Agent": "TestPhone/1.0"})
    assert r.status_code == 302 and r.headers["Location"] == A
    assert r.headers["Cache-Control"] == "no-store"
    clicks = bq.tables[bq.clicks_table]
    assert len(clicks) == 1
    c = clicks[0]
    assert (c["token"], c["uuid"], c["url"], c["org"], c["source"], c["user_agent"], c["known"]) == \
        (t, "contact-1", A, "nova", "food-week", "TestPhone/1.0", True)
    assert c["clicked_at"]


def test_googtrans_address_round_trips(app_client):
    url = "https://www.unitedfoodbank.org/get-help/find-food/#googtrans(en|en)"
    t = tokens_in(wrap(app_client, f"Locator: {url}\n\n(2)").get_json()["text"])[0]
    assert app_client.get(f"/c/{t}").headers["Location"] == url


def test_a_click_on_a_new_instance_reads_the_table(app_client, bq):
    import main
    from store import Store

    t = tokens_in(wrap(app_client, STD).get_json()["text"])[1]
    main._store = Store(bq, bq.tokens_table, bq.clicks_table, main.token_key(SECRET))
    assert app_client.get(f"/c/{t}").headers["Location"] == B


def test_unknown_token_goes_home_and_is_logged_unknown(app_client, bq):
    r = app_client.get("/c/ZZZZ9999")
    assert r.status_code == 302 and r.headers["Location"] == "https://earlyalert.me"
    c = bq.tables[bq.clicks_table][0]
    assert c["known"] is False and c["token"] == "ZZZZ9999" and c["uuid"] is None and c["url"] is None


def test_unknown_token_is_not_queried_twice_in_a_row(app_client, bq):
    app_client.get("/c/ZZZZ9999")
    n = len(bq.queries)
    app_client.get("/c/ZZZZ9999")
    assert len(bq.queries) == n


@pytest.mark.parametrize("path", ["/c/abc", "/c/" + "A" * 300, "/c/AbCd-234", "/c/a/b/c", "/c/..%2F..%2Fetc"])
def test_malformed_tokens_go_home_without_a_query(app_client, bq, path):
    r = app_client.get(path)
    assert r.status_code == 302 and r.headers["Location"] == "https://earlyalert.me"
    assert bq.queries == []
    c = bq.tables[bq.clicks_table][0]
    assert c["known"] is False and len(c["token"]) <= 64


@pytest.mark.parametrize("query", ["?url=https://evil.example", "?next=https://evil.example",
                                   "?redirect=//evil.example", "?u=javascript:alert(1)"])
def test_the_request_never_chooses_the_target(app_client, query):
    t = tokens_in(wrap(app_client, STD).get_json()["text"])[0]
    assert app_client.get(f"/c/{t}{query}").headers["Location"] == A
    assert app_client.get(f"/c/ZZZZ9999{query}").headers["Location"] == "https://earlyalert.me"


def test_a_stored_non_web_address_is_never_a_target(app_client, bq):
    bq.tables[bq.tokens_table].append(dict(token="Evil0001", uuid="x", url="javascript:alert(1)", org="",
                                           source="", created_at="2026-12-01T00:00:00+00:00"))
    assert app_client.get("/c/Evil0001").headers["Location"] == "https://earlyalert.me"


def test_head_redirects_without_a_click_row(app_client, bq):
    t = tokens_in(wrap(app_client, STD).get_json()["text"])[0]
    r = app_client.head(f"/c/{t}")
    assert r.status_code == 302 and r.headers["Location"] == A
    assert bq.tables[bq.clicks_table] == []


def test_a_failed_click_write_still_redirects(app_client, bq):
    t = tokens_in(wrap(app_client, STD).get_json()["text"])[0]
    bq.fail_inserts_into.add(bq.clicks_table)
    r = app_client.get(f"/c/{t}")
    assert r.status_code == 302 and r.headers["Location"] == A


def test_a_failed_lookup_still_redirects_home(app_client, bq):
    bq.fail_queries = True
    r = app_client.get("/c/AbCd1234")
    assert r.status_code == 302 and r.headers["Location"] == "https://earlyalert.me"


# ---------------------------------------------------------------- /sync auth and /health
def test_sync_needs_a_token(app_client):
    assert app_client.post("/sync").status_code == 401


def test_oidc_caller_rules():
    import auth

    def verify(token, request, audience):
        if token == "bad":
            raise ValueError("bad signature")
        if audience != "https://svc":
            raise ValueError("wrong audience")
        return {"email": "a@x", "email_verified": token != "unverified"}

    assert auth.oidc_caller("", "https://svc", verify) is None
    assert auth.oidc_caller("Basic abc", "https://svc", verify) is None
    assert auth.oidc_caller("Bearer bad", "https://svc", verify) is None
    assert auth.oidc_caller("Bearer ok", "https://other", verify) is None
    assert auth.oidc_caller("Bearer ok", "", verify) is None
    assert auth.oidc_caller("Bearer unverified", "https://svc", verify) is None
    assert auth.oidc_caller("Bearer ok", "https://svc", verify) == "a@x"


def test_sync_refuses_without_settings_for_the_right_caller(app_client, monkeypatch):
    import auth

    monkeypatch.setenv("SYNC_INVOKER", "sched@x")
    for n in ("TEXTIT_TOKEN", "FLOW_UUIDS", "FOOD_FLOW_UUID", "LOG_SHEET_ID"):
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setattr(auth, "oidc_caller", lambda h, aud: "sched@x")
    r = app_client.post("/sync", headers={"Authorization": "Bearer t"})
    assert r.status_code == 503 and set(r.get_json()["missing"]) == {"TEXTIT_TOKEN", "FLOW_UUIDS", "LOG_SHEET_ID"}


def test_sync_wrong_caller_is_403(app_client, monkeypatch):
    import auth

    monkeypatch.setenv("SYNC_INVOKER", "sched@x")
    monkeypatch.setattr(auth, "oidc_caller", lambda h, aud: "someone@else")
    assert app_client.post("/sync", headers={"Authorization": "Bearer t"}).status_code == 403


def test_health_names_settings_not_values(app_client):
    body = app_client.get("/health").get_json()
    assert body["status"] == "ok" and body["configured"]["LINK_SECRET"] is True
    assert SECRET not in str(body)


def test_a_non_ascii_address_is_percent_encoded_in_the_header(app_client):
    url = "https://example.org/café?q=ü"
    t = tokens_in(wrap(app_client, f"see {url} now").get_json()["text"])[0]
    assert app_client.get(f"/c/{t}").headers["Location"] == "https://example.org/caf%C3%A9?q=%C3%BC"


# ---------------------------------------------------------------- /wrap pieces (owner amendment 1)
def pieces_of(body):
    assert set(k for k in body if k.startswith("text_")) == {f"text_{i}" for i in range(1, body["segments"] + 1)}
    return [body[f"text_{i}"] for i in range(1, body["segments"] + 1)]


def test_wrap_returns_pieces_of_the_wrapped_text(app_client):
    body = wrap(app_client, STD).get_json()
    pieces = pieces_of(body)
    assert body["segments"] == len(pieces) >= 1
    assert all(len(p) <= 500 for p in pieces)
    assert "".join("".join(pieces).split()) == "".join(body["text"].split())
    for t in tokens_in(body["text"]):
        assert sum(f"{BASE}/{t}" in p for p in pieces) == 1


def test_a_long_item_is_cut_but_never_inside_a_link(app_client):
    filler = "word " * 95  # 475 characters, then a link straddles the 500 mark
    body = wrap(app_client, f"(1) {filler}https://example.org/far/away/page and more words after it").get_json()
    pieces = pieces_of(body)
    assert len(pieces) == 2 and all(len(p) <= 500 for p in pieces)
    link = f"{BASE}/{tokens_in(body['text'])[0]}"
    assert link not in pieces[0] and pieces[1].startswith(link)


# ---------------------------------------------------------------- finding 1: unknown codes have a fixed cost
def code(i):
    """A different well-formed code for every i."""
    digits = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    out = ""
    for _ in range(8):
        i, r = divmod(i, 62)
        out = digits[r] + out
    return out


def stored(bq, token, url, uuid="contact-7"):
    bq.tables[bq.tokens_table].append(dict(token=token, uuid=uuid, url=url, org="nova", source="food-week",
                                           created_at="2026-12-01T00:00:00+00:00"))


def test_f1_5000_different_unknown_codes_cost_at_most_the_limit(app_client, bq, clock):
    import store

    for i in range(5000):
        r = app_client.get(f"/c/{code(i)}")
        assert r.status_code == 302 and r.headers["Location"] == "https://earlyalert.me"
    assert len(bq.queries) == store.UNKNOWN_LOOKUP_LIMIT == 10
    assert len(app_client.store._unknown) == 10 <= store.UNKNOWN_MAX_REMEMBERED
    assert len(bq.tables[bq.clicks_table]) == 5000 and not any(c["known"] for c in bq.tables[bq.clicks_table])
    clock.now += 3600  # an hour on, one more code: the remembered codes are gone, not kept for good
    app_client.get(f"/c/{code(5000)}")
    assert len(app_client.store._unknown) == 1 and len(bq.queries) == 11


def test_f1_unknown_codes_arriving_slowly_are_forgotten_after_five_minutes(app_client, bq, clock):
    most = 0
    for i in range(3000):  # one every 7 seconds for almost six hours: under the limit, so each is looked up
        app_client.head(f"/c/{code(i)}")
        most = max(most, len(app_client.store._unknown))
        clock.now += 7
    assert len(bq.queries) == 3000 and most == 43  # 300 seconds of codes at one every 7 seconds


def test_f1_remembered_codes_are_capped_whatever_the_other_settings(app_client, bq, clock, monkeypatch):
    import store

    monkeypatch.setattr(store, "UNKNOWN_TTL_SECONDS", 10 ** 9)
    monkeypatch.setattr(store, "UNKNOWN_LOOKUP_LIMIT", 10 ** 9)
    for i in range(1500):
        app_client.head(f"/c/{code(i)}")
    held = list(app_client.store._unknown)
    assert len(held) == store.UNKNOWN_MAX_REMEMBERED == 1000 and held[0] == code(500) and held[-1] == code(1499)


def test_f1_lookups_resume_when_the_minute_has_passed(app_client, bq, clock):
    for i in range(50):
        app_client.head(f"/c/{code(i)}")
    assert len(bq.queries) == 10
    clock.now += 59
    app_client.head(f"/c/{code(50)}")
    assert len(bq.queries) == 10
    clock.now += 1
    app_client.head(f"/c/{code(51)}")
    assert len(bq.queries) == 11


def test_f1_the_same_unknown_code_is_asked_again_only_after_five_minutes(app_client, bq, clock):
    app_client.head("/c/ZZZZ9999")
    clock.now += 299
    app_client.head("/c/ZZZZ9999")
    assert len(bq.queries) == 1
    clock.now += 1
    app_client.head("/c/ZZZZ9999")
    assert len(bq.queries) == 2


def test_f1_a_known_code_in_memory_is_never_limited(app_client, bq):
    t = tokens_in(wrap(app_client, STD).get_json()["text"])[0]
    for i in range(50):
        app_client.head(f"/c/{code(i)}")
    n = len(bq.queries)
    assert app_client.get(f"/c/{t}").headers["Location"] == A and len(bq.queries) == n


def test_f1_a_known_code_not_in_memory_waits_out_a_flood(app_client, bq, clock):
    stored(bq, "Real0001", "https://example.org/pantry")
    for i in range(50):
        app_client.head(f"/c/{code(i)}")
    n = len(bq.queries)
    r = app_client.get("/c/Real0001")  # the cost of the limit: during a flood this real link goes home
    assert r.headers["Location"] == "https://earlyalert.me" and len(bq.queries) == n
    assert bq.tables[bq.clicks_table][-1]["known"] is False and bq.tables[bq.clicks_table][-1]["token"] == "Real0001"
    assert "Real0001" not in app_client.store._unknown  # not remembered as unknown: it was never looked up
    clock.now += 60
    assert app_client.get("/c/Real0001").headers["Location"] == "https://example.org/pantry"


def test_f1_known_codes_read_from_the_table_do_not_count(app_client, bq):
    for i in range(40):
        stored(bq, code(i), f"https://example.org/{i}")
    for i in range(40):  # a new instance and forty real taps in the same minute: every one is found
        assert app_client.head(f"/c/{code(i)}").headers["Location"] == f"https://example.org/{i}"
    assert len(bq.queries) == 40 and not app_client.store._unknown_lookups


def test_f1_a_failed_lookup_is_not_counted_or_remembered(app_client, bq):
    bq.fail_queries = True
    for i in range(30):
        assert app_client.head(f"/c/{code(i)}").headers["Location"] == "https://earlyalert.me"
    assert len(bq.queries) == 30 and not app_client.store._unknown and not app_client.store._unknown_lookups
    assert app_client.store._lookups_in_flight == 0


def test_f1_a_code_made_by_wrap_stops_being_unknown(app_client, bq):
    import linkwrap
    import main

    t = linkwrap.make_token(main.token_key(SECRET), "contact-1", A)
    assert app_client.head(f"/c/{t}").headers["Location"] == "https://earlyalert.me"
    assert t in tokens_in(wrap(app_client, STD).get_json()["text"])
    assert app_client.head(f"/c/{t}").headers["Location"] == A


def test_f1_lookups_at_the_same_moment_never_pass_the_limit(bq):
    import threading

    import store

    inside, release = threading.Semaphore(0), threading.Event()
    real_query = bq.query

    def slow_query(sql, job_config=None):
        inside.release()
        release.wait(5)
        return real_query(sql, job_config)

    bq.query = slow_query
    s = store.Store(bq, bq.tokens_table, bq.clicks_table, b"k" * 32)
    threads = [threading.Thread(target=s.lookup, args=(code(i),)) for i in range(64)]
    for t in threads:
        t.start()
    for _ in range(store.UNKNOWN_LOOKUP_LIMIT):
        assert inside.acquire(timeout=5)
    assert not inside.acquire(timeout=0.3)  # the eleventh never reaches the table
    release.set()
    for t in threads:
        t.join(5)
    assert len(bq.queries) == store.UNKNOWN_LOOKUP_LIMIT and s._lookups_in_flight == 0


# ---------------------------------------------------------------- the list of flows
F1 = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
F2 = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"


@pytest.mark.parametrize("value", [f"{F1},{F2}", f"{F1};{F2}", f"{F1} {F2}", f" {F1} , {F2} ;", f"{F1},{F2},{F1}"])
def test_flow_uuids_takes_a_list_with_any_separator(monkeypatch, value):
    import main

    monkeypatch.setenv("FLOW_UUIDS", value)
    monkeypatch.setenv("FOOD_FLOW_UUID", "cccccccc-3333-4333-8333-cccccccccccc")
    assert main.flow_uuids() == [F1, F2]


def test_the_single_flow_setting_is_still_read_when_the_list_is_empty(monkeypatch):
    import main

    monkeypatch.delenv("FLOW_UUIDS", raising=False)
    monkeypatch.setenv("FOOD_FLOW_UUID", F1)
    assert main.flow_uuids() == [F1]


def test_a_list_that_holds_no_uuid_is_not_configured(app_client, monkeypatch):
    import auth
    import main

    monkeypatch.setenv("FLOW_UUIDS", "part-one, part-two")
    monkeypatch.setenv("FOOD_FLOW_UUID", F1)  # not fallen back to: a mistyped list must be seen
    monkeypatch.setenv("TEXTIT_TOKEN", "t")
    monkeypatch.setenv("LOG_SHEET_ID", "wb")
    monkeypatch.setenv("SYNC_INVOKER", "sched@x")
    monkeypatch.setattr(auth, "oidc_caller", lambda h, aud: "sched@x")
    assert main.flow_uuids() == []
    r = app_client.post("/sync", headers={"Authorization": "Bearer t"})
    assert r.status_code == 503 and r.get_json()["missing"] == ["FLOW_UUIDS"]


def test_sync_reads_every_flow_in_the_list(app_client, monkeypatch):
    import auth
    import sync

    seen = {}

    def fake_run_sync(reader, store, writer, flows, source, runs_after=None, users_table=None):
        seen.update(flows=flows, source=source, runs_after=runs_after, users_table=users_table)
        return {"status": "ok", "people": 0, "runs": 0, "clicks": 0, "result_columns": 0}

    monkeypatch.setenv("FLOW_UUIDS", f"{F1};{F2}")
    monkeypatch.setenv("TEXTIT_TOKEN", "t")
    monkeypatch.setenv("LOG_SHEET_ID", "wb")
    monkeypatch.setenv("SYNC_INVOKER", "sched@x")
    monkeypatch.setattr(auth, "oidc_caller", lambda h, aud: "sched@x")
    monkeypatch.setattr("google.auth.default", lambda scopes=None: (object(), "project"))
    monkeypatch.setattr("googleapiclient.discovery.build", lambda *a, **k: type("S", (), {"spreadsheets": lambda s: s})())
    monkeypatch.setattr(sync, "run_sync", fake_run_sync)
    r = app_client.post("/sync", headers={"Authorization": "Bearer t"})
    assert r.status_code == 200 and seen == {"flows": [F1, F2], "source": "food-week", "runs_after": None,
                                             "users_table": None}
    monkeypatch.setenv("USERS_TABLE", "p.d.users")
    app_client.post("/sync", headers={"Authorization": "Bearer t"})
    assert seen["users_table"] == "p.d.users"


def test_health_counts_the_flows_without_naming_them(app_client, monkeypatch):
    monkeypatch.setenv("FLOW_UUIDS", f"{F1},{F2}")
    body = app_client.get("/health").get_json()
    assert body["flows"] == 2 and body["configured"]["FLOW_UUIDS"] is True and F1 not in str(body)


# ---------------------------------------------------------------- Amendment 4: memory held across syncs
def test_the_sheets_client_is_built_once_per_process(app_client, monkeypatch):
    import auth
    import sync

    built, closed = [], []
    monkeypatch.setenv("FLOW_UUIDS", F1)
    monkeypatch.setenv("TEXTIT_TOKEN", "t")
    monkeypatch.setenv("LOG_SHEET_ID", "wb")
    monkeypatch.setenv("SYNC_INVOKER", "sched@x")
    monkeypatch.setattr(auth, "oidc_caller", lambda h, aud: "sched@x")
    monkeypatch.setattr("google.auth.default", lambda scopes=None: (object(), "project"))
    monkeypatch.setattr("googleapiclient.discovery.build",
                        lambda *a, **k: built.append(1) or type("S", (), {"spreadsheets": lambda s: s})())
    real_reader = sync.TextItReader

    def reader(token):
        r = real_reader(token)
        real_close = r.http.close
        r.http.close = lambda: closed.append(1) or real_close()
        return r

    monkeypatch.setattr(sync, "TextItReader", reader)
    monkeypatch.setattr(sync, "run_sync", lambda *a, **k: {"status": "ok", "runs": 0, "clicks": 0, "result_columns": 0})
    for _ in range(3):
        assert app_client.post("/sync", headers={"Authorization": "Bearer t"}).status_code == 200
    assert built == [1] and closed == [1, 1, 1]


# ---------------------------------------------------------------- R7: a new Sheets connection each sync
def test_r7_each_sync_talks_to_sheets_over_a_new_connection_and_closes_it(app_client, monkeypatch):
    """The client is still built once (Amendment 4: memory); the connection is not kept between syncs,
    because the hour-old one was dead at the first call of every sync (BrokenPipeError, 12-16 to 12-19)."""
    import httplib2

    import auth
    import main
    import sync

    built, opened = [], []

    class Http(httplib2.Http):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.timeout_asked, self.was_closed = k.get("timeout"), False
            opened.append(self)

        def close(self):
            self.was_closed = True
            super().close()

    class Request:
        def execute(self, http=None):
            seen.append(http)
            return {}

    seen = []
    monkeypatch.setenv("FLOW_UUIDS", F1)
    monkeypatch.setenv("TEXTIT_TOKEN", "t")
    monkeypatch.setenv("LOG_SHEET_ID", "wb")
    monkeypatch.setenv("SYNC_INVOKER", "sched@x")
    monkeypatch.setattr(auth, "oidc_caller", lambda h, aud: "sched@x")
    monkeypatch.setattr("google.auth.default", lambda scopes=None: (object(), "project"))
    monkeypatch.setattr("googleapiclient.discovery.build",
                        lambda *a, **k: built.append(1) or type("S", (), {"spreadsheets": lambda s: s})())
    monkeypatch.setattr(httplib2, "Http", Http)

    def run_sync(reader, store, writer, *a, **k):
        writer._execute(Request(), "a call")
        writer._execute(Request(), "another call")
        return {"status": "ok", "runs": 0, "clicks": 0, "result_columns": 0}

    monkeypatch.setattr(sync, "run_sync", run_sync)
    for _ in range(3):
        assert app_client.post("/sync", headers={"Authorization": "Bearer t"}).status_code == 200
    assert built == [1] and len(opened) == 3
    assert all(h.was_closed for h in opened) and all(h.timeout_asked == main.SHEETS_TIMEOUT == 180 for h in opened)
    assert [s.http for s in seen] == [opened[0], opened[0], opened[1], opened[1], opened[2], opened[2]]
