"""Legacy push registration of cameras without push v2; no camera or cloud traffic."""

import json
import socket
import struct
import threading
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace

import pytest

from pyneolink import Camera, PushClient, PushError, PushEvent, PushResult, push
from pyneolink.cli import CLI
from pyneolink.config import CameraConfig
from pyneolink.core.bc import Header, InterruptedMessageError, Message, encode_modern, recv_message
from pyneolink.core.crypto import Cipher
from pyneolink.core.udp_transport import RegistrationUnavailableError
from pyneolink.internal import push_lifecycle as lifecycle
from pyneolink.internal import push_registration as registration
from pyneolink.internal import push_subscription as subscription
from pyneolink.internal.push_protocol import legacy_payload, normalize_event, parse_register_handle

TOKEN = "FAKE-TOKEN"
CLIENT_ID = "A" * 32
PRIVATE = (TOKEN, CLIENT_ID, "CONFIGUID", "REPLYUID0000FAKE", "KEY0")
create_listener = registration.create_listener  # The cameras fixture forbids it by default.


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    connect = socket.socket.connect

    def local_only(sock, address):
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return connect(sock, address)
        pytest.fail("No camera or internet traffic in legacy push tests")

    monkeypatch.setattr(socket.socket, "connect", local_only)
    monkeypatch.setattr(socket.socket, "sendto", lambda *a: pytest.fail("No UDP"))


def answer(handle):
    """Documented PushRspInfo with invented identifiers."""
    return (
        '<?xml version="1.0" encoding="UTF-8" ?>\n<body>\n<PushRspInfo version="1.1">\n'
        f"<registerHandle>{handle}</registerHandle>\n<uid>REPLYUID0000FAKE</uid>\n<uidKey>KEY0</uidKey>\n"
        "</PushRspInfo>\n</body>\n"
    ).encode()


def reply(msg_id, status=200, payload=b""):
    """Build a reply whose int32 status fills the code and class fields."""
    code, msg_class = struct.unpack("<HH", struct.pack("<i", status))
    return Message(Header(msg_id, len(payload), 0, 0, 1, code, msg_class), b"", payload, len(payload))


def receiver(token=TOKEN, client_id=CLIENT_ID):
    return {
        "purpose": push.fcm.PURPOSE,
        "client_id": client_id,
        "fcm_token": token,
        "fcm_credentials": {"fcm": {"registration": {"token": token}}},
    }


class Cameras:
    """Scripted camera sessions, one command each; every request is recorded."""

    def __init__(self, store):
        self.store = store
        self.replies = {522: reply(522, 405), 124: reply(124, 200, answer(0))}
        self.connect_error = None
        self.requests = []
        self.sessions = []

    @property
    def calls(self):
        return [msg_id for msg_id, _ in self.requests]

    def __call__(self, config, *, debug, state_path):
        assert (config.name, debug, state_path) == ("TEST", False, None)
        self.sessions.append(Session(self))
        return self.sessions[-1]


class Session:
    def __init__(self, cameras):
        self.cameras = cameras
        self.used = self.closed = False

    def __enter__(self):
        if self.cameras.connect_error is not None:
            raise self.cameras.connect_error
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.closed = True

    def command(self, msg_id, payload, **kwargs):
        assert not self.used and not self.closed
        assert kwargs == {"retry_on_timeout": False, "reconnect_retries": 0}
        self.used = True
        if msg_id == 124:
            assert self.cameras.store.get("push.subscription")["registration_status"] == "pending-or-unknown"
        self.cameras.requests.append((msg_id, payload))
        outcome = self.cameras.replies[msg_id]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def client(tmp_path):
    item = PushClient(CameraConfig(name="TEST", uid="CONFIGUID"), storage_dir=tmp_path)
    keys = ("project_id", "app_id", "api_key", "messaging_sender_id", "bundle_id")
    item.store.put("push.firebase", {key: "TEST" for key in keys})
    item.store.put("push.receiver", receiver())
    return item


