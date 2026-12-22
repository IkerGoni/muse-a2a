#!/usr/bin/env python3
"""Optional lightweight stdlib MCP Streamable HTTP client for Muse A2A."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import ssl
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Protocol, TextIO
from urllib.parse import urlsplit

from core import digest, has_control_chars

CLIENT_NAME = 'muse-a2a-client'
CLIENT_VERSION = '0.2.0rc3'
USER_AGENT = f'{CLIENT_NAME}/{CLIENT_VERSION}'
MCP_PROTOCOL_VERSION = '2025-11-25'
SURROGATE_TRANSPORTS = ('env_proxy', 'transparent_egress')
ALLOWED_TOOLS = frozenset(
    {
        'inbox_list',
        'inbox_claim',
        'inbox_release',
        'inbox_reply',
        'send_message',
        'get_task',
    }
)

DEFAULT_TIMEOUT = 10.0
MIN_TIMEOUT = 0.1
MAX_TIMEOUT = 60.0
MAX_REQUEST_BYTES = 131072
DEFAULT_MAX_RESPONSE_BYTES = 1048576
MAX_RESPONSE_BYTES_LIMIT = 4194304
MAX_INPUT_FILE_BYTES = 131072
MAX_SESSION_ID_LEN = 256
_READ_CHUNK_SIZE = 16384

_ACTIVE_OPS_LOCK = threading.Lock()
_ACTIVE_OPS: set[tuple[str, str, str]] = set()
_DB_UMASK_LOCK = threading.Lock()

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_CONFIG = 3
EXIT_AUTH = 4
EXIT_TRANSPORT = 5
EXIT_PROTOCOL = 6
EXIT_TOOL_ERROR = 7
EXIT_CONFLICT = 8
EXIT_AMBIGUOUS = 9

_BEARER_RE = re.compile(r'(?i)\bBearer\s+\S+')
_AUTH_KV_RE = re.compile(r'(?i)\b(authorization)\s*[:=]\s*\S+')
_ENV_NAME_RE = re.compile(r'^[A-Z_][A-Z0-9_]{0,127}$')
_UNCONFIRMED_MID_RE = re.compile(r'Reconcile with peer using messageId\s+([A-Za-z0-9._-]+)')
_DNS_LABEL_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$')

_PREACCEPTANCE_TOOL_PREFIXES = (
    'Unknown destination',
    'Peer not configured',
    'Invalid parameters',
    'Local inbox accepts',
    'Local inbox text exceeds',
    'Local inbox subject exceeds',
    'Local inbox message limit',
    'Local inbox storage limit',
    'Peer rejected request',
    'Invalid subject',
    'Invalid text',
)


class ClientError(Exception):
    """Structured, sanitized error mapped to a stable CLI exit code."""

    def __init__(
        self,
        exit_code: int,
        error_code: str,
        message: str,
        *,
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.error_code = error_code
        self.message = message
        self.details: dict[str, object] = dict(details) if details is not None else {}

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            'ok': False,
            'error': {
                'code': self.error_code,
                'message': self.message,
                'exit_code': self.exit_code,
            },
        }
        if self.details:
            err = payload['error']
            assert isinstance(err, dict)
            err['details'] = self.details
        return payload


def _sanitize_text(
    text: str,
    *,
    redact: Sequence[str] = (),
    max_len: int = 240,
) -> str:
    cleaned = text
    for secret in redact:
        if secret:
            cleaned = cleaned.replace(secret, '[REDACTED]')
    cleaned = _BEARER_RE.sub('Bearer [REDACTED]', cleaned)
    cleaned = _AUTH_KV_RE.sub(r'\1: [REDACTED]', cleaned)
    cleaned = ''.join(' ' if (ord(ch) < 0x20 or ord(ch) == 0x7F) else ch for ch in cleaned)
    cleaned = ' '.join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip() + '...'
    return cleaned


def _extract_bearer_value(req: urllib.request.Request) -> str:
    header = req.get_header('Authorization')
    if not header:
        return ''
    if header.lower().startswith('bearer '):
        return header[7:].strip()
    return header.strip()


def _is_dns_hostname(hostname: str) -> bool:
    if not hostname or len(hostname) > 253:
        return False
    host = hostname[:-1] if hostname.endswith('.') else hostname
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    lowered = host.lower()
    if lowered == 'localhost' or lowered.endswith('.localhost'):
        return False
    labels = host.split('.')
    if len(labels) < 2:
        return False
    return all(bool(_DNS_LABEL_RE.fullmatch(label)) for label in labels)


def validate_endpoint_url(url: str, *, auth_mode: str = 'token_file') -> str:
    """Validate an MCP endpoint URL according to the configured authentication mode."""
    if not isinstance(url, str) or not url:
        raise ClientError(EXIT_CONFIG, 'invalid_endpoint', 'Endpoint URL is required')
    if has_control_chars(url) or any(ch.isspace() for ch in url):
        raise ClientError(
            EXIT_CONFIG,
            'invalid_endpoint',
            'Endpoint URL must not contain whitespace or control characters',
        )
    parsed = urlsplit(url)
    try:
        port = parsed.port
    except ValueError:
        raise ClientError(EXIT_CONFIG, 'invalid_endpoint', 'Invalid endpoint port') from None
    if not parsed.hostname:
        raise ClientError(EXIT_CONFIG, 'invalid_endpoint', 'Endpoint hostname is required')
    if parsed.username or parsed.password:
        raise ClientError(
            EXIT_CONFIG,
            'invalid_endpoint',
            'Endpoint URL must not embed credentials',
        )
    if parsed.query or parsed.fragment or '?' in url or '#' in url:
        raise ClientError(
            EXIT_CONFIG,
            'invalid_endpoint',
            'Endpoint URL must not include a query string or fragment',
        )
    if '..' in parsed.path.split('/'):
        raise ClientError(
            EXIT_CONFIG,
            'invalid_endpoint',
            'Endpoint URL path must not contain traversal segments',
        )
    if auth_mode == 'surrogate':
        if parsed.scheme != 'https':
            raise ClientError(
                EXIT_CONFIG,
                'invalid_endpoint',
                'Surrogate connector mode requires an HTTPS endpoint',
            )
        if port not in (None, 443):
            raise ClientError(
                EXIT_CONFIG,
                'invalid_endpoint',
                'Surrogate connector mode requires HTTPS port 443',
            )
        if not _is_dns_hostname(parsed.hostname):
            raise ClientError(
                EXIT_CONFIG,
                'invalid_endpoint',
                'Surrogate connector mode requires a registered DNS hostname (no IP literals)',
            )
        return url
    if auth_mode == 'token_file':
        if parsed.scheme == 'https':
            return url
        if parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', '::1'):
            return url
        raise ClientError(
            EXIT_CONFIG,
            'invalid_endpoint',
            'Endpoint must use HTTPS or loopback HTTP (127.0.0.1 / ::1)',
        )
    raise ClientError(EXIT_CONFIG, 'invalid_auth_mode', 'Unsupported authentication mode')


def _validate_origin(origin: str) -> str:
    if not origin or has_control_chars(origin) or any(ch.isspace() for ch in origin):
        raise ClientError(EXIT_CONFIG, 'invalid_origin', 'Invalid Origin header value')
    parsed = urlsplit(origin)
    try:
        _ = parsed.port
    except ValueError:
        raise ClientError(EXIT_CONFIG, 'invalid_origin', 'Invalid Origin port') from None
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ('', '/')
        or not (
            parsed.scheme == 'https'
            or (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', '::1'))
        )
    ):
        raise ClientError(
            EXIT_CONFIG,
            'invalid_origin',
            'Origin must be an HTTPS origin or loopback HTTP origin',
        )
    return origin.rstrip('/')


def _read_private_regular_file(path: Path, label: str, *, max_bytes: int) -> bytes:
    try:
        st = os.lstat(path)
    except OSError:
        raise ClientError(
            EXIT_CONFIG,
            'invalid_file',
            f'Missing or unreadable {label}',
        ) from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ClientError(
            EXIT_CONFIG,
            'invalid_file',
            f'{label} must be a regular non-symlink file',
        )
    if st.st_nlink != 1:
        raise ClientError(
            EXIT_CONFIG,
            'invalid_file',
            f'{label} must not be hardlinked',
        )
    if st.st_uid != os.geteuid():
        raise ClientError(
            EXIT_CONFIG,
            'invalid_file',
            f'{label} must be owned by the current user',
        )
    if st.st_mode & 0o177:
        raise ClientError(
            EXIT_CONFIG,
            'insecure_permissions',
            f'{label} must have private 0600 or 0400 permissions',
        )
    if st.st_size > max_bytes:
        raise ClientError(
            EXIT_CONFIG,
            'file_too_large',
            f'{label} exceeds maximum allowed size',
        )
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise ClientError(
            EXIT_CONFIG,
            'invalid_file',
            f'Cannot open {label}',
        ) from None
    try:
        f_st = os.fstat(fd)
        if not stat.S_ISREG(f_st.st_mode) or f_st.st_nlink != 1 or f_st.st_uid != os.geteuid():
            raise ClientError(
                EXIT_CONFIG,
                'invalid_file',
                f'{label} changed during read',
            )
        if f_st.st_mode & 0o177:
            raise ClientError(
                EXIT_CONFIG,
                'insecure_permissions',
                f'{label} must have private 0600 or 0400 permissions',
            )
        chunks: list[bytes] = []
        total = 0
        with os.fdopen(fd, 'rb') as handle:
            fd = -1
            while True:
                block = handle.read(_READ_CHUNK_SIZE)
                if not block:
                    break
                total += len(block)
                if total > max_bytes:
                    raise ClientError(
                        EXIT_CONFIG,
                        'file_too_large',
                        f'{label} exceeds maximum allowed size',
                    )
                chunks.append(block)
        return b''.join(chunks)
    finally:
        if fd >= 0:
            os.close(fd)


def _extract_env_proxies(env: Mapping[str, str] | None) -> dict[str, str]:
    if env is None:
        return dict(urllib.request.getproxies_environment())
    proxies: dict[str, str] = {}
    entries: list[tuple[str, str, str]] = []
    for name, value in env.items():
        if len(name) > 5 and name[-6] == '_' and name[-5:].lower() == 'proxy':
            proxy_name = name[:-6].lower()
            entries.append((name, value, proxy_name))
            if value:
                proxies[proxy_name] = value
    if 'REQUEST_METHOD' in env:
        proxies.pop('http', None)
    for name, value, proxy_name in entries:
        if name[-6:] == '_proxy':
            if value:
                proxies[proxy_name] = value
            else:
                proxies.pop(proxy_name, None)
    return proxies


def _proxy_bypass_environment(host: str, proxies: Mapping[str, str]) -> bool:
    fn = getattr(urllib.request, 'proxy_bypass_environment', None)
    if not callable(fn):
        raise RuntimeError('urllib.request.proxy_bypass_environment unavailable')
    return bool(fn(host, proxies))


def resolve_https_proxy(
    url: str,
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, str]:
    """Determine whether an HTTPS proxy applies to url without exposing proxy details."""
    env_proxies = _extract_env_proxies(env)
    raw_https = env_proxies.get('https', '').strip()
    if not raw_https:
        return None, 'missing_https_proxy'
    parsed_proxy = urlsplit(raw_https)
    try:
        _ = parsed_proxy.port
    except ValueError:
        return None, 'invalid_https_proxy'
    if parsed_proxy.scheme not in ('http', 'https') or not parsed_proxy.hostname:
        return None, 'invalid_https_proxy'
    parsed_target = urlsplit(url)
    host = parsed_target.hostname or ''
    port = parsed_target.port if parsed_target.port is not None else 443
    hostport = f'{host}:{port}' if host else ''
    if env_proxies.get('no', '').strip() and (
        (hostport and _proxy_bypass_environment(hostport, env_proxies))
        or (host and _proxy_bypass_environment(host, env_proxies))
    ):
        return None, 'bypassed_by_no_proxy'
    if env is None and (
        (hostport and urllib.request.proxy_bypass(hostport))
        or (host and urllib.request.proxy_bypass(host))
    ):
        return None, 'bypassed_by_no_proxy'
    return raw_https, 'https_proxy_configured'


class RequestAuthorizer(Protocol):
    mode: str
    use_environment_proxy: bool

    def validate(self) -> None: ...

    def authorize_request(self, req: urllib.request.Request) -> None: ...

    def resolve_transport(self, endpoint: str) -> tuple[dict[str, str], dict[str, object]]: ...

    def describe(self) -> dict[str, object]: ...


class TokenFileAuthorizer:
    """Private local Bearer token file mode. Never uses environment proxies."""

    mode = 'token_file'
    use_environment_proxy = False

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _read_token(self) -> str:
        raw = _read_private_regular_file(self.path, 'token file', max_bytes=4096)
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            raise ClientError(
                EXIT_CONFIG,
                'invalid_token_file',
                'Token file must be valid UTF-8',
            ) from None
        lines = text.splitlines()
        if len(lines) != 1:
            raise ClientError(
                EXIT_CONFIG,
                'invalid_token_file',
                'Token file must contain exactly one token line',
            )
        token = lines[0].strip()
        if not token or has_control_chars(token) or any(ch.isspace() for ch in token):
            raise ClientError(
                EXIT_CONFIG,
                'invalid_token_file',
                'Token file contains an empty or invalid token',
            )
        return token

    def validate(self) -> None:
        _ = self._read_token()

    def authorize_request(self, req: urllib.request.Request) -> None:
        token = self._read_token()
        req.add_unredirected_header('Authorization', f'Bearer {token}')

    def resolve_transport(self, endpoint: str) -> tuple[dict[str, str], dict[str, object]]:
        del endpoint
        return {}, {
            'proxy_required': False,
            'proxy_applicable': False,
            'proxy_status': 'disabled_for_token_file',
        }

    def describe(self) -> dict[str, object]:
        return {
            'mode': self.mode,
            'use_environment_proxy': self.use_environment_proxy,
            'source': 'private_file',
        }


class SurrogateConnectorAuthorizer:
    """Integration boundary for opaque platform surrogates replaced at an egress proxy.

    Fails closed when transport_mode='env_proxy' and no HTTPS proxy applies to the
    target endpoint. Transparent platform egress must be opted into explicitly via
    transport_mode='transparent_egress' (--surrogate-transport transparent-egress).
    """

    mode = 'surrogate'

    def __init__(
        self,
        *,
        env_var: str | None = None,
        surrogate_provider: Callable[[], str] | None = None,
        transport_mode: str = 'env_proxy',
    ) -> None:
        if (env_var is None) == (surrogate_provider is None):
            raise ClientError(
                EXIT_CONFIG,
                'invalid_auth_config',
                'Configure exactly one of env_var or surrogate_provider',
            )
        if env_var is not None and not _ENV_NAME_RE.fullmatch(env_var):
            raise ClientError(
                EXIT_CONFIG,
                'invalid_auth_config',
                'Invalid surrogate environment variable name',
            )
        if transport_mode not in SURROGATE_TRANSPORTS:
            raise ClientError(
                EXIT_CONFIG,
                'invalid_auth_config',
                'Invalid surrogate transport mode',
            )
        self.env_var = env_var
        self._provider = surrogate_provider
        self.transport_mode = transport_mode
        self.use_environment_proxy = transport_mode == 'env_proxy'

    def _read_surrogate(self) -> str:
        if self._provider is not None:
            try:
                raw = self._provider()
            except Exception:
                raise ClientError(
                    EXIT_CONFIG,
                    'surrogate_unavailable',
                    'Surrogate credential provider failed',
                ) from None
        else:
            assert self.env_var is not None
            raw = os.environ.get(self.env_var, '')
        if not isinstance(raw, str):
            raise ClientError(
                EXIT_CONFIG,
                'invalid_surrogate',
                'Surrogate credential must be a string',
            )
        value = raw.strip()
        if not value or has_control_chars(value) or any(ch.isspace() for ch in value):
            raise ClientError(
                EXIT_CONFIG,
                'surrogate_unavailable',
                'Surrogate credential is missing or invalid',
            )
        return value

    def validate(self) -> None:
        _ = self._read_surrogate()

    def authorize_request(self, req: urllib.request.Request) -> None:
        value = self._read_surrogate()
        req.add_unredirected_header('Authorization', f'Bearer {value}')

    def resolve_transport(self, endpoint: str) -> tuple[dict[str, str], dict[str, object]]:
        if self.transport_mode == 'transparent_egress':
            return {}, {
                'proxy_required': False,
                'proxy_applicable': False,
                'proxy_status': 'transparent_egress_explicit',
                'surrogate_transport': self.transport_mode,
            }
        proxy_url, status = resolve_https_proxy(endpoint)
        if proxy_url is None:
            reason = {
                'missing_https_proxy': (
                    'Surrogate env_proxy mode requires an applicable HTTPS proxy '
                    '(none configured); refusing direct connection'
                ),
                'bypassed_by_no_proxy': (
                    'Configured HTTPS proxy is bypassed by NO_PROXY for this endpoint; '
                    'refusing direct connection'
                ),
                'invalid_https_proxy': (
                    'Configured HTTPS proxy URL is invalid; refusing direct connection'
                ),
            }.get(status, 'HTTPS proxy unavailable; refusing direct connection')
            raise ClientError(
                EXIT_CONFIG,
                'proxy_required',
                reason,
                details={
                    'proxy_required': True,
                    'proxy_applicable': False,
                    'proxy_status': status,
                    'surrogate_transport': self.transport_mode,
                },
            )
        return {'https': proxy_url}, {
            'proxy_required': True,
            'proxy_applicable': True,
            'proxy_status': status,
            'surrogate_transport': self.transport_mode,
        }

    def describe(self) -> dict[str, object]:
        return {
            'mode': self.mode,
            'use_environment_proxy': self.use_environment_proxy,
            'surrogate_transport': self.transport_mode,
            'source': 'env_var' if self.env_var is not None else 'provider',
        }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> urllib.request.Request | None:
        del req, fp, msg, headers, newurl
        raise ClientError(
            EXIT_TRANSPORT,
            'redirect_rejected',
            f'HTTP redirect refused (status {code})',
        )


def _build_opener(
    *,
    proxy_map: dict[str, str],
    ssl_context: ssl.SSLContext | None = None,
) -> urllib.request.OpenerDirector:
    ctx = ssl_context if ssl_context is not None else ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(proxy_map),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(context=ctx),
        _NoRedirectHandler(),
    )


def _set_response_timeout(resp: http.client.HTTPResponse, timeout_s: float) -> None:
    fp = getattr(resp, 'fp', None)
    raw = getattr(fp, 'raw', None)
    sock = getattr(raw, '_sock', None)
    if sock is not None and hasattr(sock, 'settimeout'):
        sock.settimeout(timeout_s)


def _read_bounded_response(
    resp: http.client.HTTPResponse,
    max_bytes: int,
    *,
    deadline: float,
    redact: Sequence[str] = (),
) -> bytes:
    cl = resp.headers.get('Content-Length') if hasattr(resp, 'headers') and resp.headers else None
    if cl is not None and cl.strip().isdigit() and int(cl.strip()) > max_bytes:
        raise ClientError(
            EXIT_TRANSPORT,
            'response_too_large',
            f'Server response exceeded {max_bytes} byte limit '
            f'(pass --max-response-bytes up to {MAX_RESPONSE_BYTES_LIMIT} for larger valid '
            'responses)',
        )
    buf = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ClientError(
                EXIT_TRANSPORT,
                'timeout',
                'MCP request timed out',
            )
        _set_response_timeout(resp, remaining)
        try:
            chunk = resp.read1(_READ_CHUNK_SIZE)
        except TimeoutError:
            raise ClientError(
                EXIT_TRANSPORT,
                'timeout',
                'Timed out while reading server response',
            ) from None
        except OSError as exc:
            raise ClientError(
                EXIT_TRANSPORT,
                'connection_failed',
                _sanitize_text(f'Failed reading server response: {exc}', redact=redact),
            ) from None
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ClientError(
                EXIT_TRANSPORT,
                'response_too_large',
                f'Server response exceeded {max_bytes} byte limit '
                f'(pass --max-response-bytes up to {MAX_RESPONSE_BYTES_LIMIT} for larger valid '
                'responses)',
            )
    return bytes(buf)


def _parse_sse_json(raw: bytes, request_id: int) -> dict[str, object]:
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise ClientError(
            EXIT_PROTOCOL,
            'invalid_encoding',
            'SSE response was not valid UTF-8',
        ) from None
    normalized = text.replace('\r\n', '\n').replace('\r', '\n')
    data_lines: list[str] = []
    matched: dict[str, object] | None = None

    def flush_event() -> None:
        nonlocal matched
        if not data_lines:
            return
        payload_text = '\n'.join(data_lines)
        data_lines.clear()
        if not payload_text.strip():
            return
        try:
            parsed = json.loads(payload_text)
        except (json.JSONDecodeError, RecursionError):
            raise ClientError(
                EXIT_PROTOCOL,
                'malformed_sse',
                'Malformed JSON inside SSE event payload',
            ) from None
        if not isinstance(parsed, dict):
            raise ClientError(
                EXIT_PROTOCOL,
                'malformed_sse',
                'SSE event payload must be a JSON object',
            )
        if parsed.get('id') == request_id:
            if matched is not None:
                raise ClientError(
                    EXIT_PROTOCOL,
                    'duplicate_response',
                    'Multiple SSE responses matched request ID',
                )
            matched = parsed

    for line in normalized.split('\n'):
        if line == '':
            flush_event()
        elif line.startswith(':'):
            continue
        elif line.startswith('data:'):
            val = line[5:]
            if val.startswith(' '):
                val = val[1:]
            data_lines.append(val)
    flush_event()
    if matched is None:
        raise ClientError(
            EXIT_PROTOCOL,
            'missing_response',
            'SSE stream did not include a JSON-RPC response matching the request ID',
        )
    return matched


def _parse_rpc_payload(content_type: str, raw: bytes, request_id: int) -> dict[str, object]:
    media_type = content_type.split(';', 1)[0].strip().lower()
    if media_type == 'application/json':
        try:
            parsed = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise ClientError(
                EXIT_PROTOCOL,
                'malformed_json',
                'Server returned malformed or overly nested JSON',
            ) from None
        if not isinstance(parsed, dict):
            raise ClientError(
                EXIT_PROTOCOL,
                'malformed_json',
                'Server JSON-RPC response must be an object',
            )
        if parsed.get('id') != request_id:
            raise ClientError(
                EXIT_PROTOCOL,
                'id_mismatch',
                'Server JSON-RPC response ID did not match request ID',
            )
        return parsed
    if media_type == 'text/event-stream':
        return _parse_sse_json(raw, request_id)
    raise ClientError(
        EXIT_PROTOCOL,
        'unsupported_content_type',
        'Unsupported MCP response Content-Type',
    )


def _validate_session_id(raw: str | None) -> str | None:
    if raw is None:
        return None
    val = raw.strip()
    if not val:
        return None
    if len(val) > MAX_SESSION_ID_LEN or has_control_chars(val):
        raise ClientError(
            EXIT_PROTOCOL,
            'invalid_session_id',
            'Server returned an invalid Mcp-Session-Id header',
        )
    return val


def _map_http_status(status: int) -> ClientError:
    if status == 401:
        return ClientError(
            EXIT_AUTH,
            'auth_failed',
            'Authentication rejected by server (HTTP 401)',
            details={'http_status': status},
        )
    if status == 403:
        return ClientError(
            EXIT_AUTH,
            'forbidden',
            'Access forbidden by server or edge proxy (HTTP 403)',
            details={'http_status': status},
        )
    if 300 <= status < 400:
        return ClientError(
            EXIT_TRANSPORT,
            'redirect_rejected',
            f'HTTP redirect refused (status {status})',
            details={'http_status': status},
        )
    if status == 400:
        return ClientError(
            EXIT_PROTOCOL,
            'bad_request',
            'Server rejected request protocol or headers (HTTP 400)',
            details={'http_status': status},
        )
    if status == 413:
        return ClientError(
            EXIT_TRANSPORT,
            'payload_too_large',
            'Request rejected as too large (HTTP 413)',
            details={'http_status': status},
        )
    if status == 429:
        return ClientError(
            EXIT_TRANSPORT,
            'rate_limited',
            'Server rate limit exceeded (HTTP 429)',
            details={'http_status': status},
        )
    return ClientError(
        EXIT_TRANSPORT,
        'http_error',
        f'Unexpected HTTP status {status}',
        details={'http_status': status},
    )


def _extract_tool_output(result: Mapping[str, object]) -> dict[str, object]:
    sc = result.get('structuredContent')
    if isinstance(sc, dict):
        return dict(sc)
    content = result.get('content')
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, Mapping) and first.get('type') == 'text':
            text = first.get('text')
            if isinstance(text, str):
                try:
                    decoded = json.loads(text)
                except json.JSONDecodeError:
                    decoded = None
                if isinstance(decoded, dict):
                    return dict(decoded)
    raise ClientError(
        EXIT_PROTOCOL,
        'malformed_tool_result',
        'Tool response missing structuredContent JSON object',
    )


def _extract_tool_error_text(result: Mapping[str, object], redact: Sequence[str]) -> str:
    content = result.get('content')
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, Mapping) and isinstance(first.get('text'), str):
            return _sanitize_text(str(first['text']), redact=redact)
    return 'Tool call returned an error'


def _is_preacceptance_tool_error(msg: str) -> bool:
    return any(msg.startswith(prefix) for prefix in _PREACCEPTANCE_TOOL_PREFIXES)


def _is_definitive_preacceptance(exc: ClientError) -> bool:
    if exc.exit_code == EXIT_AUTH:
        return True
    if exc.error_code in ('payload_too_large', 'bad_request', 'connection_refused'):
        return True
    if exc.error_code == 'rpc_error' and exc.details.get('rpc_code') in (-32600, -32601, -32602):
        return True
    if exc.error_code == 'tool_error' and _is_preacceptance_tool_error(exc.message):
        return True
    return False


def _check_encoded_tool_request_size(name: str, arguments: dict[str, object]) -> None:
    envelope: dict[str, object] = {
        'jsonrpc': '2.0',
        'id': 999999999,
        'method': 'tools/call',
        'params': {'name': name, 'arguments': arguments},
    }
    encoded = json.dumps(envelope, ensure_ascii=False).encode('utf-8')
    if len(encoded) > MAX_REQUEST_BYTES:
        raise ClientError(
            EXIT_USAGE,
            'payload_too_large',
            f'Encoded JSON-RPC request exceeds {MAX_REQUEST_BYTES}-byte server limit',
            details={'encoded_bytes': len(encoded), 'max_bytes': MAX_REQUEST_BYTES},
        )


def _validate_timeout(timeout: float) -> float:
    if not (MIN_TIMEOUT <= timeout <= MAX_TIMEOUT):
        raise ClientError(
            EXIT_CONFIG,
            'invalid_timeout',
            f'Timeout must be between {MIN_TIMEOUT} and {MAX_TIMEOUT} seconds',
        )
    return float(timeout)


def _validate_max_bytes(max_bytes: int) -> int:
    if type(max_bytes) is not int or not (1024 <= max_bytes <= MAX_RESPONSE_BYTES_LIMIT):
        raise ClientError(
            EXIT_CONFIG,
            'invalid_max_bytes',
            f'max_response_bytes must be between 1024 and {MAX_RESPONSE_BYTES_LIMIT}',
        )
    return max_bytes


class McpSession:
    """Narrow, synchronous MCP Streamable HTTP (2025-11-25) session."""

    def __init__(
        self,
        endpoint: str,
        authorizer: RequestAuthorizer,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        origin: str | None = None,
        ssl_context: ssl.SSLContext | None = None,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self.endpoint = validate_endpoint_url(endpoint, auth_mode=authorizer.mode)
        self.authorizer = authorizer
        self.timeout = _validate_timeout(timeout)
        self.max_response_bytes = _validate_max_bytes(max_response_bytes)
        self.origin = _validate_origin(origin) if origin is not None else None
        self._ssl_context = ssl_context
        self._opener = opener
        self.session_id: str | None = None
        self.server_info: dict[str, object] = {}
        self.protocol_version: str | None = None
        self._initialized = False
        self._next_id = 1

    def _send(
        self,
        payload: dict[str, object],
        *,
        expect_response: bool = True,
        extra_redact: Sequence[str] = (),
    ) -> tuple[int, str, bytes]:
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        if len(body) > MAX_REQUEST_BYTES:
            raise ClientError(
                EXIT_USAGE,
                'payload_too_large',
                f'Encoded JSON-RPC request exceeds {MAX_REQUEST_BYTES}-byte server limit',
                details={'encoded_bytes': len(body), 'max_bytes': MAX_REQUEST_BYTES},
            )
        opener = self._opener
        if opener is None:
            proxy_map, _meta = self.authorizer.resolve_transport(self.endpoint)
            opener = _build_opener(proxy_map=proxy_map, ssl_context=self._ssl_context)
        req = urllib.request.Request(self.endpoint, data=body, method='POST')
        req.add_header('Content-Type', 'application/json')
        req.add_header('Accept', 'application/json, text/event-stream')
        req.add_header('MCP-Protocol-Version', MCP_PROTOCOL_VERSION)
        req.add_header('User-Agent', USER_AGENT)
        if self.origin is not None:
            req.add_header('Origin', self.origin)
        if self.session_id is not None:
            req.add_header('Mcp-Session-Id', self.session_id)
        self.authorizer.authorize_request(req)
        bearer_val = _extract_bearer_value(req)
        redact_items = tuple(x for x in (bearer_val, *extra_redact) if x)
        deadline = time.monotonic() + self.timeout
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                status = int(resp.getcode())
                content_type = str(resp.headers.get('Content-Type', ''))
                new_sid = _validate_session_id(resp.headers.get('Mcp-Session-Id'))
                if new_sid is not None:
                    self.session_id = new_sid
                raw = (
                    _read_bounded_response(
                        resp,
                        self.max_response_bytes,
                        deadline=deadline,
                        redact=redact_items,
                    )
                    if expect_response
                    else _read_bounded_response(
                        resp,
                        16384,
                        deadline=deadline,
                        redact=redact_items,
                    )
                )
                return status, content_type, raw
        except ClientError:
            raise
        except urllib.error.HTTPError as exc:
            try:
                exc.close()
            except OSError:
                pass
            raise _map_http_status(int(exc.code)) from None
        except TimeoutError:
            raise ClientError(
                EXIT_TRANSPORT,
                'timeout',
                'MCP request timed out',
            ) from None
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, TimeoutError):
                raise ClientError(
                    EXIT_TRANSPORT,
                    'timeout',
                    'MCP request timed out',
                ) from None
            if isinstance(reason, ConnectionRefusedError):
                raise ClientError(
                    EXIT_TRANSPORT,
                    'connection_refused',
                    'Connection refused by MCP endpoint',
                ) from None
            if isinstance(reason, ssl.SSLError):
                raise ClientError(
                    EXIT_TRANSPORT,
                    'tls_error',
                    'TLS verification or handshake failed',
                ) from None
            raise ClientError(
                EXIT_TRANSPORT,
                'connection_failed',
                _sanitize_text(f'Failed to reach MCP endpoint: {reason}', redact=redact_items),
            ) from None
        except ConnectionRefusedError:
            raise ClientError(
                EXIT_TRANSPORT,
                'connection_refused',
                'Connection refused by MCP endpoint',
            ) from None
        except (http.client.HTTPException, OSError) as exc:
            raise ClientError(
                EXIT_TRANSPORT,
                'connection_failed',
                _sanitize_text(f'MCP transport error: {exc}', redact=redact_items),
            ) from None

    def _rpc(
        self,
        method: str,
        params: dict[str, object],
        *,
        extra_redact: Sequence[str] = (),
    ) -> dict[str, object]:
        rid = self._next_id
        self._next_id += 1
        payload: dict[str, object] = {
            'jsonrpc': '2.0',
            'id': rid,
            'method': method,
            'params': params,
        }
        status, content_type, raw = self._send(
            payload,
            expect_response=True,
            extra_redact=extra_redact,
        )
        if status != 200:
            raise _map_http_status(status)
        data = _parse_rpc_payload(content_type, raw, rid)
        if data.get('jsonrpc') != '2.0':
            raise ClientError(
                EXIT_PROTOCOL,
                'invalid_jsonrpc',
                'Server response missing jsonrpc 2.0 version',
            )
        if 'error' in data:
            if 'result' in data:
                raise ClientError(
                    EXIT_PROTOCOL,
                    'malformed_jsonrpc',
                    'Server response contained both result and error',
                )
            err = data.get('error')
            if not isinstance(err, Mapping):
                raise ClientError(
                    EXIT_PROTOCOL,
                    'malformed_jsonrpc',
                    'Server JSON-RPC error field must be an object',
                )
            code = err.get('code')
            msg = _sanitize_text(str(err.get('message', 'JSON-RPC error')), redact=extra_redact)
            if type(code) is not int:
                raise ClientError(
                    EXIT_PROTOCOL,
                    'malformed_jsonrpc',
                    'Server JSON-RPC error code must be an integer',
                )
            raise ClientError(
                EXIT_PROTOCOL,
                'rpc_error',
                msg,
                details={'rpc_code': code},
            )
        result = data.get('result')
        if not isinstance(result, dict):
            raise ClientError(
                EXIT_PROTOCOL,
                'malformed_jsonrpc',
                'Server JSON-RPC response missing object result',
            )
        return dict(result)

    def initialize(self) -> dict[str, object]:
        if self._initialized:
            return {
                'protocolVersion': self.protocol_version,
                'serverInfo': self.server_info,
                'sessionIdPresent': self.session_id is not None,
            }
        result = self._rpc(
            'initialize',
            {
                'protocolVersion': MCP_PROTOCOL_VERSION,
                'capabilities': {},
                'clientInfo': {'name': CLIENT_NAME, 'version': CLIENT_VERSION},
            },
        )
        proto = result.get('protocolVersion')
        if proto != MCP_PROTOCOL_VERSION:
            raise ClientError(
                EXIT_PROTOCOL,
                'protocol_mismatch',
                'Server negotiated an unsupported MCP protocol version',
            )
        info = result.get('serverInfo')
        self.server_info = dict(info) if isinstance(info, Mapping) else {}
        self.protocol_version = str(proto)
        status, _ct, _raw = self._send(
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            expect_response=False,
        )
        if status not in (200, 202, 204):
            raise _map_http_status(status)
        self._initialized = True
        return {
            'protocolVersion': self.protocol_version,
            'serverInfo': self.server_info,
            'sessionIdPresent': self.session_id is not None,
        }

    def list_tools(self) -> list[dict[str, object]]:
        self.initialize()
        result = self._rpc('tools/list', {})
        tools = result.get('tools')
        if not isinstance(tools, list):
            raise ClientError(
                EXIT_PROTOCOL,
                'malformed_tools',
                'tools/list response missing tools array',
            )
        validated: list[dict[str, object]] = []
        for item in tools:
            if not isinstance(item, Mapping) or not isinstance(item.get('name'), str):
                raise ClientError(
                    EXIT_PROTOCOL,
                    'malformed_tools',
                    'tools/list returned an invalid tool descriptor',
                )
            validated.append(dict(item))
        return validated

    def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        extra_redact: Sequence[str] = (),
    ) -> dict[str, object]:
        if name not in ALLOWED_TOOLS:
            raise ClientError(
                EXIT_CONFIG,
                'disallowed_tool',
                'Tool is outside the six allowed Muse A2A business tools',
            )
        self.initialize()
        result = self._rpc(
            'tools/call',
            {'name': name, 'arguments': arguments},
            extra_redact=extra_redact,
        )
        if result.get('isError') is True:
            msg = _extract_tool_error_text(result, extra_redact)
            mid_match = _UNCONFIRMED_MID_RE.search(msg)
            if mid_match:
                raise ClientError(
                    EXIT_AMBIGUOUS,
                    'delivery_unconfirmed',
                    msg,
                    details={
                        'message_id': mid_match.group(1),
                        'reconciliation_required': True,
                    },
                )
            if 'conflict' in msg.lower():
                raise ClientError(EXIT_CONFLICT, 'conflict', msg)
            raise ClientError(EXIT_TOOL_ERROR, 'tool_error', msg)
        return _extract_tool_output(result)


def _endpoint_id(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode('utf-8')).hexdigest()


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _ensure_private_dir(path: Path) -> None:
    if not os.path.lexists(path):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    try:
        st = os.lstat(path)
    except OSError:
        raise ClientError(
            EXIT_CONFIG,
            'invalid_state_dir',
            'Cannot inspect client state directory',
        ) from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ClientError(
            EXIT_CONFIG,
            'invalid_state_dir',
            'Client state directory must be a real non-symlink directory',
        )
    if st.st_uid != os.geteuid():
        raise ClientError(
            EXIT_CONFIG,
            'invalid_state_dir',
            'Client state directory must be owned by the current user',
        )
    if st.st_mode & 0o077:
        raise ClientError(
            EXIT_CONFIG,
            'insecure_permissions',
            'Client state directory must have private 0700 permissions',
        )


def _check_private_db_files(db_path: Path) -> None:
    for suffix in ('', '-wal', '-shm'):
        candidate = db_path.parent / (db_path.name + suffix)
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ClientError(
                EXIT_CONFIG,
                'invalid_state_db',
                'Client state database must be a regular non-symlink file',
            )
        if st.st_nlink != 1 or st.st_uid != os.geteuid() or (st.st_mode & 0o177):
            raise ClientError(
                EXIT_CONFIG,
                'insecure_permissions',
                'Client state database files must be private 0600 with a single link',
            )


def _validate_non_empty_id(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or has_control_chars(value):
        raise ClientError(EXIT_USAGE, 'invalid_argument', f'Invalid {label}')
    return value


def _validate_message_text(text: str) -> str:
    if not isinstance(text, str) or not text.strip() or '\x00' in text:
        raise ClientError(EXIT_USAGE, 'invalid_text', 'Message text must be non-empty without NUL')
    return text


def _new_reply_key() -> str:
    return f'reply-{secrets.token_hex(16)}'


def _extract_remote_task_id(receipt: Mapping[str, object]) -> str | None:
    raw_task = receipt.get('task')
    if isinstance(raw_task, Mapping):
        tid = raw_task.get('id')
        if isinstance(tid, str) and tid:
            return tid
    tid_direct = receipt.get('id')
    if isinstance(tid_direct, str) and tid_direct:
        return tid_direct
    return None


def _extract_remote_mid(receipt: Mapping[str, object]) -> str | None:
    raw_task = receipt.get('task')
    if isinstance(raw_task, Mapping):
        history = raw_task.get('history')
        if isinstance(history, list) and history and isinstance(history[0], Mapping):
            mid = history[0].get('messageId')
            if isinstance(mid, str) and mid:
                return mid
    return None


def _minimize_receipt(receipt: Mapping[str, object]) -> dict[str, object]:
    """Strip echoed message history and subject values before persisting in client-state.db."""
    raw_task = receipt.get('task')
    if isinstance(raw_task, Mapping):
        raw_meta = raw_task.get('metadata')
        meta: dict[str, object] = {}
        if isinstance(raw_meta, Mapping):
            meta = {str(k): v for k, v in raw_meta.items() if k != 'subject'}
        minimal_task: dict[str, object] = {}
        for field in ('id', 'contextId', 'status'):
            if field in raw_task:
                minimal_task[field] = raw_task[field]
        if meta:
            minimal_task['metadata'] = meta
        return {'task': minimal_task}
    minimal: dict[str, object] = {}
    for field in ('id', 'contextId', 'status'):
        if field in receipt:
            minimal[field] = receipt[field]
    return minimal


class ClientStateStore:
    """Private SQLite WAL state storing leases, stable reply keys, and send guards.

    Never stores Bearer tokens, platform surrogates, or outbound plaintext bodies.
    """

    def __init__(self, state_dir: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.state_dir = Path(state_dir)
        self.db_path = self.state_dir / 'client-state.db'
        self.clock = clock
        with _DB_UMASK_LOCK:
            _ensure_private_dir(self.state_dir)
            _check_private_db_files(self.db_path)
            old_umask = os.umask(0o077)
            try:
                with closing(self._connect(readonly=False)) as db:
                    db.executescript(
                        """
                        PRAGMA journal_mode=WAL;
                        CREATE TABLE IF NOT EXISTS claims(
                          endpoint_id TEXT NOT NULL,
                          task_id TEXT NOT NULL,
                          lease TEXT,
                          expires REAL,
                          sender TEXT,
                          status TEXT NOT NULL,
                          reply_key TEXT,
                          reply_fp TEXT,
                          reply_status TEXT,
                          reply_result TEXT,
                          updated_at REAL NOT NULL,
                          PRIMARY KEY(endpoint_id, task_id)
                        );
                        CREATE TABLE IF NOT EXISTS outbound(
                          endpoint_id TEXT NOT NULL,
                          idem TEXT NOT NULL,
                          dest TEXT NOT NULL,
                          fingerprint TEXT NOT NULL,
                          status TEXT NOT NULL,
                          remote_task_id TEXT,
                          remote_message_id TEXT,
                          receipt_json TEXT,
                          updated_at REAL NOT NULL,
                          PRIMARY KEY(endpoint_id, idem)
                        );
                        """
                    )
                for suffix in ('', '-wal', '-shm'):
                    candidate = self.db_path.parent / (self.db_path.name + suffix)
                    try:
                        st = os.lstat(candidate)
                    except FileNotFoundError:
                        if suffix == '':
                            raise
                        continue
                    if (
                        stat.S_ISREG(st.st_mode)
                        and not stat.S_ISLNK(st.st_mode)
                        and st.st_nlink == 1
                    ):
                        try:
                            os.chmod(candidate, 0o600)
                        except FileNotFoundError:
                            if suffix == '':
                                raise
            finally:
                os.umask(old_umask)
            _check_private_db_files(self.db_path)

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            uri = f'{self.db_path.resolve().as_uri()}?mode=ro'
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA busy_timeout=5000')
            conn.execute('PRAGMA query_only=ON')
            conn.execute('PRAGMA temp_store=MEMORY')
            return conn
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=5000')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('PRAGMA wal_autocheckpoint=64')
        conn.execute('PRAGMA secure_delete=ON')
        conn.execute('PRAGMA temp_store=MEMORY')
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        _ensure_private_dir(self.state_dir)
        _check_private_db_files(self.db_path)
        with closing(self._connect(readonly=False)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            yield conn

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        _ensure_private_dir(self.state_dir)
        _check_private_db_files(self.db_path)
        with closing(self._connect(readonly=True)) as conn:
            conn.execute('BEGIN DEFERRED')
            try:
                yield conn
            finally:
                if conn.in_transaction:
                    conn.rollback()

    @contextmanager
    def operation_lock(self, kind: str, endpoint_id: str, key: str) -> Iterator[None]:
        """Non-blocking hybrid thread + OS byte-range lock auto-released on SIGKILL."""
        _ensure_private_dir(self.state_dir)
        lock_key = (kind, endpoint_id, key)
        with _ACTIVE_OPS_LOCK:
            if lock_key in _ACTIVE_OPS:
                raise BlockingIOError('operation already active in process')
            _ACTIVE_OPS.add(lock_key)
        lock_path = self.state_dir / '.client.locks'
        flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
        fd = -1
        locked = False
        offset = (int(digest([kind, endpoint_id, key])[:8], 16) % (2**30)) + 1
        try:
            fd = os.open(lock_path, flags, 0o600)
            os.fchmod(fd, 0o600)
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, offset)
            locked = True
            yield
        finally:
            if locked and fd >= 0:
                try:
                    fcntl.lockf(fd, fcntl.LOCK_UN, 1, offset)
                except OSError:
                    pass
            if fd >= 0:
                os.close(fd)
            with _ACTIVE_OPS_LOCK:
                _ACTIVE_OPS.discard(lock_key)

    def summary(self, endpoint: str) -> dict[str, object]:
        ep_id = _endpoint_id(endpoint)
        with self.read_tx() as conn:
            claim_rows = conn.execute(
                'SELECT task_id, sender, status, expires, reply_status, updated_at '
                'FROM claims WHERE endpoint_id=? ORDER BY updated_at DESC LIMIT 50',
                (ep_id,),
            ).fetchall()
            out_rows = conn.execute(
                'SELECT idem, dest, status, remote_task_id, remote_message_id, updated_at '
                'FROM outbound WHERE endpoint_id=? ORDER BY updated_at DESC LIMIT 50',
                (ep_id,),
            ).fetchall()
        claims = [
            {
                'task_id': str(r['task_id']),
                'sender': str(r['sender']) if r['sender'] is not None else None,
                'status': str(r['status']),
                'expires': float(r['expires']) if r['expires'] is not None else None,
                'reply_status': str(r['reply_status']) if r['reply_status'] is not None else None,
                'updated_at': float(r['updated_at']),
            }
            for r in claim_rows
        ]
        outbound = [
            {
                'idempotencykey': str(r['idem']),
                'to': str(r['dest']),
                'status': str(r['status']),
                'remote_task_id': (
                    str(r['remote_task_id']) if r['remote_task_id'] is not None else None
                ),
                'remote_message_id': (
                    str(r['remote_message_id']) if r['remote_message_id'] is not None else None
                ),
                'updated_at': float(r['updated_at']),
            }
            for r in out_rows
        ]
        return {'claims': claims, 'outbound': outbound}


class MuseMcpClient:
    """High-level safe client wrapping McpSession and ClientStateStore."""

    def __init__(
        self,
        session: McpSession,
        state: ClientStateStore,
    ) -> None:
        self.session = session
        self.state = state
        self.endpoint_id = _endpoint_id(session.endpoint)

    def doctor(self, *, check_server: bool = False) -> dict[str, object]:
        self.session.authorizer.validate()
        _proxy_map, transport_info = self.session.authorizer.resolve_transport(
            self.session.endpoint
        )
        auth_info = dict(self.session.authorizer.describe())
        auth_info.update(transport_info)
        result: dict[str, object] = {
            'ok': True,
            'client': {'name': CLIENT_NAME, 'version': CLIENT_VERSION},
            'endpoint': self.session.endpoint,
            'auth': auth_info,
            'state_dir': str(self.state.state_dir),
            'allowed_tools': sorted(ALLOWED_TOOLS),
        }
        if check_server:
            init_info = self.session.initialize()
            tools = self.session.list_tools()
            names = sorted(str(t['name']) for t in tools)
            unexpected = sorted(set(names) - ALLOWED_TOOLS)
            result['server'] = {
                'protocol_version': init_info['protocolVersion'],
                'server_info': init_info['serverInfo'],
                'session_id_present': init_info['sessionIdPresent'],
                'tool_count': len(names),
                'tools': names,
                'unexpected_tools': unexpected,
            }
        return result

    def list_tools(self) -> dict[str, object]:
        tools = self.session.list_tools()
        return {
            'ok': True,
            'protocol_version': self.session.protocol_version,
            'tool_count': len(tools),
            'tools': tools,
        }

    def inbox_list(self, *, offset: int = 0, limit: int = 20) -> dict[str, object]:
        if type(offset) is not int or offset < 0:
            raise ClientError(EXIT_USAGE, 'invalid_argument', 'offset must be >= 0')
        if type(limit) is not int or not (1 <= limit <= 100):
            raise ClientError(EXIT_USAGE, 'invalid_argument', 'limit must be 1..100')
        data = self.session.call_tool('inbox_list', {'offset': offset, 'limit': limit})
        task_ids = data.get('task_ids')
        if not isinstance(task_ids, list) or not all(isinstance(x, str) for x in task_ids):
            raise ClientError(
                EXIT_PROTOCOL,
                'malformed_tool_result',
                'inbox_list returned invalid task_ids',
            )
        return {'ok': True, 'task_ids': task_ids}

    def inbox_claim(self, task_id: str) -> dict[str, object]:
        tid = _validate_non_empty_id(task_id, 'task_id')
        data = self.session.call_tool('inbox_claim', {'task_id': tid})
        lease = data.get('lease')
        expires = data.get('expires')
        sender = data.get('sender')
        task = data.get('task')
        if (
            not isinstance(lease, str)
            or not lease
            or not isinstance(task, Mapping)
            or not isinstance(sender, str)
        ):
            raise ClientError(
                EXIT_PROTOCOL,
                'malformed_tool_result',
                'inbox_claim returned malformed payload',
            )
        exp_val = float(expires) if isinstance(expires, (int, float)) else None
        now = self.state.clock()
        with self.state.tx() as conn:
            conn.execute(
                """INSERT INTO claims(
                     endpoint_id, task_id, lease, expires, sender, status,
                     reply_key, reply_fp, reply_status, reply_result, updated_at
                   ) VALUES(?,?,?,?,?,'active',?,NULL,NULL,NULL,?)
                   ON CONFLICT(endpoint_id, task_id) DO UPDATE SET
                     lease=excluded.lease,
                     expires=excluded.expires,
                     sender=excluded.sender,
                     status='active',
                     reply_key=excluded.reply_key,
                     reply_fp=NULL,
                     reply_status=NULL,
                     reply_result=NULL,
                     updated_at=excluded.updated_at""",
                (self.endpoint_id, tid, lease, exp_val, sender, _new_reply_key(), now),
            )
        return {
            'ok': True,
            'task_id': tid,
            'sender': sender,
            'expires': exp_val,
            'lease_stored': True,
            'untrusted': True,
            'approval_required_for_external_effects': True,
            'task': dict(task),
        }

    def inbox_release(self, task_id: str) -> dict[str, object]:
        tid = _validate_non_empty_id(task_id, 'task_id')
        try:
            with self.state.operation_lock('reply', self.endpoint_id, tid):
                with self.state.tx() as conn:
                    row = conn.execute(
                        'SELECT lease, status, reply_status, reply_key '
                        'FROM claims WHERE endpoint_id=? AND task_id=?',
                        (self.endpoint_id, tid),
                    ).fetchone()
                    if row is None or row['status'] != 'active' or not row['lease']:
                        raise ClientError(
                            EXIT_TOOL_ERROR,
                            'no_active_claim',
                            'No active local claim stored for task_id',
                        )
                    reply_status = (
                        str(row['reply_status']) if row['reply_status'] is not None else None
                    )
                    if reply_status in ('in_flight', 'ambiguous'):
                        details: dict[str, object] = {
                            'task_id': tid,
                            'reply_status': reply_status,
                        }
                        if row['reply_key'] is not None:
                            details['idempotencykey'] = str(row['reply_key'])
                        raise ClientError(
                            EXIT_AMBIGUOUS,
                            'reply_unconfirmed',
                            'Cannot release claim while a reply outcome is uncertain; '
                            'retry inbox-reply with identical arguments instead of releasing.',
                            details=details,
                        )
                    lease = str(row['lease'])
                try:
                    data = self.session.call_tool(
                        'inbox_release',
                        {'task_id': tid, 'lease': lease},
                        extra_redact=(lease,),
                    )
                except ClientError as exc:
                    if 'Invalid or expired lease' in exc.message:
                        with self.state.tx() as conn:
                            conn.execute(
                                "UPDATE claims SET status='expired', lease=NULL, updated_at=? "
                                'WHERE endpoint_id=? AND task_id=?',
                                (self.state.clock(), self.endpoint_id, tid),
                            )
                    raise
                if data.get('released') is not True:
                    raise ClientError(
                        EXIT_PROTOCOL,
                        'malformed_tool_result',
                        'inbox_release did not confirm released=true',
                    )
                with self.state.tx() as conn:
                    conn.execute(
                        "UPDATE claims SET status='released', lease=NULL, updated_at=? "
                        'WHERE endpoint_id=? AND task_id=?',
                        (self.state.clock(), self.endpoint_id, tid),
                    )
                return {'ok': True, 'task_id': tid, 'released': True}
        except BlockingIOError:
            raise ClientError(
                EXIT_AMBIGUOUS,
                'reply_in_flight',
                'A reply for this task is currently active in another process; '
                'wait and retry inbox-reply with identical arguments',
                details={'task_id': tid},
            ) from None

    def inbox_reply(
        self,
        task_id: str,
        text: str,
        *,
        idempotencykey: str | None = None,
        artifacts: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        tid = _validate_non_empty_id(task_id, 'task_id')
        body = _validate_message_text(text)
        if idempotencykey is not None:
            _validate_non_empty_id(idempotencykey, 'idempotencykey')
        if artifacts is not None:
            _validate_artifacts(artifacts)

        preview_args: dict[str, object] = {
            'task_id': tid,
            'lease': 'x' * 32,
            'text': body,
            'idempotencykey': idempotencykey or ('reply-' + 'x' * 32),
        }
        if artifacts is not None:
            preview_args['artifacts'] = artifacts
        _check_encoded_tool_request_size('inbox_reply', preview_args)

        try:
            op_ctx = self.state.operation_lock('reply', self.endpoint_id, tid)
            with op_ctx:
                now = self.state.clock()
                with self.state.tx() as conn:
                    row = conn.execute(
                        'SELECT * FROM claims WHERE endpoint_id=? AND task_id=?',
                        (self.endpoint_id, tid),
                    ).fetchone()
                    if row is None:
                        raise ClientError(
                            EXIT_TOOL_ERROR,
                            'no_active_claim',
                            'No local claim record found for task_id; call inbox-claim first',
                        )
                    status = str(row['status'])
                    prior_reply_status = (
                        str(row['reply_status']) if row['reply_status'] is not None else None
                    )
                    stored_key = str(row['reply_key']) if row['reply_key'] is not None else None
                    chosen_key = stored_key or _new_reply_key()
                    if idempotencykey is not None:
                        if (
                            prior_reply_status is not None
                            and stored_key is not None
                            and idempotencykey != stored_key
                        ):
                            raise ClientError(
                                EXIT_CONFLICT,
                                'reply_key_mismatch',
                                'Reply already started under a different persisted idempotency key',
                            )
                        if prior_reply_status is None:
                            chosen_key = idempotencykey
                    reply_fp = digest(
                        {
                            'task_id': tid,
                            'text_sha256': _text_sha256(body),
                            'idempotencykey': chosen_key,
                            'artifacts': artifacts,
                        }
                    )
                    if prior_reply_status == 'completed':
                        if str(row['reply_fp']) != reply_fp:
                            raise ClientError(
                                EXIT_CONFLICT,
                                'reply_conflict',
                                'Task was already replied to with different arguments',
                            )
                        cached = json.loads(str(row['reply_result']))
                        return {
                            'ok': True,
                            'task_id': tid,
                            'idempotencykey': chosen_key,
                            'replayed_local': True,
                            'task': cached,
                        }
                    if status in ('released', 'expired') or not row['lease']:
                        raise ClientError(
                            EXIT_TOOL_ERROR,
                            'claim_unavailable',
                            'Stored claim is released or expired; check inbox-list and re-claim '
                            'before replying (do not repeat external effects automatically)',
                        )
                    if (
                        prior_reply_status in ('in_flight', 'ambiguous')
                        and row['reply_fp'] is not None
                        and str(row['reply_fp']) != reply_fp
                    ):
                        raise ClientError(
                            EXIT_CONFLICT,
                            'reply_conflict',
                            'Prior uncertain reply used different arguments; retry identically',
                            details={'task_id': tid, 'idempotencykey': chosen_key},
                        )
                    lease = str(row['lease'])

                args: dict[str, object] = {
                    'task_id': tid,
                    'lease': lease,
                    'text': body,
                    'idempotencykey': chosen_key,
                }
                if artifacts is not None:
                    args['artifacts'] = artifacts
                _check_encoded_tool_request_size('inbox_reply', args)

                if prior_reply_status is None:
                    self.session.initialize()

                with self.state.tx() as conn:
                    conn.execute(
                        """UPDATE claims
                           SET reply_key=?, reply_fp=?, reply_status='in_flight', updated_at=?
                           WHERE endpoint_id=? AND task_id=?""",
                        (chosen_key, reply_fp, now, self.endpoint_id, tid),
                    )

                try:
                    data = self.session.call_tool('inbox_reply', args, extra_redact=(lease,))
                except ClientError as exc:
                    if 'Invalid or expired lease' in exc.message:
                        with self.state.tx() as conn:
                            conn.execute(
                                """UPDATE claims
                                   SET status='expired', lease=NULL, reply_status=NULL,
                                       reply_fp=NULL, updated_at=?
                                   WHERE endpoint_id=? AND task_id=?""",
                                (self.state.clock(), self.endpoint_id, tid),
                            )
                        raise ClientError(
                            EXIT_TOOL_ERROR,
                            'claim_expired',
                            'Claim lease expired before reply confirmation; check inbox-list '
                            'and re-claim before replying (do not repeat external effects)',
                            details={'task_id': tid, 'idempotencykey': chosen_key},
                        ) from None
                    if _is_definitive_preacceptance(exc) and prior_reply_status is None:
                        with self.state.tx() as conn:
                            conn.execute(
                                """UPDATE claims
                                   SET reply_status=NULL, reply_fp=NULL, updated_at=?
                                   WHERE endpoint_id=? AND task_id=?""",
                                (self.state.clock(), self.endpoint_id, tid),
                            )
                        raise
                    with self.state.tx() as conn:
                        conn.execute(
                            """UPDATE claims
                               SET reply_status='ambiguous', updated_at=?
                               WHERE endpoint_id=? AND task_id=?""",
                            (self.state.clock(), self.endpoint_id, tid),
                        )
                    if exc.exit_code == EXIT_CONFLICT:
                        raise
                    raise ClientError(
                        EXIT_AMBIGUOUS,
                        'reply_unconfirmed',
                        _sanitize_text(
                            'Reply outcome uncertain; retry with identical arguments: '
                            f'{exc.message}',
                            redact=(lease,),
                        ),
                        details={'task_id': tid, 'idempotencykey': chosen_key},
                    ) from None

                with self.state.tx() as conn:
                    conn.execute(
                        """UPDATE claims
                           SET status='completed', lease=NULL, reply_status='completed',
                               reply_result=?, updated_at=?
                           WHERE endpoint_id=? AND task_id=?""",
                        (
                            json.dumps(_minimize_receipt(data)),
                            self.state.clock(),
                            self.endpoint_id,
                            tid,
                        ),
                    )
                return {
                    'ok': True,
                    'task_id': tid,
                    'idempotencykey': chosen_key,
                    'replayed_local': False,
                    'task': data,
                }
        except BlockingIOError:
            raise ClientError(
                EXIT_AMBIGUOUS,
                'reply_in_flight',
                'A reply for this task is currently active in another process; wait and retry',
                details={'task_id': tid},
            ) from None

    def send_message(
        self,
        to: str,
        text: str,
        idempotencykey: str,
        *,
        subject: dict[str, object] | None = None,
        effects: str = 'none',
        correlationid: str | None = None,
        causationid: str | None = None,
        traceparent: str | None = None,
        reconcile: bool = False,
    ) -> dict[str, object]:
        dest = _validate_non_empty_id(to, 'to')
        body = _validate_message_text(text)
        idem = _validate_non_empty_id(idempotencykey, 'idempotencykey')
        if effects not in ('none', 'external'):
            raise ClientError(EXIT_USAGE, 'invalid_argument', 'effects must be none or external')
        if subject is not None:
            try:
                json.dumps(subject, sort_keys=True, allow_nan=False)
            except (TypeError, ValueError):
                raise ClientError(
                    EXIT_USAGE,
                    'invalid_subject',
                    'subject must be a strict JSON object',
                ) from None
        for label, val in (
            ('correlationid', correlationid),
            ('causationid', causationid),
            ('traceparent', traceparent),
        ):
            if val is not None:
                _validate_non_empty_id(val, label)

        args: dict[str, object] = {
            'to': dest,
            'text': body,
            'idempotencykey': idem,
            'effects': effects,
        }
        if subject is not None:
            args['subject'] = subject
        if correlationid is not None:
            args['correlationid'] = correlationid
        if causationid is not None:
            args['causationid'] = causationid
        if traceparent is not None:
            args['traceparent'] = traceparent
        if reconcile:
            args['reconcile'] = True

        _check_encoded_tool_request_size('send_message', args)

        req_fp = digest(
            {
                'to': dest,
                'text_sha256': _text_sha256(body),
                'idempotencykey': idem,
                'subject': subject,
                'effects': effects,
                'correlationid': correlationid,
                'causationid': causationid,
                'traceparent': traceparent,
            }
        )
        try:
            with self.state.operation_lock('send', self.endpoint_id, idem):
                existed = False
                prior_mid: str | None = None
                with self.state.read_tx() as conn:
                    row = conn.execute(
                        'SELECT * FROM outbound WHERE endpoint_id=? AND idem=?',
                        (self.endpoint_id, idem),
                    ).fetchone()
                    if row is not None:
                        existed = True
                        if row['remote_message_id'] is not None:
                            prior_mid = str(row['remote_message_id'])
                        if str(row['fingerprint']) != req_fp:
                            raise ClientError(
                                EXIT_CONFLICT,
                                'idempotency_conflict',
                                'idempotencykey was already used with different request arguments',
                                details={'idempotencykey': idem},
                            )
                        status = str(row['status'])
                        if status == 'completed':
                            cached = json.loads(str(row['receipt_json']))
                            return {
                                'ok': True,
                                'idempotencykey': idem,
                                'replayed_local': True,
                                'receipt': cached,
                            }
                        if not reconcile:
                            details: dict[str, object] = {
                                'idempotencykey': idem,
                                'reconciliation_required': True,
                                'status': status,
                            }
                            if row['remote_message_id'] is not None:
                                details['message_id'] = str(row['remote_message_id'])
                            raise ClientError(
                                EXIT_AMBIGUOUS,
                                'delivery_unconfirmed',
                                'Previous send under this idempotencykey is in flight or '
                                'unconfirmed; do not mint a new key. Reconcile before retrying.',
                                details=details,
                            )

                if not existed:
                    self.session.initialize()

                now = self.state.clock()
                with self.state.tx() as conn:
                    if existed:
                        conn.execute(
                            "UPDATE outbound SET status='in_flight', updated_at=? "
                            'WHERE endpoint_id=? AND idem=?',
                            (now, self.endpoint_id, idem),
                        )
                    else:
                        conn.execute(
                            """INSERT INTO outbound(
                                 endpoint_id, idem, dest, fingerprint, status,
                                 remote_task_id, remote_message_id, receipt_json, updated_at
                               ) VALUES(?,?,?,?,'in_flight',NULL,NULL,NULL,?)""",
                            (self.endpoint_id, idem, dest, req_fp, now),
                        )

                try:
                    receipt = self.session.call_tool('send_message', args)
                except ClientError as exc:
                    definitive_preaccept = _is_definitive_preacceptance(exc)
                    if definitive_preaccept and not existed:
                        with self.state.tx() as conn:
                            conn.execute(
                                'DELETE FROM outbound '
                                "WHERE endpoint_id=? AND idem=? AND status='in_flight'",
                                (self.endpoint_id, idem),
                            )
                        raise
                    if not existed and exc.exit_code == EXIT_CONFLICT:
                        with self.state.tx() as conn:
                            conn.execute(
                                'DELETE FROM outbound '
                                "WHERE endpoint_id=? AND idem=? AND status='in_flight'",
                                (self.endpoint_id, idem),
                            )
                        raise
                    mid_val = exc.details.get('message_id')
                    mid_str = str(mid_val) if isinstance(mid_val, str) and mid_val else None
                    effective_mid = mid_str or prior_mid
                    with self.state.tx() as conn:
                        conn.execute(
                            """UPDATE outbound
                               SET status='ambiguous',
                                   remote_message_id=COALESCE(?, remote_message_id),
                                   updated_at=?
                               WHERE endpoint_id=? AND idem=?""",
                            (effective_mid, self.state.clock(), self.endpoint_id, idem),
                        )
                    out_details: dict[str, object] = {
                        'idempotencykey': idem,
                        'reconciliation_required': True,
                    }
                    if effective_mid is not None:
                        out_details['message_id'] = effective_mid
                    out_msg = exc.message
                    if existed and 'unconfirmed' not in out_msg.lower():
                        out_msg = (
                            'Earlier send attempt is still unconfirmed; do not mint a new key: '
                            + out_msg
                        )
                        if effective_mid is not None and effective_mid not in out_msg:
                            out_msg += f' (message_id {effective_mid})'
                    raise ClientError(
                        EXIT_AMBIGUOUS,
                        'delivery_unconfirmed',
                        out_msg,
                        details=out_details,
                    ) from None

                remote_tid = _extract_remote_task_id(receipt)
                remote_mid = _extract_remote_mid(receipt)
                minimal_receipt = _minimize_receipt(receipt)
                with self.state.tx() as conn:
                    conn.execute(
                        """UPDATE outbound
                           SET status='completed',
                               remote_task_id=?,
                               remote_message_id=COALESCE(?, remote_message_id),
                               receipt_json=?,
                               updated_at=?
                           WHERE endpoint_id=? AND idem=?""",
                        (
                            remote_tid,
                            remote_mid,
                            json.dumps(minimal_receipt),
                            self.state.clock(),
                            self.endpoint_id,
                            idem,
                        ),
                    )
                return {
                    'ok': True,
                    'idempotencykey': idem,
                    'replayed_local': False,
                    'reconciled': existed and reconcile,
                    'receipt': receipt,
                }
        except BlockingIOError:
            raise ClientError(
                EXIT_AMBIGUOUS,
                'delivery_unconfirmed',
                'A send under this idempotencykey is currently active in another process; '
                'do not mint a new key.',
                details={'idempotencykey': idem, 'reconciliation_required': True},
            ) from None

    def get_task(self, task_id: str) -> dict[str, object]:
        tid = _validate_non_empty_id(task_id, 'task_id')
        data = self.session.call_tool('get_task', {'task_id': tid})
        return {'ok': True, 'task': data}


def _validate_artifacts(artifacts: object) -> list[dict[str, object]]:
    if not isinstance(artifacts, list):
        raise ClientError(EXIT_USAGE, 'invalid_artifacts', 'artifacts must be a JSON array')
    out: list[dict[str, object]] = []
    for item in artifacts:
        if not isinstance(item, dict):
            raise ClientError(
                EXIT_USAGE,
                'invalid_artifacts',
                'Each artifact must be a JSON object',
            )
        art_id = item.get('artifactId')
        parts = item.get('parts')
        if (
            not isinstance(art_id, str)
            or not art_id.strip()
            or has_control_chars(art_id)
            or not isinstance(parts, list)
            or not all(isinstance(p, dict) for p in parts)
        ):
            raise ClientError(
                EXIT_USAGE,
                'invalid_artifacts',
                'Artifact requires non-empty artifactId and object parts list',
            )
        out.append(dict(item))
    return out


def _read_text_input(*, from_stdin: bool, file_path: str | None) -> str:
    if from_stdin:
        raw = sys.stdin.buffer.read(MAX_INPUT_FILE_BYTES + 1)
        if len(raw) > MAX_INPUT_FILE_BYTES:
            raise ClientError(
                EXIT_USAGE,
                'input_too_large',
                f'Stdin message text exceeds {MAX_INPUT_FILE_BYTES} bytes',
            )
    elif file_path is not None:
        raw = _read_private_regular_file(
            Path(file_path),
            'text file',
            max_bytes=MAX_INPUT_FILE_BYTES,
        )
    else:
        raise ClientError(
            EXIT_USAGE,
            'missing_text_input',
            'Provide message text via --text-stdin or --text-file',
        )
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise ClientError(EXIT_USAGE, 'invalid_text', 'Message text must be valid UTF-8') from None
    return _validate_message_text(text)


def _read_json_file(path_str: str, label: str) -> object:
    raw = _read_private_regular_file(Path(path_str), label, max_bytes=MAX_INPUT_FILE_BYTES)
    try:
        return json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ClientError(EXIT_USAGE, 'invalid_json', f'{label} must be valid UTF-8 JSON') from None


def _build_common_parser(*, transport_dest: str = 'surrogate_transport') -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        '--endpoint',
        default=argparse.SUPPRESS,
        help='MCP endpoint URL (or MUSE_CLIENT_ENDPOINT)',
    )
    common.add_argument(
        '--auth-mode',
        choices=('token-file', 'surrogate'),
        default=argparse.SUPPRESS,
        help='Authentication mode (default: token-file)',
    )
    common.add_argument(
        '--token-file',
        default=argparse.SUPPRESS,
        help='Private 0600 Bearer token file (or MUSE_CLIENT_TOKEN_FILE)',
    )
    common.add_argument(
        '--surrogate-env',
        default=argparse.SUPPRESS,
        help='Environment variable name holding an opaque platform surrogate',
    )
    common.add_argument(
        '--surrogate-transport',
        action='append',
        dest=transport_dest,
        choices=('env-proxy', 'transparent-egress'),
        default=argparse.SUPPRESS,
        help='Surrogate transport mode (default: env-proxy, fails closed without HTTPS proxy)',
    )
    common.add_argument(
        '--state-dir',
        default=argparse.SUPPRESS,
        help='Private 0700 directory for client state (or MUSE_CLIENT_STATE_DIR)',
    )
    common.add_argument(
        '--origin',
        default=argparse.SUPPRESS,
        help='Optional explicit Origin header',
    )
    common.add_argument(
        '--timeout',
        type=float,
        default=argparse.SUPPRESS,
        help=f'Request timeout in seconds ({MIN_TIMEOUT}..{MAX_TIMEOUT})',
    )
    common.add_argument(
        '--max-response-bytes',
        type=int,
        default=argparse.SUPPRESS,
        help=f'Maximum response size in bytes (default: {DEFAULT_MAX_RESPONSE_BYTES})',
    )
    common.add_argument(
        '--json',
        action='store_true',
        default=argparse.SUPPRESS,
        help='Compact single-line JSON output',
    )
    return common


def _build_parser() -> argparse.ArgumentParser:
    root_common = _build_common_parser(transport_dest='surrogate_transport_root')
    common = _build_common_parser(transport_dest='surrogate_transport')

    parser = argparse.ArgumentParser(
        description='Optional lightweight stdlib MCP client for Muse A2A.',
        parents=[root_common],
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest='command', required=True)

    sub.add_parser(
        'version',
        parents=[common],
        allow_abbrev=False,
        help='Print client version and protocol info',
    )
    p_doc = sub.add_parser(
        'doctor',
        parents=[common],
        allow_abbrev=False,
        help='Validate client config safely',
    )
    p_doc.add_argument(
        '--check-server',
        action='store_true',
        help='Also run initialize and tools/list against the endpoint',
    )
    sub.add_parser(
        'list-tools',
        parents=[common],
        allow_abbrev=False,
        help='List server MCP tools',
    )
    sub.add_parser(
        'state',
        parents=[common],
        allow_abbrev=False,
        help='Show metadata-only local client state',
    )

    p_list = sub.add_parser(
        'inbox-list',
        parents=[common],
        allow_abbrev=False,
        help='Call MCP inbox_list',
    )
    p_list.add_argument('--offset', type=int, default=0)
    p_list.add_argument('--limit', type=int, default=20)

    p_claim = sub.add_parser(
        'inbox-claim',
        parents=[common],
        allow_abbrev=False,
        help='Call MCP inbox_claim',
    )
    p_claim.add_argument('task_id')

    p_rel = sub.add_parser(
        'inbox-release',
        parents=[common],
        allow_abbrev=False,
        help='Call MCP inbox_release',
    )
    p_rel.add_argument('task_id')

    p_reply = sub.add_parser(
        'inbox-reply',
        parents=[common],
        allow_abbrev=False,
        help='Call MCP inbox_reply',
    )
    p_reply.add_argument('task_id')
    reply_src = p_reply.add_mutually_exclusive_group(required=True)
    reply_src.add_argument('--text-stdin', action='store_true')
    reply_src.add_argument('--text-file')
    p_reply.add_argument('--artifacts-file')
    p_reply.add_argument('--idempotency-key')

    p_send = sub.add_parser(
        'send-message',
        parents=[common],
        allow_abbrev=False,
        help='Call MCP send_message',
    )
    p_send.add_argument('--to', required=True)
    p_send.add_argument('--idempotency-key', required=True)
    send_src = p_send.add_mutually_exclusive_group(required=True)
    send_src.add_argument('--text-stdin', action='store_true')
    send_src.add_argument('--text-file')
    p_send.add_argument('--subject-file')
    p_send.add_argument('--effects', choices=('none', 'external'), default='none')
    p_send.add_argument('--correlation-id')
    p_send.add_argument('--causation-id')
    p_send.add_argument('--traceparent')
    p_send.add_argument('--reconcile', action='store_true')

    p_get = sub.add_parser(
        'get-task',
        parents=[common],
        allow_abbrev=False,
        help='Call MCP get_task',
    )
    p_get.add_argument('task_id')

    return parser


def _build_client_from_args(
    args: argparse.Namespace,
    *,
    surrogate_provider: Callable[[], str] | None = None,
) -> MuseMcpClient:
    endpoint = str(getattr(args, 'endpoint', None) or os.getenv('MUSE_CLIENT_ENDPOINT', '')).strip()
    auth_mode_explicit = getattr(args, 'auth_mode', None)
    auth_mode_cli = str(
        auth_mode_explicit
        if auth_mode_explicit is not None
        else ('surrogate' if surrogate_provider is not None else 'token-file')
    )
    token_file = getattr(args, 'token_file', None) or os.getenv('MUSE_CLIENT_TOKEN_FILE')
    surrogate_env = getattr(args, 'surrogate_env', None)
    raw_root_transports = getattr(args, 'surrogate_transport_root', None)
    raw_sub_transports = getattr(args, 'surrogate_transport', None)
    surrogate_transports: list[str] = []
    if isinstance(raw_root_transports, list):
        surrogate_transports.extend(raw_root_transports)
    if isinstance(raw_sub_transports, list):
        surrogate_transports.extend(raw_sub_transports)
    surrogate_transport_cli = surrogate_transports[-1] if surrogate_transports else None
    state_dir = str(
        getattr(args, 'state_dir', None) or os.getenv('MUSE_CLIENT_STATE_DIR', '')
    ).strip()
    origin = getattr(args, 'origin', None)
    timeout = float(getattr(args, 'timeout', DEFAULT_TIMEOUT))
    max_bytes = int(getattr(args, 'max_response_bytes', DEFAULT_MAX_RESPONSE_BYTES))

    if not state_dir:
        raise ClientError(
            EXIT_CONFIG,
            'missing_state_dir',
            'Specify --state-dir or MUSE_CLIENT_STATE_DIR',
        )

    authorizer: RequestAuthorizer
    if surrogate_provider is not None:
        if auth_mode_cli != 'surrogate':
            raise ClientError(
                EXIT_CONFIG,
                'conflicting_auth_options',
                'Cannot pass --auth-mode token-file with a surrogate provider',
            )
        if token_file:
            raise ClientError(
                EXIT_CONFIG,
                'conflicting_auth_options',
                'Cannot pass --token-file with a surrogate provider',
            )
        if surrogate_env:
            raise ClientError(
                EXIT_CONFIG,
                'conflicting_auth_options',
                'Cannot pass --surrogate-env with a surrogate provider',
            )
        if any(t != 'env-proxy' for t in surrogate_transports):
            raise ClientError(
                EXIT_CONFIG,
                'conflicting_auth_options',
                'Surrogate provider CLI requires env-proxy transport and rejects '
                'transparent-egress',
            )
        authorizer = SurrogateConnectorAuthorizer(
            surrogate_provider=surrogate_provider,
            transport_mode='env_proxy',
        )
    elif auth_mode_cli == 'token-file':
        if surrogate_env or surrogate_transport_cli is not None:
            raise ClientError(
                EXIT_CONFIG,
                'conflicting_auth_options',
                'Cannot pass surrogate options with --auth-mode token-file',
            )
        if not token_file:
            raise ClientError(
                EXIT_CONFIG,
                'missing_token_file',
                'Specify --token-file or MUSE_CLIENT_TOKEN_FILE',
            )
        authorizer = TokenFileAuthorizer(token_file)
    else:
        if token_file:
            raise ClientError(
                EXIT_CONFIG,
                'conflicting_auth_options',
                'Cannot pass --token-file with --auth-mode surrogate',
            )
        if not surrogate_env:
            raise ClientError(
                EXIT_CONFIG,
                'missing_surrogate_env',
                'Specify --surrogate-env with --auth-mode surrogate',
            )
        transport_mode = (
            'transparent_egress'
            if surrogate_transport_cli == 'transparent-egress'
            else 'env_proxy'
        )
        authorizer = SurrogateConnectorAuthorizer(
            env_var=str(surrogate_env),
            transport_mode=transport_mode,
        )

    session = McpSession(
        endpoint,
        authorizer,
        timeout=timeout,
        max_response_bytes=max_bytes,
        origin=str(origin) if origin is not None else None,
    )
    state = ClientStateStore(state_dir)
    return MuseMcpClient(session, state)


def _emit(payload: Mapping[str, object], *, compact: bool, stream: TextIO | None = None) -> None:
    target = sys.stdout if stream is None else stream
    text = json.dumps(payload, indent=None if compact else 2)
    print(text, file=target)


def main(
    argv: list[str] | None = None,
    *,
    surrogate_provider: Callable[[], str] | None = None,
) -> int:
    os.umask(0o077)
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE

    compact = bool(getattr(args, 'json', False))
    try:
        if args.command == 'version':
            _emit(
                {
                    'ok': True,
                    'name': CLIENT_NAME,
                    'version': CLIENT_VERSION,
                    'protocol_version': MCP_PROTOCOL_VERSION,
                    'allowed_tools': sorted(ALLOWED_TOOLS),
                },
                compact=compact,
            )
            return EXIT_OK

        client = _build_client_from_args(args, surrogate_provider=surrogate_provider)
        if args.command == 'doctor':
            result = client.doctor(check_server=bool(args.check_server))
        elif args.command == 'list-tools':
            result = client.list_tools()
        elif args.command == 'state':
            result = {
                'ok': True,
                'endpoint': client.session.endpoint,
                **client.state.summary(client.session.endpoint),
            }
        elif args.command == 'inbox-list':
            result = client.inbox_list(offset=args.offset, limit=args.limit)
        elif args.command == 'inbox-claim':
            result = client.inbox_claim(args.task_id)
        elif args.command == 'inbox-release':
            result = client.inbox_release(args.task_id)
        elif args.command == 'inbox-reply':
            reply_text = _read_text_input(
                from_stdin=bool(args.text_stdin),
                file_path=args.text_file,
            )
            artifacts: list[dict[str, object]] | None = None
            if args.artifacts_file is not None:
                artifacts = _validate_artifacts(_read_json_file(args.artifacts_file, 'artifacts'))
            result = client.inbox_reply(
                args.task_id,
                reply_text,
                idempotencykey=args.idempotency_key,
                artifacts=artifacts,
            )
        elif args.command == 'send-message':
            send_text = _read_text_input(
                from_stdin=bool(args.text_stdin),
                file_path=args.text_file,
            )
            subject: dict[str, object] | None = None
            if args.subject_file is not None:
                raw_subj = _read_json_file(args.subject_file, 'subject file')
                if not isinstance(raw_subj, dict):
                    raise ClientError(
                        EXIT_USAGE,
                        'invalid_subject',
                        'subject file must contain a JSON object',
                    )
                subject = dict(raw_subj)
            result = client.send_message(
                args.to,
                send_text,
                args.idempotency_key,
                subject=subject,
                effects=args.effects,
                correlationid=args.correlation_id,
                causationid=args.causation_id,
                traceparent=args.traceparent,
                reconcile=bool(args.reconcile),
            )
        else:
            result = client.get_task(args.task_id)

        _emit(result, compact=compact)
        return EXIT_OK
    except ClientError as exc:
        _emit(exc.to_payload(), compact=compact, stream=sys.stderr)
        return exc.exit_code
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        err = ClientError(
            EXIT_CONFIG,
            'local_error',
            'Check client configuration, arguments, and private file permissions',
        )
        _emit(err.to_payload(), compact=compact, stream=sys.stderr)
        return err.exit_code


if __name__ == '__main__':
    sys.exit(main())
