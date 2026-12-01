import pytest

from src.domain import handover as h


def forecast(slots, values):
    """Build a captured forecast from ``[(outbound, inbound), ...]``."""
    return [
        {"slot": slot, "outbound": out, "inbound": inn}
        for slot, (out, inn) in zip(slots, values)
    ]


SLOTS = list(range(100, 106))
ACTUALS = {slot: {"outbound": 50.0, "inbound": 40.0} for slot in SLOTS}


def test_capture_sorts_and_maps_artifact_records():
    records = [
        {"forecast_slot": 101, "outbound_passengers": 5, "inbound_passengers": 6},
        {"forecast_slot": 100, "outbound_passengers": 1, "inbound_passengers": 2},
    ]
    assert h.capture(records) == [
        {"slot": 100, "outbound": 1.0, "inbound": 2.0},
        {"slot": 101, "outbound": 5.0, "inbound": 6.0},
    ]


def test_capture_rejects_missing_fields():
    with pytest.raises(h.HandoverError):
        h.capture([{"forecast_slot": 100}])


def test_validate_block_requires_six_consecutive_matching_windows():
    base = forecast(SLOTS, [(0, 0)] * 6)
    assert h.validate_block(base, base) == SLOTS
    with pytest.raises(h.HandoverError):
        h.validate_block(base[:5], base[:5])
    with pytest.raises(h.HandoverError):
        h.validate_block(base, forecast(range(101, 107), [(0, 0)] * 6))
    with pytest.raises(h.HandoverError):
        h.validate_block(base, forecast([100, 101, 102, 103, 104, 106], [(0, 0)] * 6))


def test_candidate_adopted_when_lower_in_both_and_within_line():
    base = forecast(SLOTS, [(58, 48)] * 6)     # 8/8 off each direction
    cand = forecast(SLOTS, [(51, 41)] * 6)     # 1/1 off -> better both, overall 1 <= 17
    result = h.evaluate(base, cand, ACTUALS)
    assert result["complete"] and result["adopted"]
    assert result["status"] == h.ADOPTED
    assert result["winner"] == "candidate"
    assert result["lower_in_both_directions"]


def test_candidate_retained_when_better_in_only_one_direction():
    base = forecast(SLOTS, [(58, 40)] * 6)     # outbound off 8, inbound exact
    cand = forecast(SLOTS, [(51, 41)] * 6)     # outbound better, inbound worse
    result = h.evaluate(base, cand, ACTUALS)
    assert result["complete"]
    assert not result["adopted"]
    assert result["directional_lower"] == {"outbound": True, "inbound": False}
    assert result["winner"] == "incumbent"


def test_candidate_retained_when_outside_original_error_line():
    base = forecast(SLOTS, [(80, 70)] * 6)     # 30/30 off
    cand = forecast(SLOTS, [(60, 50)] * 6)     # 10/10 off, better both but overall 10... within? 10<=17
    # Push candidate overall above the line while still beating the incumbent.
    base = forecast(SLOTS, [(120, 110)] * 6)   # 70/70 off
    cand = forecast(SLOTS, [(80, 70)] * 6)     # 30/30 off -> better both, overall 30 > 17
    result = h.evaluate(base, cand, ACTUALS)
    assert result["lower_in_both_directions"]
    assert not result["candidate_within_line"]
    assert not result["adopted"]
    assert result["status"] == h.RETAINED


def test_incomplete_actuals_are_not_scored():
    base = forecast(SLOTS, [(0, 0)] * 6)
    cand = forecast(SLOTS, [(1, 1)] * 6)
    partial = {slot: ACTUALS[slot] for slot in SLOTS[:4]}
    result = h.evaluate(base, cand, partial)
    assert not result["complete"]
    assert result["status"] == h.INSUFFICIENT
    assert result["missing_slots"] == [104, 105]
    assert not result["adopted"]


