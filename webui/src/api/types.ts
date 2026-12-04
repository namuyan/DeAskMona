// WebAPI v1 の型（WEB_API.md 7章、webapi_core.py のモデルと一致させる）

export type Wat = number;
export type Pos = number;

export interface AuthorInfo {
  name: string | null;      // 未設定・削除済みなら null（既定名はクライアントで補う）
  color: string;            // "#rrggbb"
}
export type AuthorMap = Record<string, AuthorInfo>;

// ---- 読み取り ----

export interface NodeInfo {
  height: number;                   // ノードの末尾の高さ
  blockhash: string;
  initial_block_download: boolean;  // ノード自体が初回同期中
}

/**
 * synced：同期済み（TX組み立てができる）／ syncing：indexer が追いついていない・reorg の処理待ち／
 * node_syncing：ノード自体が初回同期中／ unknown：ノードに接続できない
 */
export type SyncState = "synced" | "syncing" | "node_syncing" | "unknown";

export interface InfoResponse {
  network: "main" | "test";
  magic: string;            // "dede" / "de01"
  height: number | null;    // indexer が処理した最後のブロック。まだ1つも処理していなければ null
  blockhash: string | null;
  node: NodeInfo | null;    // ノードに接続できなければ null
  behind: number | null;    // indexer の遅れ（ブロック）。どちらかが不明なら null
  sync: SyncState;
  pending_rev: number;      // 未承認の予告（/pending）の版。変わったときだけ /pending を読み直す
  k: number;
  max_posts: number;
  dust: Wat;
  min_fee_by_kb: Wat;       // 手数料率の下限（wat/kB）。いま要求される値は fee.fee_by_kb
  fee: FeeInfo | null;      // 手数料率の状態。indexer がまだ1ブロックも処理していなければ null
}

// 手数料率の調整（REFERENCE.md 1.1、WEB_API.md 4.1）。height は InfoResponse.height
export interface FeeInfo {
  fee_by_kb: Wat;           // 次のブロック（height + 1）で要求される値
  next_fee_by_kb: Wat;      // 次に適用される値（next_fee_fixed が false なら予想）
  next_fee_fixed: boolean;  // true：決定済みで適用待ち
  next_fee_from: number;    // next_fee_by_kb が適用される最初の高さ
  next_fee_in: number;      // 現在の値が続く残りのブロック数
  epoch_end: number;        // 次の決定ブロック
  epoch_used_vsize: number; // 現在の窓の使用量（混雑度の目安は ÷ up_vbytes）
  up_vbytes: number;
  down_vbytes: number;
  max_fee_by_kb: Wat;
}

// GET /feerates（WEB_API.md 4.10）。手数料率の決定の履歴
export interface FeeEpoch {
  height: number;           // 決定ブロック S
  fixed: boolean;           // false：窓の途中の予想
  used_vsize: number;       // 窓の使用量
  prev_fee_by_kb: Wat;      // ひとつ前の決定値
  fee_by_kb: Wat;           // 決定値
  effective_from: number;   // S + L
  effective_to: number;     // S + N + L - 1
}

export interface FeeRatesResponse {
  epochs: FeeEpoch[];       // height の降順
}

export interface ThreadSummary {
  thread_id: number;
  title: string;
  description: string;     // 空文字もあり得る
  created_at: number;
  last_pos: Pos;            // 次のページの before_pos
  post_count: number;
  tip_total: Wat;
  fee_total: Wat;
}
export interface ThreadsResponse {
  threads: ThreadSummary[]; // last_pos 降順
}

export type ThreadState = "waiting" | "open" | "full";

export interface ThreadDetail extends ThreadSummary {
  txid: string;
  author: string;
  meta: Record<string, string>;  // description 以外。空文字は除外済み
  state: ThreadState;
  postable_height: number;
  authors: AuthorMap;
}

export interface Post {
  no: number;
  pos: Pos;
  txid: string;
  stxid: string;
  author: string;
  body: string;
  fee: Wat;
  tip_total: Wat;
  timestamp: number;
}
export interface PostsResponse {
  posts: Post[];            // 常に昇順
  authors: AuthorMap;
}
export interface PostResponse {
  post: Post;
  authors: AuthorMap;
}

