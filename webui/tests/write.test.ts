// 書き込み画面の裏の処理（lib/sign-request・sign-errors・forms）
import { describe, expect, it } from "vitest";
import {
  entriesRecord, formFrom, insertQuote, parseDraftForm, parsePresets, profileChanges, threadMetaChanges,
} from "@/lib/forms";
import { PROFILE_KEYS } from "@/lib/limits";
import { describeSignError } from "@/lib/sign-errors";
import {
  draftKeys, pendingOf, postRequest, profileRequest, successMessage, threadCreateRequest, threadMetaRequest, tipRequest,
} from "@/lib/sign-request";
import { isPendingTx, isSignRequest } from "@/storage/app-storage";
import type { ThreadCreateState, ThreadCreateStatus } from "@/api/types";
import { UNKNOWN_GIVE_UP_MS, pendingThreadCreates, threadCreateOutcome } from "@/lib/thread-create-watch";

const NOW = 1_700_000_000_000;
const TXID = "49fcf731" + "0".repeat(56);

describe("sign-request", () => {
  it("書き込み", () => {
    const r = postRequest(3_000_000, "雑談", "こんにちは", NOW);
    expect(r).toEqual({
      kind: "thread_post", params: { thread_id: 3_000_000, body: "こんにちは" }, returnTo: "/thread/3000000",
      draftKey: "post.3000000", createdAt: NOW, summary: "『雑談』への書き込み",
    });
    expect(isSignRequest(r)).toBe(true);
  });
  it("投げ銭：戻り先は対象のレス", () => {
    const r = tipRequest(5, "t", { stxid: "aaaaaaaa", txid: "aaaaaaaa" + "bb".repeat(28), no: 12 }, 100_000, NOW);
    expect(r.returnTo).toBe("/thread/5#s-aaaaaaaa");
    expect(r.summary).toBe("『t』の 12 番のレスへの投げ銭（0.001 MONA）");
    expect(r.draftKey).toBeUndefined();
    expect(r.params).toMatchObject({ target_stxid: "aaaaaaaa", target_txid: "aaaaaaaa" + "bb".repeat(28) });
    expect(isSignRequest(r)).toBe(true);
    // target_txid の無い依頼（v0.53 より前に保存されたもの）は型ガードで弾く
    expect(isSignRequest({ ...r, params: { thread_id: 5, target_stxid: "aaaaaaaa", amount: 100_000 } })).toBe(false);
  });
  it("その他の種別も型ガードを通る", () => {
    for (const r of [
      threadCreateRequest("t", "d", NOW),
      threadMetaRequest(5, "t", { tags: "a,b" }, NOW),
      profileRequest("mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA", { name: "yang" }, NOW),
    ]) expect(isSignRequest(r)).toBe(true);
    expect(profileRequest("mX", {}, NOW).returnTo).toBe("/user/mX");
    expect(draftKeys.threadEdit(7)).toBe("thread_edit.7");
  });
  it("送信後の記録", () => {
    const p = pendingOf(postRequest(5, "t", "a\nb" + "あ".repeat(50), NOW), TXID, 100, NOW);
    expect(p).toMatchObject({ txid: TXID, kind: "thread_post", threadId: 5, sentHeight: 100 });
    expect(Array.from(p.preview)).toHaveLength(41);         // 40文字＋…
    expect(p.preview.startsWith("a b")).toBe(true);
    expect(isPendingTx(p)).toBe(true);
    const t = pendingOf(tipRequest(5, "t", { stxid: "aaaaaaaa", txid: "aa".repeat(32), no: 1 }, 78_000, NOW), TXID, 100, NOW);
    expect(t).toMatchObject({ threadId: 5, targetStxid: "aaaaaaaa", amount: 78_000, preview: "0.00078 MONA" });
    expect(pendingOf(profileRequest("m", { name: "x", bio: "" }, NOW), TXID, 1, NOW).preview).toBe("name, bio");
  });
  it("お知らせ", () => {
    expect(successMessage("thread_post", TXID, false)).toContain("書き込みを送信しました（txid 49fcf731…）");
    expect(successMessage("thread_tipping", TXID, true)).toContain("投げ銭は送信済みでした");
  });
});

