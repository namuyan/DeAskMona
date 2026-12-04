# 層E：Mpurse の実機確認

WebUI が署名に使う Mpurse（ブラウザ拡張）を、実物で確かめる。層D までは wallet（monacoind）で署名していたので、
Mpurse でしか分からないこと（WEBUI_private.md の [要確認]）をここで確かめる。

- 名前は層E、個々のテストは E1・E2…（En）と呼ぶ。
- **テストネット**：公開版の Mpurse にはテストネット版が無いので、別のプロジェクトでテストネットで動く Mpurse を用意した（2026-11-09）。
  `BBS_NETWORK=test`・`BBS_TESTNET_GEN=03`（magic 0xDE03）。検証用 DB の開始高は `BBS_START_HEIGHT` で決める（世代 03 の掲示板を始める高さ以下）。
  - 2026-11-10 に世代を 01 から **02** に変えた。仕様 v0.53 で thread_id が「高さ ≪ 6 ｜ 通番」に変わり、世代 01（層C2・D・E2 の途中まで）のデータは
    新しい indexer では番号が変わる（同じブロックの2件目以降のスレッド作成も有効になる）ため。世代 02 には層C2・D のスレッドは無い
    （2-3 以降は 2-2 で立てたスレッドを使う）。古い `e_test_gen02.db` は消してよい
  - 2026-11-27 に世代を 02 から **03** に変えた。手数料率の調整（仕様 v1.2 の 1.1）で規則が変わり、世代 02 のデータは読み直すと判定が変わりうるため、世代 02 は破棄した。
    世代 03 には世代 02 のスレッドは無いので、E2 は新しいスレッドから始める
- **メインネット**：公開版の Mpurse（UTXO の取得は mpchain）。`BBS_NETWORK=main`（magic 0xDEDE）。
  本番の開始高は **4156000**（`BBS_START_HEIGHT`、2026-11-09 決定）で、検証用 DB もここから同期する。
- 同じプログラムがどちらでも動く。記録・DB はネットワークごとに分かれる（`e1_results_main.json` / `e1_results_test_gen03.json`、
  `e_main.db` / `e_test_gen03.db`）。

| 名前 | 内容 | 送信 | 費用 | 状態 |
|---|---|---|---|---|
| E1 | Mpurse 単体：アドレス・UTXO の取得・署名（送信せず、ノードの `testmempoolaccept` で検証） | なし | 0 | テストネットで PASS（2026-11-09、1.8）。拒否の形・照合・メインネットは未 |
| E2 | WebUI を通した往復（`/sign` → broadcast → indexer → 表示、UTXO の取り直し・連続投稿） | 10件前後 | テストネットのみ | 世代 01 で途中まで実施（2.4）。**世代 03 でやり直す**（2026-11-27、世代 02 は破棄）（2026-11-10、仕様 v0.53） |
| E3 | 操作のタイミング（約30秒の接続切れ、署名の拒否、アドレスの切り替え、Android の Firefox） | 少し | 少し | 未着手 |

---

## 1. E1：Mpurse 単体（`e1_mpurse.py`、`e1_probe.html`）

**送信しない。** 署名済み Tx はノードの `testmempoolaccept`（検証だけで、送信はしない）に通す。
WebAPI に渡す RPC は `sendrawtransaction` を拒否するので、ページから `/api/v1/tx/broadcast` が呼ばれても送られない。

### 1.1 前提

- そのネットワークの monacoind が同期済みで `txindex=1`。`RPC_*` の環境変数（`jsonrpc.py` と同じ。テストネットとメインネットで接続先が違う）
- `fastapi` と `uvicorn`（WebAPI と同じ）
- HTTPS の証明書（Mpurse は HTTPS のページでしか動かない）。mkcert で作る（WebUI の開発用と同じものでもよい。`--cert` / `--key` で指定）

  ```powershell
  mkcert -key-file test_e\dev-key.pem -cert-file test_e\dev-cert.pem localhost 127.0.0.1
  ```

