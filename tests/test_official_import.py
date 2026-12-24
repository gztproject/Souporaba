"""The official-data import, run through the integration against a fake service.

Every identifier is made up. The fake answers the way the real service did
when it was probed: whole local days, quarter hours labelled by their end,
values as strings.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.energy_sharing.archive import ArchiveInterval
from custom_components.energy_sharing.const import (
    ARCHIVE_STORAGE_KEY,
    CONF_FIXED_ALLOCATION_PERCENTAGE,
    CONF_MOJELEKTRO_TOKEN,
    MOJELEKTRO_API_URL,
    MOJELEKTRO_SHARING_READING_TYPE,
    MOJELEKTRO_STATE_AMBIGUOUS,
    MOJELEKTRO_STATE_CONFIRMED,
    OFFICIAL_MAX_REQUESTS_PER_RUN,
    OFFICIAL_STATE_DRIFT,
    OFFICIAL_STATE_OK,
    OFFICIAL_STATE_WAITING,
)
from custom_components.energy_sharing.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.energy_sharing.official import expected_readings

LJ = ZoneInfo("Europe/Ljubljana")
QUARTER = timedelta(minutes=15)
TOKEN = "test-token-not-a-real-one"
LIST_URL = f"{MOJELEKTRO_API_URL}/souporaba"
READINGS_URL = f"{MOJELEKTRO_API_URL}/meter-readings"
GIVER = "9-000111"
RECEIVER = "9-000222"
SHARING_POINT = "383111000000000001"


@pytest.fixture(autouse=True)
def _ljubljana_default_timezone() -> Generator[None]:
    dt_util.set_default_time_zone(LJ)
    yield
    dt_util.set_default_time_zone(dt_util.UTC)


def _application(
    code: int,
    status: str,
    start: str,
    end: str | None,
    share: float,
    *,
    giver: str = GIVER,
) -> dict[str, Any]:
    return {
        "sifra": code,
        "eiMmOddajnika": giver,
        "eiMmPrejemnika": RECEIVER,
        "statusZahteve": status,
        "datumZacetka": start,
        "datumKonca": end,
        "delez": share,
    }


def _details(share: int) -> dict[str, Any]:
    return {
        "prejemnik": {
            "delez": share,
            "gsrnMtsPr": SHARING_POINT,
            "kontaktEmail": "someone@example.invalid",
        },
        "oddajnik": {"gsrnMtsOdd": "383111000000000002"},
    }


class FakeReadings:
    """Answers ``GET /meter-readings`` with what has been "published" so far."""

    def __init__(self, kwh: float = 0.02) -> None:
        self.kwh = kwh
        # Nothing later than this has been published yet.
        self.published_until: datetime | None = None
        self.fail = False
        self.requests: list[tuple[str, str]] = []

    async def __call__(
        self, method: str, url: Any, _data: Any
    ) -> AiohttpClientMockResponse:
        query = url.query
        assert query["usagePoint"] == SHARING_POINT
        assert query["option"] == f"ReadingType={MOJELEKTRO_SHARING_READING_TYPE}"
        self.requests.append((query["startTime"], query["endTime"]))
        if self.fail:
            return AiohttpClientMockResponse(method, url, status=500)
        readings = []
        day = date.fromisoformat(query["startTime"])
        last = date.fromisoformat(query["endTime"])
        while day <= last:
            # In UTC: local arithmetic would skip the repeated hour in October.
            start = dt_util.as_utc(dt_util.start_of_local_day(day))
            for index in range(expected_readings(day)):
                end = start + QUARTER * (index + 1)
                if self.published_until is not None and end > self.published_until:
                    break
                readings.append(
                    {
                        "timestamp": dt_util.as_local(end).isoformat(),
                        "value": f"{self.kwh:.3f}",
                    }
                )
            day += timedelta(days=1)
        blocks = (
            [
                {
                    "readingType": MOJELEKTRO_SHARING_READING_TYPE,
                    "intervalReadings": readings,
                }
            ]
            if readings
            else []
        )
        return AiohttpClientMockResponse(
            method, url, json={"usagePoint": SHARING_POINT, "intervalBlocks": blocks}
        )


def _rows(day: date, shared: Callable[[datetime], float] | float) -> list[dict]:
    """A settled local day as the archive stores it."""
    start = dt_util.as_utc(dt_util.start_of_local_day(day))
    rows = []
    for index in range(expected_readings(day)):
        begin = dt_util.as_local(start + QUARTER * index)
        end = dt_util.as_local(start + QUARTER * (index + 1))
        value = shared(end) if callable(shared) else shared
        rows.append(
            ArchiveInterval(
                interval_id=f"{begin.isoformat()}|{end.isoformat()}",
                interval_start=begin,
                interval_end=end,
                provider_export_kwh=None,
                receiver_import_kwh=0.1,
                shared_energy_kwh=value,
                unused_shared_kwh=0.0,
                used_shared_kwh=min(value, 0.1),
                fixed_allocation_percentage=7.0,
                active_load_kwh=0.0,
            ).to_dict()
        )
    return rows


def _seed_archive(
    hass_storage: dict[str, Any], entry: MockConfigEntry, rows: list[dict]
) -> str:
    key = f"{ARCHIVE_STORAGE_KEY}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {"version": 1, "intervals": rows},
    }
    return key


def _linked(entry: MockConfigEntry, hass: HomeAssistant, **options: Any) -> None:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={**entry.options, CONF_MOJELEKTRO_TOKEN: TOKEN, **options},
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data.manager


def _state(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> Any:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", "energy_sharing", f"{entry.entry_id}_{key}"
    )
    assert entity_id is not None, key
    return hass.states.get(entity_id)


def _official_by_day(manager: Any) -> dict[date, int]:
    counts: dict[date, int] = {}
    for row in manager.archive.intervals:
        if row.official_shared_kwh is not None:
            day = dt_util.as_local(row.interval_start).date()
            counts[day] = counts.get(day, 0) + 1
    return counts


@freeze_time(datetime(2026, 12, 24, 9, 0, tzinfo=LJ))
async def test_first_run_brings_in_a_finished_agreement(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    """Installed in winter: the autumn run gets its official figures."""
    entry = mock_config_entry_percentage_only
    fake = FakeReadings(kwh=0.02)
    aioclient_mock.get(
        LIST_URL,
        json=[
            _application(7775, "ZAVRNJENA", "2026-11-01", "2026-11-30", 15.0),
            _application(4045, "POTRJENA", "2026-08-01", "2026-10-31", 7.0),
        ],
    )
    aioclient_mock.get(f"{LIST_URL}/4045", json=_details(7))
    aioclient_mock.get(READINGS_URL, side_effect=fake)
    key = _seed_archive(
        hass_storage,
        entry,
        _rows(date(2026, 10, 25), 0.021) + _rows(date(2026, 10, 30), 0.021),
    )
    _linked(entry, hass, **{CONF_FIXED_ALLOCATION_PERCENTAGE: 7.0})

    manager = await _setup(hass, entry)

    # 92 days in weekly requests, each day asked for exactly once.
    assert fake.requests[0] == ("2026-08-01", "2026-08-07")
    assert fake.requests[-1] == ("2026-10-31", "2026-10-31")
    assert len(fake.requests) == 14
    # Every settled interval got its official value, the long day included.
    assert _official_by_day(manager) == {
        date(2026, 10, 25): 100,
        date(2026, 10, 30): 96,
    }
    row = manager.archive.intervals[0]
    assert row.official_shared_kwh == pytest.approx(0.02)
    assert row.official_share_pct == pytest.approx(7.0)
    assert row.shared_energy_kwh == pytest.approx(0.021)  # measured value kept
    # Saved, with the mark that nothing of this agreement needs asking again.
    stored = hass_storage[key]["data"]
    assert stored["official"]["settled"] == {"4045": "2026-10-31"}
    assert stored["official"]["days"]["2026-10-25"] == [pytest.approx(2.0), 100]
    assert "official_shared_kwh" in stored["intervals"][0]

    # Two months old: no current check, but the old run's totals are shown.
    check = _state(hass, entry, "official_data_check")
    assert check.state == OFFICIAL_STATE_WAITING
    assert check.attributes["archive_intervals_with_official"] == 196
    assert check.attributes["archive_difference_pct"] == pytest.approx(5.0)
    assert check.attributes["days_published"] == 92
    assert "data_delay_hours" not in check.attributes  # nothing in force
    assert _state(hass, entry, "official_shared_difference").state == "unknown"
    newest = _state(hass, entry, "official_newest_reading")
    assert dt_util.parse_datetime(newest.state) == datetime(
        2026, 10, 31, 23, 0, tzinfo=dt_util.UTC
    )
    # No agreement in force today, so sharing is paused as before.
    assert manager.fixed_allocation_percentage == pytest.approx(0.0)

    # The next check has nothing left to ask for.
    await manager.mojelektro.async_refresh()
    assert len(fake.requests) == 14

    # Neither the token nor a metering point reaches states or diagnostics.
    diagnostics = str(await async_get_config_entry_diagnostics(hass, entry))
    for text in (str(check.attributes), diagnostics):
        assert TOKEN not in text
        assert SHARING_POINT not in text
        assert "example.invalid" not in text
    for call in aioclient_mock.mock_calls:
        assert TOKEN not in str(call[1])
        assert call[3]["X-API-TOKEN"] == TOKEN


@freeze_time(datetime(2027, 5, 20, 9, 0, tzinfo=LJ))
async def test_late_data_is_asked_for_again_until_it_is_there(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    """Official data runs days behind; the import must not assume otherwise."""
    entry = mock_config_entry_percentage_only
    fake = FakeReadings(kwh=0.02)
    # Published up to noon three days ago.
    fake.published_until = datetime(2027, 5, 17, 12, 0, tzinfo=LJ)
    aioclient_mock.get(
        LIST_URL,
        json=[_application(3001, "POTRJENA", "2027-05-01", "2027-07-31", 20.0)],
    )
    aioclient_mock.get(f"{LIST_URL}/3001", json=_details(20))
    aioclient_mock.get(READINGS_URL, side_effect=fake)
    rows: list[dict] = []
    for day in (16, 17, 18, 19):
        rows += _rows(date(2027, 5, day), 0.02)
    _seed_archive(hass_storage, entry, rows)
    _linked(entry, hass)

    manager = await _setup(hass, entry)

    assert manager.fixed_allocation_percentage == pytest.approx(20.0)
    assert fake.requests == [
        ("2027-05-01", "2027-05-07"),
        ("2027-05-08", "2027-05-14"),
        ("2027-05-15", "2027-05-20"),
    ]
    assert _official_by_day(manager) == {date(2027, 5, 16): 96, date(2027, 5, 17): 48}
    official = manager.archive.official
    # Complete days are done; the half day and everything after it are not.
    assert official.settled == {"3001": "2027-05-16"}
    check = _state(hass, entry, "official_data_check")
    assert check.state == OFFICIAL_STATE_OK
    assert check.attributes["days_compared"] == 2
    assert check.attributes["data_delay_hours"] == pytest.approx(69.0)
    assert float(_state(hass, entry, "official_shared_difference").state) == 0.0
    assert check.attributes["official_not_settled_kwh"] == pytest.approx(0.0)

    # Nothing new has been published: the same days are simply asked again.
    fake.requests.clear()
    await manager.mojelektro.async_refresh()
    assert fake.requests == [("2027-05-17", "2027-05-20")]
    assert _official_by_day(manager)[date(2027, 5, 17)] == 48

    # Later the rest arrives, and a correction for the 17th with it.
    fake.published_until = datetime(2027, 5, 19, 6, 0, tzinfo=LJ)
    fake.kwh = 0.03
    fake.requests.clear()
    await manager.mojelektro.async_refresh()
    await hass.async_block_till_done()
    assert fake.requests == [("2027-05-17", "2027-05-20")]
    assert _official_by_day(manager) == {
        date(2027, 5, 16): 96,
        date(2027, 5, 17): 96,
        date(2027, 5, 18): 96,
        date(2027, 5, 19): 24,
    }
    # 17 May is complete and three days old, so it is finished now.
    assert official.settled == {"3001": "2027-05-17"}
    # The feed said 0.02 per quarter hour, Moj Elektro now says 0.03.
    check = _state(hass, entry, "official_data_check")
    assert check.state == OFFICIAL_STATE_DRIFT
    assert check.attributes["days_out_of_line"] == [
        "2027-05-17",
        "2027-05-18",
        "2027-05-19",
    ]
    assert float(_state(hass, entry, "official_shared_difference").state) < -20
    # The share recommendation now rests on official export figures.
    recommendation = manager.get_recommendation()
    assert recommendation is not None
    assert recommendation.official_intervals > 0


@freeze_time(datetime(2026, 12, 24, 9, 0, tzinfo=LJ))
async def test_a_long_history_is_fetched_in_instalments(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    entry = mock_config_entry_percentage_only
    fake = FakeReadings()
    aioclient_mock.get(
        LIST_URL, json=[_application(900, "POTRJENA", "2026-01-01", None, 10.0)]
    )
    aioclient_mock.get(f"{LIST_URL}/900", json=_details(10))
    aioclient_mock.get(READINGS_URL, side_effect=fake)
    _linked(entry, hass)

    manager = await _setup(hass, entry)

    assert len(fake.requests) == OFFICIAL_MAX_REQUESTS_PER_RUN
    assert fake.requests[0][0] == "2026-01-01"
    assert fake.requests[-1][1] == "2026-04-22"
    assert manager.archive.official.settled == {"900": "2026-04-22"}
    # The rest is picked up shortly, not left for the next regular check.
    assert manager.mojelektro._unsub_retry is not None

    fake.requests.clear()
    await manager.mojelektro.async_refresh()
    assert fake.requests[0][0] == "2026-04-23"
    assert len(fake.requests) == OFFICIAL_MAX_REQUESTS_PER_RUN
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@freeze_time(datetime(2027, 5, 20, 9, 0, tzinfo=LJ))
async def test_unreadable_data_never_touches_the_share(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    entry = mock_config_entry_percentage_only
    fake = FakeReadings()
    fake.fail = True
    aioclient_mock.get(
        LIST_URL,
        json=[_application(3001, "POTRJENA", "2027-05-01", "2027-07-31", 20.0)],
    )
    aioclient_mock.get(f"{LIST_URL}/3001", json=_details(20))
    aioclient_mock.get(READINGS_URL, side_effect=fake)
    _seed_archive(hass_storage, entry, _rows(date(2027, 5, 16), 0.02))
    _linked(entry, hass)

    manager = await _setup(hass, entry)

    # The agreement itself was read, so the share is applied as usual.
    assert manager.fixed_allocation_percentage == pytest.approx(20.0)
    assert _state(hass, entry, "mojelektro_status").state == MOJELEKTRO_STATE_CONFIRMED
    check = _state(hass, entry, "official_data_check")
    assert check.state == OFFICIAL_STATE_WAITING
    assert check.attributes["import_note"] == "error"
    assert len(fake.requests) == 1  # no hammering after the first failure
    assert manager.archive.official.settled == {}

    # Next check, service back: everything is fetched from the start.
    fake.fail = False
    fake.requests.clear()
    await manager.mojelektro.async_refresh()
    await hass.async_block_till_done()
    assert fake.requests[0] == ("2027-05-01", "2027-05-07")
    assert _official_by_day(manager) == {date(2027, 5, 16): 96}
    check = _state(hass, entry, "official_data_check")
    assert check.state == OFFICIAL_STATE_OK
    assert check.attributes["import_note"] is None


@freeze_time(datetime(2027, 5, 20, 9, 0, tzinfo=LJ))
async def test_two_givers_at_once_are_not_mixed_into_one_archive(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    entry = mock_config_entry_percentage_only
    fake = FakeReadings()
    aioclient_mock.get(
        LIST_URL,
        json=[
            _application(3001, "POTRJENA", "2027-05-01", "2027-07-31", 20.0),
            _application(
                3002, "POTRJENA", "2027-05-10", "2027-07-31", 5.0, giver="9-000333"
            ),
        ],
    )
    aioclient_mock.get(f"{LIST_URL}/3001", json=_details(20))
    aioclient_mock.get(f"{LIST_URL}/3002", json=_details(5))
    aioclient_mock.get(READINGS_URL, side_effect=fake)
    _linked(entry, hass)

    await _setup(hass, entry)

    assert _state(hass, entry, "mojelektro_status").state == MOJELEKTRO_STATE_AMBIGUOUS
    assert fake.requests == []
    check = _state(hass, entry, "official_data_check")
    assert check.attributes["import_note"] == "several_agreements"


@freeze_time(datetime(2027, 6, 5, 9, 0, tzinfo=LJ))
async def test_a_share_change_keeps_each_month_with_its_own_share(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    """A new share is a new application on the same sharing point."""
    entry = mock_config_entry_percentage_only
    fake = FakeReadings()
    aioclient_mock.get(
        LIST_URL,
        json=[
            _application(3001, "POTRJENA", "2027-05-01", "2027-05-31", 20.0),
            _application(3002, "POTRJENA", "2027-06-01", "2027-06-30", 30.0),
        ],
    )
    aioclient_mock.get(f"{LIST_URL}/3001", json=_details(20))
    aioclient_mock.get(f"{LIST_URL}/3002", json=_details(30))
    aioclient_mock.get(READINGS_URL, side_effect=fake)
    _seed_archive(
        hass_storage,
        entry,
        _rows(date(2027, 5, 31), 0.02) + _rows(date(2027, 6, 1), 0.02),
    )
    _linked(entry, hass)

    manager = await _setup(hass, entry)

    assert manager.fixed_allocation_percentage == pytest.approx(30.0)
    shares = {
        dt_util.as_local(row.interval_start).date(): row.official_share_pct
        for row in manager.archive.intervals
    }
    assert shares == {date(2027, 5, 31): 20.0, date(2027, 6, 1): 30.0}
    # The export worked back from the allocation follows the share of its day.
    may, june = manager.archive.intervals[0], manager.archive.intervals[-1]
    assert may.best_provider_export_kwh == pytest.approx(0.1)
    assert june.best_provider_export_kwh == pytest.approx(0.02 / 0.3)


@freeze_time(datetime(2027, 7, 5, 9, 0, tzinfo=LJ))
async def test_an_agreement_ended_early_makes_room_for_its_successor(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    """On paper both are in force; only the details say the first one ended."""
    entry = mock_config_entry_percentage_only
    fake = FakeReadings()
    aioclient_mock.get(
        LIST_URL,
        json=[
            _application(3001, "POTRJENA", "2027-05-01", "2027-07-31", 20.0),
            _application(3002, "POTRJENA", "2027-06-16", "2027-08-31", 30.0),
        ],
    )
    ended = _details(20)
    ended["oddajnik"]["datumPredcasnePrekinitve"] = "2027-06-16T00:00:00Z"
    aioclient_mock.get(f"{LIST_URL}/3001", json=ended)
    aioclient_mock.get(f"{LIST_URL}/3002", json=_details(30))
    aioclient_mock.get(READINGS_URL, side_effect=fake)
    _seed_archive(
        hass_storage,
        entry,
        _rows(date(2027, 6, 15), 0.02) + _rows(date(2027, 6, 16), 0.02),
    )
    _linked(entry, hass)

    manager = await _setup(hass, entry)

    assert _state(hass, entry, "mojelektro_status").state == MOJELEKTRO_STATE_CONFIRMED
    assert manager.fixed_allocation_percentage == pytest.approx(30.0)
    # Each day is asked for under the application that covered it.
    assert ("2027-06-12", "2027-06-15") in fake.requests
    assert ("2027-06-16", "2027-06-22") in fake.requests
    shares = {
        dt_util.as_local(row.interval_start).date(): row.official_share_pct
        for row in manager.archive.intervals
    }
    assert shares == {date(2027, 6, 15): 20.0, date(2027, 6, 16): 30.0}
    check = _state(hass, entry, "official_data_check")
    assert check.attributes["import_note"] is None
