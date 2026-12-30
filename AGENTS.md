# ha-epever

Home Assistant custom integration for Epever solar devices, over the Epever
WiFi adapter. The repo is `ha-epever`; the HA domain is `zepever`. Users install
it from HACS or the Home Assistant Marketplace.

Read `docs/device-findings.md` before touching any Modbus code.

## Code

In `custom_components/zepever/`:

- `epever_com.py`: Tracer charge controllers, reads and writes. Source of truth for the register map.
- `hp_com.py`, `hp_sensor.py`: HP hybrid inverters, read-only.
- `coordinator.py`: polling, writes and locking. Only the config flow's connection test bypasses it.
- `sensor.py`: `SENSOR_DESCRIPTIONS` drives the Tracer sensors.

## Rules

- **Never write to an HP inverter.** Some of its registers reset or reconfigure it.
- Hold `modbus_lock` for every device operation in the coordinator.
- pymodbus is used synchronously, through `async_add_executor_job`.
- Before lowering the temperature limit (`0x9019`), save the original. Never write back a guessed value.
- Keep the coordinator in `entry.runtime_data`, not `hass.data`.

## Checks

```sh
python -m pip install -r requirements-test.txt  # Python 3.14
python -m pytest -o asyncio_mode=auto tests
ruff check custom_components tests
ruff format --check custom_components tests
```

The tests use a simulated adapter. Say so when something has not been tried on
a real device.

## Workflow

- Conventional commits, one concern each. The body says why, not what. No trailers.
- Never push, and never post on GitHub issues or PRs. The user does both.
- Release: bump `version` in `manifest.json` in its own `release: vX.Y.Z` commit. After the
  push and green CI, the user publishes a GitHub release tagged `X.Y.Z` (no `v`).
- `research/` is git-ignored: local notes and vendor data that must not be published.
