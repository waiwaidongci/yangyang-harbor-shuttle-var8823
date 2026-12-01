"""In-memory handover ledger that composes the pure rules in ``handover``.

The service layer loads its state from PostgreSQL, calls these operations and
persists the result.  Keeping the state machine here means the six-window rules
can be exercised without a database, and the persistence layer only has to move
dictionaries around.

State shape::

    {
      "models":  {run_id: model},
      "blocks":  {block_id: block},
      "actuals": {block_id: [versioned row, ...]},
      "reports": {block_id: report},
    }

Every operation returns the state it mutated plus an ``events`` list that the
service writes to the audit log.
"""
from copy import deepcopy

from src.domain import handover


PENDING = "pending"


class LedgerError(ValueError):
    """An operation is not valid for the current ledger state."""


def empty():
    return {"models": {}, "blocks": {}, "actuals": {}, "reports": {},
            "next_sequence": 1, "global_version": 0}


def _model(state, run_id):
    return state["models"].get(str(run_id))


def _register(state, run_id, status, available_at, forecast=None, reason=None):
    run_id = str(run_id)
    model = state["models"].get(run_id)
    if model is None:
        state["models"][run_id] = {
            "run_id": run_id,
            "state": status,
            "available_at": available_at,
            "qualified_at": available_at if status == "qualified" else None,
            "forecast": forecast,
            "disqualification_version": None,
            "disqualification_reason": reason,
        }
        return state["models"][run_id]
    if model["state"] == "disqualified" and status == "qualified":
        raise LedgerError("A disqualified model cannot be registered as eligible.")
    if forecast is not None:
        model["forecast"] = forecast
    if status == "qualified" and model["state"] != "qualified":
        model["state"] = "qualified"
        model["qualified_at"] = available_at
        model["available_at"] = available_at
    return model


def _qualify(state, run_id, version, available_at):
    """Promote a candidate, honouring the monotone-eligibility rule."""
    model = state["models"].get(str(run_id))
    if model is None:
        return
    if model["state"] == "disqualified":
        disqualification_version = model.get("disqualification_version") or 0
        if not handover.may_restore(model["state"], version, disqualification_version):
            return
    model["state"] = "qualified"
    model["qualified_at"] = model.get("qualified_at") or available_at
    model["available_at"] = available_at
    model["disqualification_version"] = None
    model["disqualification_reason"] = None


def _disqualify(state, run_id, version, reason):
    model = state["models"].get(str(run_id))
    if model is None:
        return
    model["state"] = "disqualified"
    model["disqualification_version"] = int(version)
    model["disqualification_reason"] = reason


def open_block(state, baseline_run_id, candidate_run_id, baseline_forecast, candidate_forecast,
               available_at, block_id=None):
    """Record the two pre-window forecasts and open a pending block.

    ``block_id`` lets the persistence layer supply a UUID; without it the ledger
    assigns a readable sequence-based identifier.
    """
    baseline_run_id = str(baseline_run_id)
    candidate_run_id = str(candidate_run_id)
    if baseline_run_id == candidate_run_id:
        raise LedgerError("The candidate must differ from the posted model.")
    slots = handover.validate_block(baseline_forecast, candidate_forecast)

    if _model(state, baseline_run_id) is None:
        _register(state, baseline_run_id, "qualified", available_at, baseline_forecast)
    elif _model(state, baseline_run_id)["state"] == "disqualified":
        raise LedgerError("The posted model is disqualified and cannot open a handover block.")
    else:
        _model(state, baseline_run_id)["forecast"] = baseline_forecast

    model = _model(state, candidate_run_id)
    if model is None:
        _register(state, candidate_run_id, "candidate", available_at, candidate_forecast)
    elif model["state"] == "disqualified":
        raise LedgerError("The candidate model is disqualified.")
    else:
        model["forecast"] = candidate_forecast

    block_id = str(block_id) if block_id is not None else f"block-{state['next_sequence']:06d}"
    state["next_sequence"] += 1
    state["blocks"][block_id] = {
        "id": block_id,
        "sequence": state["next_sequence"] - 1,
        "baseline_run_id": baseline_run_id,
        "candidate_run_id": candidate_run_id,
        "slots": list(slots),
        "baseline_forecast": deepcopy(baseline_forecast),
        "candidate_forecast": deepcopy(candidate_forecast),
        "status": PENDING,
        "winner_run_id": None,
        "decision": None,
        "actuals_version": 0,
        "reported": False,
        "available_at": available_at,
    }
    state["actuals"][block_id] = []
    return state, [{"action": "handover.opened", "block_id": block_id}]


