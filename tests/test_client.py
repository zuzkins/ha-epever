"""Tests for the Modbus client of the WiFi dongle."""

from unittest.mock import Mock

import pytest

from custom_components.zepever import epever_com


@pytest.fixture
def client(tracer_dongle):
    """Client of the Tracer dongle, not connected yet."""
    client = epever_com.EpeverClient("127.0.0.1", tracer_dongle.port)
    yield client
    client.close()


def test_init_sequence_starts_every_connection(client, tracer_dongle):
    """The dongle fixture serves no connection that starts differently."""

    def read():
        return client.read_input_registers(address=0x311A, count=2).registers

    assert client.connect()
    assert read() == [80, 2000]
    assert read() == [80, 2000]
    # pymodbus reconnects on its own when a request needs it.
    client.close()
    assert read() == [80, 2000]
    assert tracer_dongle.inits == 2
    # Neither a retry nor the request replaced by the init sequence.
    assert tracer_dongle.requests == [(4, 0x311A, 2)] * 3


def test_pause_follows_the_init_sequence(client, tracer_dongle, monkeypatch):
    """Without it, the real dongle may ignore the first request."""
    pauses = []
    sleep = epever_com.time.sleep

    def pause(seconds):
        sleep(seconds)
        pauses.append((seconds, tracer_dongle.inits))

    monkeypatch.setattr(epever_com.time, "sleep", pause)
    assert client.connect()
    assert pauses == [(epever_com._INIT_PAUSE_SECONDS, 1)]


def test_failed_init_sequence_closes_the_connection(client, monkeypatch):
    """The connection must not be reused without it."""
    failure = Mock(side_effect=OSError("send failed"))
    monkeypatch.setattr(client, "read_input_registers", failure)
    with pytest.raises(OSError, match="send failed"):
        client.connect()
    assert not client.connected
