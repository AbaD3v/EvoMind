import { appearancePatch } from "./appearance.mjs";
import { uiCodeProposal } from "./ui-buttons.mjs";

const LEGACY_KEY = "evomind.chats.v1";
const CHAT_PREFIX = "evomind.chat.v2/";
const BACKUP_PREFIX = "evomind.chat-backup.v1/";
const BACKUP_FORMAT = "evomind-chat-backup";
const CONTEXT_LIMITS = { question: 2000, answer: 1200, result: 1200 };
const EARLIER_CONTEXT_LIMITS = { question: 600, answer: 600, result: 400 };

function readRecord(storage, key) {
  try {
    return JSON.parse(storage.getItem(key));
  } catch {
    return null;
  }
}

export function isChatHistoryKey(key) {
  return key === null || key === LEGACY_KEY || key.startsWith(CHAT_PREFIX) || key.startsWith(BACKUP_PREFIX);
}

export function loadChatHistory(storage) {
  const chats = new Map();
  const views = [];
  const archived = new Map();
  const trashed = new Map();
  const legacy = readRecord(storage, LEGACY_KEY);
  for (const chat of Array.isArray(legacy) ? legacy : []) {
    if (typeof chat?.id !== "string" || typeof chat.title !== "string" || !Array.isArray(chat.turns)) continue;
    const turns = chat.turns.filter(isTurn).map((turn) => [turn.id, turn]);
    try {
      chats.set(encodeURIComponent(chat.id), { id: chat.id, title: chat.title, turns: new Map(turns) });
    } catch (error) {
      if (!(error instanceof URIError)) throw error;
    }
  }
  for (let index = 0; index < storage.length; index += 1) {
    const key = storage.key(index);
    if (key?.startsWith(BACKUP_PREFIX)) {
      const records = readRecord(storage, key);
      for (const record of Array.isArray(records) ? records : []) {
        if (typeof record?.id !== "string" || !/^restored-[0-9a-f]{64}$/u.test(record.id)) continue;
        let chat = chats.get(record.id);
        if (!chat) {
          chat = { id: record.id, title: null, turns: new Map() };
          chats.set(record.id, chat);
        }
        fillImportedChat(chat, record);
      }
      continue;
    }
    if (!key?.startsWith(CHAT_PREFIX)) continue;
    const [id, part, turnId, field] = key.slice(CHAT_PREFIX.length).split("/");
    const value = readRecord(storage, key);
    if (part === "view") {
      if (typeof value === "boolean") views.push({ id, turnId, field, value });
      continue;
    }
    if (part === "archived" || part === "trashed") {
      if (typeof value === "boolean") (part === "archived" ? archived : trashed).set(id, value);
      continue;
    }
    if (part !== "title" && part !== "turn" && part !== "import") continue;
    let chat = chats.get(id);
    if (!chat) {
      let chatId;
      try {
        chatId = decodeURIComponent(id);
      } catch {
        continue;
      }
      chat = { id: chatId, title: null, turns: new Map() };
      chats.set(id, chat);
    }
    if (part === "title" && typeof value === "string") chat.title = value;
    if (part === "turn" && isTurn(value) && value.id === turnId) chat.turns.set(turnId, value);
    if (part === "import") fillImportedChat(chat, value);
  }
  for (const { id, turnId, field, value } of views) {
    const turn = chats.get(id)?.turns.get(turnId);
    if (turn) applyView(turn, field, value);
  }
  return [...chats].filter(([, chat]) => chat.turns.size).map(([key, chat]) => {
    const { id, title, turns, originalId } = chat;
    const ordered = [...turns.values()].sort((left, right) => sentTime(left) - sentTime(right)).map(recoverStoredTurn);
    return { id, title: title ?? titleFromMessage(ordered[0].question), turns: ordered,
      ...(originalId && { originalId }),
      ...((archived.get(key) ?? chat.archived) && { archived: true }),
      ...((trashed.get(key) ?? chat.trashed) && { trashed: true }) };
  }).sort((left, right) => sentTime(right.turns.at(-1)) - sentTime(left.turns.at(-1)));
}

