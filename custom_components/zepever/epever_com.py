"""Simple Modbus communication for Epever devices."""

import logging
import time
from collections.abc import Callable
from typing import Any

from pymodbus import FramerType
from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusException

from .const import (
    BATTERY_VOLTAGE_STATUS_LOW_VOLTAGE_DISCONNECT,
    BATTERY_VOLTAGE_STATUSES,
    CHARGING_STATUSES,
)

_LOGGER = logging.getLogger(__name__)

# Magic init sequence required by the Epever WiFi dongle after connect,
# before any read/write.
_INIT_SEQUENCE = bytes.fromhex("20020000")
# The dongle ignores a request that arrives together with the init sequence.
_INIT_PAUSE_SECONDS = 0.25

# Load output controls from the Epever B-series protocol.
LOAD_CONTROL_MODE_REGISTER = 0x903D
MANUAL_LOAD_COIL = 0x0002
_LOAD_STATE_TIMEOUT_SECONDS = 3
_LOAD_STATE_POLL_SECONDS = 0.25
_LOW_VOLTAGE_DISCONNECT_ERROR = (
    "Cannot turn on manual load: controller reports low-voltage disconnect "
    "(battery status 3). The battery may be disconnected or below the "
    "configured reconnect voltage"
)

# All holding-register writes go through write_registers (FC 0x10, write
# multiple). EPEVER's own protocol spec lists only 0x01/0x02/0x03/0x04/0x05/
# 0x10 as supported, and titles the settings block "Read Holding Register
# (0x03) and Write Multiple Holding Register (0x10)" — FC 0x06 (write single)
# is undocumented. The test device tolerates 0x06, but a Tracer-AN 30A rejects
# it with IllegalDataAddress (issue #4), so use the documented function code.
#
# Controller inner temperature upper limit (x100 °C). Lowering it below the
# actual controller temperature fakes an over-temperature condition: the
# protection loop (evaluated roughly every 10 s) halts PV production and
# releases the array to open-circuit voltage; restoring the original value
# clears the fault and the controller re-engages with a fresh MPPT sweep
# (~30-60 s). Verified on the test device 2026-07-03. The documented coil 0
# "charging device on/off" and 0x901B (power component limit, works on BN
# units) are both no-ops on Tracer AN hardware — see
# docs/epever_mppt_reacquire_experiment.md.
TEMP_LIMIT_REGISTER = 0x9019
# -50.00 °C as a signed 16-bit value: below any controller temperature.
TEMP_LIMIT_DISABLE_VALUE = 60536
# Up to 0.7.5 it was 1000 (10.00 °C), which an interrupted toggle may have left.
_TEMP_LIMIT_DISABLE_VALUES = (TEMP_LIMIT_DISABLE_VALUE, 1000)
_TEMP_LIMIT_SANE_RANGE = (6000, 10000)

# Discrete input: "over temperature inside the device" — flips on when the
# protection trips, cleanly and irradiance-independently.
OVER_TEMP_FLAG_ADDRESS = 0x2000

_TRIP_TIMEOUT_SECONDS = 30
_TRIP_POLL_SECONDS = 2
_RESTORE_ATTEMPTS = 5


class EpeverClient(ModbusTcpClient):
    """Modbus RTU over TCP client that starts every connection as the dongle needs.

    ModbusTcpClient.send() fails in pymodbus 3.17, so the init sequence is sent
    in place of a request that expects no response.
    """

    def __init__(self, host: str, port: int) -> None:
        """Initialize without connecting."""
        super().__init__(
            host,
            port=port,
            retries=1,
            framer=FramerType.RTU,
            trace_packet=self._replace_with_init_sequence,
        )
        self._init_pending = False

    def connect(self) -> bool:
        """Connect if needed; pymodbus also calls this before every request."""
        if self.connected:
            return True
        if not super().connect():
            return False
        self._init_pending = True
        try:
            self.read_input_registers(address=0x3100, no_response_expected=True)
        except Exception:
            # Left open, it would be used without the init sequence.
            self.close()
            raise
        time.sleep(_INIT_PAUSE_SECONDS)
        return True

    def _replace_with_init_sequence(self, sending: bool, data: bytes) -> bytes:
        if sending and self._init_pending:
            self._init_pending = False
            return _INIT_SEQUENCE
        return data


