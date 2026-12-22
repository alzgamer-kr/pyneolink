from pyneolink import (
    Camera,
    CameraConfig,
    Config,
    DangerousSdCardOperation,
    EVENTS,
    Ptz,
    PtzPreset,
    Settings,
    StreamServer,
    Voice,
    config_from_dict,
)
from pyneolink.config import load_config
from pyneolink.battery import Battery, BatteryInfoUpdates, parse_battery_xml
from pyneolink.sd_card import DownloadProgress, DownloadSizeMismatch, SDFileCollection, SDFilePreview, SdCard
from pyneolink.core.bc import (
    Header,
    InvalidMagicError,
    Message,
    ProtocolError,
    encode_modern,
    recv_message,
    xml_document,
)
from pyneolink.core.crypto import Cipher, bc_xor, make_aes_key, md5_hex, udp_xor
from pyneolink.core.discovery import decode_discovery_packet, encode_discovery_xml
from pyneolink.core.const import MSG, MSG_CLASS, payloads
from pyneolink.errors import CameraConnectionError
from pyneolink.core.media import (
    MediaParser,
    bcmedia_to_mp4,
    extract_embedded_mp4,
    extract_video_stream,
    looks_like_bcmedia,
)
from pyneolink.motion import CameraEvent, CameraEvents, parse_motion_events
from pyneolink.settings import Ir, Pir
from pyneolink.cli import CLI
import csv
import queue
import socket
import struct
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from pyneolink.stream_server import (
    HlsSegment,
    MpegTsMuxer,
    _STREAM_END,
    _buffer_initial_video,
    _find_camera,
    _hls_playlist,
    _mpegts_null_packet,
    _packets_from_first_keyframe,
    _produce_mpegts_chunks,
    _read_until_keyframe,
)
from datetime import datetime
from pyneolink.sd_card import (
    _DownloadTransfer,
    _FileInfoQuery,
    _download_output_file_name,
    _download_queries,
    _download_raw,
    _normalize_download_stream_type,
    _playback_download_payload,
    _replay_download_payload,
    _mark_binary_message,
    _xml_file_size,
)
from pyneolink.core.state import ConnectionState
from pyneolink.core.udp_transport import UdpBcConnection, decode_udp_packet, encode_udp_ack, encode_udp_data
from pyneolink.recorder import StreamRecorder
from pyneolink.internal.snapshot import snapshot_output_path
from pyneolink.internal.voice import (
    ImaAdpcmEncoder,
    adpcm_blocks_from_tone,
    adpcm_level_hint,
    audio_info_from_ffprobe,
    parse_talk_config,
    serialize_bcmedia_adpcm,
)


class _FakeMessageExchange:
    """Adapt legacy fake-camera reply lists to the dispatcher request API."""

    def __init__(self, camera, msg_id, payload=b"", **kwargs):
        self.camera = camera
        self.msg_id = msg_id
        self.payload = payload
        self.kwargs = kwargs
        self.msg_num = kwargs.get("msg_num")
        self._first_reply = True

    def __enter__(self):
        if hasattr(self.camera, "ensure_connected"):
            self.camera.ensure_connected()
        send_kwargs = {
            key: value
            for key, value in self.kwargs.items()
            if key
            in {
                "extension",
                "binary_reply",
                "msg_class",
                "channel_id",
                "msg_num",
                "stream_type",
            }
        }
        self.msg_num = self.camera.send(self.msg_id, self.payload, **send_kwargs)
        return self

    def __exit__(self, *exc):
        pass

    def recv(self, *, timeout=None):
        if self._first_reply and hasattr(self.camera, "_recv_matching"):
            self._first_reply = False
            return self.camera._recv_matching(self.msg_id, self.msg_num)
        self._first_reply = False
        if self.msg_id == MSG.FILE_PLAYBACK:
            return self.camera._recv(timeout=timeout, binary_playback_331=True)
        return self.camera._recv(timeout=timeout)


def _fake_request_messages(self, msg_id, payload=b"", **kwargs):
    return _FakeMessageExchange(self, msg_id, payload, **kwargs)


class _FakeMessageSubscription:
    """Expose a fake camera reply list through the subscription interface."""

    def __init__(self, camera):
        self.camera = camera
        self.active = True

    def recv(self, *, timeout=None):
        return self.camera._recv(timeout=timeout)

    def close(self):
        self.active = False


def _fake_subscribe_messages(self, _msg_id, _msg_num=None, *, maxsize=100):
    del maxsize
    return _FakeMessageSubscription(self)


def test_bc_xor_roundtrip():
    data = b'<?xml version="1.0"?><body/>'
    assert bc_xor(3, bc_xor(3, data)) == data


def test_udp_xor_roundtrip():
    data = b"<P2P><C2D_S /></P2P>"
    assert udp_xor(87, udp_xor(87, data)) == data


def test_modern_packet_header_roundtrip():
    payload = xml_document('<Ping version="1.1" />')
    packet = encode_modern(93, 7, payload)
    header = Header.unpack_from(packet[:24])
    assert header.msg_id == 93
    assert header.msg_num == 7
    assert header.body_len == len(packet) - 24
    assert header.payload_offset == 0


@pytest.mark.parametrize(
    "response_code,msg_class,expected",
    [
        (200, MSG_CLASS.MODERN_ZERO, 200),
        (405, MSG_CLASS.MODERN_ZERO, 405),
        (0xD8EE, MSG_CLASS.NEGATIVE_STATUS, -10002),
        (0xFFFF, MSG_CLASS.NEGATIVE_STATUS, -1),
        # Only the sign-extended upper half makes a status negative.
        (0xD8EE, MSG_CLASS.MODERN_ZERO, 0xD8EE),
        (0xDD01, MSG_CLASS.MODERN_REPLY, 0xDD01),
    ],
)
def test_header_status_is_signed_and_raw_fields_are_kept(response_code, msg_class, expected):
    header = Header.unpack_from(Header(124, 0, 0, 0, 7, response_code, msg_class).pack())
    assert header.status == expected
    assert (header.response_code, header.msg_class) == (response_code, msg_class)
    with pytest.raises(AttributeError):
        header.status = 200


@pytest.mark.parametrize("extension", [b"", payloads.extension.format(channel_id=0)])
def test_negative_status_reply_keeps_the_following_frame_in_sync(extension):
    cipher = Cipher("aes", b"0123456789abcdef")
    reply = xml_document("<PushRspInfo><registerHandle>-1</registerHandle></PushRspInfo>")
    ext_raw, payload_raw = (cipher.encrypt(0, part) if part else b"" for part in (extension, reply))
    # Written by hand: magic, id, length, channel, stream, number, int32 status, payload offset.
    wire = struct.pack("<III BB H", 0x0ABCDEF0, 124, len(ext_raw + payload_raw), 0, 0, 7)
    wire += bytes.fromhex("eed8ffff") + struct.pack("<I", len(ext_raw)) + ext_raw + payload_raw
    assert wire == encode_modern(
        124,
        7,
        reply,
        extension=extension,
        response_code=0xD8EE,
        msg_class=MSG_CLASS.NEGATIVE_STATUS,
        cipher=cipher,
    )
    following = xml_document("<Following />")
    wire += encode_modern(93, 8, following, response_code=200, msg_class=MSG_CLASS.MODERN_ZERO, cipher=cipher)

    reader, writer = socket.socketpair()
    with reader, writer:
        writer.sendall(wire)
        first = recv_message(reader, cipher, timeout=2)
        second = recv_message(reader, cipher, timeout=2)

    assert first.header.status == -10002
    assert (first.header.response_code, first.header.msg_class) == (55534, 0xFFFF)
    assert (first.extension, first.payload) == (extension, reply)
    assert first.xml_root.findtext(".//registerHandle") == "-1"
    assert (second.header.msg_id, second.header.status, second.payload) == (93, 200, following)


@pytest.mark.parametrize(
    "call",
    [
        lambda camera: Battery(camera).refresh(mode="online"),
        lambda camera: Ptz(camera).presets(),
        lambda camera: SdCard(camera).disk_info(),
    ],
)
def test_error_messages_show_the_signed_status(call):
    class FakeCamera:
        config = CameraConfig(name="front")

        def command(self, msg_id, *_args, **_kwargs):
            return Message(Header(msg_id, 0, 0, 0, 1, 0xD8EE, MSG_CLASS.NEGATIVE_STATUS))

    with pytest.raises(ProtocolError, match="response -10002$"):
        call(FakeCamera())


def test_full_aes_binary_keeps_raw_tail_after_encrypt_len():
    class FakeSocket:
        def __init__(self, data):
            self.data = bytearray(data)

        def settimeout(self, _timeout):
            pass

        def recv(self, size):
            chunk = bytes(self.data[:size])
            del self.data[:size]
            return chunk

    cipher = Cipher("aes", b"0123456789abcdef", full_media=True)
    extension = b"""<?xml version="1.0" encoding="UTF-8" ?>
<Extension version="1.1"><binaryData>1</binaryData><encryptLen>4</encryptLen></Extension>"""
    prefix = b"1002"
    raw_tail = b"raw-media-tail"
    ext_raw = cipher.encrypt(0, extension)
    payload_raw = cipher.encrypt(0, prefix) + raw_tail
    header = Header(8, len(ext_raw) + len(payload_raw), 0, 0, 7, 200, MSG_CLASS.MODERN, len(ext_raw))
    msg = recv_message(FakeSocket(header.pack() + ext_raw + payload_raw), cipher)
    assert msg.payload == prefix + raw_tail
    assert msg.raw_payload_len == len(payload_raw)
    assert msg.encrypted_len == 4


def test_scoped_playback_331_keeps_media_payload_raw():
    class FakeSocket:
        def __init__(self, data):
            self.data = bytearray(data)

        def settimeout(self, _timeout):
            pass

        def recv(self, size):
            chunk = bytes(self.data[:size])
            del self.data[:size]
            return chunk

    cipher = Cipher("bc")
    raw_media = b"\x00\x00\x01\x65raw-media-from-camera"
    header = Header(MSG.FILE_PLAYBACK, len(raw_media), 29, 0, 22, 331, MSG_CLASS.MODERN, 0)
    wire = header.pack() + raw_media

    scoped = recv_message(FakeSocket(wire), cipher, binary_playback_331=True)
    unscoped = recv_message(FakeSocket(wire), cipher)

    assert scoped.header.response_code == 331
    assert scoped.payload == raw_media
    assert unscoped.payload == bc_xor(29, raw_media)
    assert unscoped.payload != raw_media


def test_recv_message_resynchronizes_playback_without_replacing_socket():
    class FakeSocket:
        def __init__(self, data):
            self.data = bytearray(data)

        def settimeout(self, _timeout):
            pass

        def recv(self, size):
            chunk = bytes(self.data[:size])
            del self.data[:size]
            return chunk

    payload = b"frame"
    header = Header(
        MSG.FILE_PLAYBACK,
        len(payload),
        0,
        0,
        0,
        200,
        MSG_CLASS.MODERN_ZERO,
        0,
    )
    wire = b"continuation" + header.pack() + payload

    message = recv_message(
        FakeSocket(wire),
        Cipher("bc"),
        binary_msg_nums={0},
        recover_invalid_magic=True,
    )

    assert message.header.msg_id == MSG.FILE_PLAYBACK
    assert message.payload == payload
    assert message.resync_data == b"continuation"


def test_download_does_not_persist_reused_zero_binary_message_number():
    camera = type("FakeCamera", (), {"binary_msg_nums": set()})()

    _mark_binary_message(camera, 0)
    _mark_binary_message(camera, 7)

    assert camera.binary_msg_nums == {7}


def test_bcmedia_detection_allows_protocol_prefix(tmp_path):
    path = tmp_path / "prefixed.bcmedia"
    path.write_bytes(b"encrypted metadata" + b"1002" + (32).to_bytes(4, "little") + b"\0" * 24)

    assert looks_like_bcmedia(path)


def test_outgoing_binary_payload_is_not_encrypted():
    extension = payloads.extension_binary_data.format(channel_id=0)
    payload = b"raw-talk-data"
    packet = encode_modern(MSG.TALK, 7, payload, extension=extension, cipher=Cipher("bc"))
    header = Header.unpack_from(packet[:24])
    body = packet[24:]
    assert body[header.payload_offset :] == payload
    assert b"raw-talk-data" in packet


def test_replay_timestamp_header_has_payload_offset():
    packet = bytes.fromhex("f0debc0a050000001a55000018000000619082646a000000")
    header = Header.unpack_from(packet)
    assert header.msg_id == 5
    assert header.response_code == 0x9061
    assert header.msg_class == 0x6482
    assert header.payload_offset == 0x6A
    assert header.has_payload_offset


def test_invalid_magic_preserves_consumed_bytes():
    data = b"\x5d\x84\x3e\x93" + b"x" * 16
    try:
        Header.unpack_from(data)
    except InvalidMagicError as exc:
        assert exc.magic == 0x933E845D
        assert exc.data == data
    else:
        raise AssertionError("invalid magic should raise")


def test_discovery_packet_roundtrip():
    xml = "<P2P><C2D_S><to><port>12345</port></to></C2D_S></P2P>"
    packet = encode_discovery_xml(123, xml)
    assert decode_discovery_packet(packet) == (123, xml)


def test_udp_ack_packet_roundtrip():
    packet = encode_udp_ack(7, 5, b"\0\1\1", maybe_latency=42)
    assert decode_udp_packet(packet) == ("ack", 7, 0, 5, 42, b"\0\1\1")


def test_truncated_udp_packets_are_ignored():
    assert decode_udp_packet(encode_udp_data(7, 5, b"abcdef")[:-2]) is None
    assert decode_udp_packet(encode_udp_ack(7, 5, b"\0\1\1")[:-1]) is None


def test_udp_ack_state_reports_missing_packets():
    class FakeSocket:
        def settimeout(self, _timeout):
            pass

    connection = UdpBcConnection(
        FakeSocket(),
        ("127.0.0.1", 1234),
        11,
        22,
        auto_maintenance=False,
    )
    connection.next_recv_id = 10
    connection.recv_chunks = {11: b"a", 12: b"b", 14: b"c"}
    packet_id, payload, group_id = connection._ack_state()
    assert packet_id == 9
    assert payload == b"\0\1\1\0\1"
    assert group_id == 0

    snapshot = connection.debug_snapshot()
    assert snapshot["udp_pending_send_chunks"] == 0
    assert snapshot["udp_ack_packet_id"] == 9
    assert snapshot["udp_ack_payload_bytes"] == 5
    assert snapshot["udp_ack_missing_packets"] == 2


def test_udp_heartbeat_reuses_connection_tid():
    class FakeSocket:
        def __init__(self):
            self.sent = []

        def settimeout(self, _timeout):
            pass

        def sendto(self, data, addr):
            self.sent.append((data, addr))

    sock = FakeSocket()
    connection = UdpBcConnection(sock, ("127.0.0.1", 1234), 11, 22, heartbeat_tid=77, auto_maintenance=False)
    connection._send_heartbeat()
    tid, xml = decode_discovery_packet(sock.sent[0][0])
    assert tid == 77
    assert "<C2D_HB>" in xml


def test_udp_background_maintenance_sends_ack_and_heartbeat():
    class FakeSocket:
        def __init__(self):
            self.sent = []
            self.lock = threading.Lock()
            self.closed = False

        def settimeout(self, _timeout):
            pass

        def sendto(self, data, addr):
            with self.lock:
                if self.closed:
                    raise OSError("closed")
                self.sent.append((data, addr))

        def close(self):
            with self.lock:
                self.closed = True

    sock = FakeSocket()
    connection = UdpBcConnection(
        sock,
        ("127.0.0.1", 1234),
        11,
        22,
        heartbeat_tid=77,
        auto_maintenance=False,
    )
    connection.last_heartbeat_at = time.monotonic() - 2.0
    connection.next_recv_id = 1

    connection.start_maintenance()
    try:
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            with sock.lock:
                sent = list(sock.sent)
            if any(decode_udp_packet(data) and decode_udp_packet(data)[0] == "ack" for data, _addr in sent):
                discovery_packets = [decode_discovery_packet(data) for data, _addr in sent]
                if any(packet and packet[0] == 77 and "<C2D_HB>" in packet[1] for packet in discovery_packets):
                    break
            time.sleep(0.01)
    finally:
        connection.close()

    parsed_packets = [decode_udp_packet(data) for data, _addr in sent]
    discovery_packets = [decode_discovery_packet(data) for data, _addr in sent]
    assert any(packet and packet[0] == "ack" for packet in parsed_packets)
    assert any(packet and packet[0] == 77 and "<C2D_HB>" in packet[1] for packet in discovery_packets)


def test_udp_maintenance_repeats_ack_on_fixed_cadence():
    class FakeSocket:
        def __init__(self):
            self.sent = []

        def settimeout(self, _timeout):
            pass

        def sendto(self, data, addr):
            self.sent.append((data, addr))

    sock = FakeSocket()
    connection = UdpBcConnection(sock, ("127.0.0.1", 1234), 11, 22, auto_maintenance=False)
    connection.next_recv_id = 8
    connection.last_ack_packet_id = 7
    connection.last_ack_at = time.monotonic() - 1.0
    connection.last_heartbeat_at = time.monotonic()

    connection._maintenance()
    connection._maintenance()
    first_packets = [decode_udp_packet(packet) for packet, _addr in sock.sent]
    assert len(first_packets) == 1
    assert first_packets[0] == ("ack", 22, 0, 7, 0, b"")

    connection.last_ack_at = time.monotonic() - 1.0
    connection._maintenance()
    ack_packets = [decode_udp_packet(packet) for packet, _addr in sock.sent]
    assert len(ack_packets) == 2
    assert ack_packets[1] == first_packets[0]


def test_udp_ack_metric_tracks_received_payload_rate():
    class FakeSocket:
        def __init__(self):
            self.sent = []

        def settimeout(self, _timeout):
            pass

        def sendto(self, data, addr):
            self.sent.append((data, addr))

    sock = FakeSocket()
    connection = UdpBcConnection(sock, ("127.0.0.1", 1234), 11, 22, auto_maintenance=False)
    connection._ack_receive_window_started_at = 10.0
    connection._ack_receive_bytes = 600_000
    connection._refresh_ack_receive_rate(now=11.0)

    assert connection.ack_receive_rate == 600_000

    connection._ack_receive_window_started_at = time.monotonic()
    connection.next_recv_id = 1
    connection._send_ack()

    packet = decode_udp_packet(sock.sent[-1][0])
    assert packet == ("ack", 22, 0, 0, 600_000, b"")