function fillImportedChat(chat, record) {
  if (typeof record?.title !== "string" || !Array.isArray(record.turns)) return;
  chat.title ??= record.title;
  chat.archived ??= record.archived === true;
  chat.trashed ??= record.trashed === true;
  if (typeof record.originalId === "string" && record.originalId) chat.originalId ??= record.originalId;
  for (const turn of record.turns) {
    if (isTurn(turn) && !chat.turns.has(turn.id)) chat.turns.set(turn.id, turn);
  }
}

function isTurn(turn) {
  return typeof turn?.id === "string" && typeof turn.question === "string" && Array.isArray(turn.steps);
}

function fields(value, types) {
  return Object.fromEntries(Object.entries(types).flatMap(([key, type]) => {
    const item = value?.[key];
    return typeof item === type && (type !== "number" || Number.isFinite(item)) ? [[key, item]] : [];
  }));
}

function readWebResult(value) {
  const result = fields(value, {
    type: "string", url: "string", title: "string", description: "string", text: "string", excerpt: "string",
    layout: "string", accent: "string", show_description: "boolean", show_excerpt: "boolean",
    html: "string", css: "string", height: "number", link_label: "string",
  });
  if (!["web_search", "web_page", "site_preview", "html_card"].includes(result.type)) return undefined;
  if (result.type === "web_search" && Array.isArray(value.results)) {
    result.results = value.results.map((item) => fields(item, { title: "string", url: "string", description: "string" }));
  }
  return result;
}

export function toolReferences(value) {
  if (!Array.isArray(value)) return [];
  return value.flatMap((entry) => {
    const ref = fields(entry, { tool_id: "string", version: "number", name: "string", step: "number", arguments_json: "string" });
    if (!ref.tool_id || !ref.name || !Number.isSafeInteger(ref.version) || ref.version < 1) return [];
    if (!Number.isSafeInteger(ref.step) || ref.step < 1) delete ref.step;
    if (ref.arguments_json !== undefined) {
      try {
        const args = JSON.parse(ref.arguments_json);
        if (!args || Array.isArray(args) || typeof args !== "object") delete ref.arguments_json;
      } catch {
        delete ref.arguments_json;
      }
    }
    return [ref];
  });
}

export function readChatAnswer(value) {
  if (value == null) return null;
  const answer = fields(value, {
    text: "string", ok: "boolean", cancelled: "boolean", guestQuota: "boolean",
    numericResult: "string", resultJson: "string", workflowDraft: "string",
  });
  if (answer.text === undefined || answer.ok === undefined) return undefined;
  const presentation = fields(value.presentation, { lead: "string", explanation: "string", tool_note: "string" });
  if (presentation.lead !== undefined) answer.presentation = presentation;
  const webResult = readWebResult(value.webResult);
  if (webResult) answer.webResult = webResult;
  const appearance = appearancePatch(value.appearancePatch);
  if (Object.keys(appearance).length) answer.appearancePatch = appearance;
  const code = uiCodeProposal(value.uiCodeProposal);
  if (code) answer.uiCodeProposal = code;
  const refs = toolReferences(value.toolRefs);
  if (refs.length) answer.toolRefs = refs;
  return answer;
}

export function readChatStep(value) {
  const validId = (id) => Number.isSafeInteger(id) || (typeof id === "string" && /^[\w:/-]{1,128}$/u.test(id));
  if (!validId(value?.id) || typeof value.title !== "string" || !Array.isArray(value.details) ||
      !["info", "running", "error", "success"].includes(value.status)) return null;
  const details = value.details.map((detail) => fields(detail, { label: "string", text: "string", code: "boolean" }))
    .filter((detail) => detail.label !== undefined && detail.text !== undefined);
  return {
    type: "step", id: value.id, ...(validId(value.parent_id) ? { parent_id: value.parent_id } : {}),
    title: value.title, status: value.status, details,
    ...fields(value, { group: "boolean", phase: "string", streams_text: "boolean", thinkingText: "string",
      elapsedMs: "number", tool_name: "string" }),
  };
}

