# WebAPI 仕様（v1 ドラフト）

更新日：2026-12-16

分散型Askmona（DeAskMona） の WebAPI の仕様。実装は `webapi.py`（FastAPI のルーティング）と `webapi_core.py`（FastAPI に依存しない中身）。プロトコルは `REFERENCE.md`、DB は `database.py` を参照する。

---

## 1. 前提

- FastAPI を使用する。依存（FastAPI、Pydantic v2）のバージョンは固定する。
- indexer とは**別プロセス**で起動する。DB は SQLite（WAL）を読み取り専用で開く。
- エンドポイントは**同期（`def`）**で書く（`sqlite3` と `jsonrpc.py` が同期のため）。
- 対象は Python 3.9 以上。型注釈に `Any` は使わない。
- ネットワーク（`BBS_NETWORK`）と magic（`BBS_TESTNET_GEN`）は indexer と同じ方法で起動時に決める（`make_magic`）。
- broadcast は自前の monacoind で行う。
- 確定データの読み取りAPI（4.1〜4.7）は mempool の TX を扱わない（ブロックに取り込まれたものだけを返す）。mempool を見るのは次だけ：未承認の予告（4.9。確定データとは別のエンドポイント）、TX組み立てで使う UTXO の確認（`gettxout`、5.1）、スレッド作成の結果（4.8）、broadcast が拒否されたときの txid の照会（6章）。
- 本番では前段にリバースプロキシ（nginx / Caddy）を置き、HTTPS と HTTP/2 を担わせる。開発時の HTTPS は uvicorn の `--ssl-keyfile` / `--ssl-certfile` と mkcert で用意する（Mpurse は HTTPS でないと動かない）。
- 起動：`uvicorn webapi:app --host 127.0.0.1 --port 8000`。API ドキュメントは `/docs`。
- 環境変数：`BBS_NETWORK`、`BBS_TESTNET_GEN`（test のとき必須）、`BBS_DB`（既定 `bbs_<network>.db`）、`BBS_CONFIRMATIONS`（indexer と同じ値、既定 0。同期の判定に使う）、`RPC_*`（`jsonrpc.py` と同じ。ノードの末尾の確認、UTXO の確認、スレッド作成の結果、broadcast、未承認の予告に使う）、`BBS_CORS_ORIGINS`（別オリジンのクライアントに API を使わせるとき。`*` またはカンマ区切りのオリジン。2.7）。
- DB 接続はリクエストごとに読み取り専用で開いて閉じる。FastAPI では依存とエンドポイント本体が別スレッドで動くことがあるため、`check_same_thread=False` で開く（1つの接続を同時に使うことはない）。
- 開いた直後に `BEGIN`（`Database.begin_read()`）し、1リクエストの読み取りを1つのスナップショットにする。DEFERRED の BEGIN はロックを取らず、最初の SELECT の時点の内容が閉じるまで同じに見える（WAL なので indexer の書き込みを妨げない）。これが無いと、1リクエストの中の SELECT の間に indexer がブロックを書き足したとき、スレッドの集計とレスの一覧、同期の確認と build の検査などが別の時点を読む。

---

## 2. 共通の規約

### 2.1 値の表現

| 種類 | 表現 |
|---|---|
| 金額 | wat の整数。入力（UTXO の `value`、投げ銭の `amount`）は 0〜10,512,000,000,000,000（発行上限 105,120,000 MONA。超えれば 422） |
| pos | 整数。`height << 20 \| txindex`。入力（`before_pos`・`after_pos`）は 0〜2^63−1（SQLite の整数の範囲。超えれば 422） |
| txid / blockhash | 表示順の hex 64桁（小文字） |
| stxid | 表示順の txid の先頭4バイト。hex 8桁（小文字） |
| アドレス | 文字列（Base58 / Bech32） |
| 時刻 | ブロック時刻の UNIX 秒。日本時間への変換はクライアントで行う |
| 色 | 投稿者の scriptPubKey の SHA-256 の先頭3バイトを `#rrggbb` で表したもの。サーバーで計算する |

### 2.2 パス

- 一覧を返すものだけ複数形（`/threads`、`/thread/{id}/posts`、`/user/{address}/tips`）、それ以外は単数形。
- プレフィックスは `/api/v1`。

### 2.3 ページング

- 引数は `before_pos` / `after_pos`（int）。どちらも**排他条件**（その pos の要素は含まない）。
- 次のページを取得するときは、取得した一覧の端の要素の pos を渡す（スレッド一覧では `last_pos`）。
- `before_pos` と `after_pos` の同時指定は 422。

### 2.4 authors マップ

ポスト一覧・投げ銭履歴・スレッド情報では、name と色を `authors` マップとして共通の形で返す。

```json
"authors": {
  "<address>": { "name": "名前 または null", "color": "#rrggbb" }
}
```

- `name` が未設定（または削除済み）なら `null`。デフォルト名「しがないモナコイナー」はクライアントで補う。

### 2.5 key-value

- **API層では value が空文字のもの（削除扱い）を除外して返す。** プロトコル上、削除された key は「未設定」と同じ状態であるため。
- DB層（`database.py`）は空文字をそのまま返す。
- スレッドの `description` だけは特別扱いし、常にトップレベルの `description: str` として返す（必須 key だが空文字もあり得るため）。`meta` には description 以外の key を入れる。

### 2.6 エラー

FastAPI 標準の `{"detail": ...}` の形で返す。

| コード | 用途 |
|---|---|
| 422 | 入力形式の誤り（Pydantic の検証、`before_pos` と `after_pos` の同時指定、不正なアドレス（ネットワーク違い、投稿者になれない形式の P2WSH を含む）、リクエストの未定義フィールドなど） |
| 400 | ルール違反（サイズ超過、自分自身への投げ銭、残高不足、broadcast の拒否など） |
| 404 | スレッド・ポスト・投げ銭対象が存在しない。スレッド作成の結果（4.8）で、その Tx がこの掲示板のスレッド作成ではない |
| 409 | 状態による拒否（`waiting`、`full`、メタ更新者がスレッド作成者でない、同じ stxid のレスが先にある投げ銭の対象、UTXO の申告がノードと違う・使用済み） |
| 503 | DB を開けない。indexer がまだ1ブロックも処理していない（`/info` 以外の、高さを使う読み取り）。indexer とノードが同期していないときの TX組み立て（5.1）。UTXO の確認・スレッド作成の結果・broadcast でノードに接続できない |

### 2.7 CORS

API を公開し、どこに置いた UI からでも（利用者が選んだ API サーバーを）使えるようにする。API は認証情報を持たない設計を原則とするので、CORS を開いても利用者になりすます操作（CSRF）は成り立たない。

| `BBS_CORS_ORIGINS` | 動作 | 用途 |
|---|---|---|
| 未設定・空（既定） | CORS のヘッダーを出さない | 同じオリジンの UI だけ（リバースプロキシで `/api/` を振り分ける） |
| `*` | どのオリジンからも使える | **公開 API**（本番の想定） |
| `https://a.example,https://b.example` | 列挙したオリジンだけ | 自分の UI を別のドメインに置くとき |

- 付けるヘッダー：`Access-Control-Allow-Origin`（`*` か、一致したオリジン）、事前確認（OPTIONS）には `Access-Control-Allow-Methods: GET, POST`、`Access-Control-Allow-Headers`（`Content-Type`）、`Access-Control-Max-Age: 86400`。
  - JSON の POST（`/tx/build/*`・`/tx/broadcast`）は、ブラウザが先に OPTIONS で確かめる。その結果を1日キャッシュさせる（Chrome は2時間で打ち切る）。GET は `Accept` だけなので事前確認は無い。
  - 他のメソッドやヘッダーの事前確認は 400。
- **`Access-Control-Allow-Credentials` は付けない。** Cookie や HTTP 認証を使わないため（`*` と組み合わせられないという制約も避けられる）。将来、認証の要る API を足すときは、この前提を見直す。
- エラーの応答（4xx・503）にも付く（別オリジンの UI が `detail` を読めるように）。500（想定外の例外）には付かない。
- **CORS のヘッダーは WebAPI だけで付け、前段のリバースプロキシでは付けない。** 両方で付けると `Access-Control-Allow-Origin` が2つになり、ブラウザがエラーにする。
- 値は起動時に検査し、誤りがあれば起動しない（`webapi.parse_cors_origins`）。
  - オリジンは `scheme://host[:port]`。scheme とホストは小文字に、既定のポート（`:443`・`:80`）は省いてそろえる（ブラウザが送る `Origin` ヘッダーと同じ形）。
  - パス・末尾の `/`・クエリ・ユーザー情報を含むもの、`http` / `https` 以外、ASCII 以外（国際化ドメインは `xn--` の形で書く）、`*` と他のオリジンの混在は誤り。
