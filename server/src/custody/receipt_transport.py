"""Hard-deadline HTTP acknowledgment transport in a disposable protected process.

Only a public signed envelope crosses stdin. The helper imports no wallet or
application configuration. Killing and reaping it bounds DNS, TLS, slow headers,
and a trickling response, including platform resolvers that ignore cancellation.
"""
from __future__ import annotations

import base64
import binascii
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

MAX_RESPONSE_BYTES = 16 * 1024
MAX_REQUEST_BYTES = 16 * 1024
_HELPER = Path(__file__).resolve().parents[3] / 'scripts/custody-receipt-http.py'


def _validate(url, envelope, timeout_seconds):
    if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 30):
        raise ValueError('Invalid custody acknowledgment timeout')
    parsed = urlsplit(url)
    if (not isinstance(envelope, dict) or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.scheme not in {'https', 'http'}
            or (parsed.scheme == 'http' and parsed.hostname not in {'127.0.0.1', 'localhost', '::1'})):
        raise ValueError('Invalid custody acknowledgment destination')


def post_json(url: str, envelope: dict, timeout_seconds: float) -> httpx.Response:
    """Return a bounded response, preserving signed non-2xx acknowledgments."""
    _validate(url, envelope, timeout_seconds)
    payload = json.dumps({'url': url, 'envelope': envelope, 'timeout_seconds': timeout_seconds},
                         separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode('ascii')
    if len(payload) > MAX_REQUEST_BYTES:
        raise ValueError('Custody receipt request exceeds size limit')
    deadline = time.monotonic() + timeout_seconds
    try:
        process = subprocess.Popen([sys.executable, '-I', str(_HELPER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, cwd='/', env={'PATH': os.defpath, 'LC_ALL': 'C'},
                                   close_fds=True, start_new_session=True)
    except OSError:
        raise httpx.TransportError('Custody acknowledgment helper unavailable') from None
    try:
        try:
            output, _ = process.communicate(payload, timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except ProcessLookupError:
                pass  # It exited between the deadline and termination.
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                raise httpx.TimeoutException('Custody acknowledgment helper did not stop') from None
            raise httpx.TimeoutException('Custody acknowledgment deadline exceeded') from None
        if process.returncode != 0 or len(output) > MAX_RESPONSE_BYTES * 2:
            raise httpx.HTTPError('Custody acknowledgment helper failed')
        try:
            result = json.loads(output)
            if result.get('error') == 'timeout':
                raise httpx.TimeoutException('Custody acknowledgment deadline exceeded')
            if set(result) != {'status_code', 'body'} or type(result['status_code']) is not int:
                raise ValueError
            if not 100 <= result['status_code'] <= 599:
                raise ValueError
            body = base64.b64decode(result['body'], validate=True)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError
        except (ValueError, TypeError, AttributeError, binascii.Error):
            raise httpx.HTTPError('Custody acknowledgment response refused') from None
        return httpx.Response(result['status_code'], content=body, request=httpx.Request('POST', url))
    finally:
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                pipe.close()


def _fetch(url, envelope, timeout_seconds):
    _validate(url, envelope, timeout_seconds)
    with httpx.Client(timeout=httpx.Timeout(timeout_seconds), trust_env=False, follow_redirects=False) as client:
        with client.stream('POST', url, json=envelope, headers={'Accept-Encoding': 'identity'}) as response:
            # Refuse decompression before it can allocate an unbounded result.
            if response.headers.get('content-encoding', 'identity').lower() not in {'', 'identity'}:
                raise ValueError('Encoded acknowledgment refused')
            length = response.headers.get('content-length')
            if length is not None and not 0 <= int(length) <= MAX_RESPONSE_BYTES:
                raise ValueError('Acknowledgment exceeds size limit')
            body = bytearray()
            for chunk in response.iter_raw(chunk_size=4096):
                if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ValueError('Acknowledgment exceeds size limit')
                body.extend(chunk)
            return {'status_code': response.status_code, 'body': base64.b64encode(body).decode('ascii')}


def child_main():
    """Fixed helper protocol; never emit raw exceptions, headers or credentials."""
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES:
            raise ValueError('Request exceeds size limit')
        request = json.loads(raw)
        if set(request) != {'url', 'envelope', 'timeout_seconds'}:
            raise ValueError('Invalid helper request')
        result = _fetch(**request)
    except httpx.TimeoutException:
        result = {'error': 'timeout'}
    except Exception:  # noqa: BLE001 -- no remote content or private process context may escape
        result = {'error': 'response_refused'}
    sys.stdout.write(json.dumps(result, separators=(',', ':'), ensure_ascii=True))