function recoverStoredTurn(turn) {
  const steps = new Map();
  for (const raw of turn.steps) {
    const step = readChatStep(raw);
    if (step) steps.set(step.id, step);
  }
  const answer = readChatAnswer(turn.answer);
  return { ...turn, steps: [...steps.values()], answer: answer === undefined
    ? { text: "Не удалось прочитать сохранённый ответ.", ok: false }
    : answer };
}

function normalizeChat(value) {
  if (typeof value?.id !== "string" || !value.id || typeof value.title !== "string" ||
      !Array.isArray(value.turns) || !value.turns.length) return null;
  const turns = [];
  const seen = new Set();
  for (const turn of value.turns) {
    if (!isTurn(turn) || !/^[\w:-]{1,128}$/u.test(turn.id) || seen.has(turn.id)) return null;
    const answer = readChatAnswer(turn.answer);
    const steps = turn.steps.map(readChatStep);
    if (answer === undefined || steps.includes(null) || new Set(steps.map((step) => step.id)).size !== steps.length) return null;
    seen.add(turn.id);
    const openSteps = Object.fromEntries(steps.flatMap(({ id }) => {
      const open = turn.openSteps?.[id];
      return typeof open === "boolean" ? [[id, open]] : [];
    }));
    turns.push({ id: turn.id, question: turn.question,
      ...fields(turn, { sentAt: "number", workOpen: "boolean", retryOf: "string" }),
      steps, answer, ...(Object.keys(openSteps).length ? { openSteps } : {}) });
  }
  return { id: value.id, title: value.title, turns: turns.sort((left, right) => sentTime(left) - sentTime(right)),
    ...(typeof value.originalId === "string" && value.originalId && { originalId: value.originalId }),
    ...(value.archived === true && { archived: true }), ...(value.trashed === true && { trashed: true }) };
}

function chatContents(chat) {
  if (!chat) return null;
  const { archived, trashed, originalId, turns, ...content } = chat;
  return JSON.stringify({ ...content, id: originalId ?? chat.id, turns: turns.map(({ workOpen, openSteps, ...turn }) => turn) });
}

async function sha256(value) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export function exportChatBackup(chats) {
  return JSON.stringify({ format: BACKUP_FORMAT, version: 1, chats }, null, 2);
}

export async function importChatHistory(storage, json) {
  let contents;
  try {
    contents = JSON.parse(json);
  } catch {
    throw new Error("Файл не удалось прочитать как JSON.");
  }
  const backup = contents?.format === BACKUP_FORMAT;
  const documents = backup && contents.version === 1 ? contents.chats : backup ? null : [contents];
  const chats = Array.isArray(documents) ? documents.map(normalizeChat) : [];
  if (!chats.length || chats.includes(null)) throw new Error("В файле нет истории чатов EvoMind в поддерживаемом формате.");
  const records = await Promise.all(chats.map(async (chat) => {
    const serialized = chatContents(chat);
    return { chat, serialized, id: `restored-${await sha256(serialized)}` };
  }));
  const batchId = backup ? await sha256(JSON.stringify(records.map(({ id }) => id).sort())) : null;
  const existing = new Map(loadChatHistory(storage).map((chat) => [chat.id, chat]));
  const added = [];
  const ids = [];
  for (const { chat, serialized, id } of records) {
    const originalId = chat.originalId ?? chat.id;
    const original = existing.get(originalId) ?? existing.get(chat.id);
    if (original && chatContents(normalizeChat(original)) === serialized) {
      ids.push(original.id);
      continue;
    }
    ids.push(id);
    if (existing.has(id)) continue;
    const restored = { ...chat, id, originalId };
    added.push(restored);
    existing.set(id, restored);
  }
  if (added.length) {
    const key = backup ? BACKUP_PREFIX + batchId : chatKey(added[0].id, "import");
    storage.setItem(key, JSON.stringify(backup ? added : added[0]));
  }
  return { ids, added: added.length, present: records.length - added.length, backup };
}

