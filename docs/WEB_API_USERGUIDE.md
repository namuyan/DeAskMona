# WebAPI 利用ガイド（v1 ドラフト）

更新日：2026-11-12

分散型Askmona（DeAskMona） の WebAPI を**使う側**（Web クライアント、ビューア、bot など）のためのガイド。indexer や API サーバーを自分で立てる必要はない。
設計の理由やサーバー側の仕組みは `WEB_API.md`、プロトコルは `REFERENCE.md` を参照する。

---

## 1. はじめに

- ベース URL は `https://<APIサーバー>/api/v1`。以下のパスはこの後ろに続ける。
- 認証は無い。Cookie も API キーも使わない。
- レスポンスは JSON。POST のリクエストも JSON（`Content-Type: application/json`）。
- ブラウザから別オリジンで呼べるかは、API サーバーの設定（CORS）による。
- **API は秘密鍵も UTXO も扱わない。** 書き込むには、UTXO の取得と署名を利用者側（Mpurse など）で行う。
- 書き込みに使えるアドレスは **P2PKH のみ**。

| やりたいこと | 使うもの | 章 |
|---|---|---|
| スレッドやレスを読む | `GET /threads`、`/thread/{id}`、`/thread/{id}/posts` | 3 |
| プロフィールや投げ銭履歴を読む | `GET /user/{address}`、`/user/{address}/tips` | 3 |
| 書き込む・投げ銭する・プロフィールを変える | `POST /tx/build/*` → 署名 → `POST /tx/broadcast` | 4 |
| 反映されたか確かめる | `GET /info`、`/tx/{txid}/thread`、`/pending` | 5 |
| エラーに対処する | | 6 |

---

## 2. 共通ルール

### 2.1 値の表現

| 種類 | 表現 |
|---|---|
| 金額 | **wat の整数**（1 MONA = 100,000,000 wat） |
| pos | チェーン上の位置を表す整数（`height << 20 \| txindex`）。並び順とページングに使う |
| thread_id | 整数 |
| txid / blockhash | hex 64桁（小文字） |
| stxid | txid の先頭 hex 8桁。スレッド内でレスを指すのに使う |
| アドレス | 文字列（Base58 / Bech32） |
| 時刻 | UNIX 秒（ブロック時刻）。タイムゾーンの変換はクライアントで行う |
| 色 | `#rrggbb`。アドレスごとに決まる（名前の後ろの ● の色） |

### 2.2 ページング

- 引数は `before_pos`（これより古いもの）と `after_pos`（これより新しいもの）。どちらも**その pos 自身は含まない**。
- 次のページは、取得した一覧の端の要素の pos を渡す（スレッド一覧では `last_pos`）。
- 同時に指定すると 422。

### 2.3 authors マップ

レス一覧・投げ銭履歴・スレッド情報・未承認の予告には、登場するアドレスの名前と色が `authors` にまとめて入る。

```json
"authors": {
  "MLE2xGTq4qhZfTj1Ao6ma8YSsyyNjuDEPx": { "name": "もなお", "color": "#3fa9c2" },
  "MAbCdEfGhIjKlMnOpQrStUvWxYz1234567": { "name": null, "color": "#c27a3f" }
}
```

`name` が `null` なら名前は未設定。デフォルト名（公式 UI では「しがないモナコイナー」）はクライアントで補う。

### 2.4 key-value（スレッドの meta、プロフィール）

- 値が空文字のもの（削除済み）は、レスポンスに含まれない。key が無ければ未設定として扱う。
- スレッドの `description` だけは常にトップレベルにある（空文字のこともある）。

### 2.5 エラー

エラーは次の形で返る。`detail` は日本語の説明文（入力形式の誤りの 422 では、FastAPI 標準の配列のことがある）。

```json
{ "detail": "スレッドがありません" }
```

| コード | 意味 | 対処 |
|---|---|---|
| 422 | 入力の形式が誤っている（型、桁数、不正なアドレス、未定義のフィールドなど） | リクエストを直す |
| 400 | ルール違反（長すぎる、残高不足、ノードが Tx を拒否したなど） | 内容を直す |
| 404 | スレッド・レスなどが無い | |
| 409 | いまの状態ではできない（まだ書き込めない、満杯、UTXO が使用済みなど） | 6章 |
| 503 | サーバーが応じられない（同期中、ノードに接続できない） | 時間をおいて再試行 |

