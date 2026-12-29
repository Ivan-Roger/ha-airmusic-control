"""Proxy tests: a fake radio behind tools/proxy.py, both on loopback."""

import importlib.util
import pathlib
import socket
import threading

spec = importlib.util.spec_from_file_location(
    "airmusic_proxy", pathlib.Path(__file__).parent.parent / "tools/proxy.py"
)
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)

BODY = b"<menu><IP>127.0.0.2</IP><MAC>aabbcc</MAC></menu>"


def _fake_radio(sock):
    conn, _ = sock.accept()
    with conn:
        conn.recv(4096)
        conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(BODY), BODY))


def test_forwards_rewrites_and_redacts(tmp_path):
    radio = socket.socket()
    radio.bind(("127.0.0.2", 0))
    radio.listen()
    port = radio.getsockname()[1]
    threading.Thread(target=_fake_radio, args=(radio,), daemon=True).start()
    server = proxy.Server("127.0.0.1", port, "127.0.0.2")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log_path = tmp_path / "p.log"
    with open(log_path, "w") as proxy._log_file:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as app:
            app.sendall(b"GET /GetSystemInfo HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            reply = proxy.read_message(app, is_response=True)
    server.shutdown()
    server.server_close()
    radio.close()
    head, _, body = reply.partition(b"\r\n\r\n")
    assert b"<IP>127.0.0.1</IP>" in body
    assert b"Content-Length: %d" % len(body) in head
    logged = log_path.read_text()
    assert "/GetSystemInfo" in logged and "aabbcc" not in logged


def test_advertisement_round_trip():
    packet = proxy.advertisement("Proxy X_SCMX", b"\x0cpath=/MX.xml", "127.0.0.1")
    records = proxy.parse_dns(packet)[1]
    assert [r[1] for r in records] == [proxy.PTR, proxy.SRV, proxy.TXT, proxy.A]
    pointer = proxy.decode_name(packet, records[0][2])[0]
    assert pointer == f"Proxy X_SCMX.{proxy.SERVICE}"
