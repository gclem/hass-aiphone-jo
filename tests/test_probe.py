"""Tests for the packet probe: fabricated packets, no real network."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import struct
import sys
import time
from typing import Any

import pytest

from custom_components.aiphone_jo import probe
from custom_components.aiphone_jo.probe import (
    PacketProbe,
    ProbeUnavailable,
    Seen,
    Tally,
    attach_filter,
    build_filter,
    classify,
    open_capture,
    relay_addresses,
)

from .conftest import until
from .fake_go2rtc import JANUS_OFFER
from .fake_wire import (
    HOME4,
    HOME6,
    OTHER4,
    OTHER6,
    RELAY4,
    RELAY6,
    RTCP,
    RTP,
    Wire,
    handshake,
    record,
    stun,
    udp4,
    udp6,
)

RELAY = frozenset({RELAY4, RELAY6})


def run_filter(program: list[tuple[int, int, int, int]], packet: bytes) -> int:
    """What the kernel does with the filter: bytes kept of the packet (0: dropped)."""
    accumulator = 0
    position = 0
    for _ in range(len(program) + 1):
        code, yes, no, k = program[position]
        position += 1
        if code == 0x30:
            if k >= len(packet):
                return 0
            accumulator = packet[k]
        elif code == 0x20:
            if k + 4 > len(packet):
                return 0
            accumulator = int.from_bytes(packet[k : k + 4], "big")
        elif code == 0x54:
            accumulator &= k
        elif code == 0x15:
            position += yes if accumulator == k else no
        elif code == 0x06:
            return k
        else:
            raise AssertionError(f"unexpected instruction {code:#x}")
    raise AssertionError("the filter does not end")


def test_relay_addresses_of_the_offer() -> None:
    """Only the addresses of the relay's UDP candidates are listened to."""
    assert relay_addresses(JANUS_OFFER) == [RELAY4]
    offer = "\r\n".join(
        [
            "v=0",
            "c=IN IP4 203.0.113.9",
            "a=candidate:1 1 udp 2015363327 198.51.100.1 20000 typ host",
            "a=candidate:2 1 UDP 2015363326 2001:db8::1 20000 typ host",
            "a=candidate:3 1 tcp 1015363327 203.0.113.9 9 typ host tcptype passive",
            "a=candidate:4 1 udp 2015363325 example.local 20000 typ host",
            "a=candidate:5 1 udp 2015363324 0.0.0.0 20000 typ host",
            "a=candidate:1 2 udp 2015363327 198.51.100.1 20002 typ host",
        ]
    )
    assert relay_addresses(offer) == [RELAY4, RELAY6]
    assert relay_addresses("v=0\r\n") == []
    many = "\r\n".join(
        f"a=candidate:{n} 1 udp 1 198.51.100.{n} 20000 typ host" for n in range(1, 20)
    )
    assert len(relay_addresses(many)) == probe.MAX_ADDRESSES


@pytest.mark.parametrize(
    ("packet", "kept"),
    [
        (udp4(RELAY4, HOME4, stun(0x0101)), True),
        (udp4(HOME4, RELAY4, stun(0x0001)), True),
        (udp6(RELAY6, HOME6, RTP), True),
        (udp6(HOME6, RELAY6, RTCP), True),
        # Fragments of the relay's packets are kept, to be counted.
        (udp4(RELAY4, HOME4, b"", fragment=185), True),
        (udp6(RELAY6, HOME6, b"", next_header=44), True),
        # Other peers, other protocols, and what is not IP.
        (udp4(OTHER4, HOME4, RTP), False),
        (udp4(HOME4, OTHER4, RTP), False),
        (udp6(OTHER6, HOME6, RTP), False),
        (udp4(RELAY4, HOME4, RTP, protocol=6), False),
        (udp6(RELAY6, HOME6, RTP, next_header=6), False),
        (bytes([0x00, 0x01, 0x08, 0x00]) + bytes(24), False),
        (b"\x45", False),
        (b"", False),
    ],
)
def test_kernel_filter(packet: bytes, kept: bool) -> None:
    """The filter only lets the UDP packets of the relay through."""
    program = build_filter([RELAY4, RELAY6])
    assert run_filter(program, packet) == (probe.SNAPLEN if kept else 0)


