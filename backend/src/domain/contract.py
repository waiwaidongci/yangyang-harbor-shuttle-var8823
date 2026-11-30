"""Input contract for 岛际接驳站双向客流."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-harbor-shuttle-var'
TITLE = '岛际接驳站双向客流'
METHOD = '向量自回归'
TEAM = '芝岬岛际接驳站的公交排班员'
WORKFLOW = '两侧站亭按半小时交回扫码人数。等时班次会把前一站堆积传给另一站，按每一方向单独均值看不出转移，临时加车也经常缺少座位数。'
DOWNSTREAM = '交班时给出未来六个窗口的双向上车量、备用座位量和补班复核时段。'
RESOURCE = 'island-shuttle-counts'
SAMPLE_FILE = 'causeway-stop-pairs-S8.csv'
MIN_ROWS = 35


PRIMARY_OUTPUT = 'outbound_passengers'


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    slot: int = Field(ge=0, le=10000)
    outbound_count: int = Field(ge=0, le=300)
    inbound_count: int = Field(ge=0, le=300)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    lags: int = Field(3, ge=1, le=6)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    rows.sort(key=lambda row: row["slot"])
    if any(right["slot"] != left["slot"] + 1 for left, right in zip(rows, rows[1:])):
        raise ValueError("Slots must be consecutive and unique.")
    return rows