@pytest.fixture
def cameras(client, monkeypatch):
    item = Cameras(client.store)
    for name in ("request_client_id", "create_legacy_registration"):
        monkeypatch.setattr(registration, name, partial(getattr(registration, name), camera_factory=item))
    for module, name in (
        (registration, "create_listener"),
        (registration, "request_client_state"),
        (subscription, "request_client_state"),
    ):
        monkeypatch.setattr(module, name, lambda *a, **kw: pytest.fail("No v2 request for a legacy registration"))
    return item


def saved(client):
    return client.store.get("push.subscription")


def assert_nothing_private(*values):
    for value in values:
        assert not [secret for secret in PRIVATE if secret in value]


def test_camera_without_v2_gets_one_legacy_registration(client, cameras, capsys, caplog):
    caplog.set_level("DEBUG")
    result = client.subscribe()
    assert (result.status, result.ok) == ("subscription-accepted", True)
    assert cameras.calls == [522, 124]
    assert cameras.requests[1][1] == legacy_payload(TOKEN, CLIENT_ID)
    assert all(session.closed for session in cameras.sessions)
    info = result.info()
    assert (info["protocol"], info["renewal"], info["delivery_proven"]) == ("legacy", False, False)
    assert (info["msg_id"], info["response_status"]) == (124, 200)
    state = saved(client)
    assert (state["protocol"], state["registration_status"]) == ("legacy", "accepted")
    assert state["subscription_started_at"] <= state["registration_accepted_at"]
    assert client.store.get("push.receiver") == receiver()
    output = capsys.readouterr()
    assert_nothing_private(json.dumps(info), repr(result), output.out, output.err, caplog.text)
    assert not [secret for secret in (TOKEN, CLIENT_ID, "REPLYUID0000FAKE", "KEY0") if secret in json.dumps(state)]


@pytest.mark.parametrize("rejected_before", [False, True])
@pytest.mark.parametrize("outcome", [reply(522, 400), reply(522, 200, b"broken")])
def test_other_answers_to_522_do_not_start_the_fallback(client, cameras, outcome, rejected_before):
    if rejected_before:
        cameras.replies[124] = reply(124, 400)
        client.subscribe()
        cameras.requests.clear()
    before = saved(client)
    assert (before is None) is not rejected_before
    cameras.replies[522] = outcome
    result = client.subscribe()
    assert (result.status, result.ok) == ("subscription-unconfirmed", False)
    assert result.info()["stage"] == "client-id"
    assert cameras.calls == [522]
    assert saved(client) == before


@pytest.mark.parametrize(
    "result, expected",
    [
        ({"msg_id": 522, "response_code": 405}, True),
        ({"msg_id": 522, "response_code": 400}, False),
        ({"msg_id": 522, "response_code": 200}, False),
        ({"msg_id": 522, "response_code": 55534}, False),
        ({"msg_id": 124, "response_code": 405}, False),
        ({"client_id_saved": False}, False),
    ],
)
def test_only_a_405_reply_to_522_means_no_push_v2(result, expected):
    assert registration.push_v2_unsupported(result) is expected


UNREADABLE = {"parse_error": "unexpected-push-registration-payload"}