- 悪用の対策は CORS ではない。CORS はブラウザが守る仕組みで、curl やスクリプトからの呼び出しは止められない。負荷や悪用への対策は、リバースプロキシの流量制限で行う。特に、リクエストごとにノードの RPC を呼ぶ `/tx/build/*`（入力ごとに `gettxout`）、`/tx/broadcast`、`/tx/{txid}/thread`（`getrawtransaction`・`getblockheader`）を対象にする。
  - RPC は1本のロックで順に処理する（`jsonrpc.py`）。これらを連打されると裏のノード監視の RPC が後ろに並び、60秒届かないと `sync` が `unknown` になって、全員の TX組み立てが 503 になる（4.1）。
- [要確認] 公開された UI から、利用者の手元の API（`http://127.0.0.1:8000` など）を呼ぶ場合は、Chrome のローカルネットワークへのアクセス制限（旧 Private Network Access）に当たる可能性がある。この使い方を想定するときに調べる。

---

## 3. エンドポイント一覧

| メソッド | パス | 用途 |
|---|---|---|
| GET | `/api/v1/info` | indexer とノードの末尾、同期の状態、定数（ポーリング用） |
| GET | `/api/v1/threads` | スレッド一覧 |
| GET | `/api/v1/thread/{thread_id}` | スレッド情報（meta を含む） |
| GET | `/api/v1/thread/{thread_id}/posts` | ポスト一覧 |
| GET | `/api/v1/thread/{thread_id}/post/{stxid}` | 引用先ポストの単発取得 |
| GET | `/api/v1/user/{address}` | プロフィールと投げ銭の送受信合計 |
| GET | `/api/v1/user/{address}/tips` | 投げ銭履歴（送受信を同一時系列） |
| POST | `/api/v1/tx/build/thread_create` | THREAD_CREATE の未署名TX |
| POST | `/api/v1/tx/build/thread_meta` | THREAD_META の未署名TX |
| POST | `/api/v1/tx/build/thread_post` | THREAD_POST の未署名TX |
| POST | `/api/v1/tx/build/thread_tipping` | THREAD_TIPPING の未署名TX |
| POST | `/api/v1/tx/build/profile_meta` | PROFILE_META の未署名TX |
| POST | `/api/v1/tx/broadcast` | 署名済みTXの送信 |
| GET | `/api/v1/tx/{txid}/thread` | 送った THREAD_CREATE がスレッドになったか（4.8） |
| GET | `/api/v1/pending` | mempool にある未承認のスレッド作成・レスの予告（4.9） |
| GET | `/api/v1/feerates` | 手数料率の決定の履歴（直近のエポック。4.10） |

- `/tx/build/*` はサーバーの状態を変えない。リクエストが大きい（UTXO、本文、key-value）ため POST を使う。実際に効果が出るのは broadcast の後。
- `/tx/check`（testmempoolaccept）は設けない。`sendrawtransaction` が同じ検証を行い、拒否理由を返すため。

---

## 4. 読み取りAPI

### 4.1 `GET /api/v1/info`

indexer の末尾（DB の最新の処理済みブロック）、ノードの末尾、同期の状態、クライアントが使う定数を返す。
DB が空でも、ノードに接続できなくても **200** を返す（同期の進み具合や障害を画面に出すため）。DB を開けないときだけ 503。

| フィールド | 内容 |
|---|---|
| `height` / `blockhash` | indexer の末尾。まだ1ブロックも処理していなければ `null` |
| `node` | ノードの末尾 `{height, blockhash, initial_block_download}`（`getblockchaininfo`）。ノードに接続できなければ `null` |
| `behind` | indexer の遅れ = max(0, `node.height` − confirmations − `height`)。どちらかが不明なら `null` |
| `sync` | 下の規則で判定した状態 |
| `pending_rev` | 未承認の予告（4.9）の版。予告の中身が変わるたびに増える。WebAPI を再起動すると 0 から数え直す |
| `k`、`max_posts`、`dust` | 定数（6、1000、78,000） |
| `min_fee_by_kb` | 手数料率の下限（1,000,000 wat/kB）。いま要求される値は `fee.fee_by_kb` |
| `fee` | 手数料率の状態（下表）。indexer がまだ1ブロックも処理していなければ `null` |

`fee`（手数料率の調整。`REFERENCE.md` 1.1。`height` は indexer の末尾）：

| フィールド | 内容 |
|---|---|
| `fee_by_kb` | 次のブロック（`height` ＋ 1）で要求される手数料率（wat/kB） |
| `next_fee_by_kb` | 次に適用される手数料率 |
| `next_fee_fixed` | `true`：決定済みで適用待ち（決定ブロックから L ＝ 50 ブロックの間）。`false`：まだ決定前で、`next_fee_by_kb` は現在の窓の使用量のまま決まった場合の予想（使用量は増える一方なので、予想は上がることはあっても下がることはない） |
| `next_fee_from` | `next_fee_by_kb` が適用される最初のブロックの高さ |
| `next_fee_in` | 現在の `fee_by_kb` が続く残りのブロック数（＝ `next_fee_from` − (`height` ＋ 1)。1ブロック約90秒） |
| `epoch_end` | 次の決定ブロックの高さ（960 の倍数） |
| `epoch_used_vsize` | 現在の窓（ひとつ前の決定ブロックの次から `height` まで）で有効になった掲示板 Tx の vsize の合計。混雑度の目安は `epoch_used_vsize` ÷ `up_vbytes` |
| `up_vbytes`、`down_vbytes` | 窓の使用量がこれを超えると上がる（200,000）、下回ると下がる（100,000）。超過・下回りが大きいほど大きく変わる（階段は REFERENCE.md 1.1）。その間は据え置き |
| `max_fee_by_kb` | 手数料率の上限（100,000,000 wat/kB） |

- 値は DB の `fee_epoch` テーブル（決定値）と `block.vsize`（ブロックごとの使用量）から計算する。

`sync` の判定（confirmations は `BBS_CONFIRMATIONS`、許容幅は1ブロック）：

| sync | 条件 |
|---|---|
| `unknown` | ノードに接続できない（`node` は `null`）。読み取りは動く |
| `node_syncing` | ノード自体が初回同期中（`initial_block_download` が true） |
| `syncing` | indexer がまだ1ブロックも処理していない、`behind` が許容幅（1）を超えている、indexer の末尾のブロックがノードのチェーンに無い（同じ高さのハッシュが違う＝reorg の処理待ち）、またはノードの末尾が indexer の末尾より許容幅を超えて低い（ノードの `-reindex` の途中など） |
| `synced` | それ以外 |

- 許容幅を1ブロックにするのは、新しいブロックの直後は indexer が数秒遅れるのが普通のため。
- ハッシュは indexer の末尾の高さで比べる。ノード側のハッシュは、裏のスレッドが先に引いておいたもの（ノードの末尾から confirmations ＋ 許容幅のブロック分。下記）を使い、リクエストのたびには RPC を呼ばない。indexer の末尾がその範囲より古ければ `syncing`。
- indexer の末尾がノードの監視結果より高い（監視は3秒ごとなので、その間に indexer が次のブロックを処理した）ときは、ノードの末尾の高さで比べる。DB にもその高さのブロックがあるので、同じチェーンかを確かめられる（許容幅の1ブロックまで）。
- ノードの値は**裏のスレッドが定期的に確かめ**（`NodeStatus`、**3秒**ごとに `getblockchaininfo` を1回）、`/info` と TX組み立ては最後の結果を読むだけで RPC を待たない。ノードが重い・接続できないときも `/info` は遅くならない。
  - `getblockhash` は末尾のハッシュが変わったときだけ、末尾から confirmations + 1 ブロック手前までを引き直す（indexer の末尾のハッシュと比べるため）。
  - RPC が失敗したら `unknown`。時間がかかっているだけなら、終わるまで前の結果を使う（RPC の時間切れ 30秒は短くしない。ノードはときどき重くなるが、ほとんどはそのまま正常に終わるため）。
  - 最後の確認から **60秒** を過ぎたら `unknown`（裏のスレッドが止まったときの保険。時間切れ＋間隔より長くする）。
  - スレッドは起動時（FastAPI の lifespan）に始め、最初の確認を最大3秒待ってから受け付ける（ノードが応答しなくても起動は止めない。その間の `/info` は `unknown`）。終了時に止める。
