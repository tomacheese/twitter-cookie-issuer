"""Twitter/X 認証情報から ct0/auth_token を取得するCLIエントリーポイント。

MODE 環境変数で実行モードを切り替える。
- 未設定 or "once": 環境変数の単一アカウントで1回ログインし、
  /data/cookies.json に保存する。
- "daemon": HTTPサーバーとして常駐し、リクエストごとにログインする。
"""
import json
import math
import os
import re
import socket
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import sentry_sdk

from .config import COOKIES_PATH, SCREENSHOTS_DIR, ConfigError, load_once_config
from .error_reporting import init_sentry
from .login import (
    AccountLockedError,
    IndeterminateVerificationError,
    LoginError,
    get_cookies,
)

# daemon モードでの cookie 保存先 (ユーザー名ごとに別ファイル)。
COOKIES_DIR = Path("/data/cookies")

# X のユーザー名の許可文字集合 (英数字・アンダースコア、1〜15文字)。
# username はキャッシュファイル名の構築にそのまま使われるため、ここで検証しないとパストラバーサル (例: "../../etc/passwd") を許してしまう。
_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,15}$")

# 同時に1件のログインしか実行しないための排他ロック。
_login_lock = threading.Lock()

# 内部ネットワーク前提でも、不正な呼び出し元がスレッドやメモリを占有し続けないための上限。
MAX_BODY_BYTES = 65536
REQUEST_TIMEOUT_SECONDS = 30
MAX_CONNECTIONS = 32

_BUSY_BODY = b'{"status": "busy"}'
_BUSY_RESPONSE = (
    b"HTTP/1.0 503 Service Unavailable\r\n"
    b"Content-Type: application/json\r\n"
    b"Content-Length: " + str(len(_BUSY_BODY)).encode("ascii") + b"\r\n"
    b"Connection: close\r\n\r\n" + _BUSY_BODY
)


def _load_login_lock_timeout_seconds_from(raw: str) -> float:
    """`LOGIN_LOCK_TIMEOUT_SECONDS` の文字列値をパースする。

    `float("inf")` はパースに成功するため、有限判定を別途行わないと
    実質無制限待機を許してしまう。
    """
    try:
        value = float(raw)
    except ValueError:
        return 180.0
    is_valid = math.isfinite(value) and 0 < value <= threading.TIMEOUT_MAX
    return value if is_valid else 180.0


def _load_login_lock_timeout_seconds() -> float:
    """環境変数 `LOGIN_LOCK_TIMEOUT_SECONDS` (未設定時は "180") をパースする。"""
    return _load_login_lock_timeout_seconds_from(
        os.environ.get("LOGIN_LOCK_TIMEOUT_SECONDS", "180")
    )


LOGIN_LOCK_TIMEOUT_SECONDS = _load_login_lock_timeout_seconds()


@contextmanager
def _acquire_login_lock(timeout: float) -> Iterator[bool]:
    """`_login_lock` を bounded (timeout 付き) に取得する。

    Yields:
        bool: 取得できたかどうか。取得できた場合のみ、with を抜ける際に解放する。
    """
    acquired = _login_lock.acquire(timeout=timeout)
    try:
        yield acquired
    finally:
        if acquired:
            _login_lock.release()


def _write_diagnostic_log(fields: dict) -> None:
    """/login 1 request につき 1 行の JSON 診断ログを stderr へ出力する。

    password/otp_secret/ct0/auth_token 等の機密値は呼び出し側 (do_POST) が
    そもそも fields に含めないため、ここでは追加のマスク処理を行わない。
    """
    sys.stderr.write(json.dumps(fields) + "\n")


