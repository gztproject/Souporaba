"""Official 15-minute shared energy, laid over the interval archive.

Moj Elektro publishes the energy allocated to the receiver per quarter hour,
labelled with the end of the quarter hour. It arrives hours to days late, so
it is never used for control: it corrects what the archive recorded, feeds
the share recommendation, and shows when the live feed disagrees with it.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import (
    MOJELEKTRO_SHARING_READING_TYPE,
    OFFICIAL_CHUNK_DAYS,
    OFFICIAL_COMPARE_DAYS,
    OFFICIAL_COMPARE_MAX_AGE_DAYS,
    OFFICIAL_DAY_DRIFT_RATIO,
    OFFICIAL_DRIFT_MIN_KWH,
    OFFICIAL_GIVE_UP_DAYS,
    OFFICIAL_REVISION_DAYS,
    OFFICIAL_STATE_DRIFT,
    OFFICIAL_STATE_OK,
    OFFICIAL_STATE_WAITING,
    OFFICIAL_WINDOW_DRIFT_RATIO,
)

if TYPE_CHECKING:
    from .archive import ArchiveInterval

QUARTER_HOUR = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class OfficialReading:
    """Energy shared in the quarter hour that ends at ``end`` (UTC)."""

    end: datetime
    kwh: float


def _parse_value(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", ".")
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < 0:
        return None
    return number


def parse_sharing_readings(payload: Any) -> list[OfficialReading]:
    """Turn the answer of ``GET /meter-readings`` into readings, oldest first.

    Raises ``ValueError`` for an answer that is not a readings document, so a
    wrong answer is never mistaken for "no data yet".
    """
    if not isinstance(payload, dict):
        raise ValueError("not a readings document")
    blocks = payload.get("intervalBlocks")
    if blocks is None:
        return []
    if not isinstance(blocks, list):
        raise ValueError("intervalBlocks is not a list")
    by_end: dict[datetime, float] = {}
    for block in blocks:
        if not isinstance(block, dict):
            continue
        reading_type = block.get("readingType")
        if reading_type and str(reading_type) != MOJELEKTRO_SHARING_READING_TYPE:
            continue
        for item in block.get("intervalReadings") or []:
            if not isinstance(item, dict):
                continue
            stamp = dt_util.parse_datetime(str(item.get("timestamp") or ""))
            kwh = _parse_value(item.get("value"))
            if stamp is None or kwh is None:
                continue
            by_end[dt_util.as_utc(stamp).replace(microsecond=0)] = kwh
    return [OfficialReading(end, by_end[end]) for end in sorted(by_end)]


def reading_day(reading_end: datetime) -> date:
    """Local day of the quarter hour that ends at ``reading_end``."""
    return dt_util.as_local(reading_end - QUARTER_HOUR).date()


def expected_readings(day: date) -> int:
    """Quarter hours in a local day: 96, or 92 and 100 when the clocks change."""
    start = dt_util.start_of_local_day(day)
    end = dt_util.start_of_local_day(day + timedelta(days=1))
    return round((dt_util.as_utc(end) - dt_util.as_utc(start)) / QUARTER_HOUR)


@dataclass(slots=True)
class OfficialDay:
    """What Moj Elektro has published for one local day so far."""

    kwh: float = 0.0
    readings: int = 0


@dataclass(slots=True)
class OfficialState:
    """Progress of the import; kept with the archive."""

    days: dict[str, OfficialDay] = field(default_factory=dict)
    # Per application: the last day that needs no further request.
    settled: dict[str, str] = field(default_factory=dict)
    newest_reading: datetime | None = None
    last_import: datetime | None = None
    # Age of the newest reading at the moment it was fetched.
    arrival_delay_hours: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "days": {
                day: [round(item.kwh, 6), item.readings]
                for day, item in sorted(self.days.items())
            },
            "settled": dict(self.settled),
            "newest_reading": (
                self.newest_reading.isoformat() if self.newest_reading else None
            ),
            "last_import": self.last_import.isoformat() if self.last_import else None,
            "arrival_delay_hours": self.arrival_delay_hours,
        }

    @classmethod
    def from_dict(cls, data: Any) -> OfficialState:
        state = cls()
        if not isinstance(data, dict):
            return state
        raw_days = data.get("days")
        if isinstance(raw_days, dict):
            for day, item in raw_days.items():
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    continue
                try:
                    date.fromisoformat(str(day))
                    state.days[str(day)] = OfficialDay(float(item[0]), int(item[1]))
                except (TypeError, ValueError):
                    continue
        raw_settled = data.get("settled")
        if isinstance(raw_settled, dict):
            for code, day in raw_settled.items():
                try:
                    date.fromisoformat(str(day))
                except ValueError:
                    continue
                state.settled[str(code)] = str(day)
        for key in ("newest_reading", "last_import"):
            parsed = dt_util.parse_datetime(str(data.get(key) or ""))
            if parsed is not None:
                setattr(state, key, dt_util.as_utc(parsed))
        delay = data.get("arrival_delay_hours")
        if isinstance(delay, (int, float)) and not isinstance(delay, bool):
            state.arrival_delay_hours = float(delay)
        return state

    def record(self, readings: Iterable[OfficialReading]) -> bool:
        """Note the day totals of one answer; True when anything changed."""
        fresh: dict[str, OfficialDay] = {}
        newest = self.newest_reading
        for reading in readings:
            bucket = fresh.setdefault(
                reading_day(reading.end).isoformat(), OfficialDay()
            )
            bucket.kwh += reading.kwh
            bucket.readings += 1
            if newest is None or reading.end > newest:
                newest = reading.end
        changed = newest != self.newest_reading
        self.newest_reading = newest
        for day, item in fresh.items():
            known = self.days.get(day)
            # An answer that covers less of a day than an earlier one (the
            # edge of a requested range) never replaces the fuller total.
            if known is not None and item.readings < known.readings:
                continue
            if (
                known is None
                or item.readings != known.readings
                or abs(item.kwh - known.kwh) > 1e-9
            ):
                self.days[day] = item
                changed = True
        return changed

    def prune(self, oldest: date) -> None:
        limit = oldest.isoformat()
        for day in [day for day in self.days if day < limit]:
            del self.days[day]

    def is_complete(self, day: date) -> bool:
        known = self.days.get(day.isoformat())
        return known is not None and known.readings >= expected_readings(day)

    def settled_through(self, code: int) -> date | None:
        raw = self.settled.get(str(code))
        return date.fromisoformat(raw) if raw else None

    def advance_settled(
        self, code: int, first_day: date, walked_through: date, today: date
    ) -> None:
        """Move the "no further request needed" mark as far as the data allows.

        A day is finished once it is complete and old enough that corrections
        are no longer expected, or so old that waiting for it is pointless.
        """
        settled = self.settled_through(code)
        day = first_day if settled is None else max(first_day, settled + timedelta(1))
        last: date | None = None
        while day <= walked_through:
            done = (
                self.is_complete(day)
                and day <= today - timedelta(days=OFFICIAL_REVISION_DAYS)
            ) or day < today - timedelta(days=OFFICIAL_GIVE_UP_DAYS)
            if not done:
                break
            last = day
            day += timedelta(days=1)
        if last is not None:
            self.settled[str(code)] = last.isoformat()


def plan_requests(
    first_day: date, last_day: date, chunk_days: int = OFFICIAL_CHUNK_DAYS
) -> list[tuple[date, date]]:
    """Split [first_day, last_day] into request ranges, both ends included."""
    ranges: list[tuple[date, date]] = []
    start = first_day
    while start <= last_day:
        end = min(start + timedelta(days=chunk_days - 1), last_day)
        ranges.append((start, end))
        start = end + timedelta(days=1)
    return ranges


def apply_official_readings(
    intervals: list[ArchiveInterval],
    readings: Iterable[OfficialReading],
    share_pct: float | None,
) -> int:
    """Write official values onto the archive rows they cover.

    ``intervals`` must be sorted by end, as the archive keeps them. A row
    longer than a quarter hour gets the sum of its quarter hours, and only
    when all of them are there. Returns the number of rows changed.
    """
    by_end = {reading.end: reading.kwh for reading in readings}
    if not by_end or not intervals:
        return 0
    first = min(by_end)
    last = max(by_end)
    ends = [
        dt_util.as_utc(row.interval_end).replace(microsecond=0) for row in intervals
    ]
    changed = 0
    for index in range(bisect_left(ends, first), len(intervals)):
        row = intervals[index]
        end = ends[index]
        start = dt_util.as_utc(row.interval_start).replace(microsecond=0)
        if start >= last:
            break
        steps, remainder = divmod(end - start, QUARTER_HOUR)
        if steps < 1 or remainder:
            continue
        parts = [by_end.get(start + QUARTER_HOUR * (step + 1)) for step in range(steps)]
        if any(part is None for part in parts):
            continue
        total = float(sum(part for part in parts if part is not None))
        if (
            row.official_shared_kwh is not None
            and abs(row.official_shared_kwh - total) < 1e-9
            and row.official_share_pct == share_pct
        ):
            continue
        row.official_shared_kwh = total
        row.official_share_pct = share_pct
        changed += 1
    return changed


@dataclass(frozen=True, slots=True)
class DayComparison:
    """Live feed against official data for one local day.

    Both sums cover the same intervals: those the integration settled and
    Moj Elektro has published.
    """

    day: date
    official_kwh: float
    measured_kwh: float
    intervals: int

    @property
    def difference_kwh(self) -> float:
        return self.measured_kwh - self.official_kwh

    @property
    def flagged(self) -> bool:
        return abs(self.difference_kwh) > max(
            OFFICIAL_DRIFT_MIN_KWH, OFFICIAL_DAY_DRIFT_RATIO * self.official_kwh
        )


def _difference_pct(measured: float, official: float) -> float | None:
    if official <= 0:
        return None
    return 100.0 * (measured - official) / official


@dataclass(frozen=True, slots=True)
class OfficialComparison:
    """How well the live feed agreed with the official data lately."""

    state: str
    days: tuple[DayComparison, ...] = ()
    # Official energy in the compared days that the integration never settled
    # (Home Assistant was down, or the interval was skipped).
    not_settled_kwh: float = 0.0
    # Everything in the archive that has an official value.
    archive_official_kwh: float = 0.0
    archive_measured_kwh: float = 0.0
    archive_intervals: int = 0

    @property
    def official_kwh(self) -> float:
        return sum(day.official_kwh for day in self.days)

    @property
    def measured_kwh(self) -> float:
        return sum(day.measured_kwh for day in self.days)

    @property
    def difference_kwh(self) -> float:
        return self.measured_kwh - self.official_kwh

    @property
    def difference_pct(self) -> float | None:
        if not self.days:
            return None
        return _difference_pct(self.measured_kwh, self.official_kwh)

    @property
    def flagged_days(self) -> tuple[DayComparison, ...]:
        return tuple(day for day in self.days if day.flagged)

    @property
    def worst_day(self) -> DayComparison | None:
        return max(self.days, key=lambda day: abs(day.difference_kwh), default=None)

    def to_attributes(self) -> dict[str, Any]:
        worst = self.worst_day
        archive_pct = _difference_pct(
            self.archive_measured_kwh, self.archive_official_kwh
        )
        pct = self.difference_pct
        return {
            "days_compared": len(self.days),
            "first_day": self.days[0].day.isoformat() if self.days else None,
            "last_day": self.days[-1].day.isoformat() if self.days else None,
            "official_kwh": round(self.official_kwh, 3),
            "measured_kwh": round(self.measured_kwh, 3),
            "difference_kwh": round(self.difference_kwh, 3),
            "difference_pct": None if pct is None else round(pct, 1),
            "days_out_of_line": [day.day.isoformat() for day in self.flagged_days],
            "worst_day": worst.day.isoformat() if worst else None,
            "worst_day_difference_kwh": (
                round(worst.difference_kwh, 3) if worst else None
            ),
            "official_not_settled_kwh": round(self.not_settled_kwh, 3),
            "archive_intervals_with_official": self.archive_intervals,
            "archive_official_kwh": round(self.archive_official_kwh, 3),
            "archive_measured_kwh": round(self.archive_measured_kwh, 3),
            "archive_difference_pct": (
                None if archive_pct is None else round(archive_pct, 1)
            ),
        }


def compare_with_official(
    intervals: list[ArchiveInterval],
    state: OfficialState,
    today: date,
) -> OfficialComparison:
    """Compare what the integration settled with what Moj Elektro published."""
    oldest = today - timedelta(days=OFFICIAL_COMPARE_MAX_AGE_DAYS)
    per_day: dict[date, list[float]] = {}
    archive_official = 0.0
    archive_measured = 0.0
    archive_intervals = 0
    for row in intervals:
        if row.official_shared_kwh is None:
            continue
        archive_official += row.official_shared_kwh
        archive_measured += row.shared_energy_kwh
        archive_intervals += 1
        day = dt_util.as_local(row.interval_start).date()
        if day < oldest:
            continue
        bucket = per_day.setdefault(day, [0.0, 0.0, 0.0])
        bucket[0] += row.official_shared_kwh
        bucket[1] += row.shared_energy_kwh
        bucket[2] += 1
    recent = sorted(per_day)[-OFFICIAL_COMPARE_DAYS:]
    days = tuple(
        DayComparison(day, per_day[day][0], per_day[day][1], int(per_day[day][2]))
        for day in recent
    )
    # Also a day in between on which nothing at all was settled.
    not_settled = 0.0
    if recent:
        first, last = recent[0].isoformat(), recent[-1].isoformat()
        for key, published in state.days.items():
            if first <= key <= last:
                matched = per_day.get(date.fromisoformat(key), [0.0])[0]
                not_settled += max(published.kwh - matched, 0.0)
    comparison = OfficialComparison(
        state=OFFICIAL_STATE_WAITING,
        days=days,
        not_settled_kwh=not_settled,
        archive_official_kwh=archive_official,
        archive_measured_kwh=archive_measured,
        archive_intervals=archive_intervals,
    )
    if not days:
        return comparison
    out_of_line = bool(comparison.flagged_days) or abs(comparison.difference_kwh) > max(
        OFFICIAL_DRIFT_MIN_KWH, OFFICIAL_WINDOW_DRIFT_RATIO * comparison.official_kwh
    )
    return OfficialComparison(
        state=OFFICIAL_STATE_DRIFT if out_of_line else OFFICIAL_STATE_OK,
        days=days,
        not_settled_kwh=not_settled,
        archive_official_kwh=archive_official,
        archive_measured_kwh=archive_measured,
        archive_intervals=archive_intervals,
    )
