// このアプリが保存するデータ（WEBUI.md 10章）。キーの prefix は bbs.<magic>.
// ネットワークや magic の世代が変わったら別物として扱う（テストネットの下書きがメインネットに混ざらない）。

import type { SignKind, SignParamsMap, Utxo } from "@/api/types";
import { SIGN_KINDS } from "@/api/types";
import { DUST } from "@/lib/limits";
import { browserStorage, createJsonStore, type JsonStore } from "./storage";

// ---- 形 ----

/** /sign への依頼。kind ごとに params の型が決まる */
export type SignRequest = {
  [K in SignKind]: {
    kind: K;
    params: SignParamsMap[K];
    returnTo: string;         // 成功・中止で戻るパス
    draftKey?: string;        // 成功したら消す下書き
    createdAt: number;        // Date.now()
    summary: string;          // 署名画面に出す説明
  };
}[SignKind];

/** 結果を確かめる必要がある、自分が送った Tx の記録（いまはスレッド作成だけ。lib/sign-request.ts の shouldRecordPending） */
export interface PendingTx {
  txid: string;
  kind: SignKind;
  createdAt: number;
  sentHeight: number;         // 送信時の /info.height
  threadId?: number;
  targetStxid?: string;
  amount?: number;
  preview: string;            // 本文・タイトルの先頭など
}

export interface SpentOutpoint {
  outpoint: string;           // "txid:vout"
  at: number;                 // Date.now()
}

/** 送信した Tx のお釣り（未承認でも次の書き込みに使う。Mpurse は未承認の UTXO を返さないため） */
export interface ChangeUtxo extends Utxo {
  address: string;            // お釣りの持ち主（別のアドレスで接続したときに混ぜない）
  at: number;                 // Date.now()
}

export const DEFAULT_TIP_PRESETS: readonly number[] = [100_000, 1_000_000, 10_000_000, 100_000_000];
export const SIGN_REQUEST_TTL_MS = 10 * 60 * 1000;
export const SPENT_TTL_MS = 30 * 60 * 1000;
export const CHANGE_TTL_MS = 30 * 60 * 1000;
/** 結果が分からないまま残った記録の保険（スレッド作成の結果確認は1時間で打ち切るので、通常はこれより前に消える） */
export const PENDING_TTL_MS = 24 * 60 * 60 * 1000;

// ---- 型ガード ----

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}
const isInt = (v: unknown): v is number => typeof v === "number" && Number.isSafeInteger(v);
const isStr = (v: unknown): v is string => typeof v === "string";
const isStrMap = (v: unknown): v is Record<string, string> =>
  isRecord(v) && Object.values(v).every(isStr);
const isKind = (v: unknown): v is SignKind => isStr(v) && (SIGN_KINDS as readonly string[]).includes(v);

function isParams(kind: SignKind, p: unknown): boolean {
  if (!isRecord(p)) return false;
  switch (kind) {
    case "thread_create":
      return isStr(p.title) && isStr(p.description);
    case "thread_meta":
      return isInt(p.thread_id) && isStrMap(p.meta);
    case "thread_post":
      return isInt(p.thread_id) && isStr(p.body);
    case "thread_tipping":
      return isInt(p.thread_id) && isStr(p.target_stxid) && isStr(p.target_txid) && isInt(p.amount);
    case "profile_meta":
      return isStrMap(p.profile);
  }
}

export function isSignRequest(v: unknown): v is SignRequest {
  return (
    isRecord(v) && isKind(v.kind) && isParams(v.kind, v.params) && isStr(v.returnTo) &&
    (v.draftKey === undefined || isStr(v.draftKey)) && isInt(v.createdAt) && isStr(v.summary)
  );
}

export function isPendingTx(v: unknown): v is PendingTx {
  return (
    isRecord(v) && isStr(v.txid) && isKind(v.kind) && isInt(v.createdAt) && isInt(v.sentHeight) &&
    (v.threadId === undefined || isInt(v.threadId)) &&
    (v.targetStxid === undefined || isStr(v.targetStxid)) &&
    (v.amount === undefined || isInt(v.amount)) && isStr(v.preview)
  );
}

const isPendingList = (v: unknown): v is PendingTx[] => Array.isArray(v) && v.every(isPendingTx);
const isSpentList = (v: unknown): v is SpentOutpoint[] =>
  Array.isArray(v) && v.every((x) => isRecord(x) && isStr(x.outpoint) && isInt(x.at));
const isChangeList = (v: unknown): v is ChangeUtxo[] =>
  Array.isArray(v) && v.every((x) =>
    isRecord(x) && isStr(x.txid) && isInt(x.vout) && isInt(x.value) && isStr(x.address) && isInt(x.at));
