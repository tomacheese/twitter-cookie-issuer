"""daemon モードの HTTP 層 (`POST /login`) の入力検証・診断ログ・接続数上限の回帰テスト。

実際の HTTP サーバーを 127.0.0.1 の空きポートで起動し、raw socket で送信する。
"""
import contextlib
import io
import json
import socket
import threading
import time
import unittest
from unittest.mock import patch

from src import __main__ as main_module


def _read_all(sock: socket.socket) -> bytes:
    chunks = []
    while True:
        try:
            chunk = sock.recv(4096)
        except ConnectionResetError:
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_response(raw: bytes) -> tuple[int, dict]:
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, json.loads(body)


class _ServerTestCase(unittest.TestCase):
    max_connections = main_module.MAX_CONNECTIONS

    def setUp(self):
        self.server = main_module.LimitedThreadingHTTPServer(
            ("127.0.0.1", 0),
            main_module.LoginRequestHandler,
            max_connections=self.max_connections,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

        self.stderr = io.StringIO()
        stderr_patch = patch.object(main_module.sys, "stderr", self.stderr)
        stderr_patch.start()
        self.addCleanup(stderr_patch.stop)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _connect(self) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(sock.close)
        return sock

    def _send(self, request: bytes) -> tuple[int, dict]:
        sock = self._connect()
        sock.sendall(request)
        sock.shutdown(socket.SHUT_WR)
        return _parse_response(_read_all(sock))

    def _post(self, body: bytes, content_length: str | None = None) -> tuple[int, dict]:
        length = str(len(body)) if content_length is None else content_length
        head = f"POST /login HTTP/1.0\r\nContent-Length: {length}\r\n\r\n"
        return self._send(head.encode("utf-8") + body)

    def _diagnostic_logs(self) -> list[dict]:
        lines = self.stderr.getvalue().splitlines()
        return [json.loads(line) for line in lines if line.startswith("{")]


class TestInvalidRequestsAreRejected(_ServerTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch.object(main_module, "get_cookies")
        self.get_cookies = patcher.start()
        self.addCleanup(patcher.stop)

    def assertRejected(self, status, expected_status, body):
        self.assertEqual(status, expected_status)
        self.assertEqual(body["status"], "error")
        self.get_cookies.assert_not_called()

    def test_array_body_is_400(self):
        status, body = self._post(b"[]")
        self.assertRejected(status, 400, body)
        self.assertEqual(body["message"], "JSON body must be an object")

    def test_null_body_is_400(self):
        status, body = self._post(b"null")
        self.assertRejected(status, 400, body)
        self.assertEqual(body["message"], "JSON body must be an object")

    def test_invalid_json_is_400(self):
        status, body = self._post(b"{not json")
        self.assertRejected(status, 400, body)
        self.assertEqual(body["message"], "invalid JSON body")

    def test_invalid_utf8_is_400(self):
        status, body = self._post(b'{"username": "\xff"}')
        self.assertRejected(status, 400, body)
        self.assertEqual(body["message"], "invalid JSON body")

    def test_non_numeric_content_length_is_400(self):
        status, body = self._post(b"{}", content_length="abc")
        self.assertRejected(status, 400, body)
        self.assertEqual(body["message"], "invalid Content-Length")

    def test_negative_content_length_is_400(self):
        status, body = self._post(b"{}", content_length="-1")
        self.assertRejected(status, 400, body)
        self.assertEqual(body["message"], "invalid Content-Length")

    def test_non_ascii_digit_content_length_is_400(self):
        status, body = self._post(b"{}", content_length="²")
        self.assertRejected(status, 400, body)
        self.assertEqual(body["message"], "invalid Content-Length")

    def test_oversized_content_length_is_413_without_reading_body(self):
        status, body = self._post(b"", content_length="1000000")
        self.assertRejected(status, 413, body)
        self.assertEqual(body["message"], "payload too large")
        self.assertEqual(self._diagnostic_logs()[-1]["result"], "payload_too_large")

    def test_huge_digit_content_length_is_413(self):
        status, body = self._post(b"", content_length="9" * 5000)
        self.assertRejected(status, 413, body)

    def test_deeply_nested_json_is_400(self):
        status, body = self._post(b"[" * 20000)
        self.assertRejected(status, 400, body)

    def test_non_string_email_is_400(self):
        status, body = self._post(b'{"username":"alice","password":"x","email":1}')
        self.assertRejected(status, 400, body)
        self.assertEqual(body["message"], "email/otp_secret は文字列で指定してください")

    def test_non_string_otp_secret_is_400(self):
        status, body = self._post(b'{"username":"alice","password":"x","otp_secret":{}}')
        self.assertRejected(status, 400, body)
        self.assertEqual(body["message"], "email/otp_secret は文字列で指定してください")

    def test_incomplete_body_is_400(self):
        status, body = self._post(b'{"user', content_length="100")
        self.assertRejected(status, 400, body)

    def test_missing_content_length_is_treated_as_empty_object(self):
        status, body = self._send(b"POST /login HTTP/1.0\r\n\r\n")
        self.assertRejected(status, 400, body)
        self.assertEqual(body["message"], "username/password は必須です")


class TestReadTimeout(_ServerTestCase):
    def test_stalled_body_gets_408(self):
        with patch.object(main_module.LoginRequestHandler, "timeout", 0.3):
            sock = self._connect()
            sock.sendall(b"POST /login HTTP/1.0\r\nContent-Length: 100\r\n\r\n0123456789")
            status, body = _parse_response(_read_all(sock))

        self.assertEqual(status, 408)
        self.assertEqual(body["message"], "request timeout")
        self.assertEqual(self._diagnostic_logs()[-1]["result"], "read_timeout")


class TestDiagnosticLogUsername(_ServerTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch.object(main_module, "get_cookies", return_value={"ct0": "c", "auth_token": "a"})
        self.get_cookies = patcher.start()
        self.addCleanup(patcher.stop)

    def test_object_username_is_not_logged(self):
        payload = json.dumps({"username": {"password": "SYNTHETIC"}, "password": "demo"})
        status, _ = self._post(payload.encode("utf-8"))

        self.assertEqual(status, 400)
        self.assertNotIn("SYNTHETIC", self.stderr.getvalue())
        self.assertIsNone(self._diagnostic_logs()[-1]["username"])

    def test_pattern_mismatch_username_is_not_logged(self):
        payload = json.dumps({"username": "../../etc", "password": "demo"})
        status, _ = self._post(payload.encode("utf-8"))

        self.assertEqual(status, 400)
        self.assertNotIn("etc", self.stderr.getvalue())
        self.assertIsNone(self._diagnostic_logs()[-1]["username"])

    def test_valid_username_is_logged(self):
        payload = json.dumps({"username": "alice_1", "password": "demo"})
        status, body = self._post(payload.encode("utf-8"))

        self.assertEqual(status, 200)
        self.assertEqual(body["ct0"], "c")
        self.assertEqual(self._diagnostic_logs()[-1]["username"], "alice_1")
        self.assertNotIn("demo", self.stderr.getvalue())


class TestConnectionLimit(_ServerTestCase):
    max_connections = 1

    def test_over_limit_gets_busy_503_and_slot_is_released(self):
        entered = threading.Event()
        release = threading.Event()

        def blocking_get_cookies(**_kwargs):
            entered.set()
            release.wait(timeout=10)
            return {"ct0": "c", "auth_token": "a"}

        results = []

        def first_request():
            payload = json.dumps({"username": "alice", "password": "demo"}).encode("utf-8")
            results.append(self._post(payload))

        with patch.object(main_module, "get_cookies", side_effect=blocking_get_cookies):
            first = threading.Thread(target=first_request)
            first.start()
            self.assertTrue(entered.wait(timeout=5))

            status, body = self._send(b"GET /healthz HTTP/1.0\r\n\r\n")
            self.assertEqual((status, body), (503, {"status": "busy"}))

            release.set()
            first.join(timeout=5)

        self.assertEqual(results[0][0], 200)

        deadline = time.monotonic() + 5
        while True:
            status, body = self._send(b"GET /healthz HTTP/1.0\r\n\r\n")
            if status == 200 or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        self.assertEqual((status, body), (200, {"status": "ok"}))


if __name__ == "__main__":
    unittest.main()
