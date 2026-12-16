"""Verify the locked SDK's retry contract over real loopback HTTP, without paid reads."""

import ipaddress
import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest
from mangrove_ai import MangroveAI, RateLimitError
from mangrove_ai._transport._retry import RetryConfig


@pytest.mark.parametrize(
    "code,expected_requests,expected_waits",
    [
        ("CALLER_LIMIT_REACHED", 1, []),
        ("RATE_LIMITED", 2, [(0, 3600)]),
    ],
)
def test_installed_sdk_distinguishes_daily_cap_from_transient_limit(
    monkeypatch, code, expected_requests, expected_waits,
):
    connect = socket.socket.connect
    resolve = socket.getaddrinfo

    def local_connect(connection, address):
        if isinstance(address, tuple):
            assert ipaddress.ip_address(address[0]).is_loopback, "External connection denied"
        return connect(connection, address)

    def local_resolve(host, *args, **kwargs):
        assert ipaddress.ip_address(host).is_loopback, "External resolution denied"
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(socket, "getaddrinfo", local_resolve)
    requests = []
    waits = []
    monkeypatch.setattr(
        RetryConfig, "wait", lambda self, attempt, retry_after: waits.append((attempt, retry_after)),
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = json.dumps({
                "code": code, "message": "Synthetic limit", "retry_after": 3600,
            }).encode()
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with MangroveAI(
            api_key="synthetic-local-api-key",
            base_url=f"http://127.0.0.1:{server.server_port}/api/v1",
            load_dotenv=False,
            auto_auth=False,
            max_retries=1,
            httpx_client=httpx.Client(trust_env=False),
        ) as sdk:
            with pytest.raises(RateLimitError) as error:
                sdk.social.get_sentiment("synthetic-topic")
        assert error.value.code == code
        assert error.value.retry_after == 3600
        assert requests == ["/api/v1/social/sentiment/synthetic-topic?hours_back=24"] * expected_requests
        assert waits == expected_waits
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
