"""Relay connection tests against scripted loopback peers; no packet leaves this machine."""

import errno
import select
import socket
import threading
import time
from dataclasses import dataclass

import pytest

from pyneolink import Camera
from pyneolink.core import udp_transport
from pyneolink.core.discovery import decode_discovery_packet, encode_discovery_xml
from pyneolink.core.udp_transport import RegistrationUnavailableError, UdpBcConnection, connect_relay
from pyneolink.errors import CameraConnectionError

UID = "TESTUID000000000"
LOOKUP = ("192.0.2.1", 9999)
REGISTER = ("192.0.2.2", 58200)
RELAY = ("192.0.2.3", 58100)
CAMERA = ("198.51.100.20", 40000)
UNREACHABLE = ("198.51.100.99", 40000)
ASLEEP = ("192.0.2.3", 0)
RealSocket = socket.socket


@dataclass
class Packet:
    """One discovery packet sent by the code under test."""

    tag: str
    to: tuple[str, int]
    tid: int
    xml: str
    port: int
    at: float
    count: int = 0

    def value(self, name):
        return udp_transport._find_text(self.xml, name)


def packet(data, to, port):
    decoded = decode_discovery_packet(data)
    if decoded is None:
        return None
    tid, xml = decoded
    return Packet(xml.removeprefix("<P2P><").split(">")[0], to, tid, xml, port, time.monotonic())


