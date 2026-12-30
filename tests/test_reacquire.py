"""Regression tests for restoring the MPPT temperature limit."""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from pymodbus.exceptions import ModbusIOException
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zepever import epever_com
from custom_components.zepever.coordinator import (
    EpeverDataUpdateCoordinator,
    temp_limit_store,
)

REGISTER = epever_com.TEMP_LIMIT_REGISTER
DISABLED = epever_com.TEMP_LIMIT_DISABLE_VALUE
DISABLED_UNTIL_0_7_5 = 1000
# The test harness replaces these with an in-memory fake for every test.
REAL_STORE_METHODS = {
    name: getattr(Store, name)
    for name in ("_async_load", "_async_write_data", "async_remove")
}


def response(function_code, registers=(), bits=()):
    """Reply of a mocked client; pymodbus renames its own classes."""
    return SimpleNamespace(
        function_code=function_code,
        registers=registers,
        bits=bits,
        isError=lambda: function_code > 0x80,
    )


@pytest.fixture
def modbus_client(monkeypatch):
    """Use a mock client with a connection state and no network traffic."""
    client = Mock(spec=epever_com.EpeverClient, connected=False)

    def connect():
        client.connected = True
        return True

    def close():
        client.connected = False

    client.connect.side_effect = connect
    client.close.side_effect = close
    client.read_input_registers.return_value = response(0x84)
    monkeypatch.setattr(epever_com, "EpeverClient", Mock(return_value=client))
    monkeypatch.setattr(epever_com.time, "sleep", Mock())
    return client


@pytest.fixture
def storage(hass, tmp_path):
    """Use real files, so what is on disk can be checked."""
    hass.config.config_dir = str(tmp_path)
    # Undone before the harness removes its own patches, unlike monkeypatch.
    with pytest.MonkeyPatch.context() as patch:
        for name, method in REAL_STORE_METHODS.items():
            patch.setattr(Store, name, method)
        yield


@pytest.fixture
def entry(hass, storage, tracer_dongle, monkeypatch):
    """Config entry of a Tracer whose limit is not the factory default."""
    monkeypatch.setattr(epever_com, "_TRIP_TIMEOUT_SECONDS", 0)
    # Shorten the waits, but keep the pause the dongle needs after connecting.
    pause, sleep = epever_com._INIT_PAUSE_SECONDS, epever_com.time.sleep
    monkeypatch.setattr(epever_com.time, "sleep", lambda s: sleep(min(s, pause)))
    tracer_dongle.registers[REGISTER] = 8200
    entry = MockConfigEntry(
        domain="zepever",
        data={"device_address": "127.0.0.1", "device_port": tracer_dongle.port},
    )
    entry.add_to_hass(hass)
    return entry


def saved_limit(hass, entry):
    """Return the limit in the storage file, None without a file."""
    path = Path(temp_limit_store(hass, entry).path)
    return json.loads(path.read_text())["data"]["limit"] if path.exists() else None


async def test_interrupted_toggle_is_restored_at_next_setup(
    hass, entry, tracer_dongle, monkeypatch
):
    """A restart while the limit is lowered puts back exactly the saved limit."""
    on_disk = []
    original_read = epever_com._read_temp_limit

    def read_limit(client, unit_id):
        on_disk.append(saved_limit(hass, entry))
        return original_read(client, unit_id)

    with monkeypatch.context() as patch:
        patch.setattr(epever_com, "_read_temp_limit", read_limit)
        patch.setattr(
            epever_com, "_restore_temp_limit", Mock(side_effect=RuntimeError("killed"))
        )
        with pytest.raises(HomeAssistantError, match="killed"):
            await EpeverDataUpdateCoordinator(hass, entry).async_force_mppt_reacquire(5)
    # Read before saving, then right after the disable write.
    assert on_disk == [None, 8200]
    assert tracer_dongle.writes == [(REGISTER, DISABLED)]

    assert await hass.config_entries.async_setup(entry.entry_id)
    assert tracer_dongle.writes == [(REGISTER, DISABLED), (REGISTER, 8200)]
    assert saved_limit(hass, entry) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.fixture