@pytest.mark.parametrize(
    "outcome, status, detail",
    [
        (reply(124, 200, answer(0)), "accepted", {"response_status": 200}),
        (reply(124, 200, answer(3)), "accepted", {"response_status": 200}),
        (reply(124, 200, answer(-1)), "rejected", {"response_status": 200}),
        (reply(124, -10002, answer(-1)), "rejected", {"response_status": -10002, "response_code": 55534}),
        (reply(124, 400), "rejected", {"response_status": 400}),
        (reply(124, 405, answer(0)), "rejected", {"response_status": 405}),
        (reply(124), "pending-or-unknown", UNREADABLE),
        (reply(124, 200, b"<body>KEY0"), "pending-or-unknown", UNREADABLE),
        (reply(124, 200, answer("KEY0")), "pending-or-unknown", UNREADABLE),
        (reply(125, 200, answer(0)), "pending-or-unknown", {"msg_id": 125}),
        (TimeoutError("KEY0"), "pending-or-unknown", {"creation_error_type": "TimeoutError"}),
        (EOFError("KEY0"), "pending-or-unknown", {"creation_error_type": "EOFError"}),
        (ConnectionResetError("KEY0"), "pending-or-unknown", {"creation_error_type": "ConnectionResetError"}),
        (InterruptedMessageError("KEY0"), "pending-or-unknown", {"creation_error_type": "InterruptedMessageError"}),
    ],
)
def test_registration_reply_is_classified_without_private_fields(outcome, status, detail):
    requests = []

    def command(msg_id, payload, **kwargs):
        requests.append((msg_id, payload, kwargs))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    result = registration.send_legacy_registration(SimpleNamespace(command=command), b"REQUEST")
    assert requests == [(124, b"REQUEST", {"retry_on_timeout": False, "reconnect_retries": 0})]
    assert result["registration_status"] == status
    assert result["registration_accepted"] is (status == "accepted")
    assert detail.items() <= result.items()
    assert_nothing_private(json.dumps(result))


def test_unexpected_local_error_is_not_reported_as_an_answer():
    def command(*args, **kwargs):
        raise KeyError("bug")

    with pytest.raises(KeyError):
        registration.send_legacy_registration(SimpleNamespace(command=command), b"REQUEST")


def test_rejection_is_saved_and_a_later_call_may_succeed(client, cameras):
    cameras.replies[124] = reply(124, -10002, answer(-1))
    result = client.subscribe()
    assert (result.status, result.ok) == ("subscription-rejected", False)
    state = saved(client)
    assert state["registration_status"] == "rejected"
    assert state["subscription_started_at"] <= state["registration_attempted_at"] <= time.time()
    assert "registration_accepted_at" not in state
    assert cameras.calls == [522, 124]
    client.store.put("push.subscription", {**state, "registration_attempted_at": 0})
    cameras.replies[124] = reply(124, 200, answer(0))
    result = client.subscribe()
    assert (result.status, result.ok, result.info()["renewal"]) == ("subscription-accepted", True, False)
    assert saved(client)["registration_status"] == "accepted"
    assert saved(client)["registration_attempted_at"] >= state["registration_attempted_at"]
    assert cameras.calls == [522, 124, 522, 124]


@pytest.mark.parametrize("outcome", [reply(124, -10002, answer(-1)), TimeoutError()])
def test_one_405_does_not_rule_out_push_v2_for_good(client, cameras, monkeypatch, outcome):
    cameras.replies[124] = outcome
    assert not client.subscribe().ok
    identity = b"<body><PushClientID><clientID>V2-IDENTITY</clientID></PushClientID></body>"
    cameras.replies.update({522: reply(522, 200, identity), 524: reply(524)})
    monkeypatch.setattr(registration, "create_listener", partial(create_listener, camera_factory=cameras))
    result = client.subscribe()
    assert (result.status, result.ok) == ("subscription-accepted", True)
    assert "protocol" not in result.info()
    assert cameras.calls == [522, 124, 522, 524]
    state = saved(client)
    assert (state["purpose"], state["listener_status"]) == (registration.V2_PURPOSE, "accepted")
    assert "registration_status" not in state


@pytest.mark.parametrize("outcome", [TimeoutError("KEY0"), reply(124, 200, b"broken")])
def test_unknown_result_stays_unconfirmed_without_retry(client, cameras, outcome):
    cameras.replies[124] = outcome
    result = client.subscribe()
    assert (result.status, result.ok) == ("creation-unconfirmed", False)
    assert saved(client)["registration_status"] == "pending-or-unknown"
    assert cameras.calls == [522, 124]
    assert all(session.closed for session in cameras.sessions)


