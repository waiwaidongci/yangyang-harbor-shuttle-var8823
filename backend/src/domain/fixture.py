"""Sample observations for the documented workflow."""
import numpy as np


def observation(i, rng):
    phase = i / 3.3
    outbound = 64 + 18 * np.sin(phase) + 7 * np.cos(i / 8.4) + rng.normal(0, 3)
    inbound = 58 + 15 * np.sin(phase - 0.75) - 6 * np.cos(i / 8.4) + rng.normal(0, 2.6)
    return {"slot": 1200 + i, "outbound_count": int(round(outbound)), "inbound_count": int(round(inbound))}


def sample_rows():
    rng = np.random.default_rng(762)
    rows = []
    for i in range(180):
        fields = observation(i, rng)
        values = {key: value.item() if isinstance(value, np.generic) else value for key, value in fields.items()}
        rows.append({"id": f"harbor-shu-{i + 1:03d}", **values})
    return rows
