# twitter-cookie-issuer

Twitter/X にログインし、`ct0` / `auth_token` クッキーを自動取得してローカルファイルに保存するツール。

[book000/twitter-rss](https://github.com/book000/twitter-rss) 等、`ct0` / `auth_token` クッキーで
Twitter/X を認証する仕組みに対して、失効しがちなこれらのクッキーを手動取得する運用を自動化することが目的。
クッキーを GitHub Secrets 等へ反映する処理は本リポジトリのスコープ外 (別途シェルスクリプト等で行う想定)。

## 採用方式

X の現行のボット判定 (CDP 検知 + Castle.io によるデバイスフィンガープリンティング) を、
`curl_cffi` のみのブラウザレスな実装で突破することは実用的に不可能と判断した。
そのため、[patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python)
(Chrome DevTools Protocol の検知を回避するパッチが当たった Playwright 互換フォーク) を用いて、
実際の Chromium で x.com のログインページを操作し、ログイン完了後にブラウザの Cookie ストアから
`ct0` / `auth_token` を取得する。

なぜこの方式に至ったか、他に試して失敗した手法の詳細な調査ログは非公開 (ローカルの研究メモとして
運用者の手元にのみ保持しており、本リポジトリには含めていない)。

## セットアップ (Docker)

```bash
docker build -t twitter-cookie-issuer .
```

## 実行 (once モード)

1コンテナ = 1アカウントのログイン試行を行い、成功すると `/data/cookies.json` に
`ct0` / `auth_token` を保存する。特別なフラグ (`--init` 等) は不要。

```bash
docker run --rm \
  -e TWITTER_USERNAME=... -e TWITTER_PASSWORD=... \
  -e TWITTER_EMAIL=... \
  -e TWITTER_OTP_SECRET=... \
  -e HTTP_PROXY=... -e HTTPS_PROXY=... \
  -e TZ=Asia/Tokyo \
  -v "$(pwd)/data:/data" \
  twitter-cookie-issuer
```

| 変数名 | 必須 | 説明 |
|---|---|---|
| `TWITTER_USERNAME` | ✅ | ログインに使うユーザー名 |
| `TWITTER_PASSWORD` | ✅ | パスワード |
| `TWITTER_EMAIL` | 省略可 | 追加の本人確認 (email/phone) 画面が出た場合に使用 |
| `TWITTER_OTP_SECRET` | 2FA 有効時のみ必須 | TOTP の Base32 シークレット |
| `HTTP_PROXY` / `HTTPS_PROXY` | 省略可 | 複数アカウントを別 IP から実行したい場合のみ |
| `TZ` | **強く推奨** | ブラウザに報告させるタイムゾーン。実行ホストの実際の所在地 (= 送信元 IP のジオロケーション) に合わせること (詳細は下記「既知の制約」参照) |
| `SENTRY_DSN` | 省略可 | 設定するとエラー・ログイン失敗を GlitchTip (Sentry 互換) に送信する |
| `SENTRY_ENVIRONMENT` | 省略可 | Sentry イベントの environment 値 (未設定時は `production`) |
| `VERIFY_CACHE_TTL_SECONDS` | 省略可 | daemon モードで cookie 検証 (VALID) の結果をメモリ上にキャッシュする秒数 (既定 `600`、`0` で無効) |
| `ACCOUNT_LOCK_COOLDOWN_SECONDS` | 省略可 | アカウントロック (`x.com/account/access`) を検知してから cookie 検証を再実行しない秒数 (既定 `21600`、`0` で無効)。クールダウン中は Chromium を起動せず、判定不能と同様に exit code `2` / `503` を返す。ロック解除後にすぐ再検証したい場合は、キャッシュファイルの `metadata` キーを削除するか、`0` を指定して再起動する |
| `CHROMIUM_LAUNCH_TIMEOUT_MS` | 省略可 | Chromium 起動の timeout (ミリ秒、既定 `60000`。失敗時は 1 回再試行) |

既に有効な `/data/cookies.json` があれば、ブラウザによる再ログインは行わずそのまま
再利用する。

ログイン処理自体が失敗した場合は exit code `1` で終了する。cookie の有効性を
判定不能だった場合 (timeout / network error / cookie 検証時の Chromium 起動失敗等) は、既存の `ct0`/`auth_token`
を変更せず exit code `2` で終了する。

複数アカウントを同一 IP・同一環境から短時間に連続してログインさせると不正検知を
誘発することを確認済み (詳細は下記「既知の制約」参照)。

## 実行 (daemon モード)

HTTP サーバーとして常駐し、リクエストごとに異なるアカウントでログインできる。
**エンドポイント自体に認証機構はないため、外部から直接アクセスできない
ネットワーク構成 (docker network の内部限定公開等) で運用すること。
リクエストボディに生パスワードが乗り、レスポンスに `ct0` / `auth_token` が
乗るため、この前提が崩れると認証情報・トークンが漏洩する。**

```bash
docker run --rm -d \
  -e MODE=daemon -p 127.0.0.1:8080:8080 \
  -v "$(pwd)/data:/data" \
  twitter-cookie-issuer

curl -X POST http://localhost:8080/login \
  -H "Content-Type: application/json" \
  -d '{"username": "...", "password": "...", "otp_secret": "..."}'
```

once モードと同じ `SENTRY_DSN`/`SENTRY_ENVIRONMENT` が daemon モードにも適用される。

成功時は `{"status": "ok", "ct0": "...", "auth_token": "..."}` を返しつつ
`/data/cookies/{username}.json` にも保存する。

失敗時のレスポンスは以下の通り:

| ステータスコード | 状況 |
|---|---|
| `400` | `username`/`password` 等の必須項目が欠如している、body が JSON object でない、`username` の形式不正、`email`/`otp_secret` が文字列でない、`Content-Length` が不正 (数字以外・負数など) |
| `408` | body の受信が 30 秒間途絶えた (接続は閉じる) |
| `413` | `Content-Length` が 64 KiB (65536 バイト) を超えている (接続は閉じる) |
| `409` | 他のログイン処理の完了を `LOGIN_LOCK_TIMEOUT_SECONDS` 秒待ったが取得できなかった (排他制御により1度に1件のみ処理。待機自体は bounded で、即時 reject はしない) |
| `500` | ログイン処理自体が失敗 (message とスクリーンショットのパスを含む) |
| `503` | cookie の有効性を判定不能 (timeout / network error / cookie 検証時の Chromium 起動失敗等)。既存の `ct0`/`auth_token` は変更していない。呼び出し側は現状 fail-fast する設計のため、次回サイクル等での再試行を想定する。body は `{"status": "indeterminate", ...}` |
| `503` | X のアカウントロック / チャレンジ画面 (`x.com/account/access`) を検知した (クールダウン中の検証スキップを含む)。既存の `ct0`/`auth_token` は変更せず、フルログインも行わない (ロックを悪化させないため)。GlitchTip へは判定不能と別の fingerprint で `error` レベル通知する。body は `{"status": "account_locked", ...}` |
| `503` | 同時接続数が上限 (32) に達している。body は `{"status": "busy"}`。`GET /healthz` も対象になる |

また `GET /healthz` はプロセスの生存確認用エンドポイントで、同時接続数が上限に
達していなければ `200` `{"status": "ok"}` を返す。

待受ポートは環境変数 `PORT` (デフォルト `8080`) で変更可能。変更する場合は
`docker run -e PORT=... -p <PORT>:<PORT> ...` のように `-e`/`-p` を揃えて指定する。

`/login` の排他ロック待機の上限秒数は環境変数 `LOGIN_LOCK_TIMEOUT_SECONDS`
(デフォルト `180`) で変更可能。数値として解釈できない値や 0 以下、
`inf`/`nan` を指定した場合はデフォルト値にフォールバックする。

## 手動検証手順

1. `docker build` でイメージをビルドする。
2. 実アカウントの認証情報を使い once モードで `docker run` し、
   `/data/cookies.json` が生成されることを確認する。
3. 同条件で再実行し、cookie 再利用によりブラウザログインがスキップされ
   即座に結果が返ることをログ出力で確認する。
4. daemon モードで起動し、`curl` で `POST /login` を叩いて応答・
   `/data/cookies/{username}.json` の生成を確認する。
5. 意図的に誤ったパスワードを渡し、失敗時のスクリーンショットが
   `/data/screenshots/` に保存され、適切なステータスコード/メッセージが
   返ることを確認する。
6. コンテナ起動直後に `起動しました (MODE: once)` または
   `起動しました (MODE: daemon)` のログが出力されることを確認する。
7. `SENTRY_DSN` を GlitchTip project id 24 の DSN に設定した状態で意図的に誤った
   パスワードを渡し `docker run` する。GlitchTip 側 (project id 24) に
   `LoginError` のイベントが届くこと、およびイベント詳細のスタックトレースに
   `password`/`otp_secret` の生の値が含まれず `[Filtered]` と表示されることを
   確認する。
8. 有効な `/data/cookies.json` がある状態で、意図的にネットワークを遮断
   (例: `HTTPS_PROXY` に到達不能なアドレスを指定) した状態で `docker run`
   する。フルログインへフォールバックせず、once モードなら exit code `2`、
   daemon モードなら `POST /login` が `503` を返すこと、および
   `/data/cookies.json` の `ct0`/`auth_token` が変更されていないことを確認する。

## 既知の制約

- **ベースイメージ既定のタイムゾーンは UTC のため、必ず `-e TZ=...` を
  指定すること。** ベースイメージ (`mcr.microsoft.com/playwright/python`)
  は `tzdata` こそ導入済みだが、`/etc/localtime` が UTC のままになって
  いる。この状態だとブラウザの `Intl.DateTimeFormat` が `UTC` を報告し、
  送信元 IP のジオロケーション (実際の実行ホスト所在地) と食い違う。
  IP とタイムゾーンの不一致は不正検知システムの代表的なシグナルであり
  ([Castle blog](https://blog.castle.io/how-to-detect-browser-time-zone-using-javascript/))、
  ログインブロックの一因になり得ることを確認済み。`-e TZ=Asia/Tokyo` のように
  実行ホストの実所在地に合わせた値を渡せば、Dockerfile 側の変更なしに
  `zoneinfo` データベースから正しく解決される。
- 複数アカウントを同一 IP・同一環境から短時間に連続してログインさせると、
  X 側の不正検知がクレデンシャルスタッフィングのような挙動とみなし、
  汎用エラーでブロックすることを確認済み。複数アカウントを本格運用する場合は
  アカウントごとに異なる `HTTP_PROXY`/`HTTPS_PROXY` を指定すること。
- daemon モードのエンドポイントには認証機構がないため、ネットワーク分離
  必須 (上記参照)。
- `/login` の排他ロック待機はリクエストごとに1スレッドを保持したまま行われる
  (待機自体は bounded だが、待機中もスレッド・fd は解放されない)。少数
  アカウントを順に処理する想定運用では問題にならないが、同時到達数が多い
  構成では待機スレッドが積み上がる点に注意。
- クライアント側の HTTP タイムアウトが `LOGIN_LOCK_TIMEOUT_SECONDS` より
  短い場合、クライアントが切断した後もサーバー側はロック取得・ログイン処理
  を継続する (結果は次回同一 username リクエストのために cookie キャッシュ
  へ保存される)。クライアントのタイムアウトは `LOGIN_LOCK_TIMEOUT_SECONDS`
  + ログイン処理の想定最大所要時間より長く設定すること。

## ディレクトリ構成

```
src/
  __init__.py         # パッケージマーカー (中身なし)
  __main__.py         # CLI エントリーポイント (once/daemon モード分岐、`python -m src` で起動)
  config.py           # once モード用の環境変数読み込み
  login.py            # patchright によるログイン・cookie 再利用判定
  error_reporting.py  # Sentry (GlitchTip 互換) 初期化と機密値のスクラビング
tests/                # unittest によるテスト
Dockerfile
entrypoint.sh         # xvfb-run 経由で python -m src を起動するラッパー
.dockerignore
requirements.txt
```

調査過程で作成した不採用実装・検証スクリプト群 (`trash/`) と、ボット判定回避手法の
詳細な調査ログ (`KNOWLEDGE.md`) は `.gitignore` で除外されている。運用者のローカル
環境には残るが、手法の詳細を公開リポジトリに含めないよう git 管理には含めていない。

## テスト

依存パッケージをインストールした環境で、リポジトリのルートから実行する。

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -t .
```

## ライセンス・免責事項

[MIT License](./LICENSE) の下で公開しているが、本ツールは Twitter/X のボット判定を
回避する自動化を行うものであり、**利用は Twitter/X の利用規約に抵触する可能性がある**。
本ツールの利用によって生じたアカウント停止・利用規約違反等の一切の結果について、
作者は責任を負わない。利用は自己責任で行うこと。