def test_udp_received_data_feeds_ack_receive_rate():
    class FakeSocket:
        def __init__(self):
            self.received = [encode_udp_data(11, 0, b"data")]

        def settimeout(self, _timeout):
            pass

        def sendto(self, _data, _addr):
            pass

        def recvfrom(self, _size):
            return self.received.pop(0), ("127.0.0.1", 1234)

    connection = UdpBcConnection(
        FakeSocket(),
        ("127.0.0.1", 1234),
        11,
        22,
        auto_maintenance=False,
    )
    connection._ack_receive_window_started_at = time.monotonic()

    connection._recv_one()

    assert connection._ack_receive_bytes == 4


def test_udp_maintenance_runs_while_data_arrives():
    class FakeSocket:
        def __init__(self):
            self.sent = []
            self.received = [encode_udp_data(99, 0, b"ignored")]

        def settimeout(self, _timeout):
            pass

        def sendto(self, data, addr):
            self.sent.append((data, addr))

        def recvfrom(self, _size):
            return self.received.pop(0), ("127.0.0.1", 1234)

    sock = FakeSocket()
    connection = UdpBcConnection(sock, ("127.0.0.1", 1234), 11, 22, heartbeat_tid=77, auto_maintenance=False)
    connection.last_ack_at = time.monotonic()
    connection.last_heartbeat_at = time.monotonic() - 2.0

    connection._recv_one()

    discovery_packets = [decode_discovery_packet(data) for data, _addr in sock.sent]
    assert any(packet and packet[0] == 77 and "<C2D_HB>" in packet[1] for packet in discovery_packets)


def test_udp_recv_allows_large_message_to_arrive_in_slow_parts():
    payload = b"media" * 20
    wire = encode_modern(
        MSG.FILE_PLAYBACK,
        7,
        payload,
        response_code=200,
        msg_class=MSG_CLASS.MODERN_ZERO,
    )

    class SlowSocket:
        def __init__(self):
            packets = [
                encode_udp_data(11, packet_id, wire[offset : offset + 32])
                for packet_id, offset in enumerate(range(0, len(wire), 32))
            ]
            self.received = [packets[0], packets[1], TimeoutError("temporary idle"), *packets[2:]]

        def settimeout(self, _timeout):
            pass

        def sendto(self, _data, _addr):
            pass

        def recvfrom(self, _size):
            response = self.received.pop(0)
            if isinstance(response, BaseException):
                time.sleep(0.06)
                raise response
            time.sleep(0.03)
            return response, ("127.0.0.1", 1234)

    connection = UdpBcConnection(
        SlowSocket(),
        ("127.0.0.1", 1234),
        11,
        22,
        timeout=0.05,
        auto_maintenance=False,
    )
    connection.last_ack_at = time.monotonic()
    connection.last_heartbeat_at = time.monotonic()

    message = recv_message(connection, Cipher("bc"), timeout=0.05)

    assert message.header.msg_id == MSG.FILE_PLAYBACK
    assert message.payload == payload


def test_udp_background_receiver_drains_and_reorders_packets():
    class QueueSocket:
        def __init__(self):
            self.received = []
            self.ready = threading.Condition()
            self.closed = False

        def setsockopt(self, *_args):
            pass

        def settimeout(self, _timeout):
            pass

        def sendto(self, _data, _addr):
            pass

        def recvfrom(self, _size):
            with self.ready:
                if not self.received and not self.closed:
                    self.ready.wait(timeout=0.01)
                if self.closed:
                    raise OSError("closed")
                if not self.received:
                    raise TimeoutError("idle")
                return self.received.pop(0), ("127.0.0.1", 1234)

        def push(self, packet):
            with self.ready:
                self.received.append(packet)
                self.ready.notify_all()

        def close(self):
            with self.ready:
                self.closed = True
                self.ready.notify_all()

    sock = QueueSocket()
    connection = UdpBcConnection(
        sock,
        ("127.0.0.1", 1234),
        11,
        22,
        timeout=0.5,
        auto_maintenance=False,
        auto_receive=True,
    )
    try:
        sock.push(encode_udp_data(11, 1, b"second"))
        sock.push(encode_udp_data(11, 0, b"first"))

        assert connection.recv(11) == b"firstsecond"
        snapshot = connection.debug_snapshot()
        assert snapshot["udp_data_packets"] == 2
        assert snapshot["udp_receiver_alive"]
    finally:
        connection.close()

    assert connection._receive_thread is None


def test_media_info_packet():
    raw = b"1002" + (32).to_bytes(4, "little") + (1920).to_bytes(4, "little") + (1080).to_bytes(4, "little")
    raw += bytes([0, 15, 126, 1, 1, 0, 0, 0, 126, 1, 1, 0, 0, 0]) + b"\0\0"
    packets = list(MediaParser().feed(raw))
    assert packets[0].kind == "info"
    assert packets[0].width == 1920
    assert packets[0].fps == 15


def test_media_video_packet_all_channels():
    raw = b"10dcH264"
    raw += (4).to_bytes(4, "little")
    raw += (4).to_bytes(4, "little")
    raw += (123).to_bytes(4, "little")
    raw += (0).to_bytes(4, "little")
    raw += (456).to_bytes(4, "little")
    raw += b"\0\0\0\1"
    raw += b"\0\0\0\0"
    packets = list(MediaParser().feed(raw))
    assert packets[0].kind == "iframe"
    assert packets[0].codec == "H264"
    assert packets[0].data == b"\0\0\0\1"


def test_extract_video_stream_detects_hevc_when_camera_labels_h264(tmp_path):
    source = tmp_path / "clip.bcmedia"
    destination = tmp_path / "clip.video"
    info = b"1002" + (32).to_bytes(4, "little") + (2304).to_bytes(4, "little") + (1296).to_bytes(4, "little")
    info += bytes([0, 15]) + b"\0" * 14
    hevc = b"\0\0\0\1\x40\x01\x0c\x01"
    frame = b"00dcH264"
    frame += len(hevc).to_bytes(4, "little")
    frame += (0).to_bytes(4, "little")
    frame += (123).to_bytes(4, "little")
    frame += (0).to_bytes(4, "little")
    frame += hevc
    source.write_bytes(info + frame)

    codec, fps, frames = extract_video_stream(source, destination)

    assert codec == "H265"
    assert fps == 15
    assert frames == 1
    assert destination.read_bytes() == hevc


