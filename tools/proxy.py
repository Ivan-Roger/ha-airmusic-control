#!/usr/bin/env python3
"""Logging reverse proxy for an AirMusic radio. Standard library only.

    python proxy.py <radio-ip> [--listen <this-pc-lan-ip>]

The proxy advertises itself over Bonjour (mDNS), which is how the AirMusic app
finds radios, as a copy of the radio named "Proxy ...". Every request and reply
is shown on screen and appended, in full, to airmusic-proxy.log.

While it runs, type a note ("pressed power off") and press Enter to write it
into the log, so requests can be matched with what you did in the app.
"""

from __future__ import annotations

import argparse
import re
import socket
import socketserver
import struct
import threading
import time

PORTS = "80,8080,52525"
MDNS_GROUP, MDNS_PORT = "224.0.0.251", 5353
SERVICE = "_http._tcp.local"
A, PTR, TXT, SRV = 1, 12, 16, 33
SECRETS = re.compile(r"<(MAC|SSID|mx_secret)>.*?</\1>", re.S)

_log_lock = threading.Lock()
_log_file = None


def log(summary: str, detail: str = "") -> None:
    stamp = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
    with _log_lock:
        print(f"{stamp} {summary}", flush=True)
        if _log_file:
            _log_file.write(f"\n=== {stamp} {summary}\n")
            if detail:
                _log_file.write(SECRETS.sub(r"<\1>redacted</\1>", detail) + "\n")
            _log_file.flush()


