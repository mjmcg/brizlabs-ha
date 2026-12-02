"""Local Bluetooth control for BrizLabs RY micro string lights."""

import asyncio
import logging
import time
import uuid

import voluptuous as vol
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from . import scenes
from .const import DOMAIN, NOTIFY_UUID, WRITE_UUID
from .protocol import DEFAULT_MTU, Decoder, chunk_size_for_mtu, encode

_LOGGER = logging.getLogger(__name__)
PLATFORMS = ["light", "number", "select"]
IDLE_DISCONNECT = 60  # seconds a link stays open after the last command
PRESENCE_INTERVAL = 10  # seconds between checks that a proxy still sees the lights

_COLOUR_SCHEMA = vol.Schema({
    vol.Required("hue"): vol.All(vol.Coerce(float), vol.Range(min=0, max=360)),
    vol.Required("saturation"): vol.All(vol.Coerce(float), vol.Range(min=0, max=100)),
    vol.Optional("value", default=100): vol.All(vol.Coerce(float), vol.Range(min=0, max=100)),
})
SET_SCENE_SCHEMA = vol.Schema({
    vol.Required("address"): str,
    vol.Required("effect"): vol.In(sorted(scenes.SCENE_NAMES.values())),
    vol.Required("colors"): vol.All([_COLOUR_SCHEMA], vol.Length(min=1, max=scenes.MAX_COLOURS)),
    vol.Optional("speed", default=50): vol.All(vol.Coerce(int), vol.Range(min=0, max=scenes.MAX_SPEED)),
    vol.Optional("brightness"): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
    vol.Optional("direction"): vol.In(scenes.DIRECTION_OPTIONS),
})


async def async_setup(hass, config):
    async def set_properties(call):
        address = call.data["address"].upper()
        device = next((d for d in hass.data.get(DOMAIN, {}).values() if d.address == address), None)
        if device is None:
            raise ValueError(f"No BrizLabs device configured at {address}")
        await device.send(call.data["properties"])

    async def paint_segments(call):
        from .light import paint_colour

        address = call.data["address"].upper()
        device = next((d for d in hass.data.get(DOMAIN, {}).values() if d.address == address), None)
        if device is None:
            raise ValueError(f"No BrizLabs device configured at {address}")
        paint = paint_colour(call.data["hue"], call.data["saturation"],
                             call.data.get("value", 100), call.data["segments"],
                             call.data.get("segment_count", 20))
        await device.send({"switch_led": True, "work_mode": "colour", "paint_colour_data": paint})

    async def set_scene(call):
        address = call.data["address"].upper()
        device = next((d for d in hass.data.get(DOMAIN, {}).values() if d.address == address), None)
        if device is None:
            raise ValueError(f"No BrizLabs device configured at {address}")
        colors = [(c["hue"], c["saturation"], c["value"]) for c in call.data["colors"]]
        await device.send(scenes.set_scene_properties(
            call.data["effect"], colors, call.data["speed"], call.data.get("brightness"),
            call.data.get("direction")))

    hass.services.async_register(DOMAIN, "set_scene", set_scene, schema=SET_SCENE_SCHEMA)
    hass.services.async_register(DOMAIN, "set_properties", set_properties,
        schema=vol.Schema({vol.Required("address"): str, vol.Required("properties"): dict}))
    hass.services.async_register(DOMAIN, "paint_segments", paint_segments,
        schema=vol.Schema({vol.Required("address"): str, vol.Required("segments"): [vol.Coerce(int)],
                           vol.Required("hue"): vol.Coerce(float),
                           vol.Required("saturation"): vol.Coerce(float),
                           vol.Optional("value", default=100): vol.Coerce(float),
                           vol.Optional("segment_count", default=20): vol.Coerce(int)}))
    return True


class DeviceNotFound(Exception):
    """No connectable adapter or proxy has seen the lights' advertisements."""


