"""Lights that answer a set with a short acknowledgement instead of a report."""

import logging
from types import SimpleNamespace

import custom_components.brizlabs as integ
from custom_components.brizlabs.const import WRITE_UUID
from custom_components.brizlabs.protocol import encode

from .test_connection import FakeClient

ADDRESS = "80:F3:DA:1B:D0:E6"
# Captured through an ESPHome proxy after {"switch_led": true} was sent.
CAPTURED_ACK = bytes.fromhex(
    "ff01000000010036367b227473223a3332303032372c22636f6465223a302c226d7367223a"
    "227377697463685f6c6564222c22636d645f74797065223a317df8")


def connected_device():
    device = integ.BrizlabsDevice(SimpleNamespace(), ADDRESS)
    device.client = FakeClient()
    device.write_char = WRITE_UUID
    updates = []
    device.subscribe(lambda: updates.append(dict(device.values)))
    return device, updates


def ack(code=0, msg="switch_led"):
    return b"".join(encode({"ts": 1, "code": code, "msg": msg, "cmd_type": 1}, 10))


async def test_captured_ack_applies_the_set():
    device, updates = connected_device()
    await device.send({"switch_led": True})
    for i in range(0, len(CAPTURED_ACK), 20):  # as notifications at MTU 23
        device.notification(None, CAPTURED_ACK[i:i + 20])
    assert device.values == {"switch_led": True}
    assert updates == [{"switch_led": True}]
    assert device.pending == []


async def test_captured_typed_ack_applies_the_set():
    # Same light after a power-cycle: the acknowledgement also has a type.
    typed = bytes.fromhex(
        "ff01000000010041417b227473223a37383336372c22636f6465223a302c226d7367223a"
        "227377697463685f6c6564222c2274797065223a2270726f70657274795f7265706f7274227def")
    device, updates = connected_device()
    await device.send({"switch_led": True})
    for i in range(0, len(typed), 20):
        device.notification(None, typed[i:i + 20])
    assert device.values == {"switch_led": True}
    assert updates == [{"switch_led": True}]


async def test_ack_applies_every_property_of_the_set():
    device, _ = connected_device()
    await device.send({"switch_led": True, "bright_value": 40, "work_mode": "white"})
    device.notification(None, ack())
    assert device.values == {"switch_led": True, "bright_value": 40, "work_mode": "white"}


async def test_acks_match_sets_in_order():
    device, _ = connected_device()
    await device.send({"switch_led": True})
    await device.send({"switch_led": False})
    device.notification(None, ack())
    assert device.values["switch_led"] is True
    device.notification(None, ack())
    assert device.values["switch_led"] is False


async def test_rejected_set_leaves_state_and_warns(caplog):
    device, updates = connected_device()
    device.values["switch_led"] = False
    await device.send({"switch_led": True})
    with caplog.at_level(logging.WARNING):
        device.notification(None, ack(code=1, msg="error"))
    assert device.values == {"switch_led": False}
    assert not updates and device.pending == []
    assert "rejected" in caplog.text


async def test_unrelated_or_unexpected_acks_change_nothing():
    device, updates = connected_device()
    device.notification(None, ack())  # nothing pending
    await device.send({"bright_value": 50})
    device.notification(None, ack(msg="switch_led"))  # names another property
    assert device.values == {} and not updates
    assert device.pending == [{"bright_value": 50}]


async def test_get_is_not_pending():
    device, _ = connected_device()
    await device.get()
    assert device.pending == []


async def test_failed_write_drops_the_pending_set():
    device, _ = connected_device()

    async def fail(char, data, response=True):
        raise OSError("link lost")

    device.client.write_gatt_char = fail
    try:
        await device.send({"switch_led": True})
    except OSError:
        pass
    assert device.pending == []


async def test_reports_still_update_state():
    device, _ = connected_device()
    report = {"type": "thing.property.report", "data": {"switch_led": {"value": True}}}
    device.notification(None, b"".join(encode(report, 10)))
    assert device.values == {"switch_led": True}