def test_bcmedia_to_mp4_maps_aac_without_shortest(tmp_path, monkeypatch):
    source = tmp_path / "clip.bcmedia"
    destination = tmp_path / "clip.mp4"
    source.write_bytes(b"1002")
    commands = []

    def fake_extract(_source, video_path, audio_path):
        video_path.write_bytes(b"video")
        audio_path.write_bytes(b"audio")
        return "H265", 15, 10, 12

    def fake_run(command, **_kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"mp4")
        return type("Result", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr("pyneolink.core.media._extract_media_streams", fake_extract)
    monkeypatch.setattr("pyneolink.core.media.subprocess.run", fake_run)

    bcmedia_to_mp4(source, destination)

    assert destination.read_bytes() == b"mp4"
    map_index = commands[0].index("-map")
    assert ["-map", "0:v:0", "-map", "1:a:0"] == commands[0][map_index : map_index + 4]
    assert ["-tag:v", "hvc1"] == commands[0][-5:-3]
    assert ["-movflags", "+faststart"] == commands[0][-3:-1]
    assert "-shortest" not in commands[0]


def test_bcmedia_to_mp4_removes_partial_output_after_ffmpeg_failure(tmp_path, monkeypatch):
    source = tmp_path / "clip.bcmedia"
    destination = tmp_path / "clip.mp4"
    source.write_bytes(b"1002")
    destination.write_bytes(b"partial")

    def fake_extract(_source, video_path, audio_path):
        video_path.write_bytes(b"video")
        audio_path.write_bytes(b"")
        return "H264", 15, 10, 0

    def fake_run(_command, **_kwargs):
        return type("Result", (), {"returncode": 1, "stderr": "failed", "stdout": ""})()

    monkeypatch.setattr("pyneolink.core.media._extract_media_streams", fake_extract)
    monkeypatch.setattr("pyneolink.core.media.subprocess.run", fake_run)

    try:
        bcmedia_to_mp4(source, destination)
    except RuntimeError as exc:
        assert str(exc) == "failed"
    else:
        raise AssertionError("conversion failure must be raised")

    assert not destination.exists()


def test_extract_embedded_mp4_after_bcmedia_info_header(tmp_path):
    source = tmp_path / "clip.bcmedia"
    destination = tmp_path / "clip.mp4"
    mp4 = b"\x00\x00\x00\x18ftypiso4\x00\x00\x00\x01iso4hvc1" + b"payload"
    source.write_bytes(b"1002" + (32).to_bytes(4, "little") + b"\0" * 24 + mp4)
    assert extract_embedded_mp4(source, destination)
    assert destination.read_bytes() == mp4


def test_stream_server_reads_fps_before_keyframe():
    info = b"1002" + (32).to_bytes(4, "little") + (640).to_bytes(4, "little") + (360).to_bytes(4, "little")
    info += bytes([0, 12, 126, 1, 1, 0, 0, 0, 126, 1, 1, 0, 0, 0]) + b"\0\0"
    iframe = b"00dcH264"
    iframe += (4).to_bytes(4, "little")
    iframe += (4).to_bytes(4, "little")
    iframe += (123).to_bytes(4, "little")
    iframe += (0).to_bytes(4, "little")
    iframe += (456).to_bytes(4, "little")
    iframe += b"\0\0\0\1"
    iframe += b"\0\0\0\0"
    packets, codec, fps = _read_until_keyframe([info + iframe], MediaParser())
    assert codec == "H264"
    assert fps == 12
    assert [packet.kind for packet in packets] == ["info", "iframe"]


def test_stream_server_keeps_audio_before_keyframe():
    info = b"1002" + (32).to_bytes(4, "little") + (640).to_bytes(4, "little") + (360).to_bytes(4, "little")
    info += bytes([0, 12, 126, 1, 1, 0, 0, 0, 126, 1, 1, 0, 0, 0]) + b"\0\0"
    audio = b"05wb" + (7).to_bytes(2, "little") + b"\0\0" + b"\xff\xf1\x50\x80\x00\x1f\xfc" + b"\0"
    iframe = b"00dcH264"
    iframe += (4).to_bytes(4, "little")
    iframe += (4).to_bytes(4, "little")
    iframe += (123).to_bytes(4, "little")
    iframe += (0).to_bytes(4, "little")
    iframe += (456).to_bytes(4, "little")
    iframe += b"\0\0\0\1"
    iframe += b"\0\0\0\0"
    packets, codec, fps = _read_until_keyframe([info + audio + iframe], MediaParser())
    assert codec == "H264"
    assert fps == 12
    assert [packet.kind for packet in packets] == ["info", "aac", "iframe"]


def test_mpegts_muxer_emits_video_and_aac_packets():
    muxer = MpegTsMuxer("H264", fps=15)
    iframe = MediaParser().feed(
        b"00dcH264"
        + (4).to_bytes(4, "little")
        + (4).to_bytes(4, "little")
        + (123).to_bytes(4, "little")
        + (0).to_bytes(4, "little")
        + (456).to_bytes(4, "little")
        + b"\0\0\0\1"
        + b"\0\0\0\0"
    )
    chunks = []
    chunks.extend(muxer.feed(next(iframe)))
    chunks.extend(
        muxer.feed(type("Packet", (), {"kind": "aac", "data": b"\xff\xf1\x50\x80\x00\x1f\xfc", "timestamp_us": None})())
    )
    assert chunks
    assert all(len(chunk) == 188 and chunk[0] == 0x47 for chunk in chunks)
    assert any((((chunk[1] & 0x1F) << 8) | chunk[2]) == MpegTsMuxer.AUDIO_PID for chunk in chunks)


def test_mpegts_null_packet_is_valid_stuffing_packet():
    packet = _mpegts_null_packet()
    assert len(packet) == 188
    assert packet[0] == 0x47
    assert (((packet[1] & 0x1F) << 8) | packet[2]) == 0x1FFF


def test_mpegts_producer_queues_chunks_and_end_marker():
    raw = b"00dcH264"
    raw += (4).to_bytes(4, "little")
    raw += (4).to_bytes(4, "little")
    raw += (123).to_bytes(4, "little")
    raw += (0).to_bytes(4, "little")
    raw += (456).to_bytes(4, "little")
    raw += b"\0\0\0\1"
    raw += b"\0\0\0\0"
    first_packets = list(MediaParser().feed(raw))
    chunks = queue.Queue()
    _produce_mpegts_chunks(chunks, threading.Event(), "H264", 15, [], MediaParser(), first_packets)
    queued = []
    while True:
        item = chunks.get_nowait()
        if item is _STREAM_END:
            break
        queued.append(item)
    assert queued
    assert all(isinstance(item, bytes) and len(item) == 188 for item in queued)
    assert any((((item[1] & 0x1F) << 8) | item[2]) == MpegTsMuxer.VIDEO_PID for item in queued)


def test_hls_playlist_lists_sliding_segments():
    segments = [
        HlsSegment(7, 2.0, b"one", 1.0),
        HlsSegment(8, 2.25, b"two", 2.0),
    ]
    playlist = _hls_playlist(segments, 2.0)
    assert "#EXT-X-MEDIA-SEQUENCE:7" in playlist
    assert "#EXT-X-TARGETDURATION:3" in playlist
    assert "#EXTINF:2.000," in playlist
    assert "segments/8.ts" in playlist


def test_hls_start_discards_packets_before_keyframe():
    packets = [
        type("Packet", (), {"kind": "aac"})(),
        type("Packet", (), {"kind": "iframe"})(),
        type("Packet", (), {"kind": "pframe"})(),
    ]
    assert [packet.kind for packet in _packets_from_first_keyframe(packets)] == ["iframe", "pframe"]


def test_stream_server_buffers_initial_video_packets():
    iframe = b"00dcH264"
    iframe += (4).to_bytes(4, "little")
    iframe += (4).to_bytes(4, "little")
    iframe += (123).to_bytes(4, "little")
    iframe += (0).to_bytes(4, "little")
    iframe += (456).to_bytes(4, "little")
    iframe += b"\0\0\0\1"
    iframe += b"\0\0\0\0"
    pframe = b"01dcH264"
    pframe += (4).to_bytes(4, "little")
    pframe += (4).to_bytes(4, "little")
    pframe += (123).to_bytes(4, "little")
    pframe += (0).to_bytes(4, "little")
    pframe += (456).to_bytes(4, "little")
    pframe += b"\0\0\0\1"
    pframe += b"\0\0\0\0"
    first_packets = list(MediaParser().feed(iframe))
    packets = _buffer_initial_video([pframe + pframe], MediaParser(), first_packets, fps=3, buffer_seconds=1.0)
    assert [packet.kind for packet in packets] == ["iframe", "pframe", "pframe"]


def test_stream_server_camera_lookup_is_whitespace_tolerant():
    config = Config(cameras=[CameraConfig(name="Home-Front")])
    assert _find_camera(config, "  home-front  ").name == "Home-Front"
    try:
        _find_camera(config, "Dorway")
    except ValueError as exc:
        assert "Available cameras: Home-Front" in str(exc)
    else:
        raise AssertionError("unknown camera should raise")


def test_public_stream_server_builds_encoded_urls():
    config = Config(bind="0.0.0.0", bind_port=8554, cameras=[CameraConfig(name="Home-Front")])
    server = StreamServer(config)
    assert server.urls() == [
        "http://127.0.0.1:8554/Home-Front/high",
        "http://127.0.0.1:8554/Home-Front/low",
        "http://127.0.0.1:8554/Home-Front/high/hls.m3u8",
        "http://127.0.0.1:8554/Home-Front/low/hls.m3u8",
    ]


def test_stream_server_context_manager_starts_and_stops():
    config = Config(bind="127.0.0.1", bind_port=0, cameras=[CameraConfig(name="Home-Front")])
    server = StreamServer(config)

    with server as running:
        assert running is server
        assert server.port > 0
        assert server._server is not None

    assert server._server is None


def test_stream_server_accepts_dict_config():
    server = StreamServer(
        {
            "bind": "0.0.0.0",
            "bind_port": 8554,
            "cameras": [{"name": "Home-Front", "uid": "abc"}],
        }
    )
    assert server.config.camera("Home-Front").uid == "abc"
    assert server.urls() == [
        "http://127.0.0.1:8554/Home-Front/high",
        "http://127.0.0.1:8554/Home-Front/low",
        "http://127.0.0.1:8554/Home-Front/high/hls.m3u8",
        "http://127.0.0.1:8554/Home-Front/low/hls.m3u8",
    ]


def test_config_from_dict_uses_config_defaults():
    config = config_from_dict({"cameras": [{"name": "Front", "uid": "abc"}]})
    camera = config.camera("Front")
    assert config.bind == "0.0.0.0"
    assert config.bind_port == 8554
    assert camera.username == "admin"
    assert camera.password == "123456"
    assert camera.discovery == "relay"


def test_config_from_dict_requires_camera_name():
    try:
        config_from_dict({"cameras": [{"uid": "abc"}]})
    except ValueError as exc:
        assert "missing required field 'name'" in str(exc)
    else:
        raise AssertionError("camera config without name must fail clearly")


def test_load_config_unknown_suffix_tries_json_then_toml(tmp_path):
    config_path = tmp_path / "pyneolink.config"
    config_path.write_text('bind = "127.0.0.1"\n[[cameras]]\nname = "Front"\nuid = "abc"\n', encoding="utf-8")

    config = load_config(config_path)

    assert config.bind == "127.0.0.1"
    assert config.camera("Front").uid == "abc"


def test_snapshot_output_path_uses_camera_file_basename(tmp_path):
    output_dir = tmp_path / "snapshots"
    output_dir.mkdir()

    path = snapshot_output_path(output_dir, "../escape.jpg")

    assert path == output_dir / "escape.jpg"


def test_connection_state_save_preserves_other_camera_entries(tmp_path):
    state_path = tmp_path / "state.json"
    state_path.write_text(
        '{\n  "cameras": {\n    "Back": {"address": "10.0.0.2:9000", "transport": "tcp"}\n  }\n}\n',
        encoding="utf-8",
    )

    state = ConnectionState(state_path)
    state.update_address("Front", "10.0.0.1:9000", uid="abc", transport="udp-local")

    reloaded = ConnectionState(state_path)
    assert reloaded.get_address("Back") == "10.0.0.2:9000"
    assert reloaded.get_address("Front", transport="udp-local") == "10.0.0.1:9000"


def test_download_query_order_prefers_direct_download_before_replay():
    raw = {
        "name": "abc",
        "startTime": {"year": 2026, "month": 6, "day": 2, "hour": 0, "minute": 0, "second": 0},
        "endTime": {"year": 2026, "month": 6, "day": 2, "hour": 0, "minute": 0, "second": 30},
    }
    queries = _download_queries(0, "abc", raw)
    labels = [query.label for query in queries[:4]]
    assert labels == [
        "download13/id/class6482",
        "playback143/range-mainStream/bcmedia",
        "playback143/range-subStream/bcmedia",
        "download8/id/class6482",
    ]


def test_download_query_order_respects_forced_high_quality_stream():
    raw = {
        "name": "abc",
        "streamType": "mainStream",
        "_streamTypeForced": True,
        "startTime": {"year": 2026, "month": 6, "day": 2, "hour": 0, "minute": 0, "second": 0},
        "endTime": {"year": 2026, "month": 6, "day": 2, "hour": 0, "minute": 0, "second": 30},
    }
    queries = _download_queries(0, "abc", raw)
    labels = [query.label for query in queries]
    assert labels == [
        "playback143/range-mainStream-nosub/bcmedia",
        "playback143/range-mainStream/bcmedia",
        "playback143/range-mainStream-nosupport/bcmedia",
        "download13/full-high/class6482",
        "download8/full-high/class6482",
    ]
    assert "playback143/range-subStream/bcmedia" not in labels
    assert b"<name>abc</name>" in queries[0].payload
    assert b"<supportSub>0</supportSub>" in queries[0].payload


def test_download_quality_aliases_map_to_reolink_streams():
    assert _normalize_download_stream_type(stream_type=None, quality="high") == "mainStream"
    assert _normalize_download_stream_type(stream_type=None, quality="low") == "subStream"
    assert _normalize_download_stream_type(stream_type="mainStream", quality=None) == "mainStream"


def test_playback_download_payload_matches_reolink_range_shape():
    payload = _playback_download_payload(
        0,
        datetime(2026, 6, 2, 7, 35, 0),
        datetime(2026, 6, 2, 7, 35, 35),
        "subStream",
        name="recording-id",
    )
    assert b"<name>recording-id</name>" in payload
    assert b"<logicChnBitmap>255</logicChnBitmap>" in payload
    assert b"<supportSub>1</supportSub>" in payload
    assert b"<streamType>subStream</streamType>" in payload
    assert b"<startTime>" in payload
    assert b"<endTime>" in payload


def test_xml_file_size_reads_playback_size_words():
    xml = """<?xml version="1.0" encoding="UTF-8" ?>
<body>
<FileInfoList version="1.1">
<FileInfo>
<sizeL>847663</sizeL>
<sizeH>0</sizeH>
<FileCount>1</FileCount>
</FileInfo>
</FileInfoList>
</body>"""
    assert _xml_file_size(xml) == 847663


def test_replay_download_payload_uses_minimal_start_query():
    payload = _replay_download_payload(
        0,
        {
            "name": "ignored.mp4",
            "startTime": {"year": 2026, "month": 6, "day": 2, "hour": 0, "minute": 0, "second": 0},
            "endTime": {"year": 2026, "month": 6, "day": 2, "hour": 0, "minute": 1, "second": 0},
        },
    )
    assert b"<startTime>" in payload
    assert b"<playSpeed>1</playSpeed>" in payload
    assert b"<name>" not in payload
    assert b"<endTime>" not in payload


def test_download_raw_enriches_normalized_file_fields_for_replay():
    raw = _download_raw(
        {
            "file_name": "clip.mp4",
            "path": "/mnt/sda/Mp4Record/clip.mp4",
            "start_time": "2026-06-02T00:18:27",
            "end_time": "2026-06-02T00:18:57",
            "stream_type": "mainStream",
            "raw": {},
        }
    )
    queries = _download_queries(0, raw["Id"], raw)
    assert raw["startTime"] == "2026-06-02T00:18:27"
    labels = [query.label for query in queries[:5]]
    assert "playback143/range-mainStream/bcmedia" in labels
    assert "playback143/range-subStream/bcmedia" in labels
    assert "replay5/start/bcmedia" in labels


def test_download_output_file_name_prefers_camera_file_name_with_path_extension():
    item = {
        "file_name": "0120260630132422",
        "path": "/mnt/sda/Mp4Record/2026-06-30/RecM05_DST20260630_132422_132457_0_451E82100_96D78C.mp4",
        "file_type": "mp4",
    }
    raw = _download_raw(item)

    assert _download_output_file_name(item, raw, raw["Id"], "fallback") == "0120260630132422.mp4"


def test_hash_shapes():
    assert len(md5_hex("adminnonce")) == 31
    assert "\0" not in md5_hex("adminnonce")
    assert len(make_aes_key("nonce", "password")) == 16


def test_public_camera_constructor_accepts_uuid_alias():
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    assert camera.config.uid == "ABCDEF0123456789"
    assert camera.config.password == "secret"


def test_battery_xml_parses_status_fields():
    xml = """<?xml version="1.0" encoding="UTF-8" ?>
<body>
<BatteryList version="1.1">
<BatteryInfo>
<channelId>0</channelId>
<chargeStatus>charging</chargeStatus>
<adapterStatus>solarPanel</adapterStatus>
<voltage>4083</voltage>
<current>-396</current>
<temperature>32</temperature>
<batteryPercent>87</batteryPercent>
<lowPower>0</lowPower>
<batteryVersion>2</batteryVersion>
</BatteryInfo>
</BatteryList>
</body>"""
    info = parse_battery_xml(xml)
    assert info["level_percent"] == 87
    assert info["is_charging"] is True
    assert info["charge_type"] == "solar_panel"
    assert info["charge_type_label"] == "Solar panel"
    assert info["low_power"] is False
    assert info["raw"]["adapterStatus"] == "solarPanel"


def test_camera_battery_info_requests_channel_extension():
    class FakeSocket:
        def __init__(self, reply):
            self.reply = bytearray(reply)
            self.sent = bytearray()
            self.discarded = 0

        def settimeout(self, _timeout):
            pass

        def sendall(self, data):
            self.sent.extend(data)

        def recv(self, size):
            chunk = bytes(self.reply[:size])
            del self.reply[:size]
            return chunk

        def discard_sent(self):
            self.discarded += 1

    payload = xml_document(
        "<BatteryInfo>"
        "<channelId>2</channelId>"
        "<chargeStatus>none</chargeStatus>"
        "<adapterStatus>none</adapterStatus>"
        "<batteryPercent>64</batteryPercent>"
        "</BatteryInfo>"
    )
    reply = encode_modern(MSG.BATTERY, 1, payload, response_code=200, cipher=Cipher("none"))
    camera = Camera(uuid="ABCDEF0123456789", password="secret", channel_id=2, state_path=None)
    camera.sock = FakeSocket(reply)
    camera.login_xml = "<logged-in />"
    camera.cipher = Cipher("none")
    with camera.battery().info(mode="online") as info:
        assert info["level_percent"] == 64
        assert info["charge_type"] == "none"
    sent = bytes(camera.sock.sent)
    header = Header.unpack_from(sent[:24])
    extension = sent[24 : 24 + (header.payload_offset or 0)]
    assert header.msg_id == MSG.BATTERY
    assert b"<channelId>2</channelId>" in extension
    # UDP packet acknowledgements own resend cleanup. The dispatcher must not
    # clear every pending command when concurrent requests share one session.
    assert camera.sock.discarded == 0


def test_camera_command_reconnects_once_after_timeout():
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    calls = {"send": 0, "recv": 0, "reconnect": 0, "ensure": 0}

    def ensure_connected():
        calls["ensure"] += 1

    def send(msg_id, payload=b"", *, extension=b""):
        calls["send"] += 1
        return calls["send"]

    def recv_matching(msg_id, msg_num):
        calls["recv"] += 1
        if calls["recv"] == 1:
            raise TimeoutError("Timed out waiting for UDP Baichuan data")
        return Message(Header(msg_id, 0, 0, 0, msg_num, 200, MSG_CLASS.MODERN), payload=b"")

    def reconnect():
        calls["reconnect"] += 1

    camera.ensure_connected = ensure_connected
    camera.send = send
    camera._recv_matching = recv_matching
    camera.request_messages = lambda msg_id, payload=b"", **kwargs: _FakeMessageExchange(
        camera,
        msg_id,
        payload,
        **kwargs,
    )
    camera.reconnect = reconnect

    reply = camera.command(MSG.UID)

    assert reply.header.response_code == 200
    assert calls == {"send": 2, "recv": 2, "reconnect": 1, "ensure": 2}


def test_battery_refresh_reconnects_after_timeout():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.commands = 0
            self.reconnects = 0

        def command(self, msg_id, payload=b"", extension=b""):
            self.commands += 1
            if self.commands == 1:
                raise TimeoutError("Timed out waiting for UDP Baichuan data")
            xml = xml_document(
                "<BatteryInfo>"
                "<channelId>0</channelId>"
                "<chargeStatus>charging</chargeStatus>"
                "<adapterStatus>solarPanel</adapterStatus>"
                "<batteryPercent>99</batteryPercent>"
                "</BatteryInfo>"
            )
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

        def reconnect(self):
            self.reconnects += 1

        def close(self):
            pass

    camera = FakeCamera()
    info = Battery(camera).refresh()
    assert info["level_percent"] == 99
    assert camera.commands == 2
    assert camera.reconnects == 1


def test_battery_reconnect_mode_closes_only_when_not_online_required():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.closed = 0
            self._online_required = 0

        @property
        def online_required(self):
            return self._online_required > 0

        def command(self, msg_id, payload=b"", extension=b""):
            xml = xml_document(
                "<BatteryInfo>"
                "<channelId>0</channelId>"
                "<chargeStatus>charging</chargeStatus>"
                "<adapterStatus>solarPanel</adapterStatus>"
                "<batteryPercent>98</batteryPercent>"
                "</BatteryInfo>"
            )
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

        def close(self):
            self.closed += 1

    camera = FakeCamera()
    assert Battery(camera).refresh(mode="reconnect")["level_percent"] == 98
    assert camera.closed == 2

    camera._online_required = 1
    assert Battery(camera).refresh(mode="reconnect")["level_percent"] == 98
    assert camera.closed == 2


def test_battery_watch_sends_keepalive_between_updates():
    class FakeBattery:
        def __init__(self):
            self.keepalives = 0
            self.refreshes = 0
            self.camera = type("Camera", (), {"reconnect": lambda self: None})()

        def refresh(self, mode="reconnect"):
            self.refreshes += 1
            return {"level_percent": self.refreshes}

        def keepalive(self):
            self.keepalives += 1

    battery = FakeBattery()
    updates = BatteryInfoUpdates(battery, interval=0.001, count=2, mode="online", keepalive_interval=0.001)
    assert next(updates)["level_percent"] == 1
    assert next(updates)["level_percent"] == 2
    assert battery.keepalives >= 1


def test_camera_start_stream_uses_neolink_substream_preview():
    class FakeSocket:
        def __init__(self, reply):
            self.reply = bytearray(reply)
            self.sent = bytearray()

        def settimeout(self, _timeout):
            pass

        def sendall(self, data):
            self.sent.extend(data)

        def recv(self, size):
            chunk = bytes(self.reply[:size])
            del self.reply[:size]
            return chunk

    reply = encode_modern(MSG.VIDEO, 1, response_code=200, cipher=Cipher("none"))
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = FakeSocket(reply)
    camera.login_xml = "<logged-in />"
    camera.cipher = Cipher("none")
    msg_num = camera.start_stream("low")
    sent = bytes(camera.sock.sent)
    header = Header.unpack_from(sent[:24])
    payload = sent[24:]
    assert msg_num == 1
    assert header.msg_id == MSG.VIDEO
    assert header.stream_type == 1
    assert b"<handle>256</handle>" in payload
    assert b"<streamType>subStream</streamType>" in payload
    assert msg_num in camera.binary_msg_nums


def test_camera_continue_preview_uses_long_time_preview_command():
    class FakeSocket:
        def __init__(self, reply):
            self.reply = bytearray(reply)
            self.sent = bytearray()

        def settimeout(self, _timeout):
            pass

        def sendall(self, data):
            self.sent.extend(data)

        def recv(self, size):
            chunk = bytes(self.reply[:size])
            del self.reply[:size]
            return chunk

    reply = encode_modern(MSG.LONG_TIME_PREVIEW, 1, response_code=200, cipher=Cipher("none"))
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = FakeSocket(reply)
    camera.login_xml = "<logged-in />"
    camera.cipher = Cipher("none")

    result = camera.continue_preview("low")
    sent = bytes(camera.sock.sent)
    header = Header.unpack_from(sent[:24])
    payload = sent[24:]

    assert result.header.response_code == 200
    assert header.msg_id == MSG.LONG_TIME_PREVIEW
    assert int(header.msg_id) == 250
    assert b'<LongTimePreview version="1.1">' in payload
    assert b"<channelId>0</channelId>" in payload
    assert b"<streamType>subStream</streamType>" in payload
    assert b"<continuePreview>1</continuePreview>" in payload


def test_camera_continue_preview_can_disable_preview_continuation():
    class FakeSocket:
        def __init__(self, reply):
            self.reply = bytearray(reply)
            self.sent = bytearray()

        def settimeout(self, _timeout):
            pass

        def sendall(self, data):
            self.sent.extend(data)

        def recv(self, size):
            chunk = bytes(self.reply[:size])
            del self.reply[:size]
            return chunk

    reply = encode_modern(MSG.LONG_TIME_PREVIEW, 1, response_code=200, cipher=Cipher("none"))
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = FakeSocket(reply)
    camera.login_xml = "<logged-in />"
    camera.cipher = Cipher("none")

    camera.continue_preview("mainStream", enabled=False)

    assert b"<streamType>mainStream</streamType>" in bytes(camera.sock.sent)
    assert b"<continuePreview>0</continuePreview>" in bytes(camera.sock.sent)


def test_camera_context_manager_starts_dispatcher(monkeypatch):
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    calls = []

    monkeypatch.setattr(camera, "connect", lambda: calls.append("connect"))
    monkeypatch.setattr(camera, "login", lambda: calls.append("login"))
    monkeypatch.setattr(camera, "start_dispatcher", lambda: calls.append("dispatch") or camera)

    with camera as opened:
        assert opened is camera

    assert calls == ["connect", "login", "dispatch"]


def test_camera_login_waits_for_battery_list_on_solo_camera(monkeypatch):
    legacy = Message(
        Header(MSG.LOGIN, 0, 0, 0, 1, 0, MSG_CLASS.LEGACY),
        payload=xml_document("<LoginUser><nonce>nonce</nonce></LoginUser>"),
    )
    modern = Message(
        Header(MSG.LOGIN, 0, 0, 0, 1, 200, MSG_CLASS.MODERN),
        payload=xml_document("<DeviceInfo><type>wifi_solo_ipc</type></DeviceInfo>"),
    )
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = object()
    replies = iter((legacy, modern))

    monkeypatch.setattr(camera, "_send", lambda _data: None)
    monkeypatch.setattr(camera, "_recv", lambda: next(replies))

    camera.login()

    assert camera._session_readiness_required is True
    assert camera._session_ready.is_set() is False


def test_camera_login_does_not_wait_for_non_battery_camera(monkeypatch):
    legacy = Message(
        Header(MSG.LOGIN, 0, 0, 0, 1, 0, MSG_CLASS.LEGACY),
        payload=xml_document("<LoginUser><nonce>nonce</nonce></LoginUser>"),
    )
    modern = Message(
        Header(MSG.LOGIN, 0, 0, 0, 1, 200, MSG_CLASS.MODERN),
        payload=xml_document("<DeviceInfo><type>ipc</type></DeviceInfo>"),
    )
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = object()
    camera._session_ready.clear()
    replies = iter((legacy, modern))

    monkeypatch.setattr(camera, "_send", lambda _data: None)
    monkeypatch.setattr(camera, "_recv", lambda: next(replies))

    camera.login()

    assert camera._session_readiness_required is False
    assert camera._session_ready.is_set() is True


def test_camera_battery_list_marks_session_ready():
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera._session_readiness_required = True
    camera._session_ready.clear()
    battery_list = Message(
        Header(MSG.BATTERY_LIST, 0, 0, 0, 2, 0, MSG_CLASS.MODERN),
    )

    camera._dispatch_message(battery_list)

    assert camera._session_ready.is_set() is True
    assert camera._dispatch_unmatched[-1] is battery_list


def test_camera_reconnect_waits_for_battery_session_readiness(monkeypatch):
    class FakeSocket:
        def close(self):
            pass

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = FakeSocket()
    camera.login_xml = "<logged-in />"
    camera._dispatcher_requested = True
    calls = []

    def connect():
        calls.append("connect")
        camera.sock = FakeSocket()

    def login():
        calls.append("login")
        camera.login_xml = "<DeviceInfo><type>wifi_solo_ipc</type></DeviceInfo>"
        camera._session_readiness_required = True
        camera._session_ready.clear()

    def start_dispatcher():
        calls.append("dispatch")
        camera._dispatch_message(Message(Header(MSG.BATTERY_LIST, 0, 0, 0, 2, 0, MSG_CLASS.MODERN)))
        return camera

    monkeypatch.setattr(camera, "connect", connect)
    monkeypatch.setattr(camera, "login", login)
    monkeypatch.setattr(camera, "start_dispatcher", start_dispatcher)

    camera.reconnect()

    assert calls == ["connect", "login", "dispatch"]
    assert camera._session_ready.is_set() is True


def test_camera_reconnect_restarts_dead_dispatcher(monkeypatch):
    class DeadThread:
        def is_alive(self):
            return False

        def join(self, timeout=None):
            pass

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera._dispatch_thread = DeadThread()
    calls = []

    monkeypatch.setattr(camera, "connect", lambda: calls.append("connect"))
    monkeypatch.setattr(camera, "login", lambda: calls.append("login"))
    monkeypatch.setattr(camera, "start_dispatcher", lambda: calls.append("dispatch") or camera)

    camera.reconnect()

    assert calls == ["connect", "login", "dispatch"]


def test_camera_reconnect_preserves_dispatcher_managed_keepalive(monkeypatch):
    class DeadThread:
        def is_alive(self):
            return False

        def join(self, timeout=None):
            pass

    class AliveThread:
        def is_alive(self):
            return True

    class FakeSocket:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    old_socket = FakeSocket()
    new_socket = FakeSocket()
    camera.sock = old_socket
    camera.login_xml = "<logged-in />"
    camera._dispatch_thread = DeadThread()
    camera._dispatcher_requested = True
    calls = []

    def connect():
        calls.append("connect")
        camera.sock = new_socket

    def login():
        calls.append("login")
        camera.login_xml = "<logged-in />"

    def start_dispatcher():
        calls.append("dispatch")
        camera._dispatch_thread = AliveThread()
        camera._dispatcher_requested = True
        return camera

    monkeypatch.setattr(camera, "connect", connect)
    monkeypatch.setattr(camera, "login", login)
    monkeypatch.setattr(camera, "start_dispatcher", start_dispatcher)
    monkeypatch.setattr(camera, "send", lambda msg_id, **kwargs: calls.append((msg_id, kwargs)) or 0)
    monkeypatch.setattr(camera, "_recv", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("_recv called")))

    camera.reconnect()

    assert old_socket.closed is True
    assert camera.sock is new_socket
    assert camera._dispatcher_requested is True
    assert calls == ["connect", "login", "dispatch"]
    assert camera.keepalive() == "sent"
    assert calls[-1] == (MSG.UDP_KEEPALIVE, {"channel_id": 0, "msg_num": 0})