def test_kernel_filter_shape() -> None:
    """A valid classic BPF program: known instructions, forward jumps, a return."""
    addresses = [ipaddress.ip_address(f"198.51.100.{n}").packed for n in range(1, 5)]
    addresses += [ipaddress.ip_address(f"2001:db8::{n}").packed for n in range(1, 5)]
    for chosen in ([RELAY4], [RELAY6], [RELAY4, RELAY6], addresses):
        program = build_filter(chosen)
        assert len(program) <= 4096
        assert program[-1][0] == 0x06
        for position, (code, yes, no, k) in enumerate(program):
            assert code in (0x30, 0x20, 0x54, 0x15, 0x06)
            assert 0 <= yes <= 255
            assert 0 <= no <= 255
            assert 0 <= k <= 0xFFFFFFFF
            if code == 0x15:
                assert position + 1 + max(yes, no) < len(program)
        # Each address is matched as a source and as a destination.
        for address in chosen:
            if len(address) == 4:
                assert run_filter(program, udp4(address, HOME4, RTP))
                assert run_filter(program, udp4(HOME4, address, RTP))
            else:
                assert run_filter(program, udp6(address, HOME6, RTP))
                assert run_filter(program, udp6(HOME6, address, RTP))
    assert run_filter(build_filter([RELAY4]), udp6(RELAY6, HOME6, RTP)) == 0
    assert run_filter(build_filter([RELAY6]), udp4(RELAY4, HOME4, RTP)) == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux kernel only")
def test_kernel_accepts_the_filter(socket_enabled: None) -> None:
    """The Linux kernel checks a filter when it is attached, on any socket."""
    addresses = [ipaddress.ip_address(f"198.51.100.{n}").packed for n in range(1, 5)]
    addresses += [ipaddress.ip_address(f"2001:db8::{n}").packed for n in range(1, 5)]
    for chosen in ([RELAY4], [RELAY4, RELAY6], addresses):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            attach_filter(sock, build_filter(chosen))


@pytest.mark.parametrize(
    ("packet", "expected"),
    [
        (udp4(HOME4, RELAY4, stun(0x0001)), Seen(False, ("stun request",))),
        (udp4(RELAY4, HOME4, stun(0x0101)), Seen(True, ("stun response",))),
        (udp4(RELAY4, HOME4, stun(0x0111)), Seen(True, ("stun error",))),
        (udp6(HOME6, RELAY6, stun(0x0011)), Seen(False, ("stun indication",))),
        (
            udp4(RELAY4, HOME4, record(22, 0, handshake(1))),
            Seen(True, ("dtls client_hello",)),
        ),
        # A flight: several records in one datagram, several messages in a record.
        (
            udp4(
                HOME4,
                RELAY4,
                record(22, 0, handshake(2) + handshake(11))
                + record(22, 0, handshake(12))
                + record(22, 0, handshake(13) + handshake(14)),
            ),
            Seen(
                False,
                (
                    "dtls server_hello",
                    "dtls certificate",
                    "dtls server_key_exchange",
                    "dtls certificate_request",
                    "dtls server_hello_done",
                ),
            ),
        ),
        (
            udp6(
                RELAY6,
                HOME6,
                record(22, 0, handshake(16))
                + record(20, 0, b"\x01")
                # Encrypted: read from its type and its epoch only.
                + record(22, 1, bytes(48)),
            ),
            Seen(
                True,
                (
                    "dtls client_key_exchange",
                    "dtls change_cipher_spec",
                    "dtls finished",
                ),
            ),
        ),
        (
            udp4(RELAY4, HOME4, record(21, 0, bytes([1, 0]))),
            Seen(True, ("dtls alert warning close_notify",)),
        ),
        (
            udp4(RELAY4, HOME4, record(21, 0, bytes([2, 40]))),
            Seen(True, ("dtls alert fatal handshake_failure",)),
        ),
        (
            udp4(RELAY4, HOME4, record(21, 0, bytes([2, 250]))),
            Seen(True, ("dtls alert fatal 250",)),
        ),
        (
            udp4(RELAY4, HOME4, record(21, 1, bytes(26))),
            Seen(True, ("dtls alert (encrypted)",)),
        ),
        (udp4(RELAY4, HOME4, record(23, 1, bytes(40))), Seen(True, ("dtls data",))),
        (
            udp4(RELAY4, HOME4, record(22, 0, handshake(77))),
            Seen(True, ("dtls handshake 77",)),
        ),
        (
            udp4(RELAY4, HOME4, bytes([22, 3, 3]) + bytes(20)),
            Seen(True, ("dtls unreadable",)),
        ),
        (udp4(RELAY4, HOME4, RTP), Seen(True, ("media",))),
        (udp4(HOME4, RELAY4, RTCP), Seen(False, ("rtcp",))),
        (udp4(RELAY4, HOME4, bytes([70, 0, 0, 0])), Seen(True, ("other",))),
        (udp4(RELAY4, HOME4, b""), Seen(True, ("other",))),
        (udp4(RELAY4, HOME4, RTP, fragment=185), Seen(True, ("fragment",))),
        (udp6(HOME6, RELAY6, RTP, next_header=44), Seen(False, ("fragment",))),
        # Not the relay, not UDP, not IP: nothing.
        (udp4(OTHER4, HOME4, RTP), None),
        (udp6(OTHER6, HOME6, RTP), None),
        (udp4(RELAY4, HOME4, RTP, protocol=6), None),
        (udp6(RELAY6, HOME6, RTP, next_header=6), None),
        (bytes([0x00, 0x01, 0x08, 0x00]) + bytes(24), None),
        (b"\x45\x00", None),
    ],
)
def test_classify(packet: bytes, expected: Seen | None) -> None:
    """Each packet of the relay: its direction and what it carries."""
    assert classify(packet, RELAY) == expected


