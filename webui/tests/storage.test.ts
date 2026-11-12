import { describe, expect, it } from "vitest";
import {
  createAppStorage, DEFAULT_TIP_PRESETS, isSignRequest, PENDING_TTL_MS, type PendingTx, type SignRequest,
} from "@/storage/app-storage";
import { createJsonStore, MemoryStorage } from "@/storage/storage";
import { normalizeSigned, normalizeUtxos, selectCandidates } from "@/mpurse/mpurse";

const T1 = "aa".repeat(32);
const T2 = "bb".repeat(32);
const T3 = "cc".repeat(32);

function make() {
  const local = new MemoryStorage();
  const session = new MemoryStorage();
  return { local, session, s: createAppStorage("de01", { local, session }) };
}

const req: SignRequest = {
  kind: "thread_post",
  params: { thread_id: 3_000_000, body: "こんにちは" },
  returnTo: "/thread/3000000",
  draftKey: "post.3000000",
  createdAt: 1_000_000,
  summary: "『雑談』への書き込み",
};

describe("JsonStore", () => {
  it("例外を投げるストレージでも動く", () => {
    const broken = {
      getItem() { throw new Error("denied"); },
      setItem() { throw new Error("quota"); },
      removeItem() { throw new Error("denied"); },
    } as unknown as Storage;
    const st = createJsonStore(broken, "p.");
    expect(st.set("a", 1)).toBe(false);
    expect(st.get("a", (v): v is number => typeof v === "number")).toBeNull();
    st.remove("a");
  });
  it("ストレージが無い", () => {
    const st = createJsonStore(null, "p.");
    expect(st.set("a", 1)).toBe(false);
  });
  it("形が合わない値・壊れた JSON は null", () => {
    const m = new MemoryStorage();
    m.setItem("p.a", "{broken");
    m.setItem("p.b", "\"str\"");
    const st = createJsonStore(m, "p.");
    const isNum = (v: unknown): v is number => typeof v === "number";
    expect(st.get("a", isNum)).toBeNull();
    expect(st.get("b", isNum)).toBeNull();
  });
});

describe("AppStorage", () => {
  it("prefix は bbs.<magic>.", () => {
    const { local, s } = make();
    s.tipPresets.set([100_000, 200_000, 300_000, 400_000]);
    expect(local.getItem("bbs.de01.tipPresets")).toBe("[100000,200000,300000,400000]");
  });
  it("投げ銭のプリセット：既定値・dust 未満は保存しない", () => {
    const { s } = make();
    expect(s.tipPresets.get()).toEqual([...DEFAULT_TIP_PRESETS]);
    expect(s.tipPresets.set([1, 2, 3, 4])).toBe(false);
    expect(s.tipPresets.set([78_000, 78_000, 78_000, 78_000])).toBe(true);
    expect(s.tipPresets.get()).toEqual([78_000, 78_000, 78_000, 78_000]);
    s.tipPresets.reset();
    expect(s.tipPresets.get()).toEqual([...DEFAULT_TIP_PRESETS]);
  });
  it("署名の依頼：10分で期限切れ", () => {
    const { s } = make();
    expect(s.signRequest.set(req)).toBe(true);
    expect(s.signRequest.get(1_000_000 + 60_000)).toEqual(req);
    expect(s.signRequest.get(1_000_000 + 11 * 60_000)).toBeNull();
    expect(s.signRequest.get(1_000_000)).toBeNull();            // 期限切れで消えている
  });
  it("署名の依頼の型ガード", () => {
    expect(isSignRequest(req)).toBe(true);
    expect(isSignRequest({ ...req, kind: "unknown" })).toBe(false);
    expect(isSignRequest({ ...req, params: { thread_id: "1", body: "x" } })).toBe(false);
    expect(isSignRequest({ ...req, kind: "thread_tipping" })).toBe(false);   // params が合わない
  });
  it("未承認Tx", () => {
    const { s } = make();
    const now = 1_700_000_000_000;
    const p: PendingTx = { txid: T1, kind: "thread_create", createdAt: now, sentHeight: 100, preview: "x" };
    s.pending.add(p, now);
    s.pending.add(p, now);                                       // 同じ txid は1つ
    s.pending.add({ ...p, txid: T2 }, now);
    expect(s.pending.list(now).map((x) => x.txid)).toEqual([T1, T2]);
    s.pending.remove(T1, now);
    expect(s.pending.list(now).map((x) => x.txid)).toEqual([T2]);
  });
  it("未承認Tx：24時間たった記録は、読み書きのときに捨てる", () => {
    const { local, s } = make();
    const t0 = 1_700_000_000_000;
    const base = { kind: "thread_create" as const, sentHeight: 100, preview: "x" };
    s.pending.add({ ...base, txid: T1, createdAt: t0 }, t0);
    s.pending.add({ ...base, txid: T2, createdAt: t0 + 60 * 60_000 }, t0 + 60 * 60_000);
    expect(s.pending.list(t0 + PENDING_TTL_MS - 1).map((x) => x.txid)).toEqual([T1, T2]);   // まだ期限内

    // ちょうど24時間で T1 だけ期限切れ。読んだときに保存し直して消える
    expect(s.pending.list(t0 + PENDING_TTL_MS).map((x) => x.txid)).toEqual([T2]);
    expect(JSON.parse(local.getItem("bbs.de01.pending") ?? "[]")).toHaveLength(1);

    // 書くとき（add・remove）も期限切れを捨てる
    s.pending.add({ ...base, txid: T3, createdAt: t0 + PENDING_TTL_MS }, t0 + PENDING_TTL_MS + 2 * 60 * 60_000);
    expect(s.pending.list(t0 + PENDING_TTL_MS + 2 * 60 * 60_000).map((x) => x.txid)).toEqual([T3]);
    s.pending.remove(T3, t0 + 3 * PENDING_TTL_MS);
    expect(s.pending.list(t0 + 3 * PENDING_TTL_MS)).toEqual([]);
  });
  it("未承認Tx：以前の版が記録した書き込み・投げ銭なども、期限で消える", () => {
    const { local, s } = make();
    const t0 = 1_700_000_000_000;
    const old: PendingTx[] = [
      { txid: T1, kind: "thread_post", createdAt: t0, sentHeight: 1, threadId: 5, preview: "こんにちは" },
      { txid: T2, kind: "thread_tipping", createdAt: t0, sentHeight: 1, threadId: 5, targetStxid: "aaaaaaaa", amount: 78_000, preview: "0.00078 MONA" },
      { txid: T3, kind: "profile_meta", createdAt: t0, sentHeight: 1, preview: "name" },
    ];
    local.setItem("bbs.de01.pending", JSON.stringify(old));
    expect(s.pending.list(t0 + 1000)).toHaveLength(3);
    expect(s.pending.list(t0 + PENDING_TTL_MS)).toEqual([]);
    expect(local.getItem("bbs.de01.pending")).toBe("[]");
  });
  it("下書き：空文字なら消す", () => {
    const { session, s } = make();
    s.drafts.set("post.1", "書きかけ");
    expect(s.drafts.get("post.1")).toBe("書きかけ");
    s.drafts.set("post.1", "");
    expect(session.getItem("bbs.de01.drafts.post.1")).toBeNull();
  });
  it("使用済みの outpoint：30分で忘れる", () => {
    const { s } = make();
    s.spent.add([`${T1}:0`], 0);
    s.spent.add([`${T2}:1`], 20 * 60_000);
    expect([...s.spent.active(25 * 60_000)].sort()).toEqual([`${T1}:0`, `${T2}:1`]);
    expect([...s.spent.active(31 * 60_000)]).toEqual([`${T2}:1`]);
  });
});

