"""The puller for the Cloudflare WhatsApp Worker: spool first, confirm after, never lose, never stall the worker."""
import json

import httpx
import pytest

from app.config import get_settings
from app.services import whatsapp_edge as E
from app.services import whatsapp_spool as sp


class Edge:
    """A stand-in for the Worker's /pull and /ack."""

    def __init__(self, bodies, ack_status=200, pull_status=200):
        self.rows = [{"id": i + 1, "body": b} for i, b in enumerate(bodies)]
        self.acked: list[int] = []
        self.ack_status, self.pull_status = ack_status, pull_status
        self.auth: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.auth.add(request.headers.get("authorization", ""))
        if request.url.path == "/pull":
            if self.pull_status != 200:
                return httpx.Response(self.pull_status)
            limit = int(request.url.params["limit"])
            return httpx.Response(200, json={"items": [r for r in self.rows if r["id"] not in self.acked][:limit]})
        if request.url.path == "/ack":
            if self.ack_status != 200:
                return httpx.Response(self.ack_status)
            self.acked += json.loads(request.content)["ids"]
            return httpx.Response(200, json={"deleted": len(self.acked)})
        return httpx.Response(404)


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "whatsapp_spool_dir", str(tmp_path))
    monkeypatch.setattr(s, "whatsapp_edge_url", "https://wa.example")
    monkeypatch.setattr(s, "whatsapp_edge_key", "k")
    monkeypatch.setattr(E, "_failing", False)

    def use(edge: Edge):
        monkeypatch.setattr(E, "_client", lambda: httpx.Client(
            base_url="https://wa.example", transport=httpx.MockTransport(edge.handler), headers={"Authorization": "Bearer k"}))
        return edge
    return use, tmp_path


def test_off_without_url(setup, monkeypatch):
    monkeypatch.setattr(get_settings(), "whatsapp_edge_url", "")
    assert E.pull() == 0


def test_plain_http_url_is_refused_and_no_key_is_sent(setup, monkeypatch):
    use, tmp = setup
    edge = use(Edge(['{"a": 1}']))
    monkeypatch.setattr(get_settings(), "whatsapp_edge_url", "http://wa.example")
    assert E.pull() == 0 and edge.auth == set()


def test_deliveries_are_spooled_in_order_then_confirmed(setup):
    use, tmp = setup
    edge = use(Edge([json.dumps({"n": n}) for n in range(1, 4)]))
    assert E.pull() == 3
    assert sorted(edge.acked) == [1, 2, 3] and edge.auth == {"Bearer k"}
    assert [json.loads(f.read_text())["n"] for f in sorted(tmp.glob("*.json"))] == [1, 2, 3]
    assert E.pull() == 0


def test_more_than_one_page_is_all_collected(setup):
    use, tmp = setup
    use(Edge([json.dumps({"n": n}) for n in range(120)]))
    assert E.pull() == 120 and len(list(tmp.glob("*.json"))) == 120


def test_a_run_takes_at_most_max_rounds_pages(setup):
    use, tmp = setup
    use(Edge([json.dumps({"n": n}) for n in range(E.PAGE * E.MAX_ROUNDS + 7)]))
    assert E.pull() == E.PAGE * E.MAX_ROUNDS
    assert E.pull() == 7


def test_a_run_stops_at_its_time_budget(setup, monkeypatch):
    use, tmp = setup
    edge = use(Edge([json.dumps({"n": n}) for n in range(200)]))
    monkeypatch.setattr(E, "BUDGET_SECONDS", -1.0)  # already spent: no round starts
    assert E.pull() == 0 and edge.acked == []


def test_nothing_is_confirmed_when_it_could_not_be_spooled(setup, monkeypatch):
    use, tmp = setup
    edge = use(Edge(['{"a": 1}', '{"a": 2}', '{"a": 3}']))
    calls = {"n": 0}

    def flaky(raw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return sp.spool(raw)
    monkeypatch.setattr(E, "spool", flaky)
    assert E.pull() == 1 and edge.acked == [1]  # only the one that is safely on disk
    monkeypatch.setattr(E, "spool", sp.spool)
    assert E.pull() == 2 and sorted(edge.acked) == [1, 2, 3]


def test_a_failed_confirmation_means_it_is_fetched_again(setup):
    use, tmp = setup
    edge = use(Edge([json.dumps({"n": 1})], ack_status=500))
    assert E.pull() == 1 and edge.acked == []  # spooled, but not confirmed
    edge.ack_status = 200
    assert E.pull() == 1 and edge.acked == [1]
    assert len(list(tmp.glob("*.json"))) == 2  # spooled twice; app.api.webhooks._store ignores the repeat by message id


def test_network_and_server_errors_do_not_raise(setup, monkeypatch):
    use, tmp = setup
    use(Edge(['{"a": 1}'], pull_status=503))
    assert E.pull() == 0

    def down(request):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(E, "_client", lambda: httpx.Client(base_url="https://wa.example", transport=httpx.MockTransport(down)))
    assert E.pull() == 0 and list(tmp.glob("*.json")) == []


def test_a_lasting_failure_is_warned_again_after_an_hour(setup, monkeypatch, caplog):
    use, tmp = setup
    use(Edge([], pull_status=401))
    clock = {"t": 1000.0}
    monkeypatch.setattr(E.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(E, "_last_warn", 0.0)
    with caplog.at_level("WARNING", logger="whatsapp_edge"):
        E.pull(); E.pull()
        clock["t"] += E.WARN_EVERY
        E.pull()
    warns = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warns) == 2 and "PULL_KEY" in warns[0].getMessage()


def test_a_collected_delivery_is_stored_by_the_existing_drain(setup, monkeypatch):
    use, tmp = setup
    use(Edge([json.dumps({"entry": []})]))
    stored = []
    import app.api.webhooks as W
    monkeypatch.setattr(W, "_store", lambda payload: stored.append(payload))
    assert E.pull() == 1 and sp.drain() == 1
    assert stored == [{"entry": []}] and list(tmp.glob("*.json")) == []
