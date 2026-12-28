"""Send attribute writes and check that the thermostat applied them. No Home Assistant imports."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from enum import Enum
import logging
import time

from .api import Attribute, Device, SalusApi, SalusAuthError, SalusError
from .const import (
    ATTR_REFRESH,
    ATTR_ROOM_TEMP,
    COMMAND_ATTEMPTS,
    CONFIRM_POLL_INTERVAL,
    CONFIRM_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)

type Step = dict[str, str | int]


class Outcome(Enum):
    """What is known about a command once the confirmation ends."""

    CONFIRMED = "confirmed"  # a fresh thermostat report carries the new values
    REJECTED = "rejected"  # a fresh thermostat report carries other values
    UNCONFIRMED = "unconfirmed"  # the cloud accepted it, the thermostat did not report in time
    SUPERSEDED = "superseded"  # a newer command took over the confirmation


def normalise(value: str | int) -> str:
    """Schedules can come back with XML entities still escaped."""
    return str(value).replace("&lt;", "<").replace("&gt;", ">").strip()


class CommandRunner:
    """Serialises the commands of one thermostat.

    A newer command does not wait for the confirmation of the previous one: it
    takes it over, and checks (and resends if needed) the values of both.
    """

    def __init__(self, api: SalusApi, device: Device, request_lock: asyncio.Lock) -> None:
        self._api = api
        self._device = device
        self._request_lock = request_lock  # shared by the account
        self._send_lock = asyncio.Lock()  # keeps the steps of a command together
        self._generation = 0
        self._steps: list[Step] = []

    @property
    def pending(self) -> dict[str, str]:
        """Values written but not confirmed yet."""
        return {name: str(value) for step in self._steps for name, value in step.items()}

    async def run(self, steps: list[Step], on_sent: Callable[[Step], None]) -> Outcome:
        """Write the steps in order, then confirm them; resend once if they were not applied."""
        async with self._send_lock:
            self._generation += 1
            generation = self._generation
            self._steps = [*self._steps, *steps]
            try:
                await self._send(steps, on_sent)
            except BaseException:
                if generation == self._generation:
                    self._steps = []
                raise
        try:
            for attempt in range(1, COMMAND_ATTEMPTS + 1):
                outcome = await self._confirm(generation)
                if outcome is not Outcome.REJECTED or attempt == COMMAND_ATTEMPTS:
                    return outcome
                _LOGGER.debug("Thermostat %s did not apply %s, sending it again", self._device.serial, self.pending)
                async with self._send_lock:
                    if generation != self._generation:
                        return Outcome.SUPERSEDED
                    await self._send(self._steps, on_sent)
            raise AssertionError("unreachable")
        finally:
            if generation == self._generation:
                self._steps = []

    async def refresh(self) -> Outcome:
        """Ask the thermostat for a fresh report, unless a command is already doing it."""
        if self._send_lock.locked() or self._steps:
            return Outcome.SUPERSEDED
        return await self.run([], lambda step: None)

    async def _write(self, values: Step) -> bool:
        async with self._request_lock:
            await self._api.set_attributes(self._device, values)
        return True

    async def _send(self, steps: list[Step], on_sent: Callable[[Step], None]) -> None:
        for step in steps:
            await self._write(step)
            on_sent(step)

    async def _attempt[T](self, call: Awaitable[T]) -> T | None:
        """Await a call of the confirmation, where a lost request is not a failure."""
        try:
            return await call
        except SalusAuthError:
            raise
        except SalusError as err:
            _LOGGER.debug("Request failed during the confirmation: %s", err)
            return None

    async def _confirm(self, generation: int) -> Outcome:
        """Ask for a fresh report (F=1) and compare it with the values written.

        The cloud shows a written value at once, so reading it back proves
        nothing. A room temperature newer than the F write does: the thermostat
        has synced since.
        """
        asked = False
        marker: int | None = None
        reported = False
        try:
            deadline = time.monotonic() + CONFIRM_TIMEOUT
            while True:
                # Without a new F write, its old time would make any report look fresh.
                asked = asked or bool(await self._attempt(self._write({ATTR_REFRESH: 1})))
                result = await self._attempt(self._api.get_attributes(self._device)) if asked else None
                if generation != self._generation:
                    return Outcome.SUPERSEDED
                if result is not None:
                    attributes, _ = result
                    if marker is None:
                        marker = attributes.get(ATTR_REFRESH, Attribute("", 0)).updated
                    if attributes.get(ATTR_ROOM_TEMP, Attribute("", 0)).updated > marker:
                        reported = True
                        if self._applied(attributes):
                            return Outcome.CONFIRMED
                if time.monotonic() >= deadline:
                    return Outcome.REJECTED if reported else Outcome.UNCONFIRMED
                await asyncio.sleep(CONFIRM_POLL_INTERVAL)
        finally:
            if generation == self._generation:
                await self._attempt(self._write({ATTR_REFRESH: 0}))

    def _applied(self, attributes: dict[str, Attribute]) -> bool:
        return all(
            name in attributes and normalise(attributes[name].value) == normalise(value)
            for name, value in self.pending.items()
        )
