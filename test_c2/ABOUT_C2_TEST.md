# 層C2：テストネットに実Txを流す indexer 結合テスト

C1（RPCだけフェイク）と同じ考え方のシナリオを、本物の testnet monacoind に流し、
空のDBから本物の indexer にかけた結果が期待どおりかを確かめる。

## テストの一覧と結果（2026-11-08 時点）

番号は `claude/TEST_STATUS.md` の「残っているテスト」の番号。詳しい記録は TEST_STATUS にある。

| 番号・名前 | スクリプト | 確かめること | 結果 |
| --- | --- | --- | --- |
| C2 本体 | `run_c2.py` | スレッド・メタ・レス・投げ銭・プロフィールと無効な形（Tx 31件） | PASS 50 / FAIL 0 |
| reorg | `reorg.py` | invalidateblock / reconsiderblock での巻き戻し（4か所、深さ 344〜351） | PASS 44 / FAIL 0 |
| 3. P2PKH 以外の入力 | `inputs.py` | bech32 / p2sh-segwit / 同じ鍵の P2PKH の投稿者、1〜2入力の手数料の見積もり | PASS 36 / FAIL 0 |
| 4. 常駐 indexer | `live.py` | 強制終了 20+5 回の後も DB が壊れず、一括同期と一致 | PASS 18 / FAIL 0（正常終了の手動確認は未） |
| 5. 同じブロック内の順序 | `order.py` | 子Tx の連鎖で並びを固定した後勝ち・投げ銭・fee・last_pos | PASS 22 / FAIL 0 |
| 6. K の境界 | `edges.py` | T5+K-1 のレスは無効、T5+K から有効 | PASS（両側を試せた） |
| 7. 手数料の見積もり | `edges.py` | P2PKH 入力3・5個、データ368バイトで 見積もり ≥ vsize、差は 0〜2×入力数 | PASS（6・7番で PASS 19 / FAIL 0） |

結果の要点：

- 投稿者は vin\[0\] の scriptPubKey（P2PKH 25 / P2SH 23 / P2WPKH 22 バイト）どおり。同じ鍵でも scriptPubKey が違えば別の投稿者
- 強制終了の25回すべてで DB は壊れず、書きかけのブロックも残らなかった（追いつき中の20回のうち19回は処理の途中）
- 同じブロック内でも後勝ちは key ごと。同じブロックの前にあるレスへの投げ銭は有効で、fee は同じブロックの親Txから引ける
- K の境界はちょうど thread_id + K。T5+K-1 に入ったレスは無効、T5+K に入ったレスは有効
- 手数料の見積もりは、P2PKH の入力1つあたりちょうど2バイト大きい（署名が71バイトのため。最大73バイトで見積もる）。
  実際の fee/kB は 1,003,000〜1,012,000。segwit の入力は1つあたり57〜80バイト大きく、安全側

## 前提

- testnet の monacoind が同期済みで `txindex=1`
- yang / bosshi / mocha / radeo の鍵がノードの wallet にあり、各自に 0.05 MONA 以上の承認済みUTXOが数個ある
- フォルダ構成：このフォルダ（`test_c2/`）の1つ上に `indexer.py` などのソースがある

## 環境変数

| 名前 | 値 |
| --- | --- |
| `BBS_NETWORK` | `test`（必須。main では起動しない） |
| `BBS_TESTNET_GEN` | `01`（magic 0xDE01） |
| `RPC_USER` / `RPC_PASSWORD` / `RPC_PORT` など | `jsonrpc.py` と同じ |
| `C2_WALLET` | wallet を複数読み込んでいるときだけ wallet 名 |
| `C2_POLL` | 承認待ちのポーリング間隔（秒、既定 15） |

`BBS_START_HEIGHT` は使わない。送信を始めた高さを状態ファイルに記録し、検証はそこから行う。

設定例：

windowsでは
```shell
$env:BBS_NETWORK = "test"
$env:BBS_TESTNET_GEN = "01"
Get-ChildItem env:
```

その他では
```bash
export BBS_NETWORK=test BBS_TESTNET_GEN=01
```

## 実行

```sh
python test_c2/run_c2.py status    # 状況の確認（送信しない）
python test_c2/run_c2.py           # 送信 → 検証（確認プロンプトあり）
```