- そのネットワーク用の Mpurse を入れたブラウザ（PC の Chrome / Firefox）。アドレスは P2PKH（メインネットは `M`、テストネットは `m` / `n` で始まる）で、**少額の残高**があること
  - テストネットは、ノードの wallet のテスト用アカウント（yang など）から Mpurse のアドレスへ送っておく
  - 費用の目安（手数料 1,000,000 wat/kB）：short は約 0.0025 MONA、long は約 0.007 MONA（手数料＋マルチシグの dust）
  - multi のケース（short を複数の入力で組む）には、**1つでは費用をまかなえない小さい UTXO が2つ以上**要る
    （目安：0.002 MONA を3個。合計が入力2〜3つの費用 約 0.004〜0.005 MONA を超えること）。無ければ自分宛てに少額を何回か送って分けておく

### 1.2 実行

テストネット：

```powershell
$env:BBS_NETWORK = "test"
$env:BBS_TESTNET_GEN = "03"
python test_e/run_e.py e1            # 検証用 DB を同期してから、https://localhost:8443/e1/ を開く
python test_e/run_e.py e1 report     # 記録を PASS / FAIL で表示
```

メインネット：

```powershell
$env:BBS_NETWORK = "main"
Remove-Item env:BBS_TESTNET_GEN -ErrorAction SilentlyContinue
python test_e/run_e.py e1
python test_e/run_e.py e1 report
```

- 起動すると、検証用の DB を開始高から末尾まで同期し、以後は裏のスレッドで新しいブロックを追いかける
  （WebAPI の build は、DB がノードに追いついていないと 503 を返すため）
- 同じプロセスで WebAPI と確認用のページを HTTPS で動かす。ページと WebAPI は同じオリジン
- ページの見出しと `/info` の行に、いまのネットワークと magic が出る。Mpurse のネットワークと合っているかを確かめてから押す

### 1.3 ページでの操作

Mpurse はページを開いてから約30秒で接続が切れることがある。**ページを開き直した直後に「1→2→3 をまとめて実行」** を押すのが確実。
ケースを変えるたびに、ページを開き直してから押す。

1. **アドレス**：`getAddress`
2. **UTXO**：`counterParty('get_unspent_txouts', {address})` と `{address, unconfirmed: true}` の2通り。一覧に候補のチェックボックスが出る
3. **build → すぐに署名**：WebAPI の `/api/v1/tx/build/*` で未署名Tx を作り、すぐに `signRawTransaction`。ケースは3つ
   - `short`：プロフィール（name=E1）。OP_RETURN だけ
   - `long`：スレ立て（説明 256 バイト）。OP_RETURN＋マルチシグ
   - `multi`：short を複数の入力で。選んだ候補で一度 build して入力1つの費用を求め、それ以上の UTXO を候補から外して build し直す
     （まとめて実行でも自動で行う。残りが2つ未満なら FAIL と UTXO の分け方を表示）
   - Mpurse の確認画面には実際の金額が出るが、送信はされない。**1回は「拒否」も押す**（拒否したときの例外の形を記録するため）
4. **ノードと照合（任意）**：`scantxoutset` で、ノードの承認済みの UTXO が Mpurse の一覧にすべてあるかを確かめる。数分かかることがある

### 1.4 確かめること

| 対象 | 確かめること |
|---|---|
| アドレス | 文字列で、そのネットワークのアドレスとして読め、P2PKH。`window.mpurse` のメンバー（INFO）、かかった時間 |
| UTXO | 返り値の形（配列か `{result: 配列}`、キー、`value` と `amount` の型・一致）、すべて txid・vout・金額として読める、ノードの `gettxout`（mempool を含む）で未使用で金額と scriptPubKey が一致、未承認の件数（INFO）、かかった時間 |
| 署名 | 返り値の型と hex の取り出し。解析できる（witness なし）。version・locktime・入力の outpoint と順序と sequence・出力がすべて未署名Tx と同じ（署名だけが足された）。未署名Tx の scriptSig は仮の値（送信元の scriptPubKey）。すべての入力が P2PKH の署名で、公開鍵がこのアドレス、SIGHASH_ALL、圧縮鍵。scriptSig が見積もり（108 バイト）以下。手数料率がサイトの値（1,000,000 wat/kB）以上。WebAPI の broadcast の4段階の検査を通る（送信はしない）。ノードの `testmempoolaccept` で有効 |
| 署名の前提 | `long` はマルチシグの出力がある、`multi` は入力が2つ以上 |
| 拒否 | 署名を拒否したときの例外の形（`typeof`・`name`・`message`・`String(e)`・JSON）を記録（WebUI の `sign_rejected` の判定に使う） |
| 照合 | ノードの承認済みの UTXO がすべて Mpurse の一覧にある。Mpurse にだけあるもの（未承認・Counterparty のサーバーの遅れ）は INFO |

