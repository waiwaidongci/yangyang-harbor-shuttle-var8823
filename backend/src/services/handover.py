"""Six-window handover workflow: open a block, record counts, publish reports.

Each write loads the whole handover state inside one transaction guarded by an
advisory lock, applies the pure ledger rules, then upserts the result.  That
keeps a correction and a concurrent re-score from interleaving: whichever commit
lands first is what the next request loads, and the monotone-eligibility guard
in the ledger stops a stale result from undoing a disqualification.
"""
from uuid import uuid4
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from src.database import pool
from src.domain import handover
from src.domain import ledger as rules
from src.errors import Problem
from src.models import audit, runs
from src.models import handover as store

ADVISORY_LOCK = 81929


def _now():
    return datetime.now(timezone.utc).isoformat()


def _stamp(value):
    """Normalize to a UTC ISO-8601 string so the ledger can compare them textually."""
    if value is None:
        return _now()
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat()
    return str(value)

MODEL_UPSERT = """
    INSERT INTO handover_models
        (run_id, state, available_at, qualified_at, forecast,
         disqualification_version, disqualification_reason, updated_at)
    VALUES (%s,%s,%s,%s,%s,%s,%s, now())
    ON CONFLICT (run_id) DO UPDATE SET
        state=EXCLUDED.state, available_at=EXCLUDED.available_at,
        qualified_at=EXCLUDED.qualified_at, forecast=EXCLUDED.forecast,
        disqualification_version=EXCLUDED.disqualification_version,
        disqualification_reason=EXCLUDED.disqualification_reason, updated_at=now()
"""

BLOCK_UPSERT = """
    INSERT INTO handover_blocks
        (id, sequence, baseline_run_id, candidate_run_id, slots,
         baseline_forecast, candidate_forecast, status, winner_run_id, decision,
         actuals_version, reported, available_at, updated_at)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
    ON CONFLICT (id) DO UPDATE SET
        baseline_run_id=EXCLUDED.baseline_run_id, baseline_forecast=EXCLUDED.baseline_forecast,
        status=EXCLUDED.status, winner_run_id=EXCLUDED.winner_run_id,
        decision=EXCLUDED.decision, actuals_version=EXCLUDED.actuals_version,
        reported=EXCLUDED.reported, updated_at=now()
"""

ACTUAL_INSERT = """
    INSERT INTO handover_actuals(block_id, slot, outbound, inbound, version, kind)
    VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (block_id, slot, version) DO NOTHING
"""

REPORT_INSERT = """
    INSERT INTO handover_reports(block_id, source_run_id, report, basis)
    VALUES (%s,%s,%s,%s) ON CONFLICT (block_id) DO NOTHING
"""


def _forecast_for(run):
    artifact = (run.get("report") or {}).get("artifact") or {}
    captured = handover.capture(artifact.get("records") or [])
    if len(captured) != handover.HORIZON:
        raise Problem(409, "run_not_forecasting", "Both runs must carry six forecast windows.")
    return captured


def _require_succeeded(conn, run_id):
    run = runs.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "Run was not found.")
    if run["state"] != "succeeded" or not run["report"]:
        raise Problem(409, "run_not_complete", "Both models need a succeeded run before a handover.")
    return run


def _save(conn, state):
    conn.execute(
        "UPDATE handover_state SET global_version=%s WHERE singleton", (state["global_version"],),
    )
    for model in state["models"].values():
        conn.execute(MODEL_UPSERT, (
            model["run_id"], model["state"], model["available_at"], model["qualified_at"],
            Jsonb(model["forecast"]) if model["forecast"] is not None else None,
            model["disqualification_version"], model["disqualification_reason"],
        ))
    for block in state["blocks"].values():
        conn.execute(BLOCK_UPSERT, (
            block["id"], block["sequence"], block["baseline_run_id"], block["candidate_run_id"],
            Jsonb(block["slots"]), Jsonb(block["baseline_forecast"]),
            Jsonb(block["candidate_forecast"]), block["status"], block["winner_run_id"],
            Jsonb(block["decision"]) if block["decision"] is not None else None,
            block["actuals_version"], block["reported"], block["available_at"],
        ))
    for block_id, rows in state["actuals"].items():
        for row in rows:
            conn.execute(ACTUAL_INSERT, (
                block_id, row["slot"], row["outbound"], row["inbound"], row["version"], row["kind"],
            ))
    for block_id, report in state["reports"].items():
        conn.execute(REPORT_INSERT, (
            block_id, report["source_run_id"], Jsonb(report["report"]), Jsonb(report["basis"]),
        ))


