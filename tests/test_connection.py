"""Connection loop: goes through Home Assistant's Bluetooth manager (adapters and proxies)."""

import asyncio
import logging
from types import SimpleNamespace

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


def patch_bluetooth(monkeypatch, ble_device, client=None, calls=None):
    lookups = []

    def lookup(hass, address, connectable=True):
        lookups.append((address, connectable))
        return ble_device

    async def establish(client_class, device, name, **kwargs):
        if calls is not None:
            calls.append((client_class, device, name, kwargs))
        return client

    monkeypatch.setattr(integ.bluetooth, "async_ble_device_from_address", lookup)
    monkeypatch.setattr(integ, "establish_connection", establish)
    return lookups


async def wait_for(predicate, timeout=2):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_connects_through_home_assistant_bluetooth(monkeypatch):
    ble_device = SimpleNamespace(address=ADDRESS, name="RY")
    client, calls = FakeClient(), []
    lookups = patch_bluetooth(monkeypatch, ble_device, client, calls)
    device = integ.BrizlabsDevice(SimpleNamespace(), ADDRESS)
    task = asyncio.ensure_future(device.run())
    await wait_for(lambda: device.available)

    assert lookups[0] == (ADDRESS, True)
    client_class, used_device, name, kwargs = calls[0]
    assert client_class is integ.BleakClientWithServiceCache
    assert used_device is ble_device and name == ADDRESS
    assert client.notify[0] == NOTIFY_UUID
    assert device.write_char == WRITE_UUID
    assert client.writes  # initial property get

    # Notifications reach the decoder through the (sender, data) callback.
    client.notify[1](None, b"")

    device.stop.set()
    await task
    assert not device.available and device.client is None
    assert client.disconnects == 1


async def test_writes_fit_in_20_bytes_even_when_reported_mtu_is_stale(monkeypatch):
    # bleak_esphome can report a cached MTU (150) while the live link is at 23.
    client = FakeClient()
    client.mtu_size = 150
    patch_bluetooth(monkeypatch, SimpleNamespace(address=ADDRESS), client)
    device = integ.BrizlabsDevice(SimpleNamespace(), ADDRESS)
    task = asyncio.ensure_future(device.run())
    await wait_for(lambda: device.available and client.writes)
    await device.send({"switch_led": True})
    device.stop.set()
    await task
    assert len(client.writes) > 2
    assert all(len(data) <= 20 for _, data in client.writes)


async def test_waits_quietly_when_no_adapter_or_proxy_sees_the_lights(monkeypatch, caplog):
    patch_bluetooth(monkeypatch, None)
    device = integ.BrizlabsDevice(SimpleNamespace(), ADDRESS)
    with caplog.at_level(logging.WARNING):
        task = asyncio.ensure_future(device.run())
        await wait_for(lambda: device.last_error is not None)
        device.stop.set()
        await task
    assert not device.available
    messages = [r for r in caplog.records if ADDRESS in r.getMessage()]
    assert len(messages) == 1 and "proxy" in messages[0].getMessage()
    assert not messages[0].exc_info  # no traceback for the expected "not in range" case


async def test_missing_characteristics_disconnects(monkeypatch):
    client = FakeClient(chars=())
    patch_bluetooth(monkeypatch, SimpleNamespace(address=ADDRESS), client)
    device = integ.BrizlabsDevice(SimpleNamespace(), ADDRESS)
    task = asyncio.ensure_future(device.run())
    await wait_for(lambda: client.disconnects == 1)
    device.stop.set()
    await task
    assert not device.available
    assert "characteristics" in device.last_error
