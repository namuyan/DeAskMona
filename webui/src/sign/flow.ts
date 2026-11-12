// 署名・送信の中核（WEBUI_private.md 6.8）。/sign ページから呼ぶ。Vue に依存しないのでモックでテストできる。
//
//   connect ─► utxo ─► build ─► sign ─► broadcast ─► 成功
//                ▲                          │ 入力が使用済み（1回だけ）
//                └──────── 組み直して再署名 ◄┘
//
// * 入力が使用済み（missingorspent など）：使った入力を spent に入れ、UTXO を取り直して組み直し、
//   Mpurse にもう一度署名を依頼する（Mpurse は署名ごとに利用者の承認が要るので、黙って送り直すことはできない）。
// * 既に送信済み（txn-already-known など）：成功として扱い、txid は署名済み Tx から計算する。
// * 送れたか分からない（ネットワーク・タイムアウト・5xx）：署名済み Tx を返す。画面の「再試行」で
//   retryBroadcast に同じ Tx を渡す（同じ Tx なので二重送信にはならない）。
// * 署名の応答が遅いとき：中止はせず、sign_slow を通知する（画面で再読み込みを案内する）。
//   Mpurse は画面を開いて約30秒で接続が切れ、その場合 Promise が返ってこないため。
// * アドレス：Mpurse は約30秒ごとに、しばらく getAddress が空文字列か undefined を返す。
//   間をあけて取り直し（getAddressRetrying）、それでも取れなければ connect_failed（not_p2pkh にはしない）。
// * お釣り：Mpurse（get_unspent_txouts）は未承認の UTXO を返さないので、送信に成功したらお釣りを change に記録し、
//   次の書き込みの候補に足す（承認を待たずに続けて書き込めるように。層E の E2 2-5b で確認）。
//   お釣りの元の Tx が取り込まれなかった場合は、ノードが入力の不足で拒否し、上の「入力が使用済み」で組み直す。

import { ApiFailure, type ApiClient, type ApiFailureInfo } from "@/api/client";
import type { BuildResponse, Utxo } from "@/api/types";
import { looksLikeP2pkh } from "@/lib/address";
import { classifyNodeRejection, isNodeRejection } from "@/lib/node-errors";
import { changeOutputs, computeTxid, decodeTxInputs, outpointKey } from "@/lib/tx";
import { fetchUtxos, getAddressRetrying, normalizeSigned, selectCandidates, type MpurseApi } from "@/mpurse/mpurse";
import type { SignRequest } from "@/storage/app-storage";

export type SignPhase =
  | { phase: "connect" }
  | { phase: "utxo"; address: string }
  | { phase: "build"; address: string }
  | { phase: "sign"; build: BuildResponse; resign: boolean }   // resign: 組み直した後の2回目
  | { phase: "sign_slow" }
  | { phase: "broadcast"; build: BuildResponse };

export type SignError =
  | { kind: "no_mpurse" }
  | { kind: "connect_failed"; message: string }       // ロック中・接続の拒否
  | { kind: "not_p2pkh"; address: string }
  | { kind: "utxo_failed"; message: string }
  | { kind: "no_utxo" }
  | { kind: "build_failed"; failure: ApiFailureInfo }
  | { kind: "sign_rejected"; message: string }        // 利用者のキャンセルなど
  | { kind: "broadcast_rejected"; message: string }   // ノードの拒否（再試行しても通らない）
  | { kind: "broadcast_unknown"; failure: ApiFailureInfo; signedTx: string; build: BuildResponse; address: string };

export interface SignSuccess {
  ok: true;
  txid: string;
  build: BuildResponse;
  address: string;
  alreadySent: boolean;     // ノードが「既にある」と答えた
}
export type SignResult = SignSuccess | { ok: false; error: SignError };

export interface SignDeps {
  api: Pick<ApiClient, "build" | "broadcast">;
  mpurse: MpurseApi | null;
  network: "main" | "test";
  spent: { active(): Set<string>; add(outpoints: string[]): void };
  /** 送った Tx のお釣り（未承認）。無ければ Mpurse の一覧だけを使う */
  change?: { active(address: string): Utxo[]; add(address: string, utxos: Utxo[]): void };
  onPhase?: (p: SignPhase) => void;
  slowSignMs?: number;      // 既定 20 秒
  addressRetryMs?: number;  // getAddress が空を返したときに取り直すまでの間隔（既定 0.75 秒、4回まで）
}

const fail = (error: SignError): SignResult => ({ ok: false, error });

function message(e: unknown): string {
  if (e instanceof Error) return e.message;
  if (typeof e === "string") return e;
  return "不明なエラー";
}

function failureInfo(e: unknown): ApiFailureInfo {
  return e instanceof ApiFailure ? e.info : { kind: "network", timedOut: false };
}

function inputsOf(unsignedTx: string): string[] {
  try {
    return decodeTxInputs(unsignedTx).map(outpointKey);
  } catch {
    return [];
  }
}

