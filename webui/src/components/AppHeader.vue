<script setup lang="ts">
// ヘッダー：サイト名・ネットワーク・サーバーの状態・Mpurse・設定（WEBUI_private.md 4.1）
import { computed } from "vue";
import { RouterLink } from "vue-router";
import { useInfo } from "@/composables/useInfo";
import { SITE_NAME } from "@/composables/useTitle";
import { describeCongestion, formatFeeRate } from "@/lib/fee";
import { describeSync } from "@/lib/sync";
import MpurseStatus from "./MpurseStatus.vue";

const { info, failed } = useInfo();
const sync = computed(() => describeSync(info.value, failed.value));
const testnet = computed(() => info.value?.network === "test");

// 手数料率と混雑度（/info の fee。indexer の準備中は null で出さない）
const fee = computed(() => {
  const f = info.value?.fee;
  if (!f) return null;
  const c = describeCongestion(f);
  const next = f.next_fee_fixed && f.next_fee_by_kb !== f.fee_by_kb
    ? `\n${f.next_fee_in} ブロック後に ${formatFeeRate(f.next_fee_by_kb)} MONA/kB になります`
    : "";
  return {
    rate: formatFeeRate(f.fee_by_kb),
    level: c.level,
    percent: c.percent,
    title: `手数料率 ${formatFeeRate(f.fee_by_kb)} MONA/kB${next}\n`
      + `混雑度 ${c.percent}%（高さ ${f.epoch_end} までの書き込み量 ÷ 上げる基準。100% を超えると上がり（超過が大きいほど大きく）、`
      + `${Math.floor((f.down_vbytes * 100) / f.up_vbytes)}% 未満なら下がります。その間は据え置き）`,
  };
});
</script>

<template>
  <div v-if="testnet" class="testnet-band">テストネット（magic {{ info?.magic }}）</div>
  <header class="app-header">
    <RouterLink to="/" class="site-name">{{ SITE_NAME }}</RouterLink>
    <div class="right">
      <span class="sync" :class="sync.level">{{ sync.text }}</span>
      <span v-if="fee" class="fee" :title="fee.title">
        手数料 {{ fee.rate }} MONA/kB
        <span class="congestion" :class="fee.level">{{ fee.percent }}%</span>
      </span>
      <MpurseStatus />
      <RouterLink to="/settings" class="settings" title="設定">設定</RouterLink>
    </div>
  </header>
</template>

<style scoped>
.testnet-band {
  padding: 2px 16px;
  background: var(--testnet);
  color: #fff;
  font-size: 0.85em;
  font-weight: 700;
  text-align: center;
}
.app-header {
  position: sticky;
  top: 0;
  z-index: 10;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 4px 12px;
  padding: 8px 16px;
  background: var(--bg);
  border-bottom: 1px solid var(--line);
}
.site-name { font-weight: 700; text-decoration: none; color: var(--fg); }
.right { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; }
.sync { font-size: 0.85em; color: var(--muted); }
.sync.warn { color: var(--warn); }
.sync.error { color: var(--error); }
.settings { font-size: 0.85em; }
.fee { font-size: 0.85em; color: var(--muted); cursor: help; white-space: nowrap; }
.congestion {
  display: inline-block;
  margin-left: 4px;
  padding: 0 6px;
  border: 1.5px solid currentColor;
  border-radius: 999px;
  font-weight: 700;
  line-height: 1.4;
}
.congestion.low { color: var(--fee-low); }
.congestion.mid { color: var(--fee-mid); }
.congestion.high { color: var(--fee-high); }
</style>
