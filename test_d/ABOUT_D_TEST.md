# 層D：WebAPI を通した試験

WebAPI（`webapi.py`・`webapi_core.py`）を、本物の monacoind・本物の indexer が作った DB・wallet での実署名と組み合わせて確かめる。
いまの WebAPI のテスト（`claude/tests/test_webapi*.py`）は、偽の RPC と作り置きの DB を使う単体テスト。
層D では、それを本物に置き換えたときに初めて分かることだけを見る。プロトコルの判定（有効・無効）は層C1・C2 で確認済みなので扱わない。

| 名前 | 内容 | 送信 | 時間の目安 |
|---|---|---|---|
| D1 | 読み取りAPI × 実データ | なし | 数分 |
| D2 | 書き込みの往復（build → 署名 → broadcast → indexer → 読み取りAPI） | 約12件 | 20〜30分 |
| D3 | ノードの拒否の文言と、WebUI の分類（`node-errors.ts`）の照合 | 約5件 | 10〜20分 |
| D4 | indexer の書き込み中・強制終了の直後に、WebAPI の読み取り専用の接続が読めるか | なし | 10〜15分 |

費用は D2・D3 を合わせて 0.1 MONA 未満の見込み（手数料と dust、投げ銭はテスト用アカウントの間で動くだけ）。

---

## 1. 前提

- 層C2 と同じテストネットの環境：monacoind が同期済みで `txindex=1`、yang / bosshi / mocha / radeo の鍵がノードの wallet にある
- 層C2 の状態ファイル（`test_c2/state_gen01.json` など）が残っていること。D1 の期待値の手がかりと、D2・D3 の書き込み先（スレッド T）に使う
  - `state_inputs_gen01.json` と `.accounts.json` が無ければ、segwit の投稿者に関わる確認だけを飛ばす
- `fastapi` と `uvicorn` が入っていること（WebAPI を本番と同じく uvicorn で起動するため）。TestClient（httpx）は使わない
- フォルダ構成：このフォルダ（`test_d/`）の1つ上に `indexer.py`・`webapi.py` などのソースがある

### テストの独立性

- `test_d/` は `test_c2/` のコードを import しない。テスト用アカウント・RPC の呼び方・承認待ちなど、同じ部品が要るものは `dlib.py` に必要な分だけ持つ
- 層C2 の状態ファイル（JSON）は**読むだけ**で、書き換えない
- Tx の読み書きはプロジェクトのコード（`transaction.decode_binary_tx`・`protocol.read_data_stream`・`lib`）を使う。層D で扱う Tx は P2PKH の入力だけ（witness なし）なので、`decode_binary_tx` で読め、txid は Tx 全体の sha256d で求まる

## 2. 環境変数

| 名前 | 値 |
|---|---|
| `BBS_NETWORK` | `test`（必須。main では起動しない） |
| `BBS_TESTNET_GEN` | `01`（magic 0xDE01） |
| `RPC_USER` / `RPC_PASSWORD` / `RPC_PORT` など | `jsonrpc.py` と同じ。WebAPI のプロセスにも引き継ぐ |
| `D_WALLET` | wallet を複数読み込んでいるときだけ wallet 名（無ければ `C2_WALLET` を使う） |
| `D_POLL` | 承認待ちのポーリング間隔（秒、既定 15） |

`BBS_DB` は各テストが自分で決めて WebAPI と indexer に渡す（設定しておく必要はない）。
`BBS_CONFIRMATIONS` は設定しない（既定 0）。設定していると WebAPI の同期の判定がその分ずれる（D1 は同じ値で期待値を計算する）。

```shell
$env:BBS_NETWORK = "test"
$env:BBS_TESTNET_GEN = "01"
```

## 3. 実行

```sh
python test_d/run_d.py d1            # 読み取りAPI（送信なし）
python test_d/run_d.py d2            # 書き込みの往復（確認プロンプトあり）→ 検証
python test_d/run_d.py d3            # ノードの拒否（確認プロンプトあり）→ 検証
python test_d/run_d.py d1            # もう一度：D2・D3 で送った Tx も同じ照合にかける
python test_d/run_d.py d4            # 強制終了の直後の読み取り（確認プロンプトあり）
python test_d/run_d.py status        # 状態ファイルと DB の末尾
```

- 推奨の順番は d1 → d2 → d3 → d1 → d4。d2 と d3 は同じ DB を使うので、同時に動かさない
- d2・d3 は途中で止めても、もう一度実行すれば送信済みの Tx を飛ばして続きから再開する。`send`（送信だけ）・`verify`（検証だけ）も指定できる（例：`run_d.py d2 verify`）
- `--yes` で確認プロンプトを省く。`--from N` で DB の同期を始める高さを変える（既定は層C2 の開始高 2973369）。d1 の `--rebuild` は検証用の DB を作り直す。d4 の `--seed N` は強制終了のタイミングの乱数の種
- 終了コード：0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず実行できない・中断

## 4. 共通の仕組み

- **検証用の DB**：`d_gen01.db`。層C2 の開始高からノードの末尾まで、このプロセスの中で `Indexer.sync()` を呼んで同期する（D1〜D3 で共用し、実行のたびに末尾まで足す）
- **WebAPI**：`python -m uvicorn webapi:app` を空いているポートで起動し、`BBS_DB` だけを差し替える。呼ぶのは `requests`（プロキシの環境変数は使わない）。ログは `d1_gen01.api.log` など
- **同期の状態**：WebAPI の `/tx/build/*` は、DB がノードより2ブロック以上遅れていると 503 を返す（WEB_API.md 5.1）。
  検証用の DB は常駐の indexer ではなくテストが同期するので、承認待ちの後は build の前に DB を末尾まで同期する（`ensure_db`）。
  送信の途中で2ブロック以上進むと build が 503 で止まるが、もう一度実行すれば続きから再開する
- **署名**：Mpurse の代わりに wallet の `signrawtransactionwithwallet`。build が入れた仮の scriptSig（送信元の scriptPubKey）のまま署名できなければ、scriptSig を空にして署名し直し、どちらだったかを記録する（INFO）
- **UTXO の候補**：wallet の `listunspent` から、このテストでまだ使っていない 0.05 MONA 以上のものを小さい順に3つ（D2 の入力が複数になる投げ銭だけは、準備で作った小さい UTXO 4つ）
- **期待値**：D1 は DB を SQL で直接読んで計算する（API を通さない）。D2・D3 はノードの `getrawtransaction`（前Tx の出力・vsize）と、署名済み Tx を `decode_binary_tx` で読んだもの

---

## 5. D1：読み取りAPI × 実データ（`d1_read.py`）

開始高から末尾 H までを `d_gen01.db` に同期し、GET の全エンドポイントを確かめる。

### 5.1 一般の照合（DB のすべての行が対象）

| 対象 | 確かめること |
|---|---|
| `/info` | network・magic（`de01`）・height（= DB の末尾）・blockhash（ノードと一致）・定数（K=6、1000、dust 78,000、1,000,000 wat/kB）。`node`（height = ノードの末尾（1ブロックの進みは可）、blockhash = ノードのその高さのハッシュ、initial_block_download = false）、`behind` = max(0, node.height − confirmations − height)、`sync`（遅れ1ブロックまでは `synced`） |
| `/threads` | 全スレッドが last_pos の降順。各項目（title・description・created_at・last_pos・post_count・tip_total・fee_total）が SQL から計算した値と一致。`limit=1` のページングでも同じ。既定は先頭20件。last_pos = max(作成, 最新レス, 最新チップ) |
| `/thread/{id}` | 詳細のすべての値（txid は表示順、author の表記と scriptPubKey への戻り、meta は description と空文字を除く、state は H から計算、postable_height、authors の name と色） |
| `/thread/{id}/posts` | 全件（`limit=1000`）：no の通番・pos・txid・stxid（txid の先頭8桁）・author・body・fee・timestamp・tip_total（同じ stxid のレスが複数あれば最古にだけ）・authors。既定は最新50件を昇順で。`before_pos` で1件ずつ・3件ずつ遡っても、`after_pos` で進んでも全件と同じ |
| `/thread/{id}/post/{stxid}` | stxid ごとに最古のレスを返す。大文字の stxid も受け付ける |
| `/user/{address}` | DB に出てくるすべての scriptPubKey（投稿者・投げ銭の受取人・プロフィール）について、address・color・profile（空文字を除く）・送受信の合計 |
| `/user/{address}/tips` | 全件（`limit=100`）：pos の降順、direction・counterparty（相手）・amount・thread_title・target_stxid・comment・authors。既定は25件。`limit=1` のページング（送受信の UNION の境目を含む）。履歴の合計 = user の合計 |

### 5.2 アドレスの形式とエラー

- 旧形式のバージョンバイトの P2SH でも 200 で、address は新形式（P2SH の投稿者がいるとき）
- 422：P2WSH（`/user` と `/tips`）、witness v1、メインネットのアドレス、アドレスでない文字列
- 使われていない P2PKH：200、空のプロフィール、合計 0
- 404：存在しないスレッド（詳細・ポスト一覧）、一致しない stxid。422：16進でない stxid、`before_pos` と `after_pos` の同時指定、limit の範囲外、負の thread_id

### 5.3 実データの手がかり（状態ファイルの Tx と比べる。無いものは飛ばす）

| 出どころ | 確かめること |
|---|---|
| C2 本体 | T の title・更新後の description・meta（homepage だけ）・author（yang）。T2。post1・post2 の author・本文・投げ銭の合計。mixed の投稿者は vin\[0\] の mocha。無効な Tx（データ出力の間に送金、magic 違い、ver2）はポストに出ない。同じブロックの2つ目のスレッドは一覧に出ない。yang（bio は削除済み）・mocha の profile |
| inputs.py | T3 の author が seg の bech32 の文字列そのまま。s_post・n_post（P2SH の表記が wallet と一致するか、違えば INFO と scriptPubKey の一致）・t_post・mix_sy の author。nest の profile。seg が yang から投げ銭を受け取っている |
| order.py | T3 の description が後勝ちの Y。seg の profile が name=B で bio は残る。o_post の投げ銭の合計 170,000 |
| live.py | T4 の title・description・meta なし・レス4件・投げ銭の合計 150,000。bosshi の name |
| edges.py | T5 のレスは高さ ≥ T5+K のものだけ |
| 層D の D2 | radeo の profile（D2 の後は name・icon・url1 だけ。前は live.py の値） |

---

## 6. D2：書き込みの往復（`d2_write.py`）

状態ファイル `state_d2_gen01.json`。書き込み先は層C2 のスレッド T と、新しく作るスレッド T6。

### 6.1 流れ

1. **フェーズ1**（送ってから承認を待つ）
   - `split`：mocha の UTXO から、200,000 / 250,000 / 300,000 / 350,000 wat の UTXO を4つ作る（WebAPI を通さない準備）
   - `create`：yang が T6 を作る（title「層Dスレ」、description は2行）
   - `prof_set`：radeo のプロフィール（name・bio（2行）・icon（🐈）・url1・url2 の全 key）
   - `post_t`：bosshi が T に短いレス
   - `post_max`：mocha が T に 340 バイト（UI の上限）のレス → OP_RETURN + マルチシグ
2. **事前の検査**（Tx は送らない。T6 が waiting の間に行い、結果を状態ファイルに残す）
   - T6 の `state` が `waiting`、`postable_height` = T6+K
   - T6 へのレスの build → 409（「高さ T6+K から」）
   - 作成者ではない radeo の T6 のメタの build → 409
   - 自分のレス（bosshi の post_t）への投げ銭の build → 400
   - 候補が 200,000 wat の1つだけの投げ銭 → 400（残高不足）、dust 未満の投げ銭 → 400
   - P2PKH 以外の送信者（seg）→ 422、未定義のフィールド（comment）→ 422
   - build の結果（未署名）をそのまま broadcast → 400「署名されていません」
   - 別の世代の magic で `build_unsigned_tx` から直接組んで署名した Tx の broadcast → 400「この掲示板の Tx ではありません」、ノードに届いていない
