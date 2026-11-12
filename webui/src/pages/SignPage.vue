<script setup lang="ts">
// 署名・送信 /sign（WEBUI.md 5章）。すべての書き込みの共通処理。
// 入力画面が sessionStorage に入れた依頼（signRequest）を読み、開いた直後に
// Mpurse の接続 → UTXO の取得 → TX組み立て → 署名 → 送信 を行う（Mpurse は約30秒で接続が切れるため）。
// 中身の流れは sign/flow.ts。このページは状態を表示し、結果に応じて後始末と画面移動をする。
import { computed, onMounted, ref, shallowRef } from "vue";
import { useRouter } from "vue-router";
import { api } from "@/api/client";
import type { BuildResponse } from "@/api/types";
import CostTable from "@/components/CostTable.vue";
import { ensureAppStorage } from "@/composables/useAppStorage";
import { setFlash } from "@/composables/useFlash";
import { useInfo } from "@/composables/useInfo";
import { useMpurse } from "@/composables/useMpurse";
import { describeSignError, type SignAction } from "@/lib/sign-errors";
import { pendingOf, shouldRecordPending, successMessage } from "@/lib/sign-request";
import { waitForMpurse } from "@/mpurse/mpurse";
import { retryBroadcast, runSign, type SignDeps, type SignError, type SignPhase, type SignResult } from "@/sign/flow";
import type { AppStorage, SignRequest } from "@/storage/app-storage";

const router = useRouter();
const { info } = useInfo();
const mpurse = useMpurse();

const request = shallowRef<SignRequest | null>(null);
const phase = shallowRef<SignPhase | null>(null);
const build = shallowRef<BuildResponse | null>(null);
const signError = shallowRef<SignError | null>(null);
const fatal = ref<string | null>(null);      // 依頼が無い・サーバーに接続できない
const running = ref(false);
let storage: AppStorage | null = null;

const errorView = computed(() => (signError.value === null ? null : describeSignError(signError.value)));

const phaseText = computed(() => {
  const p = phase.value;
  if (p === null) return "準備しています";
  switch (p.phase) {
    case "connect":
      return "Mpurse に接続しています（接続の許可を求められたら許可してください）";
    case "utxo":
      return "残高（UTXO）を取得しています";
    case "build":
      return "取引を組み立てています";
    case "sign":
      return p.resign
        ? "使おうとした残高が使用済みだったため、組み直しました。Mpurse でもう一度承認してください"
        : "Mpurse の確認画面で内容を確かめて、承認してください";
    case "sign_slow":
      return "Mpurse の応答がありません。接続が切れた可能性があります。しばらく待っても進まなければ、このページを再読み込みしてください（最初からやり直せます）";
    case "broadcast":
      return "送信しています";
  }
});

function deps(network: "main" | "test", st: AppStorage): SignDeps {
  return {
    api,
    mpurse: null,          // run() で差し替える
    network,
    spent: st.spent,
    change: st.change,     // 送った Tx のお釣り（未承認）を次の書き込みに使う
    onPhase: (p) => {
      phase.value = p;
      if (p.phase === "sign" || p.phase === "broadcast") build.value = p.build;
    },
  };
}

async function finish(r: SignResult): Promise<void> {
  const req = request.value;
  if (!r.ok) {
    signError.value = r.error;
    return;
  }
  if (req === null || storage === null) return;
  // 結果を確かめて知らせる必要がある種別（スレッド作成）だけ記録する
  if (shouldRecordPending(req.kind)) {
    storage.pending.add(pendingOf(req, r.txid, info.value?.height ?? 0, Date.now()));
  }
  storage.signRequest.clear();
  if (req.draftKey !== undefined) storage.drafts.remove(req.draftKey);
  await mpurse.setAddress(r.address);
  setFlash(successMessage(req.kind, r.txid, r.alreadySent));
  await router.replace(req.returnTo);
}

async function run(): Promise<void> {
  if (running.value) return;
  running.value = true;
  signError.value = null;
  fatal.value = null;
  phase.value = null;
  build.value = null;
  try {
    storage = await ensureAppStorage();
    const network = info.value?.network;
    if (storage === null || network === undefined) {
      fatal.value = "サーバーに接続できません。しばらくしてから再読み込みしてください";
      return;
    }
    const req = storage.signRequest.get();
    if (req === null) {
      fatal.value = "送信する内容がありません（送信済みか、時間がたって取り消されました）";
      return;
    }
    request.value = req;
    const d = deps(network, storage);
    d.mpurse = await waitForMpurse(1500);
    await finish(await runSign(req, d));
  } finally {
    running.value = false;
  }
}

async function rebroadcast(): Promise<void> {
  const e = signError.value;
  const network = info.value?.network;
  if (e === null || e.kind !== "broadcast_unknown" || storage === null || network === undefined || running.value) return;
  running.value = true;
  signError.value = null;
  try {
    await finish(await retryBroadcast(e.signedTx, e.build, e.address, deps(network, storage)));
  } finally {
    running.value = false;
  }
}

function back(): void {
  const to = request.value?.returnTo ?? "/";
  storage?.signRequest.clear();         // 下書きは残る
  void router.replace(to);
}

function onAction(a: SignAction): void {
  if (a === "retry") void run();
  else if (a === "rebroadcast") void rebroadcast();
  else back();
}

const ACTION_LABELS: Record<SignAction, string> = {
  retry: "最初からやり直す",
  rebroadcast: "送り直す",
  back: "入力に戻る",
};

onMounted(() => void run());
</script>

<template>
  <h1>署名と送信</h1>

  <div v-if="fatal !== null" class="box">
    <p>{{ fatal }}</p>
    <p><a href="/" @click.prevent="back">戻る</a></p>
  </div>

  <template v-else>
    <p v-if="request !== null" class="summary">{{ request.summary }}</p>

    <div v-if="errorView === null" class="box progress">
      <p :class="{ warn: phase?.phase === 'sign_slow' }">{{ phaseText }}</p>
      <CostTable v-if="build !== null" :build="build" />
    </div>

    <div v-else class="box error" role="alert">
      <p class="error-title">{{ errorView.title }}</p>
      <p v-if="errorView.detail" class="muted">{{ errorView.detail }}</p>
      <ul v-if="errorView.fields" class="fields">
        <li v-for="(f, i) in errorView.fields" :key="i">{{ f.loc }}：{{ f.msg }}</li>
      </ul>
      <div class="actions">
        <button
          v-for="a in errorView.actions"
          :key="a"
          type="button"
          :disabled="running"
          @click="onAction(a)"
        >{{ ACTION_LABELS[a] }}</button>
      </div>
    </div>
  </template>
</template>

<style scoped>
h1 { font-size: 1.3em; }
.summary { font-weight: 600; }
.box {
  padding: 12px 16px;
  border: 1px solid var(--line);
  border-radius: 6px;
}
.box.error { border-color: var(--error); }
.error-title { margin: 0; font-weight: 700; }
.warn { color: var(--warn); }
.muted { color: var(--muted); }
.fields { margin: 4px 0; color: var(--muted); }
.actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
</style>
