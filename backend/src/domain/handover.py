"""Six-window handover (接班) between the posted and the candidate model.

A station shift hands over a block of ``HORIZON`` consecutive half-hour
windows.  Before the block opens, the posted (incumbent) model and the candidate
each leave a forecast for both directions.  When the counts actually arrive the
two forecasts are scored per direction; the candidate takes over only when it
beats the incumbent on *both* shores **and** stays inside the original holdout
error line.

The rules below are pure and side-effect free so the service layer can persist
their outcomes without re-deriving arithmetic:

late counts
    An actual count is keyed by the window it belongs to, never by when it was
    received.  A count that arrives after later windows stays on its own window.

overturned takeover
    A correction that reverses a takeover disqualifies the model that had taken
    over.  Every later handover that used that model as its baseline is then
    re-scored against the most recent model that is still eligible.

missing comparison / unfinished re-score
    When the baseline forecast for a re-score is missing, or the re-score has not
    finished, a still-eligible model issues a fresh report instead.

concurrency
    Eligibility only ever narrows.  A re-score computed against an older version
    of the actuals can never restore a model that a newer correction disqualified.

formal report
    A window that was already formally reported keeps that report; reading it
    back returns the handover basis frozen at publication time.
"""
from datetime import datetime, timezone

from src.domain.decision import RULE
from src.domain.numeric import number


DIRECTIONS = ("outbound", "inbound")
HORIZON = 6
ERROR_LINE = float(RULE["threshold"])
RULE_TEXT = "candidate_lower_in_both_directions_and_within_original_error_line"

# Block lifecycle.
PENDING = "pending"          # waiting for all six windows of actuals
ADOPTED = "adopted"          # candidate took over
RETAINED = "retained"        # incumbent stayed
INSUFFICIENT = "insufficient"  # cannot compare (missing forecast or actuals)


class HandoverError(ValueError):
    """A handover block, forecast or comparison is not well formed."""


# --------------------------------------------------------------------------- #
# Forecast capture
# --------------------------------------------------------------------------- #
def capture(records):
    """Snapshot a run's six forecast records as ``[{slot, outbound, inbound}]``."""
    captured = []
    for record in records:
        try:
            captured.append({
                "slot": int(record["forecast_slot"]),
                "outbound": float(record["outbound_passengers"]),
                "inbound": float(record["inbound_passengers"]),
            })
        except (KeyError, TypeError, ValueError) as error:
            raise HandoverError("A forecast record is missing a window or direction.") from error
    captured.sort(key=lambda item: item["slot"])
    return captured


def slots_of(forecast):
    return [item["slot"] for item in forecast or []]


def validate_block(baseline, candidate):
    """Require both models to forecast the same six consecutive windows."""
    baseline_slots = slots_of(baseline)
    candidate_slots = slots_of(candidate)
    if len(baseline_slots) != HORIZON or len(candidate_slots) != HORIZON:
        raise HandoverError(f"A handover block must cover exactly {HORIZON} windows.")
    if baseline_slots != candidate_slots:
        raise HandoverError("Both models must forecast the same six windows.")
    if any(right != left + 1 for left, right in zip(baseline_slots, baseline_slots[1:])):
        raise HandoverError("Handover windows must be consecutive.")
    return baseline_slots


def slice_forecast(forecast, slots):
    """Return a forecast covering ``slots`` or ``None`` when the comparison is missing."""
    if not forecast:
        return None
    by_slot = {item["slot"]: item for item in forecast}
    if all(slot in by_slot for slot in slots):
        return [by_slot[slot] for slot in slots]
    return None


def forecast_map(forecast):
    return {item["slot"]: {"outbound": item["outbound"], "inbound": item["inbound"]} for item in forecast}


# --------------------------------------------------------------------------- #
# Actual counts: keyed by the original window, versioned per window
# --------------------------------------------------------------------------- #
def record_actual(history, slot, outbound, inbound, kind="arrival"):
    """Append a count to ``history`` and return ``(history, version)``.

    ``history`` is the list of rows for a single block.  A count always lands on
    the window named by ``slot`` — a late arrival is not shifted to the window
    that happens to be current.  Every write to a window gets the next version so
    a correction can be told apart from the count it corrects.
    """
    if kind not in ("arrival", "correction"):
        raise HandoverError("Actual counts are either arrivals or corrections.")
    slot = int(slot)
    latest = max((row["version"] for row in history if row["slot"] == slot), default=0)
    version = latest + 1
    updated = [row for row in history if row["slot"] != slot]
    updated.append({
        "slot": slot,
        "outbound": float(outbound),
        "inbound": float(inbound),
        "version": version,
        "kind": kind,
    })
    updated.sort(key=lambda row: row["slot"])
    return updated, version


def latest_actuals(history):
    """Collapse versioned rows to the newest value for each window."""
    latest = {}
    for row in history:
        current = latest.get(row["slot"])
        if current is None or row["version"] > current["version"]:
            latest[row["slot"]] = row
    return {slot: {"outbound": row["outbound"], "inbound": row["inbound"]} for slot, row in latest.items()}


def actuals_version(history):
    """Newest version present in one block's counts."""
    return max((row["version"] for row in history), default=0)


# --------------------------------------------------------------------------- #
# Scoring and the takeover decision
# --------------------------------------------------------------------------- #
def _errors(forecast, actuals, slots):
    errors = {direction: [] for direction in DIRECTIONS}
    for slot in slots:
        for direction in DIRECTIONS:
            errors[direction].append(abs(forecast[slot][direction] - actuals[slot][direction]))
    return errors


def _mean(values):
    return sum(values) / len(values) if values else None


def _mae(errors):
    per_direction = {direction: _mean(values) for direction, values in errors.items()}
    flat = [value for values in errors.values() for value in values]
    per_direction["overall"] = _mean(flat)
    return per_direction