- indexer が止まっているのか遅れているだけなのかは区別できない（区別するには indexer が最後にノードを確認した時刻を DB に書く必要がある。必要になったら meta テーブルで対応する）。

### 4.2 `GET /api/v1/threads`

| 引数 | 既定値 | 説明 |
|---|---|---|
| `before_pos` | なし（最新から） | この `last_pos` より古いものを返す |
| `limit` | 20 | 1〜100 |

- `last_pos` の降順。`last_pos` は「最新の有効レスまたは有効チップ、どちらも無ければ作成TX」の pos。
- 各スレッドに `post_count`、`tip_total`、`fee_total` を含める。`fee_total` は post と tip の fee の合計（スレ立て・メタ更新の fee は含めない）。

### 4.3 `GET /api/v1/thread/{thread_id}`

- スレッド一覧の項目に、`txid`、`author`、`meta`、`state`、`postable_height`、`authors` を加えたもの。存在しなければ 404。
- `state`：
  - `waiting`：最新 height + 1 < (thread_id >> 6) + K（まだ書き込みが有効にならない。thread_id >> 6 は作成ブロックの高さ。`REFERENCE.md` 第4章）
  - `full`：`post_count` ≥ 1000
  - `open`：それ以外
- `postable_height` = (thread_id >> 6) + K。

### 4.4 `GET /api/v1/thread/{thread_id}/posts`

| 引数 | 既定値 | 説明 |
|---|---|---|
| `before_pos` | なし | この pos より古いものを返す |
| `after_pos` | なし | この pos より新しいものを返す（自分の投稿の取り込み確認にも使う） |
| `limit` | 50 | 1〜1000 |

- どちらも未指定なら**最新の `limit` 件**。
- 返す順序は**常に昇順**（`before_pos` の場合もサーバーで並べ直す）。
- 各ポストに次を含める：
  - `no`：レス番号（スレッド内の取り込み順の通番、1〜1000）
  - `tip_total`：そのポストへの投げ銭の合計。`target_stxid` で集計し、同じ stxid のポストが複数あれば**最古のポストにだけ**載せる（プロトコルの投げ銭対象の決め方と同じ）
- スレッドが存在しなければ 404。

### 4.5 `GET /api/v1/thread/{thread_id}/post/{stxid}`

- 引用先のマウスオーバー表示とジャンプ用。stxid に一致する**最古**のポストを返す。
- `no` と `pos` を含めるので、クライアントはジャンプ先を特定できる。
- 無ければ 404。

### 4.6 `GET /api/v1/user/{address}`

- `profile`（空文字を除外した key-value）、`color`、`tip_sent_total`、`tip_received_total` を返す。
- 投稿や投げ銭が無いアドレスでも 200（profile は空、合計は 0）。
- アドレスは**投稿者になれる形式（P2PKH / P2SH / P2WPKH、`REFERENCE.md` 第1章）だけ**を受け付ける。P2WSH はアドレスとしては正しくても、投稿者にも投げ銭の受取人にもなれないので 422（不正なアドレス）。ネットワーク違い・witness v1 以降も 422。4.7 も同じ。
- P2SH は旧形式のバージョンバイトでも受け付け、`address` は新形式の表記で返す。

### 4.7 `GET /api/v1/user/{address}/tips`

| 引数 | 既定値 | 説明 |
|---|---|---|
| `before_pos` | なし（最新から） | この pos より古いものを返す |
| `limit` | 25 | 1〜100 |

- 送った投げ銭と受け取った投げ銭を**同一の時系列**（pos の降順）で返す。引数で方向を絞り込むことはしない。
- 各行に `direction`（`sent` / `received`）と `counterparty`（送った行では受け取り主、受け取った行では投げ主）を含める。
  `counterparty` は「パスのアドレスから見た相手」で、DB の `tip.target`（常に受け取り主）とは意味が違う（received の行では DB の `author` にあたる）。
- `thread_title`、`comment`（UIでは非表示）を含める。

### 4.8 `GET /api/v1/tx/{txid}/thread`

送った THREAD_CREATE の Tx（`txid`、表示順の hex 64桁。大文字も可）が、スレッドになったかを返す。1ブロックで有効な THREAD_CREATE は64件までなので（`REFERENCE.md` 第4章）、それを超えた分は無効になる。送ったクライアントが、自分の Tx がどちらになったかを知るためのもの。

| `status` | 条件 | `thread_id` / `height` |
|---|---|---|
| `created` | DB にその txid のスレッドがある | スレッドの id と作成ブロックの高さ |
| `pending` | mempool にある、またはブロックに入ったが indexer がまだそのブロックを処理していない（reorg の処理待ちを含む） | `null` / 入っていればその高さ |
| `block_full` | indexer が処理したブロックに入ったがスレッドになっておらず、そのブロックのスレッドが64件ある（先に作成されたスレッドで上限に達していた） | `null` / その高さ |
| `invalid` | indexer が処理したブロックに入ったが、それ以外の理由で無効 | `null` / その高さ |
| `unknown` | ノードにその Tx が無い（`getrawtransaction` がエラーコード -5 を返した。mempool から消えた、まだ届いていないなど） | `null` / `null` |

- ノードに `getrawtransaction`（verbose）と `getblockheader` を問い合わせる。同期の状態は問わない。ノードに接続できなければ 503。
- DB にスレッドがあれば、ノードには問い合わせない（`created` はすぐ返る）。DB に無かった結果（`pending`・`unknown`・`invalid`・`block_full` と 404）は、同じ txid について **5秒** 覚えて、その間はノードに問い合わせない（最大1,024件、古いものから捨てる）。503 は覚えない。同じ txid の連打への対策で、別々の txid の連打は流量制限で防ぐ（2.7）。
- その Tx がこの掲示板（magic）の THREAD_CREATE でなければ 404。proto_ver が違うもの（この indexer はスレッドにしない）も 404。
- `getrawtransaction` の -5 以外のエラー（ノードの起動直後の -28 など）は、一時的なものとして 503（`unknown` にすると、UI が「消えた」と案内してしまうため）。
- `block_full` は「そのブロックのスレッドが64件ある」ことだけで決める。満杯のブロックでは、無効の理由（投稿者の形式など）を区別しない。サイトで組み立てた Tx なら、ほかの理由で無効になることは実質無い。
- WebUI は、送った THREAD_CREATE を記録しておき、新しいブロックのたびにこれを呼んで、`created` ならスレッドへの案内、`block_full` なら「同じブロックで先に作成されたスレッドが上限（64件）に達したため、無効になりました」を表示する。

### 4.9 `GET /api/v1/pending`

mempool にある、この掲示板の**未承認の** THREAD_CREATE と THREAD_POST を、**確定している情報だけ**で返す。UI はスレッド一覧の上やスレッドの末尾に薄く表示して、「まもなく載る」ことを予告する。予告であって**厳密さは求めない**（ブロックに入っても無効になりうる。下記）。

引数はない。全件を返し、クライアントが使う分を選ぶ（スレッド一覧の画面では `threads`、スレッド閲覧の画面では `thread_id` が一致する `posts`）。

| フィールド | 内容 |
|---|---|
| `available` | ノードの mempool を確かめられたか。`false` なら一覧は空（ノードに接続できない、起動直後でまだ確かめていない、最後の確認から60秒を過ぎた） |
| `rev` | 予告の版（`/info` の `pending_rev` と同じ） |
| `threads` | 未承認の THREAD_CREATE：`txid`、`author`、`title`、`description`、`first_seen` |
| `posts` | 未承認の THREAD_POST：`txid`、`thread_id`、`author`、`body`、`first_seen` |
| `authors` | 2.4 と同じ（確定済みのプロフィールの name と色） |

