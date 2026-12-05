import { completeHfLogin, readHfSession, signOutFromHf, startHfLogin } from "./hf-auth.mjs";
import { renderHtmlCard } from "./card-preview.mjs";
import { appearanceLabels, appearancePatch, applyAppearance } from "./appearance.mjs";
import { BUILTIN_BUTTON_IDS, BUTTON_ACTIONS, BUTTON_PLACES, openWidgetDraft, uiEditScreen, uiCodeProposal } from "./ui-buttons.mjs";
import { LAYOUT_SLOTS } from "./ui-layout.mjs";
import { widgetFrame } from "./ui-widget.mjs";
import { readQuotaError, streamSpaceEvents } from "./space-events.mjs";
import {
  downloadLibraryBackup, listLocalTools, localUiButtons, readLocalTool, restoreLibraryBackup, resumeLocalEvents, runLocalTool,
  saveLocalWorkflow, stopLocalRequest, streamLocalEvents,
} from "./local-events.mjs";
import { createChatDrafts } from "./chat-drafts.mjs";
import { guestEvents } from "./guest-chat.mjs";
import {
  editablePreview, exportChatBackup, importChatHistory, isChatHistoryKey, loadChatHistory, previousLocalTurn,
  recentEditablePreview, searchChatHistory, storeChatTitle, storeChatTurn, storeChatView, titleFromMessage, toolReferences,
} from "./chat-history.mjs";

const CLIENT_MODULE = "https://cdn.jsdelivr.net/npm/@gradio/client@2.8.0/dist/index.min.js";
const LOCAL = document.querySelector('meta[name="evomind-local"]')?.content === "true";
const GUEST = !LOCAL && document.querySelector('meta[name="evomind-guest"]')?.content === "true";
const CAN_STOP = LOCAL && document.querySelector('meta[name="evomind-local-cancel"]')?.content === "true";
const CAN_RESUME = LOCAL && document.querySelector('meta[name="evomind-local-chat-resume"]')?.content === "true";
const CAN_INSPECT_TOOLS = GUEST || LOCAL && document.querySelector('meta[name="evomind-local-tool-details"]')?.content === "true";
const CAN_RUN_TOOLS = GUEST || CAN_INSPECT_TOOLS && document.querySelector('meta[name="evomind-local-tool-run"]')?.content === "true";
const CAN_BACK_UP_TOOLS = LOCAL && document.querySelector('meta[name="evomind-local-tool-backup"]')?.content === "true";
const CAN_RESTORE_TOOLS = LOCAL && document.querySelector('meta[name="evomind-local-tool-restore"]')?.content === "true";
const CAN_SAVE_WORKFLOW = GUEST || LOCAL && document.querySelector('meta[name="evomind-local-compute-workflow"]')?.content === "true";
const CAN_REFERENCE_EARLIER = GUEST || LOCAL && document.querySelector('meta[name="evomind-local-earlier-turns"]')?.content === "true";
const CAN_EDIT_WORKSPACE = GUEST || LOCAL && document.querySelector('meta[name="evomind-local-editing"]')?.content === "true";
const CAN_EDIT_UI_CODE = GUEST || CAN_EDIT_WORKSPACE && document.querySelector('meta[name="evomind-local-ui-code"]')?.content === "true";
const APPEARANCE_KEY = "evomind.appearance.v1";
const DEFAULT_APPEARANCE = { accent: "blue", text_size: "normal", spacing: "normal", sidebar_width: "normal", chat_width: "normal" };
const SPACE = document.querySelector('meta[name="evomind-space"]').content;
const SPACE_PAGE = "https://huggingface.co/spaces/AbaD3v/MoonAI-8B_qlora_Qwen3";
const MAX_CHAT_IMPORT_BYTES = 16 * 1024 * 1024;
const TURN_STATUS = {
  connecting: "Готовлюсь к запуску…",
  waiting: "Жду запуска…",
  thinking: "Думаю над задачей…",
  solving: "Решаю задачу…",
  tools: "Работаю с инструментами…",
  stopping: "Останавливаю запрос…",
  cancelled: "Запрос остановлен",
  ready: "Ответ готов",
  error: "Не удалось завершить запрос",
};
const byId = (id) => document.getElementById(id);
const thread = byId("thread");
const conversation = byId("conversation");
const question = byId("question");
const composer = byId("composer");
const send = byId("send");
const stopButton = byId("stop");
const jump = byId("jump-latest");
const chatMenu = byId("chat-menu");
const hfButton = byId("hf-account");
const hfDialog = byId("hf-account-dialog");
const hfLogout = byId("hf-logout");
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
const seconds = new Intl.NumberFormat("ru", { maximumFractionDigits: 1 });
const chatTime = new Intl.DateTimeFormat("ru", { hour: "2-digit", minute: "2-digit" });
const chatPlural = new Intl.PluralRules("ru");
const views = new Map();
const drafts = createChatDrafts(() => sessionStorage);
const NEW_CHAT_DRAFT = "new";
const selectedChat = drafts.selectedChat();
const pendingRequestId = CAN_RESUME ? drafts.pendingRequestId() : null;

let chats = readChats(pendingRequestId) ?? [];
let active = selectedChat === NEW_CHAT_DRAFT ? newChat()
  : chats.find((chat) => chat.id === selectedChat) ?? chats[0] ?? newChat();
let processing = null;
let historyChanged = false;
let historyWriteFailed = false;
let localRequestStarted = false;
let stopping = null;
let connection;
let hfSession = LOCAL || GUEST ? null : readHfSession();
let hfLoading = true;
let appearance = {};
let lastAppearance = null;
let appearancePreview = null;
let uiState = { ...uiEditScreen(), revision: null, can_undo: false };
let uiCodePreview = null;
let savingUiCode = false;
let guestUndo;
const uiAnswerButtons = element("div", "ui-buttons ui-buttons-answer");
const builtinButtonDefaults = new WeakMap();

if (CAN_EDIT_WORKSPACE) {
  try {
    const stored = JSON.parse(localStorage.getItem(APPEARANCE_KEY));
    appearance = appearancePatch(stored?.current);
    lastAppearance = stored?.previous ? appearancePatch(stored.previous) : null;
  } catch {
    // A missing or inaccessible preference record uses the default appearance.
  }
  applyAppearance(document.documentElement, appearance);
}

function readChats(resumeId) {
  try {
    return loadChatHistory(localStorage).map((chat) => ({
      ...chat,
      turns: chat.turns.map((turn) => turn.answer || turn.id === resumeId ? turn : {
        ...turn,
        steps: turn.steps.map((step) => step.status === "running" ? interruptedStep(step) : step),
        answer: { text: "Ответ пока не сохранён. Если запрос прервался, его можно повторить.", ok: false },
      }),
    }));
  } catch {
    return undefined;
  }
}

function saveHistory(write, ...args) {
  try {
    write(localStorage, ...args);
  } catch (error) {
    historyWriteFailed = true;
    byId("history-warning").hidden = false;
    console.warn("EvoMind: не удалось сохранить историю.", error);
  }
}

