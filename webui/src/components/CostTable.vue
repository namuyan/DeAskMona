<script setup lang="ts">
// 費用の内訳（build の応答）。WEBUI_private.md 4.4
import type { BuildResponse } from "@/api/types";
import { formatMona } from "@/lib/money";

const props = defineProps<{ build: BuildResponse }>();
</script>

<template>
  <table class="cost">
    <tbody>
      <tr v-if="props.build.tip_amount > 0">
        <th>投げ銭</th>
        <td>{{ formatMona(props.build.tip_amount) }} MONA</td>
      </tr>
      <tr>
        <th>手数料</th>
        <td>{{ formatMona(props.build.fee) }} MONA</td>
      </tr>
      <tr v-if="props.build.dust_total > 0">
        <th>データの記録<small>（戻ってこない額）</small></th>
        <td>{{ formatMona(props.build.dust_total) }} MONA</td>
      </tr>
      <tr class="total">
        <th>合計</th>
        <td>{{ formatMona(props.build.total_cost) }} MONA</td>
      </tr>
    </tbody>
  </table>
  <p v-if="props.build.change === 0" class="no-change">
    お釣りが小さすぎるため、お釣りを作らず、端数を手数料に含めています
  </p>
</template>

<style scoped>
.cost { border-collapse: collapse; margin: 8px 0; }
.cost th, .cost td { padding: 4px 12px 4px 0; text-align: left; font-weight: normal; }
.cost td { text-align: right; font-variant-numeric: tabular-nums; }
.cost small { color: var(--muted); }
.cost .total th, .cost .total td { font-weight: 700; border-top: 1px solid var(--line); }
.no-change { margin: 0 0 8px; color: var(--muted); font-size: 0.85em; }
</style>