def test_tally_lines() -> None:
    """One line per kind and direction: first time, count, last time."""
    tally = Tally()
    for moment in (100.1, 100.3, 102.3):
        tally.add(Seen(False, ("stun request",)), moment)
    tally.add(Seen(True, ("stun response",)), 100.2)
    for moment in (100.4, 101.4, 103.4):
        tally.add(Seen(True, ("dtls client_hello",)), moment)
    tally.add(Seen(False, ("dtls server_hello", "dtls certificate")), 100.5)
    # Before the origin (the checks start before go2rtc's answer): 0.0.
    tally.add(Seen(False, ("other",)), 99.0)
    assert tally.total == 9
    assert tally.lines(100.0) == [
        "0.0 s out other",
        "0.1 s out stun request (3 until 2.3 s)",
        "0.2 s in stun response",
        "0.4 s in dtls client_hello (3 until 3.4 s)",
        "0.5 s out dtls server_hello",
        "0.5 s out dtls certificate",
    ]


def test_tally_lines_are_bounded() -> None:
    """Unexpected kinds never make the journal grow without limit."""
    tally = Tally()
    for number in range(200):
        tally.add(Seen(True, (f"dtls record {number}",)), float(number))
    lines = tally.lines(0.0)
    assert len(lines) == probe.MAX_LINES + 1
    assert f"in other ({200 - probe.MAX_LINES} until 199.0 s)" in lines[-1]


@pytest.fixture
def wire() -> Any:
    wire = Wire()
    yield wire
    wire.close()


async def test_probe_counts_what_passes(wire: Wire) -> None:
    """Packets are counted as they come, and until the probe is closed."""
    listening = PacketProbe.listen(JANUS_OFFER, wire.open)
    assert listening.reason is None
    assert wire.opened == [[RELAY4]]
    wire.send(
        udp4(HOME4, RELAY4, stun(0x0001)),
        udp4(RELAY4, HOME4, stun(0x0101)),
        udp4(OTHER4, HOME4, RTP),
        udp4(RELAY4, HOME4, record(22, 0, handshake(1))),
    )
    await until(lambda: listening._packets == 3)
    # Read when the probe is closed, without waiting for the event loop.
    wire.send(udp4(RELAY4, HOME4, RTP), udp4(RELAY4, HOME4, RTP))
    listening.close()
    report = listening.report(listening.started)
    assert report["probe"] == "listened"
    assert [line.split(" s ", 1)[1] for line in report["wire"]] == [
        "out stun request",
        "in stun response",
        "in dtls client_hello",
        "in media (2 until 0.0 s)",
    ]
    # Closed: nothing more is read, and closing again changes nothing.
    assert wire.reader.fileno() == -1
    listening.close()
    assert listening.report(listening.started) == report


async def test_probe_times_after_the_answer(wire: Wire) -> None:
    """Times are seconds after the origin given with the report."""
    listening = PacketProbe.listen(JANUS_OFFER, wire.open)
    wire.send(udp4(RELAY4, HOME4, record(21, 1, bytes(26))))
    await until(lambda: listening._packets == 1)
    listening.close()
    assert listening.report(time.monotonic() - 18.4)["wire"] == [
        "18.4 s in dtls alert (encrypted)"
    ]
    assert listening.report()["wire"] == ["0.0 s in dtls alert (encrypted)"]


async def test_probe_that_saw_nothing(wire: Wire) -> None:
    """Listening without a packet is told apart from not listening."""
    listening = PacketProbe.listen(JANUS_OFFER, wire.open)
    listening.close()
    assert listening.report() == {"probe": "listened", "wire": []}