---

## 3. 読む

ブロックに取り込まれた（確定した）データだけを返す。未承認のものは 5.4。

### 3.1 `GET /threads` スレッド一覧

| 引数 | 既定値 | 説明 |
|---|---|---|
| `before_pos` | なし（最新から） | この `last_pos` より古いもの |
| `limit` | 20 | 1〜100 |

最後にレスか投げ銭があった順（`last_pos` の降順）。

```json
{
  "threads": [
    {
      "thread_id": 265984064,
      "title": "雑談スレ",
      "description": "なんでもどうぞ",
      "created_at": 1794300000,
      "last_pos": 4357918851073,
      "post_count": 42,
      "tip_total": 150000000,
      "fee_total": 12600000
    }
  ]
}
```

- `tip_total`：スレッド内の投げ銭の合計。`fee_total`：レスと投げ銭の手数料の合計（スレッドの「重さ」）。

### 3.2 `GET /thread/{thread_id}` スレッド情報

3.1 の項目に、次を加えたもの。

```json
{
  "thread_id": 265984064,
  "title": "雑談スレ",
  "...": "（3.1 と同じ項目）",
  "txid": "<スレッド作成Tx の txid>",
  "author": "MLE2xGTq4qhZfTj1Ao6ma8YSsyyNjuDEPx",
  "meta": { "tags": "雑談,初心者" },
  "state": "open",
  "postable_height": 4156007,
  "authors": { "...": {} }
}
```

| `state` | 意味 |
|---|---|
| `waiting` | 作成直後で、まだ書き込めない。`postable_height` のブロックから書き込める |
| `open` | 書き込める |
| `full` | 1000件に達した。書き込めない |

### 3.3 `GET /thread/{thread_id}/posts` レス一覧

| 引数 | 既定値 | 説明 |
|---|---|---|
| `before_pos` | なし | この pos より古いもの |
| `after_pos` | なし | この pos より新しいもの |
| `limit` | 50 | 1〜1000 |

- どちらも指定しなければ**最新の `limit` 件**。
- 並びは**常に古い順**（`before_pos` のときも）。

```json
{
  "posts": [
    {
      "no": 41,
      "pos": 4357918851073,
      "txid": "<txid 64桁>",
      "stxid": "3f2a9c01",
      "author": "MLE2xGTq4qhZfTj1Ao6ma8YSsyyNjuDEPx",
      "body": "こんにちは",
      "fee": 300000,
      "tip_total": 50000000,
      "timestamp": 1794312345
    }
  ],
  "authors": { "...": {} }
}
```

- `no`：レス番号（1〜1000）。`tip_total`：そのレスへの投げ銭の合計。

### 3.4 `GET /thread/{thread_id}/post/{stxid}` レス1件

引用先の表示用。`{ "post": {...}, "authors": {...} }` を返す。`post` は 3.3 と同じ形。
同じ stxid のレスが複数あれば、最も古いものを返す。

### 3.5 `GET /user/{address}` プロフィール

```json
{
  "address": "MLE2xGTq4qhZfTj1Ao6ma8YSsyyNjuDEPx",
  "color": "#3fa9c2",
  "profile": { "name": "もなお", "icon": "🐱", "url1": "https://example.com/" },
  "tip_sent_total": 120000000,
  "tip_received_total": 340000000
}
```

- 何も書き込んでいないアドレスでも 200（`profile` は空、合計は 0）。
- 受け付けるアドレスは P2PKH / P2SH / P2WPKH。それ以外やネットワーク違いは 422。
- `profile` の key は `name`、`bio`、`icon`、`url1`、`url2`（4.4）。この API を通さずに書かれた別の key が入ることもある。

### 3.6 `GET /user/{address}/tips` 投げ銭履歴

| 引数 | 既定値 | 説明 |
|---|---|---|
| `before_pos` | なし（最新から） | この pos より古いもの |
| `limit` | 25 | 1〜100 |

送った分と受け取った分を、1つの時系列（新しい順）で返す。