Ctrl+C や回線断で止まっても、もう一度実行すれば送信済みのTxは飛ばして続きから再開する。
検証だけやり直すときは `python test_c2/run_c2.py verify`。

## 流れ（20〜30分）

1. スレッドT作成、同じブロックの2つ目（Tの子Tx）、プロフィール → 承認待ち
2. Tへのメタ（有効／title入り／他人）、K未満のレス、スレッドT2作成 → 承認待ち
3. 高さ T+K-1 まで待ち、Tへのレス（レイアウト6種、入力の混在、データ出力の間に送金、magic/ver違い、存在しないスレッド）→ 承認待ち
4. 高さ T2+K-1 まで待ち、投げ銭（有効2／自己宛／宛先違い／対象なし）、bio削除、T2へのレス → 承認待ち
5. 検証：`c2_gen01.db` を作り直して indexer を実行し、期待値・整合性・再同期・1ブロックずつ（再起動を挟む）との一致を確認

本物のチェーンでは入るブロックを選べないため、`create_dup` が別ブロックに入った場合は独立したスレッドとして検証する。
`post_early` が T+K 以降に入った場合は「前提」のチェックが FAIL になる。

## やり直し

- 同じ世代でもう一度：`state_gen01.json` を消して実行（新しいスレッドで、新しい開始高から検証する）
- 掲示板の世代ごと作り直す：`BBS_TESTNET_GEN=02` で実行（状態ファイルも別になる）

## reorg の確認（`reorg.py`）

テストネットには競合するチェーンがほとんどないため、手元の monacoind で `invalidateblock` を使い、
ノードの末尾を人為的に下げて indexer の巻き戻しを確かめる。`invalidateblock` はそのノードだけの判断で、
テストネット全体には影響しない。`reconsiderblock` で元のチェーンに戻す。

### 前提

- `run_c2.py` の送信が完了し（完了フェーズ 4/4）、送ったTxがすべて承認済み（`state_gen01.json` を使う）
- 接続先がテストネット（`chain=test` を確認してから動く）。環境変数は C2 と同じ
- 実行中はノードの末尾が一時的に下がるので、`run_c2.py` や wallet の操作など同じノードを使う作業は止めておく

### 実行

```sh
python test_c2/reorg.py                     # C2のTxが入ったブロックと開始高のすべてで実行（確認プロンプトあり）
python test_c2/reorg.py --at 2973375        # 指定した高さだけ（複数可）
python test_c2/reorg.py restore             # 中断で invalidate したままのブロックを戻す
```

### 流れ

開始時のノードの高さを H0 とし、indexer からは H0 までしか見せない（途中で新しいブロックが来ても結果を揃えるため）。

1. 準備：開始高..H0 を新しいDB（`c2_gen01_reorg_full.db`）に同期する。これが「reorg 前のDB」
2. 切る高さ X ごとに、浅い方から順に次を行う
   1. reorg 前のDBをコピーする（`c2_gen01_reorg.db`）
   2. `invalidateblock(X)` → ノードの末尾が X-1 に下がる（X 以降のTxが mempool に戻るかはノードの実装しだいで、このテストでは前提にしない）
   3. indexer を実行 → DBの末尾より短いチェーンを検出して X-1 まで巻き戻す
   4. `reconsiderblock(X)` → 元のチェーンに戻す（失敗や Ctrl+C でも必ず実行する）
   5. indexer を実行 → X..H0 を処理し直す

切る高さは、既定ではC2のTxが入ったブロックの高さ（前回の実行では 2973369 / 2973370 / 2973375 / 2973376）と開始高。
それぞれ次の巻き戻しになる：

| 切る高さ | 消えるもの |
| --- | --- |
| フェーズ4のブロック | 投げ銭・bio削除・T2へのレス（T と T2 の last_pos が前の位置に戻る） |
| フェーズ3のブロック | Tへのレス（ここより後のものも含めて消える） |
| フェーズ2のブロック（T2） | スレッドT2・Tへのメタ・K未満のレスと、それ以降のすべて |
| フェーズ1のブロック（T、= 開始高） | すべて（`start_height - 1` まで巻き戻して全消去） |

フェーズ内のTxが複数のブロックに分かれて入った場合は、そのすべての高さで切る。

### 確かめること（切る高さごと）

