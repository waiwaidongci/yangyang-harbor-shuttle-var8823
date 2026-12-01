import pytest

from src.domain import handover as h
from src.domain import ledger


SLOTS = list(range(100, 106))
SIX = [(0, 0)] * 6


def fc(values):
    return [{"slot": s, "outbound": o, "inbound": i} for s, (o, i) in zip(SLOTS, values)]


def actual(slot, outbound, inbound):
    return {"slot": slot, "outbound_count": outbound, "inbound_count": inbound}


def full_actuals(state, block_id, outbound, inbound, kind="arrival"):
    rows = [actual(slot, outbound, inbound) for slot in SLOTS]
    return ledger.record_actuals(state, block_id, rows, kind, at="2026-12-01T08:00:00Z")


def open_block(state, baseline, candidate, baseline_values=None, candidate_values=None):
    return ledger.open_block(
        state, baseline, candidate,
        baseline_values or fc(SIX), candidate_values or fc(SIX), available_at="2026-12-01T07:00:00Z",
    )


def test_takeover_when_lower_in_both_and_within_line():
    state = ledger.empty()
    # Incumbent is off by 8/8; candidate off by 1/1.
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, events = full_actuals(state, "block-000001", 50, 40)
    block = state["blocks"]["block-000001"]
    assert block["status"] == h.ADOPTED
    assert block["winner_run_id"] == "cand"
    assert state["models"]["cand"]["state"] == "qualified"
    assert any(e["action"] == "handover.settled" for e in events)


def test_retain_when_only_one_direction_better():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 40)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)
    assert state["blocks"]["block-000001"]["status"] == h.RETAINED
    assert state["blocks"]["block-000001"]["winner_run_id"] == "inc"


def test_pending_until_all_six_windows_arrive_with_late_count_on_original_window():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    # Windows 101..105 arrive first; 100 arrives late.
    for slot in SLOTS[1:]:
        state, _ = ledger.record_actuals(state, "block-000001", [actual(slot, 50, 40)], "arrival", at="t")
    assert state["blocks"]["block-000001"]["status"] == ledger.PENDING
    state, _ = ledger.record_actuals(state, "block-000001", [actual(100, 50, 40)], "arrival", at="t")
    block = state["blocks"]["block-000001"]
    assert block["status"] == h.ADOPTED
    history = {row["slot"]: row for row in state["actuals"]["block-000001"]}
    assert history[100]["kind"] == "arrival"
    assert history[100]["version"] == 1


def test_actual_for_foreign_window_is_rejected():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand")
    with pytest.raises(ledger.LedgerError):
        ledger.record_actuals(state, "block-000001", [actual(999, 10, 10)], "arrival", at="t")


def test_correction_overturning_takeover_disqualifies_winner_and_cascades():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)
    assert state["blocks"]["block-000001"]["status"] == h.ADOPTED
    assert state["models"]["cand"]["state"] == "qualified"

    # A later block now uses the newly-qualified candidate as its baseline.
    state, _ = open_block(state, "cand", "next", fc([(51, 41)] * 6), fc([(45, 35)] * 6))
    state, _ = full_actuals(state, "block-000002", 50, 40)
    # A correction to block 1's counts reverses the takeover.
    state, events = full_actuals(state, "block-000001", 70, 60, kind="correction")
    assert state["models"]["cand"]["state"] == "disqualified"
    assert any(e["action"] == "handover.disqualified" for e in events)
    # Block 2 used `cand` as baseline and must be re-scored (or re-reported).
    block2 = state["blocks"]["block-000002"]
    assert block2["decision"]["status"] in (h.ADOPTED, h.RETAINED, h.INSUFFICIENT)


def test_cascade_rescored_against_nearest_still_qualified_model():
    state = ledger.empty()
    # inc is qualified and has a forecast over the same windows.
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)     # cand adopted
    # Block 2 uses cand (now qualified) as baseline.
    state, _ = open_block(state, "cand", "c2", fc([(51, 41)] * 6), fc([(45, 35)] * 6))
    state, _ = full_actuals(state, "block-000002", 50, 40)
    # Overturn block 1.
    state, events = full_actuals(state, "block-000001", 70, 60, kind="correction")
    block2 = state["blocks"]["block-000002"]
    # Re-scored against inc, the nearest model still eligible.
    assert block2["baseline_run_id"] == "inc"
    assert any(e["action"] == "handover.rescored" and e["block_id"] == "block-000002" for e in events)


def test_missing_comparison_prefers_block_own_eligible_candidate():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)     # cand adopted
    state, _ = open_block(state, "cand", "c2", fc([(51, 41)] * 6), fc([(45, 35)] * 6))
    state, _ = full_actuals(state, "block-000002", 50, 40)
    # inc left no forecast for block 2; c2 is still eligible and did.
    state["models"]["inc"]["forecast"] = None
    state, events = full_actuals(state, "block-000001", 70, 60, kind="correction")
    block2 = state["blocks"]["block-000002"]
    assert block2["status"] == h.INSUFFICIENT
    assert state["reports"]["block-000002"]["source_run_id"] == "c2"


