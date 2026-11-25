// 署名フロー（src/sign/flow.ts）を、Mpurse と API の偽物で確かめる
import { describe, expect, it } from "vitest";
import { ApiFailure, type ApiFailureInfo } from "@/api/client";
import type { BuildResponse, Utxo } from "@/api/types";
import { computeTxid } from "@/lib/tx";
import type { MpurseApi } from "@/mpurse/mpurse";
import { retryBroadcast, runSign, type SignDeps, type SignPhase } from "@/sign/flow";
import type { SignRequest } from "@/storage/app-storage";

const ADDR = "mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA";
// 入力2つ（aa11…:0, bb22…:300）の未署名Tx（tests/lib.test.ts と同じ）
const UNSIGNED =
  "010000000211111111111111111111111111111111111111111111111111111111111111aa000000001900000000000000000000000000000000000000000000000000ffffffff22222222222222222222222222222222222222222222222222222222222222bb2c01000000ffffffff01a086010000000000036a010000000000";
const IN1 = "aa11111111111111111111111111111111111111111111111111111111111111:0";
const IN2 = "bb22222222222222222222222222222222222222222222222222222222222222:300";
const SIGNED = "0100deadbeef";
const TXID = "ab".repeat(32);

const req: SignRequest = {
  kind: "thread_post",
  params: { thread_id: 3_000_000, body: "こんにちは" },
  returnTo: "/thread/3000000",
  createdAt: 0,
  summary: "書き込み",
};

const buildRes: BuildResponse = {
  unsigned_tx: UNSIGNED, data_size: 26, fee: 300_000, dust_total: 0, tip_amount: 0, total_cost: 300_000, change: 1_000_000, inputs_used: 2, fee_by_kb: 1_000_000,
};

const httpFail = (status: number, message: string) => new ApiFailure({ kind: "http", status, message });

interface Setup {
  address?: string;
  utxos?: () => unknown;
  sign?: (tx: string) => Promise<string>;
  build?: () => Promise<BuildResponse>;
  broadcast?: (n: number) => Promise<{ txid: string }>;
  noMpurse?: boolean;
}

function setup(o: Setup = {}) {
  const phases: SignPhase["phase"][] = [];
  const spent = new Set<string>();
  const builds: Array<{ address: string; utxos: Utxo[]; thread_id?: number; body?: string }> = [];
  const signed: string[] = [];
  let bcast = 0;
  const mpurse: MpurseApi = {
    getAddress: () => Promise.resolve(o.address ?? ADDR),
    signRawTransaction: (tx) => {
      signed.push(tx);
      return o.sign ? o.sign(tx) : Promise.resolve(SIGNED);
    },
    counterParty: () =>
      Promise.resolve(o.utxos ? o.utxos() : [
        { txid: "aa11111111111111111111111111111111111111111111111111111111111111", vout: 0, value: 1_000_000 },
        { txid: "bb22222222222222222222222222222222222222222222222222222222222222", vout: 300, value: 500_000 },
        { txid: "cc".repeat(32), vout: 2, value: 200_000 },
      ]),
    updateEmitter: { on: () => undefined },
  };
  const deps: SignDeps = {
    api: {
      build: ((_kind: string, r: { address: string; utxos: Utxo[] }) => {
        builds.push(r);
        return o.build ? o.build() : Promise.resolve(buildRes);
      }) as SignDeps["api"]["build"],
      broadcast: () => {
        bcast++;
        return o.broadcast ? o.broadcast(bcast) : Promise.resolve({ txid: TXID });
      },
    },
    mpurse: o.noMpurse ? null : mpurse,
    network: "test",
    spent: { active: () => new Set(spent), add: (xs) => xs.forEach((x) => spent.add(x)) },
    onPhase: (p) => phases.push(p.phase),
    slowSignMs: 20,
  };
  return { deps, phases, spent, builds, signed, broadcasts: () => bcast };
}