### 1.5 テストネットとメインネットの両方で行う理由

- テストネットの Mpurse は、署名（`signRawTransaction`）の振る舞いを費用ゼロで確かめるのに向く。E2・E3 もここで行える
- ただし UTXO の取得（`counterParty`）の接続先は、テストネットの環境と公開版（mpchain）で違う。返り値の形・遅れ・未承認の扱いは
  **利用者が使う公開版で確かめる必要がある**ので、メインネットの E1（送信なし・費用ゼロ）も行う
- テストネットの Mpurse が公開版と同じ版のコードかどうかも記録しておく（違えば、署名の結果もメインネットで確かめ直す）

### 1.6 記録

`test_e/e1_results_<network>.json` に、ページから送った値（アドレス・UTXO・未署名と署名済みの Tx・例外）と判定を追記していく。
**自分のアドレスと UTXO が入るので、プロジェクトには上げない**（結果は `run_e.py e1 report` の出力か、要点だけを共有する）。
やり直すときはこのファイルを消す。検証用 DB（`e_<network>.db`）も消してよい（次の起動で同期し直す）。

**メインネットの注意**：署名済み Tx（short はプロフィール name=E1、long はスレ立て）は、送れば有効な本物で、記録ファイルに残る。
使った UTXO が未使用の間は誰でも送信できるので、記録ファイルを共有しない。メインネットの E1 が終わったら、Mpurse で自分宛てに
一度送金して UTXO を使い直せば、残っている署名済み Tx はすべて無効になる。

### 1.7 補足

- `/api/v1/tx/build/*` に渡す UTXO は、Mpurse の一覧からページが `{txid, vout, value}` にそろえたもの（サーバーの `normalize_utxos`。WebUI の `normalizeUtxos` と同じ考え方）
- 署名済み Tx は送らないので、同じ UTXO で何度でも試せる
- ローカルの確認：Claude の環境では FastAPI が無いので、ページとサーバーの動作は未確認。判定の関数は、
  本物の secp256k1 の署名を付けた Tx と偽の RPC で確かめた（改ざんした出力・非圧縮鍵・拒否・入力が1つの multi を FAIL にする）

### 1.8 結果（テストネット、2026-11-09）

署名のケース3つ（short・long・multi）がすべて PASS。わかったこと：

- **アドレス**：`getAddress` は文字列（P2PKH、`m` で始まる）。パスワードの入力を含めて約6秒、ロック解除後は 2 ms。
  `Object.keys(window.mpurse)` は `updateEmitter` だけ（メソッドはプロトタイプ側にあるので出ない。問題なし）
- **UTXO**：返り値は**配列**。項目のキーは `amount, coinbase, confirmations, height, txid, value, vout`。
  `value` は wat の整数、`amount` は MONA の小数で、両方が一致。ノードの `gettxout` と金額・scriptPubKey がすべて一致。
  50〜500 ms。`unconfirmed: true` を付けても同じ一覧（このときは未承認の UTXO が無かったので、未承認の扱いは E2 で見る）
- **署名**：返り値は hex の**文字列**。入力・出力・sequence・locktime を変えずに署名だけを足す。
  **仮の scriptSig（送信元の scriptPubKey）のままの未署名Tx をそのまま署名できた**。
  P2PKH・SIGHASH_ALL・圧縮鍵。scriptSig は 106〜107 バイト（見積もり 108 以下）。
  実サイズは見積もりより入力あたり 1〜2 バイト小さく、fee/kB は 1,001,869〜1,009,216。broadcast の検査・`testmempoolaccept` も通る
- **multi**：入力1つの費用（short）は 219,000 wat。小さい UTXO が2つだけでは合計が足りず build が 400（残高不足）、
  3つ（各 219,000 wat 未満）で3入力の Tx（513 バイト、fee 517,000）を作れた
- 未実施：署名を**拒否**したときの例外の形（E2 の 2-7 で WebUI の表示として確かめる）、4. ノードとの照合（任意）、
  メインネット（公開版の Mpurse・mpchain）での E1

