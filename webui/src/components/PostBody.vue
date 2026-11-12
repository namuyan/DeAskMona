<script setup lang="ts">
// 本文の描画（WEBUI_private.md 4.3）。HTML として解釈しない：lib/body.ts で分けた列を
// テキスト・<a>・<button> で組み立てる（v-html は使わない）。
// 引用アンカーは、見つからないと分かったもの（missing）だけテキストに戻す（REFERENCE.md 9章）。
import { computed } from "vue";
import { parseBody } from "@/lib/body";
import { EXTERNAL_LINK_REL } from "@/lib/url";

const props = withDefaults(
  defineProps<{
    text: string;
    anchors?: boolean;
    missing?: ReadonlySet<string>;
  }>(),
  { anchors: true, missing: () => new Set<string>() },
);

const emit = defineEmits<{
  anchorEnter: [stxid: string, el: HTMLElement];
  anchorLeave: [];
  anchorClick: [stxid: string, el: HTMLElement, touch: boolean];
}>();

const segments = computed(() => parseBody(props.text, { anchors: props.anchors }));

// 直前に押したポインタがタッチか（タッチではホバーが無いので、タップでポップアップを出す）
let lastPointerTouch = false;

function onPointerDown(e: PointerEvent): void {
  lastPointerTouch = e.pointerType !== "mouse";
}
function onEnter(e: PointerEvent, stxid: string): void {
  if (e.pointerType === "mouse" && e.currentTarget instanceof HTMLElement) emit("anchorEnter", stxid, e.currentTarget);
}
function onLeave(e: PointerEvent): void {
  if (e.pointerType === "mouse") emit("anchorLeave");
}
function onClick(e: MouseEvent, stxid: string): void {
  if (e.currentTarget instanceof HTMLElement) emit("anchorClick", stxid, e.currentTarget, lastPointerTouch);
  lastPointerTouch = false;
}
</script>

<template>
  <div class="post-body"><template v-for="(seg, i) in segments" :key="i"><a
    v-if="seg.kind === 'url'"
    :href="seg.href"
    :rel="EXTERNAL_LINK_REL"
    target="_blank"
  >{{ seg.text }}</a><button
    v-else-if="seg.kind === 'anchor' && !props.missing.has(seg.stxid)"
    type="button"
    class="anchor"
    @pointerdown="onPointerDown"
    @pointerenter="onEnter($event, seg.stxid)"
    @pointerleave="onLeave"
    @click="onClick($event, seg.stxid)"
  >{{ seg.text }}</button><template v-else>{{ seg.text }}</template></template></div>
</template>

<style scoped>
.post-body {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.anchor {
  all: unset;
  color: var(--accent);
  cursor: pointer;
  text-decoration: underline dotted;
}
.anchor:focus-visible { outline: 2px solid var(--accent); }
</style>