def get_pv_voltage(host: str, port: int, unit_id: int = 1) -> float | None:
    """Retrieve the current PV voltage from the Epever device over Modbus TCP.

    Args:
        host: IP address of the Epever device.
        port: Modbus TCP port of the device.
        unit_id: Modbus unit ID of the device.

    Returns:
        PV voltage in volts, or None if an error occurs.
    """
    client = EpeverClient(host, port)

    try:
        if not client.connect():
            return None

        # Read input register 0x3100 for PV voltage
        result = client.read_input_registers(address=0x3100, count=19)

        if result.isError():
            return None

        # PV voltage is scaled by dividing by 100 (register value / 100 = volts)
        return result.registers[0] / 100.0

    except (ConnectionError, TimeoutError, ValueError):
        return None
    finally:
        client.close()


class EpeverReadError(Exception):
    """A poll segment failed at the transport level (no/garbled response).

    Carries the segment label so logs show which read keeps failing — a
    single segment failing repeatedly points at the firmware, random
    segments point at the link.
    """

    def __init__(self, segment: str, address: int | None, err: Exception) -> None:
        """Initialize with the failing segment, its start register and cause."""
        where = segment if address is None else f"{segment} (0x{address:04X})"
        super().__init__(f"segment {where} failed: {err}")
        self.segment = segment


def _read_segment(
    client: ModbusTcpClient,
    segment: str,
    address: int,
    count: int,
    unit_id: int,
    holding: bool = False,
) -> list[int] | None:
    """Read one labelled poll segment.

    Returns None when the device answers with an error or a short response
    (some firmware variants lack a block; the rest of the poll goes on).
    Raises EpeverReadError when the transport fails, because a timed-out
    RTU stream can't be trusted for the following reads.
    """
    read = client.read_holding_registers if holding else client.read_input_registers
    try:
        result = read(address=address, count=count, device_id=unit_id)
    except ModbusException as err:
        raise EpeverReadError(segment, address, err) from err
    if result.isError():
        _LOGGER.debug(
            "Segment %s (0x%04X) returned an error: %s", segment, address, result
        )
        return None
    if len(result.registers) < count:
        _LOGGER.debug(
            "Segment %s (0x%04X) truncated: %d of %d registers",
            segment,
            address,
            len(result.registers),
            count,
        )
        return None
    return result.registers


def _value16(value: int) -> float:
    """Convert 16-bit signed value to float, scaled by 100."""
    return (value if value < 32768 else value - 65536) / 100.0


def _value32(low: int, high: int) -> float:
    """Convert 32-bit signed value to float, scaled by 100."""
    combined = low + (high << 16)
    return (combined if combined < 2147483648 else combined - 4294967296) / 100.0


def decode_battery_voltage_status(register: int) -> str:
    """Decode the voltage-status field from battery status register 0x3200."""
    return BATTERY_VOLTAGE_STATUSES.get(register & 0x000F, "unknown")


def decode_charging_status(register: int) -> str:
    """Decode the charging-status field from charging status register 0x3201.

    Bits D3-D2 carry the charge stage; the surrounding bits are fault and
    input-voltage flags we do not expose yet.
    """
    return CHARGING_STATUSES.get((register >> 2) & 0x0003, "unknown")