/** 送った Tx のお釣りを記録する（読めなければ記録しない。Mpurse の一覧に出るまで待つだけになる） */
function recordChange(build: BuildResponse, txid: string, address: string, deps: SignDeps): void {
  if (deps.change === undefined) return;
  try {
    deps.change.add(address, changeOutputs(build.unsigned_tx, txid));
  } catch {
    // 何もしない
  }
}

/** 一定時間たっても終わらなければ onSlow を呼ぶ（Promise はそのまま待つ） */
async function withSlowNotice<T>(p: Promise<T>, ms: number, onSlow: () => void): Promise<T> {
  const timer = setTimeout(onSlow, ms);
  try {
    return await p;
  } finally {
    clearTimeout(timer);
  }
}

type BroadcastOutcome = SignResult | { ok: false; staleInputs: true };

async function broadcastOnce(
  signedTx: string, build: BuildResponse, address: string, deps: SignDeps,
): Promise<BroadcastOutcome> {
  deps.onPhase?.({ phase: "broadcast", build });
  const inputs = inputsOf(build.unsigned_tx);
  try {
    const r = await deps.api.broadcast(signedTx);
    deps.spent.add(inputs);
    recordChange(build, r.txid, address, deps);
    return { ok: true, txid: r.txid, build, address, alreadySent: false };
  } catch (e) {
    const info = failureInfo(e);
    if (info.kind === "http" && info.status === 400 && isNodeRejection(info.message)) {
      switch (classifyNodeRejection(info.message)) {
        case "already_sent": {
          deps.spent.add(inputs);
          const txid = await computeTxid(signedTx);
          recordChange(build, txid, address, deps);
          return { ok: true, txid, build, address, alreadySent: true };
        }
        case "stale_inputs":
          deps.spent.add(inputs);
          return { ok: false, staleInputs: true };
        case "other":
          return fail({ kind: "broadcast_rejected", message: info.message });
      }
    }
    if (info.kind !== "http" || info.status >= 500) {
      return fail({ kind: "broadcast_unknown", failure: info, signedTx, build, address });
    }
    return fail({ kind: "broadcast_rejected", message: info.kind === "http" ? info.message : "送信できませんでした" });
  }
}

export async function runSign(req: SignRequest, deps: SignDeps): Promise<SignResult> {
  const mp = deps.mpurse;
  if (mp === null) return fail({ kind: "no_mpurse" });

  deps.onPhase?.({ phase: "connect" });
  let address: string | null;
  try {
    address = await getAddressRetrying(mp, 4, deps.addressRetryMs ?? 750);
  } catch (e) {
    return fail({ kind: "connect_failed", message: message(e) });
  }
  if (address === null) {
    return fail({ kind: "connect_failed", message: "Mpurse からアドレスを取得できませんでした（ロック中か、接続が切れた直後の可能性があります）" });
  }
  if (!looksLikeP2pkh(address, deps.network)) return fail({ kind: "not_p2pkh", address });

  for (let attempt = 0; attempt < 2; attempt++) {
    const resign = attempt > 0;

    deps.onPhase?.({ phase: "utxo", address });
    let candidates;
    try {
      const listed = await fetchUtxos(mp, address);
      const own = deps.change?.active(address) ?? [];
      candidates = selectCandidates([...listed, ...own], deps.spent.active());
    } catch (e) {
      return fail({ kind: "utxo_failed", message: message(e) });
    }
    if (candidates.length === 0) return fail({ kind: "no_utxo" });

    deps.onPhase?.({ phase: "build", address });
    let build: BuildResponse;
    try {
      build = await deps.api.build(req.kind, { ...req.params, address, utxos: candidates });
    } catch (e) {
      return fail({ kind: "build_failed", failure: failureInfo(e) });
    }

    deps.onPhase?.({ phase: "sign", build, resign });
    let signedTx: string;
    try {
      signedTx = normalizeSigned(
        await withSlowNotice(mp.signRawTransaction(build.unsigned_tx), deps.slowSignMs ?? 20_000,
          () => deps.onPhase?.({ phase: "sign_slow" })),
      );
    } catch (e) {
      return fail({ kind: "sign_rejected", message: message(e) });
    }

    const r = await broadcastOnce(signedTx, build, address, deps);
    if ("staleInputs" in r) continue;       // 1回だけ組み直して再署名
    return r;
  }
  return fail({ kind: "broadcast_rejected", message: "使える UTXO が見つかりませんでした。しばらく待ってからやり直してください" });
}

/** 送れたか分からなかった署名済み Tx を、もう一度送る */
export async function retryBroadcast(
  signedTx: string, build: BuildResponse, address: string, deps: SignDeps,
): Promise<SignResult> {
  const r = await broadcastOnce(signedTx, build, address, deps);
  if ("staleInputs" in r) {
    return fail({ kind: "broadcast_rejected", message: "入力が既に使われています。最初からやり直してください" });
  }
  return r;
}