function newChat() {
  return { id: crypto.randomUUID(), title: "Новый чат", turns: [] };
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function lightIcon(name) {
  const icon = element("span", "icon");
  icon.dataset.icon = name;
  icon.setAttribute("aria-hidden", "true");
  return icon;
}

function isThinking(step) {
  return step.phase === "thinking" || step.streams_text === true ||
    ["Анализирую задачу", "Анализ задачи завершён", "Анализ задачи прерван", "Проанализировал задачу"].includes(step.title);
}

function interruptedStep(step) {
  let title = "Шаг прерван";
  if (step.phase === "route") title = "Разбор запроса прерван";
  if (isThinking(step)) title = "Анализ задачи прерван";
  if (step.group) title = "Создание инструмента прервано";
  return { ...step, status: "error", title };
}

function measureThinking(step, previous = step) {
  if (!isThinking(step)) return;
  if (step.status === "running") {
    step.startedAt = previous?.startedAt ?? performance.now();
  } else if (previous?.startedAt !== undefined) {
    step.elapsedMs = performance.now() - previous.startedAt;
  } else if (previous?.elapsedMs !== undefined) {
    step.elapsedMs = previous.elapsedMs;
  }
}

function buildThinkingHeading(heading) {
  const emblem = heading.querySelector(".step-symbol");
  emblem.className = "thinking-emblem";
  const result = lightIcon("check");
  result.classList.add("thinking-result");
  emblem.replaceChildren(element("span", "brand-mark"), result);
  const dots = element("span", "thinking-dots");
  dots.setAttribute("aria-hidden", "true");
  dots.append(element("span"), element("span"), element("span"));
  heading.querySelector(".step-title").setAttribute("aria-live", "polite");
  heading.append(dots, element("span", "thinking-time"));
}

function renderThinkingText(row, step) {
  const transcript = row?.querySelector(".thinking-transcript");
  if (!transcript) return;
  const follow = transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 24;
  transcript.textContent = step.thinkingText || (step.status === "running" ? "Ожидаю текст анализа…" : "Текст анализа недоступен.");
  if (follow) transcript.scrollTop = transcript.scrollHeight;
}

function renderHistory() {
  const history = byId("history");
  byId("export-chat-backup").hidden = !chats.length;
  const query = byId("search").value.trim();
  const focusedId = document.activeElement?.dataset?.chatId;
  const cards = document.createDocumentFragment();
  let focusedButton;
  for (const { chat, preview, turnId } of searchChatHistory(chats, query)) {
    const button = element("button", "history-entry");
    const content = element("span", "history-content");
    content.append(element("span", "history-label", chat.title));
    const timestamp = chat.turns.at(-1)?.sentAt;
    const date = new Date(Number.isFinite(timestamp) ? timestamp : NaN);
    const caption = element("span", "history-caption");
    let formattedTime = "";
    if (Number.isFinite(date.getTime())) {
      formattedTime = chatTime.format(date);
      const time = element("time", "", formattedTime);
      time.dateTime = date.toISOString();
      caption.append(time);
    }
    if (preview) caption.append(element("span", "history-preview", preview));
    if (caption.childNodes.length) content.append(caption);
    button.append(lightIcon("chat_bubble"), content);
    button.type = "button";
    button.dataset.chatId = chat.id;
    button.title = [chat.title, preview, formattedTime].filter(Boolean).join("\n");
    button.setAttribute("aria-label", chat.title);
    if (preview) button.setAttribute("aria-description", [preview, formattedTime].filter(Boolean).join(" · "));
    button.setAttribute("aria-current", String(chat === active));
    button.onclick = () => selectChat(chat, turnId);
    if (chat.id === focusedId) focusedButton = button;
    cards.append(button);
  }
  if (!cards.childNodes.length) {
    cards.append(element("p", "history-empty", query ? "Ничего не найдено" : "Здесь появятся твои чаты"));
  }
  history.replaceChildren(cards);
  focusedButton?.focus({ preventScroll: true });
}

function updateTitle() {
  const title = byId("chat-title");
  title.textContent = title.title = active.title;
  byId("rename-chat").hidden = byId("export-chat").hidden = !active.turns.length;
  byId("empty").hidden = active.turns.length > 0;
  thread.hidden = !active.turns.length;
}

function shouldOpenWork(turn) {
  return turn.workOpen ?? Object.values(turn.openSteps ?? {}).some(Boolean);
}

function renderTurnStatus(turn) {
  const { number, status, statusIcon, statusLabel } = views.get(turn.id);
  let state = turn.progress?.state ?? "connecting";
  if (turn.answer) state = turn.answer.cancelled ? "cancelled" : turn.answer.ok ? "ready" : "error";
  const label = state === "ready" && CAN_REFERENCE_EARLIER
    ? `Ответ №${number}`
    : (turn.answer ? null : turn.progress?.label) ?? TURN_STATUS[state];
  if (statusLabel.textContent !== label) statusLabel.textContent = label;
  status.dataset.state = state;
  statusIcon.dataset.icon = state === "error" || state === "cancelled" ? "close" : "check";
}

function setTurnProgress(turn, state, label) {
  if (turn.progress?.state === state && turn.progress.label === label) return;
  turn.progress = { state, label };
  if (views.has(turn.id)) renderTurnStatus(turn);
}

function updateTurnProgress(turn, step) {
  if (stopping === turn) return;
  if (isThinking(step)) {
    setTurnProgress(turn, step.status === "running" ? "thinking" : "solving");
  } else if (step.phase === "route" || step.title === "Разбираю запрос." || step.title === "Перевожу условие в формулу") {
    setTurnProgress(turn, "thinking");
  } else if (step.phase === "web" || step.group || step.parent_id != null ||
    /^(Ищу инструменты|Поиск инструментов|Подбираю схему|Сверяю постановку|Запускаю |Составляю план цепочки)/u.test(step.title)) {
    setTurnProgress(turn, "tools");
  } else if (turn.progress?.state !== "tools") {
    setTurnProgress(turn, "solving");
  }
}

function makeTurn(turn, chatId, number) {
  const row = element("article", "turn");
  const bubble = element("p", "bubble question", turn.question);
  const assistant = element("div", "assistant");
  assistant.setAttribute("role", "group");
  assistant.setAttribute("aria-label", "Ответ EvoMind");
  const avatar = element("span", "assistant-avatar");
  avatar.setAttribute("aria-hidden", "true");
  avatar.append(element("span", "brand-mark"));
  const stack = element("div", "assistant-stack");
  const status = element("p", "turn-status");
  status.setAttribute("role", "status");
  const statusIcon = lightIcon("check");
  const statusLabel = element("span");
  status.append(statusIcon, statusLabel);
  const panel = element("div", "assistant-panel");
  const work = element("details", "work");
  const heading = element("summary");
  const count = element("span", "work-count");
  count.title = "Количество шагов";
  heading.append(lightIcon("timeline"), element("span", "work-title", "Ход работы"), count, lightIcon("chevron_right"));
  const steps = element("div", "steps");
  work.append(heading, steps);
  work.open = shouldOpenWork(turn);
  work.ontoggle = () => {
    if (shouldOpenWork(turn) === work.open) return;
    turn.workOpen = work.open;
    if (views.get(turn.id)?.work === work) saveHistory(storeChatView, chatId, turn.id, work.open);
  };
  const reply = element("div", "reply");
  const actions = element("div", "reply-actions");
  panel.hidden = work.hidden = reply.hidden = actions.hidden = true;
  panel.append(reply, actions, work);
  stack.append(status, panel);
  assistant.append(avatar, stack);
  row.append(bubble, assistant);
  const view = { chatId, number, row, assistant, status, statusIcon, statusLabel, panel, work, count, steps, reply,
    actions, stepRows: new Map() };
  views.set(turn.id, view);
  for (const step of turn.steps) renderStep(turn, step);
  if (turn.answer) renderAnswer(turn);
  else renderTurnStatus(turn);
  return row;
}

function renderStep(turn, step) {
  const view = views.get(turn.id);
  let row = view.stepRows.get(step.id);
  const previousStatus = row?.dataset.status;
  const isGroup = step.group === true;
  const thinking = row ? row.classList.contains("thinking-step") : isThinking(step);
  const streamsThinking = thinking && step.streams_text === true;
  const defaultOpen = isGroup || streamsThinking;
  const expandable = defaultOpen || step.details.length > 0 ||
    (step.status === "running" && !thinking && step.phase !== "route");
  if (!row) {
    row = element(expandable ? "details" : "div", isGroup ? "step step-group" : "step");
    const heading = element(expandable ? "summary" : "div", "step-heading");
    const symbol = element("span", "step-symbol");
    symbol.setAttribute("aria-hidden", "true");
    symbol.append(lightIcon("more_horiz"));
    heading.append(symbol, element("span", "step-title"));
    if (thinking) {
      row.classList.add("thinking-step");
      buildThinkingHeading(heading);
    }
    const content = element("div", "step-content");
    row.append(heading, content);
    if (streamsThinking) {
      content.classList.add("thinking-content");
      const transcript = element("div", "thinking-transcript");
      transcript.tabIndex = 0;
      transcript.setAttribute("role", "region");
      transcript.setAttribute("aria-label", "Текст анализа Qwen");
      content.append(transcript);
    }
    if (isGroup) {
      heading.append(element("span", "substep-count"));
      row.append(element("div", "step-children"));
    }
    if (expandable) {
      heading.append(lightIcon("chevron_right"));
      row.open = turn.openSteps?.[step.id] ?? defaultOpen;
      row.ontoggle = () => {
        if ((turn.openSteps?.[step.id] ?? defaultOpen) === row.open) return;
        turn.openSteps ??= {};
        turn.openSteps[step.id] = row.open;
        if (views.get(turn.id)?.stepRows.get(step.id) === row) {
          saveHistory(storeChatView, view.chatId, turn.id, row.open, step.id);
        }
      };
    }
    view.stepRows.set(step.id, row);
    const parent = view.stepRows.get(step.parent_id);
    const children = parent?.querySelector(":scope > .step-children");
    (children ?? view.steps).append(row);
    if (children) {
      const count = parent.querySelector(":scope > summary .substep-count");
      count.textContent = String(children.childElementCount);
      count.title = "Вложенные шаги";
    }
  }
  row.dataset.status = step.status;
  row.classList.toggle("step-updated", view.row.isConnected && previousStatus !== step.status);
  const heading = row.firstElementChild;
  const statusIcon = { error: "close", success: "check" }[step.status] ?? "more_horiz";
  heading.querySelector(thinking ? ".thinking-result" : ".step-symbol > .icon").dataset.icon = statusIcon;
  const stepTitle = heading.querySelector(".step-title");
  const resultDetail = step.status === "success" && step.tool_name && step.details.find((detail) => detail.label === "Результат");
  if (resultDetail) {
    const text = resultDetail.text.replace(/\s+/gu, " ").trim();
    const characters = Array.from(text);
    const preview = characters.length > 72 ? `${characters.slice(0, 71).join("")}…` : text;
    const label = preview || (resultDetail.text ? "Пробельные символы" : "Пустая строка");
    stepTitle.textContent = step.tool_name;
    stepTitle.append(element("span", "step-result-preview", ` · ${label}`));
  } else {
    stepTitle.textContent = thinking && step.status === "error" ? "Анализ задачи прерван" : step.title;
  }
  if (thinking) {
    heading.querySelector(".thinking-time").textContent =
      Number.isFinite(step.elapsedMs) ? `${seconds.format(step.elapsedMs / 1000)} с` : "";
  }
  view.panel.hidden = view.work.hidden = false;
  view.count.textContent = String(turn.steps.length);
  if (streamsThinking) {
    renderThinkingText(row, step);
    return;
  }
  const content = row.querySelector(":scope > .step-content");
  const details = step.details.map(({ label, text, code }) => {
    const block = element("div", "step-detail");
    if (step.status === "error" && ["Вход", "Ожидалось", "Получено"].includes(label)) {
      block.classList.add("check-value");
    }
    const value = code ? element("pre") : element("p", "", text);
    if (code) value.append(element("code", "", text));
    block.append(element("h3", "", label), value);
    return block;
  });
  if (!details.length && !isGroup && row.tagName === "DETAILS") {
    details.push(element("p", "waiting-detail", step.status === "running"
      ? "Ожидаю результат шага…" : "Подробности об этом шаге недоступны."));
  }
  content.replaceChildren(...details);
  content.hidden = !details.length;
}

function readResult(text) {
  const formula = /^Формула — (.+)\nРезультат — (.+)\.$/u.exec(text);
  if (formula) return { value: formula[2], input: formula[1], inputLabel: "Формула", code: false };

  const tool = /^Вход инструмента — (\{.*\})\. Результат — (.+)\.$/u.exec(text);
  if (!tool) return null;
  try {
    JSON.parse(tool[1]);
    const value = JSON.parse(tool[2]);
    return {
      value: typeof value === "string" && value !== "" ? value : tool[2],
      input: tool[1],
      inputLabel: "Вход инструмента",
      code: value !== null && typeof value === "object",
    };
  } catch {
    return null;
  }
}

function renderResult({ value, input, inputLabel, code }) {
  const result = element("dl", "answer-readout");
  const main = element("div", "answer-main");
  const valueNode = element("dd", "answer-value", code ? undefined : value);
  if (code) {
    const pre = element("pre");
    pre.append(element("code", "", value));
    valueNode.append(pre);
  } else if (value.length <= 24 && !value.includes("\n")) {
    valueNode.classList.add("answer-emphasis");
  }
  main.append(element("dt", "answer-label", "Результат"), valueNode);
  const evidence = element("div", "answer-evidence");
  const inputNode = element("dd");
  inputNode.append(element("code", "", input));
  evidence.append(element("dt", "answer-label", inputLabel), inputNode);
  result.append(main, evidence);
  return result;
}

function renderPresentation({ lead, explanation, tool_note: toolNote }) {
  const block = element("div", "answer-presentation");
  block.append(element("p", "answer-lead", lead));
  if (explanation) block.append(element("p", "answer-explanation", explanation));
  if (toolNote) block.append(element("p", "answer-tool-note", toolNote));
  return block;
}

function webLink(item, className, label) {
  if (typeof item?.url !== "string") return null;
  try {
    const url = new URL(item.url);
    if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) return null;
    const link = element("a", className, label);
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  } catch {
    return null;
  }
}