class Network:
    """Route documentation addresses to loopback peers that answer through ``script``.

    The announced addresses must look real because the client rejects loopback ones.
    ``script(packet)`` returns ``(source address, xml[, tid])`` replies.
    """

    def __init__(self):
        self.script = lambda request: []
        self.unsendable = set()
        self.sent = []
        self.clients = []
        self.peers = {}
        for address in (LOOKUP, REGISTER, RELAY, CAMERA):
            peer = RealSocket(socket.AF_INET, socket.SOCK_DGRAM)
            peer.bind(("127.0.0.1", 0))
            self.peers[address] = peer
        self.routes = {address: peer.getsockname() for address, peer in self.peers.items()}
        self.names = {route: address for address, route in self.routes.items()}
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def client_class(network):
        class ClientSocket(RealSocket):
            def __init__(self, *args):
                super().__init__(*args)
                network.clients.append(self)

            def bind(self, address):
                super().bind(("127.0.0.1", address[1]))  # Nothing from outside may reach a test.

            def connect(self, address):
                super().connect(network.routes[address])

            def sendto(self, data, address):
                sent = packet(data, address, self.getsockname()[1])
                if sent is not None:
                    network.sent.append(sent)
                if address not in network.routes or sent is not None and sent.tag in network.unsendable:
                    raise OSError(errno.EINVAL if address[1] == 0 else errno.ENETUNREACH, "no route in this test")
                return super().sendto(data, network.routes[address])

            def recvfrom(self, size):
                data, address = super().recvfrom(size)
                return data, network.names[address]

        return ClientSocket

    def getaddrinfo(self, host, port, *args):
        if host != "p2p.reolink.com":
            raise socket.gaierror("unknown host in this test")
        return [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", LOOKUP)]

    def serve(self):
        counts = {}
        while not self.stopped.is_set():
            for peer in select.select(list(self.peers.values()), [], [], 0.05)[0]:
                try:
                    data, client = peer.recvfrom(65535)
                except ConnectionResetError:
                    continue
                request = packet(data, self.names[peer.getsockname()], client[1])
                if request is None:
                    continue
                request.count = counts[request.tag] = counts.get(request.tag, 0) + 1
                for source, xml, *tid in self.lookup(request) or self.script(request) or []:
                    self.peers[source].sendto(encode_discovery_xml(*(tid or [request.tid]), xml), client)

    def lookup(self, request):
        if request.tag != "C2M_Q" or request.to != LOOKUP:
            return []
        assert request.value("uid") == UID
        return [located(REGISTER, RELAY)]

    def tagged(self, tag):
        return [item for item in self.sent if item.tag == tag]

    def stop(self):
        self.stopped.set()
        self.thread.join(timeout=2)
        for item in (*self.peers.values(), *self.clients):
            item.close()


@pytest.fixture
def network(monkeypatch):
    item = Network()
    monkeypatch.setattr(udp_transport.socket, "socket", item.client_class())
    monkeypatch.setattr(udp_transport.socket, "getaddrinfo", item.getaddrinfo)
    monkeypatch.setattr(udp_transport, "REGISTER_RESEND_DELAYS_SECONDS", (0.1,))
    monkeypatch.setattr(udp_transport, "CANDIDATE_RESEND_INTERVAL_SECONDS", 0.1)
    yield item
    item.stop()


def address(tag, value):
    return f"<{tag}><ip>{value[0]}</ip><port>{value[1]}</port></{tag}>"


def located(reg, relay):
    return LOOKUP, f"<P2P><M2C_Q_R>{address('reg', reg)}{address('relay', relay)}</M2C_Q_R></P2P>"


def announce(sid, *, relay=ASLEEP, dev=("0.0.0.0", 0), dmap=("0.0.0.0", 0), rsp=0, extra=""):
    parts = "".join(address(tag, value) for tag, value in (("dmap", dmap), ("dev", dev), ("relay", relay)))
    parts += f"<nat>NULL</nat><sid>{sid}</sid><rsp>{rsp}</rsp><ac>1</ac>{extra}"
    return REGISTER, f"<P2P><R2C_C_R>{parts}</R2C_C_R></P2P>"


def confirm(request, *, did, source=None, sid=None, cid=None):
    return source or request.to, (
        f"<P2P><D2C_CFM><sid>{sid or request.value('sid')}</sid><conn>{request.value('conn')}</conn><rsp>0</rsp>"
        f"<cid>{cid or request.value('cid')}</cid><did>{did}</did><time_r>0</time_r></D2C_CFM></P2P>"
    )


def connect(**kwargs):
    return connect_relay(UID, **{"timeout": 5, "listen_port": 0, "wake_timeout": 10, **kwargs})


def test_sleeping_camera_is_awaited_with_the_same_socket_and_client_id(network):
    def script(request):
        if request.tag == "C2R_C":
            # Port 0 until the camera has arrived at the relay.
            return [announce(100 + request.count, relay=ASLEEP if request.count < 3 else RELAY)]
        if request.tag == "C2D_T":
            return [confirm(request, did=7)]

    network.script = script
    connection = connect()
    try:
        registrations = network.tagged("C2R_C")
        assert len(registrations) >= 3
        assert len({(item.value("cid"), item.port) for item in registrations}) == 1
        assert (connection.addr, connection.camera_id) == (RELAY, 7)
        assert connection.client_id == int(registrations[0].value("cid"))
        assert {item.to for item in network.sent if item.tag != "C2M_Q"} == {REGISTER, RELAY}
        confirmation = network.tagged("C2R_CFM")[0]
        assert confirmation.to == REGISTER
        assert [confirmation.value(name) for name in ("conn", "rsp", "did")] == ["relay", "0", "7"]
        assert confirmation.value("sid") == network.tagged("C2D_T")[0].value("sid")
    finally:
        connection.close()


def test_late_unsolicited_address_is_used_without_another_registration(network, monkeypatch):
    monkeypatch.setattr(udp_transport, "REGISTER_RESEND_DELAYS_SECONDS", (30,))

    def script(request):
        if request.tag == "C2R_C":
            return [announce(1), announce(1, relay=RELAY)]
        if request.tag == "C2D_T":
            return [confirm(request, did=7)]

    network.script = script
    connection = connect()
    connection.close()
    assert connection.addr == RELAY
    assert len(network.tagged("C2R_C")) == 1


@pytest.fixture
def moving(network, monkeypatch):
    """A lookup that names another register server from the second time on, then the first one again."""
    monkeypatch.setattr(udp_transport, "LOOKUP_REPEAT_INTERVAL_SECONDS", 0.3)
    answers = iter([REGISTER, REGISTER, CAMERA, CAMERA])  # One lookup consists of two queries.

    def lookup(request):
        if request.tag == "C2M_Q":
            return [located(next(answers, REGISTER), RELAY)]

    monkeypatch.setattr(network, "lookup", lookup)
    return CAMERA


def test_camera_is_followed_to_another_register_server_and_back(network, moving):
    def script(request):
        asked = [item.to for item in network.tagged("C2R_C")]
        if request.tag == "C2R_C" and request.to == REGISTER:
            returned = moving in asked and REGISTER in asked[asked.index(moving) :]
            return [announce(1, relay=RELAY if returned else ASLEEP)]
        if request.tag == "C2D_T":
            return [confirm(request, did=7)]

    network.script = script
    connection = connect()
    connection.close()
    assert connection.addr == RELAY
    assert len({(item.value("cid"), item.port) for item in network.tagged("C2R_C")}) == 1
    assert {item.to for item in network.tagged("C2R_CFM")} == {REGISTER}


def test_channel_is_confirmed_to_the_server_that_announced_it(network, moving):
    def script(request):
        if request.tag == "C2R_C" and request.to == moving:
            return [announce(1, relay=RELAY)]  # a late reply of the first server
        if request.tag == "C2D_T":
            return [confirm(request, did=7)]

    network.script = script
    connect().close()
    assert network.tagged("C2R_C")[-1].to == moving
    assert {(item.to, item.value("sid")) for item in network.tagged("C2R_CFM")} == {(REGISTER, "1")}


def test_contradicting_lookup_replies_do_not_add_up(network, monkeypatch):
    monkeypatch.setattr(udp_transport, "REGISTER_RESEND_DELAYS_SECONDS", (30,))
    monkeypatch.setattr(udp_transport, "LOOKUP_REPEAT_INTERVAL_SECONDS", 0.05)
    replies = [located(REGISTER, RELAY), located(CAMERA, RELAY), located(REGISTER, ASLEEP)]
    monkeypatch.setattr(network, "lookup", lambda request: replies if request.tag == "C2M_Q" else [])
    with pytest.raises(RegistrationUnavailableError):
        connect(wake_timeout=1.5)
    assert len(network.tagged("C2M_Q")) > 6
    assert [item.to for item in network.tagged("C2R_C")] == [REGISTER, CAMERA]


def test_lookup_is_not_repeated_while_an_address_is_probed(network, monkeypatch):
    monkeypatch.setattr(udp_transport, "LOOKUP_REPEAT_INTERVAL_SECONDS", 0.1)
    network.script = lambda request: [announce(1, relay=RELAY)] if request.tag == "C2R_C" else []
    with pytest.raises(RegistrationUnavailableError):
        connect(wake_timeout=1.5)
    probed_at = network.tagged("C2D_T")[0].at
    assert all(item.at <= probed_at for item in network.tagged("C2M_Q"))


def test_registration_is_repeated_with_a_growing_delay(network, monkeypatch):
    monkeypatch.setattr(udp_transport, "REGISTER_RESEND_DELAYS_SECONDS", (0.1, 0.5))
    with pytest.raises(RegistrationUnavailableError):
        connect(wake_timeout=1.5)
    sent = [item.at for item in network.tagged("C2R_C")]
    gaps = [later - earlier for earlier, later in zip(sent, sent[1:])]
    assert gaps[0] >= 0.09
    assert len(gaps) >= 2 and all(gap >= 0.49 for gap in gaps[1:])


@pytest.mark.parametrize(
    "replies,message",
    [
        ([announce(1)], "may be asleep or offline"),
        ([announce(1, relay=("127.0.0.1", 58100), dev=("0.0.0.0", 40000))], "may be asleep or offline"),
        ([announce(1, relay=RELAY, rsp=-3), announce(2, relay=RELAY, rsp=-1)], "may be asleep or offline"),
        ([announce(1, relay=RELAY, extra="<cid>99999999999</cid>")], "register did not answer"),
        ([], "register did not answer"),
        ([announce(1, relay=RELAY)], "No accepted C2D_T/D2C_CFM reply"),
    ],
    ids=["port-0", "loopback-and-unspecified", "rejected", "foreign-client", "silent-server", "silent-candidate"],
)
def test_wake_window_ends_with_registration_error_and_closed_socket(network, replies, message):
    network.script = lambda request: replies if request.tag == "C2R_C" else []
    started = time.monotonic()
    with pytest.raises(RegistrationUnavailableError, match=message):
        connect(wake_timeout=1)
    assert time.monotonic() - started >= 1
    assert network.clients and all(client.fileno() == -1 for client in network.clients)
    probed = {item.to for item in network.tagged("C2D_T")}
    assert probed == ({RELAY} if message.startswith("No accepted") else set())
    # Nothing was confirmed, so there is no session to end.
    assert not network.tagged("C2D_DISC") and not network.tagged("C2R_CFM")


def test_confirmation_for_an_earlier_session_is_accepted(network):
    def script(request):
        if request.tag == "C2R_C":
            return [announce(100 + request.count, relay=ASLEEP if request.count == 1 else RELAY)]
        if request.tag == "C2D_T":
            cid = int(request.value("cid"))
            return [
                confirm(request, did=1, cid=cid ^ 1),
                confirm(request, did=2, sid=999),
                confirm(request, did=3, sid=101),
            ]

    network.script = script
    connection = connect()
    connection.close()
    assert connection.camera_id == 3
    assert {item.value("sid") for item in network.tagged("C2R_CFM")} == {"101"}


def test_camera_initiated_channel_is_accepted_until_confirmed(network, monkeypatch):
    monkeypatch.setattr(udp_transport, "_tid", lambda: 5)

    def script(request):
        if request.tag == "C2R_C":
            ids = f"<sid>55</sid><conn>map</conn><cid>{request.value('cid')}</cid><did>9</did>"
            session = f"<P2P><R2C_T><sid>55</sid><cid>{request.value('cid')}</cid></R2C_T></P2P>"
            return [(REGISTER, session), (CAMERA, f"<P2P><D2C_T>{ids}</D2C_T></P2P>", 99)]
        if request.tag == "C2D_A" and request.count >= 2:  # the first answer gets lost
            return [confirm(request, did=9)]

    network.script = script
    connection = connect()
    connection.close()
    accepted = network.tagged("C2D_A")
    assert len(accepted) >= 2
    assert {(item.to, item.tid) for item in accepted} == {(CAMERA, 99)}
    names = ("sid", "conn", "cid", "did", "mtu")
    assert [accepted[0].value(name) for name in names] == ["55", "map", str(connection.client_id), "9", "1350"]
    assert (connection.addr, connection.camera_id, connection.heartbeat_tid) == (CAMERA, 9, 99)


def test_unreachable_candidate_does_not_stop_the_others(network):
    def script(request):
        if request.tag == "C2R_C":
            return [announce(1, dev=UNREACHABLE, dmap=("198.51.100.98", 1), relay=RELAY)]
        if request.tag == "C2D_T":
            return [confirm(request, did=7)]

    network.script = script
    connection = connect()
    connection.close()
    assert connection.addr == RELAY
    assert {item.to for item in network.tagged("C2D_T")} >= {UNREACHABLE, ("198.51.100.98", 1), RELAY}


def test_usable_address_ends_repeated_registration(network, monkeypatch):
    monkeypatch.setattr(udp_transport, "REGISTER_RESEND_DELAYS_SECONDS", (1,))
    monkeypatch.setattr(udp_transport, "CANDIDATE_RESEND_INTERVAL_SECONDS", 0.3)

    def script(request):
        if request.tag == "C2R_C":
            return [announce(1, relay=RELAY)]
        if request.tag == "C2D_T" and request.count >= 5:
            return [confirm(request, did=7)]

    network.script = script
    connect().close()
    assert len(network.tagged("C2R_C")) == 1


@pytest.mark.parametrize("server_repeats_itself", [False, True])
def test_silent_candidates_are_registered_again_in_the_same_window(network, monkeypatch, server_repeats_itself):
    # Only the silence can cause a second registration within this window.
    monkeypatch.setattr(udp_transport, "REGISTER_RESEND_DELAYS_SECONDS", (30,))
    monkeypatch.setattr(udp_transport, "CANDIDATE_SILENCE_SECONDS", 1)

    def script(request):
        if request.tag == "C2R_C":
            return [announce(100 + request.count, relay=RELAY)]
        if request.tag == "C2D_T" and request.value("sid") != "101":
            return [confirm(request, did=7)]
        if request.tag == "C2D_T" and server_repeats_itself:
            return [announce(101, relay=RELAY)]

    network.script = script
    connection = connect()
    connection.close()
    registrations = network.tagged("C2R_C")
    assert len(registrations) == 2
    assert registrations[1].at - registrations[0].at >= 1
    assert {item.value("sid") for item in network.tagged("C2R_CFM")} == {"102"}


def test_candidate_of_an_earlier_reply_is_still_probed(network, monkeypatch):
    monkeypatch.setattr(udp_transport, "CANDIDATE_SILENCE_SECONDS", 0.3)

    def script(request):
        if request.tag == "C2R_C":
            return [announce(100 + request.count, relay=RELAY if request.count == 1 else CAMERA)]
        later_probed = any(item.to == CAMERA for item in network.tagged("C2D_T"))
        if request.tag == "C2D_T" and request.to == RELAY and later_probed:
            return [confirm(request, did=7)]

    network.script = script
    connection = connect()
    connection.close()
    assert connection.addr == RELAY
    assert {item.value("sid") for item in network.tagged("C2R_CFM")} == {"101"}


def test_answered_probes_are_not_sent_faster(network):
    """A peer that answers every probe with a request of its own must not cause a packet storm."""

    def script(request):
        if request.tag == "C2R_C":
            return [announce(1, dev=CAMERA, relay=RELAY)]
        if request.tag in ("C2D_T", "C2D_A"):
            ids = "".join(f"<{name}>{request.value(name)}</{name}>" for name in ("sid", "conn", "cid"))
            return [(request.to, f"<P2P><D2C_T>{ids}<did>9</did></D2C_T></P2P>", request.count % 256)]

    network.script = script
    with pytest.raises(RegistrationUnavailableError):
        connect(wake_timeout=1.95)
    for tag in ("C2D_T", "C2D_A"):
        for peer in (CAMERA, RELAY):
            # Once per interval of 0.1 seconds, however often the peer asks.
            assert 2 <= sum(item.to == peer for item in network.tagged(tag)) <= 20


@pytest.mark.parametrize("error", [OSError(errno.ENETUNREACH, "down"), KeyboardInterrupt()])
def test_socket_is_closed_when_registration_is_aborted(network, monkeypatch, error):
    def abort(*args, **kwargs):
        raise error

    monkeypatch.setattr(udp_transport, "_open_registered_channel", abort)
    with pytest.raises(type(error)):
        connect()
    assert network.clients and all(client.fileno() == -1 for client in network.clients)


def test_failed_lookup_closes_the_socket_and_is_no_registration_error(network, monkeypatch):
    monkeypatch.setattr(network, "lookup", lambda request: [])
    with pytest.raises(TimeoutError) as raised:
        connect(timeout=0.3)
    assert not isinstance(raised.value, RegistrationUnavailableError)
    assert network.clients and all(client.fileno() == -1 for client in network.clients)
    assert not network.tagged("C2R_C")


def test_lookup_ignores_servers_without_a_usable_address(network, monkeypatch):
    replies = [located(REGISTER, ASLEEP), located(("127.0.0.1", 58200), RELAY), located(REGISTER, CAMERA)]
    monkeypatch.setattr(network, "lookup", lambda request: replies if request.tag == "C2M_Q" else [])
    network.script = lambda request: [announce(1, relay=RELAY)] if request.tag == "C2R_C" else [confirm(request, did=7)]
    connect().close()
    registration = network.tagged("C2R_C")[0]
    assert registration.to == REGISTER
    assert address("relay", CAMERA) in registration.xml


def test_lost_confirmation_to_the_server_does_not_end_the_connection(network):
    network.unsendable = {"C2R_CFM"}
    network.script = lambda request: [announce(1, relay=RELAY)] if request.tag == "C2R_C" else [confirm(request, did=7)]
    connection = connect()
    assert not connection.closed
    connection.close()
    assert len(network.tagged("C2R_CFM")) == 3


def test_failed_first_heartbeat_closes_the_connection(network):
    network.unsendable = {"C2D_HB"}
    network.script = lambda request: [announce(1, relay=RELAY)] if request.tag == "C2R_C" else [confirm(request, did=7)]
    with pytest.raises(OSError, match="no route"):
        connect()
    assert network.clients and all(client.fileno() == -1 for client in network.clients)
    # The camera had confirmed the channel, so it is told that nobody uses it.
    assert network.sent[-1].tag == "C2D_DISC"


@pytest.mark.parametrize("phase", ["C2M_Q", "C2R_C", "C2D_T"])
def test_cancel_event_ends_every_waiting_phase(network, monkeypatch, phase):
    if phase == "C2M_Q":
        monkeypatch.setattr(network, "lookup", lambda request: [])
    cancel_event = threading.Event()

    def script(request):
        if request.tag == phase:
            cancel_event.set()
        return [announce(1, relay=RELAY if phase == "C2D_T" else ASLEEP)] if request.tag == "C2R_C" else []

    network.script = script
    started = time.monotonic()
    with pytest.raises(RegistrationUnavailableError, match="cancelled"):
        connect(timeout=30, wake_timeout=30, cancel_event=cancel_event)
    assert time.monotonic() - started < 5
    assert network.clients and all(client.fileno() == -1 for client in network.clients)


@pytest.mark.parametrize("wake_timeout", [0, -1, float("nan"), float("inf")])
def test_wake_timeout_must_be_bounded(network, wake_timeout):
    with pytest.raises(ValueError, match="wake_timeout"):
        connect(wake_timeout=wake_timeout)
    assert not network.clients


@pytest.mark.parametrize(
    "relay,expected",
    [
        (address("relay", RELAY), RELAY),
        # A relay with port 0 is not ready; nothing may stand in for it.
        (address("relay", ASLEEP) + address("relayt", CAMERA), None),
        # Without any address the reply does not name a relay at all.
        ("", LOOKUP),
        ("<relay/>", LOOKUP),
        ("<relay><ip></ip><port>0</port></relay>", LOOKUP),
        ("<relay/>" + address("relayt", CAMERA), CAMERA),
        (address("relayt", CAMERA), CAMERA),
        (address("relay", ("::1", 1)), None),
        (address("relay", ("relay.example", 1)), None),
        (address("relay", (RELAY[0], 65536)), None),
    ],
)
def test_relay_fallback_never_replaces_a_relay_with_port_0(relay, expected):
    xml = f"<P2P><R2C_C_R>{relay}<sid>1</sid><rsp>0</rsp></R2C_C_R></P2P>"
    assert udp_transport._registered_candidates(xml, LOOKUP).get("relay") == expected


class ClosingSocket:
    """Record what happens to a socket while its connection closes."""

    def __init__(self, error=None):
        self.error = error
        self.events = []
        self.on_send = lambda: None

    def settimeout(self, timeout):
        pass

    def sendto(self, data, address):
        self.events.append((address, *decode_discovery_packet(data)))
        self.on_send()
        if self.error is not None:
            raise self.error

    def close(self):
        self.events.append("closed")


def test_close_announces_the_disconnect_once():
    sock = ClosingSocket()
    connection = UdpBcConnection(sock, RELAY, 11, 22, heartbeat_tid=77, auto_maintenance=False)

    def close_again():
        other = threading.Thread(target=connection.close)
        other.start()
        other.join(timeout=2)
        assert not other.is_alive()

    sock.on_send = close_again
    started = time.monotonic()
    connection.close()
    assert time.monotonic() - started < 2
    disconnect = (RELAY, 77, "<P2P><C2D_DISC><cid>11</cid><did>22</did></C2D_DISC></P2P>")
    assert sock.events == [disconnect, disconnect, disconnect, "closed"]
    connection.close()
    assert len(sock.events) == 4


@pytest.mark.parametrize("error", [OSError(errno.ENETUNREACH, "down"), TimeoutError(), RuntimeError("broken socket")])
def test_close_succeeds_when_the_disconnect_cannot_be_sent(error):
    sock = ClosingSocket(error)
    connection = UdpBcConnection(sock, RELAY, 11, 22, auto_maintenance=False)
    connection.close()
    assert connection.closed
    assert len(sock.events) == 2 and sock.events[-1] == "closed"


def test_closing_a_relay_connection_reaches_the_camera(network):
    def script(request):
        if request.tag == "C2R_C":
            return [announce(1, relay=RELAY)]
        if request.tag == "C2D_T":
            return [confirm(request, did=7)]

    network.script = script
    connection = connect()
    connection.close()
    connection.close()
    disconnects = network.tagged("C2D_DISC")
    assert len(disconnects) == 3
    assert {(item.to, item.value("cid"), item.value("did")) for item in disconnects} == {
        (RELAY, str(connection.client_id), "7")
    }
    assert network.sent[-1].tag == "C2D_DISC"
    assert all(client.fileno() == -1 for client in network.clients)


def camera(**kwargs):
    return Camera(**{"uid": UID, "password": "secret", "discovery": "cellular", "state_path": None, **kwargs})


def battery_poll(item):
    updates = item.battery().info(interval=0.1, mode="online")
    updates.seen = 1  # the wait between two updates, during which the session is kept alive
    return next(updates)


RECORDING = {"name": "Rec_0001.mp4", "startTime": "2026-01-01T00:00:00", "endTime": "2026-01-01T00:01:00"}


@pytest.mark.parametrize(
    "call,error",
    [
        (lambda item, path: item.command(1), RegistrationUnavailableError),
        (lambda item, path: item.snapshot(), RegistrationUnavailableError),
        (lambda item, path: next(item.read_stream_payloads()), RegistrationUnavailableError),
        (lambda item, path: item.battery().info(), RegistrationUnavailableError),
        (lambda item, path: battery_poll(item), RegistrationUnavailableError),
        (lambda item, path: item.sd_card().list(start="2026-01-01"), RegistrationUnavailableError),
        (lambda item, path: item.sd_card().preview(RECORDING), RegistrationUnavailableError),
        (
            lambda item, path: item.sd_card()._download_file(RECORDING, path / "file.mp4", reconnect_retries=0),
            CameraConnectionError,
        ),
    ],
    ids=["command", "snapshot", "stream", "battery", "battery-poll", "sd-list", "sd-preview", "sd-download"],
)
def test_unreachable_camera_is_awaited_only_once(monkeypatch, tmp_path, call, error):
    attempts = []

    def unreachable(uid, **kwargs):
        attempts.append(uid)
        if len(attempts) > 1:
            pytest.fail("the wake window was repeated")
        raise RegistrationUnavailableError("asleep")

    monkeypatch.setattr("pyneolink.camera.connect_relay", unreachable)
    with pytest.raises(error):
        call(camera(), tmp_path)
    assert attempts == [UID]


def test_closing_the_camera_ends_the_wait_of_another_thread(network):
    waiting = threading.Event()

    def script(request):
        if request.tag == "C2R_C":
            waiting.set()
            return [announce(1)]

    network.script = script
    item = camera()
    errors = []

    def command():
        try:
            item.command(1)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=command, daemon=True)
    worker.start()
    assert waiting.wait(timeout=10)
    started = time.monotonic()
    item.close()
    assert time.monotonic() - started < 5
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert [type(exc) for exc in errors] == [RegistrationUnavailableError]
    assert len({sent.port for sent in network.tagged("C2R_C")}) == 1
    assert item.sock is None


def test_camera_closed_during_the_local_probe_does_not_start_to_wait(monkeypatch):
    item = camera(discovery="relay")
    cancelled = []

    def local(*args, **kwargs):
        closing = threading.Thread(target=item.close)
        closing.start()
        closing.join(timeout=5)
        raise TimeoutError("no local reply")

    def relay(uid, *, cancel_event, **kwargs):
        cancelled.append(cancel_event.is_set())
        raise RegistrationUnavailableError("cancelled")

    monkeypatch.setattr("pyneolink.camera.connect_local_direct", local)
    monkeypatch.setattr("pyneolink.camera.connect_relay", relay)
    with pytest.raises(RegistrationUnavailableError):
        item.connect()
    assert cancelled == [True]