def run_once() -> None:
    """once モード: 単一アカウントで1回だけログインを試行する。"""
    try:
        once_config = load_once_config()
    except ConfigError as error:
        print(f"設定エラー: {error}", file=sys.stderr)
        sys.exit(1)

    print(f"ログイン試行中... (username: {once_config.username})")
    try:
        get_cookies(
            username=once_config.username,
            password=once_config.password,
            email=once_config.email,
            otp_secret=once_config.otp_secret,
            cache_path=COOKIES_PATH,
            screenshot_dir=SCREENSHOTS_DIR,
        )
    except AccountLockedError as error:
        print(f"アカウントロックを検知しました: {error}", file=sys.stderr)
        sys.exit(2)
    except IndeterminateVerificationError as error:
        print(f"cookie の検証結果が判定不能でした: {error}", file=sys.stderr)
        sys.exit(2)
    except LoginError as error:
        sentry_sdk.capture_exception(error)
        print(f"ログインに失敗しました: {error}", file=sys.stderr)
        if error.screenshot_path:
            print(f"スクリーンショット: {error.screenshot_path}", file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        sentry_sdk.capture_exception(error)
        print(f"予期しないエラーが発生しました: {error}", file=sys.stderr)
        sys.exit(1)

    print(f"ct0 と auth_token を {COOKIES_PATH} に保存しました。")


class LimitedThreadingHTTPServer(ThreadingHTTPServer):
    """同時処理中の接続数を `max_connections` に制限する ThreadingHTTPServer。

    上限を超えた接続は handler に渡さず、accept ループ上で `503` (`{"status": "busy"}`) を返して閉じる。`/healthz` も対象になる。
    """

    def __init__(self, *args, max_connections: int = MAX_CONNECTIONS, **kwargs):
        self._max_connections = max_connections
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            self._reject_busy(request, client_address)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def _reject_busy(self, request, client_address) -> None:
        # 未読の request が残ったまま close すると RST で 503 が届かないことがあるため、1 回だけ読み捨てる。
        try:
            request.settimeout(1)
            request.sendall(_BUSY_RESPONSE)
            request.shutdown(socket.SHUT_WR)
            request.recv(MAX_BODY_BYTES)
        except OSError:
            pass
        self.shutdown_request(request)
        sys.stderr.write(
            f"{client_address[0]} - 同時接続数の上限 ({self._max_connections}) に達したため 503 で拒否しました\n"
        )


class LoginRequestHandler(BaseHTTPRequestHandler):
    """daemon モードの HTTP リクエストハンドラ。"""

    timeout = REQUEST_TIMEOUT_SECONDS

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._send_json(200, {"status": "ok"})
        else:
            self._send_json(404, {"status": "error", "message": "not found"})

    def do_POST(self) -> None:
        if self.path != "/login":
            self._send_json(404, {"status": "error", "message": "not found"})
            return

        start = time.monotonic()
        # request_id/caller は攻撃者が制御できる header 値なので、ログ肥大化を
        # 防ぐため書き込み前に切り詰める。
        request_id = (self.headers.get("X-Request-Id") or uuid.uuid4().hex)[:256]
        caller = self.headers.get("X-Client-Name")
        if caller is not None:
            caller = caller[:256]
        username = None
        lock_wait_ms = None
        verify_ms = None
        login_ms = None
        # None のままなら、後段で実際にレスポンスを返す前に例外が発生したことを示す
        # (finally で誤って「500 を返した」と記録しないため)。
        status = None
        result = "no_response"
        # result は「server がどう処理したか」を表すため、response 書き込み時の
        # peer disconnect (client_disconnected) で上書きしない。login_error/
        # internal_error はどちらも status=500 になり result でしか区別できず、
        # 200 の場合は result を上書きすると成功した login が見かけ上失敗扱いに
        # なるため、書き込み成否は別フィールドとして記録する。
        client_disconnected = False

        try:
            raw_length = self.headers.get("Content-Length", "0")
            if not (raw_length.isascii() and raw_length.isdigit()):
                self.close_connection = True
                status, result = 400, "bad_request"
                client_disconnected = not self._send_json(
                    status, {"status": "error", "message": "invalid Content-Length"}
                )
                return
            # 桁数が極端に多い値は int() が ValueError になるため、変換せず上限超過として扱う。
            length = int(raw_length) if len(raw_length) <= 10 else MAX_BODY_BYTES + 1
            if length > MAX_BODY_BYTES:
                self.close_connection = True
                status, result = 413, "payload_too_large"
                client_disconnected = not self._send_json(
                    status, {"status": "error", "message": "payload too large"}
                )
                return

            try:
                raw_body = self.rfile.read(length)
            except TimeoutError:
                self.close_connection = True
                status, result = 408, "read_timeout"
                client_disconnected = not self._send_json(
                    status, {"status": "error", "message": "request timeout"}
                )
                return

            try:
                body = json.loads(raw_body or b"{}")
            except (ValueError, RecursionError):
                status, result = 400, "bad_request"
                client_disconnected = not self._send_json(
                    status, {"status": "error", "message": "invalid JSON body"}
                )
                return
            if not isinstance(body, dict):
                status, result = 400, "bad_request"
                client_disconnected = not self._send_json(
                    status, {"status": "error", "message": "JSON body must be an object"}
                )
                return

            raw_username = body.get("username")
            password = body.get("password")
            email = body.get("email")
            otp_secret = body.get("otp_secret")

            credentials_valid = all(
                isinstance(v, str) and v for v in (raw_username, password)
            )
            if not credentials_valid:
                status, result = 400, "bad_request"
                client_disconnected = not self._send_json(
                    status, {"status": "error", "message": "username/password は必須です"}
                )
                return

            if not _USERNAME_PATTERN.match(raw_username):
                status, result = 400, "bad_request"
                client_disconnected = not self._send_json(
                    status, {"status": "error", "message": "username の形式が不正です"}
                )
                return
            username = raw_username

            if not all(v is None or isinstance(v, str) for v in (email, otp_secret)):
                status, result = 400, "bad_request"
                client_disconnected = not self._send_json(
                    status,
                    {"status": "error", "message": "email/otp_secret は文字列で指定してください"},
                )
                return

            lock_wait_start = time.monotonic()
            with _acquire_login_lock(LOGIN_LOCK_TIMEOUT_SECONDS) as acquired:
                lock_wait_ms = (time.monotonic() - lock_wait_start) * 1000
                if not acquired:
                    status, result = 409, "lock_timeout"
                    client_disconnected = not self._send_json(
                        status,
                        {
                            "status": "conflict",
                            "message": "ログイン処理の待機がタイムアウトしました",
                        },
                    )
                    return

                timing: dict[str, float] = {}
                try:
                    cache_path = COOKIES_DIR / f"{username}.json"
                    cookies_result = get_cookies(
                        username=username,
                        password=password,
                        email=email,
                        otp_secret=otp_secret,
                        cache_path=cache_path,
                        screenshot_dir=SCREENSHOTS_DIR,
                        screenshot_username=username,
                        timing=timing,
                    )
                    status, result = 200, "ok"
                    client_disconnected = not self._send_json(
                        status, {"status": "ok", **cookies_result}
                    )
                except AccountLockedError as error:
                    status, result = 503, "account_locked"
                    client_disconnected = not self._send_json(
                        status, {"status": "account_locked", "message": str(error)}
                    )
                except IndeterminateVerificationError as error:
                    status, result = 503, "indeterminate"
                    client_disconnected = not self._send_json(
                        status, {"status": "indeterminate", "message": str(error)}
                    )
                except LoginError as error:
                    sentry_sdk.capture_exception(error)
                    status, result = 500, "login_error"
                    payload = {"status": "error", "message": str(error)}
                    if error.screenshot_path:
                        payload["screenshot"] = str(error.screenshot_path)
                    client_disconnected = not self._send_json(status, payload)
                except Exception as error:
                    sentry_sdk.capture_exception(error)
                    status, result = 500, "internal_error"
                    client_disconnected = not self._send_json(
                        status, {"status": "error", "message": "internal server error"}
                    )
                finally:
                    verify_ms = timing.get("verify_ms")
                    login_ms = timing.get("login_ms")
        finally:
            total_ms = (time.monotonic() - start) * 1000
            _write_diagnostic_log(
                {
                    "request_id": request_id,
                    "caller": caller,
                    "username": username,
                    "lock_wait_ms": lock_wait_ms,
                    "verify_ms": verify_ms,
                    "login_ms": login_ms,
                    "total_ms": total_ms,
                    "status": status,
                    "result": result,
                    "client_disconnected": client_disconnected,
                }
            )

    def _send_json(self, status: int, payload: dict) -> bool:
        """JSON response を書き込み、書き込みに成功したかを返す。

        peer disconnect は想定内の事象であり server 側処理は正常に完了して
        いるため、Sentry へは capture せず、戻り値のみで呼び出し元へ伝える。

        Returns:
            bool: peer disconnect により書き込みが失敗したら False。
        """
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return False
        return True

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        # BaseHTTPRequestHandler のデフォルトはアクセスログを stderr に出すため、そのまま stderr に出力する (握りつぶさない)。
        sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))


def run_daemon() -> None:
    """daemon モード: HTTPサーバーとして常駐し、リクエストごとにログインする。"""
    port = int(os.environ.get("PORT", "8080"))
    COOKIES_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    # イメージ build 時や volume で既存のディレクトリには mkdir の mode が効かないため明示的に絞る。
    COOKIES_DIR.chmod(0o700)
    server = LimitedThreadingHTTPServer(("0.0.0.0", port), LoginRequestHandler)
    print(f"daemon モードで起動しました (port: {port})")
    server.serve_forever()


def main() -> None:
    """MODE 環境変数に応じて once/daemon を切り替えるエントリーポイント。"""
    init_sentry()
    mode = os.environ.get("MODE", "once")
    print(f"起動しました (MODE: {mode})")
    if mode == "once":
        run_once()
    elif mode == "daemon":
        run_daemon()
    else:
        print(f"不明な MODE です: {mode}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