function sentTime(turn) {
  return Number.isFinite(turn.sentAt) ? turn.sentAt : 0;
}

function applyView(turn, field, value) {
  if (field === "work") {
    turn.workOpen = value;
  } else if (field?.startsWith("step=")) {
    let stepId;
    try {
      stepId = decodeURIComponent(field.slice(5));
    } catch {
      return;
    }
    turn.openSteps = { ...turn.openSteps, [stepId]: value };
  }
}

function chatKey(chatId, suffix) {
  return `${CHAT_PREFIX}${encodeURIComponent(chatId)}/${suffix}`;
}

export function titleFromMessage(message) {
  return message.replace(/\s+/g, " ").slice(0, 70);
}

export function previewChatAnswer(chat) {
  const last = chat.turns.at(-1);
  if (!last) return "";
  if (!last.answer) return "Готовлю ответ…";
  if (last.answer.cancelled) return "Запрос остановлен";
  const text = [last.answer.presentation?.lead, last.answer.text]
    .find((value) => typeof value === "string" && value.trim());
  if (!text) return "";
  const firstLine = text.trim().split(/\r?\n/u, 1)[0].replace(/\s+/gu, " ");
  const characters = Array.from(firstLine);
  return characters.length > 120 ? characters.slice(0, 119).join("") + "…" : firstLine;
}

function answerSummary(answer) {
  if (answer?.presentation) {
    const { lead, explanation, tool_note } = answer.presentation;
    return [lead, explanation, tool_note].filter((text) => typeof text === "string" && text.trim()).join("\n");
  }
  return typeof answer?.text === "string" ? answer.text.split("\n\n````python", 1)[0] : "";
}

function compactText(text) {
  return text.replace(/\s+/gu, " ").trim();
}

export function searchText(text) {
  return compactText(text).toLocaleLowerCase("ru").replaceAll("ё", "е");
}

function searchExcerpt(text, start, count) {
  const from = Math.max(0, start - 30);
  const to = Math.min(text.length, start + count + 55);
  return `${from ? "…" : ""}${text.slice(from, to).trim()}${to < text.length ? "…" : ""}`;
}

export function searchChatHistory(chats, query) {
  const needle = searchText(query);
  return chats.flatMap((chat) => {
    const preview = previewChatAnswer(chat);
    if (!needle || searchText(chat.title).includes(needle)) return [{ chat, preview }];
    for (let index = chat.turns.length - 1; index >= 0; index -= 1) {
      const turn = chat.turns[index];
      for (const candidate of [turn.question, answerSummary(turn.answer)]) {
        const text = compactText(candidate);
        const start = searchText(text).indexOf(needle);
        if (start >= 0) return [{ chat, turnId: turn.id, preview: searchExcerpt(text, start, needle.length) }];
      }
    }
    return searchText(preview).includes(needle) ? [{ chat, preview }] : [];
  });
}

function contextTurn(turn, limits) {
  if (typeof turn?.question !== "string" || !turn.answer?.ok || turn.answer.webResult) return undefined;
  const result = turn.answer.numericResult ?? turn.answer.resultJson;
  const question = turn.question.trim();
  const answer = answerSummary(turn.answer).trim();
  if (!question || !answer) return undefined;
  const context = {
    question: Array.from(question).slice(0, limits.question).join(""),
    answer: Array.from(answer).slice(0, limits.answer).join(""),
  };
  if (typeof result === "string" && result.length <= limits.result) {
    try {
      JSON.parse(result);
      context.result = result;
    } catch {
      // Keep the visible answer usable when an older export lacks valid result JSON.
    }
  }
  return context;
}

