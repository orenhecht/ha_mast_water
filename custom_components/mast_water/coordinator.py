"""Data coordinator: polls MAST and imports long-term statistics."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    StatisticsRow,
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.util import get_instance
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    MastApiError,
    MastAuthError,
    MastClient,
    MastConnectionError,
    MastError,
)
from .const import (
    AUTH_RETRY_SECONDS,
    AUTH_STRIKES,
    BACKFILL_DAYS,
    CHUNK_DAYS,
    CONF_BILLING_ONLY,
    CONF_COMPANY_ID,
    CONF_HIGH_RATE,
    CONF_LOW_RATE,
    CONF_RESIDENTS,
    CONF_TOKEN,
    CONF_USER_TOKEN,
    COST_UNIT,
    DEFAULT_COMPANY_ID,
    DEFAULT_HIGH_RATE,
    DEFAULT_LOW_RATE,
    DOMAIN,
    SMALL_CHUNK_DAYS,
    STATISTICS_REPAIR_VERSION,
    STORE_VERSION,
    TOKEN_RENEWAL_WINDOW,
    UPDATE_INTERVAL,
)
from .helpers import (
    BillingPeriod,
    Reading,
    Tariff,
    billing_from_dict,
    billing_to_dict,
    build_cost_rows,
    build_rows,
    cost_anchor_from_dict,
    cost_anchor_to_dict,
    token_expiry,
    token_issued,
)

_LOGGER = logging.getLogger(__name__)
_STATISTIC_TOLERANCE = 0.000001  # build_rows rounds sums to six decimal places

try:  # Home Assistant 2025.x+ replaced has_mean with mean_type
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # pragma: no cover
    StatisticMeanType = None


@dataclass
class MastData:
    """What the sensors show."""

    latest_reading: float | None
    latest_day: date | None
    daily_usage: float | None
    token_expiry: datetime | None
    token_issued: datetime | None = None
    renewals: int = 0
    billing: BillingPeriod | None = None  # the latest billed period, if known
    billing_history: tuple[BillingPeriod, ...] = ()  # all billed periods, oldest first


def statistic_id(card: str) -> str:
    """External statistic id used for the Energy dashboard."""
    return f"{DOMAIN}:meter_{card}"


def cost_statistic_id(card: str) -> str:
    """External statistic id of the water cost, for the Energy dashboard."""
    return f"{DOMAIN}:cost_{card}"


def _statistic_metadata(
    stat_id: str, name: str, unit: str, unit_class: str | None
) -> StatisticMetaData:
    meta: dict = {
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": stat_id,
        "unit_of_measurement": unit,
    }
    if StatisticMeanType is not None:
        meta["mean_type"] = StatisticMeanType.NONE
    else:  # pragma: no cover
        meta["has_mean"] = False
    if "unit_class" in getattr(StatisticMetaData, "__annotations__", {}):
        meta["unit_class"] = unit_class
    return meta  # type: ignore[return-value]


def _metadata(card: str) -> StatisticMetaData:
    return _statistic_metadata(statistic_id(card), "MAST water meter", "m³", "volume")


def _cost_metadata(card: str) -> StatisticMetaData:
    return _statistic_metadata(
        cost_statistic_id(card), "MAST water cost", COST_UNIT, None
    )


def tariff_from_options(options: Mapping[str, Any]) -> Tariff | None:
    """The configured tariff, or None while cost tracking is off (no residents)."""
    residents = int(options.get(CONF_RESIDENTS) or 0)
    if residents <= 0:
        return None
    return Tariff(
        residents,
        float(options.get(CONF_LOW_RATE, DEFAULT_LOW_RATE)),
        float(options.get(CONF_HIGH_RATE, DEFAULT_HIGH_RATE)),
    )


class MastCoordinator(DataUpdateCoordinator[MastData]):
    """Fetch readings every few hours and import them as statistics."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: MastClient,
        card: str,
        token: str,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self._client = client
        self._card = card
        # Billing-only corporations have no daily readings: billing is all there is.
        self.billing_only: bool = bool(entry.data.get(CONF_BILLING_ONLY, False))
        # Options changes reload the entry, so the tariff is fixed for this coordinator.
        self._tariff = tariff_from_options(entry.options)
        self._expiry = token_expiry(token)
        self._store: Store = Store(hass, STORE_VERSION, f"{DOMAIN}.{card}")
        # Billed periods are kept here (and on disk) so that a period stays known
        # even if MAST later stops returning it.
        self._billing_store: Store = Store(
            hass, STORE_VERSION, f"{DOMAIN}.{card}.billing"
        )
        self._billing: dict[date, BillingPeriod] = {}
        self._billing_loaded = False
        self._chunk_days = CHUNK_DAYS
        self._renewals = 0
        self._rejected_resume_credential: str | None = None
        self.auth_failures = 0  # consecutive rejections of a not-yet-expired token
        self.last_auth_error: str | None = None

    def _token_alive(self) -> bool:
        return self._expiry is not None and self._expiry > dt_util.utcnow()

    def _auth_exception(self, err: Exception) -> Exception:
        """Decide how to react when MAST refuses the token.

        A token past its own expiry needs a new login straight away. One that should still be
        valid is retried later a few times first. The very first refresh (setup) fails fast so
        that a bad token is reported immediately.
        """
        self.auth_failures += 1
        self.last_auth_error = f"{dt_util.now():%Y-%m-%d %H:%M} {err}"
        if (
            self._token_alive()
            and self.data is not None
            and self.auth_failures < AUTH_STRIKES
        ):
            _LOGGER.warning(
                "MAST refused a token that has not expired (%s), retrying in %d minutes (%d/%d)",
                err,
                AUTH_RETRY_SECONDS // 60,
                self.auth_failures,
                AUTH_STRIKES,
            )
            return UpdateFailed(
                f"MAST refused a token that has not expired ({err})",
                retry_after=AUTH_RETRY_SECONDS,
            )
        return ConfigEntryAuthFailed(f"MAST rejected the token ({err})")

    def _persist_renewed_token(self) -> None:
        """Persist the JWT and any rotated remembered-login credential together."""
        entry = self.config_entry
        current = self._client.token
        user_token = self._client.user_token
        company_id = self._client.company_id
        changed = current != entry.data.get(CONF_TOKEN)
        company_changed = company_id != entry.data.get(
            CONF_COMPANY_ID, DEFAULT_COMPANY_ID
        )
        if (
            not changed
            and user_token == entry.data.get(CONF_USER_TOKEN, "")
            and not company_changed
        ):
            return
        self._expiry = token_expiry(current)
        if changed:
            self._renewals += 1
        data = {**entry.data, CONF_TOKEN: current}
        if user_token:
            data[CONF_USER_TOKEN] = user_token
        if company_id:
            data[CONF_COMPANY_ID] = company_id
        self.hass.config_entries.async_update_entry(entry, data=data)
        if changed:
            _LOGGER.info("MAST renewed the session token (expires %s)", self._expiry)
        if company_changed:
            _LOGGER.info("MAST updated company ID to %s", company_id)

    async def _resume_session(self) -> None:
        """Remember rejected credentials so a valid JWT can keep working quietly."""
        try:
            await self._client.async_resume_session()
        except MastAuthError:
            self._rejected_resume_credential = self._client.user_token
            raise
        else:
            self._rejected_resume_credential = None

    async def _renew_if_needed(self) -> None:
        """Renew near expiry; temporary outages must not force another OTP login."""
        now = dt_util.utcnow()
        if (
            self._client.user_token
            and (self._expiry is None or self._expiry <= now + TOKEN_RENEWAL_WINDOW)
            and not (
                self._token_alive()
                and self._client.user_token == self._rejected_resume_credential
            )
        ):
            try:
                await self._resume_session()
            except MastAuthError as err:
                if not self._token_alive():
                    raise ConfigEntryAuthFailed(
                        "MAST session-resume credential rejected"
                    ) from err
                _LOGGER.warning(
                    "MAST session resume rejected; the current JWT is still valid"
                )
            except (MastConnectionError, MastApiError) as err:
                if not self._token_alive():
                    raise UpdateFailed(
                        "MAST session renewal is temporarily unavailable"
                    ) from err
                _LOGGER.warning(
                    "MAST session renewal unavailable; retrying at the next poll"
                )
            finally:
                self._persist_renewed_token()
        if self._expiry is not None and self._expiry <= now:
            raise ConfigEntryAuthFailed("MAST token has expired")

    async def _get_readings(self, start: date, end: date) -> list[Reading]:
        """Fetch a range, repairing the backend session or renewing a rejected JWT."""
        return await self._call_with_session_repair(
            lambda: self._client.async_get_readings(start, end)
        )

    async def _get_billing_periods(self) -> list[BillingPeriod]:
        """Fetch billed periods with the same session repair as the readings."""
        return await self._call_with_session_repair(
            self._client.async_get_billing_periods
        )

    async def _call_with_session_repair[T](self, call: Callable[[], Awaitable[T]]) -> T:
        """Run a MAST call, repairing the backend session or renewing a rejected JWT."""
        try:
            return await call()
        except MastAuthError as err:
            if not self._token_alive() and not self._client.user_token:
                raise
            if self._token_alive():
                try:
                    restored = await self._client.async_restore_session()
                except MastAuthError:
                    # The JWT may be rejected by both endpoints. The resume
                    # credential can still obtain a fresh one below.
                    restored = False
                _LOGGER.info(
                    "MAST refused a token that has not expired (%s); %s the session, trying again",
                    err,
                    "restored" if restored else "could not restore",
                )
                try:
                    return await call()
                except MastAuthError:
                    if not self._client.user_token:
                        raise
            # A server-side rejection can precede the JWT's advertised expiry,
            # or expiry can occur while fetching a long backfill. Try the real
            # remembered-login flow once before asking for another browser login.
            if (
                self._token_alive()
                and self._client.user_token == self._rejected_resume_credential
            ):
                raise MastAuthError("MAST session-resume credential was rejected")
            try:
                await self._resume_session()
            finally:
                self._persist_renewed_token()
            await self._client.async_restore_session()
            return await call()

    async def _fetch(
        self,
        start: date,
        end: date,
        *,
        strict: bool = False,
    ) -> list[Reading]:
        """Fetch [start, end) in chunks. Old failing chunks are skipped."""
        readings: list[Reading] = []
        cursor = start
        last_error: Exception | None = None
        while cursor < end:
            # MAST excludes dateTo. Adjacent windows must therefore share a
            # boundary, and the final request must not extend past today.
            chunk_end = min(cursor + timedelta(days=self._chunk_days), end)
            try:
                chunk_readings = await self._get_readings(cursor, chunk_end)
                readings += chunk_readings
                last_error = None
            except MastAuthError as err:
                raise self._auth_exception(err) from err
            except MastConnectionError as err:
                raise UpdateFailed(f"Cannot reach MAST: {err}") from err
            except MastApiError as err:
                if err.status == 404:
                    last_error = (
                        None  # the web app treats 404 as "no data in this range"
                    )
                elif err.status == 400 and self._chunk_days > SMALL_CHUNK_DAYS:
                    # This water corporation limits requests to a shorter range.
                    _LOGGER.info(
                        "MAST rejected a %d-day range, using %d days",
                        self._chunk_days,
                        SMALL_CHUNK_DAYS,
                    )
                    self._chunk_days = SMALL_CHUNK_DAYS
                    continue  # retry the same range in smaller pieces
                else:
                    if strict:
                        raise UpdateFailed(f"MAST API error: {err}") from err
                    _LOGGER.warning(
                        "MAST range %s..%s failed: %s", cursor, chunk_end, err
                    )
                    last_error = err
            cursor = chunk_end
        if last_error is not None:
            # The most recent chunk failed, so there is nothing trustworthy.
            raise UpdateFailed(f"MAST API error: {last_error}")
        return readings

    async def _statistic_rows(
        self, start_day: date, end_day: date
    ) -> list[StatisticsRow]:
        """Read saved hourly statistics; row starts are Unix timestamps."""
        tz = dt_util.DEFAULT_TIME_ZONE
        start = datetime.combine(start_day, time.min, tzinfo=tz)
        end = datetime.combine(end_day, time.min, tzinfo=tz)
        stat_id = statistic_id(self._card)
        found = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            end,
            {stat_id},
            "hour",
            None,
            {"state", "sum"},
        )
        return found.get(stat_id, [])

    async def _repair_historical_statistics(self, stored: dict, today: date) -> None:
        """Reimport old rows once, filling days lost at exclusive dateTo boundaries.

        Anchor the reconstructed sums at the last value already stored so the
        Energy dashboard's running total does not jump during this repair.
        """
        anchor_day = date.fromisoformat(stored["day"])
        if anchor_day >= today:
            raise UpdateFailed("Cannot repair history before the next meter day")
        existing = await self._statistic_rows(
            today - timedelta(days=BACKFILL_DAYS), anchor_day + timedelta(days=1)
        )
        if not existing:
            raise UpdateFailed("No saved MAST statistics to anchor the repair")
        first_day = datetime.fromtimestamp(
            min(row["start"] for row in existing), dt_util.DEFAULT_TIME_ZONE
        ).date()
        fetched = await self._fetch(
            first_day,
            anchor_day + timedelta(days=1),
            strict=True,
        )
        by_day = {reading.day: reading for reading in fetched}
        existing_days = {
            datetime.fromtimestamp(row["start"], dt_util.DEFAULT_TIME_ZONE).date()
            for row in existing
        }
        if not existing_days.issubset(by_day):
            raise UpdateFailed("MAST omitted previously imported meter days")
        readings = [by_day[day] for day in sorted(by_day) if day <= anchor_day]
        if not readings or readings[-1].day != anchor_day:
            raise UpdateFailed("MAST did not return the stored anchor day")
        if abs(readings[-1].value - stored["reading"]) > _STATISTIC_TOLERANCE:
            raise UpdateFailed("MAST changed the stored anchor reading")

        first_sum = stored["sum"]
        for index in range(len(readings) - 1, 0, -1):
            delta = readings[index].value - readings[index - 1].value
            first_sum -= max(delta, 0.0)
        if first_sum < -_STATISTIC_TOLERANCE:
            raise UpdateFailed("MAST history cannot be reconciled with the saved total")
        rows, _, _, _ = build_rows(
            readings,
            dt_util.DEFAULT_TIME_ZONE,
            readings[0].value,
            first_sum,
            None,
        )
        async_add_external_statistics(
            self.hass,
            _metadata(self._card),
            [
                StatisticData(start=row.start, state=row.state, sum=row.sum)
                for row in rows
            ],
        )
        await get_instance(self.hass).async_block_till_done()
        imported = {
            row["start"]: row
            for row in await self._statistic_rows(
                first_day, anchor_day + timedelta(days=1)
            )
        }
        for row in rows:
            saved = imported.get(row.start.timestamp())
            if (
                saved is None
                or saved.get("state") is None
                or saved.get("sum") is None
                or abs(saved["state"] - row.state) > _STATISTIC_TOLERANCE
                or abs(saved["sum"] - row.sum) > _STATISTIC_TOLERANCE
            ):
                raise UpdateFailed(
                    f"MAST statistic for {row.start.date()} was not saved"
                )
        _LOGGER.info(
            "Reimported %d MAST statistics rows to repair date boundaries", len(rows)
        )

    async def _import_cost(
        self,
        stored: dict,
        readings: list[Reading],
        periods: tuple[BillingPeriod, ...],
        today: date,
    ) -> None:
        """Import the cost statistic: each day's usage priced with the tiered tariff.

        On the first run with a tariff the meter history already in the recorder is
        priced too, so the cost has the same history as the meter. Rate changes apply
        from the next imported day; turning cost tracking off forgets the cost anchor,
        so turning it back on prices the whole history again.
        """
        if self._tariff is None:
            if stored.pop("cost", None) is not None:
                await self._store.async_save(stored)
            return
        anchor = cost_anchor_from_dict(stored.get("cost"))
        if anchor is None or anchor.day < readings[0].day:
            since = anchor.day if anchor else today - timedelta(days=BACKFILL_DAYS)
            tz = dt_util.DEFAULT_TIME_ZONE
            older = [
                Reading(datetime.fromtimestamp(row["start"], tz).date(), row["state"])
                for row in await self._statistic_rows(since, readings[0].day)
                if row.get("state") is not None
            ]
            readings = older + readings
        rows, anchor = build_cost_rows(
            readings, dt_util.DEFAULT_TIME_ZONE, self._tariff, periods, anchor
        )
        if not rows or anchor is None:
            return
        async_add_external_statistics(
            self.hass,
            _cost_metadata(self._card),
            [StatisticData(start=r.start, state=r.state, sum=r.sum) for r in rows],
        )
        stored["cost"] = cost_anchor_to_dict(anchor)
        await self._store.async_save(stored)
        _LOGGER.debug("Imported %d cost rows up to %s", len(rows), anchor.day)

    async def _fetch_billing(
        self, *, strict: bool = False
    ) -> tuple[BillingPeriod, ...]:
        """All known billed periods, oldest first.

        New or changed periods from MAST are merged into the saved ones. By default this
        is best effort and never fails the update: on any MAST error the known periods
        are kept, so a hiccup in this extra endpoint cannot disturb readings, statistics
        or the token handling. With ``strict`` (billing-only corporations, where this is
        the only data) errors are raised the same way a failed readings fetch would be.
        """
        if not self._billing_loaded:
            self._billing_loaded = True
            saved = await self._billing_store.async_load() or {}
            for item in saved.get("periods", []):
                if (period := billing_from_dict(item)) is not None:
                    self._billing[period.end] = period
        try:
            if strict:
                fetched = await self._get_billing_periods()
            else:
                fetched = await self._client.async_get_billing_periods()
        except MastError as err:
            if not strict:
                _LOGGER.debug("Could not fetch MAST billing periods: %s", err)
            elif isinstance(err, MastAuthError):
                raise self._auth_exception(err) from err
            elif isinstance(err, MastConnectionError):
                raise UpdateFailed(f"Cannot reach MAST: {err}") from err
            else:
                raise UpdateFailed(f"MAST API error: {err}") from err
        else:
            changed = False
            for period in fetched:
                if self._billing.get(period.end) != period:
                    self._billing[period.end] = period
                    changed = True
            if changed:
                await self._billing_store.async_save(
                    {"periods": [billing_to_dict(p) for p in self._billing.values()]}
                )
        return tuple(self._billing[end] for end in sorted(self._billing))

    async def _async_update_billing_only(self) -> MastData:
        """Poll a billing-only corporation: no readings, no statistics, just bills."""
        try:
            history = await self._fetch_billing(strict=True)
        finally:
            self._persist_renewed_token()
        self.auth_failures = 0
        self.last_auth_error = None
        return MastData(
            None,
            None,
            None,
            self._expiry,
            token_issued(self._client.token),
            self._renewals,
            history[-1] if history else None,
            history,
        )

    async def _async_update_data(self) -> MastData:
        await self._renew_if_needed()
        if self.billing_only:
            return await self._async_update_billing_only()

        stored = await self._store.async_load() or {}
        anchor_day = date.fromisoformat(stored["day"]) if stored.get("day") else None
        today = dt_util.now().date()
        if (
            anchor_day
            and not stored.get("exclusive_end_repaired")
            and (
                stored.get("exclusive_end_repair_attempt_day") != today.isoformat()
                or stored.get("exclusive_end_repair_version")
                != STATISTICS_REPAIR_VERSION
            )
        ):
            stored["exclusive_end_repair_attempt_day"] = today.isoformat()
            stored["exclusive_end_repair_version"] = STATISTICS_REPAIR_VERSION
            await self._store.async_save(stored)
            try:
                await self._repair_historical_statistics(stored, today)
            except UpdateFailed as err:
                _LOGGER.warning("Could not repair old MAST statistics yet: %s", err)
            except Exception:
                _LOGGER.exception("Unexpected error repairing old MAST statistics")
            else:
                stored.pop("exclusive_end_repair_attempt_day", None)
                stored["exclusive_end_repaired"] = True
                await self._store.async_save(stored)
        # Include the previous daily value so the usage sensor can still compute
        # a delta when the saved anchor is already the latest available reading.
        start = (
            anchor_day - timedelta(days=1)
            if anchor_day
            else today - timedelta(days=BACKFILL_DAYS)
        )

        try:
            fetched = await self._fetch(start, today)
        finally:
            self._persist_renewed_token()
        # Chunk boundaries (or the API itself) may repeat a day: keep one per day.
        by_day = {r.day: r for r in fetched}
        readings = [by_day[d] for d in sorted(by_day)]
        if not readings:
            raise UpdateFailed("MAST returned no readings")

        rows, a_reading, a_sum, a_day = build_rows(
            readings,
            dt_util.DEFAULT_TIME_ZONE,
            stored.get("reading"),
            stored.get("sum", 0.0),
            anchor_day,
        )
        if rows:
            if anchor_day is None:
                stored["exclusive_end_repaired"] = True
            async_add_external_statistics(
                self.hass,
                _metadata(self._card),
                [StatisticData(start=r.start, state=r.state, sum=r.sum) for r in rows],
            )
            stored.update(reading=a_reading, sum=a_sum, day=a_day.isoformat())
            await self._store.async_save(stored)
            _LOGGER.debug("Imported %d statistics rows up to %s", len(rows), a_day)

        self.auth_failures = 0
        self.last_auth_error = None
        _LOGGER.debug(
            "MAST poll ok: %d readings, latest %s", len(readings), readings[-1].day
        )
        latest = readings[-1]
        usage = (
            round(latest.value - readings[-2].value, 3) if len(readings) > 1 else None
        )
        history = await self._fetch_billing()
        self._persist_renewed_token()
        try:
            await self._import_cost(stored, readings, history, today)
        except Exception:
            # The cost is an extra: it must never break the meter statistic or sensors.
            _LOGGER.exception("Could not import the MAST water cost statistic")
        return MastData(
            latest.value,
            latest.day,
            usage,
            self._expiry,
            token_issued(self._client.token),
            self._renewals,
            history[-1] if history else None,
            history,
        )