def record_actuals(state, block_id, rows, kind, at):
    """Append arrivals/corrections and settle the block (and any cascade)."""
    block = state["blocks"].get(block_id)
    if block is None:
        raise LedgerError("Handover block was not found.")
    if kind not in ("arrival", "correction"):
        raise LedgerError("Actual counts are either arrivals or corrections.")
    slots = set(block["slots"])
    history = state["actuals"].get(block_id, [])
    for row in rows:
        slot = int(row["slot"])
        if slot not in slots:
            raise LedgerError(f"Window {slot} is not one of this block's six windows.")
        history, _ = handover.record_actual(
            history, slot, row["outbound_count"], row["inbound_count"], kind,
        )
    state["actuals"][block_id] = history
    state["global_version"] += 1
    version = state["global_version"]
    return _settle(state, block, version, at, cascade=True)


def _settle(state, block, version, at, cascade):
    actuals = handover.latest_actuals(state["actuals"].get(block["id"], []))
    evaluation = handover.evaluate(block["baseline_forecast"], block["candidate_forecast"], actuals)
    previous_status = block["status"]
    previous_winner = block["winner_run_id"]

    block["status"] = PENDING if evaluation["status"] == handover.INSUFFICIENT else evaluation["status"]
    block["winner_run_id"] = (
        str(block["candidate_run_id"]) if evaluation["winner"] == "candidate"
        else str(block["baseline_run_id"]) if evaluation["winner"] == "incumbent"
        else None
    )
    block["decision"] = handover.basis_snapshot(
        evaluation, block["baseline_run_id"], block["candidate_run_id"], version, block["status"],
    )
    block["actuals_version"] = version

    if evaluation["adopted"]:
        _qualify(state, block["candidate_run_id"], version, at)

    events = [{"action": "handover.settled", "block_id": block["id"], "status": block["status"]}]
    overturned = handover.overturns(previous_status, previous_winner, evaluation) if cascade else None
    if overturned is not None:
        _disqualify(state, overturned, version, "correction overturned its takeover")
        events.append({"action": "handover.disqualified", "run_id": str(overturned),
                       "block_id": block["id"], "version": version})
        events.extend(_cascade(state, block, overturned, at))
    return state, events


def _latest_available_model(state, block, exclude):
    models = list(state["models"].values())
    return handover.nearest_qualified(
        models, excluded=exclude, available_by=block["available_at"],
    )


def _cascade(state, overturned_block, disqualified_run_id, at):
    """Re-score every later block that used the disqualified model as baseline."""
    events = []
    dependents = handover.later_blocks_using(
        list(state["blocks"].values()), overturned_block, disqualified_run_id,
    )
    dependents.sort(key=lambda block: block["sequence"])
    for block in dependents:
        # Re-read: an earlier cascade step may have changed the baseline.
        if str(block["baseline_run_id"]) != str(disqualified_run_id):
            continue
        replacement = _latest_available_model(state, block, exclude=[
            disqualified_run_id, block["candidate_run_id"],
        ])
        baseline_forecast = (
            handover.slice_forecast(replacement.get("forecast"), block["slots"])
            if replacement else None
        )
        if replacement is None or baseline_forecast is None:
            # Missing contemporaneous comparison: a still-eligible model reports.
            # Set the status first so _report_source ignores the disqualified
            # baseline that used to anchor this block.
            block["status"] = handover.INSUFFICIENT
            source = _report_source_or_none(state, block)
            block["winner_run_id"] = str(source["run_id"]) if source else None
            block["decision"] = handover.basis_snapshot(
                {"status": handover.INSUFFICIENT, "reason": "comparison_missing"},
                block["baseline_run_id"], block["candidate_run_id"], block["actuals_version"],
                handover.INSUFFICIENT,
            )
            events.append({"action": "handover.report_required", "block_id": block["id"],
                           "source_run_id": str(source["run_id"]) if source else None})
            # A block that was never formally reported gets a fresh report now;
            # one already reported keeps its frozen report untouched.
            if source is not None and not block.get("reported"):
                _, report_events = publish(state, block["id"], at)
                events.extend(report_events)
            continue

        block["baseline_run_id"] = str(replacement["run_id"])
        block["baseline_forecast"] = baseline_forecast
        version = state["global_version"]
        state, step = _settle(state, block, version, at, cascade=False)
        events.append({"action": "handover.rescored", "block_id": block["id"],
                       "baseline_run_id": str(replacement["run_id"])})
        events.extend(step)
    return events


