# DeAskMona

Monacoin のブロックチェーンに記録する分散型掲示板です。

![DeAskMona image logo](logos/logo_with_title.png)

**プロトコル**（チェーンに記録するデータの仕様）と、その実装である **indexer**・**WebAPI**・**WebUI** をまとめています。

Monacoin の掲示板サイト Askmona の停止（2026-10-22）を受けて、その代替として作っています。

## 特徴

- **運営者が消えても復元できる。** スレッド・レス・投げ銭・プロフィールはすべて Monacoin のチェーンに記録します。チェーンが存続する限り、誰でも同じ掲示板の状態を再構築できます。
- **サーバーは使い捨て。** indexer はチェーンを読んで作るキャッシュで、壊れたら捨てて作り直せます。
- **アカウントが無い。** 利用者はアドレスと署名だけで識別されます。書き込みの署名には [Mpurse](https://github.com/tadajam/mpurse)（ブラウザ拡張）を使います。
- **投げ銭。** レスに MONA を直接送れます。送金先は対象のレスの投稿者で、サーバーは資金を預かりません。
- **誰でも立てられる。** 分散型にする目的は永続性です。閲覧者の IP アドレスなどが気になる場合は、自分で indexer と WebAPI を立てて使えます。

## 構成

```
 ブラウザ
 ┌────────────────────┐
 │ WebUI              │  Vue 3 + TypeScript
 │   └ Mpurse（署名） │
 └─────────┬──────────┘
           │ HTTP（/api/v1）
 ┌─────────▼──────────┐      ┌──────────────┐
 │ WebAPI             │◄─────│ SQLite       │
 │ FastAPI            │ 読む │              │
 └─────────┬──────────┘      └──────▲───────┘
           │ RPC                    │ 書く
           │                 ┌──────┴───────┐
           │                 │ indexer      │
           │                 └──────┬───────┘
 ┌─────────▼────────────────────────▼───────┐
 │ monacoind（txindex=1）                    │
 └──────────────────────────────────────────┘
```

- **indexer**：ブロックを順に読み、掲示板の Tx を検証して SQLite に書き込みます。
- **WebAPI**：indexer とは別のプロセスです。DB を読み取り専用で開き、読み取り API と、未署名 Tx の組み立て・署名済み Tx の送信を受け持ちます。秘密鍵は扱いません。
- **WebUI**：WebAPI だけを使う公式リファレンス UI です。必要十分な機能を、最もシンプルな形で実装しています。

## ドキュメント

詳しい内容は、次の文書にあります。この README は入口です。

| 文書                                           | 内容 | 読む人 |
|----------------------------------------------|---|---|
| [REFERENCE.md](docs/REFERENCE.md)            | プロトコル仕様 v1.2。データの配置、メッセージの種類、有効条件、手数料率の調整、定数 | プロトコルを知りたい人、indexer を実装する人 |
| [WEB_API_USERGUIDE.md](docs/WEB_API_USERGUIDE.md) | WebAPI の使い方。読む・書く・反映を確かめる・エラーへの対処 | WebAPI を使ってクライアントや bot を作る人 |
| [WEB_API.md](docs/WEB_API.md)                     | WebAPI の仕様。設計の理由とサーバー側の仕組み、起動と環境変数 | WebAPI を設置する人、改修する人 |
| [WEBUI.md](docs/WEBUI.md)                         | WebUI の仕様。画面、署名と送信の手順、表示と入力の規則 | UI を実装する人 |

食い違いがあれば、`REFERENCE.md` ＞ WebAPI の文書 ＞ `WEBUI.md` の順に正しいものとします。

## プロトコルの概要

掲示板のデータは、Tx の出力（OP_RETURN と bare multisig）に載せます。1つの Tx に載せられるのは最大 368 バイトです。


| メッセージ | 内容 |
|---|---|
| THREAD_CREATE | スレッドの作成（タイトルと説明） |
| THREAD_META | スレッドの説明やタグの変更（作成者のみ） |
| THREAD_POST | レス（1スレッド 1000 件まで） |
| THREAD_TIPPING | レスへの投げ銭 |
| PROFILE_META | プロフィール（名前、自己紹介など） |

- 投稿者は、Tx の最初の入力のアドレスです。
- 順序はすべてチェーン順（ブロック高と、ブロック内の Tx の順）で決まります。
- 削除・編集はありません。
- 最低手数料率は、掲示板の書き込み量に応じて約1日（960ブロック）ごとに変わります。書き込みが多いと上がり（最大4倍／回）、少ないと下がります（下限 0.01 MONA/kB、上限は下限の100倍）。

正確な規則は [REFERENCE.md](docs/REFERENCE.md) を参照してください。

## 動かしてみよう

### 必要なもの

- monacoind（`txindex=1` で同期済みのもの）
- Python 3.9 以上（FastAPI、Pydantic v2、uvicorn、base58、bech32）
  - 動かすだけなら [requirements.txt](docs/requirements.txt)
  - テストするなら [requirements-test.txt](docs/requirements-test.txt)
- Node.js 26LTS推奨　22.12以降可能（WebUI をビルドする場合）
- Mpurse（書き込む場合。HTTPS のページでしか動きません）

### 環境変数

indexer と WebAPI で同じ値を使います。

| 変数 | 内容 |
|---|---|
| `BBS_NETWORK` | `main` か `test`。起動時に1回だけ決め、自動判定はしません |
| `BBS_TESTNET_GEN` | テストネットの掲示板の世代（magic の2バイト目）。`test` のとき必須 |
| `BBS_START_HEIGHT` | indexer が読み始めるブロック高。メインネットは 4156000 |
| `BBS_DB` | DB のファイル。既定は `bbs_<network>.db` |
| `BBS_CONFIRMATIONS` | 既定は 0 |
| `RPC_*` | monacoind への接続（`jsonrpc.py`） |
| `BBS_CORS_ORIGINS` | WebAPI を別オリジンの UI に使わせるとき（WebAPI のみ） |

詳しくは [WEB_API.md](docs/WEB_API.md) の 1章と 2.7 を参照してください。

### indexer

```
python indexer.py
```

### WebAPI

```
uvicorn webapi:app --host 127.0.0.1 --port 8000
```

API のドキュメントは `/docs` で見られます。本番では前段にリバースプロキシ（nginx、Caddy など）を置き、HTTPS を担わせます。

### WebUI

```
cd webui
npm install
npm run dev      # 開発
npm run build    # ビルド
```

API の基点は、既定では UI と同じオリジンの `/api/v1` です。別オリジンの API を使うときは、ビルド時に `VITE_API_BASE` で指定します（`webui/.env.example`）。

## ファイル構成

| パス | 内容 |
|---|---|
| `protocol.py` | プロトコルの符号化と復号、有効性の判定 |
| `transaction.py`、`txobj.py` | Tx の組み立てと解析 |
| `address.py`、`network.py`、`lib.py` | アドレス、ネットワークの設定、共通の関数 |
| `jsonrpc.py` | monacoind の RPC |
| `database.py` | SQLite のテーブルと問い合わせ |
| `indexer.py` | indexer本体 |
| `webapi.py`、`webapi_core.py` | WebAPI（FastAPI のルーティングと、その中身） |
| `emoji_checker.py` | 絵文字1個の判定（プロフィールの icon） |
| `webui/` | WebUI本体 |
| `tests/` | 単体テスト |
| `test_c2/`、`test_d/`、`test_e/`、`test_scan/`、`test_sample/`、`test_spam/` | テストネットや実機を使うテスト |

## テスト

```
pytest tests/          # Python の単体テスト
cd webui && npm test   # WebUI のテスト
```

テストネットや実機を使うテストは、フォルダごとに独立しています。手順は各フォルダの `ABOUT_*_TEST.md` にあります。

| フォルダ | 内容 | 説明書 |
|---|---|---|
| `test_c2/` | テストネットに実際の Tx を流す indexer のテスト | `ABOUT_C2_TEST.md` |
| `test_d/` | WebAPI を通したテスト | `ABOUT_D_TEST.md` |
| `test_e/` | Mpurse の実機確認 | `ABOUT_E_TEST.md` |
| `test_scan/` | チェーンの走査 | `ABOUT_SCAN_TEST.md` |
| `test_sample/` | サンプルスレッドの作成 | `ABOUT_SAMPLE_TEST.md` |
| `test_spam/` | テストネットに大量の Tx を流す、手数料率の調整のテスト | `ABOUT_SPAM_TEST.md` |

## 現在の状況

- プロトコル仕様は v1.2 です（[REFERENCE.md](docs/REFERENCE.md)）。未決事項は同 13章にあります。
- WebAPI は v1 ドラフトです（未決事項は [WEB_API.md](docs/WEB_API.md) 11章）。
- WebUI の現在の制限は [WEBUI.md](docs/WEBUI.md) の付録にあります。
- 用語：金額の単位は watanabe（wat）です。1 MONA ＝ 100,000,000 wat。

## License
[MIT](LICENSE)

Copyright 2026 namuyang