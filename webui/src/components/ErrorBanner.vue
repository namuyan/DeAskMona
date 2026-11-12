<script setup lang="ts">
// 読み込みのエラー表示（WEBUI_private.md 5.2）
import { RouterLink } from "vue-router";
import type { ReadErrorView } from "@/lib/errors";

const props = defineProps<{
  error: ReadErrorView;
  retryInSec: number | null;
  loading: boolean;
}>();
const emit = defineEmits<{ retry: [] }>();
</script>

<template>
  <div class="error-banner" role="alert">
    <p class="error-title">{{ props.error.title }}</p>
    <p v-if="props.error.detail" class="error-detail">{{ props.error.detail }}</p>
    <p v-if="props.retryInSec !== null" class="error-detail">{{ props.retryInSec }}秒後に自動で再試行します</p>
    <div class="error-actions">
      <button v-if="!props.error.notFound" type="button" :disabled="props.loading" @click="emit('retry')">再試行</button>
      <RouterLink to="/">スレッド一覧へ</RouterLink>
    </div>
  </div>
</template>

<style scoped>
.error-banner {
  padding: 12px 16px;
  border: 1px solid var(--error);
  border-radius: 6px;
}
.error-title { margin: 0; font-weight: 700; }
.error-detail { margin: 4px 0 0; color: var(--muted); }
.error-actions { display: flex; gap: 16px; align-items: center; margin-top: 8px; }
</style>
