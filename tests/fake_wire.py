"""Fabricated packets and a stand-in packet socket, for the packet probe tests."""

from __future__ import annotations

import ipaddress
import socket
import struct

# Documentation addresses (RFC 5737, RFC 3849).
RELAY4 = ipaddress.ip_address("198.51.100.1").packed
RELAY6 = ipaddress.ip_address("2001:db8::1").packed
HOME4 = ipaddress.ip_address("192.0.2.20").packed
HOME6 = ipaddress.ip_address("2001:db8::20").packed
OTHER4 = ipaddress.ip_address("203.0.113.9").packed
OTHER6 = ipaddress.ip_address("2001:db8::99").packed


def udp4(
    source: bytes,
    destination: bytes,
    payload: bytes,
    protocol: int = 17,
    fragment: int = 0,
) -> bytes:
    """IPv4 packet carrying a UDP datagram, from its IP header."""
    header = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,
        0,
        28 + len(payload),
        0,
        fragment,
        64,
        protocol,
        0,
        source,
        destination,
    )
    return header + struct.pack("!HHHH", 20000, 50000, 8 + len(payload), 0) + payload


def udp6(
    source: bytes, destination: bytes, payload: bytes, next_header: int = 17
) -> bytes:
    """IPv6 packet carrying a UDP datagram, from its IP header."""
    header = struct.pack(
        "!IHBB16s16s",
        0x60000000,
        8 + len(payload),
        next_header,
        64,
        source,
        destination,
    )
    return header + struct.pack("!HHHH", 20000, 50000, 8 + len(payload), 0) + payload


def stun(kind: int) -> bytes:
    return struct.pack("!HHI12s", kind, 0, 0x2112A442, bytes(12))


def record(kind: int, epoch: int, body: bytes) -> bytes:
    """One DTLS 1.2 record."""
    return (
        struct.pack("!BHH", kind, 0xFEFD, epoch)
        + (1).to_bytes(6, "big")
        + struct.pack("!H", len(body))
        + body
    )


def handshake(message: int, size: int = 24) -> bytes:
    """One handshake message, whole in its record."""
    length = size.to_bytes(3, "big")
    return bytes([message]) + length + bytes(5) + length + bytes(size)


RTP = bytes([0x80, 96]) + bytes(30)
RTCP = bytes([0x80, 200]) + bytes(26)


class Wire:
    """Stand-in for the packet socket: a socket pair fed by the test."""

    def __init__(self) -> None:
        self.reader, self.writer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.reader.setblocking(False)
        self.opened: list[list[bytes]] = []

    def open(self, addresses: list[bytes]) -> socket.socket:
        self.opened.append(addresses)
        return self.reader

    def send(self, *packets: bytes) -> None:
        for packet in packets:
            self.writer.send(packet)

    def close(self) -> None:
        self.writer.close()
        self.reader.close()