function referencedTurns(question) {
  const text = searchText(question);
  const ordinalPrefixes = ["перв", "втор", "трет", "четверт", "пят", "шест", "седьм", "восьм", "девят", "десят"];
  const turns = new Set();
  for (const [, digits] of text.matchAll(/(?<![\p{L}\p{N}_])(?:ответ|ход)(?:а|е|у|ом)?(?:\s*[№#]\s*|\s+(?:номер\s+)?)([1-9]\d*)(?![\p{L}\p{N}_])/gu)) {
    turns.add(Number(digits));
  }
  for (const [, word] of text.matchAll(/(?<![\p{L}\p{N}_])(\p{L}+)\s+(?:ответ|ход)(?:а|е|у|ом)?(?![\p{L}\p{N}_])/gu)) {
    const index = ordinalPrefixes.findIndex((prefix) => word.startsWith(prefix));
    if (index >= 0) turns.add(index + 1);
  }
  return turns;
}

export function previousLocalTurn(chat, includeEarlier, beforeTurnId, question = "", maxEarlier = 2) {
  const end = beforeTurnId === undefined ? chat.turns.length : chat.turns.findIndex((turn) => turn.id === beforeTurnId);
  if (end < 1) return undefined;
  if (!includeEarlier) return contextTurn(chat.turns[end - 1], CONTEXT_LIMITS);
  const recent = [];
  for (let index = end - 1; index >= 0 && recent.length <= maxEarlier; index -= 1) {
    const context = contextTurn(chat.turns[index], recent.length ? EARLIER_CONTEXT_LIMITS : CONTEXT_LIMITS);
    if (context) recent.push({ turn: index + 1, ...context });
  }
  const [previous, ...earlier] = recent;
  if (!previous) return undefined;
  const selected = new Map();
  for (const turn of referencedTurns(question)) {
    if (turn >= previous.turn) continue;
    const context = contextTurn(chat.turns[turn - 1], EARLIER_CONTEXT_LIMITS);
    if (context) selected.set(turn, { turn, ...context });
    if (selected.size === maxEarlier) break;
  }
  for (const context of earlier) {
    if (selected.size === maxEarlier) break;
    selected.set(context.turn, context);
  }
  if (selected.size) previous.earlier = [...selected.values()].sort((a, b) => a.turn - b.turn);
  return previous;
}

export function editablePreview(turn) {
  const preview = turn?.answer?.ok && readWebResult(turn.answer.webResult);
  if (preview?.type === "html_card" && preview.html && preview.css) return preview;
  if (preview?.type === "site_preview" && preview.url) return preview;
  return undefined;
}

export function recentEditablePreview(chat, beforeTurnId, targetId) {
  if (targetId !== undefined) return editablePreview(chat.turns.find((turn) => turn.id === targetId));
  const end = beforeTurnId === undefined ? chat.turns.length : chat.turns.findIndex((turn) => turn.id === beforeTurnId);
  return end > 0 ? chat.turns.slice(Math.max(0, end - 3), end).reverse().map(editablePreview).find(Boolean) : undefined;
}

export function storeChatTitle(storage, chatId, title) {
  storage.setItem(chatKey(chatId, "title"), JSON.stringify(title));
}

export function storeChatArchived(storage, chatId, archived) {
  storage.setItem(chatKey(chatId, "archived"), JSON.stringify(archived));
}

export function storeChatTrashed(storage, chatId, trashed) {
  storage.setItem(chatKey(chatId, "trashed"), JSON.stringify(trashed));
}

export function storeChatTurn(storage, chatId, turn) {
  const { workOpen, openSteps, progress, ...record } = turn;
  storage.setItem(chatKey(chatId, `turn/${turn.id}`), JSON.stringify(record));
}

export function storeChatView(storage, chatId, turnId, isOpen, stepId) {
  const field = stepId === undefined ? "work" : `step=${encodeURIComponent(stepId)}`;
  storage.setItem(chatKey(chatId, `view/${turnId}/${field}`), JSON.stringify(isOpen));
}