```json
{
  "tips": [
    {
      "pos": 4357918851090,
      "txid": "<txid 64桁>",
      "direction": "received",
      "counterparty": "MAbCdEfGhIjKlMnOpQrStUvWxYz1234567",
      "amount": 50000000,
      "thread_id": 265984064,
      "thread_title": "雑談スレ",
      "target_stxid": "3f2a9c01",
      "comment": "",
      "timestamp": 1794312400
    }
  ],
  "authors": { "...": {} }
}
```

- `direction`：`sent`（送った）／`received`（受け取った）。`counterparty` はその相手。

---

## 4. 書く

### 4.1 流れ

1. **UTXO を用意する。** 投稿者のアドレスの UTXO（txid、vout、金額）を Mpurse などから取得する。
2. **`POST /tx/build/<種別>`** を呼ぶ。未署名の Tx と費用の内訳が返る。
3. **署名する。** `unsigned_tx` を Mpurse などに渡す。
4. **`POST /tx/broadcast`** で送信する。txid が返る。
5. **反映を待つ**（5章）。ブロックに取り込まれるまで、3章の API には出ない。

build はサーバーの状態を変えない（何度呼んでもよい）。効果が出るのは broadcast の後。

> Mpurse は画面を開いてから約30秒で接続が切れる。build は署名の直前に呼ぶとよい。

### 4.2 build の共通部分

リクエスト（全種別に共通のフィールド）：

```json
{
  "address": "MLE2xGTq4qhZfTj1Ao6ma8YSsyyNjuDEPx",
  "utxos": [
    { "txid": "<txid 64桁>", "vout": 1, "value": 250000000 }
  ]
}
```

- `address`：投稿者。お釣りもここに戻る。P2PKH のみ。
- `utxos`：使ってよい UTXO の**候補**（1〜50件、すべて `address` のもの）。実際にどれを使うかはサーバーが選ぶ。`value` は wat。
- 手数料率は指定できない。サーバーが、次のブロックで要求される値（`/info` の `fee.fee_by_kb`。掲示板の混み具合で1日ごとに上下する）で組み立てる。上がることが決まっていれば、上がった後の値で組み立てる。
- 定義されていないフィールドを含めると 422。

レスポンス：

```json
{
  "unsigned_tx": "0100000001...",
  "data_size": 27,
  "fee": 300000,
  "dust_total": 0,
  "tip_amount": 0,
  "total_cost": 300000,
  "change": 249700000,
  "inputs_used": 1,
  "fee_by_kb": 1000000
}
```

| フィールド | 内容 |
|---|---|
| `unsigned_tx` | 未署名 Tx の hex。そのまま署名に渡す |
| `fee` | 手数料 |
| `dust_total` | データを載せる出力に置く額。戻ってこない |
| `tip_amount` | 投げ銭の額（投げ銭以外は 0） |
| `total_cost` | 利用者の負担の合計（`fee + dust_total + tip_amount`）。確認画面に出す |
| `change` | お釣り。0 ならお釣りは無い（端数は `fee` に含まれる） |
| `fee_by_kb` | 組み立てに使った手数料率（wat/kB） |

### 4.3 種別ごとのフィールドと制限

| パス | 追加のフィールド | 制限 |
|---|---|---|
| `/tx/build/thread_create` | `title`、`description` | title は 1〜30文字かつ 96バイト以下、改行不可。description は空でもよい |
| `/tx/build/thread_post` | `thread_id`、`body` | body は 1〜340バイト。スレッドの `state` が `open` であること |
| `/tx/build/thread_tipping` | `thread_id`、`target_stxid`、`target_txid`、`amount` | amount は dust（78,000 wat）以上。自分のレスには送れない |
| `/tx/build/thread_meta` | `thread_id`、`meta`（key-value） | スレッドの作成者だけ。key は 4.4 |
| `/tx/build/profile_meta` | `profile`（key-value） | key は 4.4 |

- 文字列はどれも、改行以外の制御文字を含められない。
- データ全体（ヘッダー込み）は 368バイトまで。key-value をまとめて変えるときはこの範囲に収める。
- **投げ銭**は、対象のレスの `stxid` と `txid` の両方を渡す（3.3 の `posts` の値をそのまま使う）。送金先は対象のレスの投稿者で、サーバーが決める。
- スレッドのタイトルは作成後に変えられない。

### 4.4 使える key

値に空文字を渡すと、その key を削除する。表に無い key は 400。