- ノードの末尾が X-1 に下がった
- 巻き戻し後の同期：新しいブロックは処理せず、DBの末尾が X-1（開始高で切った場合は空）
- 整合性：block が連続しノードのハッシュと一致、`last_pos = max(作成, 最新レス, 最新チップ)`
- 新しいDBで X-1 まで同期したもの（`c2_gen01_reorg_ref.db`）と全テーブル一致
- 高さ X 以降に入ったC2のTxの行は消え、それより前のTxの行は残っている
- （INFO）mempool に戻ったC2のTxの件数。判定には使わない。indexer は mempool を読まないので、何件戻っても DB には入らない。
  前回の実行（深さ 344〜351）では 0 件で、手元の monacoind は戻さなかった。浅い深さで戻るかは未確認
- 元に戻した後の同期で X..H0 を処理し、reorg 前のDBと全テーブル一致

### 中断したとき

`invalidateblock` の直前に、切ったブロックを `reorg_pending_gen01.json` に記録している。
異常終了でノードが invalidate したまま残った場合は、`reorg.py restore` で戻す（次の `reorg.py` 実行時にも自動で戻す）。
手で戻すときは `monacoin-cli -testnet reconsiderblock <blockhash>`（ハッシュは記録ファイルにある）。

### 注意

- 深さ（H0 - X + 1）が大きいほど、invalidate / reconsider と再同期に時間がかかる。C2 の直後に実行すると早い
  （C2 から時間が経っていても動くが、数百ブロックの切断・再接続になる）
- 再現できるのは「ノードのチェーンがDBより短い」reorg だけ。同じ高さで別のハッシュに置き換わる本物のフォーク
  （同期中にチェーンが変わる場合を含む）は作れないので、C1 の FakeChain のテストに任せる
- 終了コード：0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず実行できない

## P2PKH 以外の入力（`inputs.py`）

bech32（P2WPKH）と p2sh-segwit（P2SH）のアカウントで書き込み・投げ銭し、indexer の author・投げ銭先・fee が
vin\[0\] の scriptPubKey どおりになるかを確かめる（仕様 v0.52 第1章：投稿者は P2PKH / P2SH / P2WPKH のみ）。
P2WSH は無効だが、普通のアドレスではないので実Txは用意せず、C1 と `test_protocol.py` で確認する。
あわせて、`build_unsigned_tx` の手数料の見積もり（入力を圧縮鍵の P2PKH として計算）と実際の大きさを比べる。

### 前提

- `run_c2.py` と同じ環境変数・wallet（yang / bosshi / mocha / radeo の鍵があり、合計 2 MONA 程度の残高）
- wallet で `getnewaddress <label> bech32` / `p2sh-segwit` が使えること
- C2 本体とは状態ファイル・DB・スレッドが別。C2 の結果（`state_gen01.json`）には触らない

### 実行

```sh
python test_c2/inputs.py status    # アカウント・送ったTx・承認状況
python test_c2/inputs.py           # 準備・送信 → 検証（確認プロンプトあり）
python test_c2/inputs.py verify    # 検証だけ
```

中断しても、もう一度実行すれば続きから再開する。アカウントは初回に作り、`state_inputs_gen01.accounts.json` に記録する。

### アカウント

| 名前 | 形式 | 作り方 |
| --- | --- | --- |
| seg | bech32（tmona1q…、P2WPKH） | `getnewaddress c2_seg bech32` |
| nest | p2sh-segwit（P2SH） | `getnewaddress c2_nest p2sh-segwit` |
| twin | P2PKH | seg と同じ公開鍵から作った P2PKH。wallet が自分のものと認めるとき（legacy wallet）だけ使い、認めなければ省く |
| yang | P2PKH | C2 のアカウント（比較用） |

twin は「同じ鍵でも scriptPubKey が違えば別の投稿者」を確かめるためのもの。

### 流れ（20〜30分、Tx 約25件）

1. 資金：C2 の4アカウントの UTXO から、seg / nest / twin / yang に 0.06 MONA の UTXO を数個ずつ配る → 承認待ち
2. seg がスレッド T3 を作成、seg / nest / twin のプロフィール → 承認待ち
3. 高さ T3+K-1 まで待ち、次を送る → 承認待ち
   - seg のメタ（有効）、twin のメタ（作成者ではないので無効）
   - seg / nest / yang / twin のレス
   - 入力の混在：vin\[0\]=seg＋vin\[1\]=yang（投稿者 seg）、vin\[0\]=yang＋vin\[1\]=nest（投稿者 yang）
