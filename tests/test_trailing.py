"""A tapped link with a closing parenthesis, full stop or comma on the end (ITDO-584, found 2026-12-09).

The resources text puts each link in parentheses, "(https://go.../hungerfree/CODE)", and some phones take
the ")" into the link. The code is read as the leading run of the token alphabet; what follows is ignored.
"""
import pytest

import linkwrap
from conftest import wrap
from test_tracked import FA, HF, LINK, VET, listed  # noqa: F401  (the fixture)

FALLBACK = "https://earlyalert.me"
TAILS = [")", ".", ",", ").", "%29", ")%20"]


def codes(client):
    return LINK.findall(wrap(client, VET).get_json()["text"])


@pytest.mark.parametrize("tail", TAILS)
@pytest.mark.parametrize("shape", ["word", "plain", "old"])
def test_a_known_code_with_punctuation_after_it_goes_to_its_address_and_is_known(listed, bq, tail, shape):
    (w1, t1), (w2, t2) = codes(listed)
    path = {"word": f"/{w2}/{t2}{tail}", "plain": f"/{t2}{tail}", "old": f"/c/{t2}{tail}"}[shape]
    if shape == "plain" and tail == ")%20":
        pytest.skip("the plain link takes punctuation only; a space after it is not a link a phone sends")
    before = len(bq.tables[bq.clicks_table])
    r = listed.get(path)
    assert r.status_code == 302 and r.headers["Location"] == FA
    rows = bq.tables[bq.clicks_table][before:]
    assert len(rows) == 1
    assert rows[0]["known"] is True and rows[0]["token"] == t2 and rows[0]["url"] == FA


def test_head_with_a_parenthesis_writes_no_row(listed, bq):
    (w, t), _ = codes(listed)
    r = listed.head(f"/{w}/{t})")
    assert r.status_code == 302 and r.headers["Location"] == HF and not bq.tables[bq.clicks_table]


@pytest.mark.parametrize("path", ["/hungerfree/bYHXGrME)", "/bYHXGrME)", "/c/bYHXGrME).", "/hungerfree/ZZZZ9999,"])
def test_an_unknown_code_with_punctuation_still_goes_home_and_is_unknown(listed, bq, path):
    r = listed.get(path)
    assert r.status_code == 302 and r.headers["Location"] == FALLBACK
    row = bq.tables[bq.clicks_table][-1]
    assert row["known"] is False and row["url"] is None and row["token"] == path.rsplit("/", 1)[1]


def test_a_longer_run_is_not_read_as_the_code_inside_it(listed, bq):
    (w, t), _ = codes(listed)
    for path in (f"/{w}/{t}x", f"/{w}/{t}x)", f"/{w}/x{t}", f"/c/{t}9"):
        r = listed.get(path)
        assert r.headers["Location"] == FALLBACK and bq.tables[bq.clicks_table][-1]["known"] is False, path


@pytest.mark.parametrize("tail", [")https://evil.example", ")//evil.example", "%29%2F%2Fevil.example",
                                  ")@evil.example", ").evil.example/x"])
def test_nothing_after_the_code_can_change_where_it_goes(listed, bq, tail):
    (w, t), _ = codes(listed)
    for path in (f"/{w}/{t}{tail}", f"/c/{t}{tail}", f"/{t}{tail}"):
        r = listed.get(path)
        assert r.headers.get("Location") in (HF, None), path
        assert r.status_code in (302, 404), path
        assert "evil" not in r.headers.get("Location", ""), path


@pytest.mark.parametrize("path", ["/backup12.zip", "/admin123.php", "/wp-login.php", "/.env", "/health)", "/wrap)"])
def test_root_probes_are_still_not_found_and_write_no_row(listed, bq, path):
    assert listed.get(path).status_code in (404, 405) and not bq.tables[bq.clicks_table]


def test_health_wrap_and_sync_keep_their_own_answers(listed):
    assert listed.get("/health").status_code == 200
    assert listed.get("/wrap").status_code == 405
    assert listed.get("/sync").status_code == 405


@pytest.mark.parametrize("value,code", [
    ("bYHXGrME)", "bYHXGrME"), ("UVgMntJ4).", "UVgMntJ4"), ("07MCXjX2,", "07MCXjX2"), ("MtsDRqOM", "MtsDRqOM"),
    ("MtsDRqOMx", None), ("MtsDRqO)", None), (")MtsDRqOM", None), ("", None), (None, None),
    ("ab-cdefgh", None), ("abcdéfgh", None)])
def test_leading_token(value, code):
    assert linkwrap.leading_token(value) == code