def test_camera_stream_uses_dispatcher_on_same_transport(monkeypatch):
    class AliveThread:
        def is_alive(self):
            return True

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera._dispatch_thread = AliveThread()
    camera._dispatcher_requested = True
    camera.sock = object()
    camera.login_xml = "<logged-in />"

    monkeypatch.setattr(camera, "_read_stream_payloads_dispatched", lambda stream, *, stall_timeout: iter([b"payload"]))

    assert not hasattr(camera, "session")
    assert next(camera.read_stream_payloads("high")) == b"payload"


def test_battery_one_shot_uses_dispatcher_managed_session(monkeypatch):
    class AliveThread:
        def is_alive(self):
            return True

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera._dispatch_thread = AliveThread()
    camera._dispatcher_requested = True

    def command(msg_id, payload=b"", extension=b"", **kwargs):
        xml = xml_document(
            "<BatteryInfo>"
            "<channelId>0</channelId>"
            "<chargeStatus>charging</chargeStatus>"
            "<adapterStatus>solarPanel</adapterStatus>"
            "<batteryPercent>99</batteryPercent>"
            "</BatteryInfo>"
        )
        return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

    monkeypatch.setattr(camera, "command", command)

    assert camera.battery().info(mode="online")["level_percent"] == 99


def test_motion_watch_uses_dispatcher_managed_session(monkeypatch):
    class AliveThread:
        def is_alive(self):
            return True

    class Lease:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    class Subscription:
        active = True

        def close(self):
            self.active = False

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera._dispatch_thread = AliveThread()
    camera._dispatcher_requested = True
    camera.sock = object()
    camera.login_xml = "<logged-in />"
    subscriptions = []

    def subscribe_messages(msg_id, msg_num=None, *, maxsize=100):
        subscriptions.append((msg_id, msg_num, maxsize))
        return Subscription()

    monkeypatch.setattr(camera, "require_online", lambda: Lease())
    monkeypatch.setattr(camera, "subscribe_messages", subscribe_messages)
    monkeypatch.setattr(
        camera,
        "command",
        lambda msg_id, payload=b"", extension=b"", **kwargs: Message(
            Header(msg_id, 0, 0, 0, 1, 200, MSG_CLASS.MODERN),
            payload=b"",
        ),
    )

    with camera.motion().watch():
        pass

    assert subscriptions == [(MSG.MOTION, None, 100)]


def test_keepalive_does_not_receive_from_dispatcher_managed_session(monkeypatch):
    class AliveThread:
        def is_alive(self):
            return True

    class FakeSocket:
        def __init__(self):
            self.maintained = False

        def maintain(self):
            self.maintained = True

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = FakeSocket()
    camera.login_xml = "<logged-in />"
    camera._dispatch_thread = AliveThread()
    camera._dispatcher_requested = True
    sent = []

    monkeypatch.setattr(camera, "send", lambda msg_id, **kwargs: sent.append((msg_id, kwargs)) or 0)
    monkeypatch.setattr(camera, "_recv", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("_recv called")))

    assert camera.keepalive() == "sent"
    assert camera.sock.maintained is True
    assert sent == [(MSG.UDP_KEEPALIVE, {"channel_id": 0, "msg_num": 0})]


def test_keepalive_restarts_dead_dispatcher_without_receiving(monkeypatch):
    class DeadThread:
        def is_alive(self):
            return False

    class AliveThread:
        def is_alive(self):
            return True

    class FakeSocket:
        def maintain(self):
            pass

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = FakeSocket()
    camera.login_xml = "<logged-in />"
    camera._dispatch_thread = DeadThread()
    camera._dispatcher_requested = True
    calls = []

    def start_dispatcher():
        calls.append("dispatch")
        camera._dispatch_thread = AliveThread()
        return camera

    monkeypatch.setattr(camera, "start_dispatcher", start_dispatcher)
    monkeypatch.setattr(camera, "send", lambda msg_id, **kwargs: calls.append((msg_id, kwargs)) or 0)
    monkeypatch.setattr(camera, "_recv", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("_recv called")))

    assert camera.keepalive() == "sent"
    assert calls == ["dispatch", (MSG.UDP_KEEPALIVE, {"channel_id": 0, "msg_num": 0})]


def test_camera_read_stream_payloads_reconnects_after_stream_timeout(monkeypatch):
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    calls = {"stream": 0, "reconnect": 0}

    def read_once(stream, *, stall_timeout):
        calls["stream"] += 1
        if calls["stream"] == 1:
            raise TimeoutError("stream payload stalled")
        yield b"payload"

    def reconnect():
        calls["reconnect"] += 1

    monkeypatch.setattr(camera, "ensure_connected", lambda: None)
    monkeypatch.setattr(camera, "_read_stream_payloads_dispatched", read_once)
    monkeypatch.setattr(camera, "reconnect", reconnect)

    payloads = camera.read_stream_payloads("high")

    assert next(payloads) == b"payload"
    assert calls == {"stream": 2, "reconnect": 1}


def test_camera_read_stream_payloads_reconnects_after_stream_start_400(monkeypatch):
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    calls = {"stream": 0, "reconnect": 0}

    def read_once(stream, *, stall_timeout):
        calls["stream"] += 1
        if calls["stream"] == 1:
            raise ProtocolError("Stream start failed with response 400")
        yield b"payload"

    def reconnect():
        calls["reconnect"] += 1

    monkeypatch.setattr(camera, "ensure_connected", lambda: None)
    monkeypatch.setattr(camera, "_read_stream_payloads_dispatched", read_once)
    monkeypatch.setattr(camera, "reconnect", reconnect)

    payloads = camera.read_stream_payloads("high")

    assert next(payloads) == b"payload"
    assert calls == {"stream": 2, "reconnect": 1}


def test_camera_stop_stream_ignores_camera_400_reply():
    class FakeSocket:
        def __init__(self, reply):
            self.reply = bytearray(reply)
            self.sent = bytearray()

        def settimeout(self, _timeout):
            pass

        def sendall(self, data):
            self.sent.extend(data)

        def recv(self, size):
            chunk = bytes(self.reply[:size])
            del self.reply[:size]
            return chunk

    reply = encode_modern(MSG.VIDEO_STOP, 7, response_code=400, cipher=Cipher("none"))
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = FakeSocket(reply)
    camera.login_xml = "<logged-in />"
    camera.cipher = Cipher("none")
    camera.binary_msg_nums.add(7)
    camera.stop_stream("low", 7)
    sent = bytes(camera.sock.sent)
    header = Header.unpack_from(sent[:24])
    payload = sent[24:]
    assert header.msg_id == MSG.VIDEO_STOP
    assert header.stream_type == 1
    assert b"<handle>256</handle>" in payload
    assert 7 not in camera.binary_msg_nums


def test_camera_dispatcher_routes_messages_by_id_and_number():
    class FakeThread:
        def is_alive(self):
            return True

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera._dispatch_thread = FakeThread()
    video_7 = Message(Header(MSG.VIDEO, 5, 0, 0, 7, 200, MSG_CLASS.MODERN), payload=b"video7")
    video_8 = Message(Header(MSG.VIDEO, 5, 0, 0, 8, 200, MSG_CLASS.MODERN), payload=b"video8")
    battery_8 = Message(Header(MSG.BATTERY, 7, 0, 0, 8, 200, MSG_CLASS.MODERN), payload=b"battery")
    motion = Message(Header(MSG.MOTION, 6, 0, 0, 2, 200, MSG_CLASS.MODERN), payload=b"motion")

    with (
        camera.subscribe_messages(MSG.VIDEO, 7) as stream_7,
        camera.subscribe_messages(MSG.VIDEO, 8) as stream_8,
        camera.subscribe_messages(MSG.BATTERY, 8) as battery,
        camera.subscribe_messages(MSG.MOTION) as events,
    ):
        camera._dispatch_message(video_8)
        camera._dispatch_message(video_7)
        camera._dispatch_message(battery_8)
        camera._dispatch_message(motion)

        assert stream_7.recv(timeout=0.01) is video_7
        assert stream_8.recv(timeout=0.01) is video_8
        assert battery.recv(timeout=0.01) is battery_8
        assert events.recv(timeout=0.01) is motion


def test_dispatcher_returns_queued_reply_before_transport_error():
    class FakeThread:
        def is_alive(self):
            return True

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera._dispatch_thread = FakeThread()
    reply = Message(Header(MSG.BATTERY, 0, 0, 0, 12, 200, MSG_CLASS.MODERN), payload=b"battery")
    subscription = camera.subscribe_messages(MSG.BATTERY, 12)

    subscription.put(reply)
    subscription.fail(EOFError("closed after reply"))

    assert subscription.recv(timeout=0.01) is reply
    try:
        subscription.recv(timeout=0.01)
    except EOFError as exc:
        assert str(exc) == "closed after reply"
    else:
        raise AssertionError("dispatcher error must follow the already queued reply")


def test_camera_replies_to_incoming_keepalive():
    class FakeSocket:
        def __init__(self, reply):
            self.reply = bytearray(reply)
            self.sent = bytearray()
            self.untracked = bytearray()

        def settimeout(self, _timeout):
            pass

        def sendall(self, data):
            self.sent.extend(data)

        def send_untracked(self, data):
            self.untracked.extend(data)

        def recv(self, size):
            chunk = bytes(self.reply[:size])
            del self.reply[:size]
            return chunk

    incoming = encode_modern(MSG.UDP_KEEPALIVE, 9, channel_id=3, stream_type=1, cipher=Cipher("none"))
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = FakeSocket(incoming)
    camera.cipher = Cipher("none")
    msg = camera._recv()
    sent = bytes(camera.sock.untracked)
    header = Header.unpack_from(sent[:24])
    assert msg.header.msg_id == MSG.UDP_KEEPALIVE
    assert bytes(camera.sock.sent) == b""
    assert header.msg_id == MSG.UDP_KEEPALIVE
    assert header.msg_num == 9
    assert header.channel_id == 3
    assert header.stream_type == 1
    assert header.response_code == 200


def test_camera_replies_to_keepalive_even_when_response_is_200():
    class FakeSocket:
        def __init__(self, reply):
            self.reply = bytearray(reply)
            self.untracked = bytearray()

        def settimeout(self, _timeout):
            pass

        def sendall(self, _data):
            raise AssertionError("keepalive replies should not be tracked for resend")

        def send_untracked(self, data):
            self.untracked.extend(data)

        def recv(self, size):
            chunk = bytes(self.reply[:size])
            del self.reply[:size]
            return chunk

    incoming = encode_modern(MSG.UDP_KEEPALIVE, 0, response_code=200, cipher=Cipher("none"))
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = FakeSocket(incoming)
    camera.cipher = Cipher("none")
    msg = camera._recv()
    sent = bytes(camera.sock.untracked)
    header = Header.unpack_from(sent[:24])
    assert msg.header.msg_id == MSG.UDP_KEEPALIVE
    assert msg.header.response_code == 200
    assert header.msg_id == MSG.UDP_KEEPALIVE
    assert header.msg_num == 0
    assert header.response_code == 200


def test_camera_sd_card_api_is_available():
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    sd_card = camera.sd_card()
    assert hasattr(sd_card, "list")
    assert hasattr(sd_card, "files")
    assert hasattr(sd_card, "file")
    assert hasattr(sd_card, "filter")
    assert hasattr(sd_card.file({"file_name": "clip.mp4"}), "download")
    assert hasattr(sd_card, "remove")
    assert hasattr(sd_card, "format")