function renderWebResult(result) {
  if (result?.type === "web_search" && Array.isArray(result.results)) {
    const sources = element("ul", "web-sources");
    for (const item of result.results.slice(0, 6)) {
      const link = webLink(item, "web-source-title", item?.title);
      if (!link) continue;
      const source = element("li", "web-source");
      source.append(link, element("p", "web-domain", new URL(link.href).hostname));
      if (item.description) source.append(element("p", "web-description", item.description));
      sources.append(source);
    }
    return sources.childElementCount ? sources : null;
  }
  if (result?.type === "html_card") {
    const link = webLink(result, "small-button preview-link", result.link_label || "Открыть источник");
    return link || result.url === "" ? renderHtmlCard(result, link) : null;
  }
  const isPreview = result?.type === "site_preview";
  if (!isPreview && result?.type !== "web_page") return null;
  const link = webLink(result, "small-button preview-link", "Открыть сайт");
  if (!link) return null;
  const preview = element("article", isPreview ? "site-preview" : "web-page");
  if (isPreview) {
    preview.dataset.layout = result.layout === "compact" ? "compact" : "wide";
    preview.dataset.accent = ["blue", "green", "red", "purple"].includes(result.accent) ? result.accent : "neutral";
  }
  preview.append(element("p", "web-domain", new URL(link.href).hostname), element("h3", "", result.title));
  if (result.description && result.show_description !== false) {
    preview.append(element("p", "web-description", result.description));
  }
  const excerpt = result.type === "web_page" ? result.text : result.show_excerpt ? result.excerpt : "";
  if (excerpt) preview.append(element("p", "web-excerpt", excerpt));
  preview.append(link);
  return preview;
}

function copyButton(content, caption = "Копировать", icon = "content_copy") {
  const copy = element("button", "copy");
  copy.type = "button";
  const label = element("span", "", caption);
  label.setAttribute("aria-live", "polite");
  const copyIcon = lightIcon(icon ?? "content_copy");
  copyIcon.hidden = icon === null;
  copy.append(copyIcon, label);
  let copyTimer;
  copy.onclick = async () => {
    try {
      const text = typeof content === "function" ? content() : content;
      if (text === undefined) return;
      await navigator.clipboard.writeText(text);
      copy.dataset.copyState = "copied";
      copyIcon.dataset.icon = "check";
      copyIcon.hidden = false;
      label.textContent = "Скопировано";
    } catch {
      copy.dataset.copyState = "error";
      copyIcon.dataset.icon = "close";
      copyIcon.hidden = false;
      label.textContent = "Копирование недоступно";
    }
    clearTimeout(copyTimer);
    copyTimer = setTimeout(() => {
      delete copy.dataset.copyState;
      copyIcon.dataset.icon = icon ?? "content_copy";
      copyIcon.hidden = icon === null;
      label.textContent = caption;
    }, 1800);
  };
  return copy;
}

function resultClipboardText(raw) {
  if (typeof raw !== "string") return undefined;
  try {
    const value = JSON.parse(raw);
    // Decode text without reserializing JSON numbers or object fields.
    return typeof value === "string" ? value : raw;
  } catch {
    return undefined;
  }
}

function renderAnswer(turn, { previewWidget = false } = {}) {
  const { assistant, status, panel, reply, actions, work } = views.get(turn.id);
  const { text, ok, presentation, guestQuota, webResult, cancelled } = turn.answer;
  const fencedCode = /\n{2}````python\n([\s\S]*?)\n````\s*$/;
  const match = text.match(fencedCode);
  const prefix = match ? text.slice(0, match.index).trimEnd() : text;
  const sourceLabel = "\n\nКод инструмента";
  const sourceNamed = match && prefix.endsWith(sourceLabel);
  const body = sourceNamed ? prefix.slice(0, -sourceLabel.length) : prefix;
  const result = ok && !presentation ? readResult(body) : null;
  const answerBody = presentation ? renderPresentation(presentation)
    : result ? renderResult(result) : element("div", "", body);
  reply.replaceChildren(answerBody);
  const webView = renderWebResult(webResult);
  if (webView && webResult.type === "web_search") {
    const note = answerBody.querySelector(".answer-tool-note");
    reply.append(webView);
    if (note) reply.append(note);
  } else if (webView) {
    reply.replaceChildren(webView);
    if (presentation?.tool_note) reply.append(element("p", "answer-tool-note", presentation.tool_note));
  }
  if (match) {
    const pre = element("pre");
    pre.append(element("code", "", match[1]));
    const source = element("div", "answer-source");
    if (sourceNamed) source.append(element("p", "answer-label", "Код инструмента"));
    source.append(pre);
    reply.append(source);
  }
  if (guestQuota) {
    const links = element("div", "quota-actions");
    if (!hfSession) {
      const login = element("button", "small-button account-button", "Войти через HF");
      login.type = "button";
      login.onclick = beginHfLogin;
      links.append(login);
    }
    const link = element("a", "quota-link", "Открыть Space в Hugging Face");
    link.href = SPACE_PAGE;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    links.append(link);
    reply.append(links);
  }
  if (ok && CAN_EDIT_WORKSPACE && turn.answer.appearancePatch) {
    reply.append(renderAppearanceProposal(turn.answer.appearancePatch));
  }
  const uiProposal = CAN_EDIT_UI_CODE && ok && uiCodeProposal(turn.answer.uiCodeProposal);
  if (uiProposal) reply.append(renderUiCodeProposal(uiProposal, previewWidget));
  reply.dataset.ok = String(ok);
  assistant.dataset.complete = "true";
  if (!work.contains(document.activeElement)) work.open = shouldOpenWork(turn);
  panel.hidden = false;
  reply.hidden = Boolean(cancelled);
  renderTurnStatus(turn);
  if (reply.isConnected) {
    reply.classList.add("message-enter");
    if (ok) status.classList.add("turn-status-arrived");
  }

  actions.replaceChildren();
  if (!cancelled) {
    const value = ok ? resultClipboardText(turn.answer.numericResult ?? turn.answer.resultJson) : undefined;
    if (value === undefined || value === text) actions.append(copyButton(text));
    else actions.append(copyButton(text, "Копировать ответ"), copyButton(value, "Копировать результат"));
  }
  if (ok && CAN_INSPECT_TOOLS) {
    const refs = toolReferences(turn.answer.toolRefs);
    for (const ref of refs) {
      const duplicate = refs.some((other) => other !== ref && other.name === ref.name);
      const detail = duplicate && ref.step ? ` · шаг ${ref.step}` : "";
      const caption = refs.length === 1 ? "Открыть инструмент" : `${ref.name}${detail}`;
      const open = element("button", "copy", caption);
      open.type = "button";
      open.setAttribute("aria-label", `Открыть инструмент ${ref.name}${detail}, версия ${ref.version}`);
      open.onclick = () => openLibrary(ref.tool_id, ref);
      actions.append(open);
    }
  }
  if (ok && CAN_SAVE_WORKFLOW && turn.answer.workflowDraft) {
    const save = element("button", "copy", "Сохранить цепочку");
    save.type = "button";
    save.onclick = () => openWorkflowSave(turn);
    actions.append(save);
  }
  if (CAN_EDIT_WORKSPACE && editablePreview(turn)) {
    const revise = element("button", "copy", "Доработать карточку");
    revise.type = "button";
    revise.dataset.editRequest = "";
    revise.disabled = hfLoading || Boolean(processing);
    revise.onclick = () => openRequestEditor(turn, true);
    actions.append(revise);
  }
  const edit = element("button", "copy", "Изменить запрос");
  edit.type = "button";
  edit.dataset.editRequest = "";
  edit.disabled = hfLoading || Boolean(processing);
  edit.onclick = () => openRequestEditor(turn);
  actions.append(edit);
  if (!ok && !guestQuota) {
    const retry = element("button", "copy", "Повторить запрос");
    retry.type = "button";
    retry.dataset.retry = "";
    retry.disabled = hfLoading || Boolean(processing);
    retry.onclick = () => {
      if (!processing && !hfLoading) sendMessage(turn.question, { preserveDraft: true, retryOf: turn.retryOf ?? turn.id });
    };
    actions.append(retry);
  }
  actions.hidden = false;
  renderUiButtons();
}

function clearAppearancePreview() {
  if (!appearancePreview) return;
  appearancePreview.setAttribute("aria-pressed", "false");
  appearancePreview.textContent = "Предпросмотр";
  appearancePreview = null;
  applyAppearance(document.documentElement, appearance);
}

function saveAppearance(current, previous) {
  clearAppearancePreview();
  appearance = current;
  lastAppearance = previous;
  applyAppearance(document.documentElement, appearance);
  byId("undo-appearance").hidden = lastAppearance === null;
  try {
    localStorage.setItem(APPEARANCE_KEY, JSON.stringify({ current: appearance, previous: lastAppearance }));
    return true;
  } catch {
    return false;
  }
}

function renderAppearanceProposal(patch) {
  const proposal = element("div", "appearance-proposal");
  const list = element("ul", "appearance-changes");
  for (const label of appearanceLabels(patch)) list.append(element("li", "", label));
  const controls = element("div", "appearance-controls");
  const preview = element("button", "small-button", "Предпросмотр");
  preview.type = "button";
  preview.setAttribute("aria-pressed", "false");
  preview.onclick = () => {
    const activePreview = appearancePreview === preview;
    clearAppearancePreview();
    if (activePreview) return;
    appearancePreview = preview;
    applyAppearance(document.documentElement, { ...appearance, ...patch });
    preview.setAttribute("aria-pressed", "true");
    preview.textContent = "Закрыть предпросмотр";
  };
  const apply = element("button", "small-button primary", "Применить");
  apply.type = "button";
  const status = element("p", "appearance-status");
  status.setAttribute("role", "status");
  apply.onclick = () => {
    const next = { ...appearance, ...patch };
    const changed = Object.entries(patch).some(([key, value]) => (appearance[key] ?? DEFAULT_APPEARANCE[key]) !== value);
    if (!changed) {
      clearAppearancePreview();
      status.textContent = "Оформление уже применено.";
      return;
    }
    const saved = saveAppearance(next, appearance);
    status.textContent = saved ? "Оформление применено." : "Оформление применено. Браузер не сохранил настройки.";
  };
  controls.append(preview, apply);
  proposal.append(list, controls, status);
  return proposal;
}

function latestCopyableAnswer() {
  return active.turns.findLast((turn) => turn.answer?.ok && !turn.answer.uiCodeProposal)?.answer.text;
}

function makeUiButton(button, isPreview) {
  const control = button.action === "copy_answer" ? copyButton(latestCopyableAnswer, button.label, button.icon)
    : element("button", "small-button", button.label);
  control.type = "button";
  control.classList.add("ui-button");
  if (button.icon && button.action !== "copy_answer") {
    control.replaceChildren(lightIcon(button.icon), element("span", "ui-button-label", button.label));
  }
  const description = BUTTON_ACTIONS[button.action];
  control.title = isPreview ? `${description} · Предпросмотр` : description;
  if (isPreview) control.dataset.preview = "true";
  if (button.action !== "copy_answer") {
    const actions = {
      open_library: () => openLibrary(), new_chat: () => byId("new-chat").click(),
      focus_composer: () => question.focus(), jump_latest: () => jump.click(),
    };
    control.onclick = actions[button.action];
  } else {
    control.disabled = latestCopyableAnswer() === undefined;
  }
  return control;
}

