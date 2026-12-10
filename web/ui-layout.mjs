export const LAYOUT_SLOTS = ["sidebar_top", "sidebar_bottom", "chat_top", "chat_bottom"];

function text(value, limit) {
  return typeof value === "string" && value.trim() && Array.from(value).length <= limit ? value : undefined;
}

function widgetSource(value) {
  const html = text(value?.html, 4800);
  const css = text(value?.css, 3600);
  const js = text(value?.js, 6400);
  return html && css && js ? { html, css, js } : undefined;
}

function layoutBlock(row) {
  const title = text(row?.title, 60);
  if (!title || !LAYOUT_SLOTS.includes(row.placement)) return undefined;
  const shared = { title, placement: row.placement, type: row.type };
  if (row.type === "widget") {
    const source = widgetSource(row);
    if (!source) return undefined;
    if (row.extensions === undefined) return { ...shared, ...source };
    if (!Array.isArray(row.extensions) || row.extensions.length > 8) return undefined;
    const extensions = row.extensions.map(widgetSource);
    return extensions.every(Boolean) ? { ...shared, ...source, extensions } : undefined;
  }
  if (row.type === "note") {
    const content = text(row.text, 360);
    return content ? { ...shared, text: content } : undefined;
  }
  if (row.type !== "quick_prompts" || !Array.isArray(row.prompts)) return undefined;
  const prompts = row.prompts.slice(0, 4).flatMap((entry) => {
    const label = text(entry?.label, 36);
    const prompt = text(entry?.prompt, 280);
    return label && prompt ? [{ label, prompt }] : [];
  });
  return prompts.length ? { ...shared, prompts } : undefined;
}

export function uiLayout(value) {
  return {
    sidebar: value?.sidebar === "right" ? "right" : "left",
    composer: value?.composer === "top" ? "top" : "bottom",
    blocks: Array.isArray(value?.blocks) ? value.blocks.slice(0, 5).map(layoutBlock).filter(Boolean) : [],
  };
}
