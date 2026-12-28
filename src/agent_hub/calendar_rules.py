"""Calendar slot rules for weekly and daily timezone-aware schedules."""

from datetime import date, datetime, time, timedelta, timezone
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = ["latest_daily_slot", "latest_slot"]

_HHMM_RE = re.compile(r"([0-9]{2}):([0-9]{2})")
_DAY = timedelta(days=1)
_WEEK = timedelta(days=7)


def _parse_at(at: str) -> time:
    if not isinstance(at, str):
        raise ValueError("at must be a string in HH:MM format")
    match = _HHMM_RE.fullmatch(at)
    if match is None:
        raise ValueError(f"at must strictly match HH:MM: {at!r}")
    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"at out of range: {at!r}")
    return time(hour, minute)


def _resolve_zone(zone: str) -> ZoneInfo:
    if not isinstance(zone, str) or not zone:
        raise ValueError("zone must be a non-empty IANA timezone name")
    try:
        return ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(f"invalid timezone: {zone!r}") from exc


def _resolve_local_slot(
    day: date, slot_time: time, tz: ZoneInfo
) -> tuple[datetime, datetime] | None:
    """Return (local_dt, utc_dt) for the first occurrence of (day, slot_time), or None if skipped."""
    candidate = datetime.combine(day, slot_time, tzinfo=tz)  # fold=0
    try:
        utc_dt = candidate.astimezone(timezone.utc)
        roundtrip = utc_dt.astimezone(tz)
    except OverflowError:
        return None
    if roundtrip.replace(tzinfo=None) != candidate.replace(tzinfo=None) or roundtrip.fold != 0:
        return None
    return roundtrip, utc_dt


def _resolve_inputs(
    now: datetime, at: str, zone: str
) -> tuple[time, ZoneInfo, datetime, datetime]:
    if not isinstance(now, datetime) or now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise ValueError("now must be a timezone-aware datetime")
    slot_time = _parse_at(at)
    tz = _resolve_zone(zone)

    try:
        now_utc = now.astimezone(timezone.utc)
        local_now = now_utc.astimezone(tz)
    except OverflowError as exc:
        raise ValueError("now is out of representable range for zone") from exc

    return slot_time, tz, now_utc, local_now


def _find_latest_slot(
    now_utc: datetime,
    start_day: date,
    step: timedelta,
    slot_time: time,
    tz: ZoneInfo,
) -> datetime:
    min_step_date = date.min + step
    day = start_day
    while True:
        resolved = _resolve_local_slot(day, slot_time, tz)
        if resolved is not None:
            candidate, candidate_utc = resolved
            if candidate_utc <= now_utc:
                return candidate
        if day < min_step_date:
            raise ValueError("no valid slot within supported date range")
        day -= step


def latest_slot(now: datetime, weekday: int, at: str, zone: str) -> datetime:
    """Return the latest weekly wall-clock slot in ``zone`` not after ``now``.

    - ``now`` must be a timezone-aware ``datetime``.
    - ``weekday`` is an ISO weekday (1=Monday .. 7=Sunday).
    - ``at`` must strictly match ``HH:MM`` (00:00..23:59).
    - ``zone`` is resolved via ``zoneinfo.ZoneInfo``.
    - Non-existent DST spring-forward times are skipped to an earlier week.
    - Ambiguous DST fall-back times resolve to their first occurrence (``fold=0``).
    """
    if isinstance(weekday, bool) or not isinstance(weekday, int) or not 1 <= weekday <= 7:
        raise ValueError(f"weekday must be an ISO integer 1..7: {weekday!r}")
    slot_time, tz, now_utc, local_now = _resolve_inputs(now, at, zone)

    # Start up to one day ahead to catch midnight fall-back slots whose first
    # occurrence already elapsed before local_now's wall date.
    anchor = local_now.date() + _DAY if local_now.date() < date.max else date.max
    start_day = anchor - timedelta(days=(anchor.isoweekday() - weekday) % 7)
    return _find_latest_slot(now_utc, start_day, _WEEK, slot_time, tz)


def latest_daily_slot(now: datetime, at: str, zone: str) -> datetime:
    """Return the latest daily wall-clock slot in ``zone`` not after ``now``.

    - ``now`` must be a timezone-aware ``datetime``.
    - ``at`` must strictly match ``HH:MM`` (00:00..23:59).
    - ``zone`` is resolved via ``zoneinfo.ZoneInfo``.
    - Non-existent DST spring-forward times are skipped to an earlier day.
    - Ambiguous DST fall-back times resolve to their first occurrence (``fold=0``).
    """
    slot_time, tz, now_utc, local_now = _resolve_inputs(now, at, zone)

    # Start up to one day ahead to catch midnight fall-back slots whose first
    # occurrence already elapsed before local_now's wall date.
    start_day = local_now.date() + _DAY if local_now.date() < date.max else date.max
    return _find_latest_slot(now_utc, start_day, _DAY, slot_time, tz)