class WireCamera(Camera):
    """Real command handling over a local socket pair; only connect and login are replaced."""

    def __init__(self, config, *, debug, state_path, script):
        super().__init__(config, debug=debug, state_path=state_path, timeout=30)
        self.script = script

    def connect(self):
        self.sock, peer = socket.socketpair()
        threading.Thread(target=self.serve, args=(peer,), daemon=True).start()

    def login(self):
        self.cipher = Cipher("aes", b"0123456789abcdef")
        self.login_xml = "<logged-in />"

    def serve(self, peer):
        cipher = Cipher("aes", b"0123456789abcdef")
        with peer:
            request = recv_message(peer, cipher, timeout=30)
            msg_id, msg_num = request.header.msg_id, request.header.msg_num
            self.script.requests.append((msg_id, request.payload))
            status, payload = self.script.answers.pop(0)
            code, msg_class = struct.unpack("<HH", struct.pack("<i", status))
            options = {"response_code": code, "msg_class": msg_class, "cipher": cipher}
            peer.sendall(encode_modern(msg_id, msg_num, payload, **options))
            # Keep the connection open until the client has read the reply and closes it.
            with suppress(OSError):
                peer.recv(1)


def test_real_camera_commands_read_the_negative_and_the_positive_reply(client, monkeypatch):
    answers = [(405, b""), (-10002, answer(-1)), (405, b""), (200, answer(0))]
    script = SimpleNamespace(requests=[], answers=answers)
    factory = partial(WireCamera, script=script)
    for name in ("request_client_id", "create_legacy_registration"):
        monkeypatch.setattr(registration, name, partial(getattr(registration, name), camera_factory=factory))
    rejected, accepted = client.subscribe(), client.subscribe()
    assert (rejected.status, rejected.info()["response_status"]) == ("subscription-rejected", -10002)
    assert (accepted.status, accepted.info()["response_status"]) == ("subscription-accepted", 200)
    assert [msg_id for msg_id, _ in script.requests] == [522, 124, 522, 124]
    assert [payload for _, payload in script.requests[1::2]] == [legacy_payload(TOKEN, CLIENT_ID)] * 2


@pytest.mark.parametrize("registered", [False, True])
def test_unreachable_camera_does_not_change_the_saved_state(client, cameras, registered):
    if registered:
        client.subscribe()
    before, calls = saved(client), list(cameras.calls)
    cameras.connect_error = RegistrationUnavailableError("CONFIGUID")
    with pytest.raises(PushError) as error:
        client.subscribe()
    assert_nothing_private(str(error.value))
    assert saved(client) == before
    assert cameras.calls == calls
    assert all(session.closed for session in cameras.sessions)


def test_renewal_sends_only_the_registration_and_keeps_unread_events(client, cameras):
    client.subscribe()
    state = saved(client)
    started = state["subscription_started_at"] - 3600
    client.store.put("push.subscription", {**state, "subscription_started_at": started})
    event = PushEvent("ALARM", "EVENTUID", None, "v1.1").info()
    client.store.record_event(event, persistent_id="before-renewal", sent_at=started + 60)
    result = client.subscribe()
    assert (result.status, result.ok, result.info()["renewal"]) == ("subscription-accepted", True, True)
    assert cameras.calls == [522, 124, 124]
    renewed = saved(client)
    assert renewed["subscription_started_at"] == started
    assert renewed["registration_accepted_at"] >= state["registration_accepted_at"]
    assert len(client.read(sync=False)) == 1


def test_failed_renewal_keeps_the_time_of_the_last_accepted_answer(client, cameras):
    client.subscribe()
    accepted_at = saved(client)["registration_accepted_at"]
    cameras.replies[124] = TimeoutError()
    assert client.subscribe().status == "creation-unconfirmed"
    details = client.status().info()
    assert details["registration_status"] == "pending-or-unknown"
    assert details["registration_accepted_at"] == accepted_at
    cameras.replies[124] = reply(124, 200, answer(0))
    result = client.subscribe()
    assert (result.ok, result.info()["renewal"]) == (True, True)
    assert cameras.calls == [522, 124, 124, 522, 124]