- **載せるもの**：Tx だけから確定する値（txid・投稿者・本文）。thread_id（スレッド作成）・レス番号・pos・手数料・時刻（ブロック時刻）は、ブロックに入るまで決まらないので載せない。未承認のスレッドは txid で識別する（承認後の行き先は 4.8 で分かる）。
- `first_seen` はノードがその Tx を受け取った時刻（UNIX 秒、`getrawmempool` の `time`）。表示の並べ替え用で、チェーン順（取り込み順）とは限らない。どちらの一覧も `first_seen` の昇順。
- **Tx だけで分かる検査**（mempool を読むとき）：データストリームと magic、proto_ver、message_type（THREAD_CREATE と THREAD_POST だけ）、本文の符号化（`REFERENCE.md` 第3章）、title の長さ、空でない本文、投稿者の形式（第1章）。THREAD_META・THREAD_TIPPING・PROFILE_META は予告しない。
- **DB で分かる検査**（リクエストのとき）：
  - indexer がすでに取り込んだ Tx は除く（mempool の確認は数秒ごとなので、ブロックの直後に重なることがある）。
  - レスは、確定済みのスレッドがあり、その `state`（4.3）が `open` のものだけ（存在しない・`waiting`・`full` のスレッドへのレスは無効になるので出さない）。未承認のスレッドへのレスは、K の条件（`REFERENCE.md` 第6章）により有効にならないので、そもそも存在しない。
- **外れうるもの**（予告なので許す）：1ブロック64件を超えたスレッド作成（4.8 の `block_full`）、1000件目付近の同時書き込み、二重支払いや mempool からの追い出しで取り込まれない Tx。mempool から消えてから indexer がそのブロックを処理するまでの数秒は、予告にも確定データにも出ないことがある。
- 件数は `threads`・`posts` それぞれ最大100件（新しいものを残す）。
- **仕組み**：裏のスレッド（`PendingStatus`）が**5秒**ごとに `getrawmempool`（verbose）を1回呼び、初めて見た Tx だけ `getrawtransaction` で調べる（掲示板の Tx なら、投稿者を知るために前Tx も引く。ノードは `txindex=1`）。調べた結果は、その Tx が mempool にある間は覚えておく。1回に調べる新しい Tx は100件まで（mempool が溢れていても RPC を打ちすぎない。残りは次の確認で）。リクエストは最後の結果を読み、DB で上の検査をするだけで RPC を待たない。
- 起動時は最初の確認を待たない（ノードの状態の確認を待つ間に済むことが多い。済むまでは `available: false`）。

### 4.10 `GET /api/v1/feerates`

手数料率の調整（`REFERENCE.md` 1.1）の、直近のエポックの決定を新しい順に返す。いまの値と次の値だけなら `/info` の `fee`（4.1）で足りる。推移の表示や確認に使う。

| 引数 | 既定値 | 説明 |
|---|---|---|
| `before_height` | なし（最新から） | この高さより前の決定ブロックを返す（前のページは、受け取った最後の `height` を渡す） |
| `limit` | 30（約1か月） | 1〜100 |

| フィールド | 内容 |
|---|---|
| `epochs` | エポックの一覧（`height` の降順） |

各エポック：

| フィールド | 内容 |
|---|---|
| `height` | 決定ブロック S の高さ（960 の倍数）。窓は S − 959 から S まで |
| `fixed` | `true`：決定済み。`false`：窓の途中で、`used_vsize` は途中の値、`fee_by_kb` はいまの使用量のまま決まった場合の予想（`/info` の `next_fee_fixed` が `false` のときの `next_fee_by_kb` と同じ） |
| `used_vsize` | 窓で有効になった掲示板 Tx の vsize の合計 |
| `prev_fee_by_kb` | ひとつ前の決定値 R(S − N)。上げ・据え置き・下げの判断に使う |
| `fee_by_kb` | 決定値 R(S)（wat/kB） |
| `effective_from` / `effective_to` | `fee_by_kb` が適用される最初と最後の高さ（S ＋ 50、S ＋ 1009）。`effective_from` が `/info` の `height` ＋ 1 より大きければ適用待ち |

- `before_height` を指定しないとき、先頭は窓の途中の予想（`fixed: false`、`height` は次の決定ブロック）。`limit` にはこの1件も含む。
- 返すのは indexer が読み始めた後の決定だけ（`fee_epoch` テーブル）。それより前の決定はすべて下限（`REFERENCE.md` 1.1 起点について）なので、最古の決定の `prev_fee_by_kb` は下限とする。
- indexer がまだ1ブロックも処理していなければ `epochs` は空（503 にしない）。

---

## 5. TX組み立てAPI（`/tx/build/*`）

### 5.1 共通

- **状態を持たない。** 同じリクエストには、そのときの DB とチェーンの状態に応じた未署名TXを返す。
- **同期していなければ 503。** リクエストの中身を見る前に 4.1 の `sync` を判定し、`synced` 以外なら 503（`detail` に理由：ノードに接続できない／ノードが同期中／indexer が同期中（あと N ブロック）／reorg を処理中）。indexer が遅れていると、1000件に達したスレッドへの書き込みや消えたレスへの投げ銭が通ってしまい、手数料が無駄になるため。
- `address`：投稿者。お釣りの送り先も同じ。**P2PKH のみ**（`build_unsigned_tx` はレガシー入力だけを扱い、仮の scriptSig に送信元の scriptPubKey を使うため）。ネットワークが一致しなければ 422。
- `utxos`：使ってよい UTXO の**候補**（1〜50件）。すべて `address` のものとする。実際に使う UTXO はサーバーが選ぶ。
- 手数料率は、次のブロックで要求される `fee.fee_by_kb`（4.1）。決定済みで適用待ちの値（`next_fee_fixed` が true）の方が高ければ、そちらを使う（組み立ててから取り込まれるまでの間に要求値が上がり、indexer に無効とされるのを防ぐ）。外部から指定はできない。使った値は返り値の `fee_by_kb`。
- データ長（Header 込み）はプロトコルの上限 **368 バイト以下**。THREAD_POST の本文はさらに UI の制限で **340 バイト以下**（`REFERENCE.md` 11章）。
- リクエストに未定義のフィールド（投げ銭の `comment` など）があれば 422。同じ UTXO の重複も 422。16進（txid・stxid）は大文字も受け付けて小文字にそろえる。
- UTXO は金額の大きい順に、足りるまで1つずつ増やして使う。お釣りが dust（78,000 wat）以上になる組み合わせが無ければ、**お釣りの出力を作らず端数を手数料にする**組み合わせを同じ順で探す（入力を1つ足せばお釣りを作れるなら、そちらを優先する）。それでも手数料に届かなければ 400（残高不足）。端数の上乗せは最大でも dust ＋ お釣りの出力1つ分（34バイト）の手数料。手数料率が MIN なら約 0.0011 MONA（112,000 wat）、MAX なら約 0.035 MONA（3,478,000 wat）（`REFERENCE.md` 1.1）。お釣りが無いと、出力がデータ出力（と投げ銭先）だけの Tx になる。
- **使う UTXO はノードで確かめる。** 組み立てに使う入力だけ `gettxout`（mempool を含む）で照会し、金額と scriptPubKey（＝ `address`）がクライアントの申告と一致することを確かめる。
  - 理由：レガシーの P2PKH の署名は入力の金額を含まないので、申告が実際より小さいと、差額がすべて手数料になっても署名もノードも気づかない（WebUI の単位換算や Mpurse の応答の扱いに誤りがあれば起きる）。
  - 一致しなければ 409（「金額がノードと一致しません」「〜のものではありません」）。使用済み・ノードに無ければ 409（「使用済みか、ノードにありません」。送信の前に分かる）。ノードに接続できない・応答の形が違えば 503。
- 返り値には、確認画面に表示する費用の内訳を含める（`fee`、`dust_total`、`tip_amount`、`total_cost`）と、お釣りの額（`change`。0 ならお釣りの出力が無い）、組み立てに使った手数料率（`fee_by_kb`）。`dust_total` はデータ出力（マルチシグ）に載せる額で、実質的に使えなくなる。

### 5.2 種別ごとの検査

API はこのサイトの UI のバックエンドなので、**プロトコル上の有効条件と UI の制限を両方**検査する。

