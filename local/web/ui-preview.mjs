import { appearanceLabels, appearancePatch, applyAppearance } from "./appearance.mjs";
import { element, lightIcon } from "./chat-dom.mjs";
import { trashConfirmationContent, trashConfirmationOptions } from "./chat-trash.mjs";
import { BUTTON_ACTIONS, BUTTON_PLACES, uiButton } from "./ui-buttons.mjs";
import { uiLayout } from "./ui-layout.mjs";
import { widgetFrame } from "./ui-widget.mjs";

const POSITIONS = {
  ...BUTTON_PLACES, sidebar: "Боковая панель", sidebar_top: "Верх сайдбара", sidebar_bottom: "Низ сайдбара", menu: "Меню чата",
  chat_top: "Над перепиской", chat_bottom: "Под перепиской", left: "Сайдбар слева", right: "Сайдбар справа",
  history_filters: "Над списком чатов",
  top: "Поле ввода сверху", bottom: "Поле ввода снизу",
};

function buttonEntry(button, operation, fallback) {
  if (typeof button?.label !== "string" || !button.label.trim()) return fallback;
  const removed = operation === "remove" || button.hidden === true;
  const confirmation = !removed && trashConfirmationOptions(button.confirmation);
  return {
    title: button.label, kind: "button", placement: button.placement, icon: button.icon,
    detail: confirmation ? "Подтверждение перед переносом в корзину"
      : Object.hasOwn(BUTTON_ACTIONS, button.action) ? BUTTON_ACTIONS[button.action] : undefined,
    removed, confirmation,
  };
}

function entriesFor(proposal, state) {
  if (proposal.button) return [buttonEntry(proposal.button, "add")];
  const base = state.revision === proposal.revision ? state : {};
  const labels = { add: "Новая кнопка", update: "Изменение кнопки", remove: "Удаление кнопки",
    add_block: "Новый блок", move_block: "Перемещение блока", remove_block: "Удаление блока" };
  const summary = proposal.changes.length === 1 ? proposal.summary?.[0] : undefined;
  return proposal.changes.map((operation) => {
    const fallback = { title: summary || labels[operation.op] || "Правка интерфейса", kind: "layout" };
    if (operation.op === "add") return buttonEntry(uiButton(operation.button), "add", fallback);
    if (operation.op === "appearance") {
      return { title: "Оформление", kind: "appearance", appearance: appearancePatch(operation.patch),
        detail: appearanceLabels(operation.patch).join(" · ") };
    }
    if (operation.op === "update" || operation.op === "remove") {
      const original = base.inventory?.find((button) => button.id === operation.id) ??
        (Object.hasOwn(operation.patch ?? {}, "confirmation") ? { label: "Удалить чат", placement: "history", action: "trash_chat" } : {});
      const button = { ...original, ...operation.patch };
      if (typeof operation.patch?.confirmation === "object") {
        button.confirmation = { ...original.confirmation, ...operation.patch.confirmation };
      }
      return buttonEntry(button, operation.op, fallback);
    }
    const [block] = uiLayout({ blocks: [operation.block] }).blocks;
    if (block) return { title: block.title, kind: block.type, placement: block.placement, block };
    const original = base.layout_inventory?.find((entry) => entry.id === operation.id);
    return { ...fallback, title: original?.label ?? fallback.title, placement: operation.placement ?? original?.placement,
      removed: operation.op === "remove_block" };
  });
}

function sample(entry) {
  if (!entry) return element("span", "preview-part preview-part-placeholder");
  const part = element("div", `preview-part preview-part-${entry.kind}`);
  part.toggleAttribute("data-removed", Boolean(entry.removed));
  if (entry.kind === "button") {
    if (entry.icon) part.append(lightIcon(entry.icon));
    part.append(element("span", "preview-part-title", entry.title));
    return part;
  }
  const icon = { widget: "widgets", quick_prompts: "add", note: "chat_bubble", appearance: "widgets" }[entry.kind] ?? "widgets";
  const content = element("div", "preview-part-content");
  content.append(element("span", "preview-part-title", entry.title));
  if (entry.block?.type === "note") content.append(element("span", "preview-part-note", entry.block.text));
  if (entry.block?.type === "quick_prompts") {
    const prompts = element("span", "preview-part-prompts");
    for (const prompt of entry.block.prompts) prompts.append(element("span", "", prompt.label));
    content.append(prompts);
  }
  part.append(lightIcon(icon), content);
  return part;
}

