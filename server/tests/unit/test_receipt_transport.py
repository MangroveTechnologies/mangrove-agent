"""Real loopback trickling HTTP fixtures; never external services or real keys."""
import json
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import httpx
import pytest
from src.custody import receipt_transport as transport


@contextmanager
def responder(accounting_mode=None):
    stop = threading.Event()
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append(self.path)
            assert self.headers['SIGN-IN-WITH-X'] == 'c3ludGhldGlj'
            try:
                if accounting_mode == 'slow':
                    for byte in b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}':
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        if stop.wait(.03):
                            return
                    return
                self.send_response(302 if accounting_mode == 'redirect' else 200)
                if accounting_mode == 'redirect':
                    self.send_header('Location', 'https://untrusted.invalid/')
                if accounting_mode == 'encoded':
                    self.send_header('Content-Encoding', 'gzip')
                size = transport.MAX_ACCOUNTING_RESPONSE_BYTES + 1 if accounting_mode == 'oversize' else 20000
                body = json.dumps({'accounting_receipt': {'padding': 'x' * size}}).encode()
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers.get('Content-Length', 0)))
            try:
                if self.path == '/slow-headers':
                    # Progress every 30ms, so inactivity timeouts alone do not
                    # bound the duration of receiving the complete response.
                    for byte in b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}':
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        if stop.wait(.03):
                            return
                    return
                status = 409 if self.path == '/conflict' else 302 if self.path == '/redirect' else 200
                self.send_response(status)
                if self.path == '/redirect':
                    self.send_header('Location', '/ok')
                if self.path == '/encoded':
                    self.send_header('Content-Encoding', 'gzip')
                body = b'x' * (transport.MAX_RESPONSE_BYTES + 1) if self.path.startswith('/oversize') else b'{"status":"recorded"}'
                if self.path != '/oversize-stream':
                    self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                if self.path == '/slow-body':
                    for byte in body:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        if stop.wait(.08):
                            return
                else:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.01), daemon=True)
    thread.start()
    try:
        yield 'http://127.0.0.1:' + str(server.server_port), calls
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


@pytest.mark.parametrize('path', ['/slow-headers', '/slow-body'])
def test_absolute_deadline_kills_trickling_http_helper(path):
    with responder() as (url, calls):
        started = time.monotonic()
        with pytest.raises(httpx.TimeoutException):
            transport.post_json(url + path, {'public': 'synthetic'}, timeout_seconds=.65)
        elapsed = time.monotonic() - started
        assert calls == [path]  # The real child reached the server before timeout.
        assert .5 <= elapsed < 1.6


@pytest.mark.parametrize('path', ['/oversize', '/oversize-stream', '/encoded'])
def test_unbounded_or_compressed_acknowledgment_is_refused(path):
    with responder() as (url, calls):
        with pytest.raises(httpx.HTTPError, match='refused'):
            transport.post_json(url + path, {}, timeout_seconds=3)
        assert calls == [path]


