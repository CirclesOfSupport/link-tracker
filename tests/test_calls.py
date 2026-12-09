"""Links without /c/, a separate base for call links, and call links for the numbers CALL_LINK_NUMBERS names."""
import re

import pytest

from conftest import BASE, wrap

GO = "https://go.example.org"
CALL = "https://call.example.org"
HOTLINE = ("(1) National Hunger Hotline can connect you to meal sites and food banks near you. "
           "Call 866-348-6479, Monday-Friday 8AM-8PM EST.")
STD = (f"I’ve located some resources that help people with food.\n\n{HOTLINE}  \n\n(2) Hunger Free America Directory "
       "lists food assistance locations near you. (https://findfood.hungerfreeamerica.org) ")
WEB = "https://findfood.hungerfreeamerica.org"
# a cell shaped like the row's busiest one: a call line, a text line, a short number, a texted keyword
MIXED = ("(2) Feeding Example - (https://example.org/); \nCall: 540-299-0004\nText: 276-274-9131\n"
         "Email: help@example.org \n\n(3) 211 Example - (https://211.example.org/); \nCall: 211 or 800-230-6977\n"
         "Text: “CONNECT” to 247211\n\n(4) Pantry at 260 S Main Rd. Town OH 45335 (by appointment, call 937-971-8067)")


def links(text, base):
    return re.findall(re.escape(base) + r"/([0-9A-Za-z]{8})(?![0-9A-Za-z])", text)


@pytest.fixture
def calls(app_client, monkeypatch):
    """Call links on for every calling number, on their own base, web links on theirs."""
    monkeypatch.setenv("LINK_BASE_URL", GO)
    monkeypatch.setenv("CALL_LINK_BASE_URL", CALL)
    monkeypatch.setenv("CALL_LINK_NUMBERS", "all")
    return app_client


def strip_added(text, base=CALL):
    """The text with every added call link taken out again."""
    return re.sub(r" Tap to call(?: [^:\n]+)?: " + re.escape(base) + r"/[0-9A-Za-z]{8}", "", text)


# ---------------------------------------------------------------- item 6: links without /c/
def test_a_web_link_is_the_base_and_the_token(app_client):
    body = wrap(app_client, STD).get_json()
    t = links(body["text"], BASE)
    assert len(t) == 1 and body["text"] == STD.replace(WEB, f"{BASE}/{t[0]}") and f"{BASE}/c/" not in body["text"]


def test_a_token_answers_at_the_root_and_under_c(app_client, bq):
    t = links(wrap(app_client, STD).get_json()["text"], BASE)[0]
    for path in (f"/{t}", f"/c/{t}"):
        r = app_client.get(path)
        assert r.status_code == 302 and r.headers["Location"] == WEB
    assert [c["token"] for c in bq.tables[bq.clicks_table]] == [t, t]


def test_head_at_the_root_answers_without_a_row(app_client, bq):
    t = links(wrap(app_client, STD).get_json()["text"], BASE)[0]
    r = app_client.head(f"/{t}")
    assert r.status_code == 302 and r.headers["Location"] == WEB and not bq.tables[bq.clicks_table]


def test_an_unknown_token_at_the_root_goes_home_with_a_row(app_client, bq):
    r = app_client.get("/ZZZZ9999")
    assert r.status_code == 302 and r.headers["Location"] == "https://earlyalert.me"
    assert bq.tables[bq.clicks_table][-1]["known"] is False


@pytest.mark.parametrize("path", ["/AbCd123", "/AbCd12345", "/AbCd-234", "/abc", "/favicon.ico", "/robots.txt",
                                  "/" + "A" * 300, "/AbCd1234/x/y", "/-bad/AbCd1234", "/" + "w" * 33 + "/AbCd1234"])
def test_a_root_path_that_is_not_a_token_is_404_and_writes_nothing(app_client, bq, path):
    assert app_client.get(path).status_code == 404 and app_client.head(path).status_code == 404
    assert not bq.tables[bq.clicks_table] and not bq.queries