function boardFor(entry) {
  const board = element("div", "preview-board");
  if (entry?.block?.type === "widget") {
    board.classList.add("preview-board-widget");
    const frame = widgetFrame(entry.block);
    frame.loading = "lazy";
    board.append(frame);
    return board;
  }
  if (entry?.confirmation) {
    const { panel, cancel, confirm } = trashConfirmationContent(entry.confirmation, "Пример чата");
    const status = element("p", "preview-demo-status");
    status.setAttribute("role", "status");
    cancel.onclick = () => { status.textContent = "Отмена выбрана в предпросмотре."; };
    confirm.onclick = () => { status.textContent = "Подтверждение выбрано в предпросмотре."; };
    board.append(panel, status);
    return board;
  }
  const shell = element("div", "preview-window");
  const toolbar = element("div", "preview-toolbar");
  const wordmark = element("span", "preview-wordmark");
  wordmark.setAttribute("aria-hidden", "true");
  wordmark.append(element("span", "preview-logo"), element("span", "", "EvoMind"));
  const menu = element("span", "preview-menu");
  menu.append(lightIcon("more_horiz"));
  toolbar.append(wordmark, menu);
  const workspace = element("div", "preview-workspace");
  const sidebar = element("div", "preview-sidebar");
  const sidebarTop = element("div", "preview-slot");
  const sidebarBottom = element("div", "preview-slot");
  sidebar.append(sidebarTop);
  if (entry?.placement === "history") {
    workspace.dataset.history = "true";
    for (const active of [true, false]) {
      const row = element("div", "preview-history-row");
      row.toggleAttribute("data-active", active);
      const icon = element("span", "preview-part preview-part-button preview-history-icon");
      icon.toggleAttribute("data-removed", Boolean(entry.removed));
      icon.append(lightIcon("delete"));
      row.append(element("span", "preview-line"), icon);
      sidebar.append(row);
    }
  } else sidebar.append(element("span", "preview-line"), element("span", "preview-line"));
  if (entry?.placement === "history_filters") workspace.dataset.historyFilters = "true";
  sidebar.append(sidebarBottom);
  const chat = element("div", "preview-chat");
  const upper = element("div", "preview-slot");
  const lower = element("div", "preview-slot");
  const answer = element("div", "preview-slot preview-slot-answer");
  const aboveInput = element("div", "preview-slot preview-slot-composer");
  const input = element("div", "preview-input");
  input.append(element("span", "preview-line"), lightIcon("arrow_forward"));
  const bubble = element("div", "preview-reply");
  bubble.append(element("span", "preview-line"), element("span", "preview-line"));
  chat.append(upper, element("div", "preview-question"), bubble, answer, lower, aboveInput, input);
  workspace.append(sidebar, chat);
  if (entry?.placement === "right") workspace.dataset.sidebar = "right";
  if (entry?.placement === "top") chat.prepend(input);
  if (entry?.appearance) applyAppearance(board, entry.appearance);
  const slots = { composer: aboveInput, answer, sidebar: sidebarTop, sidebar_top: sidebarTop, sidebar_bottom: sidebarBottom,
    history_filters: sidebarTop,
    chat_top: upper, chat_bottom: lower };
  const slot = Object.hasOwn(slots, entry?.placement) ? slots[entry.placement] : undefined;
  if (slot) slot.append(sample(entry));
  else if (!entry || entry.placement === "header" || entry.placement === "menu") toolbar.insertBefore(sample(entry), menu);
  else if (entry.placement !== "history") upper.append(sample(entry));
  shell.append(toolbar, workspace);
  board.append(shell);
  return board;
}

export function pendingUiAssembly() {
  const panel = element("div", "ui-assembly");
  panel.dataset.stage = "pending";
  panel.setAttribute("role", "status");
  const title = element("div", "preview-heading");
  title.append(lightIcon("widgets"), element("span", "", "Готовлю предпросмотр интерфейса"));
  const board = boardFor();
  board.setAttribute("aria-hidden", "true");
  panel.append(title, board);
  return panel;
}

export function renderUiAssembly(proposal, state, animate) {
  const entries = entriesFor(proposal, state);
  const figure = element("figure", "ui-assembly");
  figure.dataset.stage = "ready";
  const title = element("div", "preview-heading");
  title.append(lightIcon("widgets"), element("span", "", "Предпросмотр интерфейса"));
  const replay = element("button", "preview-replay");
  replay.type = "button";
  replay.title = "Повторить появление";
  replay.setAttribute("aria-label", "Повторить появление");
  const replayIcon = element("span", "preview-replay-icon");
  replayIcon.setAttribute("aria-hidden", "true");
  replay.append(replayIcon);
  title.append(replay);
  const caption = element("figcaption", "preview-caption");
  const chooser = element("div", "preview-choices");
  let board;

  function show(entry, play) {
    const next = boardFor(entry);
    next.toggleAttribute("data-animate", play);
    if (board) board.replaceWith(next);
    else title.after(next);
    board = next;
    const position = Object.hasOwn(POSITIONS, entry.placement) ? POSITIONS[entry.placement] : undefined;
    caption.replaceChildren();
    if (position) caption.append(element("strong", "", position));
    if (entry.detail) caption.append(element("span", "", entry.detail));
    caption.hidden = !position && !entry.detail;
  }

  replay.onclick = () => {
    board.removeAttribute("data-animate");
    void board.offsetWidth;
    board.setAttribute("data-animate", "");
  };
  figure.append(title, caption);
  show(entries[0], animate);
  if (entries.length > 1) {
    for (const [index, entry] of entries.entries()) {
      const button = element("button", "small-button", entry.title);
      button.type = "button";
      button.setAttribute("aria-pressed", String(index === 0));
      button.onclick = () => {
        for (const choice of chooser.children) choice.setAttribute("aria-pressed", String(choice === button));
        show(entry, true);
      };
      chooser.append(button);
    }
    figure.insertBefore(chooser, caption);
  }
  return figure;
}