function renderBuiltinButtons(overrides, replacesLibrary) {
  for (const id of BUILTIN_BUTTON_IDS) {
    const button = byId(id);
    const label = button.querySelector("[data-ui-label]");
    const icon = button.querySelector("[data-ui-icon]");
    const wrapper = button.querySelector("[data-ui-icon-wrap]");
    if (!builtinButtonDefaults.has(button)) {
      builtinButtonDefaults.set(button, { label: label.textContent, icon: icon.dataset.icon ?? "" });
    }
    const defaults = builtinButtonDefaults.get(button);
    const patch = overrides[id] ?? {};
    const iconName = Object.hasOwn(patch, "icon") ? patch.icon : defaults.icon;
    label.textContent = patch.label ?? defaults.label;
    icon.dataset.icon = iconName ?? "";
    icon.hidden = !iconName;
    if (wrapper) wrapper.hidden = !iconName;
    button.hidden = patch.hidden ?? (id === "open-library" && replacesLibrary);
    const editing = uiCodePreview?.screen && (id in overrides || id in uiState.overrides) &&
      JSON.stringify(overrides[id]) !== JSON.stringify(uiState.overrides[id]);
    button.toggleAttribute("data-ui-preview", Boolean(editing));
  }
}

function renderLayoutBlock(block) {
  const panel = element("section", "ui-layout-block");
  panel.append(element("h2", "", block.title));
  if (block.type === "note") {
    panel.append(element("p", "", block.text));
  } else if (block.type === "widget") {
    panel.append(widgetFrame(block));
  } else {
    const prompts = element("div", "ui-layout-prompts");
    for (const entry of block.prompts) {
      const button = element("button", "small-button", entry.label);
      button.type = "button";
      button.onclick = () => {
        question.value = entry.prompt;
        rememberDraft();
        syncComposer();
        setSidebar(false);
        question.focus();
      };
      prompts.append(button);
    }
    panel.append(prompts);
  }
  return panel;
}

function renderUiLayout(layout) {
  const root = document.documentElement;
  root.dataset.uiSidebarPosition = layout.sidebar;
  root.dataset.uiComposerPosition = layout.composer;
  const preview = Boolean(uiCodePreview?.screen);
  for (const position of LAYOUT_SLOTS) {
    const slot = byId(`ui-layout-${position}`);
    const blocks = layout.blocks.filter((block) => block.placement === position);
    // Keeping each frame mounted preserves its controls and worker across chat updates.
    const available = Array.from(slot.children);
    const panels = blocks.map((block) => {
      const key = JSON.stringify(block);
      const index = available.findIndex((node) => node.layoutKey === key);
      const panel = index < 0 ? renderLayoutBlock(block) : available.splice(index, 1)[0];
      panel.layoutKey = key;
      panel.toggleAttribute("data-ui-preview", preview && !uiState.layout.blocks.some((saved) => JSON.stringify(saved) === key));
      return panel;
    });
    for (const panel of available) panel.remove();
    panels.forEach((panel, index) => {
      if (panel !== slot.children[index]) slot.insertBefore(panel, slot.children[index] ?? null);
    });
    slot.hidden = blocks.length === 0;
  }
}

function renderUiButtons() {
  if (!CAN_EDIT_UI_CODE) return;
  const targets = { header: byId("ui-buttons-header"), composer: byId("ui-buttons-composer"), answer: uiAnswerButtons };
  const screen = uiCodePreview?.screen ?? uiState;
  if (!appearancePreview) applyAppearance(document.documentElement, { ...appearance, ...appearancePatch(screen.appearance) });
  renderUiLayout(screen.layout);
  const preview = uiCodePreview?.proposal.button;
  const replacesLibrary = preview?.replaces === "open-library";
  const installed = replacesLibrary ? screen.buttons.filter((button) => (
    button.label !== preview.label || button.placement !== preview.placement || button.action !== preview.action
  )) : screen.buttons;
  renderBuiltinButtons(screen.overrides, replacesLibrary || installed.some((button) => button.replaces === "open-library"));
  const latest = active.turns.findLast((turn) => turn.answer && views.has(turn.id));
  const answerActions = latest ? views.get(latest.id).actions : null;
  if (answerActions && uiAnswerButtons.parentElement !== answerActions) answerActions.append(uiAnswerButtons);
  else if (!answerActions) uiAnswerButtons.remove();
  for (const [placement, target] of Object.entries(targets)) {
    const buttons = installed.filter((button) => button.placement === placement).map((button) => makeUiButton(button,
      Boolean(uiCodePreview?.screen && !uiState.buttons.some((saved) => JSON.stringify(saved) === JSON.stringify(button)))));
    if (preview?.placement === placement) buttons.push(makeUiButton(preview, true));
    target.replaceChildren(...buttons);
    target.hidden = buttons.length === 0;
  }
}

function closeUiCodePreview({ render = true } = {}) {
  if (!uiCodePreview) return;
  const { toggle, apply, proposal, status } = uiCodePreview;
  apply.disabled = true;
  toggle.textContent = proposal.changes ? "Предпросмотр правки" : "Опробовать кнопку";
  toggle.setAttribute("aria-pressed", "false");
  status.textContent = "Предпросмотр закрыт.";
  uiCodePreview = null;
  if (render) renderUiButtons();
}

function checkWidgetPreview() {
  if (!uiCodePreview || savingUiCode) return;
  const widgets = Array.from(document.querySelectorAll("[data-ui-preview] > .ui-widget-frame"));
  if (!widgets.length) return;
  const { apply, status } = uiCodePreview;
  apply.disabled = widgets.some((frame) => frame.dataset.widgetStatus !== "ready");
  status.textContent = widgets.some((frame) => frame.dataset.widgetStatus === "error")
    ? "В коде блока ошибка. Подробности показаны в предпросмотре."
    : apply.disabled ? "Запускаю блок в предпросмотре…" : "Блок готов. Можешь попробовать его или попросить доработку в чате.";
}
document.addEventListener("widget-status", checkWidgetPreview);

function loadUiState(state) {
  if (GUEST && state.undo_confirmation) guestUndo = { revision: state.revision, token: state.undo_confirmation };
  uiState = { ...state, ...uiEditScreen(state) };
  if (GUEST) uiState.can_undo = Boolean(uiState.can_undo && guestUndo?.revision === state.revision);
  byId("undo-ui-code").hidden = !uiState.can_undo;
  renderUiButtons();
}

function renderUiCodeProposal(proposal, previewWidget) {
  const section = element("div", "ui-code-proposal");
  const detail = proposal.changes ? element("ul", "appearance-changes")
    : element("p", "appearance-status", proposal.button.replaces === "open-library"
    ? `«${proposal.button.label}» заменит «Инструменты» и получит её иконку.`
    : `«${proposal.button.label}» · ${BUTTON_PLACES[proposal.button.placement]} · ${BUTTON_ACTIONS[proposal.button.action]}`);
  for (const line of proposal.summary ?? []) detail.append(element("li", "", line));
  const diff = element("details", "ui-code-diff");
  const code = element("pre", "");
  code.append(element("code", "", proposal.diff));
  diff.append(element("summary", "", proposal.file), code);
  const sources = [];
  for (const edit of proposal.changes ?? []) {
    if (edit.block?.type !== "widget") continue;
    const details = element("details", "ui-code-diff");
    details.append(element("summary", "", "Исходники · " + edit.block.title));
    for (const [index, part] of [edit.block, ...(edit.block.extensions ?? [])].entries()) {
      if (index > 0) details.append(element("h3", "", "Дополнение " + index));
      for (const [key, language] of [["html", "HTML"], ["css", "CSS"], ["js", "JavaScript"]]) {
        const pre = element("pre", "");
        pre.append(element("code", "", part[key]));
        details.append(element("h4", "", language), pre);
      }
    }
    sources.push(details);
  }
  const controls = element("div", "appearance-controls");
  const preview = element("button", "small-button", proposal.changes ? "Предпросмотр правки" : "Опробовать кнопку");
  const apply = element("button", "small-button primary", GUEST ? "Применить для всех" : "Применить к коду");
  const status = element("p", "appearance-status");
  status.setAttribute("role", "status");
  preview.type = apply.type = "button";
  preview.setAttribute("aria-pressed", "false");
  apply.disabled = true;
  preview.onclick = async () => {
    if (uiCodePreview?.toggle === preview) {
      closeUiCodePreview();
      return;
    }
    if (proposal.revision !== uiState.revision) {
      try {
        loadUiState(await localUiButtons());
      } catch (error) {
        status.textContent = error.message;
        return;
      }
      if (proposal.revision !== uiState.revision) {
        status.textContent = "Эта версия кода устарела. Запроси свежую правку.";
        return;
      }
    }
    let screen;
    let confirmation;
    if (proposal.changes) {
      preview.disabled = true;
      try {
        const current = await localUiButtons("preview", { revision: proposal.revision, changes: proposal.changes });
        if (current.diff !== proposal.diff) throw new Error("Показанный код отличается от рассчитанной правки.");
        screen = uiEditScreen(current.screen);
        confirmation = current.confirmation;
      } catch (error) {
        status.textContent = error.message;
        return;
      } finally {
        preview.disabled = false;
      }
    }
    if (!preview.isConnected) return;
    closeUiCodePreview({ render: false });
    uiCodePreview = { proposal, toggle: preview, apply, status, screen, confirmation };
    preview.textContent = "Закрыть предпросмотр";
    preview.setAttribute("aria-pressed", "true");
    apply.disabled = false;
    renderUiButtons();
    status.textContent = proposal.changes ? "Показаны предложенные изменения."
      : proposal.button.replaces === "open-library" ? "Замена показана в шапке."
        : `Кнопка появилась в интерфейсе. ${BUTTON_ACTIONS[proposal.button.action]}.`;
    checkWidgetPreview();
  };
  apply.onclick = async () => {
    if (savingUiCode) return;
    savingUiCode = true;
    apply.disabled = preview.disabled = true;
    try {
      const edit = proposal.changes ? { changes: proposal.changes } : { button: proposal.button };
      const state = await localUiButtons("apply", { revision: proposal.revision, ...edit, diff: proposal.diff,
        ...(GUEST && { confirmation: uiCodePreview?.confirmation }) });
      loadUiState(state);
      closeUiCodePreview();
      status.textContent = "Правка записана в код интерфейса.";
    } catch (error) {
      status.textContent = error.message;
      preview.disabled = false;
      apply.disabled = error.status === 409;
    } finally {
      savingUiCode = false;
    }
  };
  controls.append(preview, apply);
  if (sources.length && proposal.summary?.length) {
    section.append(element("p", "appearance-status", "Изменения относительно сохранённого интерфейса"));
  }
  section.append(detail, ...sources, diff, controls, status);
  if (previewWidget && sources.length) queueMicrotask(() => { if (preview.isConnected) preview.click(); });
  return section;
}

function setSidebar(open) {
  byId("sidebar").classList.toggle("open", open);
  byId("sidebar-toggle").setAttribute("aria-expanded", String(open));
}

function renderActiveChat() {
  views.clear();
  thread.replaceChildren(...active.turns.map((turn, index) => makeTurn(turn, active.id, index + 1)));
  updateTitle();
}