4. 投げ銭 → 承認待ち
   - 有効：yang→seg、nest→yang、seg→nest、twin→seg（同じ鍵でも自己投げ銭ではない）
   - 無効：seg→seg（自己宛）、yang が seg のレスに投げて twin に払う（宛先違い）
5. 検証：`c2_gen01_inputs.db` を作り直して indexer を実行

### 確かめること

- 各アカウントのアドレス文字列の解釈（scriptPubKey と形式）がノードの `getaddressinfo` と一致し、表示用の文字列に戻る
  （p2sh はバージョンバイトが2種類あるので、wallet と表記が違うときは INFO）
- スレッド T3 の author が seg の scriptPubKey（22バイト）、メタは seg のものだけ反映
- レスの author が vin\[0\] の持ち主（seg 22 / nest 23 / P2PKH 25 バイト）、fee が全入力から計算した額
- 投げ銭の author・target・amount・fee・target_stxid、seg の送受信の合計
- アカウントごとに別のプロフィール（seg と twin も別）
- 無効なTxの行が残っていない、再同期で変わらない
- 手数料：各Txの見積もり（= fee / 1000）・size・vsize・実際の fee/kB を表示し、見積もり ≥ vsize を確認する。
  segwit の入力では見積もりが大きく（1入力あたり数十バイト）、P2PKH では数バイト以内になるはず

## 常駐 indexer（`live.py`）

indexer を本番と同じく別プロセス（`python indexer.py`）で常駐させ、強制終了と再起動を繰り返しても
DB が壊れず、最後に一括同期で作った DB と全テーブル一致することを確かめる。

強制終了は、Windows では `taskkill /F /T`（子孫のプロセスまで TerminateProcess）、それ以外では SIGKILL。
どちらも kill -9 と同じく後始末をしない。SQLite の書きかけのトランザクションが残るので、ブロック単位のコミットと WAL の復旧がそのまま試される。

Windows で子孫まで止めるのは、Microsoft Store 版や venv の `python.exe` が、本体の Python を子プロセスとして起動する中継役のことがあるため。
`Popen.kill()` だけだと中継役しか止まらず、indexer の本体が DB を開いたまま動き続ける（初回の実行で `PermissionError` になった原因）。

### 前提

- `run_c2.py` と同じ環境変数・wallet（yang / bosshi / mocha / radeo）
- 追いつきを始める高さは、既定で `state_gen01.json` の開始高（2973369）。C2 と `inputs.py` のTxを含む区間を読む。
  変えるときは `--from N`（DB が空のときだけ使う）
- 実行中に同じ live DB を別の indexer で開かない

### 実行

```sh
python test_c2/live.py status    # 送ったTx・強制終了の記録
python test_c2/live.py           # 強制終了つきの追いつき → 常駐中に送信 → 検証（確認プロンプトあり）
python test_c2/live.py verify    # 検証だけ
python test_c2/live.py check     # いまの live DB を検査して一括同期と比べる（手で正常終了を確かめた後）
```

中断しても、もう一度実行すれば続きから再開する（強制終了の回数も状態ファイルに残る）。
強制終了のタイミングは乱数で決め、種（`--seed`、既定は時刻）を状態ファイルと画面に出す。

### 流れ（20〜30分、Tx 12件）

1. **追いつき中の強制終了（20回）**
   - まず空の DB から末尾まで追いつく時間を測る（起動を含む）。
   - 以後、indexer を起動し、残りの処理にかかりそうな時間の 10〜90% の時点で強制終了 → 検査 → 再起動。
     ブロックを処理している最中に止まりやすくするため。
   - 末尾の近く（残り1割以下）まで来たら、DB を消して最初から追いつき直す。
2. **常駐中の送信と強制終了（5回）**：indexer を動かしたまま、次を送る。新しいブロックを見つけて 0.2〜3秒後に強制終了 → 検査 → 再起動する。
   - スレッド T4 作成（yang）、プロフィール（bosshi、radeo）→ 承認されたブロックで1回
   - T4+K-1 まで待つ間 → 2ブロック目と4ブロック目で2回
   - メタ（yang、作成者ではない mocha は無効）、レス3件（1件はマルチシグ3出力）→ 承認されたブロックで1回
   - 投げ銭2件（1件はコメント付き）、radeo の bio 削除、最後のレス → 承認されたブロックで1回
   - 待ち時間の都合で5回に届かなければ、その後の新しいブロックで残りを行う