export interface UserResponse {
  address: string;
  color: string;
  profile: Record<string, string>;  // 空文字は除外済み
  tip_sent_total: Wat;
  tip_received_total: Wat;
}

export interface TipHistoryItem {
  pos: Pos;
  txid: string;
  direction: "sent" | "received";
  counterparty: string;
  amount: Wat;
  thread_id: number;
  thread_title: string;
  target_stxid: string;
  comment: string;          // UI では表示しない
  timestamp: number;
}
export interface TipsResponse {
  tips: TipHistoryItem[];   // pos 降順
  authors: AuthorMap;
}

// ---- TX組み立て ----

export interface Utxo {
  txid: string;
  vout: number;
  value: Wat;
}

export interface BuildBase {
  address: string;          // 投稿者＝お釣り先。P2PKH のみ
  utxos: Utxo[];            // 候補（1〜50件）。選ぶのはサーバー
}

export interface ThreadCreateParams { title: string; description: string }
export interface ThreadMetaParams { thread_id: number; meta: Record<string, string> }
export interface ThreadPostParams { thread_id: number; body: string }
/** target_txid：利用者が選んだレスの txid。同じ stxid の別のレスと取り違えないため（WEB_API.md 5.2） */
export interface ThreadTippingParams { thread_id: number; target_stxid: string; target_txid: string; amount: Wat }
export interface ProfileMetaParams { profile: Record<string, string> }

/** 書き込みの種別ごとの、address と utxos を除いたパラメータ */
export interface SignParamsMap {
  thread_create: ThreadCreateParams;
  thread_meta: ThreadMetaParams;
  thread_post: ThreadPostParams;
  thread_tipping: ThreadTippingParams;
  profile_meta: ProfileMetaParams;
}
export type SignKind = keyof SignParamsMap;
export const SIGN_KINDS: readonly SignKind[] = [
  "thread_create", "thread_meta", "thread_post", "thread_tipping", "profile_meta",
];

export type BuildRequest<K extends SignKind> = BuildBase & SignParamsMap[K];

export interface BuildResponse {
  unsigned_tx: string;
  data_size: number;
  fee: Wat;
  dust_total: Wat;
  tip_amount: Wat;
  total_cost: Wat;
  change: Wat;              // お釣り。0 ならお釣りの出力が無い（端数は fee に含まれる）
  inputs_used: number;
  fee_by_kb: Wat;           // 組み立てに使った手数料率（wat/kB）
}

export interface BroadcastResponse {
  txid: string;
}

// ---- スレッド作成の結果（WEB_API.md 4.8） ----

/**
 * created：スレッドになった／ pending：まだ indexer が処理していない（未承認を含む）／
 * block_full：同じブロックで先に作成されたスレッドが上限（64件）に達していて無効／
 * invalid：それ以外の理由で無効／ unknown：ノードにその Tx が無い
 */
export type ThreadCreateState = "created" | "pending" | "block_full" | "invalid" | "unknown";

export interface ThreadCreateStatus {
  txid: string;
  status: ThreadCreateState;
  thread_id: number | null;   // created のときだけ
  height: number | null;      // 取り込まれたブロック。未承認・不明なら null
}

// ---- 未承認の予告（WEB_API.md 4.9） ----

export interface PendingThread {
  txid: string;
  author: string;
  title: string;
  description: string;
  first_seen: number;       // ノードが受け取った時刻（UNIX 秒）。チェーン順ではない
}

export interface PendingPost {
  txid: string;
  thread_id: number;
  author: string;
  body: string;
  first_seen: number;
}

export interface PendingResponse {
  available: boolean;       // false：mempool を確かめられていない（一覧は空）
  rev: number;              // /info の pending_rev と同じ
  threads: PendingThread[]; // first_seen 昇順
  posts: PendingPost[];     // first_seen 昇順。書き込める確定済みのスレッドへのものだけ
  authors: AuthorMap;
}

// ---- ページング ----

export interface BeforePage { beforePos?: Pos; limit?: number }
export interface PostsPage { beforePos?: Pos; afterPos?: Pos; limit?: number }