def _record_events(conn, actor_id, events):
    for event in events:
        resource = event.get("block_id") or event.get("run_id") or "handover"
        audit.record(conn, actor_id, event["action"], str(resource), event)


def open_block(actor_id, baseline_run_id, candidate_run_id, available_at):
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (ADVISORY_LOCK,))
        state = store.load(conn)
        baseline = _require_succeeded(conn, baseline_run_id)
        candidate = _require_succeeded(conn, candidate_run_id)
        block_id = uuid4()
        at = _stamp(available_at) if available_at else _now()
        try:
            state, events = rules.open_block(
                state, baseline_run_id, candidate_run_id,
                _forecast_for(baseline), _forecast_for(candidate),
                available_at=at, block_id=str(block_id),
            )
        except rules.LedgerError as error:
            raise Problem(409, "handover_invalid", str(error)) from None
        _save(conn, state)
        _record_events(conn, actor_id, events)
        return _view(state["blocks"][str(block_id)], state)


def record_actuals(actor_id, block_id, kind, rows, at):
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (ADVISORY_LOCK,))
        state = store.load(conn)
        timestamp = _stamp(at) if at else _now()
        try:
            state, events = rules.record_actuals(
                state, str(block_id), [row.model_dump() for row in rows], kind, timestamp,
            )
        except rules.LedgerError as error:
            code = 404 if "not found" in str(error) else 422
            raise Problem(code, "handover_actual_rejected", str(error)) from None
        _save(conn, state)
        _record_events(conn, actor_id, events)
        return _view(state["blocks"][str(block_id)], state)


def publish(actor_id, block_id, at):
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (ADVISORY_LOCK,))
        state = store.load(conn)
        if str(block_id) not in state["blocks"]:
            raise Problem(404, "handover_block_missing", "Handover block was not found.")
        timestamp = _stamp(at) if at else _now()
        try:
            state, events = rules.publish(state, str(block_id), timestamp)
        except rules.LedgerError as error:
            raise Problem(409, "handover_report_failed", str(error)) from None
        _save(conn, state)
        _record_events(conn, actor_id, events)
        return _view(state["blocks"][str(block_id)], state)


def detail(block_id):
    with pool.connection() as conn:
        state = store.load(conn)
    block = state["blocks"].get(str(block_id))
    if block is None:
        raise Problem(404, "handover_block_missing", "Handover block was not found.")
    return _view(block, state)


def list_blocks(limit, offset):
    with pool.connection() as conn:
        state = store.load(conn)
    blocks = sorted(state["blocks"].values(), key=lambda block: block["sequence"], reverse=True)
    return [_view(block, state) for block in blocks[offset:offset + limit]]


def models():
    with pool.connection() as conn:
        state = store.load(conn)
    ordered = sorted(state["models"].values(), key=lambda m: (m["available_at"], m["run_id"]))
    return [
        {
            "run_id": model["run_id"], "state": model["state"],
            "available_at": model["available_at"],
            "disqualification_version": model["disqualification_version"],
            "disqualification_reason": model["disqualification_reason"],
        }
        for model in ordered
    ]


def _view(block, state):
    report = state["reports"].get(block["id"])
    actuals = handover.latest_actuals(state["actuals"].get(block["id"], []))
    return {
        "id": block["id"],
        "sequence": block["sequence"],
        "baseline_run_id": block["baseline_run_id"],
        "candidate_run_id": block["candidate_run_id"],
        "slots": block["slots"],
        "status": block["status"],
        "winner_run_id": block["winner_run_id"],
        "decision": block["decision"],
        "actuals_version": block["actuals_version"],
        "actual_windows": {str(slot): values for slot, values in actuals.items()},
        "reported": block["reported"],
        "report": report["report"] if report else None,
        "report_basis": report["basis"] if report else None,
        "report_source_run_id": report["source_run_id"] if report else None,
    }