3. **フェーズ2**（T6+K-1 まで待ち、DB を同期して T6 が `open` になったのを確かめてから送る）
   - `meta`：yang が T6 の description と tags（`" 層D , テスト "`）を変える
   - `post_t6`：radeo が T6 にレス
   - `tip_multi`：mocha が post_t に 100,000 wat の投げ銭。候補は小さい UTXO 4つだけ → 入力が複数になる
   - `tip_seg`：bosshi が seg（P2WPKH）の s_post に 78,000 wat の投げ銭。stxid は大文字で送る
   - `prof_del`：radeo の bio と url2 を削除（空文字）

### 6.2 build の応答と実際の Tx（送った Tx ごと）

- 承認済みで、broadcast が返した txid = 署名済み Tx から計算した txid
- 費用の内訳：`data_size`（= 6 + body_size）・`fee`（= 入力の合計 − 出力の合計）・`dust_total`（= マルチシグの出力の額の合計）・`tip_amount`・`total_cost`（= 入力の合計 − お釣り）・`inputs_used`（= 入力の数）
- magic・message_type・proto_ver
- 出力の並び（データ → 投げ銭 → お釣り）、お釣りの送り先が送信者で dust 以上
- 投げ銭の出力がデータ出力の直後で、対象レスの投稿者の scriptPubKey（segwit を含む）と額
- 入力：すべて送信者の UTXO、すべて候補の中、候補を金額の大きい順に使う、1つ少なければ足りない（最少の入力数）
- 手数料：見積もり（= fee ÷ 1000）≥ vsize、差は 2×入力数 以下。入力数・見積もり・size・vsize・署名の方法を INFO で出す

### 6.3 読み取りAPI

- `/info` の height = 同期した末尾
- T6：title・更新後の description・tags は空白を除いた `層D,テスト`・author・state `open`・post_count 1・txid = 作成 Tx
- T6 のレス：no 1、author radeo、本文、fee = 実際の手数料
- T の post_t（投げ銭の合計 100,000）と post_max（340 バイトの本文）
- radeo の profile = name・icon・url1 だけ（削除した bio と url2 は出ない）
- 投げ銭の履歴：mocha は sent（相手 bosshi、thread・stxid・comment は空）、bosshi は received（相手 mocha）、seg は received（相手 bosshi、78,000）

---

## 7. D3：ノードの拒否の文言（`d3_reject.py`）

WebAPI はノードの拒否を「400 ノードが拒否しました: <理由>」で返し、WebUI（`node-errors.ts`）は理由の文字列で
`stale_inputs`（UTXO を取り直して組み直し、再署名）/ `already_sent`（成功として扱う）/ `other` に分ける。
本物のノードで拒否を起こし、文言を `d3_rejections_gen01.json` に記録する（WebUI のテストに使う）。分類は `dlib.classify_rejection`（`node-errors.ts` を写したもの）で行う。

レスはすべて T に書く。A・X・Y は有効なレスとして T に残る。

| ケース | 起こし方 | 期待 |
|---|---|---|
| r1 | A を送った直後に、同じ A をもう一度送る | 成功（同じ txid）か `already_sent` |
| r2 | A と同じ入力で本文の違う B を送る（A は mempool） | 400 で `stale_inputs`（組み直しが正しい） |
| r3 | 承認後に A を送る（A のお釣りは UTXO に残っている） | 成功か `already_sent` |
| r4 | 承認後に X を送る。X の出力は OP_RETURN とお釣りだけで、お釣りは Y（X のお釣りだけを候補にしたレス）で使用済み＝ X の出力は UTXO に1つも無い | 成功か `already_sent` であるべき。`stale_inputs` に分類されたら FAIL：WebUI は組み直して再署名し、チェーンにある書き込みと同じものが二重になる |
| r5 | 承認後に B を送る（入力は A が使用済み） | 400 で `stale_inputs` |
| r6 | build の結果のお釣りを増やし、手数料を 100 wat にして署名した Tx | 400 で `other` |
| r7 | `RPC_PORT` を閉じたポートにした WebAPI に送る | 503「ノードに接続できません」 |

