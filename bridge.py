"""Local OpenAI-compatible STT HTTP bridge for TypeWhisper.

Listens on loopback (default 127.0.0.1:8979) and translates OpenAI
/v1/audio/transcriptions requests into local TypeWhisper /v1/transcribe calls.
Uses Python 3.10+ standard library only (zero external dependencies).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import email.parser
import email.policy
import email.utils
from http import HTTPStatus
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
import urllib.request
import uuid

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8979
DEFAULT_MAX_BODY_BYTES = 64 * 1024 * 1024  # 64 MiB
REQUEST_SOCKET_TIMEOUT_SECONDS = 30.0
MAX_CHUNKED_TRAILER_LINES = 64
STATUS_TIMEOUT_SECONDS = 5.0
TRANSCRIBE_TIMEOUT_SECONDS = 120.0
MODEL_ALIASES = frozenset({"", "typewhisper", "active", "default", "whisper-1"})
SUPPORTED_RESPONSE_FORMATS = frozenset({"json", "text", "verbose_json"})


def _is_loopback_hostname(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.strip().lower().rstrip(".")
    if host == "localhost":
        return True
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _extract_host_without_port(host_header: str) -> str:
    raw = host_header.strip()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[: end + 1] if end != -1 else raw
    if raw.count(":") == 1:
        return raw.split(":", 1)[0]
    return raw

LOGGER = logging.getLogger("typewhisper_bridge")


class BridgeError(Exception):
    """Structured error mapped to an OpenAI-compatible HTTP error response."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        code: str | None = None,
        param: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.error_type = error_type
        self.code = code
        self.param = param


@dataclass(frozen=True)
class MultipartPart:
    name: str
    filename: str | None
    content_type: str | None
    data: bytes


@dataclass(frozen=True)
class DiscoveryInfo:
    base_url: str
    token: str | None
    requires_authentication: bool
    api_version: str | None = None
    pid: int | None = None


def default_discovery_path() -> Path:
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / "TypeWhisper"
            / "api-discovery.json"
        )
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "TypeWhisper-WinUI" / "api-discovery.json"
        return Path.home() / "AppData" / "Local" / "TypeWhisper-WinUI" / "api-discovery.json"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else (Path.home() / ".local" / "share")
    return base / "TypeWhisper" / "api-discovery.json"


def default_log_path() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / "typewhisper-openai-bridge" / "bridge.log"
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "typewhisper-openai-bridge" / "bridge.log"
        return Path.home() / "AppData" / "Local" / "typewhisper-openai-bridge" / "bridge.log"
    xdg_state = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg_state) if xdg_state else (Path.home() / ".local" / "state")
    return base / "typewhisper-openai-bridge" / "bridge.log"


def configure_logging(log_path: Path, *, console: bool = False) -> None:
    LOGGER.setLevel(logging.INFO)
    LOGGER.handlers.clear()
    LOGGER.propagate = False

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            filename=str(log_path),
            maxBytes=1_048_576,
            backupCount=2,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        LOGGER.addHandler(file_handler)
    except OSError:
        # Never crash under pythonw.exe if the log file cannot be opened.
        LOGGER.addHandler(logging.NullHandler())

    if console and sys.stderr is not None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        LOGGER.addHandler(stream_handler)


def extract_multipart_boundary(content_type: str) -> bytes:
    if not content_type:
        raise BridgeError(
            HTTPStatus.BAD_REQUEST,
            "Missing Content-Type header; expected multipart/form-data.",
            code="missing_content_type",
        )
    header_msg = email.parser.HeaderParser(policy=email.policy.default).parsestr(
        f"Content-Type: {content_type}\r\n"
    )
    mime_type = (header_msg.get_content_type() or "").lower()
    if mime_type != "multipart/form-data":
        raise BridgeError(
            HTTPStatus.BAD_REQUEST,
            f"Unsupported Content-Type '{mime_type}'; expected multipart/form-data.",
            code="invalid_content_type",
        )
    boundary_param = header_msg.get_param("boundary", header="content-type")
    if not boundary_param:
        raise BridgeError(
            HTTPStatus.BAD_REQUEST,
            "Missing multipart boundary parameter in Content-Type header.",
            code="missing_boundary",
        )
    boundary_str = email.utils.collapse_rfc2231_value(boundary_param).strip()
    if not boundary_str:
        raise BridgeError(
            HTTPStatus.BAD_REQUEST,
            "Empty multipart boundary parameter in Content-Type header.",
            code="invalid_boundary",
        )
    try:
        return boundary_str.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise BridgeError(
            HTTPStatus.BAD_REQUEST,
            "Invalid non-ASCII characters in multipart boundary.",
            code="invalid_boundary",
        ) from exc