@pytest.mark.parametrize("path,method,status", [("/health", "get", 200), ("/wrap", "get", 405), ("/sync", "get", 405),
                                                ("/", "get", 404)])
def test_the_named_endpoints_keep_their_answers(app_client, bq, path, method, status):
    assert getattr(app_client, method)(path).status_code == status and not bq.tables[bq.clicks_table]


def test_a_link_written_by_this_service_is_not_wrapped_again(calls):
    once = wrap(calls, STD).get_json()
    twice = wrap(calls, once["text"]).get_json()
    assert twice["text"] == once["text"] and twice["links"] == 0


# ---------------------------------------------------------------- item 7: two bases
def test_web_and_call_links_use_their_own_bases(calls):
    text = wrap(calls, STD).get_json()["text"]
    assert len(links(text, GO)) == 1 and len(links(text, CALL)) == 1 and BASE not in text


def test_the_call_base_falls_back_to_the_web_base_then_the_service(app_client, monkeypatch):
    monkeypatch.setenv("CALL_LINK_NUMBERS", "all")
    assert "Tap to call: " + BASE + "/" in wrap(app_client, STD).get_json()["text"]
    monkeypatch.setenv("LINK_BASE_URL", GO)
    text = wrap(app_client, STD, uuid="contact-2").get_json()["text"]
    assert "Tap to call: " + GO + "/" in text and BASE not in text


def test_a_token_answers_on_any_host(calls, bq):
    text = wrap(calls, STD).get_json()["text"]
    web, call = links(text, GO)[0], links(text, CALL)[0]
    for host in ("go.example.org", "call.example.org", "link-tracker-abc-ue.a.run.app"):
        assert calls.get(f"/{web}", headers={"Host": host}).headers["Location"] == WEB
        assert calls.get(f"/{call}", headers={"Host": host}).status_code == 200


# ---------------------------------------------------------------- item 8: call links
def test_the_approved_line(calls):
    text = wrap(calls, STD).get_json()["text"]
    t = links(text, CALL)[0]
    assert (f"Call 866-348-6479, Monday-Friday 8AM-8PM EST. Tap to call: {CALL}/{t}  \n\n") in text
    assert strip_added(text).replace(f"{GO}/{links(text, GO)[0]}", WEB) == STD


def test_with_the_setting_empty_phone_numbers_are_left_as_round_1_left_them(app_client, bq):
    body = wrap(app_client, MIXED).get_json()
    assert "Tap to call" not in body["text"] and body["links"] == 2
    assert all(r["url"].startswith("https://") for r in bq.tables[bq.tokens_table])


def test_every_calling_number_gets_one_link_at_the_end_of_its_line(calls, bq):
    body = wrap(calls, MIXED).get_json()
    text = body["text"]
    lines = text.split("\n")
    with_links = [ln for ln in lines if "Tap to call" in ln]
    assert len(with_links) == 3 and body["links"] == 2 + 3
    assert with_links[0].startswith("Call: 540-299-0004 Tap to call: " + CALL + "/")
    assert with_links[1].startswith("Call: 211 or 800-230-6977 Tap to call: " + CALL + "/")
    assert with_links[2].startswith("(4) Pantry at 260 S Main Rd. Town OH 45335 (by appointment, call 937-971-8067) "
                                    "Tap to call: " + CALL + "/")
    for ln in lines:
        if ln.startswith("Text:"):
            assert "Tap to call" not in ln
    tel = sorted(r["url"] for r in bq.tables[bq.tokens_table] if r["url"].startswith("tel:"))
    assert tel == ["tel:+15402990004", "tel:+18002306977", "tel:+19379718067"]
    restored = strip_added(text)
    for t, url in ((t, r["url"]) for r in bq.tables[bq.tokens_table] for t in [r["token"]] if r["url"].startswith("http")):
        restored = restored.replace(f"{GO}/{t}", url)
    assert restored == MIXED