def test_late_count_stays_on_its_own_window():
    history = []
    for slot in SLOTS[:5]:
        history, _ = h.record_actual(history, slot, 50, 40)
    # Window 100 arrives last, after 104; it must not be recorded as 105.
    history, version = h.record_actual(history, 100, 61, 39)
    assert version == 2  # second write to window 100
    by_slot = {row["slot"]: row for row in history}
    assert by_slot[100]["outbound"] == 61 and by_slot[100]["kind"] == "arrival"
    assert 105 not in by_slot
    assert h.actuals_version(history) == 2


def test_correction_versions_and_latest_value_wins():
    history, _ = h.record_actual([], 100, 50, 40)
    history, version = h.record_actual(history, 100, 55, 45, kind="correction")
    assert version == 2
    assert h.latest_actuals(history)[100] == {"outbound": 55.0, "inbound": 45.0}
    assert h.actuals_version(history) == 2


def test_correction_that_overturns_adoption_disqualifies_winner():
    previous = h.evaluate(
        forecast(SLOTS, [(58, 48)] * 6), forecast(SLOTS, [(51, 41)] * 6), ACTUALS
    )
    assert previous["adopted"]
    reversed_actuals = {slot: {"outbound": 70.0, "inbound": 60.0} for slot in SLOTS}
    corrected = h.evaluate(
        forecast(SLOTS, [(58, 48)] * 6), forecast(SLOTS, [(51, 41)] * 6), reversed_actuals
    )
    assert not corrected["adopted"]
    assert h.overturns(previous["status"], "candidate-run", corrected) == "candidate-run"


def test_overturns_ignores_incomplete_rescore():
    incomplete = {"complete": False, "adopted": False}
    assert h.overturns(h.ADOPTED, "candidate-run", incomplete) is None


def test_nearest_qualified_skips_disqualified_and_future_models():
    models = [
        {"run_id": "old", "state": "qualified", "available_at": 10},
        {"run_id": "bad", "state": "disqualified", "available_at": 20},
        {"run_id": "good", "state": "qualified", "available_at": 15},
        {"run_id": "future", "state": "qualified", "available_at": 30},
    ]
    chosen = h.nearest_qualified(models, excluded=["bad"], available_by=25)
    assert chosen["run_id"] == "good"


def test_nearest_qualified_compares_mixed_offsets_correctly():
    # 08:00+02:00 is 06:00Z; 07:00+00:00 is later even though its text sorts earlier.
    models = [
        {"run_id": "a", "state": "qualified", "available_at": "2026-12-01T08:00:00+02:00"},
        {"run_id": "b", "state": "qualified", "available_at": "2026-12-01T07:00:00+00:00"},
    ]
    chosen = h.nearest_qualified(models, available_by="2026-12-01T09:00:00+00:00")
    assert chosen["run_id"] == "b"


def test_later_blocks_using_filters_by_baseline_and_sequence():
    blocks = [
        {"id": "b1", "sequence": 1, "baseline_run_id": "bad"},
        {"id": "b2", "sequence": 2, "baseline_run_id": "bad"},
        {"id": "b3", "sequence": 3, "baseline_run_id": "good"},
    ]
    later = h.later_blocks_using(blocks, blocks[0], "bad")
    assert [block["id"] for block in later] == ["b2"]  # only later blocks on the bad baseline


def test_old_rescore_cannot_restore_disqualified_model():
    assert not h.may_restore("disqualified", 2, 3)
    assert h.may_restore("disqualified", 4, 3)
    assert not h.may_restore("disqualified", 3, 3)  # equal version cannot restore
    assert h.may_restore("qualified", 1, 3)


def test_formal_report_freezes_basis():
    report = h.new_report(forecast(SLOTS, [(1, 2)] * 6), "run-1")
    assert len(report) == 6
    assert report[0]["source_model_run_id"] == "run-1"
    basis = h.basis_snapshot({"adopted": True}, "base", "cand", 2, h.ADOPTED)
    frozen = h.freeze_basis(basis, "cand", 2)
    assert frozen["frozen"] and frozen["reported_model_run_id"] == "cand"
    assert frozen["reported_actuals_version"] == 2


def test_new_report_requires_six_windows():
    with pytest.raises(h.HandoverError):
        h.new_report(forecast(SLOTS[:5], [(1, 1)] * 5), "run")