def test_preserves_signed_non_success_response_and_never_follows_redirects(monkeypatch):
    monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('ALL_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('NO_PROXY', '')
    with responder() as (url, calls):
        response = transport.post_json(url + '/conflict', {}, timeout_seconds=3)
        assert response.status_code == 409 and response.json() == {'status': 'recorded'}
        assert transport.post_json(url + '/redirect', {}, timeout_seconds=3).status_code == 302
        assert calls == ['/conflict', '/redirect']


def test_hanging_helper_is_killed_reaped_and_receives_only_public_stdin(monkeypatch):
    process = Mock()
    process.communicate.side_effect = subprocess.TimeoutExpired('fixed-helper', .1)
    factory = Mock(return_value=process)
    monkeypatch.setattr(transport.subprocess, 'Popen', factory)
    monkeypatch.setenv('PRIVATE_WALLET_SECRET', 'never-in-child-environment')
    with pytest.raises(httpx.TimeoutException):
        transport.post_json('http://127.0.0.1:1/receipts', {'signature': 'public-proof'}, timeout_seconds=.1)
    argv = factory.call_args.args[0]
    assert argv[1] == '-I' and argv[2].endswith('/scripts/custody-receipt-http.py')
    assert 'public-proof' not in repr(argv)
    assert set(factory.call_args.kwargs['env']) == {'PATH', 'LC_ALL'}
    assert factory.call_args.kwargs['close_fds'] is True
    assert factory.call_args.kwargs['cwd'] == '/'
    assert json.loads(process.communicate.call_args.args[0])['envelope'] == {'signature': 'public-proof'}
    process.kill.assert_called_once()
    process.wait.assert_called_once_with(timeout=1)
    process.stdin.close.assert_called_once()
    process.stdout.close.assert_called_once()


@pytest.mark.parametrize('url', ['https://user:password@example.com/events', 'http://example.com/events', 'file:///tmp/receipt'])
def test_invalid_destination_never_starts_helper(monkeypatch, url):
    launch = Mock(side_effect=AssertionError('No child for invalid destination'))
    monkeypatch.setattr(transport.subprocess, 'Popen', launch)
    with pytest.raises(ValueError):
        transport.post_json(url, {}, 3)
    launch.assert_not_called()


@pytest.mark.parametrize('suffix', ['', '&recovery=1'])
def test_accounting_get_reads_large_receipt_without_environment_auth(monkeypatch, suffix):
    monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('ALL_PROXY', 'http://127.0.0.1:1')
    with responder() as (origin, calls):
        path = '/api/v1/x402/channel-status?challenge=' + 'a' * 64 + suffix
        response = transport.get_accounting(origin + path, 'c3ludGhldGlj', 3)
        assert response.status_code == 200
        assert len(response.json()['accounting_receipt']['padding']) == 20000
        assert calls == [path]


@pytest.mark.parametrize('mode', ['oversize', 'encoded'])
def test_accounting_get_refuses_unbounded_or_encoded_response(mode):
    with responder(mode) as (origin, calls):
        with pytest.raises(httpx.HTTPError):
            transport.get_accounting(origin + '/api/v1/x402/channel-status?challenge=' + 'a' * 64,
                                     'c3ludGhldGlj', 3)
        assert len(calls) == 1


def test_accounting_get_has_absolute_deadline_and_no_redirect_following():
    path = '/api/v1/x402/channel-status?challenge=' + 'a' * 64
    with responder('slow') as (origin, calls):
        started = time.monotonic()
        with pytest.raises(httpx.TimeoutException):
            transport.get_accounting(origin + path, 'c3ludGhldGlj', .65)
        assert time.monotonic() - started < 1.6
        assert calls == [path]
    with responder('redirect') as (origin, calls):
        assert transport.get_accounting(origin + path, 'c3ludGhldGlj', 3).status_code == 302
        assert calls == [path]


@pytest.mark.parametrize('path,identity', [
    ('/api/v1/x402/channel-deposit?challenge=' + 'a' * 64, 'abc'),
    ('/api/v1/x402/channel-status?challenge=' + 'a' * 64 + '&challenge=' + 'b' * 64, 'abc'),
    ('/api/v1/x402/channel-status?challenge=' + 'a' * 64, 'abc\r\nX-Header: bad'),
])
def test_accounting_get_cannot_be_repurposed_for_payments_or_header_injection(monkeypatch, path, identity):
    launch = Mock(side_effect=AssertionError('Invalid request must not launch'))
    monkeypatch.setattr(transport.subprocess, 'Popen', launch)
    with pytest.raises(ValueError):
        transport.get_accounting('http://127.0.0.1' + path, identity, 3)
    launch.assert_not_called()


@pytest.mark.parametrize('timeout', [True, False, 0, -1, 31, float('inf'), float('nan'), '3'])
def test_invalid_deadline_never_launches_child(monkeypatch, timeout):
    launch = Mock(side_effect=AssertionError('Invalid deadline must not launch'))
    monkeypatch.setattr(transport.subprocess, 'Popen', launch)
    with pytest.raises(ValueError, match='timeout'):
        transport.post_json('https://approvals.example/receipts', {}, timeout)
    launch.assert_not_called()


def test_oversized_request_never_launches_child(monkeypatch):
    launch = Mock(side_effect=AssertionError('Oversized request must not launch'))
    monkeypatch.setattr(transport.subprocess, 'Popen', launch)
    with pytest.raises(ValueError, match='size limit'):
        transport.post_json('https://approvals.example/receipts', {'padding': 'x' * transport.MAX_REQUEST_BYTES}, 3)
    launch.assert_not_called()


@pytest.mark.parametrize('output', [
    b'not-json', b'[]', b'{"status_code":true,"body":"e30="}',
    b'{"status_code":600,"body":"e30="}', b'{"status_code":200,"body":"!!!"}',
    b'{"status_code":200,"body":"e30=","unexpected":"private"}',
])
def test_malformed_helper_response_is_sanitized_and_pipes_closed(monkeypatch, output):
    process = Mock(returncode=0)
    process.communicate.return_value = (output, None)
    monkeypatch.setattr(transport.subprocess, 'Popen', Mock(return_value=process))
    with pytest.raises(httpx.HTTPError, match='^Custody acknowledgment response refused$'):
        transport.post_json('https://approvals.example/receipts', {}, 3)
    process.stdin.close.assert_called_once()
    process.stdout.close.assert_called_once()


def test_helper_imports_no_wallet_or_application_config_and_sanitizes_errors():
    import sys
    program = '''import importlib.abc,runpy,sys
blocked=[]
class RefusePrivateState(importlib.abc.MetaPathFinder):
 def find_spec(self,fullname,path=None,target=None):
  if fullname.startswith(('src.config','src.services','src.shared.crypto')):
   blocked.append(fullname)
   raise AssertionError('Helper must not load private application state')
sys.meta_path.insert(0,RefusePrivateState())
runpy.run_path(sys.argv[1],run_name='__main__')
assert not blocked, blocked
assert not any(name.startswith(('src.config','src.services','src.shared.crypto')) for name in sys.modules)
'''
    result = subprocess.run([sys.executable, '-I', '-c', program, str(transport._HELPER)],
                            input=b'{"private":"never-echo-this"}', capture_output=True, timeout=5)
    assert result.returncode == 0
    assert result.stderr == b''
    assert json.loads(result.stdout) == {'error': 'response_refused'}
    assert b'never-echo-this' not in result.stdout


@pytest.mark.parametrize('suffix', ['&recovery=0', '&recovery=2', '&recovery=1&recovery=1',
    '&recovery=1&extra=1', '&recovery=%31', '&recovery=1#fragment'])
def test_recovery_query_remains_exact(monkeypatch, suffix):
    launch = Mock(side_effect=AssertionError('Invalid request must not launch'))
    monkeypatch.setattr(transport.subprocess, 'Popen', launch)
    with pytest.raises(ValueError):
        transport.get_accounting('http://127.0.0.1/api/v1/x402/channel-status?challenge=' + 'a'*64 + suffix, 'abc', 3)
    launch.assert_not_called()