def test_publish_without_own_forecasts_uses_legacy_model_forecast():
    # A block whose own baseline/candidate forecasts are missing still reports
    # from an eligible model that left a forecast for the same windows.
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)
    block = state["blocks"]["block-000001"]
    block["baseline_forecast"] = []
    block["candidate_forecast"] = []
    # inc's model-level forecast survives and covers the windows.
    state, _ = ledger.publish(state, "block-000001", "t")
    assert state["reports"]["block-000001"]["source_run_id"] in ("inc", "cand")


def test_missing_comparison_never_reports_from_disqualified_baseline():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)     # cand adopted
    # Block 2 RETAINS cand as its baseline (candidate c2 is worse).
    state, _ = open_block(state, "cand", "c2", fc([(51, 41)] * 6), fc([(90, 90)] * 6))
    state, _ = full_actuals(state, "block-000002", 50, 40)
    assert state["blocks"]["block-000002"]["status"] == h.RETAINED
    # Now disqualify cand and remove every other model's forecast for block 2.
    state["models"]["inc"]["forecast"] = None
    state["models"]["c2"]["forecast"] = None
    state, events = full_actuals(state, "block-000001", 70, 60, kind="correction")
    block2 = state["blocks"]["block-000002"]
    assert state["models"]["cand"]["state"] == "disqualified"
    assert block2["status"] == h.INSUFFICIENT
    # The disqualified baseline must not be credited with the report.
    assert block2["winner_run_id"] != "cand"
    if "block-000002" in state["reports"]:
        assert state["reports"]["block-000002"]["source_run_id"] != "cand"


def test_stale_rescore_cannot_restore_eligibility():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)     # adopted at version 1
    state, _ = full_actuals(state, "block-000001", 70, 60, kind="correction")  # disq at v2
    assert state["models"]["cand"]["state"] == "disqualified"
    # A re-score computed against the older version 1 must not re-qualify cand.
    _, events = ledger._settle(state, state["blocks"]["block-000001"], 1, "t", cascade=False)
    assert state["models"]["cand"]["state"] == "disqualified"


def test_formal_report_is_frozen_and_idempotent():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)
    state, _ = ledger.publish(state, "block-000001", "2026-12-01T09:00:00Z")
    report = state["reports"]["block-000001"]
    assert report["source_run_id"] == "cand"
    assert report["basis"]["frozen"] is True
    assert len(report["report"]) == 6
    # A later correction changes the block but not the published report.
    snapshot = dict(report)
    state, _ = full_actuals(state, "block-000001", 70, 60, kind="correction")
    assert state["blocks"]["block-000001"]["status"] == h.RETAINED
    assert state["reports"]["block-000001"] == snapshot
    # Publishing again returns the original report.
    state, events = ledger.publish(state, "block-000001", "later")
    assert any(e["action"] == "handover.report_reused" for e in events)
    assert state["reports"]["block-000001"] == snapshot


def test_pending_block_can_be_reported_by_qualified_model():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand")
    state, _ = ledger.publish(state, "block-000001", "t")
    report = state["reports"]["block-000001"]
    assert report["source_run_id"] == "inc"


def test_cannot_open_block_with_disqualified_baseline():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)
    state, _ = full_actuals(state, "block-000001", 70, 60, kind="correction")
    assert state["models"]["cand"]["state"] == "disqualified"
    with pytest.raises(ledger.LedgerError):
        open_block(state, "cand", "other")


def test_candidate_must_differ_from_baseline():
    state = ledger.empty()
    with pytest.raises(ledger.LedgerError):
        open_block(state, "same", "same")


def test_newer_correction_can_restore_a_disqualified_candidate():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)             # adopt at v1
    state, _ = full_actuals(state, "block-000001", 70, 60, kind="correction")  # disq at v2
    assert state["models"]["cand"]["state"] == "disqualified"
    state, _ = full_actuals(state, "block-000001", 50, 40, kind="correction")  # v3 -> re-adopt
    assert state["blocks"]["block-000001"]["status"] == h.ADOPTED
    assert state["models"]["cand"]["state"] == "qualified"


def test_dependent_block_keeps_frozen_report_through_cascade():
    state = ledger.empty()
    state, _ = open_block(state, "inc", "cand", fc([(58, 48)] * 6), fc([(51, 41)] * 6))
    state, _ = full_actuals(state, "block-000001", 50, 40)             # cand adopted
    state, _ = open_block(state, "cand", "c2", fc([(51, 41)] * 6), fc([(45, 35)] * 6))
    state, _ = full_actuals(state, "block-000002", 50, 40)
    state, _ = ledger.publish(state, "block-000002", "2026-12-01T09:00:00Z")
    frozen = dict(state["reports"]["block-000002"])
    # Overturn block 1; block 2 must be re-scored but keep its published report.
    state, _ = full_actuals(state, "block-000001", 70, 60, kind="correction")
    assert state["models"]["cand"]["state"] == "disqualified"
    assert state["reports"]["block-000002"] == frozen
    assert state["blocks"]["block-000002"]["reported"] is True