| 種別 | 検査 |
|---|---|
| `thread_create` | title は 1〜30文字かつ 96バイト以下で、改行を含まない。description は空文字でもよい。制御文字（改行以外）を含まない |
| `thread_meta` | スレッドが存在する（404）。投稿者がスレッドの作成者（409）。key がホワイトリスト内で、1件以上 |
| `thread_post` | スレッドが存在する（404）。`state` が `open`（`waiting` / `full` は 409）。本文が 1〜340バイトで、制御文字（改行以外）を含まない |
| `thread_tipping` | スレッドが存在する（404）。`target_txid` の先頭8桁が `target_stxid` と一致する（422）。stxid に一致するポストが存在する（404）。stxid に一致する最古のポストが `target_txid` のポストである（409。下記）。対象ポストの投稿者 ≠ 送信者（400）。金額 ≥ dust（400）。comment は受け付けない |
| `profile_meta` | key がホワイトリスト内で、1件以上 |

- `thread_tipping` の投げ銭先は、対象ポスト（stxid に一致する最古のポスト）の投稿者の scriptPubKey。データ出力の直後に置く。
- **同じ stxid のポストが複数あるとき**：プロトコルの投げ銭の対象は最古のポスト（`REFERENCE.md` 第7章）なので、利用者が選んだポスト（`target_txid`）が最古でなければ 409 で拒否する。
  - 最古のポストの投稿者が別なら「同じ stxid の別の投稿者のレスが先にあるため、このレスには投げ銭できません」（別人に送金されるため）。
  - 同じ投稿者なら「同じ stxid のレスが先にあるため、このレスには投げ銭できません」（送金先は正しいが、累計が別のレスに付いて紛らわしいため）。
  - 偶然の衝突は稀（1000件のスレッドで約1万分の1）。未承認の間に、衝突する txid を先回りで作られる攻撃もありうる（FABLE_REPORT A-1）。WebUI は、同じ stxid の2件目以降のレスの投げ銭ボタンを無効にする。
- 1000件目付近の同時書き込みによる取りこぼしは防げない（UI で警告する、8章）。

### 5.3 key のホワイトリストと値の検査

下表の key だけを受け付ける（下表に無い key は value が空文字でも 400）。value が空文字（削除）なら、個別の検査を省いて受け付ける。

**スレッドの meta**

| key | 検査 |
|---|---|
| `description` | 制御文字（改行以外）を含まない |
| `tags` | カンマ区切り。改行は不可。各タグの前後の空白を除き、空のタグと重複したタグは不可。**5個まで**。長さはプロトコルの上限まで。前後の空白を除いてカンマで連結し直した値を書き込む |

**プロフィール**

| key | 検査 |
|---|---|
| `name` | 15文字以下かつ 48バイト以下。改行を含まない |
| `bio` | 制御文字（改行以外）を含まない。長さの上限は未決（11章） |
| `icon` | **絵文字1個**（UTS #51 の絵文字シーケンス1つ。国旗・キーキャップ・地域の旗・肌の色・ZWJ でつないだものを含む）で、**UTF-8 で64バイト以下**。`emoji_checker.is_single_emoji()` で検査する（標準ライブラリのみ）。絵文字本体は `Extended_Pictographic` の近似（範囲表）で判定するので、UI の判定とまれにずれることがあり、最終判断はサーバー。判定の例は `testdata/emoji_cases.json`（UI のテストと共有） |
| `url1` / `url2` | **URL 形式のみ**。`http://` または `https://` で始まり、ホスト部があり、ユーザー情報（`https://good@evil` の形）を含まず、空白・制御文字と記号 `"` `<` `>` `'` `\` およびバッククォートを含まない。UI でも同じ検査をする |

---

## 6. broadcast（`POST /api/v1/tx/broadcast`）

送信の前に、次の4段階を検査する。目的は、汎用の送信中継として使われるのを防ぐことと、分かりやすいエラーを返すこと。TX としての正しさはノードが、プロトコル上の有効性は indexer が判定する。

| 段階 | 内容 | 失敗時 |
|---|---|---|
| 1 | hex としてデコードでき、サイズが上限以内（10KB） | 422 / 400 |
| 2 | `decode_binary_tx` で構造を解析できる | 400 |
| 3 | すべての入力の scriptSig が P2PKH の署名済みの形（`ScriptSig.kind == "p2pkh"`）で、公開鍵が圧縮鍵（33バイト） | 400「署名されていません」／「非圧縮の公開鍵で署名された入力があります」 |
| 4 | `protocol.read_data_stream` で、vout0 からのデータストリーム・magic・body_size が有効で、余り（Header＋body_size の後ろのデータ）が無いこと。proto_ver と message_type も定義済みのもの | 400 |
| 5 | 手数料率が、indexer の末尾の次のブロックで要求される値（`fee.fee_by_kb`）以上。入力の金額は `gettxout`（mempool を含む）で引く。1つでも引けなければ（使用済み・未知の入力、承認済みの同じ Tx の再送など）この検査は省き、ノードの判定に任せる | 400「手数料率が足りません（この Tx は X wat/kB、必要なのは Y wat/kB）。組み立て直してください」 |

- 非圧縮の公開鍵（65バイト）を拒否する理由：TX組み立ての手数料の見積もりは、署名後の scriptSig を最大108バイト（圧縮鍵）として計算する。非圧縮鍵（最大140バイト）では見積もりが実際のサイズより小さくなり、手数料率が要求値（`REFERENCE.md` 第1章）を下回って、indexer に無効とされることがある。
- 段階5の理由：署名に時間がかかる間に要求値が上がった（決定値の適用をまたいだ）Tx は、indexer に無効とされる。手数料と dust が無駄になるので送らない。indexer が遅れていると古い要求値で判定する（同期の状態は問わないため）。送ると手数料と dust が無駄になるので、送る前に弾く。
- 検査を通ったら `sendrawtransaction` で送信し、txid を返す。拒否された場合はノードの理由を `detail` に入れて 400。ノードに接続できなければ 503。
- **拒否されても、同じ Tx がすでにノードにあれば成功（200、同じ txid）を返す。** 拒否されたときは、その Tx の txid を `getrawtransaction`（ノードは `txindex=1`）で照会し、mempool かチェーンにあれば成功とする。照会に失敗したら元の拒否（400）を返す。
  - 理由：承認済みの Tx の出力がすべて使われていると、ノードは「送信済み」（`Transaction already in block chain`）ではなく入力の不足（`bad-txns-inputs-missingorspent`）と答える。データが 80 バイト以下（OP_RETURN だけ）の Tx で、お釣りが次の書き込みに使われた後に同じ Tx を送り直すと起きる（応答が届かずクライアントが再試行したときなど）。クライアントはこれを「入力を別の Tx に使われた」と区別できず、組み直して再署名し、同じ書き込みが二重になる（層D の D3 r4）。
  - txid で照会するので、メッセージの種別によらず効く。同じ利用者の連続した書き込み（別の Tx）は妨げない。
  - 別の入力で組み直した別の Tx（同じ内容でも txid が違う）は防げない。クライアントは、拒否が `stale_inputs` のときだけ組み直す（その場合、元の Tx はノードに無い）。
- 同期の状態は問わない（署名済みの Tx は、indexer が遅れていても送ってよい）。
- メッセージ本文の有効性（`process_tx` 相当）と、build で返した TX との一致は検査しない。

---

## 7. モデル定義（Pydantic）

実装（`webapi_core.py`、パスの引数は `webapi.py`）が正。厳密なスキーマは、起動した API の `/docs`（OpenAPI）で確かめる。以下は形の概要（説明文は省略）。

- 入力の16進（txid・stxid）は大文字も受け付けて小文字にそろえる（`Hex32In`・`StxidIn`）。出力は小文字だけ（`Hex32`・`Stxid`）。
- パスの引数：`thread_id` は 0〜2^32−1、`stxid` は16進8桁、`txid` は16進64桁（どれも大文字も可）。

```python
from typing import Annotated, Literal, Optional
from pydantic import AfterValidator, BaseModel, Field