**スレッドの meta**（`thread_meta`）

| key | 値 |
|---|---|
| `description` | スレッドの説明 |
| `tags` | カンマ区切りで5個まで。改行・空のタグ・重複は不可 |

**プロフィール**（`profile_meta`）

| key | 値 |
|---|---|
| `name` | 15文字以下かつ 48バイト以下。改行不可 |
| `bio` | 自己紹介 |
| `icon` | 絵文字1個 |
| `url1` / `url2` | `http://` か `https://` で始まる URL。空白と `"` `<` `>` `'` `\` `` ` ``、ユーザー情報（`https://user@host`）は不可 |

### 4.5 `POST /tx/broadcast` 送信

```json
{ "signed_tx": "0100000001..." }
```

成功すれば `{ "txid": "<txid 64桁>" }`。

- 送れるのは、この掲示板の署名済み Tx だけ（10KB まで）。
- **同じ Tx を送り直してもよい。** すでにノードにあれば、成功として同じ txid が返る。応答を受け取れなかったときは、組み直さずに同じ `signed_tx` を送り直す。
- 失敗したときの扱いは 6.2。

---

## 5. 反映を確かめる

### 5.1 `GET /info` サーバーの状態

定期的に読む（公式 UI は20秒ごと）。いつでも速く返る。

```json
{
  "network": "main",
  "magic": "dede",
  "height": 4156120,
  "blockhash": "<blockhash 64桁>",
  "node": { "height": 4156120, "blockhash": "<blockhash 64桁>", "initial_block_download": false },
  "behind": 0,
  "sync": "synced",
  "pending_rev": 17,
  "k": 6,
  "max_posts": 1000,
  "dust": 78000,
  "min_fee_by_kb": 1000000,
  "fee": {
    "fee_by_kb": 1000000,
    "next_fee_by_kb": 1000000,
    "next_fee_fixed": false,
    "next_fee_from": 4156850,
    "next_fee_in": 729,
    "epoch_end": 4156800,
    "epoch_used_vsize": 84320,
    "up_vbytes": 200000,
    "down_vbytes": 100000,
    "max_fee_by_kb": 100000000
  }
}
```

- `height` / `blockhash`：API が持っているデータの末尾。**`blockhash` が変わったら新しいブロックが反映された**ので、表示中のデータを読み直す。
- `pending_rev`：未承認の予告（5.4）が変わるたびに増える。
- `k`、`max_posts`、`dust`、`min_fee_by_kb`：クライアントで使う定数（`min_fee_by_kb` は手数料率の下限）。
- `fee`：手数料率（wat/kB）。掲示板の書き込み量に応じて、960ブロック（約1日）ごとに動く（下限 `min_fee_by_kb`、上限 `max_fee_by_kb`）。書き込みが多いほど大きく上がり（最大 ×4）、少ないほど大きく下がる（最大 ×0.5）。`height` が `null` なら `fee` も `null`。
  - `fee_by_kb`：いまの値（次のブロックで要求される値）。
  - `next_fee_by_kb`：次の値。`next_fee_from` の高さから、つまり `next_fee_in` ブロック後（1ブロック約90秒）に変わる。`next_fee_fixed` が `false` ならまだ決まっておらず、いまの書き込み量のまま決まった場合の予想。
  - `epoch_used_vsize` ÷ `up_vbytes` が混み具合の目安。1 を超えたまま `epoch_end` の高さを迎えると上がる（150% 超で ×1.5、200% 超で ×2、300% 超で ×3、400% 超で ×4。それ以下は ×1.1）。`down_vbytes` を下回っていれば下がる。`down_vbytes` 以上 `up_vbytes` 以下なら据え置き。
  - これまでの推移は `GET /feerates`（下記）。

`GET /feerates?before_height=&limit=30`（1〜100）：手数料率の決定の履歴を新しい順に返す。

```json
{
  "epochs": [
    { "height": 4157760, "fixed": false, "used_vsize": 84320, "prev_fee_by_kb": 1500000,
      "fee_by_kb": 1350000, "effective_from": 4157810, "effective_to": 4158769 },
    { "height": 4156800, "fixed": true, "used_vsize": 312000, "prev_fee_by_kb": 1000000,
      "fee_by_kb": 1500000, "effective_from": 4156850, "effective_to": 4157809 }
  ]
}
```

