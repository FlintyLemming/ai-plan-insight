from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class UsageDetailResponse(BaseModel):
    model_code: str
    usage: int


class DailyQuotaUsageResponse(BaseModel):
    date: str
    status: Literal["ok", "partial", "unavailable"]
    percent: float | None = None
    used: float | None = None
    segment_percent: float | None = None
    baseline_at: str | None = None
    updated_at: str | None = None
    reason: str | None = None
    estimated: bool = False
    reset: bool = False


class CycleModelUsageItem(BaseModel):
    model: str
    total_tokens: int


class CycleModelUsageResponse(BaseModel):
    cycle_start: str
    cycle_end: str
    models: list[CycleModelUsageItem] = []


class LimitResponse(BaseModel):
    duration: int
    time_unit: str
    limit: str
    used: str
    remaining: str
    reset_time: str | None = None
    usage_details: list[UsageDetailResponse] = []
    limit_type: str = ""
    # See LimitDetail.window_seconds: present only on limits whose bar shows
    # the time-progress tick.
    window_seconds: int | None = None
    daily_usage: DailyQuotaUsageResponse | None = None
    cycle_model_usage: CycleModelUsageResponse | None = None


class TokenUsageResponse(BaseModel):
    period: str
    total_tokens: int
    total_calls: int


class HistoryModelUsageResponse(BaseModel):
    model_name: str
    total_tokens: int
    total_calls: int | None = None
    tokens_usage: list[int]


class HistoryUsagePeriodResponse(BaseModel):
    period: str
    granularity: str
    x_time: list[str]
    tokens_usage: list[int]
    model_call_count: list[int]
    total_tokens: int
    total_calls: int
    models: list[HistoryModelUsageResponse]


class ModelStatResponse(BaseModel):
    model: str
    total_tokens: int
    requests: int


class UsageResponse(BaseModel):
    provider: str
    user_id: str | None = None
    membership_level: str | None = None
    limits: list[LimitResponse] = []
    balances: dict[str, str] = {}
    token_usage: list[TokenUsageResponse] = []
    history_usage: HistoryUsagePeriodResponse | None = None
    model_stats: list[ModelStatResponse] = []
    error: str | None = None



class AntigravityWindowPush(BaseModel):
    """One quota window of an Antigravity model group.

    ``group`` is the short family name shown on the card (e.g. "Claude",
    "Gemini"); ``utilization`` is the consumed percentage (0-100).
    """
    group: str = Field(min_length=1)
    window: Literal["5h", "weekly"]
    utilization: float
    resets_at: str | None = None


class AntigravityPushRequest(BaseModel):
    # Subscription tier display name, e.g. "Google AI Ultra".
    plan: str | None = None
    # Rendered in the given order, one bar per entry.
    windows: list[AntigravityWindowPush] = []
    # Error status reported by the agent (e.g. the CPA credential is dead).
    error: str | None = None

    @model_validator(mode="after")
    def _require_windows_or_error(self) -> "AntigravityPushRequest":
        if not (self.error or "").strip() and not self.windows:
            raise ValueError("windows must not be empty unless error is set")
        return self


class CursorPushRequest(BaseModel):
    membership: str
    billing_start: str
    billing_end: str
    autoPercentUsed: float | None = None
    apiPercentUsed: float | None = None


class MimoPushRequest(BaseModel):
    provider: str = "小米 MiMo Token Plan"
    user_id: str | None = None
    membership_level: str | None = None
    limits: list[LimitResponse] = []
    balances: dict[str, str] = {}


class ClaudeWindowPush(BaseModel):
    utilization: float
    resets_at: str | None = None


class ClaudePushRequest(BaseModel):
    seven_day: ClaudeWindowPush | None = None
    five_hour: ClaudeWindowPush | None = None
    # Model-scoped weekly window (e.g. Fable). Optional so pushers that predate
    # it still validate and produce the original two-window card.
    fable: ClaudeWindowPush | None = None
    # Error status reported by the local monitor (e.g. "需要重新登录" on 401).
    error: str | None = None

    @model_validator(mode="after")
    def _require_error_or_windows(self) -> "ClaudePushRequest":
        if self.error and self.error.strip():
            return self
        if self.five_hour is None and self.seven_day is None:
            raise ValueError("either error or usage windows (five_hour / seven_day) must be provided")
        return self