WebUI への反映（WEBUI_private.md の [要確認] のうち解消したもの）：`normalizeUtxos` は配列＋`value`（整数）で足りる。
`normalizeSigned` は文字列で足りる。build の仮の scriptSig のまま Mpurse で署名できる。

---

## 2. E2：WebUI を通した往復（`e2_webui.py`）

WebUI（Vite の開発サーバー）と Mpurse で、実際に書き込みを送る。**テストネット専用**（メインネットでは起動しない）。

```
ブラウザ（Mpurse） ─HTTPS─► Vite（npm run dev） ─HTTP /api─► WebAPI（run_e.py e2、127.0.0.1:8000） ─► monacoind
                                                                   └ 検証用 DB（e_test_gen03.db）を裏で同期
```

- `run_e.py e2` は、検証用の DB を同期し続けながら WebAPI を HTTP で動かす。Vite の `API_TARGET`（既定 `http://127.0.0.1:8000`）と同じポートにする。
  別に `uvicorn webapi:app` を 8000 で動かしていたら止めておく
- WebAPI に渡す RPC は `sendrawtransaction` を**実際に送り**、Tx と結果（ノードの拒否の文言を含む）を `test_e/e2_results_test_gen03.json` に記録する
- `run_e.py e2 report`：記録した Tx ごとに、ノードにあるか・承認されたか・承認後に掲示板（検証用 DB）の期待のテーブルに入ったかを判定する。
  前に送った書き込みの出力（お釣り）を使ったか、そのとき未承認だったか（＝Mpurse が未承認のお釣りを返したか）も表示する
- 画面の見た目・動き（お知らせの帯、戻り先、自動更新など）は、ページを操作しながら確かめて控えておく（下の表の「画面で見ること」）
- 未承認の自分の書き込みの表示（PendingItem）は未実装なので、送ってから取り込まれるまで（1〜数ブロック）画面には出ない

### 2.1 前提

- E1 の前提（テストネットの monacoind・`txindex=1`、Mpurse のアドレスに残高）
- WebUI（`claude/webui`）の `npm install` 済み、`.env.development.local` に mkcert の証明書（WEBUI_private.md 12章）
- Mpurse のアドレスに UTXO が**2つ以上**（2-5a のため）。2-5b は1つにまとめてから行う

### 2.2 実行

```powershell
$env:BBS_NETWORK = "test"
$env:BBS_TESTNET_GEN = "03"
python test_e/run_e.py e2            # 検証用 DB を同期し、WebAPI を 127.0.0.1:8000 で動かす。終わったら Ctrl+C
# 別のターミナルで WebUI のフォルダに移り
npm run dev                          # 表示された https://localhost:5173/ などを開く
# 書き込みが取り込まれたら（数ブロック後）
python test_e/run_e.py e2 report
```

`run_e.py e2` を止めても記録は残る。report はサーバーを止めたままでも実行できる（検証用 DB は起動中に同期した高さまで）。

### 2.3 ケース