def test_renewal_registers_a_receiver_that_was_initialized_again(client, cameras):
    client.subscribe()
    client.store.put("push.receiver", receiver("OTHER-TOKEN", "B" * 32))
    for operation in (client.status, client.unsubscribe):
        with pytest.raises(PushError):
            operation()
    assert client.subscribe().ok
    assert cameras.requests[-1] == (124, legacy_payload("OTHER-TOKEN", "B" * 32))
    assert client.status().info()["registration_status"] == "accepted"


@pytest.mark.parametrize("outcome", [reply(124, 200, answer(0)), TimeoutError()])
def test_status_and_unsubscribe_send_nothing(client, cameras, outcome):
    cameras.replies[124] = outcome
    client.subscribe()
    before, sessions = saved(client), len(cameras.sessions)
    results = [
        client.status(),
        client.unsubscribe(),
        client.unsubscribe(verify=False),
        client.unsubscribe(retry_rejected=True),
    ]
    assert [(result.status, result.ok) for result in results] == [("unknown", False)] + [("unsupported", False)] * 3
    for result in results:
        info = result.info()
        assert (info["protocol"], info["network"], info["camera_connections"]) == ("legacy", False, 0)
        assert info["registration_status"] == before["registration_status"]
        assert info["removal_accepted"] is info["removal_verified"] is False
        assert_nothing_private(json.dumps(info))
    assert saved(client) == before
    assert len(cameras.sessions) == sessions


@pytest.mark.parametrize("field", ["camera", "camera_uid"])
def test_saved_registration_of_another_camera_is_refused(client, cameras, field):
    client.subscribe()
    client.store.put("push.subscription", {**saved(client), field: "OTHER"})
    calls = list(cameras.calls)
    for operation in (client.subscribe, client.status, client.unsubscribe):
        with pytest.raises(PushError):
            operation()
    assert cameras.calls == calls


@pytest.mark.parametrize(
    "handle,plan",
    [
        (None, {"planned_msg_ids": [522, 524], "fallback_msg_ids": [124]}),
        (-1, {"planned_msg_ids": [522, 524], "fallback_msg_ids": [124]}),
        (0, {"planned_msg_ids": [124]}),
    ],
    ids=["new", "rejected", "accepted"],
)
def test_preflight_announces_every_possible_request(client, cameras, handle, plan):
    if handle is not None:
        cameras.replies[124] = reply(124, 200, answer(handle))
        client.subscribe()
    calls = list(cameras.calls)
    result = lifecycle.subscribe(client.config, client.credentials_path, client.subscription_path)
    assert result == {"ready": True, "network": False, "camera_connections": 0, **plan}
    assert cameras.calls == calls


@pytest.mark.parametrize("fault", ["approval", "channel", "v2-identity"])
def test_registration_guards_precede_the_camera(client, fault):
    config = CameraConfig(name="TEST", uid="CONFIGUID", channel_id=1 if fault == "channel" else 0)
    document = {"purpose": registration.V2_PURPOSE, "camera": "TEST", "client_id": "V2-IDENTITY"}
    if fault == "v2-identity":
        client.store.put("push.subscription", document)
    with pytest.raises((ValueError, FileExistsError)):
        registration.create_legacy_registration(
            config,
            TOKEN,
            CLIENT_ID,
            client.subscription_path,
            allow_registration=fault != "approval",
            camera_factory=lambda *a, **kw: pytest.fail("Camera constructed"),
        )
    assert saved(client) == (document if fault == "v2-identity" else None)