describe("sign-errors", () => {
  it("Mpurse・残高・署名", () => {
    expect(describeSignError({ kind: "no_mpurse" }).actions).toEqual(["retry", "back"]);
    expect(describeSignError({ kind: "not_p2pkh", address: "x" }).actions).toEqual(["back"]);
    expect(describeSignError({ kind: "sign_rejected", message: "User rejected" }).title).toBe("署名をキャンセルしました");
  });
  it("build の失敗", () => {
    expect(describeSignError({ kind: "build_failed", failure: { kind: "http", status: 503, message: "indexer が同期中" } }))
      .toMatchObject({ title: "サーバーが同期中か停止中です", actions: ["retry", "back"] });
    expect(describeSignError({ kind: "build_failed", failure: { kind: "http", status: 400, message: "残高が足りません" } }).title)
      .toBe("残高が足りません");
    expect(describeSignError({
      kind: "build_failed", failure: { kind: "http", status: 409, message: "スレッドの説明などを変更できるのは、スレッドの作成者だけです" },
    }).detail).toContain("作ったアドレス");
    expect(describeSignError({
      kind: "build_failed", failure: { kind: "http", status: 422, message: "m", fields: [{ loc: "body.address", msg: "m" }] },
    })).toMatchObject({ title: "入力に問題があります", actions: ["back"] });
  });
  it("送れたか分からないときは送り直せる", () => {
    const v = describeSignError({
      kind: "broadcast_unknown", failure: { kind: "network", timedOut: true }, signedTx: "00",
      build: { unsigned_tx: "", data_size: 0, fee: 0, dust_total: 0, tip_amount: 0, total_cost: 0, change: 1_000_000, inputs_used: 1, fee_by_kb: 1_000_000 },
      address: "m",
    });
    expect(v.actions).toEqual(["rebroadcast", "back"]);
  });
});

describe("forms", () => {
  it("プロフィール：変わった key だけ・空は削除", () => {
    const original = { name: "yang", bio: "よろしく", url1: "https://x.com/a" };
    const form = { ...formFrom(PROFILE_KEYS, original) };
    expect(form).toEqual({ name: "yang", bio: "よろしく", icon: "", url1: "https://x.com/a", url2: "" });
    expect(profileChanges(original, form)).toEqual({ entries: {}, errors: {}, count: 0 });
    const c = profileChanges(original, { ...form, name: "ヤン", bio: "", icon: " 🐈 " });
    expect(c).toEqual({ entries: { name: "ヤン", bio: "", icon: "🐈" }, errors: {}, count: 3 });
    expect(entriesRecord(c)).toEqual({ name: "ヤン", bio: "", icon: "🐈" });
  });
  it("プロフィール：変えた項目だけ検査する", () => {
    const original = { name: "とても長い名前がチェーンに書かれている例です" };   // 規則外の値
    const form = formFrom(PROFILE_KEYS, original);
    expect(profileChanges(original, { ...form, bio: "x" })).toEqual({ entries: { bio: "x" }, errors: {}, count: 1 });
    const bad = profileChanges({}, { ...formFrom(PROFILE_KEYS, {}), url1: "javascript:alert(1)", icon: "あ" });
    expect(Object.keys(bad.errors).sort()).toEqual(["icon", "url1"]);
    expect(bad.count).toBe(0);
  });
  it("正規化して元と同じなら送らない", () => {
    expect(profileChanges({ icon: "🐈" }, { ...formFrom(PROFILE_KEYS, {}), icon: " 🐈 " }).count).toBe(0);
    expect(threadMetaChanges({ tags: "a,b" }, { description: "", tags: " a , b " }).count).toBe(0);
  });
  it("スレッドの説明・タグ", () => {
    const c = threadMetaChanges({ description: "旧", tags: "a" }, { description: "新\r\n説明", tags: "a, b" });
    expect(c.entries).toEqual({ description: "新\n説明", tags: "a,b" });
    expect(threadMetaChanges({}, { description: "", tags: "a,a" }).errors.tags).toContain("重複");
    expect(threadMetaChanges({ tags: "a" }, { description: "", tags: "" }).entries).toEqual({ tags: "" });
  });
  it("下書きの JSON", () => {
    expect(parseDraftForm(["a", "b"], JSON.stringify({ a: "1", b: "2", c: 3 }))).toEqual({ a: "1", b: "2" });
    expect(parseDraftForm(["a", "b"], JSON.stringify({ a: "1" }))).toBeNull();
    expect(parseDraftForm(["a"], "{")).toBeNull();
    expect(parseDraftForm(["a"], null)).toBeNull();
  });
  it("引用の挿入", () => {
    expect(insertQuote("", 0, 0, "aaaaaaaa")).toEqual({ text: ">>aaaaaaaa\n", cursor: 11 });
    expect(insertQuote("こんにちは", 5, 5, "aaaaaaaa")).toEqual({ text: "こんにちは\n>>aaaaaaaa\n", cursor: 17 });
    expect(insertQuote("一行目\n", 4, 4, "aaaaaaaa")).toEqual({ text: "一行目\n>>aaaaaaaa\n", cursor: 15 });
    expect(insertQuote("abXYcd", 2, 4, "aaaaaaaa").text).toBe("ab\n>>aaaaaaaa\ncd");   // 選択範囲を置き換える
    expect(insertQuote("ab", 99, 99, "aaaaaaaa").text).toBe("ab\n>>aaaaaaaa\n");
  });
  it("投げ銭のプリセット", () => {
    expect(parsePresets(["0.001", "0.01", "0.1", "1"])).toEqual({ ok: true, values: [100_000, 1_000_000, 10_000_000, 100_000_000] });
    const r = parsePresets(["0.001", "0.0001", "x", "1"]);
    expect(r.ok).toBe(false);
    if (!r.ok) expect(r.errors.map((e) => e !== null)).toEqual([false, true, true, false]);
  });
});

