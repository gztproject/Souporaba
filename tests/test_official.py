"""Tests for the official 15-minute shared energy laid over the archive."""

from __future__ import annotations

from collections.abc import Generator
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

from custom_components.energy_sharing.archive import (
    ArchiveInterval,
    append_archive_interval,
)
from custom_components.energy_sharing.const import (
    MOJELEKTRO_SHARING_READING_TYPE,
    OFFICIAL_STATE_DRIFT,
    OFFICIAL_STATE_OK,
    OFFICIAL_STATE_WAITING,
)
from custom_components.energy_sharing.export import (
    build_energy_rows,
    build_settlement_rows,
)
from custom_components.energy_sharing.official import (
    OfficialReading,
    OfficialState,
    apply_official_readings,
    compare_with_official,
    expected_readings,
    parse_sharing_readings,
    plan_requests,
    reading_day,
)
from custom_components.energy_sharing.recommend import recommend_next_month_share

LJ = ZoneInfo("Europe/Ljubljana")
QUARTER = timedelta(minutes=15)


@pytest.fixture(autouse=True)
def _ljubljana_default_timezone() -> Generator[None]:
    dt_util.set_default_time_zone(LJ)
    yield
    dt_util.set_default_time_zone(dt_util.UTC)


def _row(
    end: datetime,
    *,
    shared: float = 0.1,
    imported: float = 0.2,
    export: float | None = 1.0,
    minutes: int = 15,
) -> ArchiveInterval:
    start = end - timedelta(minutes=minutes)
    return ArchiveInterval(
        interval_id=f"{start.isoformat()}|{end.isoformat()}",
        interval_start=start,
        interval_end=end,
        provider_export_kwh=export,
        receiver_import_kwh=imported,
        shared_energy_kwh=shared,
        unused_shared_kwh=max(shared - imported, 0.0),
        used_shared_kwh=min(shared, imported),
        fixed_allocation_percentage=7.0,
        active_load_kwh=0.0,
    )


def _day_readings(day: date, kwh: float = 0.01) -> list[OfficialReading]:
    """A full local day, labelled the way Moj Elektro does: by interval end."""
    start = dt_util.start_of_local_day(day)
    return [
        OfficialReading(dt_util.as_utc(start) + QUARTER * (index + 1), kwh)
        for index in range(expected_readings(day))
    ]


def _day_rows(day: date, shared: float = 0.01, **kwargs: Any) -> list[ArchiveInterval]:
    return [
        _row(reading.end, shared=shared, **kwargs) for reading in _day_readings(day)
    ]


# ------------------------------------------------------------ the answer


def test_readings_are_read_as_the_service_sends_them() -> None:
    payload = {
        "usagePoint": "made-up",
        "messageCreated": "2026-12-24T14:00:00+01:00",
        "intervalBlocks": [
            {
                "readingType": MOJELEKTRO_SHARING_READING_TYPE,
                "intervalReadings": [
                    # Values are strings; the stamp is the end of the quarter.
                    {"timestamp": "2026-10-25T12:15:00+01:00", "value": "0.123"},
                    {"timestamp": "2026-10-25T12:00:00+01:00", "value": "0.050"},
                    {"timestamp": "2026-10-25T12:30:00+01:00", "value": "0,25"},
                    {"timestamp": "not a time", "value": "1.0"},
                    {"timestamp": "2026-10-25T12:45:00+01:00", "value": None},
                    {"timestamp": "2026-10-25T13:00:00+01:00", "value": "-1"},
                    "junk",
                ],
            },
            {
                # Another register must never be mistaken for shared energy.
                "readingType": "32.0.2.4.1.2.12.0.0.0.0.0.0.0.0.3.72.0",
                "intervalReadings": [
                    {"timestamp": "2026-10-25T12:15:00+01:00", "value": "9.9"}
                ],
            },
        ],
    }
    readings = parse_sharing_readings(payload)
    assert [reading.kwh for reading in readings] == [0.05, 0.123, 0.25]
    assert readings[0].end == datetime(2026, 10, 25, 11, 0, tzinfo=dt_util.UTC)
    assert parse_sharing_readings({"intervalBlocks": []}) == []
    for wrong in ([], "text", {"intervalBlocks": "x"}):
        with pytest.raises(ValueError):
            parse_sharing_readings(wrong)


def test_a_day_has_92_96_or_100_quarter_hours() -> None:
    assert expected_readings(date(2026, 10, 24)) == 96
    assert expected_readings(date(2026, 10, 25)) == 100  # clocks go back
    assert expected_readings(date(2026, 3, 29)) == 92  # clocks go forward
    # The week the real service was asked for: 676 readings.
    week = [date(2026, 10, 25) + timedelta(days=offset) for offset in range(7)]
    assert sum(expected_readings(day) for day in week) == 676