def get_all_data(host: str, port: int, unit_id: int = 1) -> dict[str, Any] | None:
    """Retrieve all data from the Epever device over Modbus TCP.

    Args:
        host: IP address of the Epever device.
        port: Modbus TCP port of the device.
        unit_id: Modbus unit ID of the device.

    Returns:
        Available device data, or None if no readings could be decoded.

    Raises:
        EpeverReadError: if connecting or a segment read fails at the
            transport level; the message names the segment.
    """
    client = EpeverClient(host, port)

    try:
        if not client.connect():
            raise EpeverReadError(
                "connect", None, ConnectionError(f"could not connect to {host}:{port}")
            )

        data: dict[str, Any] = {}

        # Read realtime data registers 0x3100 - 0x3112 (count=19). Some
        # Epever firmware silently truncates the response past this window
        # (observed: a count=27 read returns only 19 registers), so we keep
        # this read small and fetch later registers separately.
        registers = _read_segment(client, "realtime", 0x3100, 19, unit_id)
        if registers is not None:
            # PV array data (offset from 0x3100)
            data["pv_voltage"] = _value16(registers[0])  # 0x3100
            data["pv_current"] = _value16(registers[1])  # 0x3101
            data["pv_power"] = _value32(registers[2], registers[3])  # 0x3102-0x3103

            # Battery data
            data["battery_voltage"] = _value16(registers[4])  # 0x3104
            data["battery_current"] = _value16(registers[5])  # 0x3105
            data["battery_power"] = _value32(
                registers[6], registers[7]
            )  # 0x3106-0x3107
            # Internal battery sensor on the controller body.
            data["internal_battery_temperature"] = _value16(registers[16])  # 0x3110

            # Load data
            data["load_voltage"] = _value16(registers[12])  # 0x310C
            data["load_current"] = _value16(registers[13])  # 0x310D
            data["load_power"] = _value32(registers[14], registers[15])  # 0x310E-0x310F

            # Device temperature
            data["device_temperature"] = _value16(registers[17])  # 0x3111

        # Next batch of realtime data, fetched in a separate transaction
        # because some firmware can't serve it together with the earlier
        # block (see comment above). Tolerate failure so other sensors
        # still come online on firmware variants that don't support it.
        registers = _read_segment(client, "soc_remote_temp", 0x311A, 2, unit_id)
        if registers is not None:
            soc = registers[0]  # 0x311A, percentage with no scaling
            if 0 <= soc <= 100:
                data["battery_state_of_charge"] = soc
            # The firmware returns a sentinel value (commonly 0) when no
            # RTS probe is connected. We have no reliable way to distinguish
            # that from a valid reading at the same temperature, so the
            # value is exposed as-is and only obviously bogus readings are
            # rejected by a wide sanity range.
            remote_temp = _value16(registers[1])
            if -100 <= remote_temp <= 150:
                data["remote_battery_temperature"] = remote_temp

        # Read status registers (0x3200 - 0x3202)
        registers = _read_segment(client, "status", 0x3200, 3, unit_id)
        if registers is not None:
            data["battery_voltage_status"] = decode_battery_voltage_status(registers[0])
            # Charging equipment status D3-D2: charge stage.
            data["charging_status"] = decode_charging_status(registers[1])
            # Discharging equipment status D0: load output running.
            discharging_status_value = registers[2]
            data["load_output_on"] = bool(discharging_status_value & 0x0001)

        # Load control mode: 0 manual, 1 light on/off, 2 light + timer,
        # 3 time control. Keep this separate from the input-register reads.
        registers = _read_segment(
            client, "load_mode", LOAD_CONTROL_MODE_REGISTER, 1, unit_id, holding=True
        )
        if registers is not None:
            data["load_control_mode"] = registers[0]

        # All energy counters (0x3304 - 0x3313) in one read. 32-bit values
        # in consecutive lo/hi pairs, scaled by 100 (kWh). 0x3300-0x3303
        # carry today's voltage min/max stats which we skip.
        er = _read_segment(client, "energy", 0x3304, 16, unit_id)
        if er is not None:
            # Consumed energy (load)
            data["consumed_energy_today"] = _value32(er[0], er[1])  # 0x3304-0x3305
            data["consumed_energy_this_month"] = _value32(er[2], er[3])  # 0x3306-0x3307
            data["consumed_energy_this_year"] = _value32(er[4], er[5])  # 0x3308-0x3309
            data["total_consumed_energy"] = _value32(er[6], er[7])  # 0x330A-0x330B

            # Generated energy (PV)
            data["generated_energy_today"] = _value32(er[8], er[9])  # 0x330C-0x330D
            data["generated_energy_this_month"] = _value32(
                er[10], er[11]
            )  # 0x330E-0x330F
            data["generated_energy_this_year"] = _value32(
                er[12], er[13]
            )  # 0x3310-0x3311
            data["total_generated_energy"] = _value32(er[14], er[15])  # 0x3312-0x3313

        # Live battery temperature (RTS-aware, falls back to internal sensor
        # or a 25.00 °C sentinel when no source is wired) and ambient
        # temperature from the controller's statistical block.
        registers = _read_segment(client, "temperatures", 0x331D, 2, unit_id)
        if registers is not None:
            data["battery_temperature"] = _value16(registers[0])  # 0x331D
            data["ambient_temperature"] = _value16(registers[1])  # 0x331E

        # A Modbus peer can answer every request with an exception.
        return data or None

    except (ConnectionError, TimeoutError, ValueError, IndexError):
        return None
    finally:
        client.close()


