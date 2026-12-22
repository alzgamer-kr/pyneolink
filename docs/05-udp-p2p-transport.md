# UDP P2P Transport

Reolink UID/P2P has two layers:

1. discovery/registration XML packets;
2. a reliable-ish UDP data channel that carries Baichuan bytes.

Discovery helpers live in `pyneolink/core/discovery.py`.

The socket-like UDP Baichuan channel lives in `pyneolink/core/udp_transport.py`.

## Discovery Packet Format

Discovery XML packets are encoded as:

1. XML is encoded as UTF-8;
2. payload is encrypted with `udp_xor(tid, payload)`;
3. `neolink_crc32(payload)` is calculated;
4. a header is added:

```text
magic
tid
checksum
payload_size
```

`decode_discovery_packet()` reverses the process: it validates magic, size, and checksum, then returns `(tid, xml)`.

## Local Discovery

`local_discover()` sends UDP broadcast to port `2015`:

- `C2D_S` for general discovery;
- `C2D_C` for UID-specific discovery.

The camera may reply with XML or another UDP payload. If the UID matches, a `DiscoveryHit` is produced.

This method is used for discovery, but it does not open the live Baichuan channel. That is done by `connect_local_direct()`.

## Local Direct UDP

`connect_local_direct(uid)`:

1. opens a UDP socket for Baichuan data;
2. opens a discovery socket;
3. generates `client_id`;
4. broadcasts `C2D_C` with UID, client port, cid, and MTU;
5. waits for `D2C_C_R`;
6. validates `cid`, `did`, and `rsp`;
7. creates `UdpBcConnection(sock, addr, client_id, camera_id)`;
8. sends a heartbeat.

This is the shortest path when the camera is reachable on the LAN.

## Remote UID Lookup

`connect_relay(uid)` opens the P2P/relay path.

The first step is:

```python
_lookup_with_socket()
```

It sends `C2M_Q` to `p2p*.reolink.com:9999`.

The useful reply contains:

- `reg`: register server address;
- `relay`: relay server address;
- `t`: auxiliary relay/tunnel address;
- camera/client ids;
- NAT mapping information.

Incomplete replies without `reg`/`relay` are ignored. So are replies whose `reg` or `relay` address has port `0` or is unspecified or loopback.

## Register Server

Next, `connect_relay()` sends `C2R_C` to the register server.

The expected reply is `R2C_C_R`, which provides:

- `sid`;
- local camera address candidate;
- mapped public address candidate;
- relay or relay-t address; the relay from the lookup is used if the reply contains neither.

### Sleeping Cameras

A battery camera that sleeps between sessions has to wake up before it can be reached. Observed with a TrackMix LTE: while the camera is still asleep, the register server can answer `C2R_C` with an `R2C_C_R` whose relay has port `0`. No packet can be sent there; the send fails with `EINVAL`.

Registration and candidate selection therefore share one bounded wait on the same socket and client id. `connect_relay(uid, wake_timeout=45.0)` limits it; the window starts after the lookup.

- Addresses with port `0`, unspecified or loopback addresses, and replies with `rsp` `-1` or `-3` are ignored.
- `C2R_C` is repeated after 2, 3, and then every 4 seconds, and only until a usable address is known. Every `C2R_C` that arrives may open another session on the camera: three quick ones were answered with three different `sid` values.
- The lookup is repeated every 8 seconds, also only until a usable address is known, because its answer can change while the camera wakes up. An unknown register server is asked at once, one that was named before with the next regular `C2R_C`, always with the same socket and client id. Observed with a Go Ranger PT with weak reception: one connection came up 42 seconds after the start, after the lookup had named another register server; in a wait that failed, three register servers were named in turn.
- Later replies add candidates to the earlier ones.
- If the known candidates stay silent for 15 seconds, the client registers again within the same window, with the same back-off, until something new is offered. A repeated reply with a known session and address does not restart the 15 seconds.
- When the window ends, `RegistrationUnavailableError` (a `TimeoutError`) is raised and the socket is closed. HLS uses this type for its slow retry pacing.
- `connect_relay(uid, cancel_event=event)` ends the lookup or the wait with the same error as soon as another thread sets the event. `Camera.close()` does this, so it does not have to wait for the end of the window.