def test_the_reading_at_midnight_belongs_to_the_day_that_ended() -> None:
    assert reading_day(datetime(2026, 11, 1, 0, 0, tzinfo=LJ)) == date(2026, 10, 31)
    assert reading_day(datetime(2026, 10, 25, 0, 15, tzinfo=LJ)) == date(2026, 10, 25)


def test_request_ranges_cover_every_day_once() -> None:
    assert plan_requests(date(2026, 8, 1), date(2026, 8, 16)) == [
        (date(2026, 8, 1), date(2026, 8, 7)),
        (date(2026, 8, 8), date(2026, 8, 14)),
        (date(2026, 8, 15), date(2026, 8, 16)),
    ]
    assert plan_requests(date(2026, 8, 2), date(2026, 8, 1)) == []


# ------------------------------------------------------- onto the archive


def test_official_values_land_on_the_rows_they_cover() -> None:
    noon = datetime(2026, 10, 20, 12, 0, tzinfo=LJ)
    rows = [_row(noon + QUARTER * step, shared=0.1) for step in range(1, 5)]
    readings = [
        OfficialReading(dt_util.as_utc(noon + QUARTER), 0.11),
        OfficialReading(dt_util.as_utc(noon + QUARTER * 2), 0.12),
        # 12:45 not published yet.
        OfficialReading(dt_util.as_utc(noon + QUARTER * 4), 0.14),
    ]
    assert apply_official_readings(rows, readings, 7.0) == 3
    assert [row.official_shared_kwh for row in rows] == [0.11, 0.12, None, 0.14]
    assert rows[0].official_share_pct == 7.0
    # The measured value stays, so the two can be compared.
    assert rows[0].shared_energy_kwh == 0.1
    # Nothing to do the second time.
    assert apply_official_readings(rows, readings, 7.0) == 0
    # A corrected value replaces the earlier one.
    corrected = [OfficialReading(readings[0].end, 0.2)]
    assert apply_official_readings(rows, corrected, 7.0) == 1
    assert rows[0].official_shared_kwh == 0.2


def test_longer_intervals_need_all_their_quarter_hours() -> None:
    noon = datetime(2026, 10, 20, 12, 0, tzinfo=LJ)
    rows = [
        _row(noon + timedelta(minutes=30), minutes=30),
        _row(noon + timedelta(minutes=60), minutes=30),
        _row(noon + timedelta(minutes=65), minutes=5),
    ]
    readings = [
        OfficialReading(dt_util.as_utc(noon + QUARTER), 0.1),
        OfficialReading(dt_util.as_utc(noon + QUARTER * 2), 0.2),
        OfficialReading(dt_util.as_utc(noon + QUARTER * 3), 0.4),
    ]
    assert apply_official_readings(rows, readings, 7.0) == 1
    assert rows[0].official_shared_kwh == pytest.approx(0.3)
    assert rows[1].official_shared_kwh is None  # 13:00 is missing
    assert rows[2].official_shared_kwh is None  # shorter than the data


def test_official_values_correct_what_the_row_says() -> None:
    row = _row(
        datetime(2026, 10, 20, 12, 15, tzinfo=LJ),
        shared=0.0,
        imported=0.05,
        export=None,
    )
    # Without official data the row keeps its measured values.
    assert row.best_shared_kwh == 0.0
    assert row.best_provider_export_kwh is None
    row.official_shared_kwh = 0.07
    row.official_share_pct = 7.0
    assert row.best_shared_kwh == 0.07
    assert row.best_provider_export_kwh == pytest.approx(1.0)
    assert row.best_used_shared_kwh == pytest.approx(0.05)
    assert row.best_unused_shared_kwh == pytest.approx(0.02)
    # With the share unknown the export cannot be worked back.
    row.official_share_pct = 0.0
    assert row.best_provider_export_kwh is None


def test_archive_keeps_official_values_and_stays_compact() -> None:
    row = _row(datetime(2026, 10, 20, 12, 15, tzinfo=LJ))
    assert "official_shared_kwh" not in row.to_dict()
    row.official_shared_kwh = 0.07
    row.official_share_pct = 7.0
    restored = ArchiveInterval.from_dict(row.to_dict())
    assert restored is not None
    assert restored.official_shared_kwh == 0.07
    assert restored.official_share_pct == 7.0
    # Settling the same interval again keeps what Moj Elektro published.
    again = _row(datetime(2026, 10, 20, 12, 15, tzinfo=LJ), shared=0.3)
    rows = append_archive_interval([row], again)
    assert len(rows) == 1
    assert rows[0].shared_energy_kwh == 0.3
    assert rows[0].official_shared_kwh == 0.07


# ------------------------------------------------------ what to ask again