Wat = Annotated[int, Field(ge=0)]
Pos = Annotated[int, Field(ge=0)]
WatIn = Annotated[int, Field(ge=0, le=10_512_000_000_000_000)]   # 入力の金額（発行上限まで）
PosIn = Annotated[int, Field(ge=0, le=2**63 - 1)]                # 入力の pos（クエリ引数）
ThreadId = Annotated[int, Field(ge=0, le=0xFFFFFFFF)]          # 入力の thread_id
Hex32 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]   # txid, blockhash（出力）
Stxid = Annotated[str, Field(pattern=r"^[0-9a-f]{8}$")]    # 出力
Hex32In = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$"), AfterValidator(str.lower)]   # 入力
StxidIn = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{8}$"), AfterValidator(str.lower)]    # 入力
P2pkhAddressIn = Annotated[str, AfterValidator(validate_p2pkh_address)]   # 入力。P2PKH だけ


class AuthorInfo(BaseModel):
    name: Optional[str]     # 未設定なら None
    color: str              # "#rrggbb"

AuthorMap = dict[str, AuthorInfo]  # key: address


# ---- GET /info ----
class NodeInfo(BaseModel):
    height: int
    blockhash: Hex32
    initial_block_download: bool

class InfoResponse(BaseModel):
    network: Literal["main", "test"]
    magic: str              # "dede" / "de01"
    height: Optional[int]   # indexer の末尾。DB が空なら None
    blockhash: Optional[Hex32]
    node: Optional[NodeInfo]                # ノードに接続できなければ None
    behind: Optional[int]                   # max(0, node.height - confirmations - height)
    sync: Literal["synced", "syncing", "node_syncing", "unknown"]
    pending_rev: int        # 未承認の予告（/pending）の版
    k: int                  # 6
    max_posts: int          # 1000
    dust: Wat               # 78_000
    min_fee_by_kb: Wat      # 手数料率の下限
    fee: Optional[FeeInfo]  # indexer がまだ1ブロックも処理していなければ None

class FeeInfo(BaseModel):   # 手数料率の調整（REFERENCE.md 1.1）
    fee_by_kb: Wat          # 次のブロック（height + 1）で要求される値
    next_fee_by_kb: Wat     # 次に適用される値（next_fee_fixed が false なら予想）
    next_fee_fixed: bool
    next_fee_from: int      # next_fee_by_kb が適用される最初の高さ
    next_fee_in: int        # next_fee_from - (height + 1)
    epoch_end: int          # 次の決定ブロック
    epoch_used_vsize: int   # 現在の窓の使用量
    up_vbytes: int          # 200_000
    down_vbytes: int        # 100_000
    max_fee_by_kb: Wat      # 100_000_000


# ---- GET /feerates ----
class FeeEpoch(BaseModel):
    height: int             # 決定ブロック S
    fixed: bool             # False なら窓の途中の予想
    used_vsize: int
    prev_fee_by_kb: Wat     # R(S - N)
    fee_by_kb: Wat          # R(S)
    effective_from: int     # S + L
    effective_to: int       # S + N + L - 1

class FeeRatesResponse(BaseModel):
    epochs: list[FeeEpoch]                # height 降順


# ---- GET /threads ----
class ThreadSummary(BaseModel):
    thread_id: int
    title: str
    description: str        # 必須key。空文字もあり得る
    created_at: int
    last_pos: Pos
    post_count: int
    tip_total: Wat
    fee_total: Wat          # post.fee + tip.fee

class ThreadsResponse(BaseModel):
    threads: list[ThreadSummary]          # last_pos 降順


# ---- GET /thread/{thread_id} ----
class ThreadDetail(ThreadSummary):
    txid: Hex32
    author: str
    meta: dict[str, str]                  # description 以外。空文字は除外
    state: Literal["waiting", "open", "full"]
    postable_height: int                  # (thread_id >> 6) + K
    authors: AuthorMap


# ---- GET /thread/{thread_id}/posts, /post/{stxid} ----
class Post(BaseModel):
    no: int
    pos: Pos
    txid: Hex32
    stxid: Stxid
    author: str
    body: str
    fee: Wat
    tip_total: Wat
    timestamp: int

class PostsResponse(BaseModel):
    posts: list[Post]                     # 常に昇順
    authors: AuthorMap

class PostResponse(BaseModel):
    post: Post
    authors: AuthorMap


# ---- GET /user/{address}, /user/{address}/tips ----
class UserResponse(BaseModel):
    address: str
    color: str
    profile: dict[str, str]               # 空文字は除外
    tip_sent_total: Wat
    tip_received_total: Wat

class TipHistoryItem(BaseModel):
    pos: Pos
    txid: Hex32
    direction: Literal["sent", "received"]
    counterparty: str
    amount: Wat
    thread_id: int
    thread_title: str
    target_stxid: Stxid
    comment: str            # UIでは非表示。DB の body
    timestamp: int

class TipsResponse(BaseModel):
    tips: list[TipHistoryItem]            # pos 降順
    authors: AuthorMap


# ---- POST /tx/build/* ----
# 入力のモデルは、未定義のフィールドを 422 にする（model_config = ConfigDict(extra="forbid")）
class Utxo(BaseModel):
    txid: Hex32In
    vout: int = Field(ge=0, le=0xFFFFFFFF)
    value: WatIn            # 申告。使うものは gettxout で確かめる（5.1）

class BuildRequest(BaseModel):
    address: P2pkhAddressIn # 投稿者＝お釣り先。P2PKH のみ（それ以外とネットワーク違いは 422）
    utxos: list[Utxo] = Field(min_length=1, max_length=50)  # 候補。選択はサーバー。同じ UTXO の重複は 422

class ThreadCreateRequest(BuildRequest):
    title: str
    description: str

class ThreadMetaRequest(BuildRequest):
    thread_id: ThreadId
    meta: dict[str, str] = Field(min_length=1)       # 空文字は削除

class ThreadPostRequest(BuildRequest):
    thread_id: ThreadId
    body: str

class ThreadTippingRequest(BuildRequest):
    thread_id: ThreadId
    target_stxid: StxidIn
    target_txid: Hex32In     # 利用者が選んだレスの txid（同じ stxid の別のレスと取り違えないため）
    amount: WatIn           # dust 以上

class ProfileMetaRequest(BuildRequest):
    profile: dict[str, str] = Field(min_length=1)    # 空文字は削除

class BuildResponse(BaseModel):
    unsigned_tx: str        # hex。そのまま Mpurse に渡す
    data_size: int
    fee: Wat
    dust_total: Wat         # データ出力に載せる額（実質の消費）
    tip_amount: Wat         # 投げ銭以外は 0
    total_cost: Wat         # fee + dust_total + tip_amount
    change: Wat             # お釣り。0 ならお釣りの出力が無い（端数は fee に含まれる）
    inputs_used: int
    fee_by_kb: Wat          # 組み立てに使った手数料率


# ---- POST /tx/broadcast ----
class BroadcastRequest(BaseModel):
    signed_tx: str = Field(pattern=r"^(?:[0-9a-fA-F]{2})+$", max_length=20_000)   # 10,000 バイトまで

class BroadcastResponse(BaseModel):
    txid: Hex32


# ---- GET /tx/{txid}/thread ----
class ThreadCreateStatus(BaseModel):
    txid: Hex32
    status: Literal["created", "pending", "block_full", "invalid", "unknown"]
    thread_id: Optional[int]              # created のときだけ
    height: Optional[int]                 # 取り込まれたブロック。未承認・不明なら None


# ---- GET /pending ----
class PendingThread(BaseModel):
    txid: Hex32
    author: str
    title: str
    description: str
    first_seen: int         # ノードが受け取った時刻（UNIX 秒）

class PendingPost(BaseModel):
    txid: Hex32
    thread_id: int
    author: str
    body: str
    first_seen: int

class PendingResponse(BaseModel):
    available: bool         # false：mempool を確かめられていない（一覧は空）
    rev: int                # /info の pending_rev と同じ
    threads: list[PendingThread]          # first_seen 昇順
    posts: list[PendingPost]              # first_seen 昇順
    authors: AuthorMap
