# サンプルスレッド：台本どおりにテストネットへ書き込む

「このようなスレッドが建つかも」というサンプルを、台本（`thread_monacoin.txt`）からテストネットに書き込む。
4人のテスト用アカウントで、スレ立て・プロフィール・レス100件・投げ銭20件を送る。テストではないので合否の判定は最後の検証だけ。

| 項目 | 内容 |
| --- | --- |
| 世代 | gen02（magic 0xDE02）。gen01 のデータは見えないので、プロフィールも台本で設定し直す |
| 送り方 | 層D と同じ：WebAPI の `/tx/build/*` で組み、wallet で署名し（Mpurse の代わり）、`/tx/broadcast` で送る |
| UTXO | Mpurse と同じ Monaparty のサーバー（`_t_api`）の `get_unspent_txouts` から取り、大きい順に最大 50 個を候補にする |
| 順序 | 台本の「ラウンド」ごとに送り、承認を待って次へ。同じブロックの中の並びは保証されないので、引用・投げ銭の相手は前のラウンドに置く |
| 時間 | 48ラウンド。1ラウンドにブロック1〜2個分、スレ立て後の K=6 ブロックの待ちを含めて 1.5〜2 時間ほど |
| 費用 | 手数料 約0.40 MONA ＋ dust 約0.08 MONA（`check` の概算）。投げ銭 1.364 MONA はアカウントの間を動くだけ |

## 1. 前提

- テストネットの monacoind が同期済みで `txindex=1`、yang / bosshi / mocha / radeo の鍵がノードの wallet にある（層C2・層D と同じ）
- `fastapi` と `uvicorn` が入っている（WebAPI を uvicorn で起動するため）
- このフォルダ（`test_sample/`）の1つ上に `indexer.py`・`webapi.py` などのソースがある
- `test_sample/` は他のテストフォルダのコードを import しない（`slib.py` は `test_d/dlib.py` から必要な部品だけを写したもの）

## 2. 環境変数

| 名前 | 値 |
| --- | --- |
| `BBS_NETWORK` | `test` |
| `BBS_TESTNET_GEN` | `02` |
| `RPC_*` | `jsonrpc.py` と同じ。WebAPI のプロセスにも引き継ぐ |
| `BBS_START_HEIGHT` | 任意。初回の `send` の `--from` の代わり |
| `SAMPLE_WALLET` | wallet を複数読み込んでいるときだけ（無ければ `D_WALLET`・`C2_WALLET`） |
| `SAMPLE_UTXO_API` | UTXO の取得元。既定は `https://testnet-monapa.electrum-mona.org/_t_api`（`proxy_to_counterpartyd` で `get_unspent_txouts` を呼ぶ）。`wallet` にすると wallet の `listunspent` を使う |
| `SAMPLE_POLL` | 承認待ちのポーリング間隔（秒、既定 15） |

```shell
$env:BBS_NETWORK = "test"
$env:BBS_TESTNET_GEN = "02"
```

## 3. 実行

```sh
python test_sample/run_sample.py check                # 台本の検査と概要（送信なし。環境変数も不要）
python test_sample/run_sample.py send --from 2975000  # 送信 → 終わったら検証（初回は同期を始める高さが要る）
python test_sample/run_sample.py status               # 進み具合
python test_sample/run_sample.py verify               # 検証だけ
```

- `--from` は gen02 の掲示板を始めた高さ以下にする。まだ何も書いていなければ、いまの高さでよい（足りないと `send` が案内する）。
  2回目以降は状態ファイルの値を使う
- `--yes` で確認のプロンプトを省く。`--script` で別の台本を使う
- 途中で止めても（Ctrl+C・停電など）、もう一度 `send` を実行すれば続きから再開する
- 終了コード：0 = 完了・検証PASS / 1 = 検証にFAILあり / 2 = 停止・中断・前提を満たさない

## 4. 同じ題名のスレッドがあるとき

`send` は最初に DB（開始高から末尾まで）を同期し、台本と同じタイトルのスレッドを探す。

| 状況 | 動き |
| --- | --- |
| 状態ファイルにスレッドの記録がある | そのスレッドの続きから再開する。同じタイトルの別のスレッドがあれば注意を出すだけで、そちらには書かない |
| 記録が無く、同じタイトルのスレッドがある | **停止**して一覧（thread_id・作成者・レス数）を出す |
| 上で `--resume` を付けた | そのスレッドを**引き継ぐ**（下記）。複数あれば `--thread ID` で選ぶ。作成者が台本のスレ主でなければ停止 |
| 記録も同じタイトルのスレッドも無い | 新しくスレッドを建てる |