function chatDraftId(chat) {
  return chat.turns.length ? chat.id : NEW_CHAT_DRAFT;
}

function rememberDraft() {
  drafts.rememberDraft(chatDraftId(active), question.value);
}

function selectChat(chat, turnId) {
  clearAppearancePreview();
  closeUiCodePreview();
  active = chat;
  const draftId = chatDraftId(chat);
  drafts.selectChat(draftId);
  question.value = drafts.draftFor(draftId);
  renderActiveChat();
  renderUiButtons();
  renderHistory();
  setSidebar(false);
  chatMenu.open = false;
  syncComposer();
  const result = views.get(turnId)?.row;
  if (result) result.scrollIntoView({ block: "start" });
  else conversation.scrollTop = conversation.scrollHeight;
  syncJump();
}

function refreshChatHistory() {
  historyChanged = false;
  if (historyWriteFailed) return;
  const saved = readChats();
  if (!saved) return;
  const updated = saved.find((chat) => chat.id === active.id);
  if (updated && JSON.stringify(updated) !== JSON.stringify(active)) {
    const follow = distanceToLatest() < 160;
    const position = conversation.scrollTop;
    active = updated;
    renderActiveChat();
    conversation.scrollTop = follow ? conversation.scrollHeight : position;
    syncJump();
  }
  chats = saved.map((chat) => chat.id === active.id ? active : chat);
  renderHistory();
}

function distanceToLatest() {
  return conversation.scrollHeight - conversation.scrollTop - conversation.clientHeight;
}

function syncJump() {
  jump.hidden = distanceToLatest() < 160;
}

function scrollWithUpdate(update, force = false) {
  const follow = force || distanceToLatest() < 90;
  update();
  if (follow) conversation.scrollTop = conversation.scrollHeight;
  syncJump();
}

function showLatestAnswer(turn, previewWidget) {
  const follow = distanceToLatest() < 90;
  renderAnswer(turn, { previewWidget });
  if (follow) {
    const { status } = views.get(turn.id);
    const statusTop = status.getBoundingClientRect().top - conversation.getBoundingClientRect().top;
    conversation.scrollTop = Math.min(conversation.scrollHeight - conversation.clientHeight,
      conversation.scrollTop + statusTop - 16);
  }
  syncJump();
}

function syncComposer() {
  const busy = Boolean(processing);
  send.disabled = hfLoading || busy || !question.value.trim();
  send.hidden = CAN_STOP && busy;
  stopButton.hidden = !send.hidden;
  stopButton.disabled = !localRequestStarted || Boolean(stopping);
  composer.dataset.busy = String(busy);
  for (const button of thread.querySelectorAll("[data-retry], [data-edit-request]")) button.disabled = hfLoading || busy;
}

function connect(token) {
  if (connection && connection.token === token) return connection.promise;
  const promise = import(CLIENT_MODULE).then(({ Client }) => Client.connect(SPACE, {
    events: ["data", "status"], token,
  }));
  connection = { token, promise };
  promise.catch(() => {
    if (connection?.promise === promise) connection = null;
  });
  return promise;
}

if (!LOCAL && !GUEST) {
  const button = byId("open-home-gpu");
  const dialog = byId("home-gpu-dialog");
  const field = byId("home-gpu-url");
  const storageKey = "evomind.home-gpu-url";
  button.hidden = false;
  button.onclick = () => {
    byId("chat-menu").open = false;
    try { field.value = localStorage.getItem(storageKey) || ""; } catch { field.value = ""; }
    field.setCustomValidity("");
    dialog.showModal();
    field.focus();
  };
  byId("home-gpu-cancel").onclick = () => dialog.close();
  field.oninput = () => field.setCustomValidity("");
  byId("home-gpu-form").onsubmit = (event) => {
    event.preventDefault();
    let url;
    try { url = new URL(field.value); } catch { /* Show the same hint for malformed addresses. */ }
    if (!url || url.protocol !== "https:" || !/^[a-z0-9-]+\.[a-z0-9-]+\.ts\.net$/.test(url.hostname)
        || url.port || url.username || url.password || url.pathname !== "/" || url.search || url.hash) {
      field.setCustomValidity("Введи HTTPS-адрес ПК из Tailscale Serve, например https://pc.example.ts.net");
      field.reportValidity();
      return;
    }
    try { localStorage.setItem(storageKey, url.origin); } catch { /* Navigation also works without storage. */ }
    location.assign(url.origin);
  };
}

function syncHfButton() {
  const label = hfSession ? `@${hfSession.username}` : "Войти через HF";
  byId("hf-account-label").textContent = label;
  hfButton.setAttribute("aria-label", hfSession ? `Аккаунт Hugging Face ${label}` : "Войти через Hugging Face");
  hfButton.disabled = hfLoading;
}

function showHfDialog(message) {
  byId("hf-account-status").textContent = message;
  hfLogout.hidden = !hfSession;
  if (!hfDialog.open) hfDialog.showModal();
}

async function beginHfLogin() {
  if (hfLoading) return;
  if (hfSession) {
    showHfDialog(`Ты вошёл как @${hfSession.username}. Запросы используют твою квоту ZeroGPU.`);
    return;
  }
  hfLoading = true;
  syncHfButton();
  syncComposer();
  try {
    await startHfLogin();
  } catch (error) {
    hfLoading = false;
    syncHfButton();
    syncComposer();
    showHfDialog(error.message);
  }
}

function clearHfSession() {
  signOutFromHf();
  hfSession = null;
  connection = null;
  syncHfButton();
}

function quotaAnswer(message, authenticated) {
  const quota = readQuotaError(message);
  if (!quota) return null;
  const limit = authenticated ? "доступном лимите" : "гостевом лимите";
  const text = quota.requested !== undefined
    ? `Для запроса нужно ${seconds.format(quota.requested)} с GPU, а в ${limit} осталось ${seconds.format(quota.remaining)} с.`
    : `ZeroGPU отклонил запрос по ${authenticated ? "лимиту GPU" : "гостевому лимиту"}.`;
  return { text, ok: false, guestQuota: !authenticated };
}

async function sendMessage(message, { preserveDraft = false, retryOf, previewOf } = {}) {
  if (hfSession && hfSession.expiresAt <= Date.now()) {
    clearHfSession();
    showHfDialog("Срок входа истёк. Войди заново, чтобы использовать личную квоту.");
    return;
  }
  const chat = active;
  const draftId = chatDraftId(chat);
  const previousTurn = LOCAL || GUEST ? previousLocalTurn(chat, CAN_REFERENCE_EARLIER, retryOf, message, GUEST ? 3 : 2) : undefined;
  const preview = CAN_EDIT_WORKSPACE ? recentEditablePreview(chat, retryOf, previewOf) : undefined;
  const widgetDraft = CAN_EDIT_UI_CODE && openWidgetDraft(uiCodePreview);
  const workspace = CAN_EDIT_WORKSPACE ? {
    appearance: { ...DEFAULT_APPEARANCE, ...appearance, ...appearancePatch(uiState.appearance) },
    ...(CAN_EDIT_UI_CODE && { ui_editor: true }),
    ...(widgetDraft && { widget_preview: widgetDraft }),
    ...(preview && { preview, revise_preview: previewOf !== undefined }),
  } : undefined;
  const turn = { id: crypto.randomUUID(), question: message, sentAt: Date.now(), steps: [], answer: null };
  if (retryOf !== undefined) turn.retryOf = retryOf;
  if (!chat.turns.length) chat.title = titleFromMessage(message);
  chat.turns.push(turn);
  chats = [chat, ...chats.filter((recent) => recent.id !== chat.id)];
  processing = turn;
  localRequestStarted = false;
  drafts.selectChat(chat.id);
  if (!preserveDraft) {
    question.value = "";
    drafts.rememberDraft(draftId, "");
  }
  syncComposer();
  renderHistory();
  updateTitle();
  scrollWithUpdate(() => {
    const row = makeTurn(turn, chat.id, chat.turns.length);
    row.querySelector(".question").classList.add("message-enter");
    thread.append(row);
  }, true);
  saveHistory(storeChatTurn, chat.id, turn);
  if (CAN_RESUME) drafts.rememberRequest(turn.id);
  await runTurn(chat, turn, { previousTurn, workspace });
}

