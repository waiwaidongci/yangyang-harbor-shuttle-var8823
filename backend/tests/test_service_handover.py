"""Service-layer tests driven through an in-memory fake pool.

The pure rules are covered in ``test_handover`` / ``test_ledger``; here we check
that the service loads state, applies the ledger, persists, and returns a view —
without needing PostgreSQL.
"""
import contextlib

import pytest

from src.domain import handover as h
from src.domain import ledger as rules
from src.services import handover as service


SLOTS = list(range(200, 206))


def forecast(values):
    return [
        {"forecast_slot": s, "outbound_passengers": o, "inbound_passengers": i}
        for s, (o, i) in zip(SLOTS, values)
    ]


def run_doc(values):
    return {"state": "succeeded", "report": {"artifact": {"records": forecast(values)}}}


class FakeConn:
    def execute(self, *args, **kwargs):
        return self

    def fetchall(self):
        return []

    def fetchone(self):
        return None


class FakePool:
    def __init__(self):
        self.state = rules.empty()

    @contextlib.contextmanager
    def connection(self):
        yield FakeConn()


@pytest.fixture
def wired(monkeypatch):
    pool = FakePool()
    runs = {"inc": run_doc([(58, 48)] * 6), "cand": run_doc([(51, 41)] * 6)}

    def fake_load(conn):
        return pool.state

    def fake_save(conn, state):
        pool.state = state

    def fake_retrieve(conn, run_id):
        return runs.get(str(run_id))

    monkeypatch.setattr(service.store, "load", fake_load)
    monkeypatch.setattr(service, "_save", fake_save)
    monkeypatch.setattr(service, "_record_events", lambda conn, actor, events: None)
    monkeypatch.setattr(service.runs, "retrieve", fake_retrieve)
    monkeypatch.setattr(service, "pool", pool)
    return pool, runs


def test_open_record_publish_flow(wired):
    pool, _ = wired
    block = service.open_block("actor", "inc", "cand", None)
    assert block["status"] == h.PENDING
    block_id = block["id"]

    class Row:
        def __init__(self, slot):
            self.slot = slot

        def model_dump(self):
            return {"slot": self.slot, "outbound_count": 50, "inbound_count": 40}

    # Windows arrive out of order; the late one still lands on its own window.
    result = service.record_actuals(
        "actor", block_id, "arrival", [Row(s) for s in reversed(SLOTS)], None,
    )
    assert result["status"] == h.ADOPTED
    assert result["winner_run_id"] == "cand"
    assert set(result["actual_windows"]) == {str(s) for s in SLOTS}

    published = service.publish("actor", block_id, None)
    assert published["reported"] and published["report_source_run_id"] == "cand"
    assert len(published["report"]) == 6 and published["report_basis"]["frozen"]


def test_open_block_rejects_missing_run(wired):
    _, runs = wired
    runs.pop("cand")
    from src.errors import Problem
    with pytest.raises(Problem) as error:
        service.open_block("actor", "inc", "cand", None)
    assert error.value.status == 404


def test_record_actuals_rejects_foreign_window(wired):
    pool, _ = wired
    block = service.open_block("actor", "inc", "cand", None)

    class Row:
        slot = 9999

        def model_dump(self):
            return {"slot": self.slot, "outbound_count": 1, "inbound_count": 1}

    from src.errors import Problem
    with pytest.raises(Problem) as error:
        service.record_actuals("actor", block["id"], "arrival", [Row()], None)
    assert error.value.status == 422


def test_detail_missing_block(wired):
    from src.errors import Problem
    with pytest.raises(Problem) as error:
        service.detail("00000000-0000-0000-0000-000000000000")
    assert error.value.status == 404
