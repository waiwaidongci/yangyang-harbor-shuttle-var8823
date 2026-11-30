"""Plan relief seats jointly for outbound and inbound island shuttle stops."""

import numpy as np
from statsmodels.tsa.api import VAR

from src.domain.numeric import matrix, number


DIRECTIONS = ("outbound_count", "inbound_count")
HORIZON = 6
REGULAR_SEATS = 62


def fit_forecast(history, lags):
    if np.min(np.std(history, axis=0)) < 1:
        raise ValueError("Both shuttle directions need varying observed passenger counts.")
    fit = VAR(history).fit(lags, trend="c")
    if not fit.is_stable():
        raise ValueError("The fitted directions are unstable. Check the counter sequence or reduce the lag order.")
    return fit, np.maximum(0.0, fit.forecast(history[-lags:], HORIZON))


def evaluate(rows, params):
    rows = sorted(rows, key=lambda row: row["slot"])
    if len(rows) < max(42, 5 * params.lags + 20):
        raise ValueError("More consecutive half-hour windows are needed to fit both directions.")
    if any(right["slot"] != left["slot"] + 1 for left, right in zip(rows, rows[1:])):
        raise ValueError("Shuttle counter windows must be consecutive.")
    counts = matrix(rows, DIRECTIONS)
    forecasts, actuals, naive = [], [], []
    for cut in range(len(rows) - 3 * HORIZON, len(rows), HORIZON):
        _, estimate = fit_forecast(counts[:cut], params.lags)
        forecasts.append(estimate)
        actuals.append(counts[cut:cut + HORIZON])
        naive.append(np.repeat(counts[cut - 1:cut], HORIZON, axis=0))

    holdout_errors = np.abs(np.vstack(forecasts) - np.vstack(actuals))
    planning_margin = np.quantile(holdout_errors, 0.8, axis=0)
    model, future = fit_forecast(counts, params.lags)
    records = []
    for horizon, (outbound, inbound) in enumerate(future, start=1):
        slot = rows[-1]["slot"] + horizon
        capacities = np.ceil(np.array([outbound, inbound]) + planning_margin)
        relief_outbound, relief_inbound = (int(x) for x in np.maximum(0, capacities - REGULAR_SEATS))
        relief = relief_outbound + relief_inbound
        records.append({
            "id": f"shuttle-slot-{slot}", "forecast_slot": slot,
            "outbound_passengers": number(outbound), "inbound_passengers": number(inbound),
            "outbound_relief_seats": relief_outbound, "inbound_relief_seats": relief_inbound,
            "relief_bus_seats": relief, "requires_relief_bus": bool(relief),
            "review": bool(relief),
        })

    return {
        "metrics": {"holdout_passenger_mae": number(holdout_errors.mean()),
                    "persistence_passenger_mae": number(np.abs(np.vstack(naive) - np.vstack(actuals)).mean())},
        "diagnostics": {
            "holdout_origin_count": len(forecasts), "horizon": HORIZON, "regular_seats_per_direction": REGULAR_SEATS,
            "paired_training_lags": params.lags, "companion_matrix_stable": bool(model.is_stable()),
            "planning_margin_passengers": dict(zip(DIRECTIONS, map(number, planning_margin))),
            "lag_coefficient_matrices": [[list(map(number, row)) for row in lag] for lag in model.coefs],
        },
        "records": records,
    }