def set_load_control_mode(host: str, port: int, unit_id: int, mode: int) -> None:
    """Set and verify the controller load-control mode."""
    if mode not in range(4):
        raise ValueError(f"Unsupported load control mode: {mode}")

    client = EpeverClient(host, port)
    try:
        if not client.connect():
            raise ConnectionError(f"Could not connect to {host}:{port}")

        result = client.read_holding_registers(
            address=LOAD_CONTROL_MODE_REGISTER, count=1, device_id=unit_id
        )
        if result.isError() or len(result.registers) < 1:
            raise RuntimeError("Could not read the load control mode")
        if result.registers[0] == mode:
            return

        result = client.write_registers(
            LOAD_CONTROL_MODE_REGISTER, [mode], device_id=unit_id
        )
        if result.isError():
            raise RuntimeError(f"Device rejected the load control mode write: {result}")

        result = client.read_holding_registers(
            address=LOAD_CONTROL_MODE_REGISTER, count=1, device_id=unit_id
        )
        if result.isError() or len(result.registers) < 1:
            raise RuntimeError("Could not verify the load control mode write")
        if result.registers[0] != mode:
            raise RuntimeError(
                f"Load control mode write did not stick: read "
                f"{result.registers[0]} after writing {mode}"
            )
    finally:
        client.close()


def _read_load_status(client: ModbusTcpClient, unit_id: int) -> tuple[str, bool] | None:
    """Read battery voltage status and whether the load output is running."""
    result = client.read_input_registers(address=0x3200, count=3, device_id=unit_id)
    if result.isError() or len(result.registers) < 3:
        return None
    return decode_battery_voltage_status(result.registers[0]), bool(
        result.registers[2] & 0x0001
    )


