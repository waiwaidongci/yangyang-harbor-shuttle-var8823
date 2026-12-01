from datetime import datetime, timezone

from src.domain import handover as h
from src.models import handover as store


class Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class Conn:
    """Minimal dispatcher keyed on the SQL prefix used by the loader."""

    def __init__(self):
        self.tables = {
            "handover_state": [{"singleton": True, "global_version": 7}],
            "handover_models": [{
                "run_id": "11111111-1111-1111-1111-111111111111",
                "state": "qualified",
                "available_at": datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc),
                "qualified_at": datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc),
                "forecast": [{"slot": 100 + i, "outbound": 1, "inbound": 2} for i in range(6)],
                "disqualification_version": None,
                "disqualification_reason": None,
            }],
            "handover_blocks": [{
                "id": "22222222-2222-2222-2222-222222222222",
                "sequence": 1,
                "baseline_run_id": "11111111-1111-1111-1111-111111111111",
                "candidate_run_id": "33333333-3333-3333-3333-333333333333",
                "slots": list(range(100, 106)),
                "baseline_forecast": [{"slot": 100 + i, "outbound": 1, "inbound": 2} for i in range(6)],
                "candidate_forecast": [{"slot": 100 + i, "outbound": 1, "inbound": 2} for i in range(6)],
                "status": "adopted",
                "winner_run_id": "33333333-3333-3333-3333-333333333333",
                "decision": {"status": "adopted"},
                "actuals_version": 2,
                "reported": True,
                "available_at": datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc),
            }],
            "handover_actuals": [
                {"block_id": "22222222-2222-2222-2222-222222222222", "slot": 100,
                 "outbound": 50, "inbound": 40, "version": 1, "kind": "arrival"},
                {"block_id": "22222222-2222-2222-2222-222222222222", "slot": 100,
                 "outbound": 55, "inbound": 45, "version": 2, "kind": "correction"},
            ],
            "handover_reports": [{
                "block_id": "22222222-2222-2222-2222-222222222222",
                "source_run_id": "33333333-3333-3333-3333-333333333333",
                "report": [{"slot": 100 + i} for i in range(6)],
                "basis": {"frozen": True},
            }],
        }

    def execute(self, statement, params=None):
        text = " ".join(statement.split())
        for name in ("handover_state", "handover_models", "handover_blocks", "handover_actuals", "handover_reports"):
            if f"FROM {name}" in text:
                return Result(self.tables[name])
        return Result([])


def test_loader_builds_state_with_iso_timestamps_and_collapsed_actuals():
    state = store.load(Conn())
    assert state["global_version"] == 7
    assert state["next_sequence"] == 2
    model = state["models"]["11111111-1111-1111-1111-111111111111"]
    assert model["available_at"].startswith("2026-12-01T07:00:00")
    assert model["state"] == "qualified"

    block = state["blocks"]["22222222-2222-2222-2222-222222222222"]
    assert block["winner_run_id"] == "33333333-3333-3333-3333-333333333333"
    assert block["reported"] is True

    latest = h.latest_actuals(state["actuals"]["22222222-2222-2222-2222-222222222222"])
    assert latest[100] == {"outbound": 55.0, "inbound": 45.0}

    report = state["reports"]["22222222-2222-2222-2222-222222222222"]
    assert report["source_run_id"] == "33333333-3333-3333-3333-333333333333"