あわせて、B と r6 の Tx がノードに受け付けられていないこと、A・X・Y が承認済みであることを確かめる。
r3 の前に A のお釣りが使われていた場合、r4 の前に X のお釣りが残っていた場合は、前提が崩れたとして INFO にする。

流れ：フェーズ1（A・r1・r2・X → 承認待ち）→ フェーズ2（Y → 承認待ち）→ フェーズ3（r3〜r7）。各フェーズの前に DB を末尾まで同期する（r6 の build のため）。状態ファイル `state_d3_gen01.json`。

### recheck（`run_d.py d3 recheck`）

2026-11-08 の実行で r4 が FAIL（`bad-txns-inputs-missingorspent` → `stale_inputs`）になったので、WebAPI の broadcast を
「拒否されても、同じ txid の Tx がノード（mempool かチェーン）にあれば 200（同じ txid）」に直した（WEB_API.md 6章、2026-11-09）。
recheck は、状態ファイルに残っている送信済みの A・X・B を、いまの WebAPI でもう一度送って確かめる。新しい Tx は作らない（費用なし・承認待ちなし、何度でも実行できる）。

| ケース | 送るもの | 期待 |
|---|---|---|
| re_r3 | 承認済みの A | 200（同じ txid） |
| re_r4 | 承認済みの X（出力がすべて使用済み。前提として X のお釣りが使用済みかをその場で確かめる） | 200（同じ txid）。WebUI は成功として扱い、組み直さない |
| re_r5 | 承認後の B（入力は A が使用済み、B はノードに無い） | 400 で `stale_inputs`（従来どおり） |

結果は `state_d3_gen01.json` と `d3_rejections_gen01.json` に `re_r3`〜`re_r5` として加える。フェーズ3 の記録（r1〜r7）は上書きしない
（`run_d.py d3 verify` の r4 は修正前の記録なので FAIL のまま。修正後の確認は recheck の結果で見る）。

---

## 8. D4：強制終了の直後の読み取り（`d4_concurrent.py`）

indexer（`python indexer.py`）と WebAPI（uvicorn）を別々のプロセスで、本番と同じく同じ DB（`d_gen01_live.db`）に向けて動かす。
読み取りのスレッドが WebAPI（`/info`・`/threads`・T の詳細とレス・bosshi の user と tips）を呼び続けている間に、indexer を強制終了しては再起動する。
強制終了は層C2 の live.py と同じく、Windows では `taskkill /F /T`、それ以外では SIGKILL。Tx は送らない。

1. **追いつき中**：空の DB から末尾まで追いつく時間を測り、以後は残りの処理にかかりそうな時間の 10〜90% の時点で強制終了を10回。
   末尾の近くまで来たら DB を消して追いつき直す（読み取りのスレッドは消す間だけ止める）
2. **常駐中**：新しいブロックが来た 0.2〜3 秒後に強制終了を3回
3. 末尾に追いついたところで止め、同じ高さまで一括で同期した DB（`d_gen01_live_ref.db`）に向けた2つ目の WebAPI と応答を比べる

強制終了のたびに、indexer を再起動する前（`-wal` が書きかけのまま残っている状態）で WebAPI を20回呼ぶ。

