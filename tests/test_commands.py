"""Tests of the confirmed commands and of the API error handling, against a fake cloud.

No Home Assistant needed. aiohttp is replaced by a stub when it is not installed.
"""

import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import types

import pytest

if importlib.util.find_spec("aiohttp") is None and "aiohttp" not in sys.modules:
    stub = types.ModuleType("aiohttp")
    stub.ClientError = type("ClientError", (Exception,), {})
    stub.ClientSession = object
    stub.ClientTimeout = lambda total: total
    sys.modules["aiohttp"] = stub


def _run_async(coroutine):
    """Like asyncio.run, but leaves the current event loop to the Home Assistant fixtures."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


PACKAGE = "salus_rt310i_commands_test"
PACKAGE_DIR = Path(__file__).parent.parent / "custom_components" / "salus_rt310i"


def _load(name: str):
    package = sys.modules.setdefault(PACKAGE, types.ModuleType(PACKAGE))
    package.__path__ = [str(PACKAGE_DIR)]
    return importlib.import_module(f"{PACKAGE}.{name}")


api = _load("api")
commands = _load("commands")
Outcome = commands.Outcome
DEVICE = api.Device("1000", "SRT00000001", "386")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(commands, "CONFIRM_POLL_INTERVAL", 0.001)
    monkeypatch.setattr(commands, "CONFIRM_TIMEOUT", 0.05)
    monkeypatch.setattr(api, "READ_RETRY_DELAYS", (0, 0))


class FakeCloud:
    """The cloud shows writes at once; the thermostat reports what it really applied."""

    def __init__(self, drop=0, asleep=False, fail_reads=0, fail_refresh=0):
        self.device = {"A84": "1900", "A85": "1800", "A88": "0", "A92": "0"}
        self.shadow = {k: (v, 1) for k, v in self.device.items()} | {"F": ("0", 0)}
        self.clock = 10
        self.drop, self.asleep = drop, asleep
        self.fail_reads, self.fail_refresh = fail_reads, fail_refresh
        self.writes = []

    async def set_attributes(self, device, values):
        await asyncio.sleep(0)
        if "F" in values and self.fail_refresh:
            self.fail_refresh -= 1
            raise api.SalusConnectionError("lost")
        self.clock += 1
        self.writes.append(dict(values))
        self.shadow.update({k: (str(v), self.clock) for k, v in values.items()})
        if "F" not in values:
            if self.drop:
                self.drop -= 1
            else:
                self.device.update({k: str(v) for k, v in values.items()})

    async def get_attributes(self, device):
        await asyncio.sleep(0)
        if self.fail_reads:
            self.fail_reads -= 1
            raise api.SalusConnectionError("lost")
        self.clock += 1
        snapshot = {k: api.Attribute(v, t) for k, (v, t) in self.shadow.items()}
        if self.shadow["F"][0] == "1" and not self.asleep:
            self.shadow.update({k: (v, self.clock) for k, v in self.device.items()})
        return snapshot, True


def _run(cloud, *steps):
    async def go():
        runner = commands.CommandRunner(cloud, DEVICE, asyncio.Lock())
        outcome = await runner.run(list(steps), lambda step: None)
        assert runner.pending == {}
        return outcome

    return _run_async(go())


def _commands(cloud):
    return [w for w in cloud.writes if "F" not in w]


def test_confirmed_by_a_fresh_report():
    cloud = FakeCloud()
    assert _run(cloud, {"A85": 2150, "A88": 1}) is Outcome.CONFIRMED
    assert _commands(cloud) == [{"A85": 2150, "A88": 1}]
    assert cloud.writes[-1] == {"F": 0}


def test_lost_command_is_sent_again():
    cloud = FakeCloud(drop=1)
    assert _run(cloud, {"A85": 2150}) is Outcome.CONFIRMED
    assert len(_commands(cloud)) == 2
    assert cloud.device["A85"] == "2150"


def test_command_never_applied_is_rejected():
    cloud = FakeCloud(drop=99)
    assert _run(cloud, {"A85": 2150}) is Outcome.REJECTED
    assert cloud.writes[-1] == {"F": 0}


def test_silent_thermostat_is_unconfirmed():
    cloud = FakeCloud(asleep=True)
    assert _run(cloud, {"A85": 2150}) is Outcome.UNCONFIRMED
    assert len(_commands(cloud)) == 1


def test_lost_requests_do_not_end_the_confirmation():
    assert _run(FakeCloud(fail_reads=3), {"A85": 2150}) is Outcome.CONFIRMED


def test_old_report_does_not_confirm_when_the_refresh_request_fails():
    assert _run(FakeCloud(fail_refresh=10**6, drop=99), {"A85": 2150}) is Outcome.UNCONFIRMED


def test_newer_command_takes_over():
    cloud = FakeCloud()

    async def go():
        runner = commands.CommandRunner(cloud, DEVICE, asyncio.Lock())
        first = asyncio.create_task(runner.run([{"A92": 1}], lambda step: None))
        while not _commands(cloud):
            await asyncio.sleep(0)
        second = asyncio.create_task(runner.run([{"A85": 2000}], lambda step: None))
        return await asyncio.gather(first, second)

    assert _run_async(go()) == [Outcome.SUPERSEDED, Outcome.CONFIRMED]
    assert (cloud.device["A92"], cloud.device["A85"]) == ("1", "2000")


def test_refresh_brings_a_fresh_report():
    cloud = FakeCloud()
    cloud.device["A84"] = "2050"

    async def go():
        return await commands.CommandRunner(cloud, DEVICE, asyncio.Lock()).refresh()

    assert _run_async(go()) is Outcome.CONFIRMED
    assert cloud.writes == [{"F": 1}, {"F": 0}]
    assert cloud.shadow["A84"][0] == "2050"


def test_refresh_leaves_a_running_command_alone():
    cloud = FakeCloud(drop=99)

    async def go():
        runner = commands.CommandRunner(cloud, DEVICE, asyncio.Lock())
        command = asyncio.create_task(runner.run([{"A85": 2150}], lambda step: None))
        await asyncio.sleep(0)
        during_send = await runner.refresh()
        while {"F": 1} not in cloud.writes:
            await asyncio.sleep(0)
        during_confirmation = await runner.refresh()
        return during_send, during_confirmation, await command

    assert _run_async(go()) == (Outcome.SUPERSEDED, Outcome.SUPERSEDED, Outcome.REJECTED)


def test_command_takes_over_a_refresh():
    cloud = FakeCloud()

    async def go():
        runner = commands.CommandRunner(cloud, DEVICE, asyncio.Lock())
        refresh = asyncio.create_task(runner.refresh())
        while not cloud.writes:
            await asyncio.sleep(0)
        return await runner.run([{"A85": 2150}], lambda step: None), await refresh

    assert _run_async(go()) == (Outcome.CONFIRMED, Outcome.SUPERSEDED)
    assert cloud.device["A85"] == "2150"
    assert cloud.shadow["F"][0] == "0"


def test_escaped_schedule_matches():
    assert commands.normalise("0&lt;0D") == commands.normalise("0<0D")


class FakeSession:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0

    def post(self, url, **kwargs):
        self.calls += 1
        answer = self.answers.pop(0)

        class Response:
            async def __aenter__(self):
                if isinstance(answer, Exception):
                    raise answer
                self.status, self.body = answer
                return self

            async def __aexit__(self, *args):
                return False

            async def text(self):
                return self.body

        return Response()


LOGIN = (200, json.dumps({"securityToken": "t", "userId": 42}))
DEVICES = (200, "<r><devList><devId>1000</devId><devName>SRT1</devName><typeId>386</typeId></devList></r>")


def _client(*answers):
    session = FakeSession(*answers)
    return session, api.SalusApi(session, "user@example.com", "hash")


@pytest.mark.parametrize("answer", [(500, '{"message": "oops"}'), (502, "<html>Bad gateway</html>"), (200, "[]")])
def test_server_error_at_login_is_not_a_wrong_password(answer):
    _, client = _client(answer)
    with pytest.raises(api.SalusConnectionError):
        _run_async(client.login())


@pytest.mark.parametrize("answer", [(403, '{"errorCode": 101, "errorMessage": "no"}'), (401, "{}")])
def test_wrong_password(answer):
    _, client = _client(answer)
    with pytest.raises(api.SalusAuthError):
        _run_async(client.login())


def test_reads_are_tried_again():
    session, client = _client(LOGIN, (502, "Bad gateway"), TimeoutError(), DEVICES)
    assert [d.serial for d in _run_async(client.get_devices())] == ["SRT1"]
    assert session.calls == 4


def test_expired_token_logs_in_again():
    expired = (500, "<requestFault><errorCode>106</errorCode><errorMsg>Invalid token</errorMsg></requestFault>")
    session, client = _client(LOGIN, expired, LOGIN, DEVICES)
    assert len(_run_async(client.get_devices())) == 1
    assert session.calls == 4
