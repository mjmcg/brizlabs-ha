"""State follows what was written; acknowledgements only flag rejections."""

import logging
from types import SimpleNamespace

import pytest

import custom_components.brizlabs as integ
from custom_components.brizlabs.const import WRITE_UUID
from custom_components.brizlabs.protocol import encode

from .test_connection import FakeClient

ADDRESS = "80:F3:DA:1B:D0:E6"
# Captured through an ESPHome proxy after {"switch_led": true} was sent.
CAPTURED_ACK = bytes.fromhex(
    "ff01000000010036367b227473223a3332303032372c22636f6465223a302c226d7367223a"
    "227377697463685f6c6564222c22636d645f74797065223a317df8")
# Same light after a power-cycle: the acknowledgement also has a type.
CAPTURED_TYPED_ACK = bytes.fromhex(
    "ff01000000010041417b227473223a37383336372c22636f6465223a302c226d7367223a"
    "227377697463685f6c6564222c2274797065223a2270726f70657274795f7265706f7274227def")


def connected_device():
    device = integ.BrizlabsDevice(SimpleNamespace(), ADDRESS)
    device.client = FakeClient()
    device.write_char = WRITE_UUID
    updates = []
    device.subscribe(lambda: updates.append(dict(device.values)))
    return device, updates


def ack(code=0, msg="switch_led"):
    return b"".join(encode({"ts": 1, "code": code, "msg": msg, "cmd_type": 1}, 10))


def feed(device, data):
    for i in range(0, len(data), 20):  # as notifications at MTU 23
        device.notification(None, data[i:i + 20])


async def test_written_set_becomes_state_without_waiting_for_ack():
    device, updates = connected_device()
    await device.send({"switch_led": True, "bright_value": 40})
    assert device.values == {"switch_led": True, "bright_value": 40}
    assert updates == [{"switch_led": True, "bright_value": 40}]


async def test_repeating_the_current_state_does_not_update():
    device, updates = connected_device()
    device.values["switch_led"] = True
    await device.send({"switch_led": True})
    assert not updates


async def test_captured_acks_are_matched_and_change_nothing():
    for captured in (CAPTURED_ACK, CAPTURED_TYPED_ACK):
        device, updates = connected_device()
        await device.send({"switch_led": True})
        feed(device, captured)
        assert device.values == {"switch_led": True}
        assert updates == [{"switch_led": True}]
        assert device.pending == []


async def test_rejected_set_warns(caplog):
    device, _ = connected_device()
    await device.send({"switch_led": True})
    with caplog.at_level(logging.WARNING):
        device.notification(None, ack(code=1, msg="error"))
    assert device.pending == []
    assert "rejected" in caplog.text and "switch_led" in caplog.text


async def test_acks_match_sets_in_order(caplog):
    device, _ = connected_device()
    await device.send({"switch_led": True})
    await device.send({"bright_value": 50})
    with caplog.at_level(logging.WARNING):
        device.notification(None, ack())
        device.notification(None, ack(code=1, msg="error"))
    assert "bright_value" in caplog.text and "switch_led" not in caplog.text


async def test_unrelated_or_unexpected_acks_are_ignored():
    device, _ = connected_device()
    device.notification(None, ack())  # nothing pending
    await device.send({"bright_value": 50})
    device.notification(None, ack(msg="switch_led"))  # names another property
    assert device.pending == [{"bright_value": 50}]


async def test_pending_is_capped():
    device, _ = connected_device()
    for level in range(8):
        await device.send({"bright_value": level})
    assert len(device.pending) == 5


async def test_get_is_not_pending_and_changes_nothing():
    device, updates = connected_device()
    await device.get()
    assert device.pending == [] and device.values == {} and not updates


async def test_failed_write_leaves_state_and_pending_unchanged(monkeypatch):
    device, updates = connected_device()

    async def fail(char, data, response=True):
        raise OSError("link lost")

    device.client.write_gatt_char = fail
    # The retry finds the lights out of range.
    monkeypatch.setattr(integ.bluetooth, "async_ble_device_from_address",
                        lambda hass, address, connectable=True: None)
    with pytest.raises(ConnectionError):
        await device.send({"switch_led": True})
    assert device.pending == [] and device.values == {} and not updates


async def test_reports_still_update_state():
    device, _ = connected_device()
    report = {"type": "thing.property.report", "data": {"switch_led": {"value": True}}}
    device.notification(None, b"".join(encode(report, 10)))
    assert device.values == {"switch_led": True}