def evaluate(baseline, candidate, actuals, threshold=ERROR_LINE):
    """Score both models per direction and decide whether the candidate takes over.

    ``baseline`` / ``candidate`` are captured forecasts; ``actuals`` maps each
    window to ``{"outbound": n, "inbound": n}``.  The candidate is adopted only
    when it is strictly better in **both** directions *and* its overall mean
    absolute error meets the original error line.
    """
    if slots_of(baseline) != slots_of(candidate):
        raise HandoverError("Both models must forecast the same six windows.")
    slots = slots_of(baseline)
    if len(slots) != HORIZON:
        raise HandoverError(f"A handover block must cover exactly {HORIZON} windows.")
    baseline_map = forecast_map(baseline)
    candidate_map = forecast_map(candidate)

    missing = [slot for slot in slots if slot not in actuals]
    base = {
        "threshold": float(threshold),
        "slots": list(slots),
        "actual_windows": len(slots) - len(missing),
        "missing_slots": missing,
        "rule": RULE_TEXT,
    }
    if missing:
        return {
            **base,
            "complete": False,
            "status": INSUFFICIENT,
            "adopted": False,
            "winner": None,
            "incumbent": None,
            "candidate": None,
            "directional_lower": {direction: False for direction in DIRECTIONS},
            "lower_in_both_directions": False,
            "candidate_within_line": False,
        }

    selected = {slot: actuals[slot] for slot in slots}
    incumbent_mae = _mae(_errors(baseline_map, selected, slots))
    candidate_mae = _mae(_errors(candidate_map, selected, slots))

    directional_lower = {
        direction: candidate_mae[direction] < incumbent_mae[direction] for direction in DIRECTIONS
    }
    lower_in_both = all(directional_lower.values())
    within_line = candidate_mae["overall"] <= float(threshold)
    adopted = bool(lower_in_both and within_line)

    return {
        **base,
        "complete": True,
        "incumbent": {"mae": {key: number(value) for key, value in incumbent_mae.items()}},
        "candidate": {"mae": {key: number(value) for key, value in candidate_mae.items()}},
        "directional_lower": directional_lower,
        "lower_in_both_directions": lower_in_both,
        "candidate_within_line": within_line,
        "adopted": adopted,
        "status": ADOPTED if adopted else RETAINED,
        "winner": "candidate" if adopted else "incumbent",
    }


# --------------------------------------------------------------------------- #
# Correction cascade
# --------------------------------------------------------------------------- #
def overturns(previous_status, previous_winner_run_id, evaluation):
    """The model whose takeover a correction overturns, or ``None``.

    Only a completed re-score that turns a previous adoption into a retention
    overturns the earlier winner: the counts show the candidate was not better
    after all, so the model that took over is now disqualified.
    """
    if previous_status == ADOPTED and evaluation.get("complete") and not evaluation.get("adopted"):
        return previous_winner_run_id
    return None


def later_blocks_using(blocks, overturned_block, disqualified_run_id):
    """Blocks opened after ``overturned_block`` whose baseline is now disqualified."""
    target = str(disqualified_run_id)
    order = overturned_block["sequence"]
    return [
        block for block in blocks
        if block["sequence"] > order and str(block["baseline_run_id"]) == target
    ]


def _instant(value):
    """Sort key for a timestamp that may be an ISO string, datetime or number."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _available_at(model):
    return model.get("available_at") or model.get("qualified_at")


def nearest_qualified(models, excluded=(), available_by=None):
    """Most recently available model that is still eligible.

    "Still eligible" means the model was never disqualified; a fresh candidate
    that has not taken over counts, it does not have to be promoted first.
    ``available_by`` keeps a model that did not exist when a block opened from
    being picked as that block's replacement baseline.
    """
    excluded = {str(run_id) for run_id in excluded}
    limit = _instant(available_by)
    viable = [
        model for model in models
        if str(model["run_id"]) not in excluded
        and model.get("state") != "disqualified"
        and (available_by is None or _instant(_available_at(model)) <= limit)
    ]
    if not viable:
        return None
    return max(viable, key=lambda model: (_instant(_available_at(model)), str(model["run_id"])))


# --------------------------------------------------------------------------- #
# Reports and concurrency guards
# --------------------------------------------------------------------------- #
def new_report(forecast, source_run_id):
    """Six dual-direction windows a still-eligible model puts out immediately."""
    if len(forecast or []) != HORIZON:
        raise HandoverError(f"A formal report needs exactly {HORIZON} windows.")
    return [
        {
            "slot": item["slot"],
            "outbound_passengers": number(item["outbound"]),
            "inbound_passengers": number(item["inbound"]),
            "source_model_run_id": str(source_run_id),
        }
        for item in forecast
    ]


def freeze_basis(basis, winner_run_id, actuals_version_value):
    """Immutable handover basis recorded in a formal report."""
    return {
        **(basis or {}),
        "reported_model_run_id": str(winner_run_id),
        "reported_actuals_version": int(actuals_version_value),
        "frozen": True,
    }


def basis_snapshot(evaluation, baseline_run_id, candidate_run_id, actuals_version_value, status):
    """The evidence behind a stored decision."""
    return {
        **evaluation,
        "baseline_run_id": str(baseline_run_id),
        "candidate_run_id": str(candidate_run_id),
        "actuals_version": int(actuals_version_value),
        "status": str(status),
    }


def may_restore(model_state, incoming_version, disqualification_version):
    """Eligibility is monotone: a stale re-score cannot un-disqualify a model.

    Only a decision computed against strictly newer actuals may restore an
    already-disqualified model; an equal or older version leaves it disqualified.
    """
    if model_state != "disqualified":
        return True
    return int(incoming_version) > int(disqualification_version)
