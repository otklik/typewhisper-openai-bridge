"""Unit and integration tests for typewhisper-openai-bridge (stdlib only)."""

from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
from typing import Any
import unittest
from urllib.error import HTTPError
import urllib.request

import bridge


class MockTypeWhisperState:
    def __init__(self) -> None:
        self.expected_token = "initial-token-123"
        self.reject_prompt = False
        self.last_requests: list[dict[str, Any]] = []
        self.models_response: dict[str, Any] = {
            "status": "ready",
            "engine": "gigaam",
            "model": "gigaam-v3-e2e-rnnt",
            "models": [
                {
                    "id": "gigaam-v3-e2e-rnnt",
                    "engine": "gigaam",
                    "active": True,
                }
            ],
        }


class MockTypeWhisperServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        self.state = MockTypeWhisperState()
        super().__init__(("127.0.0.1", 0), MockTypeWhisperHandler)


class MockTypeWhisperHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def state(self) -> MockTypeWhisperState:
        return self.server.state  # type: ignore[attr-defined]

    def _check_auth(self) -> bool:
        auth = self.headers.get("Authorization")
        if auth != f"Bearer {self.state.expected_token}":
            body = json.dumps(
                {"error": {"code": "unauthorized", "message": "Invalid bearer token."}}
            ).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False
        return True

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if not self._check_auth():
            return
        if self.path == "/v1/status":
            self._send_json(
                200,
                {
                    "status": "ready",
                    "engine": "gigaam",
                    "model": "gigaam-v3-e2e-rnnt",
                    "api_version": "1.2",
                },
            )
            return
        if self.path == "/v1/models":
            self._send_json(200, self.state.models_response)
            return
        self._send_json(404, {"error": {"code": "not_found", "message": "Not found."}})

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        if self.path != "/v1/transcribe":
            self._send_json(404, {"error": {"code": "not_found", "message": "Not found."}})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        parts = bridge.parse_multipart_form_data(self.headers.get("Content-Type", ""), raw)
        file_part = next((p for p in parts if p.name == "file"), None)
        fields = {
            p.name: p.data.decode("utf-8") for p in parts if p.name != "file"
        }
        self.state.last_requests.append(
            {
                "fields": fields,
                "filename": file_part.filename if file_part else None,
                "content_type": file_part.content_type if file_part else None,
                "file_bytes": file_part.data if file_part else None,
            }
        )

        if self.state.reject_prompt and "prompt" in fields:
            self._send_json(
                400,
                {"error": {"code": "bad_request", "message": "Unsupported request option."}},
            )
            return

        if fields.get("language") == "en":
            self._send_json(
                422,
                {
                    "error": {
                        "code": "error",
                        "message": "The selected model does not support this language.",
                    }
                },
            )
            return

        self._send_json(
            200,
            {
                "text": "Привет, мир!",
                "engine": "gigaam",
                "model": fields.get("model") or "gigaam-v3-e2e-rnnt",
                "duration": 1.25,
                "processing_time": 0.12,
                "language": fields.get("language") or "ru",
                "segments": [{"text": "Привет, мир!", "start": 0.0, "end": 1.25}],
            },
        )


class MultipartParserTests(unittest.TestCase):
    def test_binary_payload_with_crlf_and_null_bytes_preserved_exact(self) -> None:
        binary_wav = (
            b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00"
            b"\x00\xff\r\n\r\n--not-the-boundary\r\n\x00\x01\x02\r\n"
        )
        ct, body = bridge.build_multipart_form_data(
            file_bytes=binary_wav,
            filename="sample.wav",
            file_content_type="audio/wav",
            fields={"model": "typewhisper", "language": "ru"},
        )
        parts = bridge.parse_multipart_form_data(ct, body)
        by_name = {p.name: p for p in parts}
        self.assertEqual(by_name["file"].data, binary_wav)
        self.assertEqual(by_name["file"].filename, "sample.wav")
        self.assertEqual(by_name["file"].content_type, "audio/wav")
        self.assertEqual(by_name["model"].data, b"typewhisper")
        self.assertEqual(by_name["language"].data, b"ru")


class BridgeIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.discovery_path = Path(self.tmp_dir.name) / "api-discovery.json"

        self.mock_tw = MockTypeWhisperServer()
        self.mock_thread = threading.Thread(target=self.mock_tw.serve_forever, daemon=True)
        self.mock_thread.start()
        self._write_discovery(token=self.mock_tw.state.expected_token)

        self.bridge_server = bridge.BridgeServer(
            ("127.0.0.1", 0),
            discovery_path=self.discovery_path,
            max_body_bytes=64 * 1024,
        )
        self.bridge_thread = threading.Thread(
            target=self.bridge_server.serve_forever, daemon=True
        )
        self.bridge_thread.start()
        self.bridge_url = f"http://127.0.0.1:{self.bridge_server.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.bridge_server.shutdown()
        self.bridge_server.server_close()
        self.mock_tw.shutdown()
        self.mock_tw.server_close()
        self.tmp_dir.cleanup()

    def _write_discovery(self, *, token: str, port: int | None = None) -> None:
        target_port = port if port is not None else self.mock_tw.server_port
        self.discovery_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "token": token,
                    "host": "127.0.0.1",
                    "port": target_port,
                    "base_url": f"http://127.0.0.1:{target_port}",
                    "api_version": "1.2",
                    "requires_authentication": True,
                }
            ),
            encoding="utf-8",
        )

    def _http(
        self,
        method: str,
        path: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str, bytes]:
        req = urllib.request.Request(
            f"{self.bridge_url}{path}",
            data=data,
            headers=headers or {},
            method=method,
        )
        try:
            with self.opener.open(req, timeout=10) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type", ""), exc.read()

    def test_health_ok_and_models_list(self) -> None:
        status, _, raw = self._http("GET", "/health")
        self.assertEqual(status, 200)
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["upstream"]["model"], "gigaam-v3-e2e-rnnt")

        for route in ("/v1/models", "/models"):
            status, _, raw = self._http("GET", route)
            self.assertEqual(status, 200)
            models_data = json.loads(raw.decode("utf-8"))
            ids = [m["id"] for m in models_data["data"]]
            self.assertEqual(ids[0], "typewhisper")
            self.assertIn("gigaam-v3-e2e-rnnt", ids)

    def test_alias_models_omitted_and_explicit_model_forwarded(self) -> None:
        sample = b"RIFF\x00\x00\x00\x00WAVE\r\n\x00\xff"
        for alias in ("", "typewhisper", "active", "default", "whisper-1", "WHISPER-1"):
            self.mock_tw.state.last_requests.clear()
            ct, body = bridge.build_multipart_form_data(
                file_bytes=sample,
                filename="clip.wav",
                file_content_type="audio/wav",
                fields={"model": alias},
            )
            status, _, raw = self._http(
                "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw.decode("utf-8")), {"text": "Привет, мир!"})
            self.assertNotIn("model", self.mock_tw.state.last_requests[-1]["fields"])
            self.assertEqual(self.mock_tw.state.last_requests[-1]["file_bytes"], sample)

        self.mock_tw.state.last_requests.clear()
        ct, body = bridge.build_multipart_form_data(
            file_bytes=sample,
            filename="clip.wav",
            file_content_type="audio/wav",
            fields={"model": "gigaam-v3-e2e-rnnt"},
        )
        status, _, _ = self._http(
            "POST", "/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            self.mock_tw.state.last_requests[-1]["fields"].get("model"),
            "gigaam-v3-e2e-rnnt",
        )

    def test_language_auto_omitted_and_explicit_language_forwarded(self) -> None:
        sample = b"RIFF\x00\x00WAVE"
        ct, body = bridge.build_multipart_form_data(
            file_bytes=sample,
            filename="a.wav",
            file_content_type="audio/wav",
            fields={"language": "auto"},
        )
        status, _, _ = self._http(
            "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 200)
        self.assertNotIn("language", self.mock_tw.state.last_requests[-1]["fields"])

        ct, body = bridge.build_multipart_form_data(
            file_bytes=sample,
            filename="a.wav",
            file_content_type="audio/wav",
            fields={"language": "ru"},
        )
        status, _, _ = self._http(
            "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.mock_tw.state.last_requests[-1]["fields"].get("language"), "ru")

        ct, body = bridge.build_multipart_form_data(
            file_bytes=sample,
            filename="a.wav",
            file_content_type="audio/wav",
            fields={"language": "en"},
        )
        status, _, raw = self._http(
            "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 422)
        err = json.loads(raw.decode("utf-8"))
        self.assertIn("error", err)

    def test_response_formats_json_text_and_verbose_json(self) -> None:
        sample = b"RIFF\x00\x00WAVE"
        ct, body = bridge.build_multipart_form_data(
            file_bytes=sample,
            filename="a.wav",
            file_content_type="audio/wav",
            fields={"response_format": "text"},
        )
        status, resp_ct, raw = self._http(
            "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 200)
        self.assertTrue(resp_ct.startswith("text/plain"))
        self.assertEqual(raw.decode("utf-8"), "Привет, мир!")

        ct, body = bridge.build_multipart_form_data(
            file_bytes=sample,
            filename="a.wav",
            file_content_type="audio/wav",
            fields={"response_format": "verbose_json"},
        )
        status, resp_ct, raw = self._http(
            "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 200)
        self.assertTrue(resp_ct.startswith("application/json"))
        verbose = json.loads(raw.decode("utf-8"))
        self.assertEqual(verbose["task"], "transcribe")
        self.assertEqual(verbose["text"], "Привет, мир!")
        self.assertEqual(verbose["language"], "ru")
        self.assertEqual(len(verbose["segments"]), 1)

    def test_prompt_forwarding_and_retry_fallback(self) -> None:
        sample = b"RIFF\x00\x00WAVE"
        ct, body = bridge.build_multipart_form_data(
            file_bytes=sample,
            filename="a.wav",
            file_content_type="audio/wav",
            fields={"prompt": "Orca, GigaAM"},
        )
        status, _, _ = self._http(
            "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            self.mock_tw.state.last_requests[-1]["fields"].get("prompt"), "Orca, GigaAM"
        )

        self.mock_tw.state.last_requests.clear()
        self.mock_tw.state.reject_prompt = True
        status, _, raw = self._http(
            "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8")), {"text": "Привет, мир!"})
        self.assertEqual(len(self.mock_tw.state.last_requests), 2)
        self.assertIn("prompt", self.mock_tw.state.last_requests[0]["fields"])
        self.assertNotIn("prompt", self.mock_tw.state.last_requests[1]["fields"])

    def test_missing_file_returns_400_and_oversized_returns_413(self) -> None:
        boundary = "----TestNoFile"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="model"\r\n\r\n'
            f"typewhisper\r\n--{boundary}--\r\n"
        ).encode("utf-8")
        status, _, raw = self._http(
            "POST",
            "/v1/audio/transcriptions",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw.decode("utf-8"))["error"]["code"], "missing_file")

        big = b"\x00" * (70 * 1024)
        ct, body = bridge.build_multipart_form_data(
            file_bytes=big,
            filename="big.wav",
            file_content_type="audio/wav",
            fields={},
        )
        status, _, raw = self._http(
            "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(raw.decode("utf-8"))["error"]["code"], "payload_too_large")

    def test_missing_discovery_and_unreachable_upstream_return_503(self) -> None:
        self.discovery_path.unlink()
        status, _, raw = self._http("GET", "/health")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(raw.decode("utf-8"))["status"], "degraded")

        ct, body = bridge.build_multipart_form_data(
            file_bytes=b"WAV",
            filename="a.wav",
            file_content_type="audio/wav",
            fields={},
        )
        status, _, raw = self._http(
            "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 503)
        self.assertIn("error", json.loads(raw.decode("utf-8")))

        # Point discovery to a closed port to simulate TypeWhisper down.
        self._write_discovery(token="x", port=1)
        status, _, _ = self._http("GET", "/health")
        self.assertEqual(status, 503)
        status, _, _ = self._http(
            "POST", "/v1/audio/transcriptions", data=body, headers={"Content-Type": ct}
        )
        self.assertEqual(status, 503)

    def test_dynamic_token_rotation_without_restart(self) -> None:
        self.mock_tw.state.expected_token = "rotated-token-999"
        self._write_discovery(token="rotated-token-999")
        status, _, _ = self._http("GET", "/health")
        self.assertEqual(status, 200)

    def test_chunked_transfer_encoding_upload(self) -> None:
        sample = b"RIFF\x00\x01\x02\x03WAVE\r\nDATA"
        ct, body = bridge.build_multipart_form_data(
            file_bytes=sample,
            filename="chunked.wav",
            file_content_type="audio/wav",
            fields={"model": "typewhisper"},
        )
        chunked_parts = []
        step = 37
        for i in range(0, len(body), step):
            chunk = body[i : i + step]
            chunked_parts.append(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
        chunked_parts.append(b"0\r\n\r\n")
        wire = b"".join(chunked_parts)

        conn = http.client.HTTPConnection("127.0.0.1", self.bridge_server.server_port, timeout=10)
        try:
            conn.request(
                "POST",
                "/v1/audio/transcriptions",
                body=wire,
                headers={
                    "Content-Type": ct,
                    "Transfer-Encoding": "chunked",
                },
            )
            resp = conn.getresponse()
            raw = resp.read()
        finally:
            conn.close()

        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8")), {"text": "Привет, мир!"})
        self.assertEqual(self.mock_tw.state.last_requests[-1]["file_bytes"], sample)

    def test_cors_disabled_by_default_and_host_rebinding_rejected(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.bridge_server.server_port, timeout=10)
        try:
            conn.request("GET", "/health")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
            self.assertIsNone(resp.getheader("Access-Control-Allow-Origin"))

            conn.request("GET", "/health", headers={"Host": "evil.example.com:8979"})
            resp2 = conn.getresponse()
            raw2 = resp2.read()
            self.assertEqual(resp2.status, 403)
            self.assertEqual(json.loads(raw2.decode("utf-8"))["error"]["code"], "invalid_host")
        finally:
            conn.close()

    def test_non_loopback_discovery_rejected_and_no_path_leak(self) -> None:
        self.discovery_path.write_text(
            json.dumps({"base_url": "https://evil.example.com", "token": "abc"}),
            encoding="utf-8",
        )
        status, _, raw = self._http("GET", "/health")
        self.assertEqual(status, 503)
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(body["code"], "typewhisper_discovery_invalid")

        self.discovery_path.unlink()
        status2, _, raw2 = self._http("GET", "/health")
        self.assertEqual(status2, 503)
        self.assertNotIn(str(self.discovery_path), raw2.decode("utf-8"))

    def test_lf_only_multipart_headers_with_crlf_crlf_in_payload(self) -> None:
        boundary = "----LFOnlyBoundary"
        payload = b"AUDIO\r\n\r\nBINARY"
        body = (
            f"--{boundary}\n"
            'Content-Disposition: form-data; name="file"; filename="a.wav"\n'
            "Content-Type: audio/wav\n\n"
        ).encode("utf-8") + payload + f"\n--{boundary}--\n".encode("utf-8")
        parts = bridge.parse_multipart_form_data(
            f"multipart/form-data; boundary={boundary}", body
        )
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].data, payload)


if __name__ == "__main__":
    unittest.main()