- `height` は決定ブロック（960 の倍数）。そこまでの960ブロックの書き込み量 `used_vsize` で `fee_by_kb` が決まり、`effective_from`〜`effective_to` の高さで使われる。
- 先頭の `fixed: false` は決定前の予想（`before_height` を付けたときは出ない）。次のページは、最後の `height` を `before_height` に渡す。

| `sync` | 意味 | 読む | 書く（build） |
|---|---|---|---|
| `synced` | 正常 | ○ | ○ |
| `syncing` | サーバーがチェーンに追いついていない（あと `behind` ブロック） | ○（少し古い） | 503 |
| `node_syncing` | ノード自体が初回同期中 | ○（古い） | 503 |
| `unknown` | ノードに接続できない | ○ | 503 |

`synced` 以外のときは、書き込みのボタンを無効にしておくとよい。

### 5.2 自分のレスが載ったか

`blockhash` が変わったら、`GET /thread/{id}/posts?after_pos=<表示中の最後の pos>` で新しいレスを取り、broadcast で返った txid があるかを見る。それまでは、送った本人の画面にだけ仮に表示しておく。

### 5.3 `GET /tx/{txid}/thread` スレッド作成の結果

スレッドは1ブロックに64件までしか作成できないので、送った Tx が無効になることがある。作成Tx の txid で結果を確かめる。

```json
{ "txid": "<txid 64桁>", "status": "created", "thread_id": 265984064, "height": 4156001 }
```

| `status` | 意味 | 次にすること |
|---|---|---|
| `created` | スレッドになった（`thread_id` が入る） | スレッドへ案内する |
| `pending` | まだ結果が出ていない | 次のブロックでもう一度確かめる |
| `block_full` | 同じブロックで先に64件が作成され、無効になった | 利用者に伝える（作り直す） |
| `invalid` | それ以外の理由で無効 | |
| `unknown` | ノードにその Tx が無い | 届いていないか、消えた |

スレッド作成の Tx でなければ 404。ノードが一時的に応じられない（起動直後など）ときは 503 なので、時間をおいて確かめ直す。

### 5.4 `GET /pending` 未承認の予告

ノードが受け取ったがまだブロックに入っていない、スレッド作成とレスを返す。引数は無く、全件（それぞれ最大100件）が返る。

```json
{
  "available": true,
  "rev": 17,
  "threads": [
    { "txid": "<txid>", "author": "<address>", "title": "新スレ", "description": "", "first_seen": 1794312500 }
  ],
  "posts": [
    { "txid": "<txid>", "thread_id": 265984064, "author": "<address>", "body": "書き込み中", "first_seen": 1794312510 }
  ],
  "authors": { "...": {} }
}
```

- **予告であり、確定ではない。** ブロックに入らなかったり、入っても無効になったりすることがある。確定データと区別して（薄くするなど）表示する。
- thread_id（スレッド作成）・レス番号・pos・時刻はまだ決まっていないので、含まれない。`first_seen` はノードが受け取った時刻で、最終的な並び順とは限らない。
- 投げ銭・メタ更新・プロフィール更新は予告されない。
- `available` が `false` なら、いまは予告を取得できていない（一覧は空）。
- 読み直すのは、`/info` の `pending_rev` か `blockhash` が変わったときだけでよい。
- 確定データと同じ txid が一時的に両方に出ることがある。**確定データにある txid は、予告から除いて**表示する。

---

## 6. エラーと対処

### 6.1 build のエラー