describe("runSign", () => {
  it("成功：build に本文とアドレスと候補を渡し、使った入力を記録する", async () => {
    const t = setup();
    const r = await runSign(req, t.deps);
    expect(r).toEqual({ ok: true, txid: TXID, build: buildRes, address: ADDR, alreadySent: false });
    expect(t.phases).toEqual(["connect", "utxo", "build", "sign", "broadcast"]);
    expect(t.builds[0]).toMatchObject({ address: ADDR, thread_id: 3_000_000, body: "こんにちは" });
    expect(t.builds[0]?.utxos.map((u) => u.value)).toEqual([1_000_000, 500_000, 200_000]);
    expect(t.signed).toEqual([UNSIGNED]);
    expect([...t.spent].sort()).toEqual([IN1, IN2]);
  });

  it("使用済みの outpoint は候補から外す", async () => {
    const t = setup();
    t.spent.add(IN1);
    await runSign(req, t.deps);
    expect(t.builds[0]?.utxos.map((u) => u.value)).toEqual([500_000, 200_000]);
  });

  it("Mpurse が無い・接続を拒否・P2PKH でない", async () => {
    expect(await runSign(req, setup({ noMpurse: true }).deps)).toEqual({ ok: false, error: { kind: "no_mpurse" } });
    const t = setup();
    t.deps.mpurse = { ...t.deps.mpurse!, getAddress: () => Promise.reject(new Error("locked")) };
    expect(await runSign(req, t.deps)).toEqual({ ok: false, error: { kind: "connect_failed", message: "locked" } });
    const p2sh = "2N8hwP1WmJrFF5QWABn38y63uYLhnJYJYTF";
    expect(await runSign(req, setup({ address: p2sh }).deps)).toEqual({ ok: false, error: { kind: "not_p2pkh", address: p2sh } });
  });

  it("UTXO が無い・形が読めない", async () => {
    expect(await runSign(req, setup({ utxos: () => [] }).deps)).toEqual({ ok: false, error: { kind: "no_utxo" } });
    const r = await runSign(req, setup({ utxos: () => "?" }).deps);
    expect(r.ok === false && r.error.kind).toBe("utxo_failed");
  });

  it("build の失敗（409 など）はそのまま返し、署名しない", async () => {
    const t = setup({ build: () => Promise.reject(httpFail(409, "このスレッドは1000件に達しました")) });
    const r = await runSign(req, t.deps);
    expect(r).toEqual({ ok: false, error: { kind: "build_failed", failure: { kind: "http", status: 409, message: "このスレッドは1000件に達しました" } } });
    expect(t.signed).toHaveLength(0);
  });

  it("署名の拒否", async () => {
    const t = setup({ sign: () => Promise.reject(new Error("User rejected")) });
    const r = await runSign(req, t.deps);
    expect(r).toEqual({ ok: false, error: { kind: "sign_rejected", message: "User rejected" } });
    expect(t.broadcasts()).toBe(0);
  });

  it("署名が遅いときは sign_slow を知らせて待ち続ける", async () => {
    const t = setup({ sign: () => new Promise((res) => setTimeout(() => res(SIGNED), 60)) });
    const r = await runSign(req, t.deps);
    expect(r.ok).toBe(true);
    expect(t.phases).toEqual(["connect", "utxo", "build", "sign", "sign_slow", "broadcast"]);
  });

  it("入力が使用済み：組み直して、もう一度署名を依頼する（1回だけ）", async () => {
    const t = setup({
      broadcast: (n) => n === 1
        ? Promise.reject(httpFail(400, "ノードが拒否しました: bad-txns-inputs-missingorspent"))
        : Promise.resolve({ txid: TXID }),
    });
    const r = await runSign(req, t.deps);
    expect(r.ok).toBe(true);
    expect(t.signed).toHaveLength(2);
    expect(t.phases).toEqual(["connect", "utxo", "build", "sign", "broadcast", "utxo", "build", "sign", "broadcast"]);
    // 2回目の build には、1回目の入力を除いた候補を渡す
    expect(t.builds[1]?.utxos.map((u) => u.value)).toEqual([200_000]);
  });

  it("入力が2回続けて使用済みならあきらめる", async () => {
    const t = setup({ broadcast: () => Promise.reject(httpFail(400, "ノードが拒否しました: txn-mempool-conflict")) });
    const r = await runSign(req, t.deps);
    expect(r.ok === false && r.error.kind).toBe("broadcast_rejected");
    expect(t.signed).toHaveLength(2);
  });

  it("既に送信済みなら成功（txid は署名済み Tx から計算）", async () => {
    const t = setup({ broadcast: () => Promise.reject(httpFail(400, "ノードが拒否しました: txn-already-in-mempool")) });
    const r = await runSign(req, t.deps);
    expect(r).toEqual({ ok: true, txid: await computeTxid(SIGNED), build: buildRes, address: ADDR, alreadySent: true });
  });

  it("その他の拒否はそのまま表示", async () => {
    const t = setup({ broadcast: () => Promise.reject(httpFail(400, "ノードが拒否しました: min relay fee not met")) });
    expect(await runSign(req, t.deps)).toEqual({ ok: false, error: { kind: "broadcast_rejected", message: "ノードが拒否しました: min relay fee not met" } });
  });

  it("送れたか分からない（503・ネットワーク）なら署名済み Tx を返し、再試行できる", async () => {
    const unknown: ApiFailureInfo = { kind: "network", timedOut: true };
    const t = setup({ broadcast: (n) => n === 1 ? Promise.reject(new ApiFailure(unknown)) : Promise.resolve({ txid: TXID }) });
    const r = await runSign(req, t.deps);
    expect(r).toEqual({ ok: false, error: { kind: "broadcast_unknown", failure: unknown, signedTx: SIGNED, build: buildRes, address: ADDR } });
    expect(t.spent.size).toBe(0);
    const again = await retryBroadcast(SIGNED, buildRes, ADDR, t.deps);
    expect(again).toEqual({ ok: true, txid: TXID, build: buildRes, address: ADDR, alreadySent: false });
    expect(t.signed).toHaveLength(1);           // 再署名はしない
  });
});
