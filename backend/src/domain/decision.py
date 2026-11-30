"""Handoff criterion for 岛际接驳站双向客流."""


RULE = {"metric": 'holdout_passenger_mae', "operator": '<=', "threshold": 17,
        "success_action": 'stage_island_shuttle_relief', "fallback_action": 'verify_gateway_passenger_counters'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value <= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
