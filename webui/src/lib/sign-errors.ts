// 署名・送信の失敗の表示（WEBUI_private.md 5.2・5.3・6.8）

import { describeFailure, type ApiFailureInfo, type FieldError } from "@/api/client";
import type { SignError } from "@/sign/flow";

/** retry：最初（Mpurse の接続）からやり直す／rebroadcast：同じ署名済み Tx を送り直す／back：入力に戻る */
export type SignAction = "retry" | "rebroadcast" | "back";

export interface SignErrorView {
  title: string;
  detail?: string;
  fields?: FieldError[];
  actions: SignAction[];
}

function unavailable(info: ApiFailureInfo): boolean {
  return info.kind !== "http" || info.status >= 500;
}

function buildFailed(info: ApiFailureInfo): SignErrorView {
  if (unavailable(info)) {
    return { title: "サーバーが同期中か停止中です", detail: describeFailure(info), actions: ["retry", "back"] };
  }
  if (info.kind === "http" && info.status === 422) {
    return { title: "入力に問題があります", detail: info.message, fields: info.fields, actions: ["back"] };
  }
  if (info.kind === "http" && info.status === 409 && info.message.includes("作成者")) {
    return { title: info.message, detail: "スレッドを作ったアドレスで Mpurse に接続してください", actions: ["retry", "back"] };
  }
  // 400（残高不足・本文が長い・自分への投げ銭など）、404（対象が消えた）、409（waiting・full）
  return { title: describeFailure(info), actions: ["retry", "back"] };
}

export function describeSignError(e: SignError): SignErrorView {
  switch (e.kind) {
    case "no_mpurse":
      return {
        title: "Mpurse が見つかりません",
        detail: "書き込みには Mpurse（ブラウザ拡張）が必要です。入れてからこのページを再読み込みしてください",
        actions: ["retry", "back"],
      };
    case "connect_failed":
      return {
        title: "Mpurse に接続できませんでした",
        detail: `Mpurse のロックを解除して、もう一度お試しください（${e.message}）`,
        actions: ["retry", "back"],
      };
    case "not_p2pkh":
      return {
        title: "このアドレスでは書き込めません",
        detail: `書き込みに使えるのは P2PKH のアドレス（メインネットは M、テストネットは m か n で始まるもの）だけです（${e.address}）`,
        actions: ["back"],
      };
    case "utxo_failed":
      return { title: "残高（UTXO）を取得できませんでした", detail: e.message, actions: ["retry", "back"] };
    case "no_utxo":
      return {
        title: "使える残高がありません",
        detail: "直前に送信した取引のお釣りは、使えるようになるまで少し時間がかかります。しばらく待ってからやり直してください",
        actions: ["retry", "back"],
      };
    case "build_failed":
      return buildFailed(e.failure);
    case "sign_rejected":
      return { title: "署名をキャンセルしました", detail: e.message, actions: ["retry", "back"] };
    case "broadcast_rejected":
      return { title: "送信できませんでした", detail: e.message, actions: ["retry", "back"] };
    case "broadcast_unknown":
      return {
        title: "送信できたか分かりません",
        detail: `${describeFailure(e.failure)}。「送り直す」で同じ取引をもう一度送れます（二重にはなりません）`,
        actions: ["rebroadcast", "back"],
      };
  }
}
