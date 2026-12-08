"""Finding web addresses in resource text: every shape the resource sheet's Food row uses, and the ones around it."""
import pytest

import linkwrap


def urls(text):
    return [u for _, _, u in linkwrap.find_urls(text)]


def marked(text):
    out, n = linkwrap.wrap_text(text, lambda u: f"<<{u}>>")
    return out, n


@pytest.mark.parametrize("text, expected", [
    # shapes found in the Food row
    ("directory. (https://findfood.hungerfreeamerica.org) \n\n(3)", ["https://findfood.hungerfreeamerica.org"]),
    ("nearest you. (https://www.feedingamerica.org/need-help-find-food) ", ["https://www.feedingamerica.org/need-help-find-food"]),
    ("temporary help. (https://www.feedingamerica.org/need-help-find-food)", ["https://www.feedingamerica.org/need-help-find-food"]),
    ("Locator: https://foodbankheartland.org/food-resources/find-food/\n\n(2) Call", ["https://foodbankheartland.org/food-resources/find-food/"]),
    ("Locator: https://www.unitedfoodbank.org/get-help/find-food/#googtrans(en|en)\n\n(2)",
     ["https://www.unitedfoodbank.org/get-help/find-food/#googtrans(en|en)"]),
    ("Resources - https://drive.google.com/file/d/1Ab/view?usp=sharing)",
     ["https://drive.google.com/file/d/1Ab/view?usp=sharing"]),
    ("resources - (https://feedingswva.org/); \nCall: 540-299-0004", ["https://feedingswva.org/"]),
    ("Pantry https://www.gcfp.org/ (County Residents only)", ["https://www.gcfp.org/"]),
    ("(View details: https://foodaccess.vt.edu/index.html)\n\n(2)", ["https://foodaccess.vt.edu/index.html"]),
    ("Hours of Operation: https://www.uab.edu/benfund/programs/blazer-kitchen", ["https://www.uab.edu/benfund/programs/blazer-kitchen"]),
    ("Appointment: https://app.pantrysoft.com/login/ccony\n\nLocation", ["https://app.pantrysoft.com/login/ccony"]),
    # shapes not in the row today
    ("See https://example.org/a.", ["https://example.org/a"]),
    ("See https://example.org/a, then call.", ["https://example.org/a"]),
    ("Go to https://example.org/a! Now?", ["https://example.org/a"]),
    ("Is it https://example.org/a?", ["https://example.org/a"]),
    ("Site: https://example.org/a: open daily", ["https://example.org/a"]),
    ("“https://example.org/a” and 'https://example.org/b'", ["https://example.org/a", "https://example.org/b"]),
    ("it’s at https://example.org/a’", ["https://example.org/a"]),
    ("[https://example.org/a]", ["https://example.org/a"]),
    ("[https://example.org/wiki/A_(b)]", ["https://example.org/wiki/A_(b)"]),
    ("HTTPS://EXAMPLE.ORG/A and Http://example.org/b", ["HTTPS://EXAMPLE.ORG/A", "Http://example.org/b"]),
    ('<a href="https://example.org/a">', ["https://example.org/a"]),
    ("https://example.org/a?x=1&y=2#top", ["https://example.org/a?x=1&y=2#top"]),
    ("two: https://a.example.org https://b.example.org", ["https://a.example.org", "https://b.example.org"]),
])
def test_found_addresses(text, expected):
    assert urls(text) == expected


@pytest.mark.parametrize("text", [
    "Call 866-348-6479, Monday-Friday 8AM-8PM EST.",
    "contact Public Safety at (414) 955-8295.",
    "Call: 211 or 800-230-6977\nText: “CONNECT” to 247211",
    "contact the office (someone@example.edu, other@example.edu)",
    "Visit www.example.org or example.org/food",
    "Just a scheme: https:// and http://",
    "Hours: Monday to Thursday: 11 am – 3 pm (Note: Closed on Holidays)",
    "Contact your guidance counselor",
])
def test_left_alone(text):
    out, n = marked(text)
    assert n == 0 and out == text


def test_every_other_byte_unchanged():
    text = ("I’ve located some resources.\n\n(1)  Two  spaces. Call 866-348-6479.\n\n"
            "(2) Directory (https://findfood.hungerfreeamerica.org) \n\n"
            "(3) Locator: https://www.unitedfoodbank.org/get-help/find-food/#googtrans(en|en)\n ")
    out, n = marked(text)
    assert n == 2
    assert out == text.replace("https://findfood.hungerfreeamerica.org", "<<https://findfood.hungerfreeamerica.org>>") \
        .replace("https://www.unitedfoodbank.org/get-help/find-food/#googtrans(en|en)",
                 "<<https://www.unitedfoodbank.org/get-help/find-food/#googtrans(en|en)>>")


def test_tracked_links_are_not_wrapped_again():
    base = "https://link-tracker.example.run.app"
    text = f"Tap {base}/c/AbCd1234 or https://example.org/a"
    out, n = linkwrap.wrap_text(text, lambda u: "X", skip_prefix=base)
    assert n == 1 and out == f"Tap {base}/c/AbCd1234 or X"


@pytest.mark.parametrize("text", ["", "N/A", "n/a", "  N/A  ", "   ", "\n"])
def test_empty_texts(text):
    assert linkwrap.is_empty_text(text)


def test_token_shape_and_stability():
    key = b"k" * 32
    t1 = linkwrap.make_token(key, "u1", "https://example.org/a")
    assert linkwrap.is_token(t1) and len(t1) == 8
    assert t1 == linkwrap.make_token(key, "u1", "https://example.org/a")
    assert t1 != linkwrap.make_token(key, "u2", "https://example.org/a")
    assert t1 != linkwrap.make_token(key, "u1", "https://example.org/b")
    assert t1 != linkwrap.make_token(key, "u1", "https://example.org/a", attempt=1)
    assert t1 != linkwrap.make_token(b"other" * 8, "u1", "https://example.org/a")


@pytest.mark.parametrize("value", ["", "abc", "AbCd123", "AbCd12345", "AbCd-234", "AbCd 234", "../etc/p"])
def test_not_tokens(value):
    assert not linkwrap.is_token(value)


# ---------------------------------------------------------------- pieces: the sheet-service rule
def test_segment_short_text_is_one_piece_trimmed():
    assert linkwrap.segment("  hello \n") == ["hello"]
    assert linkwrap.segment("") == [] and linkwrap.segment(" \n\n ") == []


def test_segment_packs_sections_and_splits_before_item_markers():
    a = "Intro line."
    items = [f"({i}) " + "x" * 150 for i in range(1, 5)]
    text = a + "\n\n" + " ".join(items)  # items on one line: split before each "(N) "
    pieces = linkwrap.segment(text)
    # 11 + 3 x (2 + 154) = 479 fits; the fourth item would pass 500
    assert pieces == [a + "\n\n" + "\n\n".join(items[:3]), items[3]]


def test_segment_hard_splits_a_long_section_at_500():
    pieces = linkwrap.segment("y" * 1200)
    assert [len(p) for p in pieces] == [500, 500, 200]


def test_segment_moves_a_cut_out_of_a_kept_link():
    import re
    keep = re.compile(r"https://t\.example/c/[0-9A-Za-z]+")
    text = "z" * 490 + " https://t.example/c/Ab3dE6gH tail"
    pieces = linkwrap.segment(text, keep_whole=keep)
    assert pieces == ["z" * 490, "https://t.example/c/Ab3dE6gH tail"]