async function runTurn(chat, turn, { previousTurn, workspace, resume = false } = {}) {
  const startingPreview = uiCodePreview;
  const { question: message } = turn;
  const token = hfSession?.token;
  let resumableFailure = false;
  try {
    let retryLabel;
    let job;
    if (LOCAL) {
      job = resume ? resumeLocalEvents(turn.id) : streamLocalEvents(message, turn.id, previousTurn, workspace);
    } else if (GUEST) {
      job = guestEvents(message, previousTurn, workspace);
    } else {
      const client = await connect(token);
      if (!client.config.dependencies.some((endpoint) => endpoint.api_name === "respond_events")) {
        throw new Error("В Space нет потока событий. Нужно обновить его версию.");
      }
      job = streamSpaceEvents(client, message, (budget) => {
        retryLabel = `Повторяю с бюджетом ${seconds.format(budget)} с GPU…`;
        setTurnProgress(turn, "waiting", retryLabel);
      });
    }
    for await (const event of job) {
      if (event.type === "status") {
        if (event.stage === "pending" && !turn.steps.length) {
          const queueLabel = event.position > 0 ? `В очереди · ${event.position + 1}` : undefined;
          setTurnProgress(turn, "waiting", retryLabel ?? queueLabel);
        }
        if (event.stage === "generating" && !turn.steps.length) {
          setTurnProgress(turn, "thinking");
        }
        continue;
      }
      if (event.type !== "data") continue;
      if (CAN_STOP && !localRequestStarted) {
        localRequestStarted = true;
        syncComposer();
      }
      const raw = event.data[0];
      const update = typeof raw === "string" ? JSON.parse(raw) : raw;
      if (update.type === "answer") {
        turn.answer = { text: update.text, ok: update.ok };
        if (update.cancelled) turn.answer.cancelled = true;
        if (typeof update.numeric_result === "string") turn.answer.numericResult = update.numeric_result;
        if (typeof update.result_json === "string") turn.answer.resultJson = update.result_json;
        if (typeof update.workflow_draft === "string") turn.answer.workflowDraft = update.workflow_draft;
        const refs = toolReferences(update.tool_refs);
        if (refs.length) turn.answer.toolRefs = refs;
        if (typeof update.presentation?.lead === "string") turn.answer.presentation = update.presentation;
        if (update.web_result) turn.answer.webResult = update.web_result;
        const patch = appearancePatch(update.appearance_patch);
        if (Object.keys(patch).length) turn.answer.appearancePatch = patch;
        const code = uiCodeProposal(update.ui_code_proposal);
        if (code) turn.answer.uiCodeProposal = code;
        break;
      }
      if (update.type === "thinking") {
        const step = turn.steps.find((entry) => entry.id === update.id);
        if (!step?.streams_text) continue;
        step.thinkingText = (step.thinkingText ?? "") + update.delta;
        if (active === chat) {
          const row = views.get(turn.id).stepRows.get(step.id);
          scrollWithUpdate(() => renderThinkingText(row, step));
        }
        continue;
      }
      if (update.type !== "step") continue;
      const position = turn.steps.findIndex((step) => step.id === update.id);
      const previous = turn.steps[position];
      if (previous && isThinking(previous)) {
        update.phase = "thinking";
        update.streams_text ??= previous.streams_text;
        if (previous.thinkingText) update.thinkingText = previous.thinkingText;
      }
      measureThinking(update, previous);
      if (position === -1) turn.steps.push(update);
      else turn.steps[position] = update;
      updateTurnProgress(turn, update);
      if (active === chat) scrollWithUpdate(() => renderStep(turn, update));
    }
    if (!turn.answer) throw new Error("Поток событий завершился до получения ответа.");
  } catch (error) {
    const message = error.message || String(error);
    if (GUEST) {
      turn.answer = { ok: false, text: /fetch|network|timeout/i.test(message) ? "Нет связи с домашней GPU." : message };
    } else if (LOCAL) {
      resumableFailure = CAN_RESUME && !(error.status >= 400 && error.status < 500);
      const text = /fetch|network/i.test(message)
        ? "Проверь, запущен ли EvoMind на компьютере."
        : message;
      turn.answer = { text, ok: false };
    } else {
      const quota = quotaAnswer(message, Boolean(token));
      let text = "Не удалось получить ответ от Space. Попробуй отправить запрос ещё раз.";
      if (/нет потока событий/.test(message)) text = message;
      if (token && !quota && /\b(?:401|403|unauthorized|forbidden)\b/i.test(message)) {
        if (hfSession?.token === token) clearHfSession();
        text = "Space отклонил авторизацию Hugging Face. Войди заново и повтори запрос.";
      } else if (!turn.steps.length && /fetch|config|runtime|connect|network/i.test(message)) {
        text = "Не удалось подключиться к Space. Проверь, запущен ли он на Hugging Face.";
      }
      if (connection?.token === token) connection = null;
      turn.answer = quota ?? { text, ok: false };
    }
    console.warn("EvoMind:", token ? message.replaceAll(token, "[скрыто]") : message);
  } finally {
    for (const [position, step] of turn.steps.entries()) {
      if (step.status !== "running") continue;
      const stopped = interruptedStep(step);
      measureThinking(stopped, step);
      turn.steps[position] = stopped;
      if (active === chat) renderStep(turn, stopped);
    }
    delete turn.progress;
    if (active === chat) showLatestAnswer(turn, uiCodePreview === startingPreview);
    if (!resumableFailure) {
      saveHistory(storeChatTurn, chat.id, turn);
      if (CAN_RESUME && drafts.pendingRequestId() === turn.id) drafts.rememberRequest(null);
    }
    processing = null;
    stopping = null;
    localRequestStarted = false;
    if (historyChanged) refreshChatHistory();
    else renderHistory();
    syncComposer();
    if (turn.answer?.cancelled && active.id === chat.id) question.focus();
  }
}

function resumePendingTurn(requestId) {
  const chat = chats.find((item) => item.turns.some((turn) => turn.id === requestId));
  const turn = chat?.turns.find((item) => item.id === requestId);
  if (!turn || turn.answer) {
    drafts.rememberRequest(null);
    return;
  }
  processing = turn;
  setTurnProgress(turn, "connecting", "Восстанавливаю ход запроса…");
  syncComposer();
  void runTurn(chat, turn, { resume: true });
}

stopButton.onclick = async () => {
  const turn = processing;
  if (!CAN_STOP || !turn || stopping || !localRequestStarted) return;
  stopping = turn;
  setTurnProgress(turn, "stopping");
  syncComposer();
  try {
    await stopLocalRequest(turn.id);
  } catch {
    if (processing === turn) {
      stopping = null;
      setTurnProgress(turn, "solving", "Не удалось остановить запрос. Попробуй ещё раз.");
      syncComposer();
    }
  }
};

composer.onsubmit = (event) => {
  event.preventDefault();
  const message = question.value.trim();
  if (message && !processing) sendMessage(message);
};

question.onkeydown = (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!send.disabled) composer.requestSubmit();
  }
};
question.addEventListener("input", () => {
  rememberDraft();
  syncComposer();
});
conversation.addEventListener("scroll", syncJump, { passive: true });
const scrollLayout = new ResizeObserver(syncJump);
scrollLayout.observe(conversation);
scrollLayout.observe(thread);
jump.onclick = () => conversation.scrollTo({
  top: conversation.scrollHeight,
  behavior: reduceMotion.matches ? "instant" : "smooth",
});
document.addEventListener("pointerdown", (event) => {
  if (!chatMenu.contains(event.target)) chatMenu.open = false;
});
chatMenu.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || !chatMenu.open) return;
  chatMenu.open = false;
  chatMenu.querySelector("summary").focus();
});

byId("new-chat").onclick = () => {
  selectChat(newChat());
  question.focus();
};
byId("search").oninput = renderHistory;
byId("sidebar-toggle").onclick = () => setSidebar(!byId("sidebar").classList.contains("open"));
byId("undo-appearance").hidden = !CAN_EDIT_WORKSPACE || lastAppearance === null;
byId("undo-appearance").onclick = () => {
  if (lastAppearance !== null) saveAppearance(lastAppearance, null);
  chatMenu.open = false;
};
byId("undo-ui-code").onclick = async () => {
  if (savingUiCode || !uiState.can_undo) return;
  savingUiCode = true;
  const undo = byId("undo-ui-code");
  undo.disabled = true;
  try {
    const state = await localUiButtons("undo", { revision: uiState.revision, ...(GUEST && { confirmation: guestUndo?.token }) });
    closeUiCodePreview();
    loadUiState(state);
    chatMenu.open = false;
  } catch (error) {
    undo.textContent = error.message;
  } finally {
    savingUiCode = false;
    undo.disabled = false;
  }
};
conversation.onclick = () => setSidebar(false);
hfButton.hidden = LOCAL || GUEST;
if (GUEST) {
  byId("guest-gpu-label").hidden = false;

}
hfButton.onclick = beginHfLogin;
hfLogout.onclick = () => {
  clearHfSession();
  hfDialog.close();
  hfButton.focus();
};
window.addEventListener("storage", (event) => {
  if (event.storageArea !== localStorage || !isChatHistoryKey(event.key)) return;
  if (processing) historyChanged = true;
  else refreshChatHistory();
});
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  if (!processing) refreshChatHistory();
  if (LOCAL || GUEST) return;
  hfSession = readHfSession();
  hfLoading = false;
  syncHfButton();
  syncComposer();
});
for (const example of document.querySelectorAll("[data-example]")) {
  example.onclick = () => {
    question.value = example.dataset.prompt ?? example.querySelector(".example-label").textContent;
    rememberDraft();
    syncComposer();
    question.focus();
  };
}

const library = byId("library");
const libraryContent = byId("library-content");
const librarySearch = byId("library-search");
const libraryWarning = byId("library-warning");
const libraryBackup = byId("library-backup");
const libraryRestore = byId("library-restore");
const backupFile = byId("library-backup-file");
const backupStatus = byId("library-backup-status");
let libraryTools = [];
let libraryCards = new WeakMap();
let libraryLoad = 0;

byId("library-actions").hidden = !CAN_BACK_UP_TOOLS && !CAN_RESTORE_TOOLS;
libraryBackup.hidden = !CAN_BACK_UP_TOOLS;
libraryRestore.hidden = !CAN_RESTORE_TOOLS;
libraryBackup.onclick = async () => {
  libraryBackup.disabled = true;
  libraryRestore.disabled = true;
  backupStatus.textContent = "Готовлю копию…";
  try {
    const { blob, filename } = await downloadLibraryBackup();
    downloadFile(blob, filename);
    backupStatus.textContent = "Копия готова к сохранению.";
  } catch (error) {
    backupStatus.textContent = error.message;
  } finally {
    libraryBackup.disabled = false;
    libraryRestore.disabled = false;
  }
};
libraryRestore.onclick = () => backupFile.click();
backupFile.onchange = async () => {
  const [file] = backupFile.files;
  backupFile.value = "";
  if (!file) return;
  libraryBackup.disabled = true;
  libraryRestore.disabled = true;
  backupStatus.textContent = "Читаю резервную копию…";
  try {
    const { added, present, conflicts } = await restoreLibraryBackup(file);
    backupStatus.textContent = `Добавлено ${added}. Уже в библиотеке ${present}. Конфликтов ${conflicts}.`;
    await loadLibrary();
  } catch (error) {
    backupStatus.textContent = error.message;
  } finally {
    libraryBackup.disabled = false;
    libraryRestore.disabled = false;
  }
};

function scalarExamples(source) {
  try {
    const parsed = JSON.parse(source);
    if (!parsed || Array.isArray(parsed) || typeof parsed !== "object"
        || Object.values(parsed).some((value) => !["number", "string", "boolean"].includes(typeof value))) return null;
    const members = source.matchAll(/("(?:[^"\\]|\\.)*")\s*:\s*("(?:[^"\\]|\\.)*"|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false)(?=\s*[,}])/gu);
    const values = new Map(Array.from(members, ([, key, literal]) => [JSON.parse(key), literal]));
    return values.size === Object.keys(parsed).length ? values : null;
  } catch {
    return null;
  }
}

function normalizedNumber(input, integer) {
  const number = input.trim().replaceAll("−", "-").replace(",", ".");
  const pattern = integer ? /^([+-]?)(\d+)$/u : /^([+-]?)(\d*)(?:\.(\d*))?([eE][+-]?\d+)?$/u;
  const parts = pattern.exec(number);
  if (!parts || !(parts[2] || parts[3])) return null;
  const [, sign, whole, fraction, exponent] = parts;
  const digits = whole.replace(/^0+(?=\d)/, "") || "0";
  // Send the decimal text directly so large integers retain all digits.
  return `${sign === "-" ? "-" : ""}${digits}${fraction ? `.${fraction}` : ""}${exponent ?? ""}`;
}

