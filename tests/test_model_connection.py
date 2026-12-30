"""Model calls over a connection that drops, as it does when the Mac sleeps."""

import json
import socket
import ssl
import subprocess
import threading

import pytest

from snoopy.understand import provider
from snoopy.understand.provider import ModelError, OpenAIProvider

_BODY = json.dumps({"output": []}).encode()
_REPLY = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n"
          % len(_BODY)) + _BODY


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """Start an HTTPS server that sends each of `replies` to one connection
    and closes it. Returns how many connections it has had, as a list."""
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-keyout", key, "-out", cert],
                   check=True, capture_output=True)
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert, key)
    monkeypatch.setattr(ssl, "_create_default_https_context", ssl._create_unverified_context)
    monkeypatch.setattr(provider.time, "sleep", lambda s: None)
    listener = socket.create_server(("127.0.0.1", 0))
    monkeypatch.setattr(provider, "_URL", f"https://127.0.0.1:{listener.getsockname()[1]}/")
    seen: list[int] = []

    def start(*replies: bytes) -> list[int]:
        def run():
            for reply in replies:
                raw, _ = listener.accept()
                with server_tls.wrap_socket(raw, server_side=True) as conn:
                    data = b""
                    while b"\r\n\r\n{}" not in data:
                        data += conn.recv(65536)
                    seen.append(1)
                    conn.sendall(reply)
        threading.Thread(target=run, daemon=True).start()
        return seen

    yield start
    listener.close()


def _post():
    return OpenAIProvider(api_key="k", model="gpt-6-luna", timeout_s=10)._post({})


def test_asks_a_quiet_server_if_it_is_still_there(serve, monkeypatch):
    """Without this, a call that was waiting when the Mac slept waits out the
    whole timeout for a reply that can't come."""
    options = {}
    read = ssl.SSLSocket.recv_into

    def spy(sock, *args, **kwargs):
        if sock.server_side is False:
            tcp = socket.IPPROTO_TCP
            options.update(
                on=sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0,
                after=sock.getsockopt(tcp, socket.TCP_KEEPALIVE),
                every=sock.getsockopt(tcp, socket.TCP_KEEPINTVL),
                probes=sock.getsockopt(tcp, socket.TCP_KEEPCNT),
                sending=sock.getsockopt(tcp, 0x80))
        return read(sock, *args, **kwargs)

    monkeypatch.setattr(ssl.SSLSocket, "recv_into", spy)
    serve(_REPLY)
    assert _post() == {"output": []}
    assert options["on"]
    assert options["after"] + options["every"] * options["probes"] == 30
    assert options["sending"] == 30


@pytest.mark.parametrize("dropped", [b"", _REPLY[:-4]], ids=["no reply", "half a reply"])
def test_asks_again_when_the_connection_drops(serve, dropped):
    seen = serve(dropped, _REPLY)
    assert _post() == {"output": []}
    assert len(seen) == 2


def test_a_connection_that_keeps_dropping_is_a_model_error(serve):
    seen = serve(b"", b"", b"")
    with pytest.raises(ModelError):
        _post()
    assert len(seen) == 3