3. **終了と比較**：indexer が末尾に追いついたところで強制終了し、その末尾 H までを空の DB に一括同期して比べる。

### 確かめること

強制終了のたびに：

- `PRAGMA integrity_check` が ok
- block が開始高から連続し、末尾のハッシュがノードと一致
- 末尾より上の行が無い（書きかけのブロックが残っていない）
- `last_pos = max(作成, 最新レス, 最新チップ)`

最後に：

- 強制終了が 20 + 5 回、検査の問題 0 件、indexer の予期しない終了 0 回
- 最終 DB の integrity_check、block の連続とハッシュの一致、last_pos
- 常駐した DB と一括同期した DB（`c2_gen01_live_ref.db`）が全テーブル一致
- T4 の title・更新後の description・author、作成者のメタだけ反映、レス番号と本文・author・fee、投げ銭、
  プロフィールの最新値（bio の削除）、無効なメタの行が無い
- （INFO）ノードの末尾より手前で止めた回数。追いつき中はほぼ20回すべて、常駐中はブロックを処理する前か最中に止めた回数

### 正常終了の確認（手で1回）

自動テストは強制終了だけを行う。Ctrl+C（SIGINT）での正常終了は、`live.py` の後に手で確かめる。

```shell
$env:BBS_DB = "test_c2\c2_gen01_live.db"
$env:BBS_START_HEIGHT = "2973369"
$env:BBS_POLL_INTERVAL = "2"
python indexer.py
# 新しいブロックを1つ以上処理したのを見てから Ctrl+C
# 「indexer stopped」が出て、プロンプトに戻ることを確認
Remove-Item env:BBS_DB, env:BBS_START_HEIGHT, env:BBS_POLL_INTERVAL
python test_c2/live.py check
```

`check` は強制終了後と同じ検査、integrity_check、一括同期との全テーブル一致を行う。

### 注意

- indexer の出力は `state_live_gen01.indexer.log`、強制終了ごとの記録は `state_live_gen01.kills.log` に追記する
- 追いつきの速さはマシンしだい。2026-11-08 の実行では、約810ブロックを2.0秒（起動を含む）で処理し、
  追いつき中の20回のうち19回が処理の途中で止まった
- 終了コード：0 = 全PASS / 1 = FAILあり / 2 = 前提が満たされず検証できない・中断

## 同じブロック内の順序（`order.py`、5番）

本物のチェーンでは同じブロック内の並びを選べない。そこで、前のTxのお釣りを次のTxの入力にする「子Tx」の連鎖を一度に送る。
子は必ず親より後ろに並ぶ（同じブロックなら txindex が大きい）。新しいブロックが来た直後にまとめて送り、7件を同じブロックに入れる。

### 前提

- `inputs.py` が完了していること。そのスレッド T3（作成者 seg）と、アカウント seg / nest / twin を使う
  （`state_inputs_gen01.json` と `state_inputs_gen01.accounts.json` を消さない）
- T3 は作成から K ブロック以上たっているので、レスはすぐ有効になる。新しいスレッドは作らない

### 実行

```sh
python test_c2/order.py status     # 送ったTxと承認状況
python test_c2/order.py            # 送信 → 検証（確認プロンプトあり、5〜10分）
python test_c2/order.py verify     # 検証だけ
```

### 連鎖（→ は「お釣りを次の入力にする」）

| 順 | Tx | 確かめること |
| --- | --- | --- |
| 1 | seg：プロフィール name=A, bio=X | |
| 2 | seg：name=B | 同じブロックでも後の name=B が有効、bio=X は残る（key ごとの後勝ち）。2件とも履歴に残る |
| 3 | seg：T3 のメタ description=X | |
| 4 | seg：description=Y | 後の Y が有効。スレッド一覧・詳細の description も Y |
| 5 | seg：T3 へのレス P | author・fee・位置 |
| 6 | nest：P への投げ銭（vin\[0\]=nest、vin\[1\]=5のお釣り） | 同じブロックの前にあるレスへの投げ銭が有効。投稿者は vin\[0\]。fee は同じブロックの親Txから計算 |
| 7 | twin：P への投げ銭（vin\[1\]=6のお釣り。twin が無ければ yang） | 同じく有効。P の投げ銭の合計、T3 の last_pos がこの位置 |

