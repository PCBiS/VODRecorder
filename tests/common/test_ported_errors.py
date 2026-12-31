"""다운로드 오류 코드와 진단 문장 다루기."""
"""Safe error protocol, including actual native stderr; no provider requests."""
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest

import httpx

from live_recorder.downloads.errors import (
    ERROR_MESSAGES,
    NETWORK_CODES,
    ReplayFailure,
    classify_diagnostic,
    classify_exception,
    safe_code,
)

ROOT = Path(__file__).resolve().parents[2]


class ErrorTests(unittest.TestCase):
    def test_exception_codes_are_fixed(self):
        self.assertEqual(classify_exception(ReplayFailure('quality_changed')), 'quality_changed')
        self.assertEqual(classify_exception(TimeoutError()), 'network_timeout')
        self.assertEqual(classify_exception(FileNotFoundError()), 'storage_unavailable')
        self.assertEqual(classify_exception(ValueError('invalid_media')), 'invalid_media')
        self.assertEqual(safe_code('RAW_SECRET_URL'), 'engine_operation_failed')
        self.assertEqual(classify_exception(Exception('unclassified synthetic detail')), 'engine_operation_failed')
        self.assertNotIn('설정', ERROR_MESSAGES['engine_operation_failed'])

    def test_network_and_tls_classification(self):
        self.assertEqual(NETWORK_CODES, frozenset({'network_down', 'network_timeout'}))
        for exc in (
            httpx.ConnectError('failed'),
            httpx.ReadError('broken'),
            httpx.WriteError('broken'),
            httpx.CloseError('broken'),
            httpx.RemoteProtocolError('peer closed'),
            httpx.LocalProtocolError('protocol'),
            httpx.ProxyError('proxy down'),
            socket.gaierror(-2, 'name not known'),
            ConnectionResetError('reset'),
            ConnectionRefusedError('refused'),
        ):
            self.assertEqual(classify_exception(exc), 'network_down', type(exc).__name__)
        for exc in (
            httpx.ConnectTimeout('timeout'),
            httpx.ReadTimeout('timeout'),
            httpx.WriteTimeout('timeout'),
            httpx.PoolTimeout('timeout'),
            ssl.SSLError('The handshake operation timed out'),
        ):
            self.assertEqual(classify_exception(exc), 'network_timeout', type(exc).__name__)
        # HTTP 상태 응답은 네트워크 오류가 아니다
        req = httpx.Request('GET', 'https://example.invalid/')
        for status, expected in ((400, 'http_400'), (401, 'http_401'), (403, 'http_403'),
                                 (404, 'engine_operation_failed'), (503, 'engine_operation_failed')):
            err = httpx.HTTPStatusError('status', request=req, response=httpx.Response(status, request=req))
            self.assertEqual(classify_exception(err), expected, status)
        # TLS 통신·악수 도중 회선 끊김(EOF·Syscall·ZeroReturn)은 network_down
        for cause in (
            ssl.SSLEOFError('EOF occurred in violation of protocol'),
            ssl.SSLSyscallError('connection reset'),
            ssl.SSLZeroReturnError('TLS/SSL connection has been closed'),
            ssl.SSLError('[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol'),
        ):
            wrapped = httpx.ReadError('read failed')
            wrapped.__cause__ = cause
            self.assertEqual(classify_exception(wrapped), 'network_down', cause)
            self.assertEqual(classify_exception(cause), 'network_down', cause)
        # 인증서 검증 실패·규약/암호 불일치처럼 회선과 무관한 SSL 오류는 tls_error
        for cause in (
            ssl.SSLCertVerificationError(1, 'certificate verify failed'),
            ssl.SSLError('[SSL: WRONG_VERSION_NUMBER] wrong version number'),
        ):
            wrapped = httpx.ConnectError('connect failed')
            wrapped.__cause__ = cause
            self.assertEqual(classify_exception(wrapped), 'tls_error', cause)
            self.assertEqual(classify_exception(cause), 'tls_error', cause)
        # 예외 체인 없이 문장만 넘어온 경우도 구분한다
        self.assertEqual(classify_exception(httpx.ConnectError('certificate verify failed')), 'tls_error')
        self.assertEqual(classify_exception(httpx.ConnectError('[SSL: UNEXPECTED_EOF_WHILE_READING]')), 'network_down')
        self.assertEqual(classify_exception(httpx.ConnectError('TLS handshake timed out')), 'network_timeout')

    def test_native_diagnostic_classification(self):
        for message, code in [('Server returned 400 Bad Request', 'http_400'), ('HTTP error 401 Unauthorized', 'http_401'),
                              ('HTTP/1.1 403 Forbidden', 'http_403'), ('Connection timed out', 'network_timeout'),
                              ('TLS handshake timed out', 'network_timeout'),
                              ('certificate verify failed', 'tls_error'), ('SSL handshake failed', 'tls_error'),
                              ('SSL handshake failed: EOF occurred', 'network_down'),
                              ('TLS handshake failed: connection reset by peer', 'network_down'),
                              ('SSL: UNEXPECTED_EOF_WHILE_READING', 'network_down'),
                              ('Failed to resolve hostname example.invalid', 'network_down'),
                              ('Connection refused', 'network_down'),
                              ('Protocol https not on whitelist', 'protocol_denied'),
                              ('No space left on device', 'storage_unavailable')]:
            self.assertEqual(classify_diagnostic(message), code, message)