| # | 操作 | report で見ること | 画面で見ること |
|---|---|---|---|
| 2-1 | プロフィール（`/settings/profile`）：name・icon・bio を設定 | PROFILE_META が profile に反映 | 送信後に戻り先・お知らせの帯。取り込み後、`/user/自分` に名前・アイコン・bio |
| 2-2 | スレ立て（`/thread/new`）：説明を長め（100 文字以上）にしてマルチシグの出力を含める | THREAD_CREATE が thread に反映 | 取り込み後に一覧へ。6ブロックの間は書き込み欄が「高さ X から書き込めます」 |
| 2-3 | 2-2 で立てたスレッド（6ブロック後から書き込める）に1件書き込む。引用ボタンで `>>stxid` も入れる | THREAD_POST が post に反映 | 取り込み後、自動で末尾に出る（新しいブロックで追記）。引用のポップアップ |
| 2-4 | 投げ銭：他人（yang など）のレスにプリセット額で | THREAD_TIPPING が tip に反映 | /sign の内訳の投げ銭額と、Mpurse の確認画面の金額が一致。取り込み後にレスの投げ銭合計 |
| 2-5a | 連続投稿（UTXO が2つ以上）：2-3 の書き込みが**承認される前に**、同じスレッドにもう1件 | 2件とも反映。2件目は1件目と別の UTXO を使う（同じ入力なら拒否か再署名が記録される） | 2件目が「入力が使用済み」の再署名にならずに送れるか |
| 2-5b | 連続投稿（UTXO が1つだけ。自分宛てに全額を送ってまとめておく）：1件目の承認前に2件目 | 2件目が1件目のお釣りを「未承認」で使ったか。使えなければ記録は1件だけ | 2件目が送れたか、「使える UTXO がありません」（no_utxo）になったか |
| 2-6 | 2-2 のスレッドの説明・タグを変更（`/thread/:id/edit`、作成者のアドレスで） | THREAD_META が thread_meta に反映 | 取り込み後、スレッドの説明・タグが変わる |
| 2-7 | どれか1つの書き込みで、Mpurse の確認画面で「拒否」→ /sign の「もう一度」で承認 | 拒否した分は送信されないので記録されない。承認した分が反映 | 「キャンセルしました」の表示、「もう一度」で最初からやり直せる、下書きが残る |
| 2-8 | 同じブロックに入るように、スレッドを続けて2つ立てる（2-2 の直後、承認前にもう1つ） | 2つとも thread に反映し、thread_id が「高さ ≪ 6」と「高さ ≪ 6 ｜ 1」 | 取り込み後、それぞれ「スレッド『…』を作成しました」のお知らせ（`GET /tx/{txid}/thread`、仕様 v0.53） |
| 2-9 | 2-2 のスレッドに、お釣りが dust（0.00078 MONA）未満になる残高のアドレスで書き込む（残高を「費用＋0.0007 MONA」程度にしておく） | お釣りの出力が無い Tx が反映（fee に端数が含まれる） | /sign の内訳に「お釣りを作らず、端数を手数料に含めています」 |

- 2-5b は、Mpurse（テストネットの Counterparty のサーバー）が未承認のお釣りを `get_unspent_txouts` で返すかで結果が分かれる。
  返さなければ、連続投稿は承認を待つ必要がある（WEBUI_private.md 11章の「broadcast の応答にお釣りの outpoint を足す」案の判断材料）。
  公開版（mpchain）でも同じかは、メインネットで別に確かめる必要がある
- 2-5a で2件目が1件目と同じ入力を使って拒否された場合、WebUI は `spentOutpoints` で除外しているはずなので不具合。記録の「ノードが拒否」を見る

### 2.4 わかったこと（途中）

- WebUI から Mpurse で署名し、スレッドへの書き込みが通った（2026-11-09）
- 2-1〜2-4・2-5a・2-6・2-7 は画面の上で問題なし（2026-11-09〜10。report は未実行）
- **2-5b は FAIL**：UTXO が1つのアカウントで、1件目は送れたが2件目が「使える残高がありません」（`no_utxo`）。
  テストネットの Mpurse（`get_unspent_txouts`、引数は `{address}`）は未承認のお釣りを返さず、元の UTXO は `spentOutpoints` で除くため候補が0になった。
  対処（2026-11-10）：送信に成功したら、未署名Tx の出力のうち入力の仮の scriptSig（送信元の scriptPubKey）と同じものをお釣りとして
  sessionStorage（`pendingChange`、アドレスごと・30分）に記録し、次の書き込みの候補に足す（`lib/tx.ts` の `changeOutputs`、`sign/flow.ts`、
  `storage/app-storage.ts`、テスト `tests/change.test.ts`）。お釣りの元の Tx が取り込まれなかったときは、ノードが入力の不足で拒否し、
  組み直し（stale_inputs）で外れる。**2-5b をやり直して確かめる**