def parse_multipart_form_data(content_type: str, body: bytes) -> list[MultipartPart]:
    """Parse RFC 7578 multipart/form-data preserving exact binary payloads."""
    boundary = extract_multipart_boundary(content_type)
    delim = b"--" + boundary

    start_idx = body.find(delim)
    if start_idx == -1:
        raise BridgeError(
            HTTPStatus.BAD_REQUEST,
            "Malformed multipart body: initial boundary not found.",
            code="invalid_multipart",
        )

    pos = start_idx + len(delim)
    if body[pos : pos + 2] == b"--":
        return []
    if body[pos : pos + 2] == b"\r\n":
        pos += 2
    elif body[pos : pos + 1] == b"\n":
        pos += 1
    else:
        raise BridgeError(
            HTTPStatus.BAD_REQUEST,
            "Malformed multipart body: invalid delimiter line ending.",
            code="invalid_multipart",
        )

    parts: list[MultipartPart] = []
    header_parser = email.parser.BytesHeaderParser(policy=email.policy.default)

    while True:
        search_from = pos
        while True:
            idx = body.find(delim, search_from)
            if idx == -1:
                raise BridgeError(
                    HTTPStatus.BAD_REQUEST,
                    "Malformed multipart body: closing boundary not found.",
                    code="invalid_multipart",
                )
            if idx >= 2 and body[idx - 2 : idx] == b"\r\n":
                part_end = idx - 2
            elif idx >= 1 and body[idx - 1 : idx] == b"\n":
                part_end = idx - 1
            else:
                search_from = idx + 1
                continue

            after = idx + len(delim)
            tail = body[after : after + 2]
            if (
                tail.startswith(b"--")
                or tail.startswith(b"\r\n")
                or tail.startswith(b"\n")
                or after == len(body)
            ):
                break
            search_from = idx + 1

        part_raw = body[pos:part_end]
        crlf_idx = part_raw.find(b"\r\n\r\n")
        lf_idx = part_raw.find(b"\n\n")
        if crlf_idx != -1 and (lf_idx == -1 or crlf_idx <= lf_idx):
            sep_idx, sep_len = crlf_idx, 4
        elif lf_idx != -1:
            sep_idx, sep_len = lf_idx, 2
        else:
            raise BridgeError(
                HTTPStatus.BAD_REQUEST,
                "Malformed multipart part: missing header separator.",
                code="invalid_multipart",
            )

        headers_raw = part_raw[:sep_idx]
        payload = part_raw[sep_idx + sep_len :]

        msg = header_parser.parsebytes(headers_raw)
        disp = msg.get("Content-Disposition")
        if disp is None:
            raise BridgeError(
                HTTPStatus.BAD_REQUEST,
                "Malformed multipart part: missing Content-Disposition header.",
                code="invalid_multipart",
            )
        name_param = msg.get_param("name", header="content-disposition")
        if not name_param:
            raise BridgeError(
                HTTPStatus.BAD_REQUEST,
                "Malformed multipart part: missing field name.",
                code="invalid_multipart",
            )
        field_name = email.utils.collapse_rfc2231_value(name_param)
        filename = msg.get_filename()
        part_ct = msg.get_content_type() if msg.get("Content-Type") is not None else None
        parts.append(
            MultipartPart(
                name=field_name,
                filename=filename,
                content_type=part_ct,
                data=payload,
            )
        )

        after = idx + len(delim)
        if body[after : after + 2] == b"--":
            break
        if body[after : after + 2] == b"\r\n":
            pos = after + 2
        elif body[after : after + 1] == b"\n":
            pos = after + 1
        else:
            break

    return parts


def _sanitize_header_value(value: str) -> str:
    return value.replace("\r", "").replace("\n", "").replace('"', "_")