def read_message(sock: socket.socket, is_response: bool) -> bytes:
    """Read one HTTP message (head plus body) as raw bytes."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(65536)
        if not chunk:
            return data
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    match = re.search(rb"(?im)^content-length:\s*(\d+)", head)
    if match:
        length = int(match.group(1))
    else:
        # A request without a length has no body; a reply then ends on close.
        length = None if is_response else len(body)
    while length is None or len(body) < length:
        chunk = sock.recv(65536)
        if not chunk:
            break
        body += chunk
    return head + b"\r\n\r\n" + body


def replace_address(message: bytes, old: str, new: str) -> bytes:
    """Swap one IP for another in a message, keeping Content-Length correct."""
    head, sep, body = message.partition(b"\r\n\r\n")
    pattern = re.compile(rb"(?<![\d.])" + re.escape(old.encode()) + rb"(?![\d.])")
    head = pattern.sub(new.encode(), head)
    is_binary = re.search(rb"(?im)^content-type:\s*(image|audio)/", head)
    if not is_binary:
        body = pattern.sub(new.encode(), body)
        head = re.sub(
            rb"(?im)^(content-length:\s*)\d+",
            lambda m: m.group(1) + str(len(body)).encode(),
            head,
        )
    return head + sep + body


def printable(message: bytes) -> str:
    head, sep, body = message.partition(b"\r\n\r\n")
    if re.search(rb"(?im)^content-type:\s*(image|audio)/", head):
        body = f"<{len(body)} bytes of binary data>".encode()
    return (head + sep + body).decode("utf-8", errors="replace")


class Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        client = self.client_address[0]
        port = server.server_address[1]
        self.request.settimeout(20)
        try:
            request = read_message(self.request, is_response=False)
        except OSError as err:
            log(f"{client} :{port} connected, no request ({err})")
            return
        if not request:
            log(f"{client} :{port} connected and closed without sending anything")
            return
        line = request.split(b"\r\n", 1)[0].decode(errors="replace")

        started = time.monotonic()
        try:
            with socket.create_connection((server.radio, port), timeout=20) as radio:
                radio.sendall(replace_address(request, server.listen, server.radio))
                response = read_message(radio, is_response=True)
        except OSError as err:
            log(f"{client} :{port} {line}  -> radio error: {err}", printable(request))
            self.request.sendall(b"HTTP/1.0 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            return
        took = time.monotonic() - started

        body = response.partition(b"\r\n\r\n")[2]
        preview = printable(response).partition("\r\n\r\n")[2].replace("\n", " ")
        if len(preview) > 120:
            preview = preview[:120] + "..."
        log(
            f"{client} :{port} {line}  [{took:.2f}s {len(body)}B] {SECRETS.sub('', preview)}",
            f"--- request\n{printable(request)}\n--- response\n{printable(response)}",
        )
        try:
            self.request.sendall(replace_address(response, server.radio, server.listen))
        except OSError as err:
            log(f"{client} :{port} app went away before the reply: {err}")


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, listen: str, port: int, radio: str) -> None:
        self.listen, self.radio = listen, radio
        super().__init__((listen, port), Handler)


def encode_name(name: str) -> bytes:
    labels = (label.encode() for label in name.split("."))
    return b"".join(bytes([len(label)]) + label for label in labels) + b"\0"


def decode_name(data: bytes, pos: int) -> tuple[str, int]:
    """Read a (possibly compressed) DNS name; return it and the next offset."""
    labels, end = [], None
    for _ in range(64):
        length = data[pos]
        if not length:
            break
        if length >= 0xC0:
            end = end or pos + 2
            pos = struct.unpack_from("!H", data, pos)[0] & 0x3FFF
            continue
        labels.append(data[pos + 1 : pos + 1 + length].decode(errors="replace"))
        pos += 1 + length
    return ".".join(labels), end or pos + 1


def parse_dns(data: bytes) -> tuple[list, list]:
    """Return ([(name, type)] questions, [(name, type, offset, length)] records)."""
    counts = struct.unpack_from("!4H", data, 4)
    pos, questions, records = 12, [], []
    for _ in range(counts[0]):
        name, pos = decode_name(data, pos)
        questions.append((name, struct.unpack_from("!H", data, pos)[0]))
        pos += 4
    for _ in range(sum(counts[1:])):
        name, pos = decode_name(data, pos)
        kind, _cls, _ttl, length = struct.unpack_from("!HHIH", data, pos)
        records.append((name, kind, pos + 10, length))
        pos += 10 + length
    return questions, records


def radio_record(listen: str, radio: str) -> tuple[str, bytes] | None:
    """Ask the radio for its Bonjour service: (instance name, TXT data)."""
    query = struct.pack("!6H", 0, 0, 1, 0, 0, 0) + encode_name(SERVICE)
    query += struct.pack("!2H", PTR, 0x8001)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((listen, 0))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(listen))
        sock.settimeout(2)
        for target in (radio, MDNS_GROUP, radio):
            sock.sendto(query, (target, MDNS_PORT))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    data, addr = sock.recvfrom(4096)
                except OSError:
                    break
                if addr[0] != radio:
                    continue
                for name, kind, pos, length in parse_dns(data)[1]:
                    if kind == TXT and name.endswith(SERVICE):
                        return name[: -len(SERVICE) - 1], data[pos : pos + length]
    return None


def advertisement(instance: str, txt: bytes, listen: str, port: int = 80) -> bytes:
    """mDNS response announcing the proxy as an _http._tcp service."""
    service = f"{instance}.{SERVICE}"
    host = f"{instance.replace(' ', '-')}.local"

    def record(name: str, kind: int, data: bytes, unique: bool = True) -> bytes:
        cls = 0x8001 if unique else 1
        return encode_name(name) + struct.pack("!HHIH", kind, cls, 120, len(data)) + data

    return (
        struct.pack("!6H", 0, 0x8400, 0, 1, 0, 3)
        + record(SERVICE, PTR, encode_name(service), unique=False)
        + record(service, SRV, struct.pack("!3H", 0, 0, port) + encode_name(host))
        + record(service, TXT, txt)
        + record(host, A, socket.inet_aton(listen))
    )


def mdns(listen: str, radio: str) -> None:
    """Advertise the proxy and log the searches other devices make."""
    while (found := radio_record(listen, radio)) is None:
        log("The radio didn't answer the Bonjour query (is it switched on?); retrying")
        time.sleep(10)
    original, txt = found
    # Keep the suffix (the app looks for "..._SCMX"), change the visible start.
    instance = "Proxy " + original.removeprefix("Radio ")
    reply = advertisement(instance, txt, listen)
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", MDNS_PORT))
        group = struct.pack("4s4s", socket.inet_aton(MDNS_GROUP), socket.inet_aton(listen))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(listen))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
    except OSError as err:
        log(f"Bonjour advertising disabled: {err}")
        return
    log(f"Advertising '{instance}' (copy of '{original}')")
    sock.settimeout(5)
    announced, logged = 0.0, {}
    while True:
        now = time.monotonic()
        if now - announced > 15:
            sock.sendto(reply, (MDNS_GROUP, MDNS_PORT))
            announced = now
        try:
            data, addr = sock.recvfrom(4096)
            if len(data) < 12 or data[2] & 0x80:  # a response, not a query
                continue
            names = [name for name, _ in parse_dns(data)[0]]
        except (OSError, IndexError, struct.error):
            continue
        if not any(n == SERVICE or n.startswith(instance) for n in names):
            continue
        if addr[0] not in (listen, radio) and now - logged.get(addr[0], -30) > 30:
            logged[addr[0]] = now
            log(f"{addr[0]} is searching for {SERVICE}")
        sock.sendto(reply, (MDNS_GROUP, MDNS_PORT))
        if addr[1] != MDNS_PORT:  # one-shot resolver: also answer it directly
            sock.sendto(data[:2] + reply[2:], addr)


def main() -> None:
    global _log_file
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("radio", help="IP address of the radio")
    parser.add_argument("--listen", help="this computer's IP on the same network")
    parser.add_argument("--ports", default=PORTS, help=f"ports to forward (default {PORTS})")
    parser.add_argument("--log", default="airmusic-proxy.log")
    parser.add_argument("--no-discovery", action="store_true", help="don't advertise over Bonjour")
    args = parser.parse_args()

    listen = args.listen
    if not listen:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((args.radio, 80))  # no packet is sent
            listen = probe.getsockname()[0]

    _log_file = open(args.log, "a", encoding="utf-8")
    servers = []
    for port in (int(p) for p in args.ports.split(",")):
        try:
            server = Server(listen, port, args.radio)
        except OSError as err:
            log(f"Cannot listen on {listen}:{port}: {err}")
            continue
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        log(f"Forwarding {listen}:{port} -> {args.radio}:{port}")
    if not servers:
        raise SystemExit("No port could be opened.")
    if not args.no_discovery:
        threading.Thread(target=mdns, args=(listen, args.radio), daemon=True).start()
    log(f"Ready. Logging to {args.log}. Type a note + Enter to mark the log; Ctrl+C stops.")
    try:
        while True:
            try:
                note = input()
            except EOFError:
                threading.Event().wait()
            if note.strip():
                log(f"NOTE: {note.strip()}")
    except KeyboardInterrupt:
        log("Stopped.")


if __name__ == "__main__":
    main()