| 確かめること | 判定 |
|---|---|
| 書き込み中・強制終了の直後に、500 系や接続断が無い | FAIL（`get_db` は接続を開くときのエラーしか 503 にしないので、クエリのときに WAL の復旧が絡むと 500 になる可能性がある） |
| 503 は DB が無い・空のとき（「DB を開けません」「1ブロックも処理していません」）だけ | FAIL。回数は INFO。`/info` は DB が空でも 200（height は null）なので、503 になるのは DB が無いときだけ |
| `/info` の height が、DB を消すまでの間に下がらない（コミット前の書きかけを読まない） | FAIL。height が null（DB が空）の応答は数えない |
| indexer が予期せず終了しない | FAIL |
| 最後の DB と一括同期した DB で、WebAPI の応答（`/info`・一覧・全スレッドの詳細とレス・レスの投稿者の user と tips）が一致 | FAIL。`/info` の `node`・`behind`・`sync` は、2つの WebAPI がノードに問い合わせた時刻で変わり得るので除いて比べる |

Linux（SQLite 3.53）で、書き込み中のプロセスを強制終了した直後に読み取り専用（`mode=ro`）で開く実験をしたところ、60回とも読めた。
Windows はファイルのロックの仕組みが違うので、D4 で確かめる。

---

## 9. 生成物

`d_gen01.db`（D1〜D3 の検証用 DB）、`state_d2_gen01.json`、`state_d3_gen01.json`、`d3_rejections_gen01.json`（ノードの拒否の文言）、
`d_gen01_live.db`、`d_gen01_live_ref.db`（D4）、`*.api.log`・`d4_gen01.indexer.log`（WebAPI と indexer のログ）。リポジトリには入れない。

## 10. ファイル

| ファイル | 内容 |
|---|---|
| `run_d.py` | 実行の入口（`d1`〜`d4`・`status`、`d3 recheck`） |
| `dlib.py` | 共通部品：環境変数の確認、アカウント、RPC・wallet、承認待ち、DB の同期、Tx の読み書き（`decode_tx`・`serialize_tx`・`txid_of`）、WebAPI の起動（`ApiServer`）、build → 署名 → broadcast（`ApiSender`）、状態ファイル（`DState`）、`node-errors.ts` と同じ分類 |
| `d1_read.py` 〜 `d4_concurrent.py` | 各テスト |

## 11. 層D で決めたこと・見つかったら直すこと

- `/user/{address}` と `/user/{address}/tips` は、投稿者になれない形式（P2WSH）のアドレスを **422**（不正なアドレス）で返す（WEB_API.md 2.6・4.6、2026-11-08 決定）。D1 で確かめる
- `/info` に同期の状態（`node`・`behind`・`sync`）を加え、同期していないときの `/tx/build/*` を 503 にした（WEB_API.md 4.1・5.1、2026-11-08 決定）。D1 で `/info` の値を確かめる
- D3 の r4 が `stale_inputs` になった（2026-11-08）：WebUI の分類だけでは「承認済みで出力がすべて使用済み」と「入力を別の Tx に使われた」を区別できない。
  WebAPI の broadcast で、ノードが拒否したときにその txid を照会し（`getrawtransaction`、txindex=1）、mempool かチェーンにあれば
  200（同じ txid）を返すようにした（WEB_API.md 6章、2026-11-09）。どの種別の Tx にも効く。確認は `run_d.py d3 recheck`
- 1リクエストの中の複数の SELECT が別々の時点のスナップショットになる問題（読み取り専用の接続が自動コミットのため）は、
  `get_db` で `BEGIN`（`Database.begin_read()`）してから読むようにした（2026-11-09）。手元の計測では1リクエストあたり約40µsで、`BEGIN` の有無で差は無かった。
  D4 をもう一度実行して確かめる
- `/info` がノードに接続できないとき遅い（r7 の起動確認で2秒を超えた）問題は、ノードの状態を裏のスレッドで3秒ごとに確かめ、
  `/info` と build はその結果を読むだけにして直した（WEB_API.md 4.1、2026-11-09）。RPC の時間切れは変えていない。
  `/info` の `node` は最大で約3秒前の値になる（D1 の「1ブロックの進みは可」の範囲）