@pytest.mark.parametrize("typed", ["866-348-6479", "(866) 348-6479", "(866)348-6479", "1-866-348-6479",
                                   "+1 866-348-6479", "+1 (866) 348-6479", "1 (866) 348-6479"])
def test_the_shapes_a_number_may_take(calls, bq, typed):
    text = wrap(calls, f"Call {typed} today.").get_json()["text"]
    assert text.startswith(f"Call {typed} today. Tap to call: {CALL}/")
    assert [r["url"] for r in bq.tables[bq.tokens_table]] == ["tel:+18663486479"]


@pytest.mark.parametrize("plain", ["Call 211 now.", "Text CONNECT to 247211", "Room 2004, zip 45335",
                                   "Call 866-348-647 now", "Call 866-348-64790 now", "Call 866.348.6479 now",
                                   "Call 166-348-6479 now", "Call 866-148-6479 now", "id 12866-348-6479",
                                   "ref 866-348-6479-2", "code A866-348-6479", "Mail me at 866-348-6479x",
                                   "See https://example.org/866-348-6479 now", "Text: 866-348-6479",
                                   "- Text 866-348-6479 with a keyword", "(5) Text 866-348-6479", "3. TEXT 866-348-6479",
                                   "24557 University Ave. in Loma Linda", "11011 120th Ave NE, Kirkland, WA 98033"])
def test_what_is_not_a_calling_number(calls, bq, plain):
    text = wrap(calls, plain).get_json()["text"]
    assert "Tap to call" not in text
    assert not [r for r in bq.tables[bq.tokens_table] if r["url"].startswith("tel:")]


def test_a_line_with_two_numbers_names_each(calls):
    src = "Call the hotline at 855-444-5556 or (414) 955-8295 after hours."
    text = wrap(calls, src).get_json()["text"]
    a, b = links(text, CALL)
    assert text == f"{src} Tap to call 855-444-5556: {CALL}/{a} Tap to call (414) 955-8295: {CALL}/{b}"


def test_the_same_number_twice_is_one_token(calls, bq):
    text = wrap(calls, "Call 866-348-6479.\nOr again: 866-348-6479").get_json()["text"]
    t = links(text, CALL)
    assert len(t) == 2 and t[0] == t[1] and len(bq.tables[bq.tokens_table]) == 1


def test_a_repeat_wrap_returns_the_same_tokens(calls, bq):
    first = wrap(calls, MIXED).get_json()["text"]
    second = wrap(calls, MIXED).get_json()["text"]
    assert first == second and len(bq.tables[bq.tokens_table]) == 2 + 3


def test_tokens_are_per_person(calls):
    a = links(wrap(calls, STD, uuid="contact-1").get_json()["text"], CALL)
    b = links(wrap(calls, STD, uuid="contact-2").get_json()["text"], CALL)
    assert a != b


def test_a_text_with_only_a_phone_number_needs_a_uuid(calls):
    r = wrap(calls, "Call 866-348-6479.", uuid="")
    assert r.status_code == 400


@pytest.mark.parametrize("value,linked", [
    ("", []), ("all", ["5402990004", "8002306977", "9379718067"]), ("ALL", ["5402990004", "8002306977", "9379718067"]),
    ("800-230-6977", ["8002306977"]), ("(800) 230-6977; 540-299-0004", ["5402990004", "8002306977"]),
    ("+18002306977,9379718067", ["8002306977", "9379718067"]), ("8663486479", []),
    ("276-274-9131", []), ("hotline", []),
])
def test_call_link_numbers_chooses_which_numbers(app_client, bq, monkeypatch, value, linked):
    monkeypatch.setenv("CALL_LINK_NUMBERS", value)
    text = wrap(app_client, MIXED).get_json()["text"]
    got = sorted(r["url"][-10:] for r in bq.tables[bq.tokens_table] if r["url"].startswith("tel:"))
    assert got == linked and text.count("Tap to call") == len(linked)