def build_multipart_form_data(
    *,
    file_bytes: bytes,
    filename: str,
    file_content_type: str,
    fields: dict[str, str],
) -> tuple[str, bytes]:
    boundary = f"----TypeWhisperBridge{uuid.uuid4().hex}"
    safe_filename = _sanitize_header_value(filename or "audio.wav")
    safe_ct = _sanitize_header_value(file_content_type or "audio/wav")

    chunks: list[bytes] = [
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_filename}"\r\n'
            f"Content-Type: {safe_ct}\r\n\r\n"
        ).encode("utf-8"),
        file_bytes,
        b"\r\n",
    ]
    for key, val in fields.items():
        safe_key = _sanitize_header_value(key)
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{safe_key}"\r\n\r\n'
                f"{val}\r\n"
            ).encode("utf-8")
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def load_discovery(discovery_path: Path) -> DiscoveryInfo:
    """Dynamically read TypeWhisper's api-discovery.json on every request."""
    if not discovery_path.is_file():
        LOGGER.warning("TypeWhisper discovery file not found at '%s'.", discovery_path)
        raise BridgeError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "TypeWhisper discovery file not found. "
            "Ensure TypeWhisper is running with HTTP API enabled.",
            error_type="service_unavailable",
            code="typewhisper_discovery_missing",
        )
    try:
        raw = discovery_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("Failed to read TypeWhisper discovery file '%s': %s", discovery_path, exc)
        raise BridgeError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "Failed to read TypeWhisper discovery file.",
            error_type="service_unavailable",
            code="typewhisper_discovery_invalid",
        ) from exc

    if not isinstance(data, dict):
        raise BridgeError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "Invalid TypeWhisper discovery JSON structure.",
            error_type="service_unavailable",
            code="typewhisper_discovery_invalid",
        )

    base_url = data.get("base_url")
    if not base_url:
        host = data.get("host") or "127.0.0.1"
        port = data.get("port")
        if not port:
            raise BridgeError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "TypeWhisper discovery file is missing base_url and port.",
                error_type="service_unavailable",
                code="typewhisper_discovery_invalid",
            )
        base_url = f"http://{host}:{port}"

    base_url = str(base_url).rstrip("/")
    parsed = urlparse(base_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or not _is_loopback_hostname(parsed.hostname)
    ):
        LOGGER.warning("Rejected non-loopback or invalid TypeWhisper base_url: %s", base_url)
        raise BridgeError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "TypeWhisper discovery file contains an invalid or non-loopback base_url.",
            error_type="service_unavailable",
            code="typewhisper_discovery_invalid",
        )

    token_raw = data.get("token")
    token = str(token_raw).strip() if token_raw else None
    requires_auth = bool(data.get("requires_authentication", bool(token)))
    api_version = str(data["api_version"]) if data.get("api_version") is not None else None
    pid_raw = data.get("pid")
    pid = int(pid_raw) if isinstance(pid_raw, int) else None

    return DiscoveryInfo(
        base_url=base_url,
        token=token,
        requires_authentication=requires_auth,
        api_version=api_version,
        pid=pid,
    )


def _extract_upstream_error_message(body_bytes: bytes, fallback: str) -> tuple[str, str | None]:
    text = body_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return fallback, None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text[:500], None
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or fallback)
            code = str(err["code"]) if err.get("code") is not None else None
            return msg, code
        if isinstance(err, str):
            return err, None
        if "message" in parsed:
            return str(parsed["message"]), None
    return text[:500], None


