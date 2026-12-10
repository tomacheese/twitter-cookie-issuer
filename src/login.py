"""patchright を用いた x.com へのログインと ct0/auth_token 取得処理。

選定理由:
- 独自実装 (curl_cffi + x_client_transaction + ui_metrics 手動解読) は LoginEnterUserIdentifierSSO ステップで一貫して code 399 "Could not log you in now" を返すことを確認済み。
- 通常の Playwright は Chrome DevTools Protocol (CDP) 経由の自動操作が検知されブロックされるため、CDP 検知回避パッチが当たった Playwright 互換フォークである patchright を採用する。
"""
import json
import math
import os
import re
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

import pyotp
import sentry_sdk
from patchright.sync_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)


class LoginError(RuntimeError):
    """ログインフロー中に発生したエラーを表す例外。

    Attributes:
        screenshot_path: 失敗時に保存したスクリーンショットのパス (保存できなかった場合は None)。
        failure_type: 失敗の種別 ("generic_error" 等、_save_failure_screenshot に渡すものと同じ文字列)。
            未分類の場合は None。
    """

    def __init__(
        self,
        message: str,
        screenshot_path: Path | None = None,
        failure_type: str | None = None,
    ):
        super().__init__(message)
        self.screenshot_path = screenshot_path
        self.failure_type = failure_type


class IndeterminateVerificationError(RuntimeError):
    """cookie の有効性を確定できなかったことを表す例外。

    フルログインへのフォールバックは行わず、呼び出し側 (once/daemon) で
    再試行可能なエラーとして扱われることを想定する。
    """


class AccountLockedError(IndeterminateVerificationError):
    """X のアカウントロック / チャレンジ画面 (x.com/account/access) に到達したことを表す例外。

    判定不能の一種として扱い、ct0 / auth_token は変更しない。フルログインは
    ロックを悪化させうるため行わず、クールダウン中は検証自体も再実行しない。
    """


class VerificationResult(Enum):
    """保存済み cookie の検証結果を表す。"""

    VALID = "valid"
    INVALID = "invalid"
    INDETERMINATE = "indeterminate"
    ACCOUNT_LOCKED = "account_locked"


def _env_number(name: str, default: float) -> float:
    """環境変数を数値として読む。未設定・不正値・負数・inf/nan は default を返す。"""
    try:
        value = float(os.environ[name])
    except (KeyError, ValueError):
        return default
    return value if math.isfinite(value) and value >= 0 else default


def _build_proxy_config() -> dict | None:
    """環境変数からブラウザ起動用のプロキシ設定を組み立てる。

    HTTPS_PROXY を優先し、なければ HTTP_PROXY を使う。どちらも未設定ならプロキシなし (None) を返す。

    `http://user:pass@host:port` 形式で認証情報が URL に埋め込まれている場合、Playwright の `proxy.server` はこれをサポートしない (Chromium 側に認証情報が渡らず、プロキシ接続がタイムアウトすることを実機で確認済み) ため、`username`/`password` の別フィールドに分離して渡す。
    """
    proxy_url = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    if not proxy_url:
        return None
    parsed = urlsplit(proxy_url)
    if parsed.username is None:
        return {"server": proxy_url}
    server = urlunsplit((parsed.scheme, parsed.hostname + (
        f":{parsed.port}" if parsed.port else ""
    ), parsed.path, parsed.query, parsed.fragment))
    config = {"server": server, "username": unquote(parsed.username)}
    if parsed.password is not None:
        config["password"] = unquote(parsed.password)
    return config


def load_cached_cookies(cache_path: Path) -> dict | None:
    """キャッシュファイルから ct0/auth_token を読み込む。

    ファイルが存在しない、JSON として壊れている、必要なキーが欠けている場合はいずれも None を返し、呼び出し側でフルログインにフォールバックできるようにする。
    """
    if not cache_path.exists():
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict) or "ct0" not in data or "auth_token" not in data:
        return None
    return {"ct0": data["ct0"], "auth_token": data["auth_token"]}