あわせて、再同期で変わらないこと、1ブロックずつ（再起動を挟む）でも一括と一致することを確かめる。

- 期待値は連鎖の順で決まるので、7件が別々のブロックに入っても同じ。ただし「7件が同じブロック」の前提が崩れたら FAIL にする（状態ファイルを変えて再実行）
- 投げ銭がレスより前に並ぶ形は、投げ銭にレスの txid が要るので連鎖では作れない。C1 で確認済み
- 2026-11-08 の実行：7件とも 2974198 に txindex 1〜7 で入った

## 境界条件（`edges.py`、6番・7番）

6番と7番は待ち時間を共有するため1回の実行で進める。確かめることは別々に定める。
アカウントは yang だけを使い、最初に yang の UTXO を 0.06 MONA × 14個に分ける（他のテストと UTXO が重ならない）。

### 実行

```sh
python test_c2/edges.py status     # 送ったTxと承認状況
python test_c2/edges.py            # 準備・送信 → 検証（確認プロンプトあり、15〜20分）
python test_c2/edges.py verify     # 検証だけ
```

### 6番：K の境界

仕様 第6章の有効条件3（ブロック高 ≥ thread_id + K）を、本物のチェーンで確かめる。

1. yang がスレッド T5 を作成し、承認を待つ（T5 = その高さ）
2. ノードの末尾が T5+K-2 になった直後に `e_early` を送る → T5+K-1 に入れば無効のはず
3. ノードの末尾が T5+K-1 になった直後に `e_ontime` を送る → T5+K に入れば有効のはず

- 期待値は Tx が実際に入った高さから決める（高さ < T5+K なら無効、以上なら有効）
- 入るブロックは選べないので、境界の両側（T5+K-1 と T5+K）を試せたかは INFO。外れたら状態ファイルを変えて再実行する
- 確認：T5 の作成者・title、T5 のレスが期待どおりのものだけ、有効なレスの author・fee・位置、last_pos、
  再同期で変わらない、1ブロックずつ（再起動を挟む）でも一括と一致
- 2026-11-08 の実行：e_early は 2974209（T5+K-1）で無効、e_ontime は 2974210（T5+K）で有効。両側を試せた

### 7番：手数料の見積もりと実サイズ

1〜2入力は `inputs.py` で確認済み。残りの端でも、`build_unsigned_tx` の見積もりが実サイズ以上で、ずれが小さいことを確かめる。

- T5 の承認直後（K 待ちの間）に、yang のプロフィール（key `memo`）を書く Tx を3件送る
  - `f_in3`：P2PKH の入力3個、短いデータ
  - `f_in5`：P2PKH の入力5個、短いデータ
  - `f_max`：入力1個、データ368バイト（OP_RETURN 80 + マルチシグ3出力）
- 見積もり = fee / 1000（fee_by_kb = 1,000,000 wat/kB なので）。署名後の size・vsize と比べる
- 確認：全Tx（e_create・e_early・e_ontime を含む）で 見積もり ≥ vsize、差が 0 以上 2×入力数 以下、
  f_in3 / f_in5 の入力数、f_max のデータ出力の形、memo の最新値がチェーン順で最後のもの
- 2026-11-08 の実行：差は入力1つあたりちょうど2バイト（入力5個で10バイト）、実際の fee/kB は 1,003,200〜1,012,224

## 生成物

`state_gen01.json`（送ったTxの記録）、`c2_gen01.db`、`c2_gen01_step.db`（検証用DB）、
`c2_gen01_reorg_full.db`、`c2_gen01_reorg.db`、`c2_gen01_reorg_ref.db`（reorg の確認用DB）、
`reorg_pending_gen01.json`（invalidate 中だけ存在）、
`state_inputs_gen01.json`、`state_inputs_gen01.accounts.json`、`c2_gen01_inputs.db`（`inputs.py`）、
`state_live_gen01.json`、`state_live_gen01.indexer.log`、`state_live_gen01.kills.log`、
`c2_gen01_live.db`、`c2_gen01_live_ref.db`（`live.py`）、
`state_order_gen01.json`、`c2_gen01_order.db`、`c2_gen01_order_step.db`（`order.py`）、
`state_edges_gen01.json`、`c2_gen01_edges.db`、`c2_gen01_edges_step.db`（`edges.py`）。リポジトリには入れない。