@pytest.mark.parametrize("value,shown", [("", "none"), ("all", "all"), ("866-348-6479", 1),
                                         ("866-348-6479 800-230-6977", 2), ("hotline", 0)])
def test_health_says_which_numbers_get_call_links_without_listing_them(app_client, monkeypatch, value, shown):
    monkeypatch.setenv("CALL_LINK_NUMBERS", value)
    body = app_client.get("/health").get_json()
    assert body["call_links"] == shown and "348" not in str(body)


def test_pieces_are_cut_after_the_links_are_in_and_never_inside_one(calls):
    filler = "word " * 88
    src = f"(1) {filler}Call 866-348-6479, Monday-Friday 8AM-8PM EST.\n\n(2) More at https://example.org/x"
    body = wrap(calls, src).get_json()
    pieces = [body[f"text_{i}"] for i in range(1, body["segments"] + 1)]
    assert all(len(p) <= 500 for p in pieces) and len(pieces) >= 2
    link = f"{CALL}/{links(body['text'], CALL)[0]}"
    assert sum(link in p for p in pieces) == 1


# ---------------------------------------------------------------- item 9: what a call link's tap answers
def test_a_call_tap_is_recorded_and_answers_the_call_page(calls, bq):
    t = links(wrap(calls, STD).get_json()["text"], CALL)[0]
    r = calls.get(f"/{t}", headers={"User-Agent": "TestPhone/2.0"})
    assert r.status_code == 200 and r.mimetype == "text/html"
    assert r.headers["Cache-Control"] == "no-store" and "Location" not in r.headers
    row = bq.tables[bq.clicks_table][-1]
    assert row["known"] is True and row["url"] == "tel:+18663486479" and row["token"] == t
    assert row["user_agent"] == "TestPhone/2.0"


def test_the_call_page(calls):
    t = links(wrap(calls, STD).get_json()["text"], CALL)[0]
    html = calls.get(f"/{t}").get_data(as_text=True)
    assert re.findall(r'href="([^"]*)"', html) == ["tel:+18663486479"]  # one link, the number's
    assert ">Call 866-348-6479</a>" in html and "<title>Early Alert</title>" in html
    assert 'window.location.href=document.getElementById("call").getAttribute("href")' in html  # opens by itself
    assert not re.search(r"(src|href)=\"https?:|@import|url\(", html)  # no outside file
    low = html.lower()
    assert not any(w in low for w in ("tracker", "track", "link-tracker", "cloud run", "run.app", "google"))


def test_head_of_a_call_link_answers_the_page_headers_without_a_row(calls, bq):
    t = links(wrap(calls, STD).get_json()["text"], CALL)[0]
    r = calls.head(f"/{t}")
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store" and not bq.tables[bq.clicks_table]


def test_a_call_link_still_answers_after_the_setting_is_emptied(calls, bq, monkeypatch):
    t = links(wrap(calls, STD).get_json()["text"], CALL)[0]
    monkeypatch.setenv("CALL_LINK_NUMBERS", "")
    assert calls.get(f"/{t}").status_code == 200


@pytest.mark.parametrize("stored", ["tel:911", "tel:+1866348647", "tel:+18663486479;ext=1", "javascript:alert(1)",
                                    "sms:+18663486479", "tel:+18663486479<script>"])
def test_a_stored_address_that_is_not_a_web_or_call_address_goes_home(app_client, bq, stored):
    bq.tables[bq.tokens_table].append(dict(token="Weird001", uuid="c", url=stored, org="nova", source="food-week",
                                           created_at="2026-12-01T00:00:00+00:00"))
    r = app_client.get("/Weird001")
    assert r.status_code == 302 and r.headers["Location"] == "https://earlyalert.me"
    assert bq.tables[bq.clicks_table][-1]["known"] is False
