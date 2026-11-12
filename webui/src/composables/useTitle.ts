// ブラウザのタブのタイトル

export const SITE_NAME = "分散型 Askmona";

export function setTitle(page: string | null): void {
  document.title = page ? `${page} - ${SITE_NAME}` : SITE_NAME;
}