def set_manual_load_output(host: str, port: int, unit_id: int, enabled: bool) -> None:
    """Set and verify the manual load-output command."""
    client = EpeverClient(host, port)
    try:
        if not client.connect():
            raise ConnectionError(f"Could not connect to {host}:{port}")

        result = client.read_holding_registers(
            address=LOAD_CONTROL_MODE_REGISTER, count=1, device_id=unit_id
        )
        if result.isError() or len(result.registers) < 1:
            raise RuntimeError("Could not read the load control mode")
        if result.registers[0] != 0:
            raise RuntimeError(
                f"Manual load control requires mode 0; current mode is "
                f"{result.registers[0]}"
            )

        load_status = _read_load_status(client, unit_id)
        if load_status is None:
            raise RuntimeError("Could not read the load output status")
        battery_status, _ = load_status
        if enabled and battery_status == BATTERY_VOLTAGE_STATUS_LOW_VOLTAGE_DISCONNECT:
            raise RuntimeError(_LOW_VOLTAGE_DISCONNECT_ERROR)

        result = client.write_coil(MANUAL_LOAD_COIL, enabled, device_id=unit_id)
        if result.isError():
            raise RuntimeError(f"Device rejected the manual load write: {result}")

        result = client.read_coils(address=MANUAL_LOAD_COIL, count=1, device_id=unit_id)
        if result.isError() or not result.bits:
            raise RuntimeError("Could not verify the manual load write")
        if bool(result.bits[0]) != enabled:
            raise RuntimeError(
                f"Manual load write did not stick: read {result.bits[0]} "
                f"after writing {enabled}"
            )

        deadline = time.monotonic() + _LOAD_STATE_TIMEOUT_SECONDS
        while True:
            load_status = _read_load_status(client, unit_id)
            if load_status is not None:
                battery_status, output_on = load_status
                if output_on == enabled:
                    break
                if (
                    enabled
                    and battery_status == BATTERY_VOLTAGE_STATUS_LOW_VOLTAGE_DISCONNECT
                ):
                    raise RuntimeError(_LOW_VOLTAGE_DISCONNECT_ERROR)
            if time.monotonic() >= deadline:
                target = "on" if enabled else "off"
                raise RuntimeError(
                    f"Manual load command was accepted, but the physical output "
                    f"did not turn {target} within {_LOAD_STATE_TIMEOUT_SECONDS}s"
                )
            time.sleep(_LOAD_STATE_POLL_SECONDS)
    finally:
        client.close()


def _pv_snapshot(client: ModbusTcpClient, unit_id: int) -> dict[str, float] | None:
    """Read PV voltage/current/power for logging only; None if unreadable."""
    try:
        result = client.read_input_registers(address=0x3100, count=4, device_id=unit_id)
    except (ModbusException, OSError, ValueError):
        # The next request must not get this one's late reply.
        client.close()
        return None
    if result.isError() or len(result.registers) < 4:
        return None
    registers = result.registers
    return {
        "pv_voltage": _value16(registers[0]),
        "pv_current": _value16(registers[1]),
        "pv_power": _value32(registers[2], registers[3]),
    }


def _read_temp_limit(client: ModbusTcpClient, unit_id: int) -> int | None:
    """Read the raw controller inner temperature upper limit register."""
    try:
        result = client.read_holding_registers(
            address=TEMP_LIMIT_REGISTER, count=1, device_id=unit_id
        )
    except (ConnectionError, TimeoutError, ValueError):
        return None
    if result.function_code != 0x03 or len(result.registers) != 1:
        return None
    return result.registers[0]


def _over_temp_tripped(client: ModbusTcpClient, unit_id: int) -> bool | None:
    """Read the over-temperature discrete input; None if unreadable."""
    try:
        result = client.read_discrete_inputs(
            address=OVER_TEMP_FLAG_ADDRESS, count=1, device_id=unit_id
        )
    except (ModbusException, OSError, ValueError):
        # The next request must not get this one's late reply.
        client.close()
        return None
    if result.isError() or not result.bits:
        return None
    return result.bits[0]