function scalarFields(tool, example) {
  const schema = tool.input_schema;
  const parameters = Object.entries(schema.properties ?? {});
  const required = schema.required ?? [];
  const labels = { integer: "Целое число", number: "Число", string: "Текст", boolean: "Логическое значение" };
  if (schema.type !== "object" || schema.additionalProperties !== false || !parameters.length
      || !Array.isArray(required) || required.some((key) => !Object.hasOwn(schema.properties, key))
      || parameters.some(([, field]) => !Object.hasOwn(labels, field?.type))) {
    return null;
  }

  function compatibleExamples(source) {
    const values = scalarExamples(source);
    if (!values) return null;
    for (const [key, literal] of values) {
      if (!Object.hasOwn(schema.properties, key)) return null;
      const type = schema.properties[key].type;
      if (type === "string" && (!literal.startsWith('"') || JSON.parse(literal).includes("\r"))) return null;
      if (type === "boolean" && !["true", "false"].includes(literal)) return null;
      if (type === "integer" && !/^-?\d+$/u.test(literal)) return null;
      if (type === "number" && !/^-?\d/u.test(literal)) return null;
    }
    return values;
  }

  const values = compatibleExamples(example);
  if (!values) return null;
  const group = element("div", "library-argument-fields");
  const nativeLabels = tool.tool_id === "math:power"
    ? { a: "Основание (a)", b: "Показатель степени (b)" }
    : { a: "Первое число (a)", b: "Второе число (b)" };
  const fields = parameters.map(([key, field]) => {
    const type = field.type;
    const title = typeof field.title === "string" ? field.title.trim() : "";
    const name = (tool.builtin ? nativeLabels[key] : title)
      || (parameters.length === 1 ? `${labels[type]} (${key})` : key);
    const label = element("label");
    const container = element("div", type === "string" ? "library-argument library-text-argument" : "library-argument");
    let control;
    if (type === "boolean") {
      control = element("select");
      for (const [value, caption] of [["", "Выбери значение"], ["true", "Да (true)"], ["false", "Нет (false)"]]) {
        const option = element("option", "", caption);
        option.value = value;
        control.append(option);
      }
    } else if (type === "string") {
      control = element("textarea");
      control.rows = 3;
    } else {
      control = element("input");
      control.type = "text";
      control.inputMode = "decimal";
      control.autocomplete = "off";
    }
    label.append(element("span", "", name), control);
    container.append(label);
    let include = null;
    if (!required.includes(key)) {
      const choice = element("label", "library-optional-argument");
      include = element("input");
      include.type = "checkbox";
      include.setAttribute("aria-label", `Передать значение «${name}»`);
      include.onchange = () => { control.disabled = !include.checked; };
      choice.append(include, element("span", "", "Передать значение"));
      container.append(choice);
    }
    if (tool.kind === "compute_workflow" && typeof field.description === "string") {
      container.append(element("small", "library-argument-hint", field.description));
    }
    group.append(container);
    return { key, name, control, type, include };
  });

  function fillValues(example) {
    for (const { key, control, type, include } of fields) {
      const literal = example.get(key);
      control.value = type === "string" && literal !== undefined ? JSON.parse(literal) : literal ?? "";
      if (include) {
        include.checked = example.has(key);
        control.disabled = !include.checked;
      }
    }
  }

  fillValues(values);
  return {
    group,
    argumentsJson({ allowIncomplete = false } = {}) {
      const entries = [];
      for (const { key, name, control, type, include } of fields) {
        if (include && !include.checked) continue;
        let literal;
        if (type === "string") literal = JSON.stringify(control.value);
        else if (type === "boolean") literal = ["true", "false"].includes(control.value) ? control.value : null;
        else literal = normalizedNumber(control.value, type === "integer");
        if (literal === null && !allowIncomplete) {
          control.focus();
          const action = type === "boolean" ? "Выбери значение" : `Введи ${labels[type].toLowerCase()}`;
          throw new Error(`${action} в поле «${name}».`);
        }
        entries.push(`  ${JSON.stringify(key)}: ${literal ?? JSON.stringify(control.value)}`);
      }
      return entries.length ? `{\n${entries.join(",\n")}\n}` : "{}";
    },
    applyExample(source) {
      const example = compatibleExamples(source);
      if (!example) return false;
      fillValues(example);
      const { control, include } = fields[0];
      (control.disabled ? include : control).focus();
      return true;
    },
    setReadOnly(value) {
      for (const { control, type, include } of fields) {
        if (include) include.disabled = value;
        control.disabled = Boolean(include && !include.checked) || (type === "boolean" && value);
        if (type !== "boolean") control.readOnly = value;
      }
    },
  };
}

function toolRunner(tool, argumentsJson) {
  const form = element("form", "library-tool-run");
  const label = element("label");
  const input = element("textarea");
  input.rows = 4;
  input.spellcheck = false;
  const example = argumentsJson ?? tool.example ?? "{}";
  input.value = example;
  label.append(element("span", "", "Аргументы JSON"), input);
  const submit = element("button", "small-button", "Выполнить");
  submit.type = "submit";
  const actions = element("div", "library-run-actions");
  actions.append(submit);
  const status = element("p", "library-tool-status");
  status.setAttribute("role", "status");
  const result = element("section", "library-tool-result");
  result.hidden = true;
  const pre = element("pre");
  pre.tabIndex = 0;
  pre.setAttribute("aria-label", "Результат выполнения");
  const code = element("code");
  pre.append(code);
  result.append(element("h3", "", "Результат выполнения"), pre);
  let resultCopy;
  form.append(label, actions, status, result);
  function clearResult() {
    result.hidden = true;
    status.textContent = "";
  }
  const fields = scalarFields(tool, example);
  const editJson = fields ? element("button", "small-button", "Редактировать JSON") : null;
  function showJson() {
    if (fields) {
      fields.group.hidden = true;
      editJson.hidden = true;
      label.hidden = false;
    }
    input.focus();
  }
  if (fields) {
    editJson.type = "button";
    editJson.onclick = () => {
      input.value = fields.argumentsJson({ allowIncomplete: true });
      showJson();
    };
    label.hidden = true;
    form.prepend(fields.group);
    actions.append(editJson);
  }
  function readArgumentBody() {
    let body = input.value;
    if (label.hidden) {
      try {
        body = fields.argumentsJson();
      } catch (error) {
        status.textContent = error.message;
        return;
      }
    }
    let args;
    try {
      args = JSON.parse(body);
    } catch {
      status.textContent = "Проверь синтаксис JSON.";
      return;
    }
    if (!args || typeof args !== "object" || Array.isArray(args)) {
      status.textContent = "Аргументы должны быть объектом JSON.";
      return;
    }
    return body;
  }
  actions.append(copyButton(() => {
    const body = readArgumentBody();
    if (body === undefined) return;
    return `Вызови инструмент «${tool.tool_id}» v${tool.version} с аргументами ${body.trim()}.`;
  }, "Копировать вызов"));
  form.oninput = clearResult;
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    clearResult();
    const body = readArgumentBody();
    if (body === undefined) return;
    submit.disabled = true;
    input.readOnly = true;
    fields?.setReadOnly(true);
    if (editJson) editJson.disabled = true;
    status.textContent = "Выполняю инструмент…";
    try {
      const raw = await runLocalTool(tool.tool_id, tool.version, body);
      code.textContent = raw;
      resultCopy?.remove();
      const value = resultClipboardText(raw);
      if (value !== undefined) {
        resultCopy = copyButton(value, "Копировать результат");
        result.append(resultCopy);
      }
      result.hidden = false;
      status.textContent = "";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      submit.disabled = false;
      input.readOnly = false;
      fields?.setReadOnly(false);
      if (editJson) editJson.disabled = false;
    }
  };
  return {
    form,
    hasFields: Boolean(fields),
    useArguments(value) {
      if (submit.disabled) return;
      input.value = value;
      clearResult();
      if (!label.hidden || !fields.applyExample(value)) showJson();
    },
  };
}

function toolChecks(checks, useArguments) {
  const details = element("details", "library-checks");
  const passed = checks.filter((check) => check.passed).length;
  details.append(element("summary", "", `Сохранённые проверки ${passed} из ${checks.length}`));
  const cases = element("ol", "library-check-list");
  for (const [index, check] of checks.entries()) {
    const row = element("li");
    const fields = [["Аргументы", check.arguments]];
    if (check.passed && check.actual === check.expected) fields.push(["Результат", check.actual]);
    else fields.push(["Ожидалось", check.expected], ["Получено", check.actual]);
    for (const [label, value] of fields) {
      if (value === undefined) continue;
      row.append(element("strong", "", label));
      const pre = element("pre");
      pre.tabIndex = 0;
      pre.setAttribute("aria-label", `${label} проверки ${index + 1}`);
      pre.append(element("code", "", value));
      row.append(pre);
    }
    if (check.error) row.append(element("p", "library-tool-status", check.error));
    if (useArguments) {
      const button = element("button", "small-button", "Подставить аргументы");
      button.type = "button";
      button.setAttribute("aria-label", `Подставить аргументы проверки ${index + 1}`);
      button.onclick = () => useArguments(check.arguments);
      row.append(button);
    }
    cases.append(row);
  }
  details.append(cases);
  return details;
}

function workflowOverview(steps) {
  const section = element("section");
  const list = element("ol", "library-workflow-steps");
  for (const step of steps) {
    const row = element("li");
    row.append(element("strong", "", step.name), element("small", "", `${step.tool_id} · v${step.version}`));
    if (!step.available) row.append(element("span", "library-workflow-unavailable", "Эта версия недоступна"));
    list.append(row);
  }
  section.append(element("h3", "", "Шаги цепочки"), list);
  return section;
}

function renderToolDetails(body, tool, argumentsJson) {
  body.replaceChildren();
  const isWorkflow = tool.kind === "web_workflow" || tool.kind === "compute_workflow";
  const hasOverview = Array.isArray(tool.workflow_steps);
  if (hasOverview) body.append(workflowOverview(tool.workflow_steps));
  if (tool.workflow_error) body.append(element("p", "library-workflow-unavailable", tool.workflow_error));
  const sections = [
    ["Схема входных данных", tool.input_schema],
    ["Схема результата", tool.output_schema],
    [hasOverview ? "JSON цепочки" : isWorkflow ? "Шаги цепочки" : "Код инструмента", tool.source, true],
  ];
  for (const [title, content, canCopy] of sections) {
    if (content === undefined) continue;
    const text = typeof content === "string" ? content : JSON.stringify(content, null, 2);
    const collapsed = hasOverview && canCopy;
    const section = element(collapsed ? "details" : "section", collapsed ? "library-checks" : "");
    section.append(element(collapsed ? "summary" : "h3", "", title));
    const pre = element("pre");
    pre.tabIndex = 0;
    pre.setAttribute("aria-label", title);
    pre.append(element("code", "", text));
    section.append(pre);
    if (canCopy) section.append(copyButton(text, isWorkflow ? "Копировать шаги" : "Копировать код"));
    body.append(section);
  }
  const unavailable = tool.workflow_error || (hasOverview && tool.workflow_steps.some((step) => !step.available));
  const runner = CAN_RUN_TOOLS && tool.input_schema && tool.output_schema && typeof tool.source === "string"
    && tool.kind !== "web_workflow" && tool.kind !== "builtin_web" && !unavailable ? toolRunner(tool, argumentsJson) : null;
  if (tool.checks?.length) body.append(toolChecks(tool.checks, runner?.useArguments));
  if (runner?.hasFields || (runner && tool.builtin)) body.prepend(runner.form);
  else if (runner) body.append(runner.form);
  if (!body.childElementCount) body.textContent = "Схемы и код этой версии недоступны.";
}

