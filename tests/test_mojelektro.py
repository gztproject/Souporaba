"""Tests for reading the registered share from Moj Elektro.

The sample answer has the shape of a real one (seven applications for one
giver and one receiver, one of them confirmed); every identifier is made up.
"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import replace
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
import pytest
import voluptuous as vol
from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.energy_sharing.const import (
    CONF_FIXED_ALLOCATION_PERCENTAGE,
    CONF_MOJELEKTRO_METERING_POINT,
    CONF_MOJELEKTRO_SYNC_PERCENTAGE,
    CONF_MOJELEKTRO_TOKEN,
    MOJELEKTRO_API_URL,
    MOJELEKTRO_STATE_AMBIGUOUS,
    MOJELEKTRO_STATE_AUTH_FAILED,
    MOJELEKTRO_STATE_CONFIRMED,
    MOJELEKTRO_STATE_ERROR,
    MOJELEKTRO_STATE_NO_AGREEMENT,
    OFFICIAL_STATES,
)
from custom_components.energy_sharing.diagnostics import (
    REDACTED,
    async_get_config_entry_diagnostics,
)
from custom_components.energy_sharing.mojelektro import (
    MojElektroAuthError,
    MojElektroClient,
    MojElektroError,
    agreements_overlap,
    parse_agreements,
    parse_early_termination,
    parse_sharing_point,
    resolve_registered_share,
)

LJ = ZoneInfo("Europe/Ljubljana")
TOKEN = "test-token-not-a-real-one"
LIST_URL = f"{MOJELEKTRO_API_URL}/souporaba"
GIVER = "9-000111"
RECEIVER = "9-000222"


def _application(
    code: int,
    status: str,
    start: str,
    end: str | None,
    share: float,
    *,
    giver: str = GIVER,
    receiver: str = RECEIVER,
) -> dict[str, Any]:
    return {
        "sifra": code,
        "datumVloge": "2026-07-05",
        "eiMmOddajnika": giver,
        "eiMmPrejemnika": receiver,
        "statusZahteve": status,
        "datumZacetka": start,
        "datumKonca": end,
        "delez": share,
    }


def _sample_list() -> list[dict[str, Any]]:
    """One confirmed quarter at 7%, then a November change that fell through."""
    return [
        _application(7775, "ZAVRNJENA", "2026-11-01", "2026-11-30", 15.0),
        _application(4045, "POTRJENA", "2026-08-01", "2026-10-31", 7.0),
        _application(4040, "ZAVRNJENA", "2026-08-01", "2026-10-31", 7.0),
        _application(4042, "ZAVRNJENA", "2026-08-01", "2026-10-31", 7.0),
    ]


@pytest.fixture(autouse=True)
def _ljubljana_default_timezone() -> Generator[None]:
    dt_util.set_default_time_zone(LJ)
    yield
    dt_util.set_default_time_zone(dt_util.UTC)


# ------------------------------------------------------------ pure rules


def test_share_in_force_is_the_confirmed_application_covering_the_day() -> None:
    agreements = parse_agreements(_sample_list())
    registered = resolve_registered_share(agreements, date(2026, 10, 15))
    assert registered.state == MOJELEKTRO_STATE_CONFIRMED
    assert registered.share_pct == pytest.approx(7.0)
    assert registered.agreement is not None
    assert registered.agreement.code == 4045
    # First and last day both count.
    for day in (date(2026, 8, 1), date(2026, 10, 31)):
        assert resolve_registered_share(agreements, day).share_pct == 7.0


def test_no_confirmed_application_in_force_means_zero() -> None:
    agreements = parse_agreements(_sample_list())
    # The November application was rejected, so nothing is in force after
    # 31 October even though an application for those dates exists.
    for day in (date(2026, 11, 1), date(2026, 11, 15), date(2026, 12, 24)):
        registered = resolve_registered_share(agreements, day)
        assert registered.state == MOJELEKTRO_STATE_NO_AGREEMENT
        assert registered.share_pct == 0.0
        assert registered.agreement is None
    assert resolve_registered_share(agreements, date(2026, 7, 31)).share_pct == 0.0


def test_new_share_arrives_as_a_new_application() -> None:
    agreements = parse_agreements(
        [
            _application(4045, "POTRJENA", "2026-08-01", "2026-10-31", 7.0),
            _application(2001, "POTRJENA", "2026-11-01", "2026-11-30", 15.0),
            _application(2002, "V_IZVAJANJU", "2026-12-01", None, 20.0),
        ]
    )
    october = resolve_registered_share(agreements, date(2026, 10, 31))
    assert october.share_pct == 7.0
    assert october.upcoming is not None
    assert (october.upcoming.code, october.upcoming.share_pct) == (2001, 15.0)
    november = resolve_registered_share(agreements, date(2026, 11, 1))
    assert november.share_pct == 15.0
    # An application still being processed is announced but not applied.
    assert november.upcoming is not None
    assert november.upcoming.code == 2002
    december = resolve_registered_share(agreements, date(2026, 12, 1))
    assert december.state == MOJELEKTRO_STATE_NO_AGREEMENT


def test_open_ended_application_stays_in_force() -> None:
    agreements = parse_agreements(
        [_application(3000, "POTRJENA", "2027-05-01", None, 25.0)]
    )
    assert resolve_registered_share(agreements, date(2028, 1, 1)).share_pct == 25.0


def test_several_applications_in_force_need_a_metering_point() -> None:
    agreements = parse_agreements(
        [
            _application(1, "POTRJENA", "2027-05-01", None, 25.0, giver="9-000111"),
            _application(2, "POTRJENA", "2027-05-01", None, 40.0, giver="9-000333"),
        ]
    )
    day = date(2027, 6, 1)
    unclear = resolve_registered_share(agreements, day)
    assert unclear.state == MOJELEKTRO_STATE_AMBIGUOUS
    assert unclear.share_pct is None
    assert [item.code for item in unclear.candidates] == [1, 2]
    # The last digits of either metering point are enough to pick one.
    picked = resolve_registered_share(agreements, day, "0333")
    assert picked.state == MOJELEKTRO_STATE_CONFIRMED
    assert picked.share_pct == 40.0
    assert resolve_registered_share(agreements, day, "9-000111").share_pct == 25.0
    assert resolve_registered_share(agreements, day, "0222").state == (
        MOJELEKTRO_STATE_AMBIGUOUS
    )
    assert resolve_registered_share(agreements, day, "999").share_pct == 0.0


def test_early_termination_ends_the_application() -> None:
    details = {
        "prejemnik": {"delez": 7, "datumPredcasnePrekinitve": "2026-09-20"},
        "oddajnik": {"datumPredcasnePrekinitve": "2026-09-25T00:00:00.000Z"},
    }
    assert parse_early_termination(details) == date(2026, 9, 20)
    assert parse_early_termination({"prejemnik": {"delez": 7}}) is None
    assert parse_early_termination(None) is None
    agreements = parse_agreements(_sample_list())
    ended = [
        replace(item, terminated_on=date(2026, 9, 20)) if item.code == 4045 else item
        for item in agreements
    ]
    assert resolve_registered_share(ended, date(2026, 9, 19)).share_pct == 7.0
    assert resolve_registered_share(ended, date(2026, 9, 20)).share_pct == 0.0


def test_overlap_counts_only_days_really_in_force() -> None:
    first, second = parse_agreements(
        [
            _application(3001, "POTRJENA", "2027-05-01", "2027-07-31", 20.0),
            _application(3002, "POTRJENA", "2027-06-16", "2027-08-31", 30.0),
        ]
    )
    assert agreements_overlap([first, second]) is True
    # Ended on 16 June: the last day in force is the 15th.
    ended = replace(first, terminated_on=date(2027, 6, 16))
    assert ended.last_day == date(2027, 6, 15)
    assert agreements_overlap([second, ended]) is False
    # One day later and they would share the 16th.
    assert agreements_overlap([replace(first, terminated_on=date(2027, 6, 17)), second])
    # Back to back is the normal monthly change of share.
    months = parse_agreements(
        [
            _application(1, "POTRJENA", "2027-05-01", "2027-05-31", 20.0),
            _application(2, "POTRJENA", "2027-06-01", None, 30.0),
        ]
    )
    assert agreements_overlap(months) is False
    assert agreements_overlap([replace(months[1], start=date(2027, 4, 1)), months[0]])


def test_sharing_point_comes_from_either_side_of_the_details() -> None:
    assert parse_sharing_point({"prejemnik": {"gsrnMtsPr": " 111 "}}) == "111"
    assert parse_sharing_point(
        {"prejemnik": {"delez": 7}, "oddajnik": {"gsrnMtsOdd": "222"}}
    ) == "222"
    assert parse_sharing_point({"prejemnik": {"gsrnMtsPr": ""}}) is None
    assert parse_sharing_point(["junk"]) is None


def test_unusable_entries_are_skipped_and_a_wrong_answer_is_an_error() -> None:
    agreements = parse_agreements(
        [
            "junk",
            {"statusZahteve": "POTRJENA"},
            _application(7, "POTRJENA", "not-a-date", None, 7.0),
            _application(8, "POTRJENA", "2026-08-01", None, 250.0),
            _application(9, "POTRJENA", "2026-08-01", None, 12.5),
        ]
    )
    assert [item.code for item in agreements] == [7, 8, 9]
    registered = resolve_registered_share(agreements, date(2026, 9, 1))
    # No start date and an impossible share are not applied.
    assert registered.agreement is not None
    assert registered.agreement.code == 9
    with pytest.raises(MojElektroError):
        parse_agreements({"error": "nope"})


# ---------------------------------------------------------------- client


async def test_client_sends_the_token_as_a_header_only(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(LIST_URL, json=_sample_list())
    client = MojElektroClient(async_get_clientsession(hass), TOKEN)
    agreements = await client.async_get_agreements()
    assert len(agreements) == 4
    method, url, _data, headers = aioclient_mock.mock_calls[0]
    assert method == "GET"
    assert TOKEN not in str(url)
    assert headers["X-API-TOKEN"] == TOKEN


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, MojElektroAuthError), (403, MojElektroAuthError), (500, MojElektroError)],
)
async def test_client_tells_a_refused_token_from_other_failures(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    error: type[Exception],
) -> None:
    aioclient_mock.get(LIST_URL, status=status, text="denied")
    client = MojElektroClient(async_get_clientsession(hass), TOKEN)
    with pytest.raises(error) as raised:
        await client.async_get_agreements()
    assert TOKEN not in str(raised.value)


async def test_client_reports_network_failures_without_details(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(LIST_URL, exc=aiohttp.ClientError(f"boom {TOKEN}"))
    client = MojElektroClient(async_get_clientsession(hass), TOKEN)
    with pytest.raises(MojElektroError) as raised:
        await client.async_get_agreements()
    assert not isinstance(raised.value, MojElektroAuthError)
    assert TOKEN not in str(raised.value)


# ------------------------------------------------- through the integration


def _linked(entry: MockConfigEntry, hass: HomeAssistant, **options: Any) -> None:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={**entry.options, CONF_MOJELEKTRO_TOKEN: TOKEN, **options},
    )


def _state(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> Any:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", "energy_sharing", f"{entry.entry_id}_{key}"
    )
    assert entity_id is not None, key
    return hass.states.get(entity_id)


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data.manager


@freeze_time(datetime(2026, 10, 15, 9, 0, tzinfo=LJ))
async def test_registered_share_becomes_the_allocation_percentage(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    entry = mock_config_entry_percentage_only
    aioclient_mock.get(LIST_URL, json=_sample_list())
    aioclient_mock.get(f"{LIST_URL}/4045", json={"prejemnik": {"delez": 7}})
    _linked(entry, hass, **{CONF_FIXED_ALLOCATION_PERCENTAGE: 12.0})

    manager = await _setup(hass, entry)

    assert manager.fixed_allocation_percentage == pytest.approx(7.0)
    assert entry.options[CONF_FIXED_ALLOCATION_PERCENTAGE] == pytest.approx(7.0)
    share = _state(hass, entry, "registered_share")
    assert float(share.state) == pytest.approx(7.0)
    assert share.attributes["agreement"] == 4045
    assert share.attributes["valid_to"] == "2026-10-31"
    assert share.attributes["days_left"] == 16
    assert _state(hass, entry, "mojelektro_status").state == (
        MOJELEKTRO_STATE_CONFIRMED
    )
    # Nothing that identifies the account reaches the state machine.
    for state in (share, _state(hass, entry, "mojelektro_status")):
        text = str(state.attributes)
        assert TOKEN not in text
        assert GIVER not in text
        assert RECEIVER not in text


@freeze_time(datetime(2026, 12, 24, 9, 0, tzinfo=LJ))
async def test_no_agreement_in_force_pauses_sharing(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    entry = mock_config_entry_percentage_only
    aioclient_mock.get(LIST_URL, json=_sample_list())
    # The finished agreement is looked up for its official 15-minute data.
    aioclient_mock.get(f"{LIST_URL}/4045", json={"prejemnik": {"delez": 7}})
    _linked(entry, hass, **{CONF_FIXED_ALLOCATION_PERCENTAGE: 7.0})

    manager = await _setup(hass, entry)

    assert manager.fixed_allocation_percentage == pytest.approx(0.0)
    assert manager.sharing_paused is True
    assert float(_state(hass, entry, "registered_share").state) == 0.0
    assert _state(hass, entry, "mojelektro_status").state == (
        MOJELEKTRO_STATE_NO_AGREEMENT
    )


@freeze_time(datetime(2026, 10, 15, 9, 0, tzinfo=LJ))
async def test_share_is_only_shown_when_sync_is_switched_off(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    entry = mock_config_entry_percentage_only
    aioclient_mock.get(LIST_URL, json=_sample_list())
    aioclient_mock.get(f"{LIST_URL}/4045", json={})
    _linked(
        entry,
        hass,
        **{
            CONF_FIXED_ALLOCATION_PERCENTAGE: 12.0,
            CONF_MOJELEKTRO_SYNC_PERCENTAGE: False,
        },
    )

    manager = await _setup(hass, entry)

    assert manager.fixed_allocation_percentage == pytest.approx(12.0)
    assert float(_state(hass, entry, "registered_share").state) == 7.0


@freeze_time(datetime(2026, 10, 15, 9, 0, tzinfo=LJ))
@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, MOJELEKTRO_STATE_AUTH_FAILED), (503, MOJELEKTRO_STATE_ERROR)],
)
async def test_failure_leaves_the_allocation_percentage_alone(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
    status: int,
    expected: str,
) -> None:
    entry = mock_config_entry_percentage_only
    aioclient_mock.get(LIST_URL, status=status, text="no")
    _linked(entry, hass, **{CONF_FIXED_ALLOCATION_PERCENTAGE: 12.0})

    manager = await _setup(hass, entry)

    assert manager.fixed_allocation_percentage == pytest.approx(12.0)
    assert _state(hass, entry, "mojelektro_status").state == expected
    assert _state(hass, entry, "registered_share").state == "unknown"
    manager.mojelektro.async_stop()


async def test_known_applications_still_end_on_their_date_when_offline(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    entry = mock_config_entry_percentage_only
    with freeze_time(datetime(2026, 10, 31, 18, 0, tzinfo=LJ)) as clock:
        aioclient_mock.get(LIST_URL, json=_sample_list())
        aioclient_mock.get(f"{LIST_URL}/4045", json={})
        _linked(entry, hass)
        manager = await _setup(hass, entry)
        assert manager.fixed_allocation_percentage == pytest.approx(7.0)

        # The API is down over midnight; the confirmed quarter ends anyway.
        aioclient_mock.clear_requests()
        aioclient_mock.get(LIST_URL, status=503, text="down")
        clock.move_to(datetime(2026, 11, 1, 0, 0, 40, tzinfo=LJ))
        await manager.mojelektro.async_refresh()
        await hass.async_block_till_done()

        assert manager.mojelektro.state == MOJELEKTRO_STATE_ERROR
        assert manager.fixed_allocation_percentage == pytest.approx(0.0)
        manager.mojelektro.async_stop()


@freeze_time(datetime(2026, 10, 15, 9, 0, tzinfo=LJ))
async def test_diagnostics_never_contain_the_token(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    entry = mock_config_entry_percentage_only
    aioclient_mock.get(LIST_URL, json=_sample_list())
    aioclient_mock.get(f"{LIST_URL}/4045", json={})
    _linked(entry, hass, **{CONF_MOJELEKTRO_METERING_POINT: "000111"})
    await _setup(hass, entry)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    text = str(diagnostics)
    assert TOKEN not in text
    assert "000111" not in text

    # Status, dates and counts are exported; the agreement number, the share
    # and every energy figure are not.
    link = diagnostics["runtime"]["mojelektro"]
    assert link["state"] == MOJELEKTRO_STATE_CONFIRMED
    assert link["valid_from"] == "2026-08-01"
    assert link["valid_to"] == "2026-10-31"
    assert link["agreement"] == REDACTED
    assert link["share"] == REDACTED
    assert "4045" not in text

    official = diagnostics["runtime"]["official_data"]
    assert official["state"] in OFFICIAL_STATES
    assert isinstance(official["days_published"], int)
    energy = {key: value for key, value in official.items() if key.endswith("_kwh")}
    assert energy
    assert all(value in (None, REDACTED) for value in energy.values())
    assert official["difference_pct"] in (None, REDACTED)


async def test_entry_without_a_token_makes_no_calls_and_has_no_sensors(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    setup_percentage_only: MockConfigEntry,
) -> None:
    entry = setup_percentage_only
    await hass.async_block_till_done(wait_background_tasks=True)
    assert aioclient_mock.call_count == 0
    registry = er.async_get(hass)
    for key in ("registered_share", "mojelektro_status"):
        assert (
            registry.async_get_entity_id(
                "sensor", "energy_sharing", f"{entry.entry_id}_{key}"
            )
            is None
        )


# ----------------------------------------------------------- options form


def _form_input(**extra: Any) -> dict[str, Any]:
    return {"name": "Energy Sharing", CONF_FIXED_ALLOCATION_PERCENTAGE: 7.0, **extra}


@freeze_time(datetime(2026, 10, 15, 9, 0, tzinfo=LJ))
async def test_options_form_checks_and_saves_a_new_token(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    setup_percentage_only: MockConfigEntry,
) -> None:
    entry = setup_percentage_only
    result = await hass.config_entries.options.async_init(entry.entry_id)
    # The token field never carries a default, saved token or not.
    token_markers = [
        marker
        for marker in result["data_schema"].schema
        if str(marker) == CONF_MOJELEKTRO_TOKEN
    ]
    assert len(token_markers) == 1
    assert token_markers[0].default is vol.UNDEFINED

    aioclient_mock.get(LIST_URL, status=401, text="no")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=_form_input(**{CONF_MOJELEKTRO_TOKEN: "wrong"})
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_MOJELEKTRO_TOKEN: "mojelektro_auth_failed"}

    aioclient_mock.clear_requests()
    aioclient_mock.get(LIST_URL, json=_sample_list())
    aioclient_mock.get(f"{LIST_URL}/4045", json={})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=_form_input(**{CONF_MOJELEKTRO_TOKEN: TOKEN})
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MOJELEKTRO_TOKEN] == TOKEN
    assert "mojelektro_remove_token" not in result["data"]

    # Linking reloads the entry, which creates the sensors and reads the share.
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(_state(hass, entry, "registered_share").state) == 7.0


@freeze_time(datetime(2026, 10, 15, 9, 0, tzinfo=LJ))
async def test_options_form_keeps_or_removes_the_saved_token(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry_percentage_only: MockConfigEntry,
) -> None:
    entry = mock_config_entry_percentage_only
    aioclient_mock.get(LIST_URL, json=_sample_list())
    aioclient_mock.get(f"{LIST_URL}/4045", json={})
    _linked(entry, hass)
    await _setup(hass, entry)
    calls_before = aioclient_mock.call_count

    # An empty field keeps the token, without asking the API again.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=_form_input()
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MOJELEKTRO_TOKEN] == TOKEN
    await hass.async_block_till_done(wait_background_tasks=True)
    assert aioclient_mock.call_count == calls_before

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=_form_input(mojelektro_remove_token=True)
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MOJELEKTRO_TOKEN] is None
    await hass.async_block_till_done(wait_background_tasks=True)
    # The percentage read earlier stays as it is.
    assert entry.options[CONF_FIXED_ALLOCATION_PERCENTAGE] == pytest.approx(7.0)
    assert entry.runtime_data.manager.mojelektro.configured is False