@pytest.mark.parametrize("value, expected", [("0", 0), ("7", 7), ("-1", -1), (" 12\n", 12)])
def test_register_handle(value, expected):
    assert parse_register_handle(answer(value)) == expected


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"KEY0",
        b"<body/>",
        b"<other><PushRspInfo><registerHandle>0</registerHandle></PushRspInfo></other>",
        b"<body><PushRspInfo><uidKey>KEY0</uidKey></PushRspInfo></body>",
        b"<body><PushRspInfo><registerHandle>0</registerHandle><registerHandle>0</registerHandle></PushRspInfo></body>",
        b"<body><PushRspInfo><registerHandle>0</registerHandle></PushRspInfo><PushRspInfo/></body>",
        b"<body><PushRspInfo><registerHandle><uid>KEY0</uid></registerHandle></PushRspInfo></body>",
        answer(""),
        answer("KEY0"),
        answer("0.5"),
        answer("0x1"),
        answer("9" * 11),
        answer("\u0661"),
        answer(0).replace(b"<body>", b"<!DOCTYPE body>\n<body>"),
        answer(0) + b" " * 65536,
    ],
)
def test_unexpected_registration_reply_is_not_accepted(payload):
    with pytest.raises((ValueError, SyntaxError)) as error:
        parse_register_handle(payload)
    assert "KEY0" not in str(error.value)


def notification(alert="Person, Vehicle is detected from Yard.", **fields):
    """Data map with the observed v1.1 fields and invented values."""
    return {
        "pushVersion": "v1.1",
        "UID": "EVENTUID",
        "DEVNAME": "Yard",
        "ALMTYPE": "ALARM",
        "ALMNAME": "Example",
        "ALMTIME": "1793793600",
        "SRVTIME": "2026-11-04T12:00:01.000Z",
        "alert": alert,
        **fields,
    }


def test_v11_event_uses_the_v2_field_names():
    data = notification()
    event = normalize_event(data)
    assert event == {**normalize_event({**data, "pushVersion": "v2"}), "push_version": "v1.1"}
    assert (event["camera_uid"], event["event_type"]) == ("EVENTUID", "ALARM")
    assert (event["device_time_raw"], event["server_time_raw"]) == ("1793793600", "2026-11-04T12:00:01.000Z")
    assert "detected" not in json.dumps(event)


@pytest.mark.parametrize("version", ["v1", "v1.0", "v1.2", "1.1", "V1.1", "v3", 1.1, "", None])
def test_other_push_versions_stay_unsupported(version):
    with pytest.raises(ValueError):
        normalize_event(notification(pushVersion=version))


@pytest.mark.parametrize(
    "alert, labels, people, vehicle",
    [
        ("Person, Vehicle is detected from Yard.", ("Person", "Vehicle"), True, True),
        ("Person is detected from Yard.", ("Person",), True, False),
        ("Vehicle is detected from Yard.", ("Vehicle",), False, True),
        ("Animal is detected from Yard.", ("Animal",), False, False),
        # Unknown labels are reported, not interpreted.
        ("Personal item is detected from Yard.", ("Personal item",), False, False),
        # A camera name can contain anything and must not be evaluated.
        ("Animal is detected from Person, Vehicle is detected from Yard.", ("Animal",), False, False),
        ("Motion Alert from Person", (), False, False),
        # Another wording or language is not guessed.
        ("Person", (), False, False),
        ("Person erkannt von Yard.", (), False, False),
        (" is detected from Yard.", (), False, False),
        ("Person, is detected from Yard.", (), False, False),
        (None, (), False, False),
        (42, (), False, False),
    ],
)
def test_v11_alarm_is_classified_by_its_text_only(alert, labels, people, vehicle):
    event = PushEvent("ALARM", "EVENTUID", None, "v1.1", response={"data": {"alert": alert}})
    assert event.event_type == "ALARM"
    assert event.detected_labels == labels
    assert (event.is_people(), event.is_vehicle()) == (people, vehicle)
    assert event.is_motion() is (people or vehicle or "Animal" in labels)
    assert not (event.is_general_motion() or event.is_test() or event.low_battery())
    assert "detected_labels" not in event.info()


@pytest.mark.parametrize(
    "version, code", [("v2", "ALARM"), ("v2", "MD"), ("v1.1", "MD"), ("v1.1", "TEST"), ("v1.1", None)]
)
def test_text_is_ignored_for_other_versions_and_codes(version, code):
    event = PushEvent(code, "EVENTUID", None, version, response={"data": notification()})
    assert event.detected_labels == ()
    assert not (event.is_people() or event.is_vehicle())
    assert event.is_motion() is (code == "MD")