def _save_failure_screenshot(
    page, screenshot_dir: Path, failure_type: str, username: str | None = None
) -> Path:
    """失敗時のスクリーンショットを保存し、そのパスを返す。

    ファイル名は once モードでは "{datetime}-{type}.png"、daemon モード (username 指定あり) では "{datetime}-{username}-{type}.png" となる。
    """
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    parts = [timestamp]
    if username:
        parts.append(username)
    parts.append(failure_type)
    path = screenshot_dir / f"{'-'.join(parts)}.png"
    page.screenshot(path=str(path))
    return path


def _host_diagnostics(started: float) -> dict:
    """起動失敗時にホスト逼迫を切り分けるための診断値 (取得失敗は None)。"""
    diag: dict = {"elapsed_s": round(time.monotonic() - started, 1)}
    try:
        diag["loadavg"] = os.getloadavg()
    except OSError:
        diag["loadavg"] = None
    try:
        with open("/proc/meminfo") as f:
            kb = next(
                int(line.split()[1]) for line in f if line.startswith("MemAvailable:")
            )
        diag["mem_available_mb"] = kb // 1024
    except (OSError, StopIteration, ValueError, IndexError):
        diag["mem_available_mb"] = None
    return diag


def _launch_context(playwright, proxy: dict | None):
    """patchright でブラウザ・コンテキストを起動する共通処理。

    patchright 自体に CDP 検知回避のパッチが含まれているため、playwright-stealth は重ねない。Xvfb 上での非ヘッドレス起動が必須 (headless だと検知されブロックされる)。

    Docker コンテナには `/dev/dri` が無く、SwiftShader を明示しないと WebGL コンテキストを生成できないため、常に SwiftShader で起動する。レンダラー文字列はログイン成否と無相関なので、ホスト依存の GPU passthrough は採用しない。
    `--disable-dev-shm-usage` は Docker のデフォルト `/dev/shm` サイズ (64MB) が小さく、レンダラープロセスがクラッシュしうる既知の問題への対策 (Playwright/Puppeteer の Docker 運用で広く推奨されているフラグ)。
    """
    gl_args = [
        # SwiftShader は ANGLE 経由で指定する。
        "--use-gl=angle",
        "--use-angle=swiftshader",
        "--enable-unsafe-swiftshader",
    ]
    # 起動が固まった場合に request 全体が長時間ブロックされないよう、短い timeout で 1 回だけ再試行する。
    launch_timeout_ms = _env_number("CHROMIUM_LAUNCH_TIMEOUT_MS", 60000)
    started = time.monotonic()
    for attempt in range(2):
        try:
            browser = playwright.chromium.launch(
                headless=False,
                proxy=proxy,
                args=gl_args + ["--disable-dev-shm-usage"],
                timeout=launch_timeout_ms,
            )
            break
        except PlaywrightError:
            if attempt == 1:
                sentry_sdk.get_current_scope().set_context(
                    "chromium_launch", _host_diagnostics(started)
                )
                raise
    context = browser.new_context(locale="en-US")
    return browser, context


def _extract_generic_error(page, timeout: int = 3000) -> str | None:
    """画面上に汎用エラーバナーが表示されていれば、そのメッセージ本文を返す。

    "The password you entered is incorrect." 等、新オンボーディングフローの汎用エラーはいずれも icon-error-triangle アイコンと、その共通の親要素内にメッセージ本文の <p> が入る構造で表示される。
    """
    error_icon = page.locator('[data-icon="icon-error-triangle"]:visible').first
    try:
        error_icon.wait_for(state="visible", timeout=timeout)
    except PlaywrightTimeoutError:
        return None
    return error_icon.locator("xpath=ancestor::div[1]").inner_text().strip()


