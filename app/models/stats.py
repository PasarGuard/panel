import math
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

from app.db.models import UserStatus

from .validators import AwareDatetime, NumericValidatorMixin


class Period(str, Enum):
    minute = "minute"
    hour = "hour"
    day = "day"
    month = "month"


# Upper limit for the number of period buckets one stats request may ask for.
# The dashboard stays far below it (about 500 per series); it only stops
# requests like a year of minute buckets.
MAX_USAGE_BUCKETS = 5000

# Periods the limit applies to. Day and month are not limited: "all time" asks for
# day buckets since 2000, and they can never outnumber the days of stored history.
BUCKET_LIMITED_PERIODS = frozenset({Period.minute, Period.hour})

# Shortest width of each period. Month uses 28 days so the count is an upper bound.
PERIOD_WIDTHS: dict[Period, timedelta] = {
    Period.minute: timedelta(minutes=1),
    Period.hour: timedelta(hours=1),
    Period.day: timedelta(days=1),
    Period.month: timedelta(days=28),
}

# Usage history rows (node usages, node user usages) are written in 10 minute
# buckets (see _get_time_bucket in app/jobs/record_usages.py), so a minute query
# on them returns at most one row per 10 minutes.
USAGE_RECORD_GRANULARITY = timedelta(minutes=10)


def count_period_buckets(
    start: datetime, end: datetime, period: Period, granularity: timedelta = timedelta(minutes=1)
) -> int:
    """Upper bound of the buckets a stats query returns for one series.

    `granularity` is how far apart the stored rows are; buckets narrower than
    that cannot all hold data, so the wider of the two decides the count.
    """
    span = (end - start).total_seconds()
    if span <= 0:
        return 1
    width = max(PERIOD_WIDTHS[period], granularity).total_seconds()
    return math.ceil(span / width)


class StatList(BaseModel):
    period: Period | None = None
    start: AwareDatetime
    end: AwareDatetime


class PeriodStartStat(BaseModel):
    period_start: AwareDatetime


class UserUsageStat(PeriodStartStat):
    total_traffic: int

    @field_validator("total_traffic", mode="before")
    def cast_to_int(cls, v):
        return NumericValidatorMixin.cast_to_int(v)


class UserUsageStatsList(StatList):
    stats: dict[int, list[UserUsageStat]]


class UserNodeUsageTotal(BaseModel):
    node_id: int
    total_traffic: int

    @field_validator("total_traffic", mode="before")
    def cast_to_int(cls, v):
        return NumericValidatorMixin.cast_to_int(v)


class UserUsageTotal(BaseModel):
    user_id: int
    username: str
    status: UserStatus
    total_traffic: int
    nodes: list[UserNodeUsageTotal] | None = None

    @field_validator("total_traffic", mode="before")
    def cast_to_int(cls, v):
        return NumericValidatorMixin.cast_to_int(v)


class UserUsageTotalsList(BaseModel):
    start: AwareDatetime
    end: AwareDatetime
    total_traffic: int
    total: int
    users: list[UserUsageTotal]

    @field_validator("total_traffic", mode="before")
    def cast_to_int(cls, v):
        return NumericValidatorMixin.cast_to_int(v)


class UserCountMetric(str, Enum):
    online = "online"
    expired = "expired"
    limited = "limited"


def validate_user_count_metric_scope(
    metric: UserCountMetric, node_id: int | None = None, group_by_node: bool = False
) -> None:
    if metric != UserCountMetric.online and (node_id is not None or group_by_node):
        raise ValueError("Only online user counts support node_id or group_by_node")


class UserCountMetricStat(PeriodStartStat):
    count: int

    @field_validator("count", mode="before")
    def cast_to_int(cls, v):
        return NumericValidatorMixin.cast_to_int(v)


class UserCountMetricStatsList(StatList):
    metric: UserCountMetric
    count_during_period: int = Field(default=0)
    stats: dict[int, list[UserCountMetricStat]]


class NodeUsageStat(PeriodStartStat):
    uplink: int
    downlink: int

    @field_validator("downlink", "uplink", mode="before")
    def cast_to_int(cls, v):
        return NumericValidatorMixin.cast_to_int(v)


class NodeUsageStatsList(StatList):
    stats: dict[int, list[NodeUsageStat]]


class NodeOutboundUsageStat(NodeUsageStat):
    node_id: int | None = None


class NodeOutboundUsageStatsList(StatList):
    """Usage per outbound tag; the key is the tag. With group_by_node each stat also carries its node_id."""

    stats: dict[str, list[NodeOutboundUsageStat]]


class NodeRealtimeStats(BaseModel):
    mem_total: int
    mem_used: int
    cpu_cores: int
    cpu_usage: float
    incoming_bandwidth_speed: int
    outgoing_bandwidth_speed: int
    uptime: int


class NodeOutboundLatency(BaseModel):
    name: str
    alive: bool
    delay: int
    link: str
    last_seen_time: int
    last_try_time: int
    source: str


class NodeOutboundsLatencyResponse(BaseModel):
    latencies: list[NodeOutboundLatency]


class OutboundTestMode(str, Enum):
    tcp = "tcp"  # connect to the server of the outbound
    http = "http"  # time a request over an open connection, and look up the exit address
    real = "real"  # time the first request, with everything it takes to connect


class NodeOutboundTestRequest(BaseModel):
    outbounds: list[dict[str, Any]] = Field(
        description="All outbounds of the core config, saved or not. One outbound can connect through another."
    )
    tags: list[str] = Field(min_length=1, max_length=16, description="Outbounds to test")
    mode: OutboundTestMode = OutboundTestMode.http
    url: HttpUrl = HttpUrl("https://www.google.com/generate_204")
    dns: dict[str, Any] | None = Field(default=None, description="DNS section of the core config")
    timeout: int = Field(default=10, ge=1, le=30, description="Seconds per outbound")


class NodeOutboundTestResult(BaseModel):
    """Delays are in milliseconds. A value the test did not measure is 0 or empty."""

    model_config = ConfigDict(from_attributes=True)

    tag: str
    success: bool
    error: str
    mode: str = Field(
        description=(
            "Test that ran: http instead of tcp when the outbound has no TCP port to dial, background when this is "
            "the last observatory result because a live test would cut a WireGuard tunnel of the running core"
        )
    )
    delay: int
    tls_delay: int
    first_byte_delay: int
    http_status: int
    exit_ip: str
    exit_country: str


class NodeOutboundTestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    results: list[NodeOutboundTestResult]


class NodeStats(PeriodStartStat):
    mem_usage_percentage: float
    cpu_usage_percentage: float
    incoming_bandwidth_speed: float
    outgoing_bandwidth_speed: float

    @field_validator(
        "mem_usage_percentage",
        "cpu_usage_percentage",
        "incoming_bandwidth_speed",
        "outgoing_bandwidth_speed",
        mode="before",
    )
    def cast_to_float(cls, v):
        return NumericValidatorMixin.cast_to_float(v)


class NodeStatsList(StatList):
    stats: list[NodeStats]
