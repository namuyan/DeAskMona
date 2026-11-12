<script setup lang="ts">
// 投稿者の表示：名前（未設定なら既定名）＋●（アドレスから決まる色）。
// 色は偽装できるので、クリックで短縮アドレスを出し、そこからユーザーのページへ（WEBUI_private.md 4.2）。
import { computed, ref } from "vue";
import { RouterLink } from "vue-router";
import { useAuthors } from "@/composables/useAuthors";
import { shortAddress } from "@/lib/address";
import { DEFAULT_NAME } from "@/lib/limits";

const props = defineProps<{ address: string }>();
const authors = useAuthors();

const open = ref(false);
const info = computed(() => authors.get(props.address));
const name = computed(() => info.value?.name || DEFAULT_NAME);
const color = computed(() => info.value?.color ?? "#999999");
const short = computed(() => shortAddress(props.address));
</script>

<template>
  <span class="author">
    <button type="button" class="author-name" :title="props.address" @click="open = !open">{{ name }}</button>
    <span class="author-dot" :style="{ color }" aria-hidden="true">●</span>
    <RouterLink
      v-if="open"
      class="author-addr"
      :to="{ name: 'user', params: { address: props.address } }"
    >{{ short }}</RouterLink>
  </span>
</template>

<style scoped>
.author {
  display: inline-flex;
  align-items: baseline;
  gap: 2px;
  min-width: 0;
  max-width: 100%;
}
.author-name {
  all: unset;
  cursor: pointer;
  font-weight: 600;
  max-width: 16em;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.author-name:hover { text-decoration: underline; }
.author-name:focus-visible { outline: 2px solid var(--accent); }
.author-dot { font-size: 0.9em; }
.author-addr {
  margin-left: 6px;
  font-family: ui-monospace, monospace;
  font-size: 0.85em;
}
</style>
