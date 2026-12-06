"""Pure 5-field cron schedule matcher (minute, hour, dom, month, dow) with timezone support."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from lumora.admissions.subscriptions.errors import SubscriptionValidationError


def _parse_cron_part(part: str, *, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for token in part.split(","):
        token = token.strip()
        if not token:
            raise SubscriptionValidationError(f"Empty cron field segment in {part!r}")
        step = 1
        if "/" in token:
            base, step_str = token.split("/", 1)
            if not step_str.isdigit() or int(step_str) < 1:
                raise SubscriptionValidationError(f"Invalid cron step in {token!r}")
            step = int(step_str)
        else:
            base = token
        if base == "*":
            start, end = low, high
        elif "-" in base:
            s_str, e_str = base.split("-", 1)
            if not (s_str.isdigit() and e_str.isdigit()):
                raise SubscriptionValidationError(f"Invalid cron range in {token!r}")
            start, end = int(s_str), int(e_str)
        elif base.isdigit():
            start = end = int(base)
        else:
            raise SubscriptionValidationError(f"Invalid cron value in {token!r}")
        if start < low or end > high or start > end:
            raise SubscriptionValidationError(
                f"Cron value {token!r} out of bounds [{low}, {high}]"
            )
        values.update(range(start, end + 1, step))
    return values


class CronScheduleMatcher:
    """Pure 5-field cron schedule matcher (minute, hour, day-of-month, month, day-of-week)."""

    def __init__(self, expression: str, *, timezone: str = "UTC") -> None:
        fields = expression.strip().split()
        if len(fields) != 5:
            raise SubscriptionValidationError("Cron expression must contain exactly 5 fields")
        try:
            self._tz = ZoneInfo(timezone)
        except ZoneInfoNotFoundError as exc:
            raise SubscriptionValidationError(f"Unknown cron timezone {timezone!r}") from exc
        self._minutes = _parse_cron_part(fields[0], low=0, high=59)
        self._hours = _parse_cron_part(fields[1], low=0, high=23)
        self._doms = _parse_cron_part(fields[2], low=1, high=31)
        self._months = _parse_cron_part(fields[3], low=1, high=12)
        dows = _parse_cron_part(fields[4], low=0, high=7)
        self._dows = {0 if d == 7 else d for d in dows}

    def matches(self, epoch_ms: int) -> bool:
        dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=UTC).astimezone(self._tz)
        cron_dow = (dt.weekday() + 1) % 7
        return (
            dt.minute in self._minutes
            and dt.hour in self._hours
            and dt.day in self._doms
            and dt.month in self._months
            and cron_dow in self._dows
        )

    def tick_event_id(self, epoch_ms: int) -> str:
        minute_epoch_s = (epoch_ms // 60_000) * 60
        dt = datetime.fromtimestamp(minute_epoch_s, tz=UTC)
        return f"cron:{dt.strftime('%Y-%m-%dT%H:%MZ')}"
