# Device findings

Behaviour that the Modbus code depends on and that EPEVER does not document, or
documents differently. Seen on the devices named here; other firmware may differ.

## WiFi adapter

- Speaks Modbus RTU framing inside TCP, not standard Modbus TCP (`FramerType.RTU`).
- Needs the bytes `20 02 00 00` after every connect, before the first request.
  A request that arrives together with them gets no answer. On the test device a
  pause of 0.02 s was enough; the code waits 0.25 s.
- Handles one client at a time. Polls can fail while the Solar Guardian app is open.
- After a timeout, the rest of the poll is dropped, because a late reply could be
  taken for the answer to the next request.

## Tracer charge controllers

### Reads

- Some reads that cross an internal block boundary return fewer registers than
  requested, without an error. On a Tracer AN, 27 registers from `0x3100` return
  only 19, while 16 from `0x3304` return all 16. The limit depends on the block,
  not on the size of the read.
- This is why a poll is split into several small reads, and why the length of
  every reply has to be checked. Do not merge the reads.
- Some models lack whole blocks and answer with a Modbus exception. The other
  readings are still valid.

### Missing temperature probes

A missing probe reports a plausible value, so it cannot be told from a real one:

| Register | Reading | Without a probe |
|---|---|---|
| `0x3110` | Internal battery temperature | `0.00 °C` |
| `0x311B` | Remote battery temperature | `0.00 °C` |
| `0x331D` | Battery temperature | steady `25.00 °C` |

### Writes

- Write holding registers with function `0x10`. `0x06` is undocumented, and a
  Tracer-AN 30A rejects it.
- The controller can acknowledge a write and ignore it. Read the value back.
- A lost reply does not mean that the write failed.
- Settings are stored in flash: they survive a reboot, and every write wears it.

The MPPT reacquire control relies on more of this; see
[the experiment notes](epever_mppt_reacquire_experiment.md).

## HP hybrid inverters

Checked on an HP5542-AH1050P2-A.

- The register map differs from the Tracer's. Some registers reset or reconfigure
  the inverter, so the integration never writes.
- Reads of unknown addresses can time out instead of returning an exception.
- 16 registers is the largest read verified.
- Battery temperature stayed at `25.0 °C` in every dump, possibly without a probe.