def test_motion_events_parse_alarm_event_list():
    xml = xml_document(
        '<AlarmEventList version="1.1">'
        '<AlarmEvent version="1.1"><channelId>0</channelId><status>MD</status>'
        "<AItype>people</AItype><recording>1</recording><timeStamp>42</timeStamp></AlarmEvent>"
        '<AlarmEvent version="1.1"><channelId>0</channelId><status>MD</status>'
        "<AItype>vehicle</AItype><recording>1</recording><timeStamp>43</timeStamp></AlarmEvent>"
        '<AlarmEvent version="1.1"><channelId>0</channelId><status>MD</status>'
        "<AItype>none</AItype><recording>1</recording><timeStamp>44</timeStamp></AlarmEvent>"
        '<AlarmEvent version="1.1"><channelId>0</channelId><status>none</status>'
        "<AItype>none</AItype><recording>0</recording><timeStamp>0</timeStamp></AlarmEvent>"
        "</AlarmEventList>"
    )
    root = Message(Header(MSG.MOTION, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml).xml_root
    events = parse_motion_events(root)

    assert [event.type for event in events] == [EVENTS.human, EVENTS.vehicle, EVENTS.motion, EVENTS.none]
    assert events[0] == EVENTS.human
    assert events[0].active is True
    assert events[-1].active is False


def test_camera_motion_api_is_available():
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    motion = camera.motion()
    assert hasattr(motion, "status")
    assert hasattr(motion.watch(), "__iter__")


def test_camera_events_normalizes_stop_to_last_active_type():
    camera = type("Camera", (), {"config": type("Config", (), {"channel_id": 0})()})()
    events = CameraEvents(camera)
    raw_events = [
        CameraEvent(EVENTS.human, active=True),
        CameraEvent(EVENTS.none, active=False),
    ]

    normalized = events._normalize_events(raw_events)

    assert [event.type for event in normalized] == [EVENTS.human, EVENTS.human]
    assert [event.active for event in normalized] == [True, False]


def test_camera_events_status_returns_immediate_motion_event():
    class Lease:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    class FakeCamera:
        def __init__(self):
            self.config = type("Config", (), {"channel_id": 0})()
            self.replies = [
                Message(
                    Header(MSG.MOTION, 0, 0, 0, 2, 200, MSG_CLASS.MODERN),
                    payload=xml_document(
                        '<AlarmEventList version="1.1">'
                        '<AlarmEvent version="1.1"><channelId>0</channelId><status>MD</status>'
                        "<AItype>people</AItype></AlarmEvent>"
                        "</AlarmEventList>"
                    ),
                )
            ]

        def require_online(self):
            return Lease()

        def ensure_connected(self):
            pass

        subscribe_messages = _fake_subscribe_messages

        def motion(self, *, channel_id=None):
            from pyneolink.motion import Motion

            return Motion(self, channel_id=channel_id)

        def command(self, msg_id, payload=b"", *, extension=b""):
            return Message(Header(msg_id, 0, 0, 0, 1, 200, MSG_CLASS.MODERN), payload=b"")

        def send(self, *args, **kwargs):
            pass

        def _recv(self, timeout=None):
            if self.replies:
                return self.replies.pop(0)
            raise TimeoutError("done")

    event, known = CameraEvents(FakeCamera()).status(timeout=0.1)

    assert known is True
    assert event.type == EVENTS.human
    assert event.active is True


def test_camera_events_status_can_keep_watch_open():
    class Lease:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    class FakeCamera:
        def __init__(self):
            self.config = type("Config", (), {"channel_id": 0})()
            self.commands = 0
            self.replies = [
                Message(
                    Header(MSG.MOTION, 0, 0, 0, 2, 200, MSG_CLASS.MODERN),
                    payload=xml_document(
                        '<AlarmEventList version="1.1">'
                        '<AlarmEvent version="1.1"><channelId>0</channelId><status>MD</status>'
                        "<AItype>people</AItype></AlarmEvent>"
                        "</AlarmEventList>"
                    ),
                ),
                Message(
                    Header(MSG.MOTION, 0, 0, 0, 3, 200, MSG_CLASS.MODERN),
                    payload=xml_document(
                        '<AlarmEventList version="1.1">'
                        '<AlarmEvent version="1.1"><channelId>0</channelId><status>none</status>'
                        "</AlarmEvent></AlarmEventList>"
                    ),
                ),
            ]

        def require_online(self):
            return Lease()

        def ensure_connected(self):
            pass

        subscribe_messages = _fake_subscribe_messages

        def command(self, msg_id, payload=b"", *, extension=b""):
            self.commands += 1
            return Message(Header(msg_id, 0, 0, 0, 1, 200, MSG_CLASS.MODERN), payload=b"")

        def send(self, *args, **kwargs):
            pass

        def _recv(self, timeout=None):
            if self.replies:
                return self.replies.pop(0)
            raise TimeoutError("done")

    with CameraEvents(FakeCamera()) as events:
        event, known = events.status(timeout=0.1, close=False)
        assert known is True
        assert event.type == EVENTS.human
        assert events._active is True

        event, known = events.status(timeout=0.1, close=False)
        assert known is True
        assert event.type == EVENTS.human
        assert event.active is False
        assert events.camera.commands == 1


def test_camera_events_status_restarts_closed_subscription():
    class Lease:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    class ClosedSubscription:
        active = False

        def close(self):
            pass

    class FakeCamera:
        def __init__(self):
            self.config = type("Config", (), {"channel_id": 0})()
            self.commands = 0
            self.subscriptions = 0
            self.replies = [
                Message(
                    Header(MSG.MOTION, 0, 0, 0, 2, 200, MSG_CLASS.MODERN),
                    payload=xml_document(
                        '<AlarmEventList version="1.1">'
                        '<AlarmEvent version="1.1"><channelId>0</channelId><status>MD</status>'
                        "</AlarmEvent></AlarmEventList>"
                    ),
                )
            ]

        @property
        def dispatcher_active(self):
            return True

        def require_online(self):
            return Lease()

        def ensure_connected(self):
            pass

        def reconnect(self):
            pass

        def subscribe_messages(self, msg_id, msg_num=None, *, maxsize=100):
            self.subscriptions += 1
            return self

        def command(self, msg_id, payload=b"", *, extension=b""):
            self.commands += 1
            return Message(Header(msg_id, 0, 0, 0, 1, 200, MSG_CLASS.MODERN), payload=b"")

        def recv(self, *, timeout=None):
            if self.replies:
                return self.replies.pop(0)
            raise TimeoutError("done")

        def send(self, *args, **kwargs):
            pass

        def _unsubscribe(self, subscription):
            pass

    events = CameraEvents(FakeCamera())
    events.start()
    events._subscription = ClosedSubscription()

    event, known = events.status(timeout=0.1, close=False)

    assert known is True
    assert event.type == EVENTS.motion
    assert events.camera.subscriptions == 2
    assert events.camera.commands == 2


def test_camera_motion_status_marks_timeout_as_unknown():
    class Lease:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    class FakeCamera:
        def __init__(self):
            self.config = type("Config", (), {"channel_id": 0})()

        def require_online(self):
            return Lease()

        def ensure_connected(self):
            pass

        subscribe_messages = _fake_subscribe_messages

        def motion(self, *, channel_id=None):
            from pyneolink.motion import Motion

            return Motion(self, channel_id=channel_id)

        def command(self, msg_id, payload=b"", *, extension=b""):
            return Message(Header(msg_id, 0, 0, 0, 1, 200, MSG_CLASS.MODERN), payload=b"")

        def send(self, *args, **kwargs):
            pass

        def _recv(self, timeout=None):
            raise TimeoutError("done")

    status = Camera.motion_status(FakeCamera(), timeout=0.01)

    assert status["type"] == "none"
    assert status["active"] is False
    assert status["known"] is False


def test_motion_watch_duration_stops_iterator():
    class Lease:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    class FakeCamera:
        def __init__(self):
            self.config = type("Config", (), {"channel_id": 0})()

        def require_online(self):
            return Lease()

        def ensure_connected(self):
            pass

        subscribe_messages = _fake_subscribe_messages

        def command(self, msg_id, payload=b"", *, extension=b""):
            return Message(Header(msg_id, 0, 0, 0, 1, 200, MSG_CLASS.MODERN), payload=b"")

        def send(self, *args, **kwargs):
            pass

        def _recv(self, timeout=None):
            raise TimeoutError("done")

    events = CameraEvents(FakeCamera(), duration=0.01)

    try:
        next(events)
    except StopIteration:
        pass
    else:
        raise AssertionError("duration-limited watch should stop")


def test_talk_ability_parses_voice_config():
    xml = xml_document(
        '<TalkAbility version="1.1">'
        "<duplexList><duplex>FDX</duplex></duplexList>"
        "<audioStreamModeList><audioStreamMode>followVideoStream</audioStreamMode></audioStreamModeList>"
        "<audioConfigList><audioConfig>"
        "<audioType>adpcm</audioType>"
        "<sampleRate>16000</sampleRate>"
        "<samplePrecision>16</samplePrecision>"
        "<lengthPerEncoder>512</lengthPerEncoder>"
        "<soundTrack>mono</soundTrack>"
        "</audioConfig></audioConfigList>"
        "</TalkAbility>"
    )
    root = Message(Header(MSG.TALKABILITY, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml).xml_root

    config = parse_talk_config(root, channel_id=0)

    assert config.audio_type == "adpcm"
    assert config.sample_rate == 16000
    assert config.block_align == 260
    assert config.samples_per_block == 513


def test_voice_adpcm_bcmedia_packet_shape():
    block = ImaAdpcmEncoder().encode_block([0, 1000, -1000, 500, -500])
    packet = serialize_bcmedia_adpcm(block)

    assert packet[:4] == b"01wb"
    assert struct.unpack("<H", packet[8:10])[0] == 0x0100
    assert packet[12:].startswith(block)


def test_voice_adpcm_packs_low_nibble_first():
    block = ImaAdpcmEncoder().encode_block([0, 1000, 0])
    assert block[4] == 0xA7


def test_voice_adpcm_pads_odd_trailing_nibble_in_low_half():
    block = ImaAdpcmEncoder().encode_block([0, 1000])
    assert block[4] == 0x07


def test_voice_adpcm_level_hint_reports_silence_as_zero():
    block = b"\x00\x00\x00\x00" + (b"\x00" * 64)

    assert adpcm_level_hint(block) == 0


def test_voice_tone_source_generates_non_silent_blocks():
    config = type("Config", (), {"sample_rate": 16000, "samples_per_block": 1025})()

    block = next(adpcm_blocks_from_tone(config, frequency=1000.0, seconds=0.1, volume=0.5))

    assert adpcm_level_hint(block) > 0


def test_voice_ffprobe_audio_info_accepts_mp3_metadata():
    info = audio_info_from_ffprobe(
        Path("voice.mp3"),
        {
            "streams": [
                {
                    "codec_type": "audio",
                    "codec_name": "mp3",
                    "sample_rate": "44100",
                    "channels": 2,
                    "duration": "1.5",
                }
            ],
            "format": {"format_name": "mp3", "duration": "1.5"},
        },
    )

    assert info.format_name == "mp3"
    assert info.codec_name == "mp3"
    assert info.sample_rate == 44100
    assert info.channels == 2
    assert info.duration == 1.5


def test_voice_ffprobe_audio_info_rejects_files_without_audio():
    try:
        audio_info_from_ffprobe(Path("image.jpg"), {"streams": [{"codec_type": "video"}], "format": {}})
    except ValueError as exc:
        assert "no audio stream" in str(exc)
    else:
        raise AssertionError("file without audio should be rejected")


def test_camera_voice_api_is_available():
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    assert hasattr(camera.voice(), "play")
    assert hasattr(camera.voice(), "microphone")
    assert hasattr(camera.voice(), "siren")


def test_camera_settings_api_is_available():
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    settings = camera.settings()

    assert isinstance(settings, Settings)
    assert isinstance(settings.ir, Ir)
    assert isinstance(settings.pir, Pir)
    assert hasattr(settings.ir, "status")
    assert hasattr(settings.ir, "on")
    assert hasattr(settings.ir, "off")
    assert hasattr(settings.ir, "auto")
    assert hasattr(settings.pir, "status")
    assert hasattr(settings.pir, "on")
    assert hasattr(settings.pir, "off")


def test_camera_ptz_api_is_available():
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    assert isinstance(camera.ptz(), Ptz)
    assert hasattr(camera.ptz(), "presets")
    assert hasattr(camera.ptz(), "goto_preset")


def test_ptz_presets_reads_stored_preset_list():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 2})()

        def __init__(self):
            self.calls = []

        def command(self, msg_id, payload=b"", *, extension=b"", **kwargs):
            self.calls.append((msg_id, payload, extension, kwargs))
            xml = xml_document(
                '<PtzPreset version="1.1"><presetList>'
                "<preset><id>0</id><name>Box</name><enable>1</enable></preset>"
                "<preset><id>2</id><name>Tractor</name><enable>0</enable></preset>"
                "</presetList></PtzPreset>"
            )
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

    camera = FakeCamera()
    presets = Ptz(camera).presets()

    assert presets == (
        PtzPreset(id=0, name="Box", enabled=True),
        PtzPreset(id=2, name="Tractor", enabled=False),
    )
    msg_id, payload, extension, kwargs = camera.calls[0]
    assert msg_id == MSG.PTZ_PRESET_LIST
    assert payload == b""
    assert b"<channelId>2</channelId>" in extension
    assert kwargs == {"retry_on_timeout": False, "reconnect_retries": 0}


def test_ptz_goto_preset_sends_topos_without_snapshot_side_effect():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.calls = []

        def command(self, msg_id, payload=b"", *, extension=b"", **kwargs):
            self.calls.append(("command", msg_id, payload, extension, kwargs))
            return Message(Header(msg_id, 0, 0, 0, 1, 200, MSG_CLASS.MODERN), payload=b"")

    camera = FakeCamera()
    Ptz(camera).goto_preset(3)

    assert len(camera.calls) == 1
    _, msg_id, payload, extension, kwargs = camera.calls[0]
    assert msg_id == MSG.PTZ_PRESET
    assert b"<id>3</id>" in payload
    assert b"<command>toPos</command>\n\n</preset>" in payload
    assert b"<channelId>0</channelId>" in extension
    assert kwargs == {"retry_on_timeout": False, "reconnect_retries": 0}


def test_ptz_goto_preset_resolves_name_in_same_camera_session():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.calls = []

        def command(self, msg_id, payload=b"", *, extension=b"", **kwargs):
            self.calls.append((msg_id, payload, extension, kwargs))
            if msg_id == MSG.PTZ_PRESET_LIST:
                xml = xml_document(
                    '<PtzPreset version="1.1"><presetList>'
                    "<preset><id>0</id><name>vorota</name></preset>"
                    "<preset><id>1</id><name>garage</name></preset>"
                    "</presetList></PtzPreset>"
                )
                return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)
            return Message(Header(msg_id, 0, 0, 0, 2, 200, MSG_CLASS.MODERN), payload=b"")

    camera = FakeCamera()
    Ptz(camera).goto_preset("Garage")

    assert [call[0] for call in camera.calls] == [MSG.PTZ_PRESET_LIST, MSG.PTZ_PRESET]
    assert b"<id>1</id>" in camera.calls[1][1]


def test_ptz_goto_preset_rejects_unknown_name_without_moving():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.calls = []

        def command(self, msg_id, payload=b"", *, extension=b"", **kwargs):
            self.calls.append(msg_id)
            xml = xml_document('<PtzPreset version="1.1"><presetList></presetList></PtzPreset>')
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

    camera = FakeCamera()
    try:
        Ptz(camera).goto_preset("missing")
    except ValueError as exc:
        assert "missing" in str(exc)
    else:
        raise AssertionError("unknown PTZ preset name was accepted")

    assert camera.calls == [MSG.PTZ_PRESET_LIST]


def test_ptz_goto_preset_rejects_invalid_id_before_command():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

    try:
        Ptz(FakeCamera()).goto_preset(256)
    except ValueError as exc:
        assert "0 through 255" in str(exc)
    else:
        raise AssertionError("invalid PTZ preset ID was accepted")


def test_ptz_goto_preset_rejects_camera_error():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def command(self, msg_id, payload=b"", *, extension=b"", **kwargs):
            return Message(Header(msg_id, 0, 0, 0, 1, 400, MSG_CLASS.MODERN), payload=b"")

    try:
        Ptz(FakeCamera()).goto_preset(1)
    except ProtocolError as exc:
        assert "response 400" in str(exc)
    else:
        raise AssertionError("rejected PTZ preset was accepted")


def test_cli_pir_command_parses_action():
    args = CLI().parse_args(["pir", "--config", "file.conf", "--camera", "Camera name", "status"])

    assert args.command == "pir"
    assert args.config == "file.conf"
    assert args.camera == "Camera name"
    assert args.action == "status"


def test_cli_global_camera_is_not_overwritten_by_subcommand_default():
    args = CLI().parse_args(["--camera", "Camera name", "info"])

    assert args.command == "info"
    assert args.camera == "Camera name"


def test_cli_ir_command_parses_action():
    args = CLI().parse_args(["ir", "--config", "file.conf", "--camera", "Camera name", "auto"])

    assert args.command == "ir"
    assert args.config == "file.conf"
    assert args.camera == "Camera name"
    assert args.action == "auto"


def test_cli_ptz_command_parses_preset_action_and_id():
    args = CLI().parse_args(["ptz", "--config", "file.conf", "--camera", "Camera name", "preset", "3"])

    assert args.command == "ptz"
    assert args.config == "file.conf"
    assert args.camera == "Camera name"
    assert args.action == "preset"
    assert args.preset_id == 3


def test_cli_ptz_command_parses_preset_action_and_name():
    args = CLI().parse_args(["ptz", "--config", "file.conf", "--camera", "Camera name", "preset", "garage"])

    assert args.action == "preset"
    assert args.preset_id == "garage"


def test_cli_led_command_accepts_auto_alias():
    args = CLI().parse_args(["led", "--config", "file.conf", "--camera", "Camera name", "auto"])

    assert args.command == "led"
    assert args.config == "file.conf"
    assert args.camera == "Camera name"
    assert args.value == "auto"


def test_camera_led_auto_delegates_to_ir_setting():
    class FakeIr:
        def __init__(self):
            self.calls = []

        def status(self):
            self.calls.append("status")
            return {"mode": "off"}

        def on(self):
            self.calls.append("on")
            return {"mode": "on"}

        def off(self):
            self.calls.append("off")
            return {"mode": "off"}

        def auto(self):
            self.calls.append("auto")
            return {"mode": "auto"}

    class FakeSettings:
        def __init__(self, ir):
            self.ir = ir

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    ir = FakeIr()
    camera.ensure_connected = lambda: None
    camera.settings = lambda: FakeSettings(ir)

    assert camera.led()["mode"] == "off"
    assert camera.led("auto")["mode"] == "auto"
    assert ir.calls == ["status", "auto"]


def test_ir_status_parses_led_state():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 3})()

        def command(self, msg_id, payload=b"", *, extension=b""):
            self.msg_id = msg_id
            self.extension = extension
            xml = xml_document(
                '<LedState version="1.1">'
                "<channelId>3</channelId>"
                "<ledVersion>2</ledVersion>"
                "<state>auto</state>"
                "<lightState>open</lightState>"
                "</LedState>"
            )
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

    camera = FakeCamera()
    status = Ir(camera).status()

    assert camera.msg_id == MSG.GET_LED
    assert b"<channelId>3</channelId>" in camera.extension
    assert status["mode"] == "auto"
    assert status["state"] == "auto"
    assert status["channel_id"] == 3
    assert status["light_state"] == "open"


def test_ir_auto_updates_state_and_preserves_status_led():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.sent = []
            self.replies = [
                xml_document(
                    '<LedState version="1.1">'
                    "<channelId>0</channelId>"
                    "<ledVersion>2</ledVersion>"
                    "<state>close</state>"
                    "<lightState>open</lightState>"
                    "</LedState>"
                ),
                xml_document(
                    '<LedState version="1.1">'
                    "<channelId>0</channelId>"
                    "<state>auto</state>"
                    "<lightState>open</lightState>"
                    "</LedState>"
                ),
            ]

        def command(self, msg_id, payload=b"", *, extension=b"", **_kwargs):
            if msg_id == MSG.SET_LED:
                self.sent.append((msg_id, payload, extension))
                return Message(Header(msg_id, 0, 0, 0, 11, 200, MSG_CLASS.MODERN), payload=b"")
            xml = self.replies.pop(0)
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

        def send(self, msg_id, payload=b"", *, extension=b"", **_kwargs):
            self.sent.append((msg_id, payload, extension))
            return 11

        def _recv(self, timeout=None):
            return Message(Header(MSG.SET_LED, 0, 0, 0, 11, 200, MSG_CLASS.MODERN), payload=b"")

    camera = FakeCamera()
    status = Ir(camera).auto()

    msg_id, payload, extension = camera.sent[0]
    assert msg_id == MSG.SET_LED
    assert b"<channelId>0</channelId>" in extension
    assert b"<LedState" in payload
    assert b"<state>auto</state>" in payload
    assert b"<lightState>open</lightState>" in payload
    assert b"<ledVersion>" not in payload
    assert status["mode"] == "auto"


def test_pir_status_parses_rf_alarm_cfg():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 2})()

        def command(self, msg_id, payload=b"", *, extension=b""):
            self.msg_id = msg_id
            self.extension = extension
            xml = xml_document(
                '<rfAlarmCfg version="1.1">'
                "<rfID>2</rfID>"
                "<enable>1</enable>"
                "<sensitivity>80</sensitivity>"
                "<sensiValue>3</sensiValue>"
                "<reduceFalseAlarm>1</reduceFalseAlarm>"
                "</rfAlarmCfg>"
            )
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

    camera = FakeCamera()
    status = Pir(camera).status()

    assert camera.msg_id == MSG.GET_PIR_ALARM
    assert b"<rfId>2</rfId>" in camera.extension
    assert status["enabled"] is True
    assert status["rf_id"] == 2
    assert status["sensitivity"] == 80
    assert status["sensi_value"] == 3
    assert status["reduce_false_alarm"] is True


def test_pir_on_updates_enable_and_preserves_payload_shape():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.sent = []
            self.replies = [
                xml_document(
                    '<rfAlarmCfg version="1.1">'
                    "<rfID>0</rfID>"
                    "<enable>0</enable>"
                    "<sensitivity>70</sensitivity>"
                    "<sensiValue>2</sensiValue>"
                    "<reduceFalseAlarm>0</reduceFalseAlarm>"
                    "<timeBlockList><timeBlock><enable>1</enable></timeBlock></timeBlockList>"
                    "</rfAlarmCfg>"
                ),
                xml_document(
                    '<rfAlarmCfg version="1.1">'
                    "<rfID>0</rfID>"
                    "<enable>1</enable>"
                    "<sensitivity>70</sensitivity>"
                    "<sensiValue>2</sensiValue>"
                    "<reduceFalseAlarm>0</reduceFalseAlarm>"
                    "<timeBlockList><timeBlock><enable>1</enable></timeBlock></timeBlockList>"
                    "</rfAlarmCfg>"
                ),
            ]

        def command(self, msg_id, payload=b"", *, extension=b"", **_kwargs):
            if msg_id == MSG.SET_PIR_ALARM:
                self.sent.append((msg_id, payload, extension))
                return Message(Header(msg_id, 0, 0, 0, 9, 200, MSG_CLASS.MODERN), payload=b"")
            xml = self.replies.pop(0)
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

        def send(self, msg_id, payload=b"", *, extension=b"", **_kwargs):
            self.sent.append((msg_id, payload, extension))
            return 9

        def _recv(self, timeout=None):
            return Message(Header(MSG.SET_PIR_ALARM, 0, 0, 0, 9, 200, MSG_CLASS.MODERN), payload=b"")

    camera = FakeCamera()
    status = Pir(camera).on()

    msg_id, payload, extension = camera.sent[0]
    assert msg_id == MSG.SET_PIR_ALARM
    assert b"<rfId>0</rfId>" in extension
    assert b"<rfAlarmCfg" in payload
    assert b"<enable>1</enable>" in payload
    assert b"<sensitivity>70</sensitivity>" in payload
    assert b"<timeBlockList>" in payload
    assert status["enabled"] is True


