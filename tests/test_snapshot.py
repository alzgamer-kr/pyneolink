"""Snapshot request selection, checked on the wire of a local socket pair."""

import re
import socket
import threading

import pytest

from pyneolink import Camera, CameraConfig
from pyneolink.cli import CLI
from pyneolink.core.bc import encode_modern, recv_message, xml_document
from pyneolink.core.const import MSG, MSG_CLASS, payloads
from pyneolink.core.crypto import Cipher

PLAIN = Cipher("none")
JPEG = b"\xff\xd8\xff\xd9"
EXTENSION = (
    '<?xml version="1.0" encoding="UTF-8" ?><Extension version="1.1"><channelId>{channel}</channelId></Extension>'
)
REQUEST = (
    '<?xml version="1.0" encoding="UTF-8" ?>\n<body>\n<Snap version="1.1"><channelId>{channel}</channelId>'
    "<logicChannel>{channel}</logicChannel><time>0</time><fullFrame>0</fullFrame>"
    "<streamType>{stream}</streamType></Snap>\n</body>"
)


@pytest.fixture
def session():
    """Create logged-in cameras whose peer records requests and optionally answers them."""
    peers, cameras = [], []

    def attach(camera, requests, *, answer=True):
        camera.sock, peer = socket.socketpair()
        camera.login_xml = "<logged-in />"
        camera.cipher = PLAIN
        peers.append(peer)

        def serve():
            while True:
                try:
                    request = recv_message(peer, PLAIN, timeout=10)
                except (EOFError, OSError):
                    return
                requests.append(request)
                if answer:
                    peer.sendall(reply(request))

        threading.Thread(target=serve, daemon=True).start()

    def create(channel_id=0, **kwargs):
        camera = Camera(CameraConfig(name="TEST", channel_id=channel_id), state_path=None, timeout=5)
        cameras.append(camera)
        requests = []
        attach(camera, requests, **kwargs)
        return camera, requests, attach

    yield create
    for camera in cameras:
        camera.close()
    for peer in peers:
        peer.close()


def reply(request):
    """Metadata carries the request number; image packets arrive with another one."""
    channel = request.header.channel_id
    info = xml_document(f'<Snap version="1.1"><fileName>a.jpg</fileName><pictureSize>{len(JPEG)}</pictureSize></Snap>')
    binary = payloads.extension_binary.format(channel_id=channel)
    options = {"channel_id": channel, "msg_class": MSG_CLASS.MODERN_ZERO, "cipher": PLAIN}
    return (
        encode_modern(MSG.SNAP, request.header.msg_num, info, response_code=200, **options)
        + encode_modern(MSG.SNAP, 4711, JPEG[:2], extension=binary, response_code=200, **options)
        + encode_modern(MSG.SNAP, 4711, JPEG[2:], extension=binary, response_code=201, **options)
    )


def assert_request(request, *, channel, stream):
    header = request.header
    assert (header.msg_id, header.channel_id, header.stream_type) == (MSG.SNAP, channel, 0)
    assert request.extension.decode() == EXTENSION.format(channel=channel)
    assert request.payload.decode() == REQUEST.format(channel=channel, stream=stream)


@pytest.mark.parametrize("channel", [0, 2])
def test_default_snapshot_request_is_unchanged(session, channel):
    camera, requests, _attach = session(channel_id=channel)
    assert camera.snapshot() == JPEG
    assert len(requests) == 1
    assert_request(requests[0], channel=channel, stream="main")


@pytest.mark.parametrize(
    "configured,arguments,channel,stream",
    [
        (0, {"quality": "high"}, 0, "main"),
        (0, {"quality": "low"}, 0, "sub"),
        (0, {"channel_id": 1}, 1, "main"),
        (0, {"quality": "low", "channel_id": 1}, 1, "sub"),
        (2, {"quality": "low"}, 2, "sub"),
        (2, {"channel_id": 0}, 0, "main"),
    ],
)
def test_snapshot_selects_size_and_lens(session, configured, arguments, channel, stream):
    camera, requests, _attach = session(channel_id=configured)
    assert camera.snapshot(**arguments) == JPEG
    assert_request(requests[0], channel=channel, stream=stream)
    # The selection belongs to one call and does not change the configured camera.
    assert camera.config.channel_id == configured
    assert camera.snapshot() == JPEG
    assert_request(requests[1], channel=configured, stream="main")


def test_snapshot_retry_repeats_the_same_selection(session, monkeypatch):
    camera, requests, attach = session(answer=False)
    camera.timeout = 0.2

    def reconnect():
        camera.stop_dispatcher()
        camera.sock.close()
        camera.timeout = 5
        attach(camera, requests)

    monkeypatch.setattr(camera, "reconnect", reconnect)
    assert camera.snapshot(quality="low", channel_id=1) == JPEG
    assert len(requests) == 2
    for request in requests:
        assert_request(request, channel=1, stream="sub")


@pytest.mark.parametrize(
    "arguments,message",
    [
        *(({"quality": value}, 'quality must be "high" or "low"') for value in ("", "medium", "main", "HIGH", None)),
        *(({"channel_id": value}, "channel_id must be an integer from 0") for value in (-1, 256, True, "1", 1.0)),
    ],
)
def test_snapshot_rejects_invalid_selection_before_connecting(monkeypatch, arguments, message):
    camera = Camera(CameraConfig(name="TEST"), state_path=None)
    monkeypatch.setattr(camera, "connect", lambda: pytest.fail("Connected for an invalid request"))
    with pytest.raises(ValueError, match=message):
        camera.snapshot(**arguments)


@pytest.mark.parametrize(
    "options,expected",
    [
        ([], {"quality": "high", "channel_id": None}),
        (["--quality", "low", "--channel-id", "1"], {"quality": "low", "channel_id": 1}),
    ],
)
def test_cli_snapshot_passes_size_and_lens(capsys, options, expected):
    calls = []

    class FakeCamera:
        def snapshot(self, **kwargs):
            calls.append(kwargs)
            return kwargs["out"]

    args = CLI().parse_args(["snapshot", "--camera", "TEST", "--out", "tele.jpg", *options])
    assert CLI().camera_snapshot(args, FakeCamera(), None) == 0
    assert calls == [{"out": "tele.jpg", **expected}]
    assert "tele.jpg" in capsys.readouterr().out


@pytest.mark.parametrize(
    "option,value,message",
    [
        ("--quality", "medium", "invalid choice"),
        ("--channel-id", "256", "channel_id must be an integer from 0 through 255"),
        ("--channel-id", "-1", "expected one argument|channel_id must be an integer"),
        ("--channel-id", "tele", "channel_id must be an integer from 0 through 255"),
    ],
)
def test_cli_snapshot_rejects_invalid_selection_while_parsing(capsys, option, value, message):
    with pytest.raises(SystemExit):
        CLI().parse_args(["snapshot", "--out", "a.jpg", option, value])
    assert re.search(message, capsys.readouterr().err)