class BrizlabsDevice:
    def __init__(self, hass: HomeAssistant, address: str):
        self.hass = hass
        self.address = address
        self.values = {}
        self.available = False
        self.listeners = set()
        self.client = None
        self.write_char = None
        self.decoder = Decoder()
        self.lock = asyncio.Lock()
        self.task = None
        self.stop = asyncio.Event()
        self.last_error = None
        self.chunk_size = chunk_size_for_mtu(DEFAULT_MTU)
        self.pending = []  # sets awaiting an acknowledgement, oldest first
        self.idle_timeout = IDLE_DISCONNECT
        self.idle_handle = None
        self.idle_task = None

    def subscribe(self, callback):
        self.listeners.add(callback)
        return lambda: self.listeners.discard(callback)

    def update(self):
        for callback in tuple(self.listeners):
            callback()

    def notification(self, _sender, data):
        data = bytes(data)
        _LOGGER.debug("BrizLabs %s notify %s", self.address, data.hex())
        changed = False
        for message in self.decoder.feed(data):
            _LOGGER.debug("BrizLabs %s message %s", self.address, message)
            # Acknowledgements carry a code but no data; some also say
            # "type": "property_report".
            if "code" in message and "data" not in message:
                changed |= self._acknowledged(message)
                continue
            if message.get("type") not in ("thing.property.report", "thing.property.get.response"):
                continue
            for key, value in message.get("data", {}).items():
                if isinstance(value, dict) and "value" in value:
                    value = value["value"]
                if self.values.get(key) != value:
                    self.values[key] = value
                    changed = True
        if changed:
            self.update()

    def _acknowledged(self, message) -> bool:
        """Match an acknowledgement to the oldest set and warn if it was rejected.

        Some lights answer a set with only {"code": 0, "msg": "<property>", ...}.
        The state was already applied when the set was written, so only a
        rejection (a non-zero code) matters here.
        """
        if not self.pending:
            return False
        named = message.get("msg")
        if message.get("code") == 0 and isinstance(named, str) and named and not any(
                part.strip() in self.pending[0] for part in named.split(",")):
            return False  # names no property of the oldest set: not its answer
        properties = self.pending.pop(0)
        if message.get("code") != 0:
            _LOGGER.warning("BrizLabs %s rejected %s: %s", self.address, properties, message)
        return False

    def _ble_device(self):
        # Home Assistant's Bluetooth manager picks the best connectable path
        # to the lights: a local adapter or an ESPHome proxy.
        return bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)

    @property
    def connected(self) -> bool:
        return self.client is not None and self.client.is_connected

    async def run(self):
        """Keep availability in step with whether a connectable scanner sees the lights.

        The lights are only connected while a command is being sent (see
        send()). An ESP32 proxy shares one radio between Wi-Fi, scanning and
        every open link, and holding a link to each set permanently made the
        links fail with GATT errors 17 and 133.
        """
        try:
            while not self.stop.is_set():
                available = self.connected or self._ble_device() is not None
                if available != self.available:
                    self.available = available
                    if not available:
                        _LOGGER.warning("BrizLabs %s: not seen by any connectable "
                                        "Bluetooth adapter or proxy", self.address)
                    self.update()
                try:
                    await asyncio.wait_for(self.stop.wait(), timeout=PRESENCE_INTERVAL)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._cancel_idle()
            async with self.lock:
                await self._disconnect()
            self.available = False
            self.update()

    async def _connect(self):
        ble_device = self._ble_device()
        if ble_device is None:
            raise DeviceNotFound(
                f"BrizLabs {self.address} is not seen by any connectable Bluetooth adapter or proxy")
        client = await establish_connection(
            BleakClientWithServiceCache, ble_device, self.address,
            max_attempts=3,
            ble_device_callback=lambda: self._ble_device() or ble_device)
        try:
            write_char = client.services.get_characteristic(WRITE_UUID)
            notify_char = client.services.get_characteristic(NOTIFY_UUID)
            if not write_char or not notify_char:
                raise RuntimeError("BrizLabs GATT characteristics are missing")
            self.decoder = Decoder()
            self.pending = []
            try:
                # Notifications only carry acknowledgements (state is applied
                # on write), so a failure here does not stop the write.
                await client.start_notify(notify_char, self.notification)
            except Exception as exc:
                if not client.is_connected:
                    raise
                _LOGGER.debug("BrizLabs %s notifications unavailable: %s", self.address, exc)
        except BaseException:
            await self._close(client)
            raise
        self.client = client
        self.write_char = write_char
        # Frames are always sized for the default MTU of 23 (20-byte writes),
        # which every link supports. Through an ESPHome proxy, mtu_size can be
        # a cached value from an earlier connection (150) while the current
        # link runs at 23; an oversized write then fails with GATT error 133.
        self.chunk_size = chunk_size_for_mtu(DEFAULT_MTU)
        _LOGGER.debug("BrizLabs %s connected, reported mtu=%s chunk=%s", self.address,
                      getattr(client, "mtu_size", None), self.chunk_size)

    @staticmethod
    async def _close(client):
        if client.is_connected:
            try:
                await client.disconnect()
            except Exception:
                pass

    async def _disconnect(self):
        client, self.client, self.write_char = self.client, None, None
        if client is not None:
            await self._close(client)
            _LOGGER.debug("BrizLabs %s disconnected", self.address)

    def _cancel_idle(self):
        if self.idle_handle is not None:
            self.idle_handle.cancel()
            self.idle_handle = None

    def _schedule_idle_disconnect(self):
        self._cancel_idle()
        self.idle_handle = asyncio.get_running_loop().call_later(
            self.idle_timeout, self._idle_expired)

    def _idle_expired(self):
        self.idle_handle = None
        self.idle_task = asyncio.ensure_future(self._idle_disconnect())

    async def _idle_disconnect(self):
        async with self.lock:
            if self.idle_handle is None:  # no command arrived while waiting for the lock
                await self._disconnect()

    async def _write(self, message):
        for packet in encode(message, self.chunk_size):
            _LOGGER.debug("BrizLabs %s write %s", self.address, packet.hex())
            await self.client.write_gatt_char(self.write_char, packet, response=True)
            await asyncio.sleep(0.03)

    async def send(self, properties=None):
        """Connect if needed, write one message, and disconnect after a quiet spell."""
        message = {
            "msgId": uuid.uuid4().hex[:16],
            "ts": int(time.time()),
            "data": properties if properties is not None else [],
            "type": "thing.property.set" if properties is not None else "thing.property.get",
        }
        async with self.lock:
            self._cancel_idle()
            entry = None
            try:
                reused = self.connected
                if not reused:
                    await self._connect()
                if properties is not None:
                    entry = dict(properties)
                    self.pending = self.pending[-4:] + [entry]
                try:
                    await self._write(message)
                except Exception as exc:
                    if not reused:
                        raise
                    # The kept link may have gone stale since the last command.
                    _LOGGER.debug("BrizLabs %s reconnecting after: %s", self.address, exc)
                    await self._disconnect()
                    await self._connect()
                    if entry is not None:
                        self.pending.append(entry)
                    await self._write(message)
            except Exception as exc:
                if entry is not None and entry in self.pending:
                    self.pending.remove(entry)
                await self._disconnect()
                if isinstance(exc, DeviceNotFound):
                    raise ConnectionError(str(exc)) from exc
                raise
            finally:
                if self.connected:
                    self._schedule_idle_disconnect()
            if entry is not None:
                # Every frame was written with a response, so the lights have
                # the set. Their acknowledgement can be late or lost on a weak
                # link, so the sent values become the state now.
                changed = False
                for key, value in entry.items():
                    if self.values.get(key) != value:
                        self.values[key] = value
                        changed = True
                if changed:
                    self.update()

    async def get(self):
        await self.send()


async def async_setup_entry(hass, entry):
    device = BrizlabsDevice(hass, entry.data["address"])
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = device
    device.task = hass.async_create_background_task(device.run(), f"brizlabs_{entry.entry_id}")
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass, entry):
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    device = hass.data[DOMAIN].pop(entry.entry_id)
    device.stop.set()
    if device.task:
        await device.task
    return ok