def _is_login_route(url: str) -> bool:
    """URL が明示的なログイン画面のものかどうかを判定する。"""
    return url.startswith("https://x.com/i/flow/login") or url.startswith(
        "https://x.com/login"
    )


def _is_account_lock_route(url: str) -> bool:
    """URL が X のアカウントロック / チャレンジ画面のものかどうかを判定する。"""
    return url.startswith("https://x.com/account/access")


def _account_lock_cooldown_seconds() -> float:
    """アカウントロック検知後に cookie 検証を再実行しない秒数 (既定 6 時間、0 で無効)。"""
    return _env_number("ACCOUNT_LOCK_COOLDOWN_SECONDS", 6 * 3600)


def _sanitize_url(url: str) -> str:
    """診断ログ用に URL から query/fragment を除去する。

    query/fragment には redirect パラメータ等の一時的な値が含まれうるため、
    scheme + netloc + path のみを残して記録する。
    """
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _goto_with_retry(
    page, url: str, timeout_ms: int, max_attempts: int = 2
) -> None:
    """`page.goto` を実行し、timeout を含む Playwright エラー (`net::ERR_*` 等) に限り max_attempts 回まで試行する。

    Playwright 以外の例外は即座に呼び出し元へ伝播する (再試行しない)。
    最終試行が失敗した場合は、その例外をそのまま送出する。
    timeout 以外の Playwright エラー (即時失敗) は 1 秒待ってから再試行する。
    """
    for attempt in range(max_attempts):
        try:
            page.goto(url, wait_until="load", timeout=timeout_ms)
            return
        except PlaywrightError as exc:
            if attempt == max_attempts - 1:
                raise
            if not isinstance(exc, PlaywrightTimeoutError):
                time.sleep(1)


_NET_ERR_PATTERN = re.compile(r"net::ERR_[A-Z_]+")


def _report_indeterminate(
    phase: str,
    elapsed_ms: int,
    final_url: str | None,
    exc: Exception | None = None,
    include_error: bool = True,
) -> None:
    """判定不能を GlitchTip へ通知する。

    メッセージは定数にして fingerprint (phase + エラー種別) でグルーピングする。
    cookie 値が混入しうる場合は include_error=False で例外メッセージを送らない。
    """
    error_class = type(exc).__name__ if exc is not None else None
    error = str(exc) if exc is not None else ""
    match = _NET_ERR_PATTERN.search(error) if include_error else None
    err_token = (match.group(0) if match else (error_class or "none"))[:40]
    with sentry_sdk.new_scope() as scope:
        scope.fingerprint = ["cookie-verify-indeterminate", phase, err_token]
        scope.set_tag("verify.phase", phase)
        scope.set_context(
            "verify",
            {
                "elapsed_ms": elapsed_ms,
                "final_url": final_url,
                "error_class": error_class,
                "error": error[:500] if include_error and exc is not None else None,
            },
        )
        sentry_sdk.capture_message(
            f"cookie verification indeterminate ({phase})", level="warning"
        )


def _report_account_locked(elapsed_ms: int, final_url: str | None) -> None:
    """アカウントロックを判定不能とは別の fingerprint / level で GlitchTip へ通知する。"""
    with sentry_sdk.new_scope() as scope:
        scope.fingerprint = ["cookie-verify-account-locked"]
        scope.set_tag("verify.phase", "account_locked")
        scope.set_context(
            "verify", {"elapsed_ms": elapsed_ms, "final_url": final_url}
        )
        sentry_sdk.capture_message(
            "X account locked: challenge page reached (account_locked)",
            level="error",
        )


def _has_login_form(page) -> bool:
    """login() が実際に使うユーザー名入力欄が画面上に存在するかどうかを判定する。

    フォーム検出自体が (ページが既に閉じている等で) 失敗しても、
    それは「未認証を確認できなかった」というだけなので広く例外を捕捉する。
    """
    try:
        page.locator("#jf-input-username_or_email").first.wait_for(
            state="visible", timeout=2000
        )
        return True
    except Exception:
        return False


