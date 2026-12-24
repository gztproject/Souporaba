"""Moj Elektro: the energy-sharing agreements registered with the grid operator.

The contractual share is entered in the Moj Elektro portal. Reading it from
there removes the one number that otherwise has to be kept in step by hand.
The same service publishes, some hours to days late, the energy that was
actually allocated per quarter hour; that is imported into the archive.

API reference: https://docs.informatika.si/mojelektro/api/
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_change
from homeassistant.util import dt as dt_util

from .const import (
    ARCHIVE_RETENTION_DAYS,
    CONF_MOJELEKTRO_METERING_POINT,
    CONF_MOJELEKTRO_SYNC_PERCENTAGE,
    CONF_MOJELEKTRO_TOKEN,
    DEFAULT_MOJELEKTRO_SYNC_PERCENTAGE,
    MOJELEKTRO_API_URL,
    MOJELEKTRO_REFRESH_HOURS,
    MOJELEKTRO_REQUEST_TIMEOUT_SECONDS,
    MOJELEKTRO_RETRY_SECONDS,
    MOJELEKTRO_SHARING_READING_TYPE,
    MOJELEKTRO_STATE_AMBIGUOUS,
    MOJELEKTRO_STATE_AUTH_FAILED,
    MOJELEKTRO_STATE_CONFIRMED,
    MOJELEKTRO_STATE_ERROR,
    MOJELEKTRO_STATE_NO_AGREEMENT,
    MOJELEKTRO_STATE_NOT_CONFIGURED,
    MOJELEKTRO_STATE_PENDING,
    OFFICIAL_MAX_REQUESTS_PER_RUN,
    OFFICIAL_STATE_WAITING,
)
from .official import (
    OfficialComparison,
    OfficialReading,
    apply_official_readings,
    compare_with_official,
    parse_sharing_readings,
    plan_requests,
    reading_day,
)

if TYPE_CHECKING:
    from .manager import EnergySharingManager

_LOGGER = logging.getLogger(__name__)

AGREEMENT_CONFIRMED = "POTRJENA"
AGREEMENT_IN_PROGRESS = "V_IZVAJANJU"

OFFICIAL_NOTE_SEVERAL = "several_agreements"
OFFICIAL_NOTE_NO_SHARING_POINT = "no_sharing_point"
OFFICIAL_NOTE_ERROR = "error"


class MojElektroError(Exception):
    """The API could not be reached or answered with something unusable."""


class MojElektroAuthError(MojElektroError):
    """The API refused the token."""


def _parse_date(value: Any) -> date | None:
    """Read the date part of an ISO date or date-time; None when unusable."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _parse_share(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    share = float(value)
    if not 0.0 <= share <= 100.0:
        return None
    return share


@dataclass(frozen=True, slots=True)
class SharingAgreement:
    """One sharing application as Moj Elektro lists it."""

    code: int
    status: str
    start: date | None
    end: date | None
    share_pct: float | None
    provider_id: str
    receiver_id: str
    # Early termination, known only from the application's details.
    terminated_on: date | None = None

    @property
    def last_day(self) -> date | None:
        """Last day in force; None when the application is open-ended."""
        if self.terminated_on is None:
            return self.end
        # Which side of the termination date still shares is not documented.
        # Stopping a day early loses a day of mop-up; running a day too long
        # would run the loads on energy that is not shared.
        cut = self.terminated_on - timedelta(days=1)
        return cut if self.end is None else min(self.end, cut)

    def covers(self, day: date) -> bool:
        """True when sharing under this application is in force on ``day``."""
        if self.start is None or day < self.start:
            return False
        last = self.last_day
        return last is None or day <= last

    def matches(self, metering_point: str | None) -> bool:
        """True when the filter names either end of this application."""
        wanted = (metering_point or "").strip().lower()
        if not wanted:
            return True
        return any(
            identifier.lower().endswith(wanted)
            for identifier in (self.provider_id, self.receiver_id)
            if identifier
        )


