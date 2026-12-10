import { uiLayout } from "./ui-layout.mjs";
import { trashConfirmationOptions } from "./chat-trash.mjs";

export const BUTTON_PLACES = { header: "Верхняя панель", composer: "Над полем ввода", answer: "Под последним ответом",
  history: "В каждой строке истории чатов" };
export const BUTTON_ACTIONS = {
  open_library: "Открыть библиотеку инструментов",
  new_chat: "Открыть новый чат",
  focus_composer: "Перейти к полю ввода",
  copy_answer: "Скопировать последний ответ",
  jump_latest: "Перейти к последнему сообщению",
  trash_chat: "Переместить чат в корзину",
};
const ICONS = new Set([null, "add", "widgets", "search", "content_copy", "chat_bubble", "arrow_downward", "edit", "download", "upload", "delete"]);
export const HISTORY_FILTERS = ["archive", "trash"];
export const BUILTIN_BUTTON_IDS = ["open-library", "new-chat", "rename-chat", "export-chat", "export-chat-backup", "import-chat",
  ...HISTORY_FILTERS.map((view) => `history-${view}`)];

export function uiButton(value) {
  const { label, placement, action, icon, replaces, confirmation } = value ?? {};
  if (typeof label !== "string" || !label.trim() || Array.from(label).length > 36
      || typeof placement !== "string" || !Object.hasOwn(BUTTON_PLACES, placement)
      || typeof action !== "string" || !Object.hasOwn(BUTTON_ACTIONS, action)) return undefined;
  if (placement === "history" || action === "trash_chat") {
    const options = trashConfirmationOptions(confirmation);
    return placement === "history" && action === "trash_chat" && (icon === undefined || icon === "delete") && replaces === undefined
      ? { label, placement, action, icon: "delete", ...(options !== undefined && { confirmation: options }) } : undefined;
  }
  if (icon === undefined && replaces === undefined) return { label, placement, action };
  if (replaces === undefined && ICONS.has(icon)) return { label, placement, action, icon };
  return placement === "header" && action === "open_library" && icon === "widgets" && replaces === "open-library"
    ? { label, placement, action, icon, replaces } : undefined;
}

export function uiEditScreen(value) {
  const overrides = Object.fromEntries(BUILTIN_BUTTON_IDS.flatMap((id) => {
    const patch = value?.overrides?.[id];
    if (!patch || typeof patch !== "object") return [];
    const entry = {
      ...(typeof patch.label === "string" && patch.label.trim() && { label: patch.label }),
      ...(ICONS.has(patch.icon) && { icon: patch.icon }),
      ...(typeof patch.hidden === "boolean" && { hidden: patch.hidden }),
    };
    return [[id, entry]];
  }));
  return { buttons: Array.isArray(value?.buttons) ? value.buttons.map(uiButton).filter(Boolean) : [], overrides,
    appearance: value?.appearance ?? {}, layout: uiLayout(value?.layout) };
}

export function uiCodeProposal(value) {
  const button = uiButton(value?.button);
  if (!value || typeof value.revision !== "string" || !/^[a-f\d]{64}$/.test(value.revision)
      || value.file !== "web/local-ui-buttons.mjs" || typeof value.diff !== "string" || value.diff.length > 2 * 1024 * 1024) {
    return undefined;
  }
  const common = { revision: value.revision, file: value.file, diff: value.diff };
  if (Array.isArray(value.changes) && value.changes.length > 0 && value.changes.length <= 5 &&
      value.changes.every((change) => ["add", "update", "remove", "add_block", "move_block", "remove_block", "appearance"].includes(change?.op))) {
    if (value.changes.some((edit) => edit.block?.type === "widget" && !uiLayout({ blocks: [edit.block] }).blocks.length)) {
      return undefined;
    }
    const summary = Array.isArray(value.summary) ? value.summary.slice(0, 5).filter((line) => typeof line === "string") : [];
    return { ...common, changes: value.changes, summary };
  }
  return button ? { ...common, button } : undefined;
}

export function openWidgetDraft(preview) {
  const proposal = preview?.proposal;
  if (preview?.screen && proposal?.changes?.some((edit) => edit.op === "add_block" && edit.block?.type === "widget")) {
    return { revision: proposal.revision, changes: proposal.changes };
  }
  return undefined;
}
