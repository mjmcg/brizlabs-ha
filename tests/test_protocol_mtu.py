"""Framing through ESPHome proxies, which often connect at MTU 23 (20-byte ATT payloads)."""

from custom_components.brizlabs.protocol import (
    MAX_CHUNK, Decoder, chunk_size_for_mtu, encode)

REPORT = {"type": "thing.property.report", "msgId": "abc",
          "data": {"switch_led": True, "bright_value": 80, "work_mode": "colour",
                   "paint_colour_data": "x" * 150}}


def test_chunk_size_for_mtu():
    assert chunk_size_for_mtu(23) == 10          # 20-byte writes minus 10 framing bytes
    assert chunk_size_for_mtu(247) == MAX_CHUNK  # large MTU keeps the original size
    assert chunk_size_for_mtu(None) == MAX_CHUNK
    assert chunk_size_for_mtu(12) == 1


def test_small_mtu_frames_fit_one_write_and_decode():
    packets = encode(REPORT, chunk_size_for_mtu(23))
    assert len(packets) > 1
    assert all(len(p) <= 20 for p in packets)
    decoder = Decoder()
    out = []
    for p in packets:
        out += decoder.feed(p)
    assert out == [REPORT]


def test_large_frames_split_across_notifications_are_reassembled():
    stream = b"".join(encode(REPORT))  # 118-byte chunks, as sent with a big MTU
    decoder = Decoder()
    out = []
    for i in range(0, len(stream), 20):  # what a 23-byte MTU link delivers
        out += decoder.feed(stream[i:i + 20])
    assert out == [REPORT]


def test_one_frame_per_notification_still_works():
    decoder = Decoder()
    out = []
    for p in encode(REPORT):
        out += decoder.feed(p)
    assert out == [REPORT]


def test_resyncs_after_garbage_and_false_header():
    decoder = Decoder()
    frames = b"".join(encode({"type": "thing.property.report", "data": {"switch_led": False}}))
    assert decoder.feed(b"\x00\x12\xff\x01\x00") == []  # junk, including a fake header
    assert decoder.feed(frames) == [{"type": "thing.property.report",
                                     "data": {"switch_led": False}}]
    assert decoder.buffer == bytearray()


def test_header_split_between_notifications():
    frames = b"".join(encode({"a": 1}))
    decoder = Decoder()
    assert decoder.feed(frames[:1]) == []  # lone 0xFF is kept
    assert decoder.feed(frames[1:]) == [{"a": 1}]


def test_checksum_without_the_0x01_byte_is_accepted():
    # Acknowledgements from real lights sum from index 2, not from the 0x01.
    frame = bytearray(encode({"code": 0, "msg": "switch_led"})[0])
    frame[-1] = sum(frame[2:-1]) & 255
    assert Decoder().feed(bytes(frame)) == [{"code": 0, "msg": "switch_led"}]


def test_wrong_checksum_is_still_rejected():
    frame = bytearray(encode({"a": 1})[0])
    frame[-1] = (frame[-1] + 7) & 255
    assert Decoder().feed(bytes(frame)) == []