def _restore_temp_limit(
    client: ModbusTcpClient, unit_id: int, value: int, *, reconnect: bool = False
) -> None:
    """Write the temperature limit back and verify by readback, retrying hard.

    A lowered limit can keep production halted across reboots. Reconnect
    after a failed attempt and verify successful writes by readback because
    this firmware can acknowledge writes it ignores.
    """
    last_error: Exception | str | None = None
    for attempt in range(1, _RESTORE_ATTEMPTS + 1):
        try:
            if reconnect or attempt > 1:
                client.close()
            if not client.connected and not client.connect():
                raise ConnectionError("reconnect failed")
            result = client.write_registers(
                TEMP_LIMIT_REGISTER, [value], device_id=unit_id
            )
            if result.function_code != 0x10:
                last_error = str(result)
            else:
                readback = _read_temp_limit(client, unit_id)
                if readback == value:
                    if attempt > 1:
                        _LOGGER.warning(
                            "Temperature limit restored on attempt %d/%d",
                            attempt,
                            _RESTORE_ATTEMPTS,
                        )
                    return
                last_error = f"readback {readback} != {value}"
        except Exception as err:  # noqa: BLE001 - must keep retrying
            last_error = err
        _LOGGER.warning(
            "Restore temperature limit attempt %d/%d failed: %s",
            attempt,
            _RESTORE_ATTEMPTS,
            last_error,
        )
        if attempt < _RESTORE_ATTEMPTS:
            time.sleep(1)
    raise RuntimeError(
        f"PV PRODUCTION MAY STILL BE HALTED: could not restore holding register "
        f"0x{TEMP_LIMIT_REGISTER:04X} to {value} after {_RESTORE_ATTEMPTS} "
        f"attempts (last error: {last_error}). A lowered limit persists "
        f"across reboots. Write {value} to "
        f"0x{TEMP_LIMIT_REGISTER:04X} manually to recover."
    )


def restore_interrupted_temp_limit(
    host: str, port: int, unit_id: int, saved_limit: int
) -> bool:
    """Put back the limit if an interrupted toggle left the disable value.

    Any other reading means the limit was already restored or changed since,
    so nothing is written.

    Returns:
        Whether the limit had to be restored.

    Raises:
        ConnectionError: if the device is unreachable.
        RuntimeError: if the limit can't be read or restored.
    """
    client = EpeverClient(host, port)
    try:
        if not client.connect():
            raise ConnectionError(f"Could not connect to {host}:{port}")
        current = _read_temp_limit(client, unit_id)
        if current is None:
            raise RuntimeError(
                f"Could not read holding register 0x{TEMP_LIMIT_REGISTER:04X}"
            )
        if current not in _TEMP_LIMIT_DISABLE_VALUES:
            return False
        _restore_temp_limit(client, unit_id, saved_limit)
        return True
    finally:
        client.close()