def test_day_totals_follow_late_and_corrected_data() -> None:
    state = OfficialState()
    day = date(2026, 10, 20)
    full = _day_readings(day, 0.01)
    assert state.record(full[:40]) is True
    assert state.days[day.isoformat()].readings == 40
    assert state.is_complete(day) is False
    # The rest of the day arrives later.
    assert state.record(full) is True
    assert state.is_complete(day) is True
    assert state.days[day.isoformat()].kwh == pytest.approx(0.96)
    assert state.newest_reading == full[-1].end
    # The edge of another request covers less of the day: the total stays.
    assert state.record(full[:4]) is False
    assert state.days[day.isoformat()].readings == 96
    # A corrected day replaces the total.
    assert state.record(_day_readings(day, 0.02)) is True
    assert state.days[day.isoformat()].kwh == pytest.approx(1.92)
    # Nothing new, nothing to save.
    assert state.record(_day_readings(day, 0.02)) is False

    restored = OfficialState.from_dict(state.to_dict())
    assert restored.days[day.isoformat()].readings == 96
    assert restored.newest_reading == state.newest_reading
    assert OfficialState.from_dict("junk").days == {}


def test_a_day_is_asked_for_until_complete_and_a_few_days_old() -> None:
    state = OfficialState()
    first = date(2026, 5, 1)
    today = date(2026, 5, 10)
    for offset in range(5):  # 1 to 5 May complete
        state.record(_day_readings(first + timedelta(days=offset)))
    state.record(_day_readings(date(2026, 5, 6))[:50])  # 6 May half there
    state.advance_settled(1, first, today, today)
    assert state.settled_through(1) == date(2026, 5, 5)

    # 6 May completes, 7 May is complete but could still be corrected.
    state.record(_day_readings(date(2026, 5, 6)))
    state.record(_day_readings(date(2026, 5, 7)))
    state.record(_day_readings(date(2026, 5, 8)))
    state.advance_settled(1, first, today, today)
    assert state.settled_through(1) == date(2026, 5, 7)  # today - 3 days

    # Never past what was actually asked for in this run.
    other = OfficialState()
    for offset in range(5):
        other.record(_day_readings(first + timedelta(days=offset)))
    other.advance_settled(2, first, date(2026, 5, 3), today)
    assert other.settled_through(2) == date(2026, 5, 3)


def test_a_gap_is_given_up_only_when_it_is_old() -> None:
    state = OfficialState()
    first = date(2026, 5, 1)
    state.record(_day_readings(date(2026, 5, 1)))
    state.record(_day_readings(date(2026, 5, 3)))  # 2 May never arrived
    state.advance_settled(1, first, date(2026, 5, 20), date(2026, 5, 20))
    assert state.settled_through(1) == date(2026, 5, 1)
    # Much later the hole is no longer worth a request.
    state.advance_settled(1, first, date(2026, 7, 1), date(2026, 7, 1))
    assert state.settled_through(1) == date(2026, 5, 16)  # today - 46 days


# ----------------------------------------------------------- comparison


def test_matching_days_are_fine_and_a_dead_feed_shows() -> None:
    today = date(2026, 5, 10)
    state = OfficialState()
    rows: list[ArchiveInterval] = []
    for offset in range(1, 6):
        day = today - timedelta(days=offset)
        readings = _day_readings(day, 0.02)
        state.record(readings)
        # The feed was dead on the day before yesterday: nothing measured.
        measured = 0.0 if offset == 2 else 0.0201
        day_rows = _day_rows(day, shared=measured)
        apply_official_readings(day_rows, readings, 7.0)
        rows.extend(day_rows)
    rows.sort(key=lambda row: row.interval_end)

    comparison = compare_with_official(rows, state, today)
    assert comparison.state == OFFICIAL_STATE_DRIFT
    assert [day.day for day in comparison.flagged_days] == [today - timedelta(days=2)]
    assert comparison.worst_day is not None
    assert comparison.worst_day.difference_kwh == pytest.approx(-1.92)
    attributes = comparison.to_attributes()
    assert attributes["days_compared"] == 5
    assert attributes["days_out_of_line"] == ["2026-05-08"]

    # Without the dead day the half-percent difference is nothing to report.
    healthy = [
        row
        for row in rows
        if dt_util.as_local(row.interval_start).date() != today - timedelta(days=2)
    ]
    comparison = compare_with_official(healthy, state, today)
    assert comparison.state == OFFICIAL_STATE_OK
    assert comparison.difference_pct == pytest.approx(0.5)
    # ...and the official energy of the day nothing was settled is reported.
    assert comparison.not_settled_kwh == pytest.approx(1.92)