async def test_probe_unavailable() -> None:
    """Why the probe could not listen; nothing is raised."""

    def refused(addresses: list[bytes]) -> socket.socket:
        raise ProbeUnavailable("not permitted")

    def broken(addresses: list[bytes]) -> socket.socket:
        raise OSError("example")

    opened: list[Any] = []
    assert PacketProbe.listen(JANUS_OFFER, refused).report() == {
        "probe": "unavailable: not permitted"
    }
    assert PacketProbe.listen(JANUS_OFFER, broken).report() == {
        "probe": "unavailable: OSError"
    }
    without = PacketProbe.listen("v=0\r\n", opened.append)  # type: ignore[arg-type]
    assert without.report() == {"probe": "unavailable: no relay address in the offer"}
    assert opened == []
    without.close()


async def test_probe_socket_closed_when_it_cannot_be_read(
    wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A socket that cannot be followed is closed, not left open."""
    loop = asyncio.get_running_loop()

    def no_reader(*args: Any) -> None:
        raise RuntimeError("example")

    monkeypatch.setattr(loop, "add_reader", no_reader)
    listening = PacketProbe.listen(JANUS_OFFER, wire.open)
    assert listening.report() == {"probe": "unavailable: RuntimeError"}
    assert wire.reader.fileno() == -1


async def test_probe_stops_by_itself(
    wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe nobody closes stops after a while, and after many packets."""
    monkeypatch.setattr(probe, "MAX_SECONDS", 0.05)
    forgotten = PacketProbe.listen(JANUS_OFFER, wire.open)
    await until(lambda: wire.reader.fileno() == -1)
    assert forgotten.report() == {"probe": "listened", "wire": []}


async def test_probe_packet_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "MAX_PACKETS", 5)
    wire = Wire()
    try:
        listening = PacketProbe.listen(JANUS_OFFER, wire.open)
        wire.send(*[udp4(RELAY4, HOME4, RTP)] * 9)
        await until(lambda: wire.reader.fileno() == -1)
        report = listening.report(listening.started)
        assert report["probe"] == "listened (stopped after 5 packets)"
        assert report["wire"] == ["0.0 s in media (5 until 0.0 s)"]
    finally:
        wire.close()


async def test_probe_reports_the_busiest_interface(wire: Wire) -> None:
    """A packet seen on two interfaces (a bridge) is not counted twice."""
    listening = PacketProbe.listen(JANUS_OFFER, wire.open)
    packets = [udp4(RELAY4, HOME4, RTP)] * 3
    senders = [("eth0", 0x0800, 0, 1, b""), ("br0", 0x0800, 0, 1, b""), ("eth0",)]
    queue = list(zip(packets, senders, strict=True))

    class Named:
        def recvfrom(self, size: int) -> tuple[bytes, Any]:
            if not queue:
                raise BlockingIOError
            return queue.pop(0)

    assert listening._drain(Named()) == 3  # type: ignore[arg-type]
    listening.close()
    report = listening.report(listening.started)
    assert report["probe"] == "listened (2 interfaces, the busiest is reported)"
    assert report["wire"] == ["0.0 s in media (2 until 0.0 s)"]


def test_open_capture_needs_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(ProbeUnavailable, match="not Linux"):
        open_capture([RELAY4])


def test_open_capture_not_permitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the right to open a packet socket, the reason is told."""
    calls: list[tuple[Any, ...]] = []

    def refused(*args: Any) -> socket.socket:
        calls.append(args)
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(socket, "AF_PACKET", 17, raising=False)
    monkeypatch.setattr(socket, "socket", refused)
    with pytest.raises(ProbeUnavailable, match="not permitted"):
        open_capture([RELAY4])
    assert calls == [(17, socket.SOCK_DGRAM, socket.htons(probe.ETH_P_ALL))]


def test_open_capture_attaches_the_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    """The socket gets its filter before anything is read, and never blocks."""
    done: list[Any] = []

    class Opened:
        def setsockopt(self, level: int, option: int, value: bytes) -> None:
            done.append(("filter", level, option, struct.unpack("HP", value)[0]))

        def setblocking(self, flag: bool) -> None:
            done.append(("blocking", flag))

        def close(self) -> None:
            done.append(("close",))

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(socket, "AF_PACKET", 17, raising=False)
    monkeypatch.setattr(socket, "socket", lambda *args: Opened())
    opened = open_capture([RELAY4, RELAY6])
    assert isinstance(opened, Opened)
    assert done == [
        ("filter", socket.SOL_SOCKET, 26, len(build_filter([RELAY4, RELAY6]))),
        ("blocking", False),
    ]

    def failing(self: Any, level: int, option: int, value: bytes) -> None:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(Opened, "setsockopt", failing)
    done.clear()
    with pytest.raises(OSError):
        open_capture([RELAY4])
    assert done == [("close",)]