class GrokWindowPush(BaseModel):
    utilization: float
    resets_at: str


class GrokPushRequest(BaseModel):
    weekly: GrokWindowPush
    plan: str | None = None


class QianwenWindowPush(BaseModel):
    """One rolling usage window of 千问 Token Plan.

    Preferred path: used_percentage (0-100 consumed) + optional resets_at.
    Legacy absolute Credits (limit/used/remaining) still accepted for older agents.
    """
    used_percentage: float | None = None
    resets_at: str | None = None
    # Legacy absolute Credits — ignored when used_percentage is present.
    limit: float | None = None
    used: float | None = None
    remaining: float | None = None


class QianwenPushRequest(BaseModel):
    plan: str | None = None            # lite / standard / pro
    status: str | None = None          # e.g. VALID
    remaining_days: int | None = None
    auto_renew: bool | None = None
    expires_at: str | None = None      # 北京时间字符串
    five_hour: QianwenWindowPush | None = None
    seven_day: QianwenWindowPush | None = None


class UsagePoint(BaseModel):
    """One (date, model) token row submitted by an agent client.

    The five token categories are mutually exclusive and additive, matching
    tokscale's breakdown: total = input + output + cache_read + cache_write
    + reasoning. The cache/reasoning fields default to 0 so older agents
    that only send input/output still validate.
    """
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    model_id: str
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)


class UsageReportRequest(BaseModel):
    """POST /api/usage/report body.

    `source_id` is validated for presence (non-empty) in the route handler so
    a missing/empty id returns 400, distinct from pydantic's 422 for
    malformed JSON / field errors.

    `reported_at` is the agent's run date (UTC+8). Once the payload lands,
    all of this source's days before it are frozen against later writes; a
    payload without it (older agents) still respects existing frozen days
    but does not advance the freeze watermark.
    """
    source_id: str | None = None
    reported_at: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    agent_version: str | None = None
    tokscale_version: str | None = None
    agent_platform: str | None = None
    points: list[UsagePoint] = Field(default_factory=list)


class UsageDayModel(BaseModel):
    label: str
    raw_ids: list[str]
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    total: int


class UsageDay(BaseModel):
    date: str
    models: list[UsageDayModel]
    # True when this day has per-message `usage_event` rows for the included
    # sources (enables hourly drill-down / event list); legacy-only days are false.
    has_events: bool = False
    event_count: int = 0


class UsageModelSummary(BaseModel):
    label: str
    color: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    grand_total: int
    share_pct: float
    # USD equivalent value; None when none of the label's raw ids had a price.
    cost_usd: float | None = None
    # True when some token-bearing raw ids were unpriced (cost_usd then covers
    # only the priced portion).
    cost_partial: bool = False


class UsageTimeseriesSource(BaseModel):
    source_id: str
    label: str | None