class TypeWhisperClient:
    """Thin loopback HTTP client for TypeWhisper's local HTTP API."""

    def __init__(self, discovery_path: Path) -> None:
        self.discovery_path = discovery_path
        # Explicitly disable proxies so local VPN/proxy tools cannot hijack 127.0.0.1.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _auth_headers(self, disc: DiscoveryInfo) -> dict[str, str]:
        headers: dict[str, str] = {}
        if disc.token:
            headers["Authorization"] = f"Bearer {disc.token}"
        return headers

    def _request_json(
        self,
        disc: DiscoveryInfo,
        method: str,
        path: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = STATUS_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        req_headers = self._auth_headers(disc)
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(
            f"{disc.base_url}{path}",
            data=data,
            headers=req_headers,
            method=method,
        )
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
        except HTTPError as exc:
            err_body = exc.read() if exc.fp is not None else b""
            msg, code = _extract_upstream_error_message(
                err_body, f"TypeWhisper returned HTTP {exc.code}."
            )
            if 400 <= exc.code < 500:
                raise BridgeError(
                    exc.code,
                    msg,
                    error_type="upstream_error",
                    code=code or f"typewhisper_http_{exc.code}",
                ) from exc
            raise BridgeError(
                HTTPStatus.BAD_GATEWAY,
                f"TypeWhisper server error (HTTP {exc.code}): {msg}",
                error_type="bad_gateway",
                code=code or "typewhisper_server_error",
            ) from exc
        except (URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            raise BridgeError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"TypeWhisper HTTP API unreachable at {disc.base_url}: {exc}",
                error_type="service_unavailable",
                code="typewhisper_unreachable",
            ) from exc

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BridgeError(
                HTTPStatus.BAD_GATEWAY,
                "TypeWhisper returned invalid JSON response.",
                error_type="bad_gateway",
                code="typewhisper_invalid_json",
            ) from exc

        if not isinstance(parsed, dict):
            raise BridgeError(
                HTTPStatus.BAD_GATEWAY,
                "TypeWhisper returned unexpected non-object JSON response.",
                error_type="bad_gateway",
                code="typewhisper_invalid_json",
            )
        return parsed

    def get_status(self) -> tuple[DiscoveryInfo, dict[str, Any]]:
        disc = load_discovery(self.discovery_path)
        status_data = self._request_json(
            disc, "GET", "/v1/status", timeout=STATUS_TIMEOUT_SECONDS
        )
        return disc, status_data

    def get_models(self) -> tuple[DiscoveryInfo, dict[str, Any]]:
        disc = load_discovery(self.discovery_path)
        try:
            models_data = self._request_json(
                disc, "GET", "/v1/models", timeout=STATUS_TIMEOUT_SECONDS
            )
            return disc, models_data
        except BridgeError as exc:
            if exc.status in (HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED):
                status_data = self._request_json(
                    disc, "GET", "/v1/status", timeout=STATUS_TIMEOUT_SECONDS
                )
                return disc, status_data
            raise

    def transcribe(
        self,
        *,
        file_bytes: bytes,
        filename: str,
        file_content_type: str,
        language: str | None,
        prompt: str | None,
        model: str | None,
    ) -> dict[str, Any]:
        disc = load_discovery(self.discovery_path)

        def _send(include_prompt: bool) -> dict[str, Any]:
            fields: dict[str, str] = {"response_format": "json"}
            if language:
                fields["language"] = language
            if include_prompt and prompt:
                fields["prompt"] = prompt
            if model:
                fields["model"] = model
            ct, body = build_multipart_form_data(
                file_bytes=file_bytes,
                filename=filename,
                file_content_type=file_content_type,
                fields=fields,
            )
            return self._request_json(
                disc,
                "POST",
                "/v1/transcribe",
                data=body,
                headers={"Content-Type": ct},
                timeout=TRANSCRIBE_TIMEOUT_SECONDS,
            )

        try:
            return _send(include_prompt=bool(prompt))
        except BridgeError as exc:
            if (
                prompt
                and exc.status == HTTPStatus.BAD_REQUEST
                and "unsupported request option" in exc.message.lower()
            ):
                LOGGER.info(
                    "TypeWhisper rejected optional 'prompt' parameter; retrying without prompt."
                )
                return _send(include_prompt=False)
            raise


def build_openai_error(
    message: str,
    *,
    error_type: str = "invalid_request_error",
    code: str | None = None,
    param: str | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": error_type,
            "param": param,
            "code": code,
        }
    }


def format_verbose_json(upstream: dict[str, Any]) -> dict[str, Any]:
    segments_raw = upstream.get("segments")
    segments: list[dict[str, Any]] = []
    if isinstance(segments_raw, list):
        for idx, seg in enumerate(segments_raw):
            if isinstance(seg, dict):
                segments.append(
                    {
                        "id": idx,
                        "start": seg.get("start", 0.0),
                        "end": seg.get("end", 0.0),
                        "text": str(seg.get("text", "")),
                    }
                )
    return {
        "task": "transcribe",
        "language": upstream.get("language"),
        "duration": upstream.get("duration"),
        "text": str(upstream.get("text", "")),
        "segments": segments,
    }


def normalize_model(raw_model: str | None) -> str | None:
    if raw_model is None:
        return None
    cleaned = raw_model.strip()
    if cleaned.lower() in MODEL_ALIASES:
        return None
    return cleaned


def normalize_language(raw_language: str | None) -> str | None:
    if raw_language is None:
        return None
    cleaned = raw_language.strip()
    if not cleaned or cleaned.lower() == "auto":
        return None
    return cleaned


class BridgeServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        discovery_path: Path,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        cors_origin: str | None = None,
    ) -> None:
        self.client = TypeWhisperClient(discovery_path)
        self.max_body_bytes = max_body_bytes
        self.cors_origin = (cors_origin or "").strip() or None
        self.bind_host = server_address[0]
        super().__init__(server_address, BridgeRequestHandler)


class BridgeRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.request.settimeout(REQUEST_SOCKET_TIMEOUT_SECONDS)

    @property
    def bridge_server(self) -> BridgeServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default stderr writes (critical under pythonw.exe).
        LOGGER.info("HTTP %s - %s", self.address_string(), format % args)

    def _validate_host_header(self) -> None:
        host_header = self.headers.get("Host")
        if not host_header:
            return
        hostname = _extract_host_without_port(host_header)
        if _is_loopback_hostname(hostname):
            return
        if hostname.lower() == self.bridge_server.bind_host.lower():
            return
        raise BridgeError(
            HTTPStatus.FORBIDDEN,
            "Rejected non-loopback Host header.",
            error_type="forbidden",
            code="invalid_host",
        )

    def _send_common_headers(self, content_type: str, content_length: int) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(content_length))
        if self.bridge_server.cors_origin:
            self.send_header("Access-Control-Allow-Origin", self.bridge_server.cors_origin)
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Vary", "Origin")
        self.send_header("Connection", "close")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_common_headers("application/json; charset=utf-8", len(body))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self._send_common_headers("text/plain; charset=utf-8", len(body))
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, err: BridgeError) -> None:
        self._send_json(
            err.status,
            build_openai_error(
                err.message,
                error_type=err.error_type,
                code=err.code,
                param=err.param,
            ),
        )

    def _read_request_body(self) -> bytes:
        max_bytes = self.bridge_server.max_body_bytes
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            return self._read_chunked_body(max_bytes)

        content_length_raw = self.headers.get("Content-Length")
        if content_length_raw is None:
            raise BridgeError(
                HTTPStatus.LENGTH_REQUIRED,
                "Missing Content-Length header.",
                code="missing_content_length",
            )
        try:
            content_length = int(content_length_raw.strip())
        except ValueError as exc:
            raise BridgeError(
                HTTPStatus.BAD_REQUEST,
                "Invalid Content-Length header.",
                code="invalid_content_length",
            ) from exc
        if content_length < 0:
            raise BridgeError(
                HTTPStatus.BAD_REQUEST,
                "Negative Content-Length header.",
                code="invalid_content_length",
            )
        if content_length > max_bytes:
            raise BridgeError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"Request body exceeds maximum allowed size of {max_bytes} bytes.",
                code="payload_too_large",
            )
        body = self.rfile.read(content_length)
        if len(body) != content_length:
            raise BridgeError(
                HTTPStatus.BAD_REQUEST,
                "Truncated request body: received fewer bytes than Content-Length.",
                code="truncated_body",
            )
        return body

    def _read_chunked_body(self, max_bytes: int) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            size_line = self.rfile.readline(65536)
            if not size_line:
                raise BridgeError(
                    HTTPStatus.BAD_REQUEST,
                    "Unexpected EOF while reading chunked request body.",
                    code="invalid_chunked_body",
                )
            size_token = size_line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_token, 16)
            except ValueError as exc:
                raise BridgeError(
                    HTTPStatus.BAD_REQUEST,
                    "Invalid chunk size in chunked request body.",
                    code="invalid_chunked_body",
                ) from exc
            if chunk_size < 0:
                raise BridgeError(
                    HTTPStatus.BAD_REQUEST,
                    "Negative chunk size in chunked request body.",
                    code="invalid_chunked_body",
                )
            if chunk_size == 0:
                # Consume trailing headers / final CRLF with a safety bound.
                for _ in range(MAX_CHUNKED_TRAILER_LINES):
                    trailer = self.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                else:
                    raise BridgeError(
                        HTTPStatus.BAD_REQUEST,
                        "Too many trailer headers in chunked request body.",
                        code="invalid_chunked_body",
                    )
                break
            total += chunk_size
            if total > max_bytes:
                raise BridgeError(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    f"Request body exceeds maximum allowed size of {max_bytes} bytes.",
                    code="payload_too_large",
                )
            data = self.rfile.read(chunk_size)
            if len(data) != chunk_size:
                raise BridgeError(
                    HTTPStatus.BAD_REQUEST,
                    "Truncated chunk in chunked request body.",
                    code="invalid_chunked_body",
                )
            chunks.append(data)
            crlf = self.rfile.read(2)
            if crlf != b"\r\n":
                raise BridgeError(
                    HTTPStatus.BAD_REQUEST,
                    "Malformed chunk terminator in chunked request body.",
                    code="invalid_chunked_body",
                )
        return b"".join(chunks)

    def do_OPTIONS(self) -> None:
        try:
            self._validate_host_header()
        except BridgeError as exc:
            self._send_error_json(exc)
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_common_headers("text/plain; charset=utf-8", 0)
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            self._validate_host_header()
            if path == "/health":
                self._handle_health()
            elif path in ("/v1/models", "/models"):
                self._handle_models()
            else:
                raise BridgeError(
                    HTTPStatus.NOT_FOUND,
                    f"Unknown endpoint: {path}",
                    code="not_found",
                )
        except BridgeError as exc:
            self._send_error_json(exc)
        except Exception as exc:  # pragma: no cover - safety net
            LOGGER.exception("Unhandled error in GET %s", path)
            self._send_error_json(
                BridgeError(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    f"Internal bridge error: {exc}",
                    error_type="server_error",
                    code="internal_error",
                )
            )

    def do_POST(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            self._validate_host_header()
            if path in ("/v1/audio/transcriptions", "/audio/transcriptions"):
                self._handle_transcriptions()
            else:
                raise BridgeError(
                    HTTPStatus.NOT_FOUND,
                    f"Unknown endpoint: {path}",
                    code="not_found",
                )
        except BridgeError as exc:
            self._send_error_json(exc)
        except Exception as exc:  # pragma: no cover - safety net
            LOGGER.exception("Unhandled error in POST %s", path)
            self._send_error_json(
                BridgeError(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    f"Internal bridge error: {exc}",
                    error_type="server_error",
                    code="internal_error",
                )
            )

    def _handle_health(self) -> None:
        try:
            disc, upstream = self.bridge_server.client.get_status()
        except BridgeError as exc:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "status": "degraded",
                    "bridge": "typewhisper-openai-bridge",
                    "error": exc.message,
                    "code": exc.code,
                },
            )
            return

        self._send_json(
            HTTPStatus.OK,
            {
                "status": "ok",
                "bridge": "typewhisper-openai-bridge",
                "upstream_url": disc.base_url,
                "upstream": upstream,
            },
        )

    def _handle_models(self) -> None:
        models: list[dict[str, Any]] = [
            {
                "id": "typewhisper",
                "object": "model",
                "created": 0,
                "owned_by": "typewhisper",
            }
        ]
        seen_ids = {"typewhisper"}

        try:
            _, payload = self.bridge_server.client.get_models()
        except BridgeError as exc:
            LOGGER.warning("Upstream /v1/models unavailable; returning alias only: %s", exc.message)
        else:
            upstream_models = payload.get("models")
            if isinstance(upstream_models, list):
                for item in upstream_models:
                    if not isinstance(item, dict):
                        continue
                    raw_id = item.get("id")
                    model_id = raw_id.strip() if isinstance(raw_id, str) else ""
                    if model_id and model_id not in seen_ids:
                        seen_ids.add(model_id)
                        raw_engine = item.get("engine")
                        owned_by = raw_engine.strip() if isinstance(raw_engine, str) and raw_engine.strip() else "typewhisper"
                        models.append(
                            {
                                "id": model_id,
                                "object": "model",
                                "created": 0,
                                "owned_by": owned_by,
                            }
                        )
            raw_active = payload.get("model")
            active_model = raw_active.strip() if isinstance(raw_active, str) else ""
            if active_model and active_model not in seen_ids:
                seen_ids.add(active_model)
                raw_engine = payload.get("engine")
                owned_by = raw_engine.strip() if isinstance(raw_engine, str) and raw_engine.strip() else "typewhisper"
                models.append(
                    {
                        "id": active_model,
                        "object": "model",
                        "created": 0,
                        "owned_by": owned_by,
                    }
                )

        self._send_json(HTTPStatus.OK, {"object": "list", "data": models})

    def _handle_transcriptions(self) -> None:
        body = self._read_request_body()
        content_type = self.headers.get("Content-Type") or ""
        parts = parse_multipart_form_data(content_type, body)

        file_part: MultipartPart | None = None
        text_fields: dict[str, str] = {}
        for part in parts:
            if part.name == "file" and file_part is None:
                file_part = part
            elif part.name not in text_fields:
                text_fields[part.name] = part.data.decode("utf-8", errors="replace")

        if file_part is None:
            raise BridgeError(
                HTTPStatus.BAD_REQUEST,
                "Missing required multipart field 'file'.",
                param="file",
                code="missing_file",
            )
        if not file_part.data:
            raise BridgeError(
                HTTPStatus.BAD_REQUEST,
                "Uploaded audio 'file' is empty.",
                param="file",
                code="empty_file",
            )

        response_format = (text_fields.get("response_format") or "json").strip().lower()
        if response_format not in SUPPORTED_RESPONSE_FORMATS:
            raise BridgeError(
                HTTPStatus.BAD_REQUEST,
                f"Unsupported response_format '{response_format}'. "
                "Supported formats: json, text, verbose_json.",
                param="response_format",
                code="unsupported_response_format",
            )

        model = normalize_model(text_fields.get("model"))
        language = normalize_language(text_fields.get("language"))
        prompt_raw = (text_fields.get("prompt") or "").strip()
        prompt = prompt_raw or None

        upstream = self.bridge_server.client.transcribe(
            file_bytes=file_part.data,
            filename=file_part.filename or "audio.wav",
            file_content_type=file_part.content_type or "audio/wav",
            language=language,
            prompt=prompt,
            model=model,
        )

        text = str(upstream.get("text", ""))
        if response_format == "text":
            self._send_text(HTTPStatus.OK, text)
        elif response_format == "verbose_json":
            self._send_json(HTTPStatus.OK, format_verbose_json(upstream))
        else:
            self._send_json(HTTPStatus.OK, {"text": text})