function toolCard(tool, reference) {
  const card = element(CAN_INSPECT_TOOLS ? "details" : "article", "library-card");
  const heading = element("div");
  heading.append(element("strong", "", tool.name), element("small", "", `${tool.tool_id} · v${tool.version}`),
    element("p", "", tool.description));
  if (!CAN_INSPECT_TOOLS) {
    card.append(heading);
    return card;
  }
  const summary = element("summary");
  summary.append(heading, lightIcon("chevron_right"));
  const body = element("div", "library-tool-details");
  body.setAttribute("aria-live", "polite");
  card.append(summary, body);
  let loading = false;
  let loaded = false;
  card.ontoggle = async () => {
    if (!card.open || loading || loaded) return;
    loading = true;
    body.textContent = "Загружаю инструмент…";
    try {
      const detail = await readLocalTool(tool.tool_id, tool.version);
      renderToolDetails(body, { ...detail, builtin: tool.builtin }, reference?.arguments_json);
      loaded = true;
    } catch (error) {
      body.textContent = error.message;
    } finally {
      loading = false;
    }
  };
  card.open = Boolean(reference);
  return card;
}

function renderLibrary(reference) {
  const terms = librarySearch.value.toLocaleLowerCase("ru").trim().split(/\s+/u).filter(Boolean);
  const visible = libraryTools.filter((tool) => {
    if (reference) return tool.tool_id === reference.tool_id && tool.version === reference.version;
    const text = `${tool.name} ${tool.tool_id} ${tool.description}`.toLocaleLowerCase("ru");
    return terms.every((term) => text.includes(term));
  });
  if (!visible.length) {
    if (reference) libraryContent.textContent = `Версия ${reference.version} инструмента «${reference.name}» недоступна.`;
    else libraryContent.textContent = libraryTools.length ? "Инструменты не найдены." : "В библиотеке пока нет инструментов.";
    return;
  }
  if (!CAN_INSPECT_TOOLS) {
    libraryContent.replaceChildren(...visible.map((tool) => toolCard(tool)));
    return;
  }
  const cards = document.createDocumentFragment();
  for (const [label, builtin] of [["Сохранённые", false], ["Встроенные", true]]) {
    const tools = visible.filter((tool) => Boolean(tool.builtin) === builtin);
    if (!tools.length) continue;
    cards.append(element("h3", "library-group-title", label));
    for (const tool of tools) {
      let card = libraryCards.get(tool);
      if (!card) {
        card = toolCard(tool, reference);
        libraryCards.set(tool, card);
      }
      cards.append(card);
    }
  }
  libraryContent.replaceChildren(cards);
}

async function loadLibrary(reference) {
  const load = ++libraryLoad;
  librarySearch.disabled = true;
  libraryWarning.hidden = true;
  libraryContent.textContent = "Загружаю библиотеку…";
  try {
    const client = LOCAL || GUEST ? null : await connect(readHfSession()?.token);
    const { tools, unreadable } = LOCAL || GUEST ? await listLocalTools(CAN_INSPECT_TOOLS)
      : { tools: (await client.predict("/list_tools", [])).data[0], unreadable: 0 };
    if (load !== libraryLoad || !library.open) return;
    libraryTools = tools;
    libraryCards = new WeakMap();
    librarySearch.disabled = !tools.length;
    if (unreadable > 0) {
      libraryWarning.textContent = `Записей библиотеки с ошибкой чтения — ${unreadable}.`;
      libraryWarning.hidden = false;
    }
    renderLibrary(reference);
  } catch {
    if (load !== libraryLoad || !library.open) return;
    libraryContent.textContent = LOCAL || GUEST ? "Не удалось загрузить библиотеку с домашнего сервера."
      : "Не удалось загрузить библиотеку. Проверь состояние Space.";
  }
}

librarySearch.oninput = () => renderLibrary();
function openLibrary(query = "", reference) {
  librarySearch.value = query;
  library.showModal();
  loadLibrary(reference);
}
byId("open-library").onclick = () => openLibrary();

const workflowDialog = byId("workflow-dialog");
const workflowName = byId("workflow-name");
const workflowSave = byId("workflow-save");
const workflowCancel = byId("workflow-cancel");
const workflowSaveStatus = byId("workflow-save-status");
let workflowDraft;

function openWorkflowSave(turn) {
  workflowDraft = turn.answer.workflowDraft;
  workflowName.value = titleFromMessage(turn.question);
  workflowSaveStatus.textContent = "";
  workflowDialog.showModal();
  workflowName.select();
}

workflowCancel.onclick = () => workflowDialog.close();
workflowDialog.oncancel = (event) => {
  if (workflowSave.disabled) event.preventDefault();
};
byId("workflow-form").onsubmit = async (event) => {
  event.preventDefault();
  const name = workflowName.value.trim();
  if (!name || workflowSave.disabled) return;
  workflowSave.disabled = workflowCancel.disabled = workflowName.readOnly = true;
  workflowSaveStatus.textContent = "Проверяю и сохраняю цепочку…";
  try {
    const tool = await saveLocalWorkflow(name, workflowDraft);
    workflowDialog.close();
    openLibrary(tool.tool_id, tool);
  } catch (error) {
    workflowSaveStatus.textContent = error.message;
  } finally {
    workflowSave.disabled = workflowCancel.disabled = workflowName.readOnly = false;
  }
};

const editRequestDialog = byId("edit-request-dialog");
const editRequestValue = byId("edit-request-value");
const editRequestSend = byId("edit-request-send");
let editedRequest = null;

function openRequestEditor(turn, revise = false) {
  if (processing || hfLoading) return;
  editedRequest = { turn, revise };
  byId("edit-request-title").textContent = revise ? "Доработать карточку" : "Изменить запрос";
  editRequestValue.placeholder = revise ? "Например, сократи текст и сделай рамку красной" : "";
  editRequestValue.value = revise ? "" : turn.question;
  editRequestSend.disabled = !editRequestValue.value.trim();
  editRequestDialog.showModal();
  editRequestValue.focus();
}

editRequestValue.oninput = () => {
  editRequestSend.disabled = !editRequestValue.value.trim();
};
byId("edit-request-cancel").onclick = () => editRequestDialog.close();
editRequestDialog.onclose = () => { editedRequest = null; };
byId("edit-request-form").onsubmit = (event) => {
  event.preventDefault();
  const message = editRequestValue.value.trim();
  if (!message || !editedRequest || processing || hfLoading) return;
  const { turn, revise } = editedRequest;
  const target = revise ? { previewOf: turn.id } : { retryOf: turn.retryOf ?? turn.id };
  editRequestDialog.close();
  void sendMessage(message, { preserveDraft: true, ...target });
};

const rename = byId("rename-dialog");
const renameValue = byId("rename-value");
byId("rename-chat").onclick = () => {
  chatMenu.open = false;
  renameValue.value = active.title;
  rename.returnValue = "";
  rename.showModal();
  renameValue.select();
};
rename.onclose = () => {
  const name = renameValue.value.trim();
  if (rename.returnValue !== "save" || !name) return;
  active.title = name;
  saveHistory(storeChatTitle, active.id, name);
  updateTitle();
  renderHistory();
};

function downloadFile(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = element("a");
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

byId("export-chat").onclick = () => {
  chatMenu.open = false;
  const blob = new Blob([JSON.stringify(active, null, 2)], { type: "application/json" });
  downloadFile(blob, "evomind-chat.json");
};
byId("export-chat-backup").onclick = () => {
  chatMenu.open = false;
  const saved = historyWriteFailed ? chats : readChats() ?? chats;
  const blob = new Blob([exportChatBackup(saved)], { type: "application/json" });
  downloadFile(blob, "evomind-chats.json");
};

function chatCount(count) {
  const noun = { one: "чат", few: "чата", many: "чатов" }[chatPlural.select(count)];
  return `${count} ${noun}`;
}

const chatImportDialog = byId("chat-import-dialog");
const chatImportFile = byId("chat-import-file");
const chatImportStatus = byId("chat-import-status");
const chatImportSubmit = byId("chat-import-submit");
let importingChat = false;

byId("import-chat").onclick = () => {
  if (importingChat) return;
  chatMenu.open = false;
  chatImportFile.value = "";
  chatImportSubmit.disabled = true;
  chatImportStatus.textContent = "";
  chatImportDialog.showModal();
};
byId("chat-import-close").onclick = () => chatImportDialog.close();
chatImportDialog.onclose = () => chatMenu.querySelector("summary").focus();
chatImportFile.onchange = () => {
  chatImportSubmit.disabled = !chatImportFile.files.length;
  chatImportStatus.textContent = "";
};
byId("chat-import-form").onsubmit = async (event) => {
  event.preventDefault();
  const file = chatImportFile.files[0];
  if (!file || importingChat) return;
  if (file.size > MAX_CHAT_IMPORT_BYTES) {
    chatImportStatus.textContent = "Файл истории превышает 16 МБ.";
    return;
  }
  importingChat = true;
  chatImportSubmit.disabled = chatImportFile.disabled = true;
  try {
    const { ids, added, present, backup } = await importChatHistory(localStorage, await file.text());
    const loaded = readChats() ?? [];
    const restoredIds = new Set(ids);
    const restored = loaded.find((chat) => restoredIds.has(chat.id));
    if (!restored) throw new Error("Не удалось открыть чат из истории.");
    const cached = new Map(chats.map((chat) => [chat.id, chat]));
    chats = loaded.map((chat) => {
      const current = cached.get(chat.id);
      cached.delete(chat.id);
      return current ?? chat;
    }).concat([...cached.values()]);
    if (chatImportDialog.open && (!backup || !active.turns.length)) {
      selectChat(chats.find((chat) => chat.id === restored.id));
    } else {
      renderHistory();
    }
    if (!backup) chatImportStatus.textContent = added ? "Чат восстановлен." : "Этот чат уже есть в истории.";
    else if (!added) chatImportStatus.textContent = "Все чаты из файла уже есть в истории.";
    else chatImportStatus.textContent = `Восстановлено ${chatCount(added)}.${present ? ` Уже в истории ${chatCount(present)}.` : ""}`;
    chatImportFile.value = "";
  } catch (error) {
    chatImportStatus.textContent = error.name === "QuotaExceededError" || error.name === "SecurityError"
      ? "Не удалось записать чат в хранилище браузера." : error.message;
  } finally {
    importingChat = false;
    chatImportFile.disabled = false;
    chatImportSubmit.disabled = !chatImportFile.files.length;
  }
};

selectChat(active);
async function refreshSharedUi() {
  if (!CAN_EDIT_UI_CODE || uiCodePreview || savingUiCode) return;
  const revision = uiState.revision;
  try {
    const state = await localUiButtons();
    if (!uiCodePreview && !savingUiCode && uiState.revision === revision && state.revision !== revision) loadUiState(state);
  } catch { /* The next visit or focus will retry the home server. */ }
}
refreshSharedUi();
window.addEventListener("focus", refreshSharedUi);
try {
  if (!LOCAL && !GUEST) hfSession = (await completeHfLogin()) ?? hfSession;
} catch (error) {
  showHfDialog(error.message);
} finally {
  hfLoading = false;
  syncHfButton();
  syncComposer();
  if (pendingRequestId) resumePendingTurn(pendingRequestId);
}
