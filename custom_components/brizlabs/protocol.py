"""Framing observed on the BrizLabs RY Bluetooth GATT service.

A message is JSON split into frames:
    0xFF | 0x01 | index (2) | total (2) | length (2) | size (1) | chunk | checksum
The checksum is the low byte of the sum of everything from 0x01 to the
end of the chunk; frames from the lights may leave the 0x01 out of the sum. The 10 framing bytes are counted in FRAME_OVERHEAD.
"""

import json

MAX_CHUNK = 118
DEFAULT_MTU = 23
FRAME_OVERHEAD = 10
ATT_OVERHEAD = 3


def chunk_size_for_mtu(mtu: int | None) -> int:
    """Largest chunk whose whole frame fits in one ATT write/notification."""
    if not mtu:
        return MAX_CHUNK
    return max(1, min(MAX_CHUNK, mtu - ATT_OVERHEAD - FRAME_OVERHEAD))


def encode(message: dict, chunk_size: int = MAX_CHUNK) -> list[bytes]:
    payload = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode()
    chunks = [payload[i:i + chunk_size] for i in range(0, len(payload), chunk_size)]
    packets = []
    for index, chunk in enumerate(chunks):
        body = (b"\x01" + index.to_bytes(2, "big") + len(chunks).to_bytes(2, "big")
                + len(payload).to_bytes(2, "big") + bytes([len(chunk)]) + chunk)
        packets.append(b"\xff" + body + bytes([sum(body) & 255]))
    return packets


def valid_checksum(frame: bytes) -> bool:
    """Accept both checksum forms seen from the lights.

    encode() sums from the 0x01 byte; acknowledgements captured from real
    lights sum from the byte after it (index 2).
    """
    return frame[-1] in (sum(frame[1:-1]) & 255, sum(frame[2:-1]) & 255)


class Decoder:
    """Rebuilds messages from notifications.

    With a small MTU the lights split a frame across several notifications,
    so incoming bytes are buffered and frames are cut out of the stream.
    """

    def __init__(self):
        self.buffer = bytearray()
        self.parts = {}
        self.total = 0
        self.length = 0

    def feed(self, data: bytes) -> list[dict]:
        self.buffer += data
        messages = []
        while True:
            start = self.buffer.find(b"\xff\x01")
            if start < 0:
                # Keep a trailing 0xFF: it may start a frame in the next notification.
                keep = b"\xff" if self.buffer.endswith(b"\xff") else b""
                self.buffer = bytearray(keep)
                return messages
            del self.buffer[:start]
            if len(self.buffer) < FRAME_OVERHEAD:
                return messages
            frame_length = self.buffer[8] + FRAME_OVERHEAD
            if len(self.buffer) < frame_length:
                return messages
            frame = bytes(self.buffer[:frame_length])
            if not valid_checksum(frame):
                # Not a real frame boundary: skip this 0xFF and resynchronise.
                del self.buffer[:1]
                continue
            del self.buffer[:frame_length]
            message = self._frame(frame)
            if isinstance(message, dict):
                messages.append(message)

    def _frame(self, packet: bytes) -> dict | None:
        index = int.from_bytes(packet[2:4], "big")
        total = int.from_bytes(packet[4:6], "big")
        length = int.from_bytes(packet[6:8], "big")
        if total < 1 or total > 100 or index >= total:
            return None
        if index == 0:
            self.parts = {}
            self.total = total
            self.length = length
        if total != self.total or length != self.length:
            return None
        self.parts[index] = packet[9:-1]
        if len(self.parts) != total:
            return None
        payload = b"".join(self.parts[i] for i in range(total))
        self.parts = {}
        if len(payload) != length:
            return None
        try:
            return json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            return None