def verify_and_refresh_cookie(
    cookies: dict, proxy: dict | None
) -> tuple[VerificationResult, dict | None]:
    """キャッシュされた cookie の有効性を確認する。

    ct0/auth_token をブラウザに注入して x.com/home にアクセスし、VALID/
    INVALID/INDETERMINATE/ACCOUNT_LOCKED (x.com/account/access への遷移) のいずれかに分類する。timeout や network error
    だけでは cookie 失効とみなさないための分類。

    Returns:
        (VerificationResult, dict | None) のタプル。VALID の場合のみ
        2 要素目に現在の ct0/auth_token を含む dict が入り、それ以外は None。
    """
    with ExitStack() as stack:
        launch_start = time.monotonic()
        try:
            p = stack.enter_context(sync_playwright())
            browser, context = _launch_context(p, proxy)
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - launch_start) * 1000)
            _report_indeterminate("browser_launch", elapsed_ms, None, exc)
            return VerificationResult.INDETERMINATE, None
        try:
            injection_start = time.monotonic()
            try:
                context.add_cookies(
                    [
                        {
                            "name": "ct0",
                            "value": cookies["ct0"],
                            "domain": ".x.com",
                            "path": "/",
                        },
                        {
                            "name": "auth_token",
                            "value": cookies["auth_token"],
                            "domain": ".x.com",
                            "path": "/",
                        },
                    ]
                )
                page = context.new_page()
            except Exception as exc:
                elapsed_ms = round((time.monotonic() - injection_start) * 1000)
                # 例外メッセージに cookie 値が含まれうるため、種別のみを通知する。
                _report_indeterminate(
                    "cookie_injection", elapsed_ms, None, exc, include_error=False
                )
                return VerificationResult.INDETERMINATE, None

            navigation_start = time.monotonic()
            navigation_error: Exception | None = None
            try:
                _goto_with_retry(page, "https://x.com/home", 30000)
            except Exception as exc:
                navigation_error = exc

            # goto 自体が timeout しても、x.com の SPA は "load" イベントが
            # 発火しないまま既に /home への遷移を完了していることがある
            # 実運用で final_url=x.com/home のまま timeout するケースを確認済み。
            # そのため timeout を即
            # cookie 失効扱いにせず、通常成功時と同じページ状態チェックに
            # 委ねる。
            if (
                navigation_error is not None
                and not page.url.startswith("https://x.com/home")
                and not _is_account_lock_route(page.url)
            ):
                elapsed_ms = round((time.monotonic() - navigation_start) * 1000)
                try:
                    final_url = _sanitize_url(page.url)
                except Exception:
                    final_url = None
                _report_indeterminate(
                    "navigation", elapsed_ms, final_url, navigation_error
                )
                return VerificationResult.INDETERMINATE, None

            state_check_start = time.monotonic()

            def _current_valid_result():
                current_cookies = context.cookies("https://x.com")
                current_dict = {c["name"]: c["value"] for c in current_cookies}
                return VerificationResult.VALID, {
                    "ct0": current_dict.get("ct0", cookies["ct0"]),
                    "auth_token": current_dict.get("auth_token", cookies["auth_token"]),
                }

            def _locked_result():
                elapsed_ms = round((time.monotonic() - state_check_start) * 1000)
                try:
                    final_url = _sanitize_url(page.url)
                except Exception:
                    final_url = None
                _report_account_locked(elapsed_ms, final_url)
                return VerificationResult.ACCOUNT_LOCKED, None

            if page.url.startswith("https://x.com/home"):
                return _current_valid_result()

            if _is_login_route(page.url):
                return VerificationResult.INVALID, None

            if _is_account_lock_route(page.url):
                return _locked_result()

            # _has_login_form は最大 2 秒待機する。その間に SPA が /home への
            # 遷移を完了することがあるため、待機後に page.url を再確認する。
            login_form_found = _has_login_form(page)
            if page.url.startswith("https://x.com/home"):
                return _current_valid_result()
            if login_form_found or _is_login_route(page.url):
                return VerificationResult.INVALID, None
            if _is_account_lock_route(page.url):
                return _locked_result()

            elapsed_ms = round((time.monotonic() - state_check_start) * 1000)
            try:
                final_url = _sanitize_url(page.url)
            except Exception:
                final_url = None
            _report_indeterminate("state_check", elapsed_ms, final_url)
            return VerificationResult.INDETERMINATE, None
        finally:
            browser.close()


