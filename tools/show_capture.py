#!/usr/bin/env python3
"""Summarise a pcapng capture (Ethernet or Wi-Fi frames): who sent what, where.

Usage: python3 tools/show_capture.py capture.pcapng [source-ip]
"""

import collections
import socket
import struct
import sys


def packets(path):
    with open(path, "rb") as fh:
        data = fh.read()
    pos, order = 0, "<"
    while pos + 12 <= len(data):
        if data[pos : pos + 4] == b"\x0a\x0d\x0d\x0a":
            order = "<" if data[pos + 8 : pos + 12] == b"\x4d\x3c\x2b\x1a" else ">"
        kind, length = struct.unpack_from(order + "II", data, pos)
        if length < 12:
            break
        if kind == 6:  # enhanced packet block
            caplen = struct.unpack_from(order + "I", data, pos + 20)[0]
            yield data[pos + 28 : pos + 28 + caplen]
        pos += length


def decode(frame):
    """Return (source, destination, protocol, port or type, payload) or None."""
    if frame[12:14] == b"\x08\x00":
        ip = frame[14:]
    else:  # pktmon keeps raw 802.11 headers on Wi-Fi: find the IPv4 LLC/SNAP
        start = frame.find(b"\xaa\xaa\x03\x00\x00\x00\x08\x00", 0, 48)
        if start < 0:
            return None
        ip = frame[start + 8 :]
    if len(ip) < 20:
        return None
    ihl, proto = (ip[0] & 15) * 4, ip[9]
    src, dst = socket.inet_ntoa(ip[12:16]), socket.inet_ntoa(ip[16:20])
    body = ip[ihl : struct.unpack_from("!H", ip, 2)[0] or None]
    if proto == 1:
        return src, dst, "ICMP", body[0], b""
    if proto == 17:
        return src, dst, "UDP", struct.unpack_from("!H", body, 2)[0], body[8:]
    if proto == 6:
        flags = body[13]
        name = "TCP-SYN" if flags & 0x12 == 0x02 else "TCP"
        return src, dst, name, struct.unpack_from("!H", body, 2)[0], body[(body[12] >> 4) * 4 :]
    return src, dst, f"IP-{proto}", 0, b""


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    only = sys.argv[2] if len(sys.argv) > 2 else None
    seen = collections.Counter()
    total = 0
    for frame in packets(sys.argv[1]):
        total += 1
        packet = decode(frame)
        if packet is None or (only and packet[0] != only):
            continue
        src, dst, proto, port, payload = packet
        if proto == "TCP" and not payload:
            continue
        seen[src, dst, proto, port, payload[:120]] += 1
    for (src, dst, proto, port, payload), count in seen.items():
        text = "".join(chr(b) if 32 <= b < 127 else "." for b in payload)
        print(f"{count:4}x {src} -> {dst} {proto} {port}  {text}")
    print(f"{total} frames read, {len(seen)} distinct messages")


if __name__ == "__main__":
    main()