def parse_agreements(payload: Any) -> list[SharingAgreement]:
    """Turn the answer of ``GET /souporaba`` into agreements, skipping junk."""
    if not isinstance(payload, list):
        raise MojElektroError("unexpected answer: not a list of applications")
    agreements: list[SharingAgreement] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        code = item.get("sifra")
        if isinstance(code, bool) or not isinstance(code, (int, float)):
            continue
        agreements.append(
            SharingAgreement(
                code=int(code),
                status=str(item.get("statusZahteve") or ""),
                start=_parse_date(item.get("datumZacetka")),
                end=_parse_date(item.get("datumKonca")),
                share_pct=_parse_share(item.get("delez")),
                provider_id=str(item.get("eiMmOddajnika") or ""),
                receiver_id=str(item.get("eiMmPrejemnika") or ""),
            )
        )
    return agreements


def parse_early_termination(details: Any) -> date | None:
    """Earliest early-termination date in an application's details, if any."""
    if not isinstance(details, dict):
        return None
    dates = [
        parsed
        for side in ("prejemnik", "oddajnik")
        if isinstance(details.get(side), dict)
        and (parsed := _parse_date(details[side].get("datumPredcasnePrekinitve")))
        is not None
    ]
    return min(dates) if dates else None


def parse_sharing_point(details: Any) -> str | None:
    """Metering point that carries the official shared energy, if listed.

    The receiver's and the giver's sharing point return the same series (the
    energy allocated to the receiver), so either will do.
    """
    if not isinstance(details, dict):
        return None
    for side, key in (("prejemnik", "gsrnMtsPr"), ("oddajnik", "gsrnMtsOdd")):
        section = details.get(side)
        if not isinstance(section, dict):
            continue
        value = section.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    return None


def agreements_overlap(agreements: list[SharingAgreement]) -> bool:
    """True when two of the applications are in force on the same day."""
    ordered = sorted(
        (item for item in agreements if item.start is not None),
        key=lambda item: (item.start, item.code),
    )
    # Sorted by start, so an overlap always shows between neighbours.
    for earlier, later in zip(ordered, ordered[1:], strict=False):
        last = earlier.last_day
        if last is None:
            return True
        if later.start is not None and later.start <= last:
            return True
    return False


@dataclass(frozen=True, slots=True)
class RegisteredShare:
    """What the registered applications say about one day."""

    state: str
    # 0.0 when no confirmed application is in force; None when it is unclear.
    share_pct: float | None
    agreement: SharingAgreement | None = None
    upcoming: SharingAgreement | None = None
    candidates: tuple[SharingAgreement, ...] = ()


def resolve_registered_share(
    agreements: list[SharingAgreement],
    today: date,
    metering_point: str | None = None,
) -> RegisteredShare:
    """Pick the share in force on ``today``.

    A change of share is a new application with its own dates, so the share in
    force is the one of the confirmed application whose dates include today.
    """
    relevant = [item for item in agreements if item.matches(metering_point)]
    in_force = [
        item
        for item in relevant
        if item.status == AGREEMENT_CONFIRMED
        and item.share_pct is not None
        and item.covers(today)
    ]
    upcoming = min(
        (
            item
            for item in relevant
            if item.status in (AGREEMENT_CONFIRMED, AGREEMENT_IN_PROGRESS)
            and item.start is not None
            and item.start > today
        ),
        key=lambda item: (item.start, item.code),
        default=None,
    )
    if len(in_force) == 1:
        return RegisteredShare(
            MOJELEKTRO_STATE_CONFIRMED,
            in_force[0].share_pct,
            agreement=in_force[0],
            upcoming=upcoming,
        )
    if not in_force:
        return RegisteredShare(MOJELEKTRO_STATE_NO_AGREEMENT, 0.0, upcoming=upcoming)
    # Several agreements at once (several givers, or several receiving
    # metering points on one account): the integration follows one pair, so
    # the user has to say which.
    return RegisteredShare(
        MOJELEKTRO_STATE_AMBIGUOUS,
        None,
        upcoming=upcoming,
        candidates=tuple(sorted(in_force, key=lambda item: item.code)),
    )