def login(
    username: str,
    password: str,
    email: str | None,
    otp_secret: str | None,
    proxy: dict | None,
    screenshot_dir: Path,
    screenshot_username: str | None = None,
) -> dict[str, str]:
    """patchright で実際の x.com ログインページを操作し、ct0/auth_token を取得する。

    Raises:
        LoginError: ログインに失敗した場合、または想定外の画面で停止した場合。
    """
    with sync_playwright() as p:
        browser, context = _launch_context(p, proxy)
        page = context.new_page()

        try:
            page.goto("https://x.com/i/flow/login", wait_until="load", timeout=60000)

            # .fill() だと React 側の入力ハンドラが反応せず、送信後にフォームが最初の画面まで丸ごとリセットされることを確認したため、実際のキー入力をシミュレートする press_sequentially を使う。
            username_field = page.locator("#jf-input-username_or_email").first
            username_field.wait_for(state="visible", timeout=30000)
            username_field.click()
            username_field.press_sequentially(username, delay=80)
            username_field.press("Enter")

            # ユーザー名送信直後、Castle.io 等の不正検知により "We've temporarily limited your login. Please try again later." のようなレート制限バナーが同一画面上に表示されることがある。
            # このとき begin_login API 自体は HTTP 200 で応答するため (実通信キャプチャで確認済み)、検知しないまま後続のパスワード欄クリックに進むと、バナー表示によるレイアウト変化でクリックがインターセプトされ続け、原因不明のクリックタイムアウトとしてしか報告できていなかった。
            # 成功時 (バナー非表示時) の待ち時間を抑えるため、短い timeout で早期に検知し、実際の原因をエラーメッセージとして明示する。
            early_error_message = _extract_generic_error(page, timeout=1000)
            if early_error_message:
                screenshot_path = None
                try:
                    screenshot_path = _save_failure_screenshot(
                        page, screenshot_dir, "generic_error", screenshot_username
                    )
                except Exception:
                    pass
                browser.close()
                raise LoginError(
                    f"ログインエラー: {early_error_message} (url: {page.url})",
                    screenshot_path,
                    failure_type="generic_error",
                )

            # 追加の本人確認 (ユーザー名/電話番号) が挟まれることがある
            try:
                alt_identifier_field = page.locator(
                    'input[data-testid="ocfEnterTextTextInput"]'
                )
                alt_identifier_field.wait_for(state="visible", timeout=5000)
                if email:
                    alt_identifier_field.click()
                    alt_identifier_field.press_sequentially(email, delay=80)
                    alt_identifier_field.press("Enter")
                else:
                    screenshot_path = _save_failure_screenshot(
                        page, screenshot_dir, "email_verification_required", screenshot_username
                    )
                    browser.close()
                    raise LoginError(
                        "追加の本人確認 (email/phone) が要求されましたが email が未設定です。",
                        screenshot_path,
                        failure_type="email_verification_required",
                    )
            except PlaywrightTimeoutError:
                pass

            # 直前の画面 (ユーザー名入力欄) がフェードアウト等の遷移演出中に残っていると、次画面のパスワード欄と重なりクリックがインターセプトされてタイムアウトすることを確認したため、ユーザー名欄が画面から消えるのを (ベストエフォートで) 待つ。
            try:
                username_field.wait_for(state="hidden", timeout=5000)
            except PlaywrightTimeoutError:
                pass

            password_field = page.locator('input[name="password"]').first
            password_field.wait_for(state="visible", timeout=30000)
            password_field.click()
            password_field.press_sequentially(password, delay=80)
            password_field.press("Enter")

            try:
                page.wait_for_url("https://x.com/home", timeout=15000)
            except PlaywrightTimeoutError:
                error_message = _extract_generic_error(page)
                if error_message:
                    screenshot_path = _save_failure_screenshot(
                        page, screenshot_dir, "generic_error", screenshot_username
                    )
                    browser.close()
                    raise LoginError(
                        f"ログインエラー: {error_message} (url: {page.url})",
                        screenshot_path,
                        failure_type="generic_error",
                    )

                verification_field = page.locator("input.jf-code-input-field").first
                try:
                    verification_field.wait_for(state="visible", timeout=15000)
                except PlaywrightTimeoutError:
                    screenshot_path = _save_failure_screenshot(
                        page, screenshot_dir, "unexpected_state", screenshot_username
                    )
                    browser.close()
                    raise LoginError(
                        f"ホーム画面にも確認コード入力画面にも到達しませんでした (url: {page.url})",
                        screenshot_path,
                        failure_type="unexpected_state",
                    )
                if not otp_secret:
                    screenshot_path = _save_failure_screenshot(
                        page, screenshot_dir, "otp_secret_missing", screenshot_username
                    )
                    browser.close()
                    raise LoginError(
                        "2 要素認証コードの入力が要求されましたが otp_secret が未設定です。",
                        screenshot_path,
                        failure_type="otp_secret_missing",
                    )
                code = pyotp.TOTP(otp_secret).now()
                verification_field.click()
                verification_field.press_sequentially(code, delay=100)
                verification_field.press("Enter")
                try:
                    page.wait_for_url("https://x.com/home", timeout=60000)
                except PlaywrightTimeoutError:
                    error_message = _extract_generic_error(page)
                    failure_type = "generic_error" if error_message else "unexpected_state"
                    message = (
                        f"ログインエラー: {error_message} (url: {page.url})"
                        if error_message
                        else f"確認コード送信後にホーム画面へ到達しませんでした (url: {page.url})"
                    )
                    screenshot_path = _save_failure_screenshot(
                        page, screenshot_dir, failure_type, screenshot_username
                    )
                    browser.close()
                    raise LoginError(message, screenshot_path, failure_type=failure_type)

            cookies = context.cookies("https://x.com")
            cookie_dict = {c["name"]: c["value"] for c in cookies}

            ct0 = cookie_dict.get("ct0")
            auth_token = cookie_dict.get("auth_token")
            if not ct0 or not auth_token:
                screenshot_path = _save_failure_screenshot(
                    page, screenshot_dir, "cookie_extraction_failed", screenshot_username
                )
                browser.close()
                raise LoginError(
                    f"ct0 / auth_token が取得できませんでした。"
                    f"取得済み cookie: {list(cookie_dict.keys())}",
                    screenshot_path,
                    failure_type="cookie_extraction_failed",
                )

            browser.close()
        except LoginError:
            raise
        except Exception as exc:
            # 想定済みの分岐 (LoginError) 以外の例外は、要素の重なりによるクリック失敗のタイムアウト等、想定していなかった画面状態で発生しうる。
            # 生の例外のまま落として診断情報 (スクリーンショット) を失わないよう、ここで捕捉してスクリーンショットを残したうえで LoginError に変換する。
            screenshot_path = None
            try:
                screenshot_path = _save_failure_screenshot(
                    page, screenshot_dir, "unexpected_exception", screenshot_username
                )
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass
            raise LoginError(
                f"予期しないエラーが発生しました: {exc}",
                screenshot_path,
                failure_type="unexpected_exception",
            ) from exc

    return {"ct0": ct0, "auth_token": auth_token}


