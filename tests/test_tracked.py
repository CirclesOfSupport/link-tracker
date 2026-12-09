"""Only listed destinations become links, each written with its word: <base>/<word>/<token>."""
import re

import pytest

import linkwrap
from conftest import BASE, wrap

GO = "https://go.example.org"
LIST = "hungerfree=findfood.hungerfreeamerica.org;feedingamerica=feedingamerica.org"
HF = "https://findfood.hungerfreeamerica.org"
FA = "https://www.feedingamerica.org/need-help-find-food"
OTHER = "https://www.unitedfoodbank.org/get-help/find-food/#googtrans(en|en)"
VET = ("I’ve located some resources that help people with food.\n\n(1) National Hunger Hotline can connect you to "
       "meal sites and food banks near you. Call 866-348-6479, Monday-Friday 8AM-8PM EST.  \n\n(2) Hunger Free America "
       f"Directory lists food assistance locations near you - just enter your address. ({HF}) \n\n(3) Feeding America "
       f"Directory can help you find free food and groceries today. ({FA}) ")
LINK = re.compile(re.escape(GO) + r"/([a-z0-9-]+)/([0-9A-Za-z]{8})(?![0-9A-Za-z])")


@pytest.fixture
def listed(app_client, monkeypatch):
    monkeypatch.setenv("LINK_BASE_URL", GO)
    monkeypatch.setenv("TRACKED_LINKS", LIST)
    return app_client


# ---------------------------------------------------------------- item 11: only listed destinations
def test_listed_addresses_become_links_with_their_words(listed, bq):
    body = wrap(listed, VET).get_json()
    found = LINK.findall(body["text"])
    assert [w for w, _ in found] == ["hungerfree", "feedingamerica"] and body["links"] == 2
    urls = {r["token"]: r["url"] for r in bq.tables[bq.tokens_table]}
    assert [urls[t] for _, t in found] == [HF, FA]
    back = body["text"]
    for w, t in found:
        back = back.replace(f"{GO}/{w}/{t}", urls[t])
    assert back == VET


def test_an_address_not_listed_is_left_byte_for_byte_with_no_token(listed, bq):
    src = f"(1) Pantry Locator: {OTHER}\n\n(2) See ({HF}) and https://example.org/x?y=1"
    body = wrap(listed, src).get_json()
    assert body["links"] == 1 and OTHER in body["text"] and "https://example.org/x?y=1" in body["text"]
    assert [r["url"] for r in bq.tables[bq.tokens_table]] == [HF]
    assert body["text"] == src.replace(HF, f"{GO}/hungerfree/{LINK.findall(body['text'])[0][1]}")


def test_a_text_with_only_unlisted_addresses_needs_no_uuid_and_makes_nothing(listed, bq):
    body = wrap(listed, f"Go to {OTHER}", uuid="").get_json()
    assert body["text"] == f"Go to {OTHER}" and body["links"] == 0 and not bq.tables[bq.tokens_table]


@pytest.mark.parametrize("url,word", [
    ("https://findfood.hungerfreeamerica.org", "hungerfree"), ("https://findfood.hungerfreeamerica.org/", "hungerfree"),
    ("http://FindFood.HungerFreeAmerica.org/zip?x=1", "hungerfree"), ("https://www.findfood.hungerfreeamerica.org", "hungerfree"),
    ("https://www.feedingamerica.org/need-help-find-food", "feedingamerica"),
    ("https://feedingamerica.org/need-help-find-food", "feedingamerica"),
    ("https://www.feedingamerica.org/", "feedingamerica"), ("https://www.feedingamerica.org", "feedingamerica"),
    ("https://www.feedingamericaie.org/find-a-pantry", None), ("https://hungerfreeamerica.org", None),
    ("https://feedingamerica.org.evil.example/x", None), ("https://evil.example/feedingamerica.org", None),
    ("https://evil.example/?u=https://www.feedingamerica.org", None), ("https://notfeedingamerica.org", None),
])
def test_which_addresses_fall_under_a_host_entry(url, word):
    entries, bad = linkwrap.parse_tracked(LIST)
    assert bad == 0 and linkwrap.tracked_word(url, entries) == word


def test_two_destinations_on_one_host_carry_different_words():
    entries, bad = linkwrap.parse_tracked("site=earlyalert.me veteranstories=earlyalert.me/share-veteran-stories; "
                                          "studentstories=https://www.earlyalert.me/share-student-stories")
    assert bad == 0
    assert linkwrap.tracked_word("https://earlyalert.me/share-veteran-stories", entries) == "veteranstories"
    assert linkwrap.tracked_word("https://www.earlyalert.me/share-student-stories?x", entries) == "studentstories"
    assert linkwrap.tracked_word("https://earlyalert.me/about", entries) == "site"
    assert linkwrap.tracked_word("https://other.example/share-veteran-stories", entries) is None


@pytest.mark.parametrize("raw,good,bad", [
    ("", 0, 0), (LIST, 2, 0), ("hungerfree=findfood.hungerfreeamerica.org, feedingamerica=feedingamerica.org", 2, 0),
    ("Hunger=findfood.hungerfreeamerica.org", 0, 1), ("hunger free=x.org", 1, 1), ("hungerfree", 0, 1),
    ("-x=a.org", 0, 1), ("x=notahost", 0, 1), ("a" * 33 + "=a.org", 0, 1), ("ok=a.org;bad=", 1, 1),
])
def test_the_setting_is_read_entry_by_entry(raw, good, bad):
    entries, n_bad = linkwrap.parse_tracked(raw)
    assert (len(entries), n_bad) == (good, bad)