class MojElektroClient:
    """The read-only calls the integration needs."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        token: str,
        base_url: str = MOJELEKTRO_API_URL,
    ) -> None:
        self._session = session
        self._token = token
        self._base_url = base_url.rstrip("/")

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        try:
            async with asyncio.timeout(MOJELEKTRO_REQUEST_TIMEOUT_SECONDS):
                response = await self._session.get(
                    f"{self._base_url}{path}",
                    params=params,
                    headers={
                        "X-API-TOKEN": self._token,
                        "Accept": "application/json",
                    },
                )
                if response.status in (401, 403):
                    raise MojElektroAuthError(f"HTTP {response.status}")
                if response.status >= 400:
                    raise MojElektroError(f"HTTP {response.status}")
                return await response.json(content_type=None)
        except MojElektroError:
            raise
        except TimeoutError as err:
            raise MojElektroError("timed out") from err
        except (aiohttp.ClientError, ValueError) as err:
            # Only the kind of failure: the message of a client error can
            # carry request details that do not belong in a log or a sensor.
            raise MojElektroError(type(err).__name__) from err

    async def async_get_agreements(self) -> list[SharingAgreement]:
        return parse_agreements(await self._get("/souporaba"))

    async def async_get_details(self, code: int) -> Any:
        return await self._get(f"/souporaba/{int(code)}")

    async def async_get_early_termination(self, code: int) -> date | None:
        return parse_early_termination(await self.async_get_details(code))

    async def async_get_sharing_readings(
        self, usage_point: str, first_day: date, last_day: date
    ) -> list[OfficialReading]:
        """Official quarter-hour shared energy for the days named, both included."""
        payload = await self._get(
            "/meter-readings",
            {
                "usagePoint": usage_point,
                "startTime": first_day.isoformat(),
                "endTime": last_day.isoformat(),
                "option": f"ReadingType={MOJELEKTRO_SHARING_READING_TYPE}",
            },
        )
        try:
            return parse_sharing_readings(payload)
        except ValueError as err:
            raise MojElektroError(f"unexpected answer: {err}") from err


def _agreement_attributes(prefix: str, item: SharingAgreement) -> dict[str, Any]:
    return {
        f"{prefix}agreement": item.code,
        f"{prefix}share": item.share_pct,
        f"{prefix}status": item.status,
        f"{prefix}valid_from": item.start.isoformat() if item.start else None,
        f"{prefix}valid_to": item.end.isoformat() if item.end else None,
    }


class MojElektroLink:
    """Keeps the registered share current and, if asked, applies it."""

    def __init__(self, hass: HomeAssistant, manager: EnergySharingManager) -> None:
        self.hass = hass
        self._manager = manager
        self._unsub_refresh: CALLBACK_TYPE | None = None
        self._unsub_retry: CALLBACK_TYPE | None = None
        self._lock = asyncio.Lock()
        self._config: tuple[str | None, str | None, bool] = (None, None, False)
        self._agreements: list[SharingAgreement] | None = None
        self._registered: RegisteredShare | None = None
        self._failure: str | None = None
        self._last_checked: datetime | None = None
        self._last_success: datetime | None = None
        # Per application: sharing metering point and early termination.
        # Kept in memory only.
        self._details: dict[int, tuple[str | None, date | None]] = {}
        self._comparison = OfficialComparison(OFFICIAL_STATE_WAITING)
        self._official_note: str | None = None
        self._client_factory: Callable[[str], MojElektroClient] = (
            lambda token: MojElektroClient(async_get_clientsession(hass), token)
        )

    # ------------------------------------------------------------ settings

    def _read_config(self) -> tuple[str | None, str | None, bool]:
        token = self._manager.get_option(CONF_MOJELEKTRO_TOKEN)
        metering_point = self._manager.get_option(CONF_MOJELEKTRO_METERING_POINT)
        return (
            str(token).strip() or None if token else None,
            str(metering_point).strip() or None if metering_point else None,
            bool(
                self._manager.get_option(
                    CONF_MOJELEKTRO_SYNC_PERCENTAGE,
                    DEFAULT_MOJELEKTRO_SYNC_PERCENTAGE,
                )
            ),
        )

    @property
    def configured(self) -> bool:
        return self._config[0] is not None

    @property
    def state(self) -> str:
        if not self.configured:
            return MOJELEKTRO_STATE_NOT_CONFIGURED
        if self._failure is not None:
            return self._failure
        if self._registered is None:
            return MOJELEKTRO_STATE_PENDING
        return self._registered.state

    @property
    def registered_share_pct(self) -> float | None:
        """The share in force today, as far as it is known."""
        if not self.configured or self._registered is None:
            return None
        return self._registered.share_pct

    def snapshot(self) -> dict[str, Any]:
        """State for sensors and diagnostics. Never contains the token."""
        attributes: dict[str, Any] = {
            "state": self.state,
            "sync_percentage": self._config[2],
            "last_checked": (
                self._last_checked.isoformat() if self._last_checked else None
            ),
            "last_success": (
                self._last_success.isoformat() if self._last_success else None
            ),
        }
        registered = self._registered
        if registered is None:
            return attributes
        if registered.agreement is not None:
            attributes.update(_agreement_attributes("", registered.agreement))
            end = registered.agreement.end
            if end is not None:
                attributes["days_left"] = (end - dt_util.now().date()).days
        if registered.upcoming is not None:
            attributes.update(_agreement_attributes("next_", registered.upcoming))
        if registered.candidates:
            attributes["agreements_in_force"] = [
                item.code for item in registered.candidates
            ]
        return attributes

    @property
    def official_comparison(self) -> OfficialComparison:
        return self._comparison

    @property
    def newest_official_reading(self) -> datetime | None:
        if not self.configured:
            return None
        return self._manager.archive.official.newest_reading

    def official_snapshot(self) -> dict[str, Any]:
        """Official-data state for sensors and diagnostics. No identifiers."""
        state = self._manager.archive.official
        attributes: dict[str, Any] = {
            "state": self._comparison.state,
            **self._comparison.to_attributes(),
            "newest_official_reading": (
                state.newest_reading.isoformat() if state.newest_reading else None
            ),
            "days_published": len(state.days),
            "last_import": state.last_import.isoformat() if state.last_import else None,
            "import_note": self._official_note,
        }
        # How late the data runs only shows while sharing is in force: after
        # an agreement has ended the newest reading simply stays where it is.
        registered = self._registered
        if (
            state.arrival_delay_hours is not None
            and registered is not None
            and registered.agreement is not None
        ):
            attributes["data_delay_hours"] = state.arrival_delay_hours
        return attributes

    # ----------------------------------------------------------- lifecycle

    @callback
    def async_start(self) -> None:
        self._config = self._read_config()
        self._schedule()
        if self.configured:
            self._compare_official()
            self._refresh_in_background()

    @callback
    def async_stop(self) -> None:
        if self._unsub_refresh is not None:
            self._unsub_refresh()
            self._unsub_refresh = None
        self._cancel_retry()

    @callback
    def _cancel_retry(self) -> None:
        if self._unsub_retry is not None:
            self._unsub_retry()
            self._unsub_retry = None

    @callback
    def _schedule_retry(self) -> None:
        """Try again soon after a failure, e.g. no network yet after a boot."""
        self._cancel_retry()

        @callback
        def _retry(_now: datetime) -> None:
            self._unsub_retry = None
            self._refresh_in_background()

        self._unsub_retry = async_call_later(
            self.hass, MOJELEKTRO_RETRY_SECONDS, _retry
        )

    @callback
    def async_options_updated(self) -> None:
        """React to an options change without refetching for unrelated ones."""
        previous = self._config
        self._config = self._read_config()
        if self._config == previous:
            return
        self._schedule()
        if self._config[0] != previous[0]:
            # Another account: nothing known about it yet.
            self._agreements = None
            self._registered = None
            self._failure = None
            self._details = {}
            self._official_note = None
            if self.configured:
                self._refresh_in_background()
            return
        self._evaluate()
        self._apply()

    @callback
    def _schedule(self) -> None:
        self.async_stop()
        if not self.configured:
            return
        self._unsub_refresh = async_track_time_change(
            self.hass,
            self._handle_refresh_time,
            hour=list(MOJELEKTRO_REFRESH_HOURS),
            minute=0,
            second=30,
        )

    @callback
    def _handle_refresh_time(self, _now: datetime) -> None:
        self._refresh_in_background()

    @callback
    def _refresh_in_background(self) -> None:
        self._manager.entry.async_create_background_task(
            self.hass, self.async_refresh(), "energy_sharing_mojelektro_refresh"
        )

    # ------------------------------------------------------------- refresh

    async def async_refresh(self) -> None:
        """Fetch the applications, work out today's share, apply it."""
        token = self._config[0]
        if token is None:
            return
        async with self._lock:
            client = self._client_factory(token)
            self._last_checked = dt_util.utcnow()
            try:
                agreements = await client.async_get_agreements()
            except MojElektroAuthError:
                self._failure = MOJELEKTRO_STATE_AUTH_FAILED
                _LOGGER.warning("Moj Elektro refused the API token")
            except MojElektroError as err:
                self._failure = MOJELEKTRO_STATE_ERROR
                _LOGGER.warning("Moj Elektro could not be read: %s", err)
                self._schedule_retry()
            else:
                self._failure = None
                self._cancel_retry()
                self._last_success = self._last_checked
                self._agreements = await self._with_details(client, agreements)
            if token != self._config[0]:
                # The token was replaced while this request was under way.
                return
            # Also after a failure: the applications already known still end
            # on their dates, whether or not the API can be reached today.
            self._evaluate()
            self._apply()
            if self._failure is None:
                try:
                    await self._import_official(client)
                except Exception:  # the import must never hold up the share
                    self._official_note = OFFICIAL_NOTE_ERROR
                    _LOGGER.exception("Official shared energy import failed")
        self._manager.notify_entities_update()

    async def _read_details(
        self, client: MojElektroClient, code: int
    ) -> tuple[str | None, date | None]:
        details = await client.async_get_details(code)
        known = (parse_sharing_point(details), parse_early_termination(details))
        self._details[code] = known
        return known

    async def _with_details(
        self, client: MojElektroClient, agreements: list[SharingAgreement]
    ) -> list[SharingAgreement]:
        """Add what only the details of today's application(s) say.

        Also when several look in force at once: one of them may have been
        ended early, which only its details show.
        """
        registered = resolve_registered_share(
            agreements, dt_util.now().date(), self._config[1]
        )
        codes = [item.code for item in registered.candidates]
        if registered.agreement is not None:
            codes = [registered.agreement.code]
        terminated: dict[int, date] = {}
        for code in codes:
            try:
                _point, terminated_on = await self._read_details(client, code)
            except MojElektroError as err:
                _LOGGER.debug("Moj Elektro application details not read: %s", err)
                continue
            if terminated_on is not None:
                terminated[code] = terminated_on
        if not terminated:
            return agreements
        return [
            replace(item, terminated_on=terminated[item.code])
            if item.code in terminated
            else item
            for item in agreements
        ]

    # ------------------------------------------------------- official data

    @callback
    def _compare_official(self) -> None:
        archive = self._manager.archive
        self._comparison = compare_with_official(
            archive.intervals, archive.official, dt_util.now().date()
        )

    async def _import_official(self, client: MojElektroClient) -> None:
        """Fetch the quarter-hour shared energy published since the last run.

        The data arrives late and not on a fixed schedule, so every run asks
        again for each day that is not yet complete; nothing here assumes
        that yesterday is already there.
        """
        archive = self._manager.archive
        state = archive.official
        today = dt_util.now().date()
        oldest = today - timedelta(days=ARCHIVE_RETENTION_DAYS)
        wanted: list[SharingAgreement] = []
        for item in sorted(
            self._agreements or [], key=lambda item: (item.start or today, item.code)
        ):
            if (
                item.status != AGREEMENT_CONFIRMED
                or not item.matches(self._config[1])
                or item.start is None
                or item.start > today
                or (item.end is not None and item.end < oldest)
            ):
                continue
            # The details name the sharing metering point, and say whether an
            # earlier application was ended before its last day.
            known = self._details.get(item.code)
            if known is None:
                try:
                    known = await self._read_details(client, item.code)
                except MojElektroError as err:
                    self._official_note = OFFICIAL_NOTE_ERROR
                    _LOGGER.warning("Official shared energy not read: %s", err)
                    self._compare_official()
                    return
            if item.terminated_on is None and known[1] is not None:
                item = replace(item, terminated_on=known[1])
            wanted.append(item)
        if agreements_overlap(wanted):
            # Two givers at once: the archive follows one of them, and which
            # one is for the user to say (the metering point in Options).
            self._official_note = OFFICIAL_NOTE_SEVERAL
            self._compare_official()
            return
        note: str | None = None
        requests_left = OFFICIAL_MAX_REQUESTS_PER_RUN
        rows_changed = 0
        state_changed = False
        more_to_fetch = False
        for agreement in wanted:
            if agreement.start is None:
                continue
            first_day = max(agreement.start, oldest)
            last_day = min(agreement.last_day or today, today)
            settled = state.settled_through(agreement.code)
            start = first_day
            if settled is not None:
                start = max(first_day, settled + timedelta(days=1))
            if start > last_day:
                continue
            point = self._details[agreement.code][0]
            if point is None:
                note = OFFICIAL_NOTE_NO_SHARING_POINT
                continue
            walked_through: date | None = None
            try:
                for chunk_start, chunk_end in plan_requests(start, last_day):
                    if requests_left <= 0:
                        more_to_fetch = True
                        break
                    requests_left -= 1
                    readings = [
                        reading
                        for reading in await client.async_get_sharing_readings(
                            point, chunk_start, chunk_end
                        )
                        if first_day <= reading_day(reading.end) <= last_day
                    ]
                    rows_changed += apply_official_readings(
                        archive.intervals, readings, agreement.share_pct
                    )
                    newest_before = state.newest_reading
                    state_changed |= state.record(readings)
                    if (
                        state.newest_reading is not None
                        and state.newest_reading != newest_before
                    ):
                        # How far behind the data was when it came in.
                        state.arrival_delay_hours = round(
                            (dt_util.utcnow() - state.newest_reading).total_seconds()
                            / 3600.0,
                            1,
                        )
                    walked_through = chunk_end
            except MojElektroError as err:
                note = OFFICIAL_NOTE_ERROR
                _LOGGER.warning("Official shared energy could not be read: %s", err)
            if walked_through is not None:
                before = state.settled.get(str(agreement.code))
                state.advance_settled(agreement.code, first_day, walked_through, today)
                state_changed |= state.settled.get(str(agreement.code)) != before
            if note == OFFICIAL_NOTE_ERROR or more_to_fetch:
                break
        self._official_note = note
        state.prune(oldest)
        if rows_changed or state_changed:
            state.last_import = dt_util.utcnow()
            await archive.async_save()
        if rows_changed:
            _LOGGER.info(
                "Official shared energy added to %s archived intervals", rows_changed
            )
            self._manager.refresh_recommendation()
        self._compare_official()
        if more_to_fetch:
            # A long history: carry on shortly instead of in one burst.
            self._schedule_retry()

    @callback
    def _evaluate(self) -> None:
        if self._agreements is None:
            return
        self._registered = resolve_registered_share(
            self._agreements, dt_util.now().date(), self._config[1]
        )

    @callback
    def _apply(self) -> None:
        """Make the registered share the integration's allocation percentage."""
        if not self._config[2] or self._registered is None:
            return
        share = self._registered.share_pct
        if share is None:
            return
        current = self._manager.fixed_allocation_percentage
        if current is not None and abs(current - share) < 1e-6:
            return
        agreement = self._registered.agreement
        _LOGGER.info(
            "Allocation percentage set to %s%% from Moj Elektro (%s)",
            share,
            f"application {agreement.code}"
            if agreement is not None
            else "no confirmed application in force",
        )
        self._manager.async_set_fixed_allocation_percentage(share)
