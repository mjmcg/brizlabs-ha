"""Connections are made on demand through Home Assistant's Bluetooth manager."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

import custom_components.brizlabs as integ
from custom_components.brizlabs.const import NOTIFY_UUID, WRITE_UUID

ADDRESS = "44:4A:D6:10:07:45"


class FakeClient:
    def __init__(self, chars=(WRITE_UUID, NOTIFY_UUID)):
        self.is_connected = True
        self.notify = None
        self.writes = []
        self.disconnects = 0
        self.services = SimpleNamespace(
            get_characteristic=lambda uuid: uuid if uuid in chars else None)

    async def start_notify(self, char, callback):
        self.notify = (char, callback)

    async def write_gatt_char(self, char, data, response=True):
        self.writes.append((char, bytes(data)))

    async def disconnect(self):
        self.disconnects += 1
        self.is_connected = False


class Bluetooth:
    """Stands in for HA's Bluetooth lookup and bleak-retry-connector."""

    def __init__(self, monkeypatch, ble_device=None, clients=()):
        self.ble_device = ble_device
        self.clients = list(clients)
        self.calls = []
        monkeypatch.setattr(integ.bluetooth, "async_ble_device_from_address", self.lookup)
        monkeypatch.setattr(integ, "establish_connection", self.establish)

    def lookup(self, hass, address, connectable=True):
        assert connectable
        return self.ble_device

    async def establish(self, client_class, device, name, **kwargs):
        self.calls.append((client_class, device, name, kwargs))
        return self.clients.pop(0)


def device_in_range(monkeypatch, *clients):
    bt = Bluetooth(monkeypatch, SimpleNamespace(address=ADDRESS, name="RY"), clients)
    return integ.BrizlabsDevice(SimpleNamespace(), ADDRESS), bt


async def wait_for(predicate, timeout=2):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_first_command_connects_through_home_assistant_bluetooth(monkeypatch):
    client = FakeClient()
    device, bt = device_in_range(monkeypatch, client)
    assert not bt.calls  # nothing connects until a command is sent

    await device.send({"switch_led": True})

    client_class, used_device, name, _ = bt.calls[0]
    assert client_class is integ.BleakClientWithServiceCache
    assert used_device is bt.ble_device and name == ADDRESS
    assert client.notify[0] == NOTIFY_UUID
    assert client.writes and all(char == WRITE_UUID for char, _ in client.writes)
    assert device.values == {"switch_led": True}
    client.notify[1](None, b"")  # notifications reach the decoder


async def test_commands_reuse_the_open_link(monkeypatch):
    client = FakeClient()
    device, bt = device_in_range(monkeypatch, client)
    await device.send({"switch_led": True})
    await device.send({"bright_value": 40})
    assert len(bt.calls) == 1 and client.disconnects == 0


async def test_link_closes_after_idle_and_reopens_for_next_command(monkeypatch):
    first, second = FakeClient(), FakeClient()
    device, bt = device_in_range(monkeypatch, first, second)
    device.idle_timeout = 0.05
    await device.send({"switch_led": True})
    await wait_for(lambda: first.disconnects == 1)
    assert not device.connected

    await device.send({"switch_led": False})
    assert len(bt.calls) == 2 and second.writes


async def test_each_command_restarts_the_idle_timer(monkeypatch):
    client = FakeClient()
    device, _ = device_in_range(monkeypatch, client)
    device.idle_timeout = 0.2
    await device.send({"bright_value": 10})
    await asyncio.sleep(0.12)
    await device.send({"bright_value": 20})
    await asyncio.sleep(0.12)
    assert client.disconnects == 0
    await wait_for(lambda: client.disconnects == 1)


async def test_stale_link_is_replaced_and_the_command_resent(monkeypatch):
    stale, fresh = FakeClient(), FakeClient()

    async def dropped(char, data, response=True):
        raise OSError("link lost")

    stale.write_gatt_char = dropped
    device, bt = device_in_range(monkeypatch, fresh)
    device.client, device.write_char = stale, WRITE_UUID
    await device.send({"switch_led": True})
    assert len(bt.calls) == 1 and fresh.writes
    assert device.values == {"switch_led": True}


async def test_writes_fit_in_20_bytes_even_when_reported_mtu_is_stale(monkeypatch):
    # bleak_esphome can report a cached MTU (150) while the live link is at 23.
    client = FakeClient()
    client.mtu_size = 150
    device, _ = device_in_range(monkeypatch, client)
    await device.send({"switch_led": True, "bright_value": 40})
    assert len(client.writes) > 2
    assert all(len(data) <= 20 for _, data in client.writes)


async def test_notification_failure_does_not_block_the_write(monkeypatch):
    client = FakeClient()

    async def refused(char, callback):
        raise OSError("Insufficient resources")

    client.start_notify = refused
    device, _ = device_in_range(monkeypatch, client)
    await device.send({"switch_led": True})
    assert client.writes and device.values == {"switch_led": True}


async def test_command_out_of_range_fails_without_connecting(monkeypatch):
    bt = Bluetooth(monkeypatch, None)
    device = integ.BrizlabsDevice(SimpleNamespace(), ADDRESS)
    with pytest.raises(ConnectionError, match="proxy"):
        await device.send({"switch_led": True})
    assert not bt.calls and device.values == {} and device.pending == []


async def test_missing_characteristics_disconnects(monkeypatch):
    client = FakeClient(chars=())
    device, _ = device_in_range(monkeypatch, client)
    with pytest.raises(RuntimeError, match="characteristics"):
        await device.send({"switch_led": True})
    assert client.disconnects == 1 and not device.connected and device.values == {}


async def test_availability_follows_whether_a_proxy_sees_the_lights(monkeypatch, caplog):
    monkeypatch.setattr(integ, "PRESENCE_INTERVAL", 0.02)
    device, bt = device_in_range(monkeypatch)
    updates = []
    device.subscribe(lambda: updates.append(device.available))
    with caplog.at_level(logging.WARNING):
        task = asyncio.ensure_future(device.run())
        await wait_for(lambda: device.available)
        bt.ble_device = None
        await wait_for(lambda: not device.available)
        device.stop.set()
        await task
    assert updates[:2] == [True, False]
    assert not bt.calls  # watching presence never connects
    messages = [r for r in caplog.records if ADDRESS in r.getMessage()]
    assert len(messages) == 1 and "proxy" in messages[0].getMessage()
    assert not messages[0].exc_info


async def test_stopping_closes_an_open_link(monkeypatch):
    client = FakeClient()
    device, _ = device_in_range(monkeypatch, client)
    task = asyncio.ensure_future(device.run())
    await device.send({"switch_led": True})
    device.stop.set()
    await task
    assert client.disconnects == 1 and not device.available and device.idle_handle is None