class UsageEvent(BaseModel):
    """One per-message usage event submitted by an agent client.

    `ts_ms` is unix milliseconds UTC; when > 0 the server derives the UTC+8
    calendar day from it (any supplied `date` is ignored). `ts_ms == 0` has no
    timestamp and therefore requires `date`.

    Accepts both the server's snake_case names and the tokscale
    `events --json` camelCase names (the reporter forwards those verbatim).
    """
    model_config = ConfigDict(populate_by_name=True)

    event_key: str = Field(
        min_length=1, max_length=200,
        validation_alias=AliasChoices("event_key", "eventKey"),
    )
    ts_ms: int = Field(
        ge=0, validation_alias=AliasChoices("ts_ms", "timestamp"),
    )
    date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    client: str = ""
    model_id: str = Field(
        min_length=1, validation_alias=AliasChoices("model_id", "model"),
    )
    provider_id: str | None = Field(
        default=None, validation_alias=AliasChoices("provider_id", "provider"),
    )
    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId"),
    )
    input_tokens: int = Field(
        ge=0, validation_alias=AliasChoices("input_tokens", "input"),
    )
    output_tokens: int = Field(
        ge=0, validation_alias=AliasChoices("output_tokens", "output"),
    )
    cache_read_tokens: int = Field(
        default=0, ge=0,
        validation_alias=AliasChoices("cache_read_tokens", "cacheRead"),
    )
    cache_write_tokens: int = Field(
        default=0, ge=0,
        validation_alias=AliasChoices("cache_write_tokens", "cacheWrite"),
    )
    reasoning_tokens: int = Field(
        default=0, ge=0,
        validation_alias=AliasChoices("reasoning_tokens", "reasoning"),
    )
    message_count: int = Field(
        default=1, ge=0,
        validation_alias=AliasChoices("message_count", "messageCount"),
    )
    cost_usd: float | None = Field(
        default=None, validation_alias=AliasChoices("cost_usd", "cost"),
    )

    @model_validator(mode="before")
    @classmethod
    def _blank_date_is_none(cls, data):
        # tokscale emits `date: ""` when the event has no local day; treat an
        # empty string as absent (ts_ms > 0 derives the day anyway).
        if isinstance(data, dict) and data.get("date") == "":
            data = {**data, "date": None}
        return data

    @model_validator(mode="after")
    def _require_date_when_no_ts(self) -> "UsageEvent":
        if self.ts_ms == 0 and not self.date:
            raise ValueError("date is required when ts_ms is 0")
        return self


class UsageEventsRequest(BaseModel):
    """POST /api/usage/events body."""
    source_id: str | None = None
    events: list[UsageEvent] = Field(default_factory=list)
    agent_version: str | None = None
    tokscale_version: str | None = None
    agent_platform: str | None = None
    dry_run: bool = False
    batch_id: str | None = None


class UsageHourlyModel(BaseModel):
    label: str
    raw_ids: list[str]
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    total: int


class UsageHourBucket(BaseModel):
    hour: int
    total: int
    models: list[UsageHourlyModel]


class UsageHourlyResponse(BaseModel):
    date: str
    has_events: bool
    event_count: int
    hours: list[UsageHourBucket]


class UsageEventItem(BaseModel):
    event_key: str
    ts_ms: int
    time: str
    client: str
    model_id: str
    label: str
    source_id: str
    provider_id: str | None = None
    session_id: str | None = None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    total: int
    message_count: int
    cost_usd: float | None = None


class UsageEventListResponse(BaseModel):
    date: str
    total: int
    limit: int
    offset: int
    events: list[UsageEventItem]


class UsageTimeseriesResponse(BaseModel):
    range_days: int
    generated_at: str
    days: list[UsageDay]
    models: list[UsageModelSummary]
    all_models: list[UsageModelSummary] = []
    sources: list[UsageTimeseriesSource] = Field(default_factory=list)


class UsageEventCoverageDay(BaseModel):
    """One UTC+8 day of a source's legacy/event coverage.

    `origin` is ``legacy`` (only legacy daily rows), ``events`` (event-backed
    with no legacy history on the day), or ``mixed`` (events plus a live or
    archived legacy snapshot). Token sums come from the effective
    `usage_point` rows for the day.
    """
    date: str
    origin: Literal["legacy", "events", "mixed"]
    event_count: int = 0
    archived_rows: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0


class UsageEventCoverageSource(BaseModel):
    source_id: str
    label: str | None = None
    legacy_days: int = 0
    events_days: int = 0
    total_events: int = 0
    first_event_date: str | None = None
    last_event_date: str | None = None
    archived_rows: int = 0
    archived_days: int = 0
    frozen_before: str | None = None
    batch_count: int = 0
    last_batch_at: str | None = None
    last_batch_id: str | None = None


class UsageEventCoverageResponse(BaseModel):
    sources: list[UsageEventCoverageSource] = Field(default_factory=list)
    source_id: str | None = None
    days: list[UsageEventCoverageDay] = Field(default_factory=list)