```

---

## 8. クライアントとの取り決め

- **署名の流れ**（Mpurse は画面を開いて約30秒で接続が切れるため）：
  1. 入力画面でパラメータを sessionStorage に入れ、署名画面へ遷移する
  2. 署名画面を開いた時点で `/tx/build/*` を呼び、すぐに Mpurse で署名する
  3. `/tx/broadcast` で送信する
- **投げ銭のプリセット額**（ボタン4つ）は localStorage に保存する。
- **取り込みの確認**：`/info` を定期的にポーリングし、自分の投稿は `after_pos` で取り込まれたかを確認する。それまでは発行した本人の画面にだけ表示しておく。自分のスレッド作成は 4.8 で結果を確かめる。
- **投げ銭の対象**：`target_txid` に、利用者が選んだレスの `txid` を入れる。同じ stxid のレスが複数あれば、2件目以降の投げ銭ボタンは無効にする（5.2）。
- **同期の状態**：`/info` の `sync` が `synced` 以外なら、ヘッダーに状態（「同期中（あと N ブロック）」「ノードに接続できません」など）を出し、書き込みのボタンを無効にする。`/tx/build/*` の 503 も同じ文言で表示する。
- **並列取得**：独立したリクエストは並列に投げる（スレッド閲覧なら `/thread/{id}` と `/thread/{id}/posts` と `/pending`、スレッド一覧なら `/threads` と `/pending`、プロフィールなら `/user/{address}` と `/user/{address}/tips`）。
- **未承認の予告**（4.9）：
  - スレッド一覧では `threads` を、スレッド閲覧では `thread_id` が一致する `posts` を、確定データと区別して**薄く表示**する（「未承認」の表示。レス番号は付けない）。
  - 確定データと予告は別のリクエストなので、ブロックをまたぐと同じ Tx が両方に出ることがある。レスは**確定データにある txid を予告から除いて**表示する。スレッド一覧の項目には txid が無いので、スレッドの予告は除けない（`/pending` 自体が取り込み済みの Tx を除くので、重なるのは次の読み直しまでの短い間だけ）。
  - `/info` のポーリングで `pending_rev` か `blockhash` が変わったときだけ `/pending` を読み直す。WebUI は `/info` を20秒ごとに読む（予告を早めに出すため。ブロック間隔より短い）。
  - 自分の投稿の「取り込みの確認」（上記）は従来どおり確定データで行う。予告に出たことは、ノードが受け付けた目安にとどまる。
- **1000件付近**：995件目以降は「新しいスレを建ててください」と「書き込みが重複する可能性がある」ことを表示する。1000件に達したら書き込み欄を無効にする。
- **表示**：
  - name が `null` なら「しがないモナコイナー」と表示し、名前の後に `color` の ● を付ける。bio が無ければ何も表示しない。
  - `url1` / `url2` は表示前にも 5.3 と同じ検査をし、リンクには `rel="nofollow noopener ugc"` を付ける（チェーンにはこのサイトを通さないデータも書けるため）。
  - `tags` はカンマで分割して表示する。
  - 投げ銭履歴は1つの時系列で表示し、`direction` で矢印や色を変える。
- 1000件の一括表示は残す。被引用表示は必要になったら実装する（読み込み済みの範囲ならクライアントだけで実装できる）。

---

## 9. 既存コードの変更

### 9.1 `database.py`

| # | 対象 | 内容 |
|---|---|---|
| D1 | `get_newest_threads` | `before_pos: Optional[int]` の排他条件（`<`）にする。`post_count`、`tip_total`、`fee_total`（post.fee＋tip.fee）を追加する |
| D2 | `get_thread` | D1 と同じ列（description と集計カラム）を共通の SQL で返す。description は indexer の検証テスト（層C1・C2）も使うので残した |
| D3 | `get_posts` | `before_pos` / `after_pos`（排他）、どちらも未指定なら最新を取得。`no`（ROW_NUMBER）、`pos`、`stxid_hex`、ポストごとの `tip_total` を追加する |
| D4 | 新規 `get_post_view` | stxid に一致する最古のレスを、D3 と同じ列で返す（引用先の表示用）。`get_post_by_stxid` は indexer の投げ銭検証で毎回呼ぶので、軽いまま残した |
| D5 | 新規 `get_profile_values(authors, keys)` | `{author_bytes: {k: v}}` を返す。空文字もそのまま返す（除外は API 層） |
| D6 | `get_tip_history` | `before_pos` で `(height, txindex)` のカーソルにする。author 側と target 側をそれぞれ `LIMIT` して `UNION ALL` する。スレッドの title を JOIN する |
| D7 | 新規 `get_tip_totals(addr)` | 送った合計と受け取った合計（frozen dataclass `TipTotals(sent, received)`） |
| D8 | `get_tips` | 削除した（テストは SQL で直接引く） |
| D9 | `Database.__init__` | `check_same_thread` 引数を追加（WebAPI の読み取り専用接続用） |

- アドレスへの変換と色の計算は API 層で行う（DB 層をネットワーク設定に依存させない）。
- 相手側の name は SQL に入れず、アドレスを集めて D5 でまとめて引く。

### 9.2 `transaction.py`

- `build_unsigned_tx` の戻り値を次の形にする。

  ```python
  @dataclass(frozen=True)
  class TxBuildRes:
      binary: bytes
      fee: int
      size: int
      dust_total: int
  ```

  NamedTuple ではなく frozen dataclass にするのは、同じ `int` 型のフィールドを位置で取り違える事故を防ぐため（アンパックも添字アクセスもできない）。`protocol.py` の `Header` とも書き方が揃う。
- `build_unsigned_tx` と `decode_binary_tx` が投げる素の `Exception` を `ValueError` に統一する（API で 400 に変換しやすくするため）。
- お釣り不足は `InsufficientFundsError`（`ValueError` のサブクラス）にした。UTXO を1つずつ増やして組み直す判定に使う。
- `decode_binary_tx` は locktime の後ろの余りも `ValueError` にした（broadcast の検査のため）。
- `build_unsigned_tx` の `inputs` / `outputs` は `Sequence` で受ける（型チェッカーで、Address を出力に渡したときなどに警告が出ないようにするため）。

### 9.3 新規ファイル

- `emoji_checker.py`：`is_single_emoji(s)`。標準ライブラリのみで、絵文字1個（ZWJ・国旗・キーキャップ・肌の色の組み合わせを含む）を判定する。
- `webapi_core.py`：モデル・読み取り・TX組み立て・broadcast の中身。FastAPI に依存しないので、FastAPI なしでテストできる。
- `webapi.py`：FastAPI のルーティングだけ（`create_app()` と、環境変数から作る `app`）。

### 9.4 同期の状態（2026-11-08 追加）

- `/info` に `node`・`behind`・`sync` を追加し、`height`・`blockhash` を null 可にした（DB が空でも 200）。
- `webapi_core.py`：`NodeStatus`（ノードの末尾を5秒キャッシュ）、`sync_status()`（4.1 の判定）、`require_synced()`（5.1 の 503）。`ApiConfig` に `confirmations` を追加。`RpcFunc` の引数を `list[object]` にした（`getblockhash` に整数を渡すため）。
- `webapi.py`：`BBS_CONFIRMATIONS` を読む。`/tx/build/*` に同期の確認を依存（`dependencies`）として付けた。

### 9.5 ノードの状態の監視・スナップショット・broadcast の再送（2026-11-09 追加）

- `webapi_core.py`：`NodeStatus` を、裏のスレッドで定期的に確かめてスナップショット（`NodeSnapshot`）を持つ形にした（4.1）。`sync_status()` は1つのスナップショットから末尾とハッシュを取る。broadcast は拒否されたときに txid を照会する（6章、`txid_of_raw()`）。
- `webapi.py`：lifespan で `NodeStatus.start()` / `stop()`。`get_db` で `begin_read()`（1章）。テストの `TestClient` は `with` で使う（lifespan を動かすため）。
- `database.py`：`begin_read()` / `end_read()` を追加した。

### 9.6 CORS（2026-11-10 追加）

- 公開 API として、`BBS_CORS_ORIGINS=*` でどのオリジンからも使えるようにした（2.7）。未設定なら従来どおり CORS のヘッダーを出さない。
- `webapi.py`：`parse_cors_origins()` / `normalize_cors_origin()`（値の検査と正規化）、`cors_from_env()`（誤りは `EnvironmentError` で起動しない）。CORS ミドルウェアに `max_age=86400` と `allow_credentials=False` を明示した。`create_app()` の `cors_origins` は文字列の列（`Sequence[str]`）で受け、`create_app()` の中でも検査する。
- WebUI：API の基点をビルド時の環境変数 `VITE_API_BASE` で指定できるようにした（未設定なら同じオリジンの `/api/v1`）。

### 9.7 FABLE_REPORT への対処（2026-11-10 追加）

- 仕様 v0.53：thread_id ＝ height << 6 ｜ ブロック内の THREAD_CREATE の通番（1ブロック64件まで）。`waiting`・`postable_height` は (thread_id >> 6) ＋ K で計算する（4.3）。
- `database.py`：スキーマ v2（`thread` に `height` 列。位置・巻き戻しは height で決める）。`count_threads_between()`・`get_thread_by_txid()`・`get_post_by_txid()` を追加した。
- `webapi_core.py`：
  - A-1：投げ銭の組み立てに `target_txid`（必須）を追加し、同じ stxid の別のレスが先にあれば 409（5.2）。
  - A-3：組み立てに使う UTXO を `gettxout` で確かめる（5.1）。`build_*` は `rpc` を受け取る。
  - B-2：入力の金額と pos に上限を付けた（2.1）。
  - B-6：indexer がノードの監視結果より先に進んでいる数秒間を、誤って `syncing` にしない（4.1）。
  - B-9：お釣りが dust 未満なら、お釣りの出力を作らず端数を手数料にする（5.1）。`BuildResponse.change` を追加した。
  - A-4：`GET /tx/{txid}/thread`（4.8）を追加した。
- `jsonrpc.py`（B-5）：金額を Decimal で受け取る。応答の形を確かめる（`RPC_USER`・`RPC_PASSWORD` は従来どおり任意。RPC の認証を使わない構成が普通のため）。
- 5.3：空の value でも、受け付けるのは表の key だけであることを明記した（B-7。実装は変えていない）。

### 9.8 未承認の予告（2026-11-11 追加）

- `GET /pending`（4.9）を追加し、`/info` に `pending_rev` を追加した。確定データの読み取りAPI（4.1〜4.7）は変えていない（予告は別のエンドポイントにし、クライアントが並列に取得する）。
- `webapi_core.py`：`PendingStatus`（裏のスレッドで mempool を読む）、`pending_response()`（DB での検査と応答の組み立て）。裏のスレッドの仕組みを `NodeStatus` と共通にした（`_Poller`）。
- `webapi.py`：lifespan で `PendingStatus` も start / stop する。`create_app()` に `pending` 引数を追加した（テストで差し替える）。

### 9.9 手数料率の調整（2026-11-26 追加、仕様 v1.2）

- `/info` に `fee`（4.1）を追加した。`min_fee_by_kb` は残し、意味を「下限」にした。
- TX組み立ては、固定の `MINIMUM_FEE_BY_KB` ではなく、次のブロックの要求値（と適用待ちの値の大きい方）を使う。`BuildResponse` に `fee_by_kb` を追加した。
- broadcast に段階5（手数料率の検査）を追加した。
- `database.py`：`block` に `vsize` 列、`fee_epoch` テーブルを追加した（スキーマ v3。DB は作り直す）。
- `webapi_core.py`：`FeeInfo`、`fee_info()`、`build_fee_by_kb()`、`check_fee_rate()`。`build_thread_create()`・`build_profile_meta()`・`broadcast()` は DB を受け取る。

### 9.10 手数料率の階段（2026-11-27 追加、仕様 v1.2）

- 手数料率の上げ下げを、一律の ±10% から、使用量に応じた階段にした（REFERENCE.md 1.1）。X ＝ 200,000、Y ＝ 100,000（`up_vbytes`・`down_vbytes` の値が変わった）。
- API の形は変えていない。`next_fee_by_kb` と `/feerates` の予想は、階段で求めた値になる（毎エポック 4X を超えると ×4 なので、1日で大きく上がりうる。`next_fee_fixed` が `true` の間に組み立てれば、高い方の値が使われる）。

---

### 9.11 スレッド作成の結果のキャッシュ（2026-12-16 追加）

- `webapi_core.py`：`ThreadCreateStatusCache`（DB に無かった結果を5秒、最大1,024件）。`get_thread_create_status()` は `cache` 引数を受け、ノードへの問い合わせを `_query_thread_create_status()` に分けた。
- `webapi.py`：`create_app()` でキャッシュを1つ作り、`GET /tx/{txid}/thread` に渡す。
- 2.7 の流量制限の対象に `/tx/{txid}/thread` を加えた（FABLE_REPORT_PERI の P-1）。

### 9.12 icon の検査の明文化（2026-12-16 追加）

- 5.3 の `icon` に、1個に含める範囲と64バイトの上限を書いた（実装は変えていない）。
- 判定の例を `testdata/emoji_cases.json` にまとめ、`tests/test_emoji_checker.py` と `webui/tests/validate.test.ts` の両方で読むようにした（FABLE_REPORT_PERI の P-4）。

### 9.13 端数の上乗せの上限（2026-12-16 追加）

- 5.1 の「約 0.0011 MONA」は手数料率が MIN のときの値だったので、MIN と MAX の両方の値を書いた（仕様 v1.2 の手数料率の調整に合わせた。FABLE_REPORT_PERI の P-12）。

### 9.14 スレッド作成の結果の判定（2026-12-16 追加）

- `get_thread_create_status()`：`unknown` は `getrawtransaction` のエラーコードが -5 のときだけにし、ほかの RPC エラーは 503 にした。proto_ver が違うものは 404 にした。`block_full` の判定の範囲を 4.8 に書いた（FABLE_REPORT_PERI の P-5）。

### 9.15 文書の食い違いの修正（2026-12-16 追加）

- 4.1：ノードのハッシュはリクエストのたびに引かず、裏のスレッドが先に引いたものを使う、と直した。
- 第7章：入力の型（`Hex32In`・`StxidIn`・`ThreadId`・`P2pkhAddressIn`）、`signed_tx` の大文字と長さの上限、パスの引数の範囲を実装に合わせ、厳密なスキーマは `/docs`（OpenAPI）で確かめると書いた。
- 第11章：`bio` の上限の目安を、THREAD_POST の 340 バイトから PROFILE_META の 361 バイトに直した（FABLE_REPORT_PERI の P-10）。

---

## 10. 将来の拡張

- **`icon_url`**（プロフィール）：小さな画像の URL。value は `<sha256 hex> <url>` の形で1つにまとめ、URL とハッシュがずれないようにする。ハッシュは登録後の画像の差し替えを防ぐためのもの。画像はチェーンに残らないので、**永続性の対象外**であることを仕様書か UI に明記する。
- **`guest_name`**（スレッドの meta）：プロフィール未設定のユーザーの、そのスレッド内での表示名。
- **被引用表示**。
- **`fee_by_kb` の指定**：スレッド内を FeeByKb の順に表示する案を採用した場合に、任意フィールドとして追加する（後方互換を保てる）。
- **ユーザーごとの投稿一覧**：`post(author, ...)` のインデックスが必要になる。
- **SSE（Server-Sent Events）による更新の通知**：今は HTTP のポーリング（`/info` の `height` と `pending_rev`）で十分なので導入しない。新しいブロックは平均約90秒ごとで、予告も数秒の遅れで困らないため。
  - 未承認の予告の即時性をもっと上げたい、利用者が増えてポーリングのリクエスト数が負担になる、などの必要が出たら、SSE の導入を検討する（例：`GET /api/v1/events` で `block`（height・blockhash）と `pending`（rev）の通知だけを流し、中身は従来の API で取り直す）。
  - WebSocket ではなく SSE を候補にするのは、サーバーからの一方向の通知で足り、ただの HTTP なのでリバースプロキシやブラウザの再接続の仕組みをそのまま使えるため。ただし接続を張り続ける分、同時接続数に応じた資源を使い、同期で書いているエンドポイントとは別に非同期の実装が要る。導入しても、ポーリングだけで動くクライアントは引き続き使えるようにする（SSE は追加の手段）。

---

## 11. 未決事項

- `bio` の長さの上限（例：200文字）。プロトコル上は、PROFILE_META のエントリ全体（key-value blob）で 361 バイト（body_size の上限 362 − compress_ver 1）まで。他の key と同じ Tx で変更すると、その分だけ短くなる。
- `limit` の上限値（threads・tips の 100 は仮）。
- 確定データへの `Cache-Control` / `ETag` の付与（`/pending` を付ける場合は `rev` を使う）。
- `url1` / `url2` の検査の細部（長さの上限など）。
