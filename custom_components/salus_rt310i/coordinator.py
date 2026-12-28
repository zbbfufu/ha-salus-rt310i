"""Polling coordinator for one Salus RT310i thermostat."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import Attribute, Device, SalusApi, SalusAuthError, SalusError
from .commands import CommandRunner, Outcome, Step
from .const import (
    ATTR_HOLIDAY,
    ATTR_MANUAL,
    ATTR_OFF,
    ATTR_ROOM_TEMP,
    ATTR_TEMP_HOLD,
    ATTR_DST_DISABLED,
    ATTR_TIMEZONE,
    CONF_AUTO_RESUME,
    CONF_REPORT_INTERVAL,
    DEFAULT_AUTO_RESUME,
    DEFAULT_REPORT_INTERVAL,
    DOMAIN,
    MAX_FAILED_POLLS,
    ROOM_TEMP_SENSOR_ERROR,
    SCHEDULE_ATTRS,
)
from .schedule import Period, decode_day, thermostat_now

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class SalusState:
    """Snapshot of the device shadow."""

    attributes: dict[str, Attribute] = field(default_factory=dict)
    online: bool = False

    def value(self, name: str) -> str:
        attr = self.attributes.get(name)
        return attr.value if attr else ""

    def flag(self, name: str) -> bool:
        return self.value(name) == "1"

    def number(self, name: str) -> int | None:
        try:
            return int(self.value(name))
        except ValueError:
            return None

    @property
    def room_temperature(self) -> float | None:
        raw = self.number(ATTR_ROOM_TEMP)
        return None if raw is None or raw >= ROOM_TEMP_SENSOR_ERROR else raw / 100

    @property
    def last_report(self) -> datetime | None:
        """When the thermostat last sent its state to the cloud."""
        attr = self.attributes.get(ATTR_ROOM_TEMP)
        return datetime.fromtimestamp(attr.updated / 1000, UTC) if attr and attr.updated else None

    @property
    def week(self) -> list[list[Period]]:
        return [decode_day(self.value(name)) for name in SCHEDULE_ATTRS]

    @property
    def thermostat_time(self) -> datetime:
        return thermostat_now(self.value(ATTR_TIMEZONE), self.value(ATTR_DST_DISABLED))

    @property
    def override_active(self) -> bool:
        return (
            self.flag(ATTR_TEMP_HOLD)
            and not self.flag(ATTR_OFF)
            and not self.flag(ATTR_MANUAL)
            and not self.flag(ATTR_HOLIDAY)
        )


class SalusCoordinator(DataUpdateCoordinator[SalusState]):
    """Reads the device shadow and serialises writes to it."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: SalusApi,
        device: Device,
        write_lock: asyncio.Lock,
        scan_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {device.serial}",
            update_interval=timedelta(seconds=scan_interval),
        )
        self.api = api
        self.device = device
        self._commands = CommandRunner(api, device, write_lock)
        self._failed_polls = 0
        self._last_override_check: datetime | None = None
        self._last_report_request: float | None = None

    async def _async_update_data(self) -> SalusState:
        try:
            attributes, online = await self.api.get_attributes(self.device)
        except SalusAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SalusError as err:
            self._failed_polls += 1
            if self.data is not None and self._failed_polls < MAX_FAILED_POLLS:
                _LOGGER.debug("Poll failed (%d in a row), keeping the last state: %s", self._failed_polls, err)
                return self.data
            raise UpdateFailed(str(err)) from err
        self._failed_polls = 0
        # A poll during a command must not bring the old values back.
        state = SalusState(self._with_values(attributes, self._commands.pending), online)
        self._check_override_expiry(state)
        self._check_report_age(state)
        return state

    def _check_report_age(self, state: SalusState) -> None:
        """Ask for a report when the thermostat has been silent for too long.

        Left alone, it can stay silent for hours while the room temperature
        moves by less than about half a degree.
        """
        minutes = self.config_entry.options.get(CONF_REPORT_INTERVAL, DEFAULT_REPORT_INTERVAL)
        if not minutes or not state.online:
            return
        now = time.monotonic()
        if self._last_report_request is not None and now - self._last_report_request < minutes * 60:
            return
        if state.last_report is not None and datetime.now(UTC) - state.last_report < timedelta(minutes=minutes):
            return
        self._last_report_request = now
        self.config_entry.async_create_background_task(
            self.hass, self._async_request_report(), f"{DOMAIN}_request_report"
        )

    async def _async_request_report(self) -> None:
        try:
            outcome = await self._commands.refresh()
        except SalusAuthError:
            self.config_entry.async_start_reauth(self.hass)
            return
        if outcome is Outcome.CONFIRMED:
            await self.async_refresh()
        else:
            _LOGGER.debug("No fresh report from thermostat %s: %s", self.device.serial, outcome.value)

    def _check_override_expiry(self, state: SalusState) -> None:
        """Return to the schedule when a new period starts, like the official app.

        A temperature change in schedule mode sets A88=1 ("temp hold"). The app
        writes A88=0 when the next schedule period begins; without this the
        override would last until the user cancels it.
        """
        now = state.thermostat_time
        previous, self._last_override_check = self._last_override_check, now
        if not state.override_active or previous is None:
            return
        if not self.config_entry.options.get(CONF_AUTO_RESUME, DEFAULT_AUTO_RESUME):
            return
        if now - previous > timedelta(hours=1):
            return
        week = state.week
        day = previous.date()
        while day <= now.date():
            for period in week[day.weekday()]:
                start = datetime.combine(day, period.start)
                if previous < start <= now:
                    _LOGGER.debug("Schedule period %s started, ending temporary override", start)
                    self.config_entry.async_create_background_task(
                        self.hass, self._async_end_override(previous), f"{DOMAIN}_resume_schedule"
                    )
                    return
            day += timedelta(days=1)

    async def async_write(self, *steps: Step) -> None:
        """Write attribute groups one request at a time and check that the thermostat applied them."""
        try:
            outcome = await self._commands.run(list(steps), self._apply_locally)
        except SalusAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(f"Salus login failed: {err}") from err
        except SalusError as err:
            await self.async_refresh()
            raise HomeAssistantError(f"Could not update the thermostat: {err}") from err
        if outcome is Outcome.SUPERSEDED:
            return
        await self.async_refresh()
        if outcome is Outcome.REJECTED:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_not_applied"
            )
        if outcome is Outcome.UNCONFIRMED:
            _LOGGER.warning(
                "The Salus cloud accepted %s but thermostat %s did not report back; it may apply it later",
                steps,
                self.device.serial,
            )

    def _with_values(self, attributes: dict[str, Attribute], values: Mapping[str, str | int]) -> dict[str, Attribute]:
        return attributes | {
            name: Attribute(str(value), attributes.get(name, Attribute("", 0)).updated)
            for name, value in values.items()
        }

    def _apply_locally(self, values: Step) -> None:
        if self.data is None:
            return
        self.async_set_updated_data(
            replace(self.data, attributes=self._with_values(self.data.attributes, values))
        )

    async def _async_end_override(self, checked: datetime | None) -> None:
        try:
            await self.async_write({ATTR_TEMP_HOLD: 0})
        except HomeAssistantError as err:
            _LOGGER.warning("Could not end the temporary override, trying again: %s", err)
            self._last_override_check = checked
