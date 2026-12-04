// 送った Tx のお釣り（未承認）を次の書き込みに使う（層E の E2 2-5b）
//   Mpurse の get_unspent_txouts は未承認の UTXO を返さないので、UTXO が1つしか無いと、
//   1件目のお釣りが承認されるまで2件目が「使える残高がありません」になっていた
import { describe, expect, it } from "vitest";
import type { BuildResponse, Utxo } from "@/api/types";
import { changeOutputs, decodeTx } from "@/lib/tx";
import type { MpurseApi } from "@/mpurse/mpurse";
import { runSign, type SignDeps } from "@/sign/flow";
import { createAppStorage, type SignRequest } from "@/storage/app-storage";
import { MemoryStorage } from "@/storage/storage";

const ADDR = "mpdrHNnuJUcovACUb3r4Qt7HxftqKSLeYA";
const P2PKH = "76a914111111111111111111111111111111111111111188ac";      // 送信元（仮の scriptSig）
const OTHER = "76a914222222222222222222222222222222222222222288ac";      // 投げ銭の宛先など
// 入力1つ（cc…:2、scriptSig は送信元の scriptPubKey）、出力 OP_RETURN・他人へ 78,000・お釣り 1,234,567
const UNSIGNED =
  "0100000001" + "cc".repeat(32) + "02000000" + "19" + P2PKH + "ffffffff" + "03" +
  "0000000000000000" + "076a0568656c6c6f" +
  "b030010000000000" + "19" + OTHER +
  "87d6120000000000" + "19" + P2PKH +
  "00000000";
const IN = `${"cc".repeat(32)}:2`;
const TXID1 = "ab".repeat(32);
const TXID2 = "cd".repeat(32);

describe("decodeTx・changeOutputs", () => {
  it("入力の scriptSig と出力の金額・scriptPubKey", () => {
    const tx = decodeTx(UNSIGNED);
    expect(tx.inputs).toEqual([{ txid: "cc".repeat(32), vout: 2, scriptSig: P2PKH }]);
    expect(tx.outputs).toEqual([
      { value: 0, script: "6a0568656c6c6f" },
      { value: 78_000, script: OTHER },
      { value: 1_234_567, script: P2PKH },
    ]);
  });
  it("お釣り＝送信元と同じ scriptPubKey の出力（投げ銭の宛先は含めない）", () => {
    expect(changeOutputs(UNSIGNED, TXID1)).toEqual([{ txid: TXID1, vout: 2, value: 1_234_567 }]);
  });
  it("scriptSig が空（署名済みの形など）なら何も返さない", () => {
    const noSig = UNSIGNED.replace("19" + P2PKH + "ffffffff", "00ffffffff");
    expect(changeOutputs(noSig, TXID1)).toEqual([]);
  });
  it("壊れた Tx は例外", () => {
    expect(() => decodeTx(UNSIGNED.slice(0, 100))).toThrow();
  });
});

describe("AppStorage.change", () => {
  it("アドレスごと・30分で期限切れ・同じ outpoint は1つ", () => {
    const s = createAppStorage("de01", { local: new MemoryStorage(), session: new MemoryStorage() });
    const u: Utxo = { txid: TXID1, vout: 2, value: 1_234_567 };
    s.change.add(ADDR, [u], 1_000);
    s.change.add(ADDR, [u], 2_000);
    expect(s.change.active(ADDR, 3_000)).toEqual([u]);
    expect(s.change.active("n4Voo2UWEgt4CRspg2J2pAhkC1YHY7hfiA", 3_000)).toEqual([]);
    expect(s.change.active(ADDR, 2_000 + 30 * 60 * 1000)).toEqual([]);
  });
});

describe("runSign：UTXO が1つだけのアドレスで続けて書き込む", () => {
  const req: SignRequest = {
    kind: "thread_post", params: { thread_id: 3_000_000, body: "連続" }, returnTo: "/", createdAt: 0, summary: "書き込み",
  };
  const build1: BuildResponse = {
    unsigned_tx: UNSIGNED, data_size: 11, fee: 219_000, dust_total: 0, tip_amount: 0, total_cost: 219_000, change: 1_000_000, inputs_used: 1, fee_by_kb: 1_000_000,
  };

  function setup() {
    const st = createAppStorage("de01", { local: new MemoryStorage(), session: new MemoryStorage() });
    const builds: Utxo[][] = [];
    let n = 0;
    const mpurse: MpurseApi = {
      getAddress: () => Promise.resolve(ADDR),
      signRawTransaction: () => Promise.resolve("0100"),
      // Mpurse は承認済みの UTXO だけを返す（1件目の送信後も、使用済みの cc…:2 を返し続ける）
      counterParty: () => Promise.resolve([{ txid: "cc".repeat(32), vout: 2, value: 1_500_000, confirmations: 3, coinbase: 0 }]),
      updateEmitter: { on: () => undefined },
    };
    const deps: SignDeps = {
      api: {
        build: ((_k: string, r: { utxos: Utxo[] }) => {
          builds.push(r.utxos);
          return Promise.resolve(build1);
        }) as SignDeps["api"]["build"],
        broadcast: () => Promise.resolve({ txid: ++n === 1 ? TXID1 : TXID2 }),
      },
      mpurse, network: "test", spent: st.spent, change: st.change,
    };
    return { st, deps, builds };
  }

  it("2件目は1件目のお釣りを使う", async () => {
    const t = setup();
    expect((await runSign(req, t.deps)).ok).toBe(true);
    expect(t.builds[0]).toEqual([{ txid: "cc".repeat(32), vout: 2, value: 1_500_000 }]);
    expect([...t.st.spent.active()]).toEqual([IN]);
    expect(t.st.change.active(ADDR)).toEqual([{ txid: TXID1, vout: 2, value: 1_234_567 }]);

    expect((await runSign(req, t.deps)).ok).toBe(true);
    expect(t.builds[1]).toEqual([{ txid: TXID1, vout: 2, value: 1_234_567 }]);
  });

  it("お釣りを記録しない（change が無い）と、2件目は使える残高が無い", async () => {
    const t = setup();
    delete t.deps.change;
    await runSign(req, t.deps);
    expect(await runSign(req, t.deps)).toEqual({ ok: false, error: { kind: "no_utxo" } });
  });
});