def _env_str(name: str, default: str) -> str:
    val = os.environ.get(name)
    return val.strip() if val and val.strip() else default


def _env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if not val or not val.strip():
        return default
    return int(val.strip())


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Local OpenAI-compatible STT HTTP bridge for TypeWhisper."
    )
    parser.add_argument(
        "--host",
        default=_env_str("TW_BRIDGE_HOST", DEFAULT_HOST),
        help=f"Bind address (default: {DEFAULT_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_env_int("TW_BRIDGE_PORT", DEFAULT_PORT),
        help=f"Bind port (default: {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--discovery-path",
        type=Path,
        default=Path(_env_str("TW_DISCOVERY_PATH", str(default_discovery_path()))),
        help="Path to TypeWhisper api-discovery.json.",
    )
    parser.add_argument(
        "--log-path",
        type=Path,
        default=Path(_env_str("TW_BRIDGE_LOG_PATH", str(default_log_path()))),
        help="Path to rotating log file.",
    )
    parser.add_argument(
        "--max-body-bytes",
        type=int,
        default=_env_int("TW_BRIDGE_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES),
        help=f"Maximum HTTP request body size in bytes (default: {DEFAULT_MAX_BODY_BYTES}).",
    )
    parser.add_argument(
        "--cors-origin",
        default=os.environ.get("TW_BRIDGE_CORS_ORIGIN", "").strip() or None,
        help="Optional explicit Access-Control-Allow-Origin header value (disabled by default).",
    )
    parser.add_argument(
        "--console",
        action="store_true",
        help="Also emit logs to stderr.",
    )
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535):
        parser.error("--port must be between 1 and 65535.")
    if args.max_body_bytes <= 0:
        parser.error("--max-body-bytes must be a positive integer.")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    configure_logging(args.log_path, console=args.console)
    try:
        server = BridgeServer(
            (args.host, args.port),
            discovery_path=args.discovery_path,
            max_body_bytes=args.max_body_bytes,
            cors_origin=args.cors_origin,
        )
    except OSError as exc:
        LOGGER.error("Failed to bind http://%s:%d: %s", args.host, args.port, exc)
        return 1

    LOGGER.info(
        "Starting typewhisper-openai-bridge on http://%s:%d (discovery=%s)",
        args.host,
        args.port,
        args.discovery_path,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("Shutdown requested via KeyboardInterrupt.")
    finally:
        server.server_close()
        LOGGER.info("typewhisper-openai-bridge stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