def test_event_without_response_has_no_labels():
    event = PushEvent("ALARM", "EVENTUID", None, "v1.1")
    assert event.detected_labels == ()
    assert not event.is_motion()


def test_v11_notification_is_stored_and_read_with_its_labels(client, monkeypatch):
    sent = datetime.now(timezone.utc) - timedelta(seconds=60)
    data = notification(SRVTIME=sent.isoformat())

    async def receive(*args, **kwargs):
        sink = push.fcm.EVENT_SINK.get()
        sink({"status": "receiver-state", "state": "STARTED"})
        kwargs["on_raw_notification"]({"data": data}, "one")
        kwargs["on_notification"](normalize_event(data), "one")
        return 0

    monkeypatch.setattr(push.fcm, "receive", receive)
    (event,) = client.read(sync_timeout=30, idle_timeout=0.05)
    assert (event.push_version, event.event_type, event.camera_uid) == ("v1.1", "ALARM", "EVENTUID")
    assert event.detected_labels == ("Person", "Vehicle")
    assert event.is_people() and event.is_vehicle() and event.is_motion()
    assert (event.camera_name, event.body, event.server_time) == ("Yard", data["alert"], sent)


@pytest.mark.parametrize(
    "action, status, ok, text",
    [
        ("subscribe", "subscription-accepted", True, "Subscription accepted (legacy registration"),
        ("subscribe", "subscription-rejected", False, "Subscription rejected by the camera."),
        ("subscribe", "creation-unconfirmed", False, "Creation result is unknown; no automatic retry."),
        ("status", "unknown", False, "Legacy registration: its current state cannot be queried."),
        ("unsubscribe", "unsupported", False, "Legacy registration: no removal command is known; nothing was sent."),
    ],
)
def test_cli_names_the_limits_of_a_legacy_registration(monkeypatch, capsys, action, status, ok, text):
    result = PushResult(action, status, ok, {"protocol": "legacy"})
    fake = SimpleNamespace(**{action: lambda **kw: result})
    monkeypatch.setattr("pyneolink.cli.load_config", lambda *a: SimpleNamespace(camera=lambda *a: object()))
    monkeypatch.setattr(push, "PushClient", lambda *a, **kw: fake)
    assert CLI(["push", action]).run() == (0 if ok else 1)
    assert capsys.readouterr().out.startswith(text)
    assert CLI(["push", action, "--json"]).run() == (0 if ok else 1)
    assert json.loads(capsys.readouterr().out) == result.info()


def test_cli_text_for_push_v2_is_unchanged(monkeypatch, capsys):
    results = {"subscribe": ("subscription-accepted", True), "status": ("unknown", False)}
    fake = SimpleNamespace(**{name: partial(PushResult, name, *result) for name, result in results.items()})
    monkeypatch.setattr("pyneolink.cli.load_config", lambda *a: SimpleNamespace(camera=lambda *a: object()))
    monkeypatch.setattr(push, "PushClient", lambda *a, **kw: fake)
    assert CLI(["push", "subscribe"]).run() == 0
    assert CLI(["push", "status"]).run() == 1
    assert capsys.readouterr().out == "Subscription accepted.\nPush: unknown.\n"


def test_research_commands_report_a_legacy_registration(monkeypatch, capsys):
    for module in (lifecycle, subscription):
        monkeypatch.setattr(module, "load_config", lambda *a: SimpleNamespace(camera=lambda *a: object()))
    monkeypatch.setattr(lifecycle, "subscribe", lambda *a, **kw: {"registration_accepted": True})
    monkeypatch.setattr(subscription, "unsubscribe", lambda *a, **kw: subscription.describe_legacy({}))
    assert lifecycle.main(["subscribe", "--confirm"]) == 0
    assert lifecycle.main(["status"]) == 1
    assert lifecycle.main(["unsubscribe", "--confirm"]) == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["status"] for line in lines] == ["subscribe-result", "push-status", "unsubscribe-result"]
    assert lines[1]["subscription_status"] == "unknown"
