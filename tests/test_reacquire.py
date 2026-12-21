"""Regression tests for restoring the MPPT temperature limit."""

from unittest.mock import AsyncMock, Mock, call

import pytest
from homeassistant.exceptions import ServiceValidationError
from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusIOException
from pymodbus.pdu import ExceptionResponse
from pymodbus.pdu.bit_message import ReadDiscreteInputsResponse
from pymodbus.pdu.register_message import (
    ReadHoldingRegistersResponse,
    ReadInputRegistersResponse,
    WriteMultipleRegistersResponse,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zepever import epever_com
from custom_components.zepever.coordinator import EpeverDataUpdateCoordinator


@pytest.fixture
def modbus_client(monkeypatch):
    """Use a mock client with a connection state and no network traffic."""
    client = Mock(spec=ModbusTcpClient, connected=False)

    def connect():
        client.connected = True
        return True

    def close():
        client.connected = False

    client.connect.side_effect = connect
    client.close.side_effect = close
    client.read_input_registers.return_value = ExceptionResponse(4, 2)
    monkeypatch.setattr(epever_com, "ModbusTcpClient", Mock(return_value=client))
    monkeypatch.setattr(epever_com.time, "sleep", Mock())
    return client


async def test_lost_final_snapshot_keeps_cooldown(hass, modbus_client):
    """A missing log snapshot after verified restoration must not invite a retry."""
    entry = MockConfigEntry(
        domain="zepever", data={"device_address": "mock", "device_port": 502}
    )
    coordinator = EpeverDataUpdateCoordinator(hass, entry)
    coordinator.async_request_refresh = AsyncMock()
    register = epever_com.TEMP_LIMIT_REGISTER
    disabled = epever_com.TEMP_LIMIT_DISABLE_VALUE
    modbus_client.read_holding_registers.side_effect = [
        ReadHoldingRegistersResponse(registers=[value])
        for value in (8200, disabled, 8200)
    ]
    modbus_client.write_registers.return_value = WriteMultipleRegistersResponse(
        address=register, count=1
    )
    modbus_client.read_discrete_inputs.return_value = ReadDiscreteInputsResponse(
        bits=[True]
    )
    snapshot = ReadInputRegistersResponse(registers=[2400, 100, 2400, 0])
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


def test_restore_after_disable_reply_is_lost(modbus_client):
    """Restore the original limit if the disable applied but its reply timed out."""
    register = epever_com.TEMP_LIMIT_REGISTER
    original = 8200
    value = original

    def read_limit(*, address, count, device_id):
        assert (address, count, device_id) == (register, 1, 7)
        return ReadHoldingRegistersResponse(registers=[value])

    def write_limit(address, values, *, device_id):
        nonlocal value
        assert (address, device_id) == (register, 7)
        (value,) = values
        if value == epever_com.TEMP_LIMIT_DISABLE_VALUE:
            raise ModbusIOException("disable reply timed out")
        return WriteMultipleRegistersResponse(address=register, count=1)

    modbus_client.read_holding_registers.side_effect = read_limit
    modbus_client.write_registers.side_effect = write_limit

    with pytest.raises(RuntimeError, match="Restored temperature limit to 8200"):
        epever_com.force_mppt_reacquire("mock", 502, unit_id=7)

    assert value == original
    assert modbus_client.mock_calls == [
        call.connect(),
        call.send(epever_com._INIT_SEQUENCE),
        call.read_holding_registers(address=register, count=1, device_id=7),
        call.read_input_registers(address=0x3100, count=4, device_id=7),
        call.write_registers(
            register, [epever_com.TEMP_LIMIT_DISABLE_VALUE], device_id=7
        ),
        call.close(),
        call.connect(),
        call.send(epever_com._INIT_SEQUENCE),
        call.write_registers(register, [original], device_id=7),
        call.read_holding_registers(address=register, count=1, device_id=7),
        call.close(),
    ]


def test_disable_refusal_does_not_restore(modbus_client):
    """An explicit Modbus refusal requires only the initial write."""
    modbus_client.read_holding_registers.return_value = ReadHoldingRegistersResponse(
        registers=[8200]
    )
    modbus_client.write_registers.return_value = ExceptionResponse(16, 2)

    with pytest.raises(RuntimeError, match="Device rejected the disable write"):
        epever_com.force_mppt_reacquire("mock", 502)

    modbus_client.write_registers.assert_called_once_with(
        epever_com.TEMP_LIMIT_REGISTER,
        [epever_com.TEMP_LIMIT_DISABLE_VALUE],
        device_id=1,
    )


def test_restore_retries_initialization_and_checks_readback(modbus_client):
    """Retry a failed handshake and a write that the controller ignored."""
    register = epever_com.TEMP_LIMIT_REGISTER
    modbus_client.send.side_effect = [OSError("initialization failed"), 4, 4]
    modbus_client.write_registers.return_value = WriteMultipleRegistersResponse(
        address=register, count=1
    )
    modbus_client.read_holding_registers.side_effect = [
        ReadHoldingRegistersResponse(registers=[epever_com.TEMP_LIMIT_DISABLE_VALUE]),
        ReadHoldingRegistersResponse(registers=[8200]),
    ]

    epever_com._restore_temp_limit(modbus_client, 7, 8200)

    assert modbus_client.connect.call_count == 3
    assert modbus_client.send.call_args_list == [call(epever_com._INIT_SEQUENCE)] * 3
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
    modbus_client.send.assert_not_called()
    modbus_client.write_registers.assert_not_called()