describe("スレッド作成の結果（thread-create-watch）", () => {
  const sent = pendingOf(threadCreateRequest("雑談", "", NOW), TXID, 100, NOW);
  const status = (s: ThreadCreateState): ThreadCreateStatus =>
    ({ txid: TXID, status: s, thread_id: s === "created" ? 224_000_000 : null, height: null });

  it("見る対象はスレッド作成だけ", () => {
    const post = pendingOf(postRequest(5, "t", "x", NOW), "aa".repeat(32), 100, NOW);
    expect(pendingThreadCreates([post, sent])).toEqual([sent]);
  });
  it("作成された・上限で無効・それ以外で無効は、知らせて記録を消す", () => {
    expect(threadCreateOutcome(sent, status("created"), NOW)).toEqual({
      notice: { text: "スレッド『雑談』を作成しました。スレッド一覧に表示されます", level: "info" }, remove: true,
    });
    const full = threadCreateOutcome(sent, status("block_full"), NOW);
    expect(full.remove).toBe(true);
    expect(full.notice?.level).toBe("warn");
    expect(full.notice?.text).toContain("同じブロックで先に作成されたスレッドが上限（64件）に達していたため、無効になりました");
    expect(threadCreateOutcome(sent, status("invalid"), NOW)).toMatchObject({ remove: true, notice: { level: "warn" } });
  });
  it("未承認・ノードに無い（しばらくの間）は待つ", () => {
    expect(threadCreateOutcome(sent, status("pending"), NOW + 10 * UNKNOWN_GIVE_UP_MS))
      .toEqual({ notice: null, remove: false });
    expect(threadCreateOutcome(sent, status("unknown"), NOW + UNKNOWN_GIVE_UP_MS - 1))
      .toEqual({ notice: null, remove: false });
    const gaveUp = threadCreateOutcome(sent, status("unknown"), NOW + UNKNOWN_GIVE_UP_MS);
    expect(gaveUp.remove).toBe(true);
    expect(gaveUp.notice?.text).toContain("ノードに見つかりません");
  });
});