| コード | `detail`（一部） | 理由 | 対処 |
|---|---|---|---|
| 503 | 〜ため、Tx を組み立てられません | サーバーが同期中、またはノードに接続できない | `/info` の `sync` が `synced` になるまで待つ |
| 503 | UTXO を確かめられません | ノードに接続できない | 時間をおいて再試行 |
| 409 | UTXO … は使用済みか、ノードにありません | 渡した UTXO が古い | UTXO を取り直して build からやり直す |
| 409 | UTXO … の金額がノードと一致しません | `value` の申告が違う（単位の誤りなど） | wat で渡しているか確かめ、UTXO を取り直す |
| 409 | UTXO … は … のものではありません | `address` 以外の UTXO が混ざっている | `address` の UTXO だけを渡す |
| 400 | 残高が足りません | 候補をすべて使っても足りない | 入金する、または候補を増やす |
| 409 | このスレッドには高さ N から書き込めます | `state` が `waiting` | そのブロックまで待つ |
| 409 | このスレッドは1000件に達しました | `state` が `full` | 新しいスレッドを作る |
| 409 | 〜変更できるのは、スレッドの作成者だけです | 作成者以外がメタを更新しようとした | |
| 409 | 同じ stxid の〜レスが先にあるため、このレスには投げ銭できません | stxid が重なる古いレスがあり、そちらが投げ銭の対象になる | そのレスには投げ銭できない（下記） |
| 400 | 自分のポストには投げ銭できません | | |
| 400 | 投げ銭は 78000 wat 以上です | dust 未満 | |
| 400 | データが大きすぎます／本文は1〜340バイトです／title は〜 など | 長さや文字の制限（4.3、4.4） | 内容を直す |
| 400 | 使えない key です | 4.4 の表に無い key | |
| 404 | スレッドがありません／投げ銭の対象のポストがありません | | |

- **同じ stxid のレス**：stxid は txid の先頭8桁なので、まれに重なる。投げ銭は最も古いレスに付く決まりなので、2件目以降には送れない。一覧に同じ `stxid` が複数あれば、2件目以降の投げ銭ボタンを無効にする。
- **1000件付近**：同時に書き込まれると、build が通っても 1000件を超えた分は無効になり、手数料は戻らない。残りが少ないスレッド（公式 UI は995件から）では警告を出すとよい。

### 6.2 broadcast のエラー

| コード | `detail` | 理由 | 対処 |
|---|---|---|---|
| 400 | Tx が大きすぎます／Tx を解析できません | Tx が壊れている | build からやり直す |
| 400 | 署名されていません | 未署名のまま送った | 署名してから送る |
| 400 | 非圧縮の公開鍵で署名された入力があります | 非圧縮鍵のアドレスで署名した（手数料率が要求値を下回り、無効になりうる） | 圧縮鍵のアドレスで署名する |
| 400 | 手数料率が足りません（…） | 署名している間に手数料率が上がった | build からやり直す |
| 400 | この掲示板の Tx ではありません | 掲示板のデータを含まない | この API は掲示板の Tx しか中継しない |
| 400 | ノードが拒否しました: <理由> | ノードが受け付けなかった | 下の表 |
| 503 | ノードに接続できません | | 同じ `signed_tx` を、時間をおいて送り直す |

**「ノードが拒否しました: <理由>」の分け方**（理由の文字列に、次の語が含まれるかで判定する。大文字小文字は区別しない）：

| 分類 | 理由に含まれる語 | 意味 | 対処 |
|---|---|---|---|
| 入力が古い（`stale_inputs`） | `missingorspent`、`missing inputs`、`missing-inputs`、`txn-mempool-conflict` | 使った UTXO が、別の Tx ですでに使われている | **UTXO を取り直し、build → 署名 → broadcast をやり直す** |
| 送信済み | `already in block chain`、`txn-already-in-mempool`、`txn-already-known`、`already have transaction` | 同じ Tx がすでにある | 成功として扱う |
| その他 | 上記以外（例：`min relay fee not met`） | 手数料・スクリプトなどの問題 | そのまま表示する。組み直さない |

- 送信済みかどうかを先に判定する。
- **組み直してよいのは「入力が古い」のときだけ。** それ以外で組み直すと、同じ書き込みが二重になるおそれがある（別の UTXO で作った Tx は、内容が同じでも別の Tx として扱われる）。
- 「入力が古い」は、自分の直前の書き込みがお釣りを使った後に、古い UTXO の一覧で build したときによく起きる。連続して書き込むときは、毎回 UTXO を取り直す。

### 6.3 表示するときの注意

チェーンには、この API の検査を通さないデータも書ける。読み取った値は信用せずに表示する。

- 本文・名前・タイトルなどは HTML として解釈させない（エスケープする）。
- `url1` / `url2` は、リンクにする前に 4.4 と同じ検査をする（`javascript:` などを弾く）。
- `name` が `null` ならデフォルト名を出す。`tags` はカンマで分割する。