def test_a_steady_error_shows_even_when_no_single_day_stands_out() -> None:
    today = date(2026, 5, 10)
    state = OfficialState()
    rows: list[ArchiveInterval] = []
    for offset in range(1, 8):
        day = today - timedelta(days=offset)
        readings = _day_readings(day, 0.02)
        state.record(readings)
        day_rows = _day_rows(day, shared=0.02 * 1.07)  # 7% too much, every day
        apply_official_readings(day_rows, readings, 7.0)
        rows.extend(day_rows)
    rows.sort(key=lambda row: row.interval_end)
    comparison = compare_with_official(rows, state, today)
    assert comparison.flagged_days == ()
    assert comparison.state == OFFICIAL_STATE_DRIFT
    assert comparison.difference_pct == pytest.approx(7.0)


def test_intervals_home_assistant_never_settled_are_counted_apart() -> None:
    today = date(2026, 5, 10)
    day = today - timedelta(days=1)
    state = OfficialState()
    readings = _day_readings(day, 0.02)
    state.record(readings)
    rows = _day_rows(day, shared=0.02)[:48]  # Home Assistant was down later
    apply_official_readings(rows, readings, 7.0)
    comparison = compare_with_official(rows, state, today)
    # Where both exist they agree...
    assert comparison.state == OFFICIAL_STATE_OK
    # ...and the other half of the day is reported, not hidden.
    assert comparison.not_settled_kwh == pytest.approx(0.96)


def test_old_data_does_not_pose_as_a_current_check() -> None:
    state = OfficialState()
    day = date(2026, 10, 30)
    readings = _day_readings(day, 0.02)
    state.record(readings)
    rows = _day_rows(day, shared=0.02)
    apply_official_readings(rows, readings, 7.0)
    assert compare_with_official(rows, state, date(2026, 11, 5)).state == (
        OFFICIAL_STATE_OK
    )
    winter = compare_with_official(rows, state, date(2026, 12, 24))
    assert winter.state == OFFICIAL_STATE_WAITING
    assert winter.difference_pct is None
    # The archive totals still tell how the old run compared.
    assert winter.archive_intervals == 96
    assert winter.to_attributes()["archive_difference_pct"] == pytest.approx(0.0)
    assert compare_with_official([], OfficialState(), day).state == (
        OFFICIAL_STATE_WAITING
    )


# ------------------------------------------- recommendation and export


def test_recommendation_works_from_official_data_when_the_feed_was_dead() -> None:
    now = datetime(2026, 5, 20, 12, 0, tzinfo=LJ)
    rows: list[ArchiveInterval] = []
    for offset in range(1, 6):
        day = now.date() - timedelta(days=offset)
        for reading in _day_readings(day):
            local = dt_util.as_local(reading.end)
            if not 10 <= local.hour < 16:
                continue
            # The giver's feed never arrived: no export, nothing shared.
            row = _row(reading.end, shared=0.0, imported=0.15, export=None)
            rows.append(row)
    blind = recommend_next_month_share(rows, now=now)
    assert blind.daylight_intervals == 0
    assert blind.conservative_pct is None

    # The same intervals once Moj Elektro has published them: 1 kWh of export
    # per quarter hour at a 7% share.
    for row in rows:
        row.official_shared_kwh = 0.07
        row.official_share_pct = 7.0
    informed = recommend_next_month_share(rows, now=now)
    assert informed.daylight_intervals == len(rows)
    assert informed.official_intervals == len(rows)
    assert informed.conservative_pct is not None
    assert informed.to_dict()["official_intervals"] == len(rows)


def test_export_pack_shows_official_beside_measured() -> None:
    row = _row(datetime(2026, 10, 20, 12, 15, tzinfo=LJ), shared=0.1)
    other = _row(datetime(2026, 10, 20, 12, 30, tzinfo=LJ), shared=0.1)
    row.official_shared_kwh = 0.09
    settlement = build_settlement_rows([row, other])
    assert settlement[0]["shared_energy_kwh"] == 0.1
    assert settlement[0]["official_shared_kwh"] == 0.09
    assert settlement[1]["official_shared_kwh"] == ""

    daily = {
        "2026-10-20": {"provider_export_kwh": 30.0, "shared_energy_kwh": 2.1},
        "2026-10-21": {"provider_export_kwh": 20.0, "shared_energy_kwh": 1.4},
    }
    energy = build_energy_rows(
        daily,
        datetime(2026, 10, 20, tzinfo=LJ),
        datetime(2026, 10, 22, tzinfo=LJ),
        official_daily={"2026-10-20": 2.05},
    )
    assert [item["official_shared_kwh"] for item in energy] == [2.05, ""]
    # Callers that pass no official data get the column empty.
    plain = build_energy_rows(
        daily, datetime(2026, 10, 20, tzinfo=LJ), datetime(2026, 10, 22, tzinfo=LJ)
    )
    assert plain[0]["official_shared_kwh"] == ""
