import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fake_bq import FakeBigQuery  # noqa: E402

BASE = "https://link-tracker.example.run.app"
SECRET = "test-secret"


class Clock:
    """The store's clock, held still unless a test moves it."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def bq():
    return FakeBigQuery()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def app_client(monkeypatch, bq, clock):
    import main
    from store import Store

    monkeypatch.setenv("LINK_SECRET", SECRET)
    monkeypatch.setenv("SERVICE_URL", BASE)
    monkeypatch.setenv("TOKENS_TABLE", bq.tokens_table)
    monkeypatch.setenv("CLICKS_TABLE", bq.clicks_table)
    for name in ("LINK_BASE_URL", "CALL_LINK_BASE_URL", "CALL_LINK_NUMBERS"):
        monkeypatch.delenv(name, raising=False)
    store = Store(bq, bq.tokens_table, bq.clicks_table, main.token_key(SECRET), clock=clock)
    monkeypatch.setattr(main, "_store", store)
    monkeypatch.setattr(main, "_sheets", None)  # each test builds its own Sheets client
    main.app.config["TESTING"] = True
    with main.app.test_client() as client:
        client.store = store
        yield client


def wrap(client, text, uuid="contact-1", org="nova", source="food-week", secret=SECRET, encode=True):
    from urllib.parse import quote

    def enc(v):
        return quote(v, safe="") if encode else v

    return client.post("/wrap", json={"uuid": enc(uuid), "text": enc(text), "org": enc(org),
                                      "source": enc(source)},
                       headers={"X-Link-Secret": secret})