def _now_iso() -> str:
    """現在時刻を UTC の ISO 8601 文字列として返す。"""
    return datetime.now(timezone.utc).isoformat()


def _read_cache_raw(cache_path: Path) -> dict | None:
    """cache ファイルを生の dict として読み込む。

    ファイルが存在しない場合は空 dict (新規作成してよい)、JSON として壊れている/
    dict でない場合は None (内容不明であり巻き込んで上書きすべきでない) を返す。
    """
    if not cache_path.exists():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _write_cache(
    cache_path: Path, *, cookies: dict | None = None, metadata: dict | None = None
) -> None:
    """既存キーを維持したまま cookies/metadata を部分更新してキャッシュに書き込む。

    cache ファイルが JSON として破損している場合、metadata のみの更新
    (cookies が None) では上書きしない。壊れた内容を metadata だけの
    ファイルで握りつぶし、後から解析するすべを失わないようにするため。
    cookies も渡された場合 (full login 成功等) は cookie 値ごと書き直すため、
    壊れていた既存ファイルを空から作り直してよい。
    """
    existing = _read_cache_raw(cache_path)
    if existing is None:
        if cookies is None:
            return
        existing = {}
    if cookies:
        existing.update(cookies)
    if metadata:
        existing_metadata = existing.get("metadata")
        if not isinstance(existing_metadata, dict):
            existing_metadata = {}
        existing_metadata.update(metadata)
        existing["metadata"] = existing_metadata
    cache_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path = cache_path.with_name(cache_path.name + ".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        # 残存した .tmp は O_CREAT の mode が効かないため、rename 後に緩い mode を引き継がないよう揃える。
        os.fchmod(fd, 0o600)
        f.write(json.dumps(existing, indent=2, ensure_ascii=False))
    os.replace(tmp_path, cache_path)


# username -> (検証済み cookie, 有効期限 (time.monotonic))。VALID 判定の結果のみを保持し、
# crawler からの高頻度な /login で毎回 Chromium を起動しないようにする。
# ponytail: プロセス内のみ・件数上限なし (username は少数)。複数プロセス構成にする場合は共有ストアが必要。
_verify_cache: dict[str, tuple[dict, float]] = {}
_verify_cache_lock = threading.Lock()


def _verify_cache_get(username: str, cookies: dict) -> dict | None:
    """TTL 内で cookie が一致する検証済みエントリを返す。不一致・期限切れは破棄する。"""
    with _verify_cache_lock:
        entry = _verify_cache.get(username)
        if entry is None:
            return None
        verified, expires_at = entry
        if time.monotonic() >= expires_at or verified != cookies:
            del _verify_cache[username]
            return None
        return dict(verified)


def _verify_cache_set(username: str, cookies: dict) -> None:
    """VALID 判定の cookie を TTL 付きで保存する。TTL が 0 の場合は保存せず既存エントリも破棄する。"""
    ttl = _env_number("VERIFY_CACHE_TTL_SECONDS", 600)
    with _verify_cache_lock:
        if ttl > 0:
            _verify_cache[username] = (dict(cookies), time.monotonic() + ttl)
        else:
            _verify_cache.pop(username, None)


def _account_lock_cooldown_active(cache_path: Path) -> bool:
    """直近の検証がアカウントロックで、クールダウン期間内かどうかを返す。"""
    cooldown = _account_lock_cooldown_seconds()
    metadata = (_read_cache_raw(cache_path) or {}).get("metadata")
    if cooldown <= 0 or not isinstance(metadata, dict):
        return False
    if metadata.get("lastValidationResult") != VerificationResult.ACCOUNT_LOCKED.value:
        return False
    try:
        locked_at = datetime.fromisoformat(metadata["lastValidationAt"])
    except (KeyError, TypeError, ValueError):
        return False
    if locked_at.tzinfo is None:
        locked_at = locked_at.replace(tzinfo=timezone.utc)
    # 未来の時刻 (時計の巻き戻り等) はクールダウン扱いにせず再検証する。
    age = (datetime.now(timezone.utc) - locked_at).total_seconds()
    return 0 <= age < cooldown


def _verify_cache_invalidate(username: str) -> None:
    """username の検証キャッシュを破棄する。"""
    with _verify_cache_lock:
        _verify_cache.pop(username, None)


def get_cookies(
    username: str,
    password: str,
    email: str | None,
    otp_secret: str | None,
    cache_path: Path,
    screenshot_dir: Path,
    screenshot_username: str | None = None,
    timing: dict[str, float] | None = None,
) -> dict[str, str]:
    """キャッシュされた cookie が有効ならそれを返し、無効ならフルログインする。

    検証・ログインの実施結果は cache ファイルの "metadata" キーに記録する。

    Args:
        timing: 渡された場合、実行した phase の所要時間 (ミリ秒) を
            "verify_ms"/"login_ms" キーへ書き込む出力パラメータ (呼び出し側の診断ログ用)。

    Raises:
        AccountLockedError: アカウントロックを検知した場合 (またはクールダウン中)。
            IndeterminateVerificationError のサブクラスで、ct0/auth_token は変更しない。
        IndeterminateVerificationError: cookie の有効性を確定できなかった場合。
            ct0/auth_token は変更しない。
        LoginError: フルログインに失敗した場合。
    """
    proxy = _build_proxy_config()
    cached = load_cached_cookies(cache_path)
    if cached:
        hit = _verify_cache_get(username, cached)
        if hit is not None:
            if timing is not None:
                timing["verify_ms"] = 0.0
            return hit
        if _account_lock_cooldown_active(cache_path):
            # lastValidationAt を更新しない (クールダウンを延長しないため)。
            _verify_cache_invalidate(username)
            raise AccountLockedError(
                "アカウントロック (x.com/account/access) を検知済みのため検証をスキップしました。"
                "ct0 / auth_token は変更していません。"
            )
        verify_start = time.monotonic()
        try:
            result, latest = verify_and_refresh_cookie(cached, proxy)
        finally:
            if timing is not None:
                timing["verify_ms"] = (time.monotonic() - verify_start) * 1000
        _write_cache(
            cache_path,
            cookies=latest if result is VerificationResult.VALID else None,
            metadata={
                "lastValidationAt": _now_iso(),
                "lastValidationResult": result.value,
            },
        )
        if result is VerificationResult.VALID:
            _verify_cache_set(username, latest)
            return latest
        _verify_cache_invalidate(username)
        if result is VerificationResult.ACCOUNT_LOCKED:
            raise AccountLockedError(
                "X のアカウントロック / チャレンジ画面 (x.com/account/access) に到達しました。"
                "フルログインは行わず、ct0 / auth_token は変更していません。"
            )
        if result is VerificationResult.INDETERMINATE:
            raise IndeterminateVerificationError(
                "cookie の有効性を確定できませんでした"
                " (timeout / network error 等)。ct0 / auth_token は変更していません。"
            )

    _verify_cache_invalidate(username)
    login_start = time.monotonic()
    try:
        result_cookies = login(
            username,
            password,
            email,
            otp_secret,
            proxy,
            screenshot_dir,
            screenshot_username,
        )
    except LoginError as error:
        if cache_path.exists():
            _write_cache(
                cache_path,
                metadata={
                    "lastFullLoginFailedAt": _now_iso(),
                    "lastFullLoginFailureType": error.failure_type or "unknown",
                },
            )
        raise
    finally:
        if timing is not None:
            timing["login_ms"] = (time.monotonic() - login_start) * 1000

    _write_cache(
        cache_path, cookies=result_cookies, metadata={"lastFullLoginAt": _now_iso()}
    )
    return result_cookies