def test_voice_siren_sends_play_audio_payload():
    class FakeCamera:
        def __init__(self):
            self.config = type("Config", (), {"channel_id": 2})()
            self.calls = []
            self.debug = False

        def command(self, msg_id, payload=b"", *, extension=b""):
            self.calls.append((msg_id, payload, extension))
            return Message(Header(msg_id, 0, 0, 0, 1, 200, MSG_CLASS.MODERN), payload=b"")

    camera = FakeCamera()
    Voice(camera).siren()

    msg_id, payload, extension = camera.calls[0]
    assert msg_id == MSG.PLAY_AUDIO
    assert b"<channelId>2</channelId>" in extension
    assert b"<audioPlayInfo" in payload
    assert b"<playDuration>0</playDuration>" in payload
    assert b"<playTimes>1</playTimes>" in payload
    assert b"<onOff>0</onOff>" in payload


def test_camera_snapshot_collects_binary_snap_packets(tmp_path):
    class FakeSocket:
        def __init__(self, reply):
            self.reply = bytearray(reply)
            self.sent = bytearray()

        def settimeout(self, _timeout):
            pass

        def sendall(self, data):
            self.sent.extend(data)

        def recv(self, size):
            chunk = bytes(self.reply[:size])
            del self.reply[:size]
            return chunk

    info_xml = xml_document(
        '<Snap version="1.1"><channelId>0</channelId><fileName>front.jpg</fileName><pictureSize>4</pictureSize></Snap>'
    )
    binary_ext = payloads.extension_binary.format(channel_id=0)

    def snap_replies(msg_num):
        return b"".join(
            [
                encode_modern(MSG.SNAP, msg_num, info_xml, response_code=200, cipher=Cipher("none")),
                encode_modern(
                    MSG.SNAP, 77, b"\xff\xd8", extension=binary_ext, response_code=200, cipher=Cipher("none")
                ),
                encode_modern(
                    MSG.SNAP, 77, b"\xff\xd9", extension=binary_ext, response_code=201, cipher=Cipher("none")
                ),
            ]
        )

    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    camera.sock = FakeSocket(snap_replies(1))
    camera.login_xml = "<logged-in />"
    camera.cipher = Cipher("none")

    data = camera.snapshot()
    sent = bytes(camera.sock.sent)
    header = Header.unpack_from(sent[:24])
    payload = sent[24:]

    assert data == b"\xff\xd8\xff\xd9"
    assert header.msg_id == MSG.SNAP
    assert b"<Snap" in payload
    assert b"<streamType>main</streamType>" in payload
    assert b"<fullFrame>0</fullFrame>" in payload

    camera.sock = FakeSocket(snap_replies(2))
    path = camera.snapshot(out=tmp_path)
    assert path == tmp_path / "front.jpg"
    assert path.read_bytes() == b"\xff\xd8\xff\xd9"


def test_camera_snapshot_reconnects_once_after_timeout(tmp_path):
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    calls = {"snapshot": 0, "reconnect": 0}

    def snapshot_once(*, out, **request):
        calls["snapshot"] += 1
        if calls["snapshot"] == 1:
            raise TimeoutError("Timed out waiting for UDP Baichuan data")
        return b"jpeg"

    def reconnect():
        calls["reconnect"] += 1

    camera._snapshot_once = snapshot_once
    camera.reconnect = reconnect

    assert camera.snapshot() == b"jpeg"
    assert calls == {"snapshot": 2, "reconnect": 1}


def test_stream_recorder_writes_mpegts_and_stops_stream(tmp_path):
    class FakeCamera:
        def __init__(self):
            self.stopped = []
            self.replies = [
                Message(
                    Header(MSG.VIDEO, 0, 0, 0, 7, 200, MSG_CLASS.MODERN),
                    payload=_bcmedia_info(fps=15) + _bcmedia_iframe(),
                )
            ]

        def read_stream_payloads(self, stream):
            self.stream = stream
            try:
                while self.replies:
                    yield self.replies.pop(0).payload
            finally:
                self.stopped.append((stream, 7))

    out = tmp_path / "clip"
    camera = FakeCamera()
    # Slow Windows CI runners can miss a 10 ms deadline before the recorder
    # thread reads the first fake stream packet.
    path = StreamRecorder(camera, out=out, stream="mainStream", duration=1.0).start().wait()
    data = path.read_bytes()

    assert path == tmp_path / "clip.ts"
    assert data.startswith(b"\x47")
    assert len(data) % 188 == 0
    assert camera.stopped == [("mainStream", 7)]


def _bcmedia_info(*, fps: int) -> bytes:
    data = bytearray(32)
    data[:4] = b"1001"
    data[4:16] = struct.pack("<III", 32, 2304, 1296)
    data[17] = fps
    return bytes(data)


def _bcmedia_iframe() -> bytes:
    payload = b"\x00\x00\x00\x01\x65\x88\x84"
    header = b"00dc" + b"H264" + struct.pack("<IIII", len(payload), 0, 0, 0)
    padding = b"\x00" * ((8 - len(payload) % 8) % 8)
    return header + payload + padding


def test_sd_card_filter_and_danger_guards():
    camera = Camera(uuid="ABCDEF0123456789", password="secret", state_path=None)
    sd_card = camera.sd_card()
    files = [
        {"file_name": "front_2026-06-01.mp4", "start_time": "2026-06-01T10:00:00", "end_time": "2026-06-01T10:05:00"},
        {"file_name": "front_2026-06-02.mp4", "start_time": "2026-06-02T10:00:00", "end_time": "2026-06-02T10:05:00"},
    ]
    assert len(sd_card.filter(files, start="2026-06-02", end="2026-06-02")) == 1
    try:
        sd_card.format()
    except DangerousSdCardOperation:
        pass
    else:
        raise AssertionError("format must require an explicit confirmation")


def test_sd_card_download_skips_existing_file(tmp_path):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

    target = tmp_path / "clip.mp4"
    target.write_bytes(b"12345")
    messages = []
    sd_card = SdCard(FakeCamera())

    result = sd_card.file({"file_name": "clip.mp4", "size": 5}).download(
        tmp_path,
        rewrite_exists=False,
        progress=messages.append,
    )

    assert result == target
    assert messages == [f"  skipped existing file: {target}"]