async def running_toggle(hass, entry, tracer_dongle, monkeypatch):
    """Service call paused while the limit is lowered, and the event to resume it."""
    lowered, resume = asyncio.Event(), threading.Event()

    def trip(client, unit_id):
        hass.loop.call_soon_threadsafe(lowered.set)
        assert resume.wait(5)
        return True

    monkeypatch.setattr(epever_com, "_TRIP_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(epever_com, "_over_temp_tripped", trip)
    assert await hass.config_entries.async_setup(entry.entry_id)
    service_call = hass.async_create_task(
        hass.services.async_call("zepever", "force_mppt_reacquire", {}, blocking=True)
    )
    await asyncio.wait_for(lowered.wait(), 5)
    assert tracer_dongle.registers[REGISTER] == DISABLED
    yield service_call, resume
    resume.set()


async def test_cancelled_call_keeps_the_lock_until_restored(
    hass, entry, tracer_dongle, running_toggle
):
    """A restarted automation must not let other requests in mid-toggle."""
    service_call, resume = running_toggle
    coordinator = entry.runtime_data
    service_call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await service_call
    assert coordinator.modbus_lock.locked()

    resume.set()
    await coordinator.async_wait_for_reacquire()
    assert not coordinator.modbus_lock.locked()
    assert tracer_dongle.registers[REGISTER] == 8200
    assert saved_limit(hass, entry) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("cancel_call", [False, True])
@pytest.mark.parametrize("action", ["async_reload", "async_remove"])
async def test_reload_and_removal_wait_for_a_running_toggle(
    hass, entry, tracer_dongle, running_toggle, action, cancel_call
):
    """The saved limit stays until the toggle itself has restored it."""
    service_call, resume = running_toggle
    if cancel_call:
        service_call.cancel()
    request = hass.async_create_task(
        getattr(hass.config_entries, action)(entry.entry_id)
    )
    await asyncio.wait([request], timeout=0.2)
    # Not just setup waiting for the adapter, which serves one client at a time.
    assert entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS
    assert saved_limit(hass, entry) == 8200
    assert tracer_dongle.writes == [(REGISTER, DISABLED)]

    resume.set()
    await request
    assert tracer_dongle.writes == [(REGISTER, DISABLED), (REGISTER, 8200)]
    assert saved_limit(hass, entry) is None
    await asyncio.wait([service_call])
    assert service_call.cancelled() is cancel_call
    if action == "async_reload":
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_setup_keeps_a_limit_changed_since(hass, entry, tracer_dongle):
    """A saved limit must not overwrite a value that is not the disable value."""
    await temp_limit_store(hass, entry).async_save({"limit": 8200})
    tracer_dongle.registers[REGISTER] = 7500

    assert await hass.config_entries.async_setup(entry.entry_id)
    assert tracer_dongle.writes == []
    assert saved_limit(hass, entry) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_setup_without_saved_limit_leaves_the_register_alone(
    hass, entry, tracer_dongle
):
    """Nothing is read or written when no restore is pending."""
    tracer_dongle.registers[REGISTER] = DISABLED

    assert await hass.config_entries.async_setup(entry.entry_id)
    assert tracer_dongle.writes == []
    assert all(address != REGISTER for _, address, _ in tracer_dongle.requests)
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("lowered", [DISABLED, DISABLED_UNTIL_0_7_5])
async def test_setup_is_retried_until_the_limit_is_restored(
    hass, entry, tracer_dongle, lowered
):
    """A failed restore keeps the saved limit and has setup retried."""
    await temp_limit_store(hass, entry).async_save({"limit": 8200})
    tracer_dongle.registers[REGISTER] = lowered
    tracer_dongle.refuse_writes.add(REGISTER)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert saved_limit(hass, entry) == 8200

    tracer_dongle.refuse_writes.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert tracer_dongle.registers[REGISTER] == 8200
    assert saved_limit(hass, entry) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("lowered", [DISABLED, DISABLED_UNTIL_0_7_5])
async def test_unknown_original_limit_writes_nothing(
    hass, entry, tracer_dongle, lowered
):
    """The disable value without a saved limit must not lead to a guess."""
    tracer_dongle.registers[REGISTER] = lowered

    with pytest.raises(HomeAssistantError, match="original limit is not known"):
        await EpeverDataUpdateCoordinator(hass, entry).async_force_mppt_reacquire(5)
    assert tracer_dongle.writes == []


@pytest.mark.parametrize("lowered", [DISABLED, DISABLED_UNTIL_0_7_5])
async def test_next_toggle_restores_the_saved_limit(
    hass, entry, tracer_dongle, lowered
):
    """Running the action again recovers the saved limit, not a default."""
    await temp_limit_store(hass, entry).async_save({"limit": 8200})
    tracer_dongle.registers[REGISTER] = lowered

    # The simulated controller never trips, so the toggle itself fails.
    with pytest.raises(HomeAssistantError, match="did not trip"):
        await EpeverDataUpdateCoordinator(hass, entry).async_force_mppt_reacquire(5)
    assert tracer_dongle.writes[-1] == (REGISTER, 8200)


@pytest.mark.parametrize("leftover", [None, 7500])
async def test_failed_save_writes_nothing(
    hass, entry, tracer_dongle, monkeypatch, leftover
):
    """On a full disk, neither no limit nor an older one may count as saved."""
    if leftover is not None:
        await temp_limit_store(hass, entry).async_save({"limit": leftover})
    monkeypatch.setattr(
        "homeassistant.helpers.storage.write_utf8_file_atomic",
        Mock(side_effect=WriteError("disk full")),
    )
    with pytest.raises(HomeAssistantError, match="Could not save"):
        await EpeverDataUpdateCoordinator(hass, entry).async_force_mppt_reacquire(5)
    assert tracer_dongle.writes == []
    assert saved_limit(hass, entry) == leftover


async def test_shutdown_writes_nothing(hass, entry, tracer_dongle):
    """Store postpones writes during shutdown, so refuse to start."""
    hass.set_state(CoreState.stopping)
    try:
        with pytest.raises(HomeAssistantError, match="shutting down"):
            await EpeverDataUpdateCoordinator(hass, entry).async_force_mppt_reacquire(5)
    finally:
        hass.set_state(CoreState.running)
    assert tracer_dongle.writes == []


async def test_removing_the_entry_removes_the_saved_limit(hass, entry, caplog):
    """The limit is logged for manual recovery before its file is deleted."""
    await temp_limit_store(hass, entry).async_save({"limit": 8200})
    assert saved_limit(hass, entry) == 8200

    await hass.config_entries.async_remove(entry.entry_id)
    assert saved_limit(hass, entry) is None
    assert "back to 8200" in caplog.text


async def test_lost_final_snapshot_keeps_cooldown(hass, storage, modbus_client):
    """A missing log snapshot after verified restoration must not invite a retry."""
    entry = MockConfigEntry(
        domain="zepever", data={"device_address": "mock", "device_port": 502}
    )
    coordinator = EpeverDataUpdateCoordinator(hass, entry)
    coordinator.async_request_refresh = AsyncMock()
    register = epever_com.TEMP_LIMIT_REGISTER
    disabled = epever_com.TEMP_LIMIT_DISABLE_VALUE
    modbus_client.read_holding_registers.side_effect = [
        response(0x03, registers=[value]) for value in (8200, disabled, 8200)
    ]
    modbus_client.write_registers.return_value = response(0x10)
    modbus_client.read_discrete_inputs.return_value = response(0x02, bits=[True])
    snapshot = response(0x04, registers=[2400, 100, 2400, 0])
    modbus_client.read_input_registers.side_effect = [
        snapshot,
        snapshot,
        ModbusIOException("final reply lost"),
    ]

    await coordinator.async_force_mppt_reacquire(5)
    coordinator.async_request_refresh.assert_awaited_once()
    with pytest.raises(ServiceValidationError, match="retry in"):
        await coordinator.async_force_mppt_reacquire(5)
    assert modbus_client.write_registers.call_args_list == [
        call(register, [disabled], device_id=1),
        call(register, [8200], device_id=1),
    ]
    assert saved_limit(hass, entry) is None


def test_lost_replies_do_not_abort_the_toggle(modbus_client):
    """A trip check is repeated and a log snapshot is skipped."""
    modbus_client.read_holding_registers.side_effect = [
        response(0x03, registers=[value]) for value in (8200, DISABLED, 8200)
    ]
    modbus_client.write_registers.return_value = response(0x10)
    modbus_client.read_discrete_inputs.side_effect = [
        ModbusIOException("trip check lost"),
        response(0x02, bits=[True]),
    ]
    snapshot = response(0x04, registers=[2400, 100, 2400, 0])
    modbus_client.read_input_registers.side_effect = [
        snapshot,
        ModbusIOException("snapshot after the trip lost"),
        snapshot,
    ]

    result = epever_com.force_mppt_reacquire("mock", 502, 1, 5, None, Mock())

    assert result["trip_seconds"] is not None
    assert result["mid"] is None
    assert result["after"] is not None
    # Each lost reply ends its connection, so that it can't arrive later.
    assert modbus_client.close.call_count == 3
    # The dwell still follows the trip.
    assert epever_com.time.sleep.call_args_list[-1] == call(5)
    assert modbus_client.write_registers.call_args_list == [
        call(REGISTER, [DISABLED], device_id=1),
        call(REGISTER, [8200], device_id=1),
    ]


def test_late_replies_do_not_confirm_the_restore(modbus_client):
    """82.00 V reads like the limit, so a late PV reply could pass for it."""
    late = response(0x04, registers=[8200, 100, 8200, 0])
    modbus_client.read_holding_registers.side_effect = [
        response(0x03, registers=[8200]),
        response(0x03, registers=[DISABLED]),
        late,
        response(0x03, registers=[8200]),
    ]
    modbus_client.write_registers.side_effect = [
        response(0x10),
        late,
        response(0x10),
        response(0x10),
    ]
    modbus_client.read_discrete_inputs.return_value = response(0x02, bits=[True])

    epever_com.force_mppt_reacquire("mock", 502, 1, 5, None, Mock())

    # Repeated until the write and the readback were both really answered.
    assert modbus_client.write_registers.call_args_list == [
        call(REGISTER, [DISABLED], device_id=1),
        *[call(REGISTER, [8200], device_id=1)] * 3,
    ]
    assert modbus_client.read_holding_registers.call_count == 4


def test_late_refusal_of_a_read_does_not_hide_the_disable_write(modbus_client):
    """The limit was lowered, so it has to be restored."""
    modbus_client.read_holding_registers.side_effect = [
        response(0x03, registers=[value]) for value in (8200, DISABLED, 8200)
    ]
    modbus_client.write_registers.side_effect = [response(0x84), response(0x10)]
    modbus_client.read_discrete_inputs.return_value = response(0x02, bits=[True])

    epever_com.force_mppt_reacquire("mock", 502, 1, 5, None, Mock())

    assert modbus_client.write_registers.call_args_list[-1] == call(
        REGISTER, [8200], device_id=1
    )


def test_restore_after_disable_reply_is_lost(modbus_client):
    """Restore the original limit if the disable applied but its reply timed out."""
    register = epever_com.TEMP_LIMIT_REGISTER
    original = 8200
    value = original

    def read_limit(*, address, count, device_id):
        assert (address, count, device_id) == (register, 1, 7)
        return response(0x03, registers=[value])

    def write_limit(address, values, *, device_id):
        nonlocal value
        assert (address, device_id) == (register, 7)
        (value,) = values
        if value == epever_com.TEMP_LIMIT_DISABLE_VALUE:
            raise ModbusIOException("disable reply timed out")
        return response(0x10)

    modbus_client.read_holding_registers.side_effect = read_limit
    modbus_client.write_registers.side_effect = write_limit

    with pytest.raises(RuntimeError, match="Restored temperature limit to 8200"):
        epever_com.force_mppt_reacquire("mock", 502, 7, 5, None, Mock())

    assert value == original
    assert modbus_client.mock_calls == [
        call.connect(),
        call.read_holding_registers(address=register, count=1, device_id=7),
        call.read_input_registers(address=0x3100, count=4, device_id=7),
        call.write_registers(
            register, [epever_com.TEMP_LIMIT_DISABLE_VALUE], device_id=7
        ),
        call.close(),
        call.connect(),
        call.write_registers(register, [original], device_id=7),
        call.read_holding_registers(address=register, count=1, device_id=7),
        call.close(),
    ]


def test_disable_refusal_does_not_restore(modbus_client):
    """An explicit Modbus refusal requires only the initial write."""
    modbus_client.read_holding_registers.return_value = response(0x03, registers=[8200])
    modbus_client.write_registers.return_value = response(0x90)

    with pytest.raises(RuntimeError, match="Device rejected the disable write"):
        epever_com.force_mppt_reacquire("mock", 502, 1, 5, None, Mock())

    modbus_client.write_registers.assert_called_once_with(
        epever_com.TEMP_LIMIT_REGISTER,
        [epever_com.TEMP_LIMIT_DISABLE_VALUE],
        device_id=1,
    )


def test_restore_retries_connecting_and_checks_readback(modbus_client):
    """Retry a failed connection and a write that the controller ignored."""
    register = epever_com.TEMP_LIMIT_REGISTER
    modbus_client.connect.side_effect = [OSError("connection failed"), True, True]
    modbus_client.write_registers.return_value = response(0x10)
    modbus_client.read_holding_registers.side_effect = [
        response(0x03, registers=[epever_com.TEMP_LIMIT_DISABLE_VALUE]),
        response(0x03, registers=[8200]),
    ]

    epever_com._restore_temp_limit(modbus_client, 7, 8200)

    assert modbus_client.connect.call_count == 3
    assert (
        modbus_client.write_registers.call_args_list
        == [call(register, [8200], device_id=7)] * 2
    )
    assert modbus_client.read_holding_registers.call_count == 2


def test_restore_stops_after_retry_limit(modbus_client):
    """Report manual recovery instructions if reconnects keep failing."""
    modbus_client.connect.side_effect = OSError("connection failed")

    with pytest.raises(RuntimeError, match="Write 8200 to 0x9019 manually to recover"):
        epever_com._restore_temp_limit(modbus_client, 7, 8200)

    assert modbus_client.connect.call_count == epever_com._RESTORE_ATTEMPTS
    modbus_client.write_registers.assert_not_called()
