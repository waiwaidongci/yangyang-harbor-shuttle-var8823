from src.domain import ledger as domain_ledger

QUERY = """
    SELECT m.run_id, m.state, m.available_at, m.qualified_at, m.forecast,
           m.disqualification_version, m.disqualification_reason
    FROM handover_models m ORDER BY m.available_at, m.run_id
"""
BLOCK_QUERY = "SELECT * FROM handover_blocks ORDER BY sequence"
ACTUAL_QUERY = "SELECT block_id, slot, outbound, inbound, version, kind FROM handover_actuals"
REPORT_QUERY = "SELECT block_id, source_run_id, report, basis FROM handover_reports"


def load(conn):
    state = domain_ledger.empty()
    counter = conn.execute("SELECT global_version FROM handover_state").fetchone()
    state["global_version"] = counter["global_version"] if counter else 0
    for model in conn.execute(QUERY).fetchall():
        state["models"][str(model["run_id"])] = {
            "run_id": str(model["run_id"]),
            "state": model["state"],
            "available_at": model["available_at"].isoformat(),
            "qualified_at": model["qualified_at"].isoformat() if model["qualified_at"] else None,
            "forecast": model["forecast"],
            "disqualification_version": model["disqualification_version"],
            "disqualification_reason": model["disqualification_reason"],
        }
    for block in conn.execute(BLOCK_QUERY).fetchall():
        state["blocks"][str(block["id"])] = {
            "id": str(block["id"]),
            "sequence": block["sequence"],
            "baseline_run_id": str(block["baseline_run_id"]),
            "candidate_run_id": str(block["candidate_run_id"]),
            "slots": block["slots"],
            "baseline_forecast": block["baseline_forecast"],
            "candidate_forecast": block["candidate_forecast"],
            "status": block["status"],
            "winner_run_id": str(block["winner_run_id"]) if block["winner_run_id"] else None,
            "decision": block["decision"],
            "actuals_version": block["actuals_version"],
            "reported": block["reported"],
            "available_at": block["available_at"].isoformat(),
        }
        state["next_sequence"] = max(state["next_sequence"], block["sequence"] + 1)
    for row in conn.execute(ACTUAL_QUERY).fetchall():
        state["actuals"].setdefault(str(row["block_id"]), []).append({
            "slot": row["slot"], "outbound": float(row["outbound"]),
            "inbound": float(row["inbound"]), "version": row["version"], "kind": row["kind"],
        })
    for report in conn.execute(REPORT_QUERY).fetchall():
        state["reports"][str(report["block_id"])] = {
            "block_id": str(report["block_id"]),
            "source_run_id": str(report["source_run_id"]),
            "report": report["report"], "basis": report["basis"],
        }
    return state


def block_exists(conn, block_id):
    return conn.execute("SELECT 1 FROM handover_blocks WHERE id=%s", (block_id,)).fetchone() is not None