- 応答はローカルなので非常に速い（本番はネットワークの遅れが加わる）
- Mpurse は `stateChanged(false)` と `addressChanged("")`（**空文字列**）を**約30秒ごと**に送ってくる。ロックの操作をしていなくても届く。
  同じころ **`getAddress` も空文字列か `undefined` を返す**（別のプロジェクトでも約30秒ごとと確認、2026-11-10）。
  間隔は「画面を開いてから約30秒で接続が切れる」と同じで、ページから20秒ごとに送る合図（keep-alive）では止まっていない。
  推測：拡張の裏側（Chrome の MV3 の service worker なら、30秒使われないと止められる）が止まって作り直され、ロック解除の状態を失う。
  確かめ方：`chrome://extensions`（デベロッパーモード）の Mpurse の「Service Worker」の表示が、30秒ごとに「無効」に変わるか
  - 対処（2026-11-10）：WebUI の `getAddress` は、アドレスの形の値が返るまで 0.75 秒おきに4回まで取り直す（`mpurse.ts` の `getAddressRetrying`。
    /sign とヘッダーの「Mpurse に接続」）。取れなければ `connect_failed`（以前は `not_p2pkh` と誤って表示し得た）。テスト `tests/connect.test.ts`
  - 署名（`signRawTransaction`）がこの時間帯に当たったときの振る舞いは未確認（止まれば `sign_slow` の案内が出る）
  - 修正前の `useMpurse.ts` は空文字列をそのままアドレスにし、ヘッダーの自分のページへのリンクが例外になって、
    中央寄せの枠・設定画面のボタンや入力欄が描かれなくなっていた
  - 対処：拡張から来る値は `unknown` で受け、アドレスの形の値だけを使う。空の通知と `stateChanged` は無視し、最後のアドレスを保つ
    （表示の判定にだけ使い、署名のときは `/sign` が `getAddress` し直すため）。描画の例外はコンソールに出すようにした（`main.ts`）
  - 公開版の Mpurse でも同じ通知が来るかは、メインネットで確かめる（E3）
  - ヘッダーに「ログアウト」を付けた（2026-11-10）。このサイトでのアドレスを忘れるだけで、Mpurse はロックしない。
    ログアウト中は `addressChanged` が来ても接続した状態にしない。書き込むときは /sign がもう一度 `getAddress` する
- ページから20秒ごとに送る合図（keep-alive。テストネット版の Mpurse への追加）の効果は未確認。
  合図を止めた状態で、ページを開いて1〜2分待ってから書き込み、/sign の署名が止まる（`sign_slow`）かを比べる（E3）。
  公開版の Mpurse にはこの仕組みが無いので、利用者の環境では /sign を開いた直後に署名する設計（6.8）で対応する
- 自分のアドレスで1ブロック採掘した直後に書き込むと、ノードが `bad-txns-premature-spend-of-coinbase, tried to spend coinbase at depth 5` で拒否した。
  `get_unspent_txouts` は成熟前の coinbase（承認 100 未満）も返し、build は金額の大きい順に使うため、採掘の報酬が選ばれた。
  対処：WebUI の `normalizeUtxos` で、`coinbase` が 1 で承認が 100 未満のもの（承認数が読めないものも）を除く
  （`mpurse.ts`、テスト `tests/mpurse.test.ts`）。金額の大きい順は変えない（入力を少なくして手数料を抑えるため）

### 2.5 記録

`test_e/e2_results_test_gen03.json`：送った Tx（hex）・送信時の末尾・ノードの応答。テストネットなので共有してよいが、プロジェクトには上げない。
やり直すときは消す（送った Tx はチェーンに残るので、検証用 DB には残る）。

## 3. E3：操作のタイミング（未着手）

約30秒の接続切れ、署名の拒否と再署名、`addressChanged`、Android の Firefox。E1・E2 の後に決める。

## 4. ファイル

| ファイル | 内容 |
|---|---|
| `run_e.py` | 実行の入口（`e1`・`e1 report`・`e2`・`e2 report`） |
| `elib.py` | 共通部品：環境変数の確認（`BBS_NETWORK=main`、または `test` と `BBS_TESTNET_GEN`）、ネットワークごとの開始高・magic・ファイル名、RPC、判定の記録、Tx の読み取り（sequence まで） |
| `e1_mpurse.py` | E1 のサーバー（検証用 DB の同期と追従、WebAPI ＋ 確認用の API）と判定 |
| `e1_probe.html` | E1 の確認用ページ（Vue を使わない素の JavaScript） |
| `e2_webui.py` | E2 のサーバー（検証用 DB の同期と追従、送信を記録する WebAPI）と、記録した Tx の判定 |

- `test_e/` は他のテストフォルダ（`test_c2/`・`test_d/`）のコードを import しない
- 生成物：`e_<network>.db`、`e1_results_<network>.json`、`e2_results_<network>.json`、`dev-key.pem`・`dev-cert.pem`（リポジトリには入れない）