def test_sd_card_download_replaces_existing_non_mp4_with_wrong_size(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

    target = tmp_path / "clip.bin"
    target.write_bytes(b"final-mp4")
    stale_part = tmp_path / "clip.bin.download8_full_high_class6482.part"
    stale_part.write_bytes(b"partial")
    messages = []
    sd_card = SdCard(FakeCamera())

    def fake_download_once(*args, **kwargs):
        output = args[3]
        output.write_bytes(b"x" * 999999)
        return output

    monkeypatch.setattr(sd_card, "_download_once", fake_download_once)

    result = sd_card.file({"file_name": "clip.bin", "size": 999999}).download(
        tmp_path,
        rewrite_exists=False,
        progress=messages.append,
    )

    assert result == target
    assert target.stat().st_size == 999999
    assert stale_part.exists()
    assert messages == [f"  existing file size differs; downloading again: {target} local=9 bytes camera=999999 bytes"]


def test_sd_card_download_accepts_existing_finalized_mp4(tmp_path):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

    target = tmp_path / "clip.mp4"
    target.write_bytes(b"x" * 950)
    messages = []

    result = (
        SdCard(FakeCamera())
        .file({"file_name": "clip.mp4", "size": 1000})
        .download(
            tmp_path,
            rewrite_exists=False,
            progress=messages.append,
        )
    )

    assert result == target
    assert messages == [f"  skipped existing file: {target}"]


def test_sd_card_download_rejects_partial_playback_without_terminal_marker(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def send(self, *_args, **_kwargs):
            return 0

    query = _FileInfoQuery(
        "playback143/range-mainStream-nosub/bcmedia",
        MSG.FILE_PLAYBACK,
        b"request",
        msg_class=MSG_CLASS.MODERN,
    )
    sd_card = SdCard(FakeCamera())
    monkeypatch.setattr("pyneolink.sd_card._download_queries", lambda *_args: [query])

    def partial_download(_query, output, **_kwargs):
        output.write_bytes(b"x" * 95)
        return _DownloadTransfer(written=95, completed=False)

    monkeypatch.setattr(sd_card, "_download_with_query", partial_download)

    try:
        sd_card._download_once(
            {},
            {},
            "clip",
            tmp_path / "clip.bin",
            expected_size=100,
            chunk_limit=0,
            progress=None,
            max_attempts=1,
            recv_timeout=0.1,
            ignore_playback_terminal=False,
        )
    except DownloadSizeMismatch as exc:
        assert "downloaded 95 bytes, expected 100 bytes" in str(exc)
    else:
        raise AssertionError("partial playback without response 300 must fail")


def test_sd_card_download_reconnects_instead_of_trying_fallback_after_partial_data(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def send(self, *_args, **_kwargs):
            return 0

    queries = [
        _FileInfoQuery(
            "playback143/range-mainStream-nosub/bcmedia",
            MSG.FILE_PLAYBACK,
            b"primary",
            msg_class=MSG_CLASS.MODERN,
        ),
        _FileInfoQuery(
            "playback143/range-mainStream/bcmedia",
            MSG.FILE_PLAYBACK,
            b"fallback",
            msg_class=MSG_CLASS.MODERN,
        ),
    ]
    sd_card = SdCard(FakeCamera())
    calls = []
    monkeypatch.setattr("pyneolink.sd_card._download_queries", lambda *_args: queries)

    def interrupted_download(query, output, **_kwargs):
        calls.append(query.label)
        output.write_bytes(b"partial")
        return _DownloadTransfer(written=7, completed=False)

    monkeypatch.setattr(sd_card, "_download_with_query", interrupted_download)

    try:
        sd_card._download_once(
            {},
            {},
            "clip",
            tmp_path / "clip.bin",
            expected_size=100,
            chunk_limit=0,
            progress=None,
            max_attempts=2,
            recv_timeout=0.1,
            ignore_playback_terminal=False,
        )
    except DownloadSizeMismatch:
        pass
    else:
        raise AssertionError("interrupted transfer must request a fresh connection")

    assert calls == ["playback143/range-mainStream-nosub/bcmedia"]


def test_sd_card_download_reconnects_after_size_mismatch(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.reconnects = 0

        def reconnect(self):
            self.reconnects += 1

    camera = FakeCamera()
    sd_card = SdCard(camera)
    calls = []
    messages = []

    def fake_download_once(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            raise DownloadSizeMismatch("Downloaded 1 bytes, expected 5 bytes")
        target = args[3]
        target.write_bytes(b"12345")
        return target

    monkeypatch.setattr(sd_card, "_download_once", fake_download_once)
    monkeypatch.setattr("pyneolink.sd_card.monotonic_clock.sleep", lambda seconds: None)

    result = sd_card.file({"file_name": "clip.mp4", "size": 5}).download(
        tmp_path,
        reconnect_retries=1,
        progress=messages.append,
    )

    assert result == tmp_path / "clip.mp4"
    assert camera.reconnects == 1
    assert len(calls) == 2
    assert any("reconnect attempt 1/1 after" in message for message in messages)


def test_sd_card_download_uses_delayed_reconnect_after_regular_attempts_fail(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.reconnects = 0

        def reconnect(self):
            self.reconnects += 1
            if self.reconnects == 1:
                raise TimeoutError("still offline")

    camera = FakeCamera()
    sd_card = SdCard(camera)
    downloads = 0
    sleeps = []
    messages = []

    def fake_download_once(*args, **kwargs):
        nonlocal downloads
        downloads += 1
        if downloads == 1:
            raise DownloadSizeMismatch("partial")
        target = args[3]
        target.write_bytes(b"complete")
        return target

    monkeypatch.setattr(sd_card, "_download_once", fake_download_once)
    monkeypatch.setattr("pyneolink.sd_card.monotonic_clock.sleep", sleeps.append)

    result = sd_card.file({"file_name": "clip.mp4"}).download(
        tmp_path,
        reconnect_retries=1,
        reconnect_delay=5,
        delayed_reconnect_retries=2,
        delayed_reconnect_delay=120,
        reconnect_jitter=0,
        progress=messages.append,
    )

    assert result == tmp_path / "clip.mp4"
    assert downloads == 2
    assert camera.reconnects == 2
    assert sleeps == [5, 120]
    assert any("delayed reconnect attempt 1/2 after 120.0s" in message for message in messages)


def test_sd_card_download_limits_successful_reconnect_retries(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.reconnects = 0

        def reconnect(self):
            self.reconnects += 1

    camera = FakeCamera()
    sd_card = SdCard(camera)
    calls = 0

    def fake_download_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise DownloadSizeMismatch("Downloaded 1 bytes, expected 5 bytes")

    monkeypatch.setattr(sd_card, "_download_once", fake_download_once)
    monkeypatch.setattr("pyneolink.sd_card.monotonic_clock.sleep", lambda seconds: None)

    try:
        sd_card.file({"file_name": "clip.mp4", "size": 5}).download(tmp_path, reconnect_retries=1)
    except CameraConnectionError as exc:
        assert "after 1 reconnect attempt(s)" in str(exc)
    else:
        raise AssertionError("download must stop after the configured reconnect limit")

    assert camera.reconnects == 1
    assert calls == 2


def test_sd_card_download_once_propagates_when_every_strategy_times_out(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()
        sock = None

        def send(self, *_args, **_kwargs):
            return 0

    query = _FileInfoQuery(
        "playback143/range-mainStream-nosub/bcmedia",
        MSG.FILE_PLAYBACK,
        b"request",
        msg_class=MSG_CLASS.MODERN,
    )
    sd_card = SdCard(FakeCamera())
    monkeypatch.setattr("pyneolink.sd_card._download_queries", lambda *_args: [query])
    monkeypatch.setattr(
        sd_card,
        "_download_with_query",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError("offline")),
    )

    try:
        sd_card._download_once(
            {},
            {},
            "clip",
            tmp_path / "clip.mp4",
            expected_size=100,
            chunk_limit=0,
            progress=None,
            max_attempts=1,
            recv_timeout=0.1,
            ignore_playback_terminal=False,
        )
    except TimeoutError as exc:
        assert str(exc) == "offline"
    else:
        raise AssertionError("all-strategy timeout must remain reconnectable")


def test_sd_card_download_raises_camera_connection_error_when_reconnect_fails(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def reconnect(self):
            raise TimeoutError("offline")

    sd_card = SdCard(FakeCamera())

    def fake_download_once(*args, **kwargs):
        raise DownloadSizeMismatch("Downloaded 1 bytes, expected 5 bytes")

    monkeypatch.setattr(sd_card, "_download_once", fake_download_once)
    monkeypatch.setattr("pyneolink.sd_card.monotonic_clock.sleep", lambda seconds: None)

    try:
        sd_card.file({"file_name": "clip.mp4", "size": 5}).download(tmp_path, reconnect_retries=2)
    except CameraConnectionError as exc:
        assert "Camera connection is unavailable after 2 reconnect attempt(s)" in str(exc)
    else:
        raise AssertionError("download must raise CameraConnectionError when reconnect fails")


def test_sd_card_raw_download_tail_uses_requested_timeout_and_restores_dispatcher_timeout(tmp_path):
    class FakeSocket:
        def __init__(self):
            self.timeout = 0.5
            self.timeouts = []
            self.responses = [TimeoutError("idle")] * 9 + [b"tail"]

        def settimeout(self, timeout):
            self.timeout = timeout
            self.timeouts.append(timeout)

        def recv_some(self, _size):
            response = self.responses.pop(0)
            if isinstance(response, BaseException):
                raise response
            return response

    class FakeCamera:
        def __init__(self):
            self.sock = FakeSocket()

    camera = FakeCamera()
    output = tmp_path / "raw.part"
    with output.open("wb") as fh:
        written = SdCard(camera)._copy_raw_download_tail(
            fh,
            4,
            progress=False,
            written=0,
            expected_size=4,
            chunks=0,
            recv_timeout=2.0,
            idle_timeouts=10,
        )

    assert written == 4
    assert output.read_bytes() == b"tail"
    assert camera.sock.timeouts == [2.0, 0.5]
    assert camera.sock.timeout == 0.5


def test_sd_card_download_treats_400_after_partial_data_as_interrupted_download(tmp_path):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()
        sock = None
        binary_msg_nums = set()
        request_messages = _fake_request_messages

        def __init__(self):
            self.next_msg_num = 0
            self.replies = [
                Message(Header(MSG.FILE_DOWNLOAD, 0, 0, 0, 1, 400, MSG_CLASS.MODERN)),
                Message(Header(MSG.FILE_DOWNLOAD_VIDEO, 4, 0, 0, 2, 200, MSG_CLASS.FILE_DOWNLOAD), payload=b"1234"),
                Message(Header(MSG.FILE_DOWNLOAD_VIDEO, 0, 0, 0, 2, 400, MSG_CLASS.MODERN)),
            ]

        def send(self, msg_id, payload=b"", **kwargs):
            if kwargs.get("msg_num") is not None:
                return kwargs["msg_num"]
            if msg_id == MSG.UDP_KEEPALIVE:
                return 0
            self.next_msg_num += 1
            return self.next_msg_num

        def _recv(self, timeout=None):
            if not self.replies:
                raise TimeoutError("no more replies")
            return self.replies.pop(0)

        def close(self):
            pass

        def connect(self):
            pass

        def login(self):
            pass

    sd_card = SdCard(FakeCamera())

    try:
        sd_card.file(
            {
                "file_name": "clip.mp4",
                "size": 8,
            }
        ).download(
            tmp_path,
            quality="high",
            max_attempts=2,
            reconnect_retries=0,
        )
    except CameraConnectionError as exc:
        assert "DownloadSizeMismatch" in str(exc)
    else:
        raise AssertionError("partial 400 download must trigger reconnect handling")
    assert any("stopped after response 400" in attempt for attempt in sd_card.last_download_attempts)


def test_direct_download_strips_bcmedia_setup_header(tmp_path):
    setup = b"1002" + (32).to_bytes(4, "little") + b"\0" * 24
    mp4 = b"\x00\x00\x00\x18ftypiso4"

    class FakeCamera:
        sock = None
        request_messages = _fake_request_messages

        def __init__(self):
            self.binary_msg_nums = set()
            self.replies = [
                Message(
                    Header(MSG.FILE_DOWNLOAD_VIDEO, len(setup), 0, 0, 7, 200, MSG_CLASS.FILE_DOWNLOAD),
                    payload=setup,
                ),
                Message(
                    Header(MSG.FILE_DOWNLOAD_VIDEO, len(mp4), 0, 0, 7, 200, MSG_CLASS.FILE_DOWNLOAD),
                    payload=mp4,
                ),
            ]

        def send(self, msg_id, payload=b"", **kwargs):
            if msg_id == MSG.UDP_KEEPALIVE:
                return 0
            return 7

        def _recv(self, timeout=None):
            return self.replies.pop(0)

    output = tmp_path / "download.part"
    sd_card = SdCard(FakeCamera())
    transfer = sd_card._download_with_query(
        _FileInfoQuery(
            "download8/id/class6482",
            MSG.FILE_DOWNLOAD_VIDEO,
            b"request",
            msg_class=MSG_CLASS.FILE_DOWNLOAD,
        ),
        output,
        expected_size=len(mp4),
        chunk_limit=0,
        idle_timeouts=2,
        progress=None,
        recv_timeout=0.1,
    )

    assert transfer.written == len(mp4)
    assert transfer.completed
    assert output.read_bytes() == mp4


def test_playback_331_continues_to_normal_completion(tmp_path):
    class FakeCamera:
        sock = None
        request_messages = _fake_request_messages

        def __init__(self):
            self.binary_msg_nums = set()
            self.recv_scopes = []
            self.replies = [
                Message(Header(MSG.FILE_PLAYBACK, 5, 29, 0, 0, 200, MSG_CLASS.MODERN), payload=b"first"),
                Message(Header(MSG.FILE_PLAYBACK, 0, 29, 0, 0, 331, MSG_CLASS.MODERN)),
                Message(Header(MSG.FILE_PLAYBACK, 6, 29, 0, 0, 200, MSG_CLASS.MODERN), payload=b"second"),
                Message(Header(MSG.FILE_PLAYBACK, 0, 29, 0, 0, 300, MSG_CLASS.MODERN)),
            ]

        def send(self, _msg_id, payload=b"", **kwargs):
            return kwargs.get("msg_num", 1)

        def _recv(self, timeout=None, *, binary_playback_331=False):
            self.recv_scopes.append(binary_playback_331)
            if not self.replies:
                raise TimeoutError("no more replies")
            return self.replies.pop(0)

    output = tmp_path / "playback.bcmedia"
    camera = FakeCamera()
    sd_card = SdCard(camera)
    transfer = sd_card._download_with_query(
        _FileInfoQuery(
            "playback143/range-subStream/bcmedia",
            MSG.FILE_PLAYBACK,
            b"request",
            msg_class=MSG_CLASS.MODERN,
            channel_id=29,
            msg_num=0,
        ),
        output,
        expected_size=5,
        chunk_limit=0,
        idle_timeouts=2,
        progress=None,
        recv_timeout=0.1,
    )

    assert transfer.written == 11
    assert transfer.completed
    assert output.read_bytes() == b"firstsecond"
    assert camera.recv_scopes == [True, True, True, True]
    assert "playback finished response=300" in sd_card._last_download_detail


def test_playback_terminal_is_authoritative_even_when_list_size_differs(tmp_path):
    class FakeCamera:
        sock = None
        request_messages = _fake_request_messages

        def __init__(self):
            self.binary_msg_nums = set()
            self.replies = [
                Message(Header(MSG.FILE_PLAYBACK, 2, 29, 0, 0, 200, MSG_CLASS.MODERN), payload=b"ab"),
                Message(Header(MSG.FILE_PLAYBACK, 0, 29, 0, 0, 300, MSG_CLASS.MODERN)),
                Message(Header(MSG.FILE_PLAYBACK, 8, 29, 0, 0, 200, MSG_CLASS.MODERN), payload=b"cdefghij"),
                Message(Header(MSG.FILE_PLAYBACK, 0, 29, 0, 0, 300, MSG_CLASS.MODERN)),
            ]

        def send(self, _msg_id, payload=b"", **kwargs):
            return kwargs.get("msg_num", 1)

        def _recv(self, timeout=None, *, binary_playback_331=False):
            if not self.replies:
                raise TimeoutError("no more replies")
            return self.replies.pop(0)

    output = tmp_path / "playback.bcmedia"
    sd_card = SdCard(FakeCamera())

    transfer = sd_card._download_with_query(
        _FileInfoQuery(
            "playback143/range-mainStream-nosub/bcmedia",
            MSG.FILE_PLAYBACK,
            b"request",
            msg_class=MSG_CLASS.MODERN,
            channel_id=29,
            msg_num=0,
        ),
        output,
        expected_size=10,
        chunk_limit=0,
        idle_timeouts=2,
        progress=None,
        recv_timeout=0.1,
    )

    assert transfer.written == 2
    assert transfer.completed
    assert output.read_bytes() == b"ab"
    assert "playback finished response=300" in sd_card._last_download_detail


def test_response_331_remains_terminal_for_non_playback_downloads(tmp_path):
    class FakeCamera:
        sock = None
        request_messages = _fake_request_messages

        def __init__(self):
            self.binary_msg_nums = set()
            self.replies = [
                Message(Header(MSG.FILE_DOWNLOAD, 5, 0, 0, 7, 200, MSG_CLASS.FILE_DOWNLOAD), payload=b"first"),
                Message(Header(MSG.FILE_DOWNLOAD, 6, 0, 0, 7, 331, MSG_CLASS.FILE_DOWNLOAD), payload=b"second"),
            ]

        def send(self, msg_id, payload=b"", **kwargs):
            if msg_id == MSG.UDP_KEEPALIVE:
                return 0
            return 7

        def _recv(self, timeout=None):
            return self.replies.pop(0)

    output = tmp_path / "download.part"
    sd_card = SdCard(FakeCamera())
    transfer = sd_card._download_with_query(
        _FileInfoQuery("download13/id/class6482", MSG.FILE_DOWNLOAD, b"request", msg_class=MSG_CLASS.FILE_DOWNLOAD),
        output,
        expected_size=None,
        chunk_limit=0,
        idle_timeouts=2,
        progress=None,
        recv_timeout=0.1,
    )

    assert transfer.written == 5
    assert not transfer.completed
    assert output.read_bytes() == b"first"
    assert "stopped after response 331" in sd_card._last_download_detail


def test_response_300_completes_direct_download_without_size_match(tmp_path):
    class FakeCamera:
        sock = None
        request_messages = _fake_request_messages

        def __init__(self):
            self.binary_msg_nums = set()
            self.replies = [
                Message(Header(MSG.FILE_DOWNLOAD, 3, 0, 0, 7, 200, MSG_CLASS.FILE_DOWNLOAD), payload=b"abc"),
                Message(Header(MSG.FILE_DOWNLOAD, 0, 0, 0, 7, 300, MSG_CLASS.FILE_DOWNLOAD)),
            ]

        def send(self, msg_id, payload=b"", **kwargs):
            if msg_id == MSG.UDP_KEEPALIVE:
                return 0
            return 7

        def _recv(self, timeout=None, **_kwargs):
            return self.replies.pop(0)

    output = tmp_path / "download.part"
    sd_card = SdCard(FakeCamera())
    transfer = sd_card._download_with_query(
        _FileInfoQuery(
            "download13/id/class6482",
            MSG.FILE_DOWNLOAD,
            b"request",
            msg_class=MSG_CLASS.FILE_DOWNLOAD,
        ),
        output,
        expected_size=100,
        chunk_limit=0,
        idle_timeouts=2,
        progress=None,
        recv_timeout=0.1,
    )

    assert transfer.written == 3
    assert transfer.completed
    assert output.read_bytes() == b"abc"
    assert "download finished response=300" in sd_card._last_download_detail


def test_playback_probe_observes_response_300_until_transfer_is_idle(tmp_path, monkeypatch):
    class FakeClock:
        def __init__(self):
            self.value = 0.0

        def monotonic(self):
            self.value += 11.0
            return self.value

    class FakeCamera:
        sock = None
        request_messages = _fake_request_messages

        def __init__(self):
            self.binary_msg_nums = set()
            self.replies = [
                Message(Header(MSG.FILE_PLAYBACK, 4, 0, 0, 0, 200, MSG_CLASS.MODERN), payload=b"data"),
                Message(Header(MSG.FILE_PLAYBACK, 0, 0, 0, 0, 300, MSG_CLASS.MODERN)),
            ]

        def send(self, _msg_id, payload=b"", **kwargs):
            return 0

        def _recv(self, timeout=None, **_kwargs):
            if self.replies:
                return self.replies.pop(0)
            raise TimeoutError("probe idle")

    monkeypatch.setattr("pyneolink.sd_card.monotonic_clock", FakeClock())
    output = tmp_path / "playback.bcmedia"
    sd_card = SdCard(FakeCamera())

    transfer = sd_card._download_with_query(
        _FileInfoQuery(
            "playback143/range-mainStream-nosub/bcmedia",
            MSG.FILE_PLAYBACK,
            b"request",
            msg_class=MSG_CLASS.MODERN,
            msg_num=0,
        ),
        output,
        expected_size=None,
        chunk_limit=0,
        idle_timeouts=10,
        progress=None,
        recv_timeout=2.0,
        ignore_playback_terminal=True,
    )

    assert transfer.written == 4
    assert transfer.completed
    assert output.read_bytes() == b"data"
    assert "playback probe ended" in sd_card._last_download_detail
    assert "responses=300" in sd_card._last_download_detail


def test_sd_card_preview_debug_returns_probe_responses():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()
        timeout = 0.1
        request_messages = _fake_request_messages

        def __init__(self):
            self.sent = []

        def send(self, msg_id, payload=b"", **kwargs):
            self.sent.append((msg_id, payload, kwargs))
            return 17

        def _recv_matching(self, msg_id, msg_num):
            if len(self.sent) == 1:
                return Message(
                    Header(msg_id, 0, 0, 0, msg_num, 200, MSG_CLASS.MODERN),
                    payload=xml_document(
                        '<FileInfoList version="1.1"><FileInfo><handle>2</handle></FileInfo></FileInfoList>'
                    ),
                )
            return Message(Header(msg_id, 0, 0, 0, msg_num, 400, MSG_CLASS.MODERN), payload=b"")

    camera = FakeCamera()
    sd_card = SdCard(camera)

    result = sd_card.preview(
        {"file_name": "clip.mp4", "start_time": "2026-06-01T10:00:00", "end_time": "2026-06-01T10:00:30"},
        debug=True,
        max_attempts=40,
    )

    assert result[0]["label"] == "preview15/thumbnail/full"
    assert result[0]["response_code"] == 200
    assert b"<thumbnail>1</thumbnail>" in camera.sent[0][1]
    assert any(item["label"] == "preview15/thumbnail/full/handle-2/msg15/thumbnail" for item in result)
    assert any(b"<handle>2</handle>" in payload for _msg_id, payload, _kwargs in camera.sent)


def test_sd_card_preview_debug_collects_bcmedia_continuation(monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()
        timeout = 0.1
        request_messages = _fake_request_messages

        def send(self, msg_id, payload=b"", **kwargs):
            return 5

        def _recv_matching(self, msg_id, msg_num):
            return Message(
                Header(msg_id, 32, 0, 0, msg_num, 200, MSG_CLASS.FILE_DOWNLOAD),
                extension=b"<Extension><binaryData>1</binaryData></Extension>",
                payload=_bcmedia_info(fps=15),
            )

        def _recv(self, timeout=None):
            if getattr(self, "sent_frame", False):
                raise TimeoutError("done")
            self.sent_frame = True
            return Message(
                Header(MSG.FILE_DOWNLOAD_VIDEO, 0, 0, 0, 5, 200, MSG_CLASS.FILE_DOWNLOAD),
                payload=_bcmedia_iframe(),
            )

    monkeypatch.setattr(
        "pyneolink.sd_card._preview_queries",
        lambda channel, file_id, raw: [
            _FileInfoQuery(
                "preview8/thumbnail/class6482", MSG.FILE_DOWNLOAD_VIDEO, b"", msg_class=MSG_CLASS.FILE_DOWNLOAD
            )
        ],
    )

    result = SdCard(FakeCamera()).preview({"file_name": "clip.mp4"}, debug=True)

    assert result[0]["binary_probe_len"] > 32
    assert result[0]["has_video_frame"] is True
    assert [packet["kind"] for packet in result[0]["media_packets"]] == ["info", "iframe"]


def test_sd_card_preview_debug_reports_embedded_mp4(monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()
        timeout = 0.1
        request_messages = _fake_request_messages

        def send(self, msg_id, payload=b"", **kwargs):
            return 5

        def _recv_matching(self, msg_id, msg_num):
            return Message(
                Header(msg_id, 32, 0, 0, msg_num, 200, MSG_CLASS.FILE_DOWNLOAD),
                extension=b"<Extension><binaryData>1</binaryData></Extension>",
                payload=_bcmedia_info(fps=15),
            )

        def _recv(self, timeout=None):
            if getattr(self, "sent_mp4", False):
                raise TimeoutError("done")
            self.sent_mp4 = True
            mp4 = b"\x00\x00\x00\x18ftypisof\x00\x00\x00\x01isofhvc1\x00\x00\x00\x08moov\x00\x00\x00\x0cmdatdata"
            return Message(
                Header(MSG.FILE_DOWNLOAD_VIDEO, 0, 0, 0, 5, 200, MSG_CLASS.FILE_DOWNLOAD),
                payload=mp4,
            )

    monkeypatch.setattr(
        "pyneolink.sd_card._preview_queries",
        lambda channel, file_id, raw: [
            _FileInfoQuery(
                "preview8/thumbnail/class6482", MSG.FILE_DOWNLOAD_VIDEO, b"", msg_class=MSG_CLASS.FILE_DOWNLOAD
            )
        ],
    )

    result = SdCard(FakeCamera()).preview({"file_name": "clip.mp4"}, debug=True)

    assert result[0]["embedded_mp4"]["offset"] == 32
    assert result[0]["embedded_mp4"]["has_moov"] is True
    assert result[0]["embedded_mp4"]["has_mdat"] is True
    assert result[0]["has_video_frame"] is True


def test_sd_card_preview_dump_writes_embedded_mp4(tmp_path):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()
        timeout = 0.1
        request_messages = _fake_request_messages

        def send(self, msg_id, payload=b"", **kwargs):
            self.sent = (msg_id, payload, kwargs)
            return 5

        def _recv_matching(self, msg_id, msg_num):
            mp4 = b"\x00\x00\x00\x18ftypisof\x00\x00\x00\x01isofhvc1\x00\x00\x00\x08moov\x00\x00\x00\x0cmdatdata"
            return Message(
                Header(msg_id, len(mp4) + 32, 0, 0, msg_num, 200, MSG_CLASS.FILE_DOWNLOAD),
                extension=b"<Extension><binaryData>1</binaryData></Extension>",
                payload=_bcmedia_info(fps=15) + mp4,
            )

        def _recv(self, timeout=None):
            raise TimeoutError("done")

    path = SdCard(FakeCamera()).preview_dump({"file_name": "clip.mp4"}, tmp_path)

    assert path == tmp_path / "clip.preview.mp4"
    data = path.read_bytes()
    assert data.startswith(b"\x00\x00\x00\x18ftyp")
    assert b"mdatdata" in data


def test_sd_card_file_wrapper_exposes_info_download_and_preview(tmp_path):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

    sd_card = SdCard(FakeCamera())
    sd_file = sd_card.file({"file_name": "clip.mp4", "size": 12})

    assert sd_file.info()["file_name"] == "clip.mp4"
    preview = sd_file.preview(cache=tmp_path)

    assert isinstance(preview, SDFilePreview)
    assert preview.path == tmp_path / "clip.preview.mp4"


def test_sd_card_preview_default_cache_uses_local_tmp_directory():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

    preview = SdCard(FakeCamera()).file({"file_name": "clip.mp4"}).preview()

    assert preview.path == Path(".tmp") / "pyneolink-preview-cache" / "clip.preview.mp4"


def test_sd_card_preview_server_streams_from_start_and_cleans_after_disconnect(tmp_path):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

    preview = SdCard(FakeCamera()).file({"file_name": "clip.mp4"}).preview(cache=tmp_path)
    preview.path.parent.mkdir(parents=True, exist_ok=True)
    preview.path.write_bytes(b"preview-data")
    preview.ready.set()
    preview.done.set()

    with preview.serve(port=0) as server:
        with urllib.request.urlopen(server.url, timeout=5) as response:
            assert response.read() == b"preview-data"

    assert not preview.path.exists()


def test_sd_card_list_parses_file_info_reply():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def command(self, msg_id, payload=b"", extension=b""):
            self.msg_id = msg_id
            self.payload = payload
            self.extension = extension
            xml = b"""<?xml version="1.0" encoding="UTF-8" ?>
<body>
<FileInfoList version="1.1">
<FileInfo>
<fileName>01_20260601120000.mp4</fileName>
<fileSize>123</fileSize>
<beginTime><year>2026</year><month>6</month><day>1</day><hour>12</hour><minute>0</minute><second>0</second></beginTime>
<endTime><year>2026</year><month>6</month><day>1</day><hour>12</hour><minute>5</minute><second>0</second></endTime>
</FileInfo>
</FileInfoList>
</body>"""
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

    camera = FakeCamera()
    files = SdCard(camera).list(start="2026-06-01", end="2026-06-01")
    assert files[0]["file_name"] == "01_20260601120000.mp4"
    assert files[0]["size"] == 123
    assert b"<FileInfoList" in camera.payload


def test_sd_card_files_filters_by_name_and_returns_file_objects():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def command(self, msg_id, payload=b"", extension=b""):
            xml = b"""<?xml version="1.0" encoding="UTF-8" ?>
<body>
<FileInfoList version="1.1">
<FileInfo><fileName>clip.mp4</fileName></FileInfo>
<FileInfo><fileName>snapshot.jpg</fileName></FileInfo>
</FileInfoList>
</body>"""
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

    files = SdCard(FakeCamera()).files(start="2026-06-01", end="2026-06-01", name=".mp4")

    assert len(files) == 1
    assert isinstance(files, list)
    assert isinstance(files, SDFileCollection)
    assert isinstance(files[:], SDFileCollection)
    assert files.count() == 1
    assert files.names() == ["clip.mp4"]
    assert files.info()[0]["file_name"] == "clip.mp4"
    assert files[0].info()["file_name"] == "clip.mp4"
    assert hasattr(files[0], "info")
    assert hasattr(files[0], "download")
    assert hasattr(files[0], "preview")


def test_sd_file_collection_size_sort_and_limit_use_loaded_metadata():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

    sd_card = SdCard(FakeCamera())
    files = SDFileCollection(
        sd_card,
        [
            sd_card.file({"file_name": "small.mp4", "size": 4, "start_time": "2026-01-01T00:00:00"}),
            sd_card.file({"file_name": "large.mp4", "size": 9, "start_time": "2026-01-03T00:00:00"}),
            sd_card.file({"file_name": "medium.mp4", "size": 6, "start_time": "2026-01-02T00:00:00"}),
        ],
    )

    assert files.size == 19
    assert files.size_complete
    files.sort(key="size", reverse=True)
    assert files.names() == ["large.mp4", "medium.mp4", "small.mp4"]
    limited = files.limit_size(13)
    assert limited.names() == ["large.mp4", "small.mp4"]
    assert limited.size == 13
    assert files.names() == ["large.mp4", "medium.mp4", "small.mp4"]


def test_sd_file_collection_download_returns_reusable_failed_collection(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0, "name": "Front"})()

    sd_card = SdCard(FakeCamera())
    files = SDFileCollection(
        sd_card,
        [
            sd_card.file({"file_name": "skip.mp4"}),
            sd_card.file({"file_name": "ok.mp4"}),
            sd_card.file({"file_name": "failed.mp4"}),
        ],
    )
    (tmp_path / "skip.mp4").write_bytes(b"existing")
    progress_events = []
    finished = []

    def fake_download(self, output, **_kwargs):
        name = self.info()["file_name"]
        if name == "failed.mp4":
            raise CameraConnectionError("offline")
        path = Path(output) / name
        path.write_bytes(path.read_bytes() if path.exists() else b"new")
        return path

    monkeypatch.setattr("pyneolink.sd_card.SDFile.download", fake_download)

    result = files.download(
        tmp_path,
        rewrite_exists=False,
        on_progress=progress_events.append,
        on_finish=finished.append,
    )

    assert result.total == 3
    assert result.completed == 1
    assert result.skipped == 1
    assert result.failed == 1
    assert not result.ok
    assert result.completed_list().names() == ["ok.mp4"]
    assert result.skipped_list().names() == ["skip.mp4"]
    assert isinstance(result.failed_list(), SDFileCollection)
    assert result.failed_list().names() == ["failed.mp4"]
    assert result.failure_for(files[-1]).error_type == "CameraConnectionError"
    assert result.total_time().total_seconds() >= 0
    assert result.to_dict()["items"][-1]["error_message"] == "offline"
    assert finished == [result]
    assert progress_events
    assert all(isinstance(event, DownloadProgress) for event in progress_events)


def test_sd_file_collection_download_can_notify_without_changing_result(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0, "name": "Front"})()

    sd_card = SdCard(FakeCamera())
    files = SDFileCollection(sd_card, [sd_card.file({"file_name": "ok.mp4"})])
    notifications = []

    def fake_download(self, output, **_kwargs):
        path = Path(output) / self.info()["file_name"]
        path.write_bytes(b"done")
        return path

    monkeypatch.setattr("pyneolink.sd_card.SDFile.download", fake_download)
    monkeypatch.setattr(
        "pyneolink.sd_card.send_notification",
        lambda title, message: notifications.append((title, message)) or True,
    )

    result = files.download(tmp_path, notify_on_finish=True)

    assert result.ok
    assert result.notification_sent
    assert notifications[0][0] == "PyNeolink download finished"
    assert "Front: completed 1" in notifications[0][1]


def test_sd_file_collection_stop_on_error_keeps_remaining_files_retryable(tmp_path, monkeypatch):
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0, "name": "Front"})()

    sd_card = SdCard(FakeCamera())
    files = SDFileCollection(
        sd_card,
        [
            sd_card.file({"file_name": "failed.mp4"}),
            sd_card.file({"file_name": "not-attempted.mp4"}),
        ],
    )
    calls = []

    def fake_download(self, output, **_kwargs):
        calls.append(self.info()["file_name"])
        raise CameraConnectionError("offline")

    monkeypatch.setattr("pyneolink.sd_card.SDFile.download", fake_download)

    result = files.download(tmp_path, continue_on_error=False)

    assert calls == ["failed.mp4"]
    assert result.total == 2
    assert result.failed == 2
    assert result.failed_list().names() == ["failed.mp4", "not-attempted.mp4"]
    assert result.failures[-1].error_type == "DownloadAborted"


def test_sd_card_list_sorts_recordings_by_time():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def command(self, msg_id, payload=b"", extension=b""):
            xml = b"""<?xml version="1.0" encoding="UTF-8" ?>
<body>
<FileInfoList version="1.1">
<FileInfo>
<fileName>new.mp4</fileName>
<beginTime><year>2026</year><month>6</month><day>2</day><hour>20</hour><minute>0</minute><second>0</second></beginTime>
<endTime><year>2026</year><month>6</month><day>2</day><hour>20</hour><minute>1</minute><second>0</second></endTime>
</FileInfo>
<FileInfo>
<fileName>old.mp4</fileName>
<beginTime><year>2026</year><month>6</month><day>2</day><hour>10</hour><minute>0</minute><second>0</second></beginTime>
<endTime><year>2026</year><month>6</month><day>2</day><hour>10</hour><minute>1</minute><second>0</second></endTime>
</FileInfo>
</FileInfoList>
</body>"""
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

    sd_card = SdCard(FakeCamera())
    asc = sd_card.list(start="2026-06-02", end="2026-06-02")
    desc = sd_card.list(start="2026-06-02", end="2026-06-02", sort="desc")
    assert [item["file_name"] for item in asc] == ["old.mp4", "new.mp4"]
    assert [item["file_name"] for item in desc] == ["new.mp4", "old.mp4"]


def test_sd_card_list_reads_all_handle_pages():
    class FakeCamera:
        config = type("Config", (), {"channel_id": 0})()

        def __init__(self):
            self.detail_calls = 0

        def command(self, msg_id, payload=b"", extension=b""):
            if b"<DayRecords" in payload:
                xml = b"""<?xml version="1.0" encoding="UTF-8" ?>
<body><DayRecords version="1.1" /></body>"""
            elif b"<handle>" not in payload:
                xml = b"""<?xml version="1.0" encoding="UTF-8" ?>
<body>
<FileInfoList version="1.1">
<FileInfo><channelId>0</channelId><handle>1</handle></FileInfo>
</FileInfoList>
</body>"""
            else:
                self.detail_calls += 1
                if self.detail_calls == 1:
                    xml = b"""<?xml version="1.0" encoding="UTF-8" ?>
<body>
<FileInfoList version="1.1">
<FileInfo>
<fileName>page1-a.mp4</fileName>
<beginTime><year>2026</year><month>6</month><day>2</day><hour>10</hour><minute>0</minute><second>0</second></beginTime>
<endTime><year>2026</year><month>6</month><day>2</day><hour>10</hour><minute>1</minute><second>0</second></endTime>
</FileInfo>
<FileInfo>
<fileName>page1-b.mp4</fileName>
<beginTime><year>2026</year><month>6</month><day>2</day><hour>10</hour><minute>2</minute><second>0</second></beginTime>
<endTime><year>2026</year><month>6</month><day>2</day><hour>10</hour><minute>3</minute><second>0</second></endTime>
</FileInfo>
</FileInfoList>
</body>"""
                elif self.detail_calls == 2:
                    xml = b"""<?xml version="1.0" encoding="UTF-8" ?>
<body>
<FileInfoList version="1.1">
<FileInfo>
<fileName>page2-a.mp4</fileName>
<beginTime><year>2026</year><month>6</month><day>2</day><hour>11</hour><minute>0</minute><second>0</second></beginTime>
<endTime><year>2026</year><month>6</month><day>2</day><hour>11</hour><minute>1</minute><second>0</second></endTime>
</FileInfo>
</FileInfoList>
</body>"""
                else:
                    xml = b"""<?xml version="1.0" encoding="UTF-8" ?>
<body><FileInfoList version="1.1" /></body>"""
            return Message(Header(msg_id, len(xml), 0, 0, 1, 200, MSG_CLASS.MODERN), payload=xml)

    sd_card = SdCard(FakeCamera())
    files = sd_card.list(start="2026-06-02", end="2026-06-02")
    assert [item["file_name"] for item in files] == ["page1-a.mp4", "page1-b.mp4", "page2-a.mp4"]
    assert [item["label"] for item in sd_card.last_successes] == [
        "day-records/range",
        "handle/mainStream",
        "files/handle-1",
        "files/handle-1/page-2",
        "files/handle-1/page-3",
    ]


def test_battery_runtime_test_helpers(tmp_path):
    from examples.battery_runtime_test import (
        ModeStatus,
        format_hms,
        result_filename,
        result_status_label,
        sample_row,
        sanitize_filename,
        _recover_stream,
        _restart_stream_after_implicit_reconnect,
        write_csv_rows,
        write_html_report,
    )

    assert sanitize_filename("Camera / UID: 123") == "Camera-UID-123"
    assert format_hms(3661.9) == "01:01:01"
    assert result_status_label("completed") == "Successful"

    camera_config = CameraConfig(name="Front Yard", uid="ABCDEF0123456789")
    when = datetime(2026, 8, 28, 12, 30, 0)
    assert result_filename(camera_config, "motion", when, ".csv") == (
        "ABCDEF0123456789-motion-battery-test-20260828-123000.csv"
    )

    rows = [
        {
            "timestamp": "2026-08-28T12:30:00+03:00",
            "elapsed_seconds": 0.0,
            "elapsed_hms": "00:00:00",
            "level_percent": 80,
            "is_charging": 1,
            "charge_status": "Charging",
            "adapter_status": "Solar",
            "charge_type": "solar_panel",
            "mode": "motion",
            "mode_status": "motion-watch",
            "payloads_seen": 0,
            "mode_last_event": "2026-08-28T12:29:59 none stop",
            "mode_last_error": "",
            "note": "",
        },
        {
            "timestamp": "2026-08-28T12:35:00+03:00",
            "elapsed_seconds": 300.0,
            "elapsed_hms": "00:05:00",
            "level_percent": 79,
            "is_charging": 0,
            "charge_status": "",
            "adapter_status": "Battery",
            "charge_type": "none",
            "mode": "motion",
            "mode_status": "motion-watch",
            "payloads_seen": 0,
            "mode_last_event": "2026-08-28T12:29:59 none stop",
            "mode_last_error": "",
            "note": "",
        },
    ]
    csv_path = tmp_path / "battery.csv"
    html_path = tmp_path / "battery.html"

    write_csv_rows(csv_path, rows)
    write_html_report(
        html_path,
        camera_config=camera_config,
        mode="motion",
        result="completed",
        rows=rows,
        start_percent=80,
        stop_percent=20,
        sample_interval=300.0,
        battery_keepalive_interval=20.0,
        note="",
    )

    assert "level_percent" in csv_path.read_text(encoding="utf-8")
    report = html_path.read_text(encoding="utf-8")
    assert "PyNeolink Battery Runtime Test" in report
    assert "Successful" in report
    assert "charging" in report
    assert "none stop" in report

    motion_status = ModeStatus()
    motion_counts = motion_status.record_motion_status(
        {
            "type": "human",
            "active": True,
            "known": True,
            "status": "MD",
            "ai_type": "people",
            "received_at": "2026-08-28T12:29:59+03:00",
        }
    )
    motion_row = sample_row(
        {"level_percent": 78, "is_charging": False},
        mode="motion",
        mode_status=motion_status.snapshot(),
        started_at=time.monotonic(),
    )
    assert motion_counts == {"human": 1}
    assert motion_row["payloads_seen"] == 1
    assert motion_row["mode_last_event"].endswith("type=human active=True status=MD ai=people known")
    assert motion_row["motion_human"] == 1
    assert motion_row["motion_unknown_status"] == 0

    class FakeCamera:
        def __init__(self):
            self.sock = object()
            self.started = []

        def start_stream(self, stream):
            self.started.append(stream)
            return len(self.started)

    camera = FakeCamera()
    status = ModeStatus()
    previous = id(camera.sock)
    assert (
        _restart_stream_after_implicit_reconnect(
            camera,
            previous_connection_id=previous,
            stream="high",
            status=status,
            fallback_msg_num=7,
        )
        == 7
    )
    camera.sock = object()
    assert (
        _restart_stream_after_implicit_reconnect(
            camera,
            previous_connection_id=previous,
            stream="high",
            status=status,
            fallback_msg_num=7,
        )
        == 1
    )
    assert camera.started == ["high"]

    class RecoverCamera:
        def __init__(self):
            self.reconnected = 0

        def reconnect(self):
            self.reconnected += 1

        def start_stream(self, stream):
            self.stream = stream
            return 9

    recover_camera = RecoverCamera()
    assert (
        _recover_stream(
            recover_camera,
            stream="high",
            status=ModeStatus(),
            reconnect_window=1.0,
            exc=TimeoutError("dispatcher stopped"),
        )
        == 9
    )
    assert recover_camera.reconnected == 1
    assert recover_camera.stream == "high"


def test_stream_session_probe_helpers(tmp_path):
    from examples.stream_session_probe import (
        ProbeStats,
        format_hms,
        read_csv_rows,
        result_filename,
        sample_row,
        sanitize_filename,
        stream_stalled,
        write_html_report,
    )

    assert sanitize_filename("Camera / UID: 123") == "Camera-UID-123"
    assert format_hms(3661.9) == "01:01:01"

    camera_config = CameraConfig(name="Back Yard", uid="ABCDEF0123456789")
    when = datetime(2026, 8, 28, 12, 30, 0)
    assert result_filename(camera_config, "high", when, ".csv") == (
        "ABCDEF0123456789-stream-session-probe-high-20260828-123000.csv"
    )

    stats = ProbeStats()
    stats.mark_payload(b"first")
    stats.mark_payload(b"second")
    stats.keepalives_sent = 3
    started_at = time.monotonic()
    row = sample_row(
        started_at=started_at,
        stream="high",
        state="streaming",
        stats=stats,
        payloads_delta=2,
        payload_bytes_delta=11,
        socket_stats=None,
        note="",
    )
    assert row["stream"] == "high"
    assert row["state"] == "streaming"
    assert row["payloads_seen"] == 2
    assert float(row["max_payload_gap_seconds"]) >= 0.0
    assert row["payload_gaps_over_1s"] == 0
    assert not stream_stalled(started_at, stats, 60.0)

    csv_path = tmp_path / "probe.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)

    html_path = tmp_path / "probe.html"
    write_html_report(
        html_path,
        camera_config=camera_config,
        stream="high",
        result="completed",
        rows=read_csv_rows(csv_path),
        duration=60.0,
        sample_interval=10.0,
        keepalive_interval=0.75,
        stall_window=60.0,
        max_reconnects=0,
        note="done",
    )

    report = html_path.read_text(encoding="utf-8")
    assert "PyNeolink Stream Session Probe" in report
    assert "Back Yard" in report
    assert "done" in report


def test_dual_camera_session_probe_helpers(tmp_path):
    from examples.dual_camera_session_probe import (
        ProbeEvent,
        ProbeStats,
        analyze_events,
        event_row,
        first_event_per_camera,
        format_hms,
        read_csv_rows,
        result_filename,
        sanitize_filename,
        stream_stalled,
        write_html_report,
    )

    assert sanitize_filename("Camera / UID: 123") == "Camera-UID-123"
    assert format_hms(3661.9) == "01:01:01"

    camera_a = CameraConfig(name="Front Yard", uid="FRONT123")
    camera_b = CameraConfig(name="Back Yard", uid="BACK456")
    when = datetime(2026, 8, 29, 12, 30, 0)
    assert result_filename([camera_a, camera_b], "high", when, ".csv") == (
        "FRONT123-BACK456-dual-session-probe-high-20260829-123000.csv"
    )

    stats = ProbeStats()
    stats.payloads_seen = 5
    stats.payload_bytes = 2048
    row = event_row(
        camera_config=camera_a,
        event="sample",
        stream="high",
        wall_started_at=time.monotonic(),
        session_started_at=time.monotonic(),
        stats=stats,
        payloads_delta=5,
        payload_bytes_delta=2048,
        note="",
    )
    assert row["camera"] == "Front Yard"
    assert row["event"] == "sample"
    assert row["payloads_seen"] == 5
    assert not stream_stalled(time.monotonic(), stats, 60.0)

    first_failures = first_event_per_camera(
        [
            ProbeEvent("Front Yard", "failure", 100.0, 100.0, "first"),
            ProbeEvent("Front Yard", "failure", 200.0, 200.0, "second"),
            ProbeEvent("Back Yard", "failure", 106.0, 10.0, "third"),
        ]
    )
    assert [event.last_error for event in first_failures] == ["first", "third"]
    assert "same wall-clock" in analyze_events(
        first_failures,
        same_wall_window=10.0,
        same_session_window=1.0,
    )
    assert "same session-age" in analyze_events(
        [
            ProbeEvent("Front Yard", "failure", 100.0, 300.0, "first"),
            ProbeEvent("Back Yard", "failure", 700.0, 305.0, "second"),
        ],
        same_wall_window=10.0,
        same_session_window=10.0,
    )

    csv_path = tmp_path / "dual.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)

    html_path = tmp_path / "dual.html"
    write_html_report(
        html_path,
        camera_configs=[camera_a, camera_b],
        stream="high",
        result="incomplete",
        conclusion="same wall-clock failure window",
        rows=read_csv_rows(csv_path),
        duration=3600.0,
        stagger_seconds=600.0,
        sample_interval=30.0,
        keepalive_interval=0.75,
        stall_window=60.0,
    )
    report = html_path.read_text(encoding="utf-8")
    assert "PyNeolink Dual Camera Session Probe" in report
    assert "same wall-clock failure window" in report