describe("Mpurse の UTXO", () => {
  it("value（wat）と amount（MONA）が一致する形", () => {
    expect(normalizeUtxos([{ txid: T1.toUpperCase(), vout: 1, value: 78_000, amount: 0.00078, confirmations: 3 }]))
      .toEqual([{ txid: T1, vout: 1, value: 78_000 }]);
  });
  it("amount だけ・文字列の amount・tx_hash", () => {
    expect(normalizeUtxos([{ tx_hash: T1, vout: 0, amount: 1.5 }])).toEqual([{ txid: T1, vout: 0, value: 150_000_000 }]);
    expect(normalizeUtxos({ result: [{ txid: T1, vout: 0, amount: "0.1" }] })).toEqual([{ txid: T1, vout: 0, value: 10_000_000 }]);
  });
  it("value と amount が食い違えば例外（単位を取り違えたまま送らない）", () => {
    expect(() => normalizeUtxos([{ txid: T1, vout: 0, value: 1, amount: 1 }])).toThrow();
  });
  it("形が違えば例外", () => {
    expect(() => normalizeUtxos("x")).toThrow();
    expect(() => normalizeUtxos([{ txid: "zz", vout: 0, value: 1 }])).toThrow();
    expect(() => normalizeUtxos([{ txid: T1, vout: -1, value: 1 }])).toThrow();
    expect(() => normalizeUtxos([{ txid: T1, vout: 0 }])).toThrow();
  });
  it("候補：使用済み・重複・0 を除き、金額の大きい順に最大 N 件", () => {
    const utxos = [
      { txid: T1, vout: 0, value: 100 },
      { txid: T1, vout: 1, value: 300 },
      { txid: T1, vout: 1, value: 300 },
      { txid: T2, vout: 0, value: 200 },
      { txid: T2, vout: 1, value: 0 },
    ];
    expect(selectCandidates(utxos, new Set([`${T2}:0`]))).toEqual([
      { txid: T1, vout: 1, value: 300 },
      { txid: T1, vout: 0, value: 100 },
    ]);
    expect(selectCandidates(utxos, new Set(), 1)).toEqual([{ txid: T1, vout: 1, value: 300 }]);
  });
  it("署名結果", () => {
    expect(normalizeSigned("ABCD")).toBe("abcd");
    expect(normalizeSigned({ hex: "abcd" })).toBe("abcd");
    expect(() => normalizeSigned("xyz")).toThrow();
    expect(() => normalizeSigned(undefined)).toThrow();
  });
});