引き継ぎ（`--resume`）は、状態ファイルを消してしまったときや、別の PC から続きを送るときに使う。

1. 4アカウントの未承認の出力が無くなるまで待つ（送ったばかりの Tx はまだ読み取りAPI に出ないので、二重に送らないため）
2. 台本の順に、チェーン上のものと照らし合わせる
   - レス：投稿者と本文（引用を stxid に置き換えたもの）が一致する
   - 投げ銭：投げ主・対象レスの stxid・額が一致する
   - プロフィール：いまの値に台本の値が含まれている
3. 最初から欠けなく揃っているラウンドまでを完了とみなし、続きから送る

同じタイトルで新しいスレッドを建て直したいときは、台本のタイトルを変える。

## 5. ファイル

| ファイル | 内容 |
| --- | --- |
| `thread_monacoin.txt` | 台本。書式は先頭のコメント |
| `run_sample.py` | 入口（`check`・`send`・`verify`・`status`） |
| `script.py` | 台本の読み込みと検査（プロジェクトのコードに依存しない） |
| `sample.py` | 送信・再開・引き継ぎ・検証 |
| `slib.py` | ノード・wallet・UTXO の API・indexer・WebAPI の部品 |

台本の検査（`check`）で見るもの：ラウンドの番号、`[thread]` が最初のラウンドに1つ、タイトル（30文字・96バイト）と説明（合計360バイト）、
プロフィールの key、レスの本文（340バイト以内・引用を除いて3文字以上。`script.py` の `POST_MIN_CHARS`）、引用先と投げ銭先が前のラウンド、自分のレスへの投げ銭が無いこと、投げ銭が dust 以上。

残高の確認（`send` の最初）は、台本の順に出入りを追って「いちばん減った時点の額」で見る（受け取った投げ銭は次のラウンドから使える前提）。
投げ銭はアカウントの間を動くだけなので、投げ銭の合計は要らない。
 
UTXO の候補は 0.01 MONA 以上のものを大きい順に最大 50 個（WebAPI の上限）渡す。
受け取った投げ銭やお釣りで UTXO が細かく分かれるため、候補が少ないと残高が足りていても大きい投げ銭（0.7974 MONA）の build が 400（残高不足）になる。
 
### 台本の一覧
 
| 台本 | 内容 | 規模 |
| --- | --- | --- |
| `thread_monacoin.txt` | 最近の Monacoin は悲観か楽観か | レス 100・投げ銭 20・48 ラウンド |
| `crypto_wars_board.txt` | 映画「ビットコイン・ウォーズ 暗号資産の行方」を時系列で語る | レス 1000（上限まで）・投げ銭 400（対象 300 レス、100 件は重複）・1003 ラウンド |
 
`crypto_wars_board.txt` は `--script crypto_wars_board.txt` で指定する（状態ファイルは `state_crypto_wars_board_gen02.json`）。
 
- 1ラウンドにレス1件なので、1000 ブロック以上かかる（ブロック間隔 約1.5分として 25〜30 時間。途中で止めて再開できる）
- 費用の概算：手数料 約4.2 MONA ＋ dust 約0.6 MONA。必要な手持ちは1アカウントあたり 約1.9〜2.6 MONA（`send` が表示する）
- 1000 件目の後のラウンドは投げ銭だけ（スレッドが full になっても投げ銭はできることの確認になる）
- 重複の 100 件のうち 25 件は、同じ人が同じレスに同じ額をもう一度投げる
 
## 6. 生成物

`state_thread_monacoin_gen02.json`（状態ファイル。送った Tx の txid と署名済み Tx）、`sample_gen02.db`（検証用の DB）、
`sample_gen02.api.log`（WebAPI のログ）。リポジトリには入れない。

## 7. WebUI で見る

この DB はスクリプト専用。WebUI で見るときは、常駐の indexer と WebAPI を `BBS_TESTNET_GEN=02`、`BBS_START_HEIGHT` を
`send` の開始高以下にして別の DB で動かす。`verify` の最後に thread_id を表示する。
