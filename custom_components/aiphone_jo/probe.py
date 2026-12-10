"""Count of the packets a session start exchanges with the Aiphone relay.

go2rtc tells that a session received nothing, never why: its API has no state
of the encryption and no packet count before a track exists. When the option
is enabled, this probe listens, on the machine running Home Assistant, to the
UDP packets from and to the relay's addresses while a session starts, and
keeps for the journal:

- the connection checks (STUN) sent and answered;
- each step of the opening of the encryption (DTLS), in each direction, and
  the alerts;
- the media packets received.

It only listens: it is never in the path of the media, changes neither the
offer nor the answer, and a session starts the same with or without it. Only
the kind of each packet, its direction and its time are kept: no content, no
address, no port. It needs Linux and the right to open a packet socket; else
the journal says why it could not listen.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import ipaddress
import logging
import socket
import struct
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Addresses of the relay listened to at most (its offer lists 4).
MAX_ADDRESSES = 8
# Bytes kept of a packet by the kernel: a whole datagram, to read the header
# of every DTLS record it carries.
SNAPLEN = 2048
# Packets read at most, and seconds listened at most, whatever happens to the
# session: the probe never outlives a start by much.
MAX_PACKETS = 20000
MAX_SECONDS = 90.0
# Packets read each time the socket is readable, so the event loop goes on,
# and batches read when the probe is closed.
READ_BATCH = 64
FINAL_BATCHES = 16
# Lines kept for the journal, and records read in one datagram.
MAX_LINES = 40
MAX_RECORDS = 16

ETH_P_ALL = 0x0003
SO_ATTACH_FILTER = 26
IPPROTO_UDP = 17
IPV6_FRAGMENT = 44

# Classic BPF, the filter language of the kernel: load a byte or a word of
# the packet, mask, compare and jump, return the bytes to keep (0: none).
_LD_B = 0x30
_LD_W = 0x20
_AND = 0x54
_JEQ = 0x15
_RET = 0x06

STUN_CLASSES = ("request", "indication", "response", "error")
DTLS_HANDSHAKE = {
    0: "hello_request",
    1: "client_hello",
    2: "server_hello",
    3: "hello_verify_request",
    4: "new_session_ticket",
    11: "certificate",
    12: "server_key_exchange",
    13: "certificate_request",
    14: "server_hello_done",
    15: "certificate_verify",
    16: "client_key_exchange",
    20: "finished",
}
DTLS_ALERT_LEVELS = {1: "warning", 2: "fatal"}
DTLS_ALERTS = {
    0: "close_notify",
    10: "unexpected_message",
    20: "bad_record_mac",
    22: "record_overflow",
    40: "handshake_failure",
    42: "bad_certificate",
    43: "unsupported_certificate",
    44: "certificate_revoked",
    45: "certificate_expired",
    46: "certificate_unknown",
    47: "illegal_parameter",
    48: "unknown_ca",
    49: "access_denied",
    50: "decode_error",
    51: "decrypt_error",
    70: "protocol_version",
    71: "insufficient_security",
    80: "internal_error",
    90: "user_canceled",
    100: "no_renegotiation",
    110: "unsupported_extension",
}

Instruction = tuple[int, int, int, int]


class ProbeUnavailable(Exception):
    """The packets cannot be listened to; the message tells why."""


def relay_addresses(offer: str) -> list[bytes]:
    """Addresses (packed) of the UDP candidates the relay lists in its offer."""
    found: list[bytes] = []
    for line in offer.splitlines():
        words = line.strip().split()
        # a=candidate:<foundation> <component> <transport> <priority> <address> ...
        if len(words) < 6 or not words[0].startswith("a=candidate:"):
            continue
        if words[2].lower() != "udp":
            continue
        try:
            address = ipaddress.ip_address(words[4])
        except ValueError:
            continue
        if address.is_unspecified or address.is_multicast:
            continue
        if address.packed not in found:
            found.append(address.packed)
    return found[:MAX_ADDRESSES]


def build_filter(addresses: list[bytes]) -> list[Instruction]:
    """Kernel filter keeping only the UDP packets from or to the addresses.

    The packets are read from their IP header. Fragments of such packets are
    kept too, to be counted. Everything else is dropped by the kernel and
    never reaches Home Assistant.
    """
    v4 = [address for address in addresses if len(address) == 4]
    v6 = [address for address in addresses if len(address) == 16]
    lines: list[tuple[int, int, str | None, str | None]] = []
    labels: dict[str, int] = {}

    def emit(code: int, k: int, yes: str | None = None, no: str | None = None) -> None:
        lines.append((code, k, yes, no))

    def word(packed: bytes) -> int:
        return int.from_bytes(packed, "big")

    emit(_LD_B, 0)
    emit(_AND, 0xF0)
    emit(_JEQ, 0x40, yes="v4")
    emit(_JEQ, 0x60, yes="v6", no="drop")

    labels["v4"] = len(lines)
    emit(_LD_B, 9)
    emit(_JEQ, IPPROTO_UDP, no="drop")
    for offset in (12, 16):
        emit(_LD_W, offset)
        for address in v4:
            emit(_JEQ, word(address), yes="keep")
    emit(_RET, 0)

    labels["v6"] = len(lines)
    emit(_LD_B, 6)
    emit(_JEQ, IPPROTO_UDP, yes="v6_addresses")
    emit(_JEQ, IPV6_FRAGMENT, no="drop")
    labels["v6_addresses"] = len(lines)
    for base in (8, 24):
        for number, address in enumerate(v6):
            skip = f"next_{base}_{number}"
            for index in range(4):
                # The address matches once its four words do.
                matched = [None, None, None, "keep"][index]
                emit(_LD_W, base + 4 * index)
                emit(
                    _JEQ,
                    word(address[4 * index : 4 * index + 4]),
                    yes=matched,
                    no=skip,
                )
            labels[skip] = len(lines)

    labels["drop"] = len(lines)
    emit(_RET, 0)
    labels["keep"] = len(lines)
    emit(_RET, SNAPLEN)

    program: list[Instruction] = []
    for position, (code, k, yes, no) in enumerate(lines):
        jump_yes = labels[yes] - position - 1 if yes else 0
        jump_no = labels[no] - position - 1 if no else 0
        if max(jump_yes, jump_no) > 255:
            # A jump is one byte: cannot happen with MAX_ADDRESSES addresses.
            raise ProbeUnavailable("too many relay addresses")
        program.append((code, jump_yes, jump_no, k))
    return program


def attach_filter(sock: socket.socket, program: list[Instruction]) -> None:
    """Give the socket its kernel filter (struct sock_fprog)."""
    blob = b"".join(struct.pack("HBBI", *instruction) for instruction in program)
    buffer = ctypes.create_string_buffer(blob, len(blob))
    fprog = struct.pack("HP", len(program), ctypes.addressof(buffer))
    sock.setsockopt(socket.SOL_SOCKET, SO_ATTACH_FILTER, fprog)


def open_capture(addresses: list[bytes]) -> socket.socket:
    """Packet socket that receives the UDP packets from or to the addresses.

    A packet socket on every interface, read from the IP header (no link
    header), with packets sent as well as received.
    """
    family = getattr(socket, "AF_PACKET", None)
    if not sys.platform.startswith("linux") or family is None:
        raise ProbeUnavailable("not Linux")
    try:
        sock = socket.socket(family, socket.SOCK_DGRAM, socket.htons(ETH_P_ALL))
    except PermissionError as err:
        raise ProbeUnavailable("not permitted") from err
    try:
        attach_filter(sock, build_filter(addresses))
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


@dataclass(frozen=True)
class Seen:
    """One packet of the relay: its direction and what it carries."""

    inbound: bool
    names: tuple[str, ...]


def _dtls_record(kind: int, epoch: int, body: bytes) -> list[str]:
    """Names of what one DTLS record carries; only epoch 0 is readable."""
    if kind == 20:
        return ["dtls change_cipher_spec"]
    if kind == 21:
        if epoch or len(body) < 2:
            return ["dtls alert (encrypted)"]
        level = DTLS_ALERT_LEVELS.get(body[0], str(body[0]))
        return [f"dtls alert {level} {DTLS_ALERTS.get(body[1], str(body[1]))}"]
    if kind == 22:
        if epoch:
            # The first encrypted record of a handshake is its Finished message.
            return ["dtls finished"]
        names: list[str] = []
        offset = 0
        while offset + 12 <= len(body) and len(names) < MAX_RECORDS:
            message = DTLS_HANDSHAKE.get(body[offset], f"handshake {body[offset]}")
            names.append(f"dtls {message}")
            offset += 12 + int.from_bytes(body[offset + 9 : offset + 12], "big")
        return names or ["dtls handshake (cut)"]
    if kind == 23:
        return ["dtls data"]
    return [f"dtls record {kind}"]


def _dtls(payload: bytes) -> tuple[str, ...]:
    """Names of the records of a DTLS datagram, from their headers."""
    names: list[str] = []
    offset = 0
    while offset + 13 <= len(payload) and len(names) < MAX_RECORDS:
        if payload[offset + 1] != 0xFE:
            break
        epoch = int.from_bytes(payload[offset + 3 : offset + 5], "big")
        length = int.from_bytes(payload[offset + 11 : offset + 13], "big")
        body = payload[offset + 13 : offset + 13 + length]
        names.extend(_dtls_record(payload[offset], epoch, body))
        offset += 13 + length
    return tuple(names) or ("dtls unreadable",)


def _payload(payload: bytes) -> tuple[str, ...]:
    """What a UDP payload of a WebRTC connection carries (RFC 7983)."""
    if not payload:
        return ("other",)
    first = payload[0]
    if first <= 3 and len(payload) >= 2:
        kind = int.from_bytes(payload[:2], "big")
        return (f"stun {STUN_CLASSES[((kind >> 7) & 2) | ((kind >> 4) & 1)]}",)
    if 20 <= first <= 63:
        return _dtls(payload)
    if 128 <= first <= 191:
        # RTCP packet types are 192 to 223 (RFC 5761).
        if len(payload) >= 2 and 192 <= payload[1] <= 223:
            return ("rtcp",)
        return ("media",)
    return ("other",)


def classify(packet: bytes, relay: frozenset[bytes]) -> Seen | None:
    """What an IP packet is, when it comes from or goes to the relay over UDP."""
    if len(packet) < 20:
        return None
    version = packet[0] >> 4
    if version == 4:
        header = (packet[0] & 0x0F) * 4
        if header < 20 or packet[9] != IPPROTO_UDP:
            return None
        source, destination = packet[12:16], packet[16:20]
        fragment = bool(int.from_bytes(packet[6:8], "big") & 0x1FFF)
    elif version == 6 and len(packet) >= 40:
        header = 40
        source, destination = packet[8:24], packet[24:40]
        fragment = packet[6] == IPV6_FRAGMENT
        if packet[6] != IPPROTO_UDP and not fragment:
            return None
    else:
        return None
    if source in relay:
        inbound = True
    elif destination in relay:
        inbound = False
    else:
        return None
    if fragment:
        return Seen(inbound, ("fragment",))
    if len(packet) < header + 8:
        return Seen(inbound, ("other",))
    return Seen(inbound, _payload(packet[header + 8 :]))


class Tally:
    """Packets seen on one interface: each kind, its count and its times."""

    def __init__(self) -> None:
        """Initialize."""
        self.total = 0
        # (inbound, name) -> [first time, last time, count], in order of arrival.
        self._kinds: dict[tuple[bool, str], list[float]] = {}

    def add(self, seen: Seen, now: float) -> None:
        """Count one packet."""
        self.total += 1
        for name in seen.names:
            key = (seen.inbound, name)
            if key not in self._kinds and len(self._kinds) >= MAX_LINES:
                key = (seen.inbound, "other")
            kind = self._kinds.setdefault(key, [now, now, 0])
            kind[1] = now
            kind[2] += 1

    def lines(self, origin: float) -> list[str]:
        """One line per kind and direction, with seconds after ``origin``."""
        lines: list[str] = []
        for (inbound, name), (first, last, count) in sorted(
            self._kinds.items(), key=lambda item: item[1][0]
        ):
            line = f"{max(0.0, first - origin):.1f} s {'in' if inbound else 'out'} "
            line += name
            if count > 1:
                line += f" ({int(count)} until {max(0.0, last - origin):.1f} s)"
            lines.append(line)
        return lines


class PacketProbe:
    """Listens to the relay's packets during one session start."""

    def __init__(self, reason: str | None = None) -> None:
        """Initialize; with ``reason``, a probe that could not listen."""
        self.reason = reason
        self.started = time.monotonic()
        self._sock: socket.socket | None = None
        self._relay: frozenset[bytes] = frozenset()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._tallies: dict[str, Tally] = {}
        self._packets = 0
        self._capped = False

    @classmethod
    def listen(
        cls,
        offer: str,
        opener: Callable[[list[bytes]], socket.socket] | None = None,
    ) -> PacketProbe:
        """Start listening to the relay of the offer; never raises."""
        probe = cls()
        try:
            addresses = relay_addresses(offer)
            if not addresses:
                raise ProbeUnavailable("no relay address in the offer")
            probe._relay = frozenset(addresses)
            probe._sock = (opener or open_capture)(addresses)
            probe._loop = asyncio.get_running_loop()
            probe._loop.add_reader(probe._sock.fileno(), probe._read)
            probe._timer = probe._loop.call_later(MAX_SECONDS, probe.close)
        except ProbeUnavailable as err:
            probe.close(drain=False)
            return cls(str(err))
        except Exception as err:
            _LOGGER.debug("Packet probe unavailable", exc_info=True)
            probe.close(drain=False)
            return cls(type(err).__name__)
        return probe

    def _read(self) -> None:
        """The socket is readable: count what waits on it."""
        sock = self._sock
        if sock is not None and self._drain(sock) < 0:
            self.close(drain=False)

    def _drain(self, sock: socket.socket) -> int:
        """Count up to a batch of waiting packets; -1 when reading must stop."""
        for read in range(READ_BATCH):
            try:
                packet, sender = sock.recvfrom(SNAPLEN)
            except (BlockingIOError, InterruptedError):
                return read
            except OSError:
                return -1
            seen = classify(packet, self._relay)
            if seen is None:
                continue
            # A packet socket names the interface of each packet.
            interface = sender[0] if isinstance(sender, tuple) and sender else ""
            self._tallies.setdefault(str(interface), Tally()).add(
                seen, time.monotonic()
            )
            self._packets += 1
            if self._packets >= MAX_PACKETS:
                self._capped = True
                return -1
        return READ_BATCH

    def close(self, drain: bool = True) -> None:
        """Stop listening; what was seen is kept for the report."""
        sock, self._sock = self._sock, None
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        if sock is None:
            return
        if self._loop is not None:
            with contextlib.suppress(Exception):
                self._loop.remove_reader(sock.fileno())
        if drain:
            # What arrived since the last turn of the event loop.
            with contextlib.suppress(Exception):
                for _ in range(FINAL_BATCHES):
                    if self._drain(sock) < READ_BATCH:
                        break
        with contextlib.suppress(OSError):
            sock.close()

    def report(self, origin: float | None = None) -> dict[str, Any]:
        """Fields for the journal: whether it listened, and what it saw.

        Times are seconds after ``origin`` (go2rtc's answer), like those of
        what go2rtc saw of the session; they are when Home Assistant read
        each packet.
        """
        if self.reason is not None:
            return {"probe": f"unavailable: {self.reason}"}
        notes: list[str] = []
        if len(self._tallies) > 1:
            notes.append(f"{len(self._tallies)} interfaces, the busiest is reported")
        if self._capped:
            notes.append(f"stopped after {MAX_PACKETS} packets")
        status = "listened"
        if notes:
            status += f" ({'; '.join(notes)})"
        tallies = sorted(self._tallies.values(), key=lambda tally: tally.total)
        start = self.started if origin is None else origin
        return {"probe": status, "wire": tallies[-1].lines(start) if tallies else []}