const isTipPresets = (v: unknown): v is number[] =>
  Array.isArray(v) && v.length === 4 && v.every((x) => isInt(x) && x >= DUST);

// ---- アクセサ ----

export interface AppStorage {
  tipPresets: { get(): number[]; set(v: number[]): boolean; reset(): void };
  /** now は期限切れ（PENDING_TTL_MS）の判定に使う。読み書きのたびに、期限切れの記録を捨てる */
  pending: {
    list(now?: number): PendingTx[];
    add(p: PendingTx, now?: number): void;
    remove(txid: string, now?: number): void;
  };
  signRequest: { get(now?: number): SignRequest | null; set(r: SignRequest): boolean; clear(): void };
  drafts: { get(key: string): string | null; set(key: string, text: string): void; remove(key: string): void };
  spent: { active(now?: number): Set<string>; add(outpoints: string[], now?: number): void };
  change: { active(address: string, now?: number): Utxo[]; add(address: string, utxos: Utxo[], now?: number): void };
  address: { get(): string | null; set(a: string | null): void };
}

export function createAppStorage(
  magic: string,
  backends: { local: Storage | null; session: Storage | null } = {
    local: browserStorage("local"),
    session: browserStorage("session"),
  },
): AppStorage {
  const prefix = `bbs.${magic}.`;
  const local: JsonStore = createJsonStore(backends.local, prefix);
  const session: JsonStore = createJsonStore(backends.session, prefix);

  /** 期限内の記録だけを返す。期限切れがあれば、保存し直して捨てる（これまでに書かれた全種別の記録もここで消える） */
  function livePending(now: number): PendingTx[] {
    const all = local.get("pending", isPendingList) ?? [];
    const live = all.filter((x) => now - x.createdAt < PENDING_TTL_MS);
    if (live.length !== all.length) local.set("pending", live);
    return live;
  }

  return {
    tipPresets: {
      get: () => local.get("tipPresets", isTipPresets) ?? [...DEFAULT_TIP_PRESETS],
      set: (v) => (isTipPresets(v) ? local.set("tipPresets", v) : false),
      reset: () => local.remove("tipPresets"),
    },
    pending: {
      list: (now = Date.now()) => livePending(now),
      add(p, now = Date.now()) {
        const list = livePending(now).filter((x) => x.txid !== p.txid);
        local.set("pending", [...list, p]);
      },
      remove(txid, now = Date.now()) {
        local.set("pending", livePending(now).filter((x) => x.txid !== txid));
      },
    },
    signRequest: {
      get(now = Date.now()) {
        const r = session.get("signRequest", isSignRequest);
        if (r === null) return null;
        if (now - r.createdAt > SIGN_REQUEST_TTL_MS) {
          session.remove("signRequest");
          return null;
        }
        return r;
      },
      set: (r) => session.set("signRequest", r),
      clear: () => session.remove("signRequest"),
    },
    drafts: {
      get: (key) => session.get(`drafts.${key}`, isStr),
      set: (key, text) => void (text === "" ? session.remove(`drafts.${key}`) : session.set(`drafts.${key}`, text)),
      remove: (key) => session.remove(`drafts.${key}`),
    },
    spent: {
      active(now = Date.now()) {
        const list = session.get("spentOutpoints", isSpentList) ?? [];
        return new Set(list.filter((x) => now - x.at < SPENT_TTL_MS).map((x) => x.outpoint));
      },
      add(outpoints, now = Date.now()) {
        const list = (session.get("spentOutpoints", isSpentList) ?? []).filter(
          (x) => now - x.at < SPENT_TTL_MS && !outpoints.includes(x.outpoint),
        );
        session.set("spentOutpoints", [...list, ...outpoints.map((outpoint) => ({ outpoint, at: now }))]);
      },
    },
    change: {
      active(address, now = Date.now()) {
        const list = session.get("pendingChange", isChangeList) ?? [];
        return list
          .filter((x) => x.address === address && now - x.at < CHANGE_TTL_MS)
          .map(({ txid, vout, value }) => ({ txid, vout, value }));
      },
      add(address, utxos, now = Date.now()) {
        const keys = new Set(utxos.map((u) => `${u.txid}:${u.vout}`));
        const list = (session.get("pendingChange", isChangeList) ?? []).filter(
          (x) => now - x.at < CHANGE_TTL_MS && !keys.has(`${x.txid}:${x.vout}`),
        );
        session.set("pendingChange", [...list, ...utxos.map((u) => ({ ...u, address, at: now }))]);
      },
    },
    address: {
      get: () => session.get("address", isStr),
      set: (a) => (a === null ? session.remove("address") : void session.set("address", a)),
    },
  };
}