def force_mppt_reacquire(
    host: str,
    port: int,
    unit_id: int,
    off_seconds: int,
    saved_limit: int | None,
    save_limit: Callable[[int], None],
) -> dict[str, Any]:
    """Briefly halt PV production to provoke an MPPT re-sweep.

    Lowers the controller inner temperature upper limit (0x9019) to fake an
    over-temperature condition, waits for the protection to trip (the
    firmware evaluates it roughly every 10 s), dwells off_seconds in the
    halted state, then restores the original value. The controller
    re-engages with a fresh MPPT sweep within ~a minute of the restore.
    Experimental, see docs/epever_mppt_reacquire_experiment.md. Reuses the
    connection during the toggle and reconnects as needed to restore the
    limit. The register is flash-backed and intended for sporadic manual use.

    Args:
        host: IP address of the Epever device.
        port: Modbus TCP port of the device.
        unit_id: Modbus unit ID of the device.
        off_seconds: How long to stay halted after the protection trips.
        saved_limit: Limit persisted by an earlier toggle that was not
            confirmed as restored, if any.
        save_limit: Persists the limit before it is lowered. Nothing is
            written if it raises.

    Returns:
        Dict with the original limit, seconds until the protection tripped,
        and "before"/"mid"/"after" PV snapshots (snapshots may be None).

    Raises:
        ConnectionError: if the device is unreachable.
        RuntimeError: if a write fails or the protection never trips.
    """
    client = EpeverClient(host, port)
    try:
        if not client.connect():
            raise ConnectionError(f"Could not connect to {host}:{port}")

        original = _read_temp_limit(client, unit_id)
        if original is None:
            raise RuntimeError(
                f"Could not read holding register 0x{TEMP_LIMIT_REGISTER:04X}; "
                f"aborting (nothing was written)"
            )
        if original in _TEMP_LIMIT_DISABLE_VALUES:
            # Leftover from a previous toggle that failed to restore.
            if saved_limit is None:
                raise RuntimeError(
                    f"0x{TEMP_LIMIT_REGISTER:04X} reads the disable value "
                    f"{original} and the original limit is not "
                    f"known (nothing was written). PV PRODUCTION MAY BE HALTED: "
                    f"set the controller's inner temperature upper limit "
                    f"manually to recover"
                )
            _LOGGER.warning(
                "0x%04X reads the disable value %d - previous toggle did not "
                "restore; using the saved limit %d as restore target",
                TEMP_LIMIT_REGISTER,
                original,
                saved_limit,
            )
            original = saved_limit
        elif not _TEMP_LIMIT_SANE_RANGE[0] <= original <= _TEMP_LIMIT_SANE_RANGE[1]:
            raise RuntimeError(
                f"0x{TEMP_LIMIT_REGISTER:04X} reads {original}, outside the "
                f"sane range {_TEMP_LIMIT_SANE_RANGE}; refusing to touch it "
                f"(nothing was written)"
            )

        before = _pv_snapshot(client, unit_id)
        save_limit(original)

        try:
            result = client.write_registers(
                TEMP_LIMIT_REGISTER, [TEMP_LIMIT_DISABLE_VALUE], device_id=unit_id
            )
            # Any other reply is a late one; the readback below decides.
            rejected = result.function_code == 0x90
        except Exception as err:
            # A lost reply can mean the limit was already lowered. Restore
            # over a fresh connection before reporting the original error.
            _restore_temp_limit(client, unit_id, original, reconnect=True)
            raise RuntimeError(
                f"Could not confirm the disable write. Restored temperature "
                f"limit to {original}: {err}"
            ) from err
        if rejected:
            raise RuntimeError(
                f"Device rejected the disable write (temperature limit "
                f"unchanged): {result}"
            )

        mid = None
        trip_seconds: float | None = None
        try:
            _LOGGER.info(
                "Temperature limit lowered to %d (original %d, before: %s); "
                "waiting for the protection to trip",
                TEMP_LIMIT_DISABLE_VALUE,
                original,
                before,
            )
            readback = _read_temp_limit(client, unit_id)
            if readback != TEMP_LIMIT_DISABLE_VALUE:
                raise RuntimeError(
                    f"Disable write did not stick: 0x{TEMP_LIMIT_REGISTER:04X} "
                    f"reads {readback} after writing {TEMP_LIMIT_DISABLE_VALUE}"
                )
            # The protection loop only evaluates every ~10 s; poll the
            # over-temperature flag instead of sleeping blind.
            started = time.monotonic()
            while time.monotonic() - started < _TRIP_TIMEOUT_SECONDS:
                time.sleep(_TRIP_POLL_SECONDS)
                if _over_temp_tripped(client, unit_id):
                    trip_seconds = time.monotonic() - started
                    break
            if trip_seconds is None:
                raise RuntimeError(
                    f"Over-temperature protection did not trip within "
                    f"{_TRIP_TIMEOUT_SECONDS}s of lowering "
                    f"0x{TEMP_LIMIT_REGISTER:04X}"
                )
            # Production is halted, PV released toward open-circuit.
            mid = _pv_snapshot(client, unit_id)
            time.sleep(off_seconds)
        finally:
            _restore_temp_limit(client, unit_id, original)

        after = _pv_snapshot(client, unit_id)
        _LOGGER.info(
            "Temperature limit restored to %d (tripped after %.1fs, mid: %s, "
            "after: %s); production typically re-engages with a fresh MPPT "
            "sweep within a minute",
            original,
            trip_seconds if trip_seconds is not None else -1.0,
            mid,
            after,
        )
        return {
            "original_limit": original,
            "trip_seconds": trip_seconds,
            "before": before,
            "mid": mid,
            "after": after,
        }
    finally:
        client.close()