def publish(state, block_id, at):
    """Freeze a block's formal report.  Idempotent: repeats return the original."""
    block = state["blocks"].get(block_id)
    if block is None:
        raise LedgerError("Handover block was not found.")
    existing = state["reports"].get(block_id)
    if existing is not None:
        return state, [{"action": "handover.report_reused", "block_id": block_id}]

    source_run_id, forecast = _report_source(state, block)
    basis = handover.freeze_basis(
        block.get("decision") or {"status": block["status"]},
        source_run_id, block["actuals_version"],
    )
    state["reports"][block_id] = {
        "block_id": block_id,
        "source_run_id": source_run_id,
        "report": handover.new_report(forecast, source_run_id),
        "basis": basis,
    }
    block["reported"] = True
    return state, [{"action": "handover.reported", "block_id": block_id,
                    "source_run_id": source_run_id}]


def _report_source(state, block):
    if block["status"] == handover.ADOPTED and block["winner_run_id"]:
        run_id = str(block["winner_run_id"])
        return run_id, _forecast_for(state, block, run_id)
    if block["status"] == handover.RETAINED:
        run_id = str(block["baseline_run_id"])
        anchor = _model(state, run_id)
        # Only credit the retained baseline while it is still eligible; an earlier
        # disqualification falls through to a still-eligible model below.
        if anchor is not None and anchor["state"] != "disqualified":
            return run_id, _forecast_for(state, block, run_id)

    # Pending/insufficient: the still-eligible model closest to the block issues
    # the report.  Prefer a model that actually left a forecast for these windows.
    for run_id in (block["baseline_run_id"], block["candidate_run_id"]):
        model = _model(state, run_id)
        if model is not None and model["state"] != "disqualified" and _has_forecast(state, block, run_id):
            return str(run_id), _forecast_for(state, block, str(run_id))
    for model in sorted(state["models"].values(),
                        key=lambda item: (handover._instant(handover._available_at(item)),
                                          str(item["run_id"])), reverse=True):
        if model["state"] != "disqualified" and _has_forecast(state, block, model["run_id"]):
            return str(model["run_id"]), _forecast_for(state, block, str(model["run_id"]))
    raise LedgerError("No still-eligible model left a forecast for these windows.")


def _has_forecast(state, block, run_id):
    if str(run_id) == str(block["candidate_run_id"]):
        return handover.slice_forecast(block["candidate_forecast"], block["slots"]) is not None
    if str(run_id) == str(block["baseline_run_id"]):
        return handover.slice_forecast(block["baseline_forecast"], block["slots"]) is not None
    model = _model(state, run_id)
    return handover.slice_forecast(model.get("forecast") if model else None, block["slots"]) is not None


def _report_source_or_none(state, block):
    """Best still-eligible model that left a forecast, or ``None``."""
    try:
        run_id, _ = _report_source(state, block)
    except LedgerError:
        return None
    return _model(state, run_id)


def _forecast_for(state, block, run_id):
    if run_id == str(block["candidate_run_id"]):
        candidate = handover.slice_forecast(block["candidate_forecast"], block["slots"])
        if candidate is not None:
            return candidate
    if run_id == str(block["baseline_run_id"]):
        baseline = handover.slice_forecast(block["baseline_forecast"], block["slots"])
        if baseline is not None:
            return baseline
    model = _model(state, run_id)
    found = handover.slice_forecast(model.get("forecast") if model else None, block["slots"])
    if found is None:
        raise LedgerError("The reporting model left no forecast for these windows.")
    return found