The window already contains the retries. `Camera` and its helpers therefore do not reconnect once more after `RegistrationUnavailableError`, and helpers that try several requests, such as the SD-card listing and preview, stop at the first one. Loops with their own retry parameters, such as `reconnect_retries` of an SD-card download, open a new window for every retry. A single connection attempt can take longer than the window: the local probe (2 seconds) and the lookup (20 seconds) come before it.

## Candidate Selection

The code builds a candidate list:

- local;
- map;
- relay.

It sends `C2D_T` to every new candidate at once and repeats it every 0.5 seconds. An address that cannot be sent to does not stop the others.

The first valid `D2C_CFM` with the expected `cid`, `did`, and `conn` wins. Its `sid` may be any of those announced for this client id, not only the latest one.

A camera can also open the channel itself with `D2C_T`. As in neolink, this is answered with `C2D_A`, which is repeated every 0.5 seconds until the camera sends `D2C_CFM`; the connection then keeps using the transaction id of the `D2C_T`. A repeated `D2C_T` causes no extra packet, so two peers that answer each other cannot start a packet storm.

After that, `C2R_CFM` is sent to the register server that announced this `sid`, and a `UdpBcConnection` is created.

## `UdpBcConnection`

This class makes the UDP channel behave like a socket:

- `sendall(data)`;
- `recv(size)`;
- `recv_some(size)`;
- `settimeout(value)`;
- `close()`.

Baichuan code does not need to know whether it is using TCP or UDP: `recv_message(sock, cipher)` works with both a TCP socket and `UdpBcConnection`.

`close()` sends `C2D_DISC` with `cid` and `did` before it closes the socket. Without it the camera notices the end of a session only through its heartbeat timeout. The packet is not acknowledged, so it is sent three times within about 40 milliseconds; a failure never prevents closing. Its effect on how soon a battery camera sleeps again was not measured.

## Data Chunks

`sendall()` splits Baichuan bytes into chunks up to:

```text
MTU - UDP_DATA_HEADER_SIZE
```

`recv()` reassembles chunks in order using `next_recv_id`.

The connection tracks:

- sent chunks waiting for ACK;
- received chunks waiting for missing gaps;
- duplicate packets;
- ignored packets;
- data byte counters.

## ACK, Resend, And Heartbeat

`UdpBcConnection` runs independent receive and maintenance workers by default:

- the receive worker continuously drains the UDP socket, reorders chunks, and
  wakes the next Baichuan reader when contiguous data is available;
- the maintenance worker sends ACKs, resends unacknowledged outbound chunks,
  and sends a P2P heartbeat once per second.

The receive socket requests a 4 MiB OS buffer where the platform permits it.
This keeps a fast remote download from overflowing the socket while Python is
parsing or writing earlier packets.

`UdpBcConnection._maintenance()`:

- forces ACK when no ACK has been sent recently;
- resends unacked sent chunks;
- sends a P2P heartbeat once per second;
- carries the measured receive rate in outgoing ACK packets, matching the
  rate-oriented ACK behavior observed during successful remote downloads.

ACK payloads describe which packet ids after the last contiguous packet have already been received. This helps with gaps.

## Debug Snapshot

`debug_snapshot()` returns transport counters such as:

- `udp_next_recv_id`;
- `udp_max_packet_id`;
- `udp_pending_chunks`;
- `udp_pending_gaps`;
- `udp_pending_send_chunks`;
- `udp_buffered_bytes`;
- `udp_data_packets`;
- `udp_data_bytes`;
- `udp_duplicates`;
- `udp_acks_sent`;
- `udp_acks_received`;
- `udp_ack_receive_rate`;
- `udp_receiver_alive`;
- `udp_socket_receive_buffer`;
- `udp_resend_packets`;
- `udp_seconds_since_data`.

This is used in SD-card download diagnostics.