def test_with_the_setting_empty_every_address_is_a_link_with_no_word(app_client, bq):
    body = wrap(app_client, VET).get_json()
    assert body["links"] == 2 and len(re.findall(re.escape(BASE) + r"/[0-9A-Za-z]{8}\b", body["text"])) == 2
    assert not re.search(re.escape(BASE) + r"/[a-z-]+/", body["text"])


def test_a_setting_with_no_usable_entry_tracks_nothing(app_client, bq, monkeypatch):
    monkeypatch.setenv("TRACKED_LINKS", "Hunger Free")
    body = wrap(app_client, VET).get_json()
    assert body["text"] == VET and body["links"] == 0 and not bq.tables[bq.tokens_table]


@pytest.mark.parametrize("raw,shown,bad", [("", "all", 0), (LIST, 2, 0), (LIST + ";Bad=x", 2, 1)])
def test_health_counts_the_tracked_destinations(app_client, monkeypatch, raw, shown, bad):
    monkeypatch.setenv("TRACKED_LINKS", raw)
    body = app_client.get("/health").get_json()
    assert body["tracked"] == shown and body["tracked_unusable"] == bad and "hungerfree" not in str(body)


def test_the_same_person_gets_the_same_tokens_as_before_the_words(app_client, bq, monkeypatch):
    before = re.findall(re.escape(BASE) + r"/([0-9A-Za-z]{8})\b", wrap(app_client, VET).get_json()["text"])
    monkeypatch.setenv("LINK_BASE_URL", GO)
    monkeypatch.setenv("TRACKED_LINKS", LIST)
    after = [t for _, t in LINK.findall(wrap(app_client, VET).get_json()["text"])]
    assert after == before and len(bq.tables[bq.tokens_table]) == 2


def test_no_phone_number_gets_a_call_link(listed):
    text = wrap(listed, VET).get_json()["text"]
    assert "Call 866-348-6479, Monday-Friday 8AM-8PM EST.  \n\n" in text and "Tap to call" not in text


def test_pieces_never_cut_inside_a_link_with_a_word(listed):
    src = "(1) " + "word " * 92 + f"({HF})\n\n(2) more ({FA})"
    body = wrap(listed, src).get_json()
    pieces = [body[f"text_{i}"] for i in range(1, body["segments"] + 1)]
    assert all(len(p) <= 500 for p in pieces)
    for w, t in LINK.findall(body["text"]):
        assert sum(f"{GO}/{w}/{t}" in p for p in pieces) == 1


def test_a_link_with_a_word_is_not_wrapped_again(listed):
    once = wrap(listed, VET).get_json()["text"]
    again = wrap(listed, once).get_json()
    assert again["text"] == once and again["links"] == 0


# ---------------------------------------------------------------- item 12: the word decides nothing
def test_a_link_with_its_word_answers_and_records_the_token(listed, bq):
    w, t = LINK.findall(wrap(listed, VET).get_json()["text"])[0]
    r = listed.get(f"/{w}/{t}")
    assert r.status_code == 302 and r.headers["Location"] == HF
    row = bq.tables[bq.clicks_table][-1]
    assert row["token"] == t and row["known"] is True and row["url"] == HF


@pytest.mark.parametrize("word", ["feedingamerica", "anything", "Mixed-Case-9", "x"])
def test_any_word_with_the_right_token_answers_the_same(listed, bq, word):
    _, t = LINK.findall(wrap(listed, VET).get_json()["text"])[0]
    r = listed.get(f"/{word}/{t}")
    assert r.headers["Location"] == HF and bq.tables[bq.clicks_table][-1]["url"] == HF


def test_the_plain_and_old_shapes_still_answer(listed):
    _, t = LINK.findall(wrap(listed, VET).get_json()["text"])[0]
    assert listed.get(f"/{t}").headers["Location"] == HF and listed.get(f"/c/{t}").headers["Location"] == HF


def test_head_with_a_word_writes_no_row(listed, bq):
    w, t = LINK.findall(wrap(listed, VET).get_json()["text"])[0]
    r = listed.head(f"/{w}/{t}")
    assert r.status_code == 302 and r.headers["Location"] == HF and not bq.tables[bq.clicks_table]


@pytest.mark.parametrize("path", ["/hungerfree/ZZZZ9999", "/hungerfree/abc", "/hungerfree/" + "x" * 80])
def test_a_word_with_no_valid_token_answers_as_an_unknown_code(listed, bq, path):
    r = listed.get(path)
    assert r.status_code == 302 and r.headers["Location"] == "https://earlyalert.me"
    assert bq.tables[bq.clicks_table][-1]["known"] is False and len(bq.tables[bq.clicks_table][-1]["token"]) <= 64


def test_unknown_codes_behind_a_word_share_the_limit(listed, bq):
    import store

    for i in range(50):
        listed.head(f"/hungerfree/Zz{i:06d}")
    assert len(bq.queries) == store.UNKNOWN_LOOKUP_LIMIT
