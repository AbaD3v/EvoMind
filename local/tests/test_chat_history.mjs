import assert from "node:assert/strict";
import { test } from "node:test";

import { createChatDrafts } from "../web/chat-drafts.mjs";
import {
  exportChatBackup, importChatHistory, isChatHistoryKey, loadChatHistory, previewChatAnswer, previousLocalTurn,
  recentEditablePreview, searchChatHistory, storeChatArchived, storeChatTitle, storeChatTrashed, storeChatTurn, storeChatView,
} from "../web/chat-history.mjs";

test("a revision can target an older card while follow-ups use the recent card", () => {
  const card = (title) => ({ type: "html_card", title, url: "", html: "<p>Card</p>", css: "p {}", height: 260 });
  const original = { id: "original", answer: { ok: true, webResult: card("Original") } };
  const revised = { id: "revised", answer: { ok: true, webResult: card("Revised") } };
  const chat = { turns: [original, revised, { id: "text", answer: { ok: true } }] };
  assert.equal(recentEditablePreview(chat).title, "Revised");
  assert.equal(recentEditablePreview(chat, "revised").title, "Original");
  assert.equal(recentEditablePreview(chat, undefined, "original").title, "Original");
  assert.equal(recentEditablePreview({ turns: [] }, undefined, "original"), undefined);
});

class MemoryStorage {
  records = new Map();

  get length() { return this.records.size; }
  key(index) { return [...this.records.keys()][index] ?? null; }
  getItem(key) { return this.records.get(key) ?? null; }
  setItem(key, value) { this.records.set(key, value); }
  removeItem(key) { this.records.delete(key); }
}

test("saves chats from stale tabs and keeps legacy history byte-for-byte", () => {
  const storage = new MemoryStorage();
  const oldTurn = { id: "old", question: "Число 4", steps: [], answer: { text: "4", ok: true } };
  const oldHistory = JSON.stringify([{ id: "legacy", title: "Старый чат", turns: [oldTurn] }]);
  storage.setItem("evomind.chats.v1", oldHistory);
  const first = { id: "one", question: "Первый запрос", sentAt: 1, steps: [], answer: null };
  const second = { id: "two", question: "Второй запрос", sentAt: 2, steps: [], answer: null };
  storeChatTurn(storage, "first-chat", first);
  storeChatTurn(storage, "second-chat", { ...second, answer: { text: "Второй ответ", ok: true } });
  storeChatTurn(storage, "first-chat", { ...first, answer: { text: "Первый ответ", ok: true } });

  const chats = loadChatHistory(storage);
  assert.deepEqual(chats.map((chat) => chat.title), ["Второй запрос", "Первый запрос", "Старый чат"]);
  assert.deepEqual(chats.map((chat) => chat.turns[0].answer.text), ["Второй ответ", "Первый ответ", "4"]);
  assert.equal(storage.getItem("evomind.chats.v1"), oldHistory);
});

test("recovers readable parts of a legacy turn without changing its stored data", () => {
  const storage = new MemoryStorage();
  const turn = { id: "old", question: "Проверь расчёт", steps: [null,
    { id: 1, status: "success", title: "Готово", details: [null, { label: "Результат", text: "4" }] },
  ], answer: "A damaged answer" };
  const oldHistory = JSON.stringify([{ id: "legacy", title: "Старый чат", turns: [turn] }]);
  storage.setItem("evomind.chats.v1", oldHistory);
  const [restored] = loadChatHistory(storage)[0].turns;
  assert.equal(restored.question, turn.question);
  assert.deepEqual(restored.steps, [{ type: "step", id: 1, title: "Готово", status: "success",
    details: [{ label: "Результат", text: "4" }] }]);
  assert.deepEqual(restored.answer, { text: "Не удалось прочитать сохранённый ответ.", ok: false });
  assert.equal(storage.getItem("evomind.chats.v1"), oldHistory);
});

test("a late answer in one tab preserves a rename, another reply and open steps", () => {
  const storage = new MemoryStorage();
  const first = { id: "one", question: "Первый запрос", sentAt: 1, steps: [], answer: null };
  const second = { id: "two", question: "Второй запрос", sentAt: 2, steps: [],
    answer: { text: "Второй ответ", ok: true } };
  storeChatTurn(storage, "same", first);
  storeChatView(storage, "same", first.id, true);
  storeChatView(storage, "same", first.id, false, "chain/step:1");
  storeChatTitle(storage, "same", "Новое имя");
  storeChatTurn(storage, "same", second);
  storeChatTurn(storage, "same", { ...first, answer: { text: "Первый ответ", ok: true } });

  const [chat] = loadChatHistory(storage);
  assert.equal(chat.title, "Новое имя");
  assert.deepEqual(chat.turns, [
    { ...first, answer: { text: "Первый ответ", ok: true }, workOpen: true, openSteps: { "chain/step:1": false } },
    second,
  ]);
});

test("archives a legacy chat independently of its replies and keeps that state in backups", async () => {
  const storage = new MemoryStorage();
  const original = { id: "legacy", title: "Старый расчёт", turns: [
    { id: "first", question: "Дважды два", steps: [], answer: { text: "4", ok: true } },
  ] };
  const legacy = JSON.stringify([original]);
  storage.setItem("evomind.chats.v1", legacy);
  storeChatArchived(storage, original.id, true);
  assert.ok(isChatHistoryKey(storage.key(1)));

  const reply = { id: "second", question: "Теперь утрой", sentAt: 2, steps: [], answer: { text: "12", ok: true } };
  storeChatTurn(storage, original.id, reply);
  const expected = { ...original, turns: [original.turns[0], reply] };
  assert.deepEqual(loadChatHistory(storage), [{ ...expected, archived: true }]);
  assert.equal(storage.getItem("evomind.chats.v1"), legacy);

  const backup = exportChatBackup(loadChatHistory(storage));
  const destination = new MemoryStorage();
  const { ids: [id], added } = await importChatHistory(destination, backup);
  assert.equal(added, 1);
  assert.deepEqual(loadChatHistory(destination), [{ ...expected, id, originalId: original.id, archived: true }]);
  storeChatArchived(destination, id, false);
  assert.equal((await importChatHistory(destination, backup)).present, 1);
  assert.deepEqual(loadChatHistory(destination), [{ ...expected, id, originalId: original.id }]);

  const roundTrip = exportChatBackup(loadChatHistory(destination));
  assert.deepEqual(await importChatHistory(storage, roundTrip), { ids: [original.id], added: 0, present: 1, backup: true });
  assert.deepEqual(loadChatHistory(storage), [{ ...expected, archived: true }]);
  storeChatArchived(storage, original.id, false);
  assert.deepEqual(loadChatHistory(storage), [expected]);
});

test("restores a trashed chat to its original folder and keeps replies received in the meantime", async () => {
  const source = new MemoryStorage();
  const chatId = "archived-chat";
  const turn = { id: "answer", question: "Сколько будет дважды два?", steps: [], answer: { text: "4", ok: true } };
  storeChatTurn(source, chatId, { ...turn, answer: null });
  storeChatArchived(source, chatId, true);
  storeChatTrashed(source, chatId, true);
  assert.ok(isChatHistoryKey(source.key(2)));
  storeChatTurn(source, chatId, turn);
  const [trashed] = loadChatHistory(source);
  assert.equal(trashed.trashed, true);
  assert.equal(trashed.archived, true);
  assert.deepEqual(trashed.turns, [turn]);

  const destination = new MemoryStorage();
  const backup = exportChatBackup([trashed]);
  const { ids: [id] } = await importChatHistory(destination, backup);
  assert.equal(loadChatHistory(destination)[0].trashed, true);
  storeChatTrashed(destination, id, false);
  const { trashed: _, ...restored } = trashed;
  assert.deepEqual(loadChatHistory(destination), [{ ...restored, id, originalId: chatId }]);
  assert.equal((await importChatHistory(destination, backup)).present, 1);
  assert.deepEqual(loadChatHistory(destination), [{ ...restored, id, originalId: chatId }]);
});

test("summarizes the latest answer, cancellation, or pending request", () => {
  const first = { answer: { text: "Результат — 21.\nОбъяснение." } };
  const last = { answer: { presentation: { lead: "Результат — 8." }, text: "Полный ответ." } };
  assert.equal(previewChatAnswer({ turns: [first] }), "Результат — 21.");
  assert.equal(previewChatAnswer({ turns: [first, last] }), "Результат — 8.");
  assert.equal(previewChatAnswer({ turns: [first, { answer: { cancelled: true } }] }), "Запрос остановлен");
  assert.equal(previewChatAnswer({ turns: [first, { answer: null }] }), "Готовлю ответ…");
  assert.equal(previewChatAnswer({ turns: [{ answer: { text: "🙂".repeat(200) } }] }), "🙂".repeat(119) + "…");
});

test("finds older questions and visible answers in a chat and shows the matching turn", () => {
  const chat = { id: "one", title: "Математика", turns: [
    { id: "older", question: "Как пересчитать отчёт по делению?", answer: { ok: true, presentation: {
      lead: "Результат — 0.", tool_note: "Я использовал инструмент «Остаток от деления»." } } },
    { id: "middle", question: "Покажи реализацию", answer: { ok: true,
      text: "Функция готова.\n\n````python\ninternal_identifier = 1\n````" } },
    { id: "latest", question: "Ответь готово", answer: { ok: true, text: "Готово" } },
  ] };
  assert.deepEqual(searchChatHistory([chat], "МАТЕМАТИКА"), [{ chat, preview: "Готово" }]);
  assert.equal(searchChatHistory([chat], "пересчитать отчет")[0].turnId, "older");
  assert.match(searchChatHistory([chat], "отчет")[0].preview, /отчёт/u);
  const [result] = searchChatHistory([chat], "ИСПОЛЬЗОВАЛ   ИНСТРУМЕНТ");
  assert.equal(result.turnId, "older");
  assert.match(result.preview, /Остаток от деления/u);
  assert.deepEqual(searchChatHistory([chat], "internal_identifier"), []);
});

test("restores the selected chat and its draft only in the same tab", () => {
  const tab = new MemoryStorage();
  const first = createChatDrafts(() => tab);
  first.selectChat("older-chat");
  first.rememberDraft("older-chat", "Продолжи старый расчёт.");
  first.rememberDraft("new", "Черновик нового чата.");
  first.rememberRequest("pending-request");

  const reloaded = createChatDrafts(() => tab);
  assert.equal(reloaded.selectedChat(), "older-chat");
  assert.equal(reloaded.pendingRequestId(), "pending-request");
  assert.equal(reloaded.draftFor("older-chat"), "Продолжи старый расчёт.");
  assert.equal(reloaded.draftFor("new"), "Черновик нового чата.");
  const otherTab = new MemoryStorage();
  const another = createChatDrafts(() => otherTab);
  assert.equal(another.selectedChat(), null);
  assert.equal(another.pendingRequestId(), null);
  assert.equal(another.draftFor("older-chat"), "");
  reloaded.rememberDraft("older-chat", "");
  assert.equal(first.draftFor("older-chat"), "");
  assert.equal(first.draftFor("new"), "Черновик нового чата.");
  reloaded.rememberRequest(null);
  assert.equal(first.pendingRequestId(), null);
});

test("keeps earlier successful calculations in bounded local chat context", () => {
  const chat = { turns: [
    { question: "Умножь 13 на 4.", answer: { ok: true, text: "Результат — 52.", numericResult: "52" } },
    { question: "Покажи страницу.", answer: { ok: true, text: "Нашёл страницу.", webResult: {} } },
    { question: "Ответь одним словом.", answer: { ok: true, text: "готово" } },
    { question: "Несостоявшийся запрос.", answer: { ok: false, text: "Запрос остановлен." } },
  ] };
  assert.equal(previousLocalTurn(chat, false), undefined);
  assert.deepEqual(previousLocalTurn(chat, true), {
    turn: 3, question: "Ответь одним словом.", answer: "готово",
    earlier: [{ turn: 1, question: "Умножь 13 на 4.", answer: "Результат — 52.", result: "52" }],
  });
  assert.equal(previousLocalTurn({ turns: [] }, true), undefined);
});

test("keeps exact result JSON through chat import and excludes oversized or invalid values", async () => {
  const storage = new MemoryStorage();
  const serialized = '{"text":" a\\n ","n":9007199254740993,"ok":false}';
  const chat = { id: "typed", title: "Объект", turns: [
    { id: "first", question: "Верни объект.", steps: [], answer: { text: "Готово.", ok: true, resultJson: serialized } },
  ] };
  await importChatHistory(storage, JSON.stringify(chat));
  const [restored] = loadChatHistory(storage);
  assert.equal(previousLocalTurn(restored, true).result, serialized);
  for (const value of ['""', "false", "null", JSON.stringify(" строка\n ")]) {
    restored.turns[0].answer.resultJson = value;
    assert.equal(previousLocalTurn(restored, true).result, value);
  }
  for (const value of ["broken", JSON.stringify("x".repeat(1200))]) {
    restored.turns[0].answer.resultJson = value;
    assert.equal(previousLocalTurn(restored, true).result, undefined);
  }
});

test("includes explicitly referenced old answers without increasing the context window", () => {
  const chat = { turns: [52, 7, 10, 11, 13].map((value, index) => ({
    id: `turn-${index + 1}`, question: `Задача ${index + 1}`,
    answer: { ok: true, text: `Результат — ${value}.`, numericResult: String(value) },
  })) };
  const contextFor = (question, beforeTurnId) => previousLocalTurn(chat, true, beforeTurnId, question);
  for (const question of ["Утрой результат первого ответа.", "Используй ответ №1.", "Возьми данные из хода номер 1.",
    "Примени инструмент к результату ответа №1."]) {
    const context = contextFor(question);
    assert.equal(context.turn, 5);
    assert.deepEqual(context.earlier.map((item) => [item.turn, item.result]), [[1, "52"], [4, "11"]]);
  }
  assert.deepEqual(contextFor("Сложи первый ответ и ответ №2.").earlier.map((item) => item.turn), [1, 2]);
  assert.deepEqual(contextFor("Удвой результат первого шага.").earlier.map((item) => item.turn), [3, 4]);
  assert.deepEqual(contextFor("Утрой результат первого ответа.", "turn-5").earlier.map((item) => item.turn), [1, 3]);
  assert.deepEqual(contextFor("Возьми ответ №5.", "turn-5").earlier.map((item) => item.turn), [2, 3]);
});

test("retries take context from before the original turn after further replies", () => {
  const answer = (value) => ({ text: `Результат — ${value}.`, ok: true, numericResult: value });
  const latestRetry = { id: "retry", retryOf: "failed", question: "Удвой ответ", answer: { text: "Ошибка", ok: false } };
  const chat = { turns: [
    { id: "first", question: "Начальный результат", answer: answer("5") },
    { id: "failed", question: "Удвой ответ", answer: { text: "Ошибка", ok: false } },
    { id: "newer", question: "Поздний результат", answer: answer("11") },
    latestRetry,
  ] };
  assert.equal(previousLocalTurn(chat, true).result, "11");
  assert.equal(previousLocalTurn(chat, true, latestRetry.retryOf).result, "5");
  assert.equal(previousLocalTurn(chat, false, latestRetry.retryOf).result, "5");
  assert.equal(previousLocalTurn(chat, true, "first"), undefined);
  assert.equal(previousLocalTurn(chat, true, "missing"), undefined);
});

test("restores an exported chat atomically and preserves local edits across repeated imports", async () => {
  const storage = new MemoryStorage();
  const first = {
    id: "first", sentAt: 1, question: "Двойная ширина интервала", workOpen: true, openSteps: { 1: true, 2: false },
    steps: [
      { type: "step", id: 1, group: true, title: "Ход работы", status: "success", details: [] },
      { type: "step", id: 2, parent_id: 1, title: "Результат", tool_name: "Умножение", status: "success",
        details: [{ label: "Результат", text: "14", code: true }] },
    ],
    answer: { text: "Результат — 14.", ok: true, numericResult: "14", workflowDraft: "{\"steps\":[]}",
      presentation: { lead: "Результат — 14.", tool_note: "Умножение" },
      toolRefs: [{ tool_id: "math:multiply", version: 1, name: "Умножение", step: 2,
        arguments_json: '{"a":9007199254740993,"b":2}' }] },
  };
  const source = { id: "source", title: "Интервалы", turns: [first] };
  storeChatTurn(storage, "source", first);
  storeChatTitle(storage, "source", source.title);
  assert.deepEqual(await importChatHistory(storage, JSON.stringify(source)), {
    ids: ["source"], added: 0, present: 1, backup: false,
  });

  storeChatTitle(storage, "source", "Текущая версия");
  const originalRecords = [...storage.records];
  const restored = await importChatHistory(storage, JSON.stringify(source));
  const [restoredId] = restored.ids;
  assert.equal(restored.added, 1);
  assert.deepEqual([...storage.records].slice(0, 2), originalRecords);
  assert.ok(isChatHistoryKey(storage.key(2)));
  assert.deepEqual(loadChatHistory(storage).find((chat) => chat.id === restoredId),
    { ...source, id: restoredId, originalId: source.id });

  storeChatView(storage, restoredId, first.id, false);
  storeChatTitle(storage, restoredId, "Моя копия");
  const next = { id: "second", sentAt: 2, question: "Теперь утрой", steps: [], answer: { text: "42", ok: true } };
  storeChatTurn(storage, restoredId, next);
  assert.deepEqual(await importChatHistory(storage, JSON.stringify(source, null, 2)), { ...restored, added: 0, present: 1 });
  const [copied, original] = loadChatHistory(storage);
  assert.equal(copied.title, "Моя копия");
  assert.deepEqual(copied.turns, [{ ...first, workOpen: false }, next]);
  assert.equal(original.title, "Текущая версия");
});

test("rejects a malformed import and handles a storage failure without a partial chat", async () => {
  const storage = new MemoryStorage();
  await assert.rejects(importChatHistory(storage, "{invalid"), /JSON/u);
  const turn = { id: "first", question: "Привет", steps: [{ id: 1 }], answer: { text: "Привет", ok: true } };
  const file = { id: "copy", title: "Чат", turns: [turn] };
  await assert.rejects(importChatHistory(storage, JSON.stringify(file)), /формате/u);
  assert.equal(storage.length, 0);

  turn.steps = [];
  storage.setItem = () => { throw new DOMException("Full", "QuotaExceededError"); };
  await assert.rejects(importChatHistory(storage, JSON.stringify(file)), { name: "QuotaExceededError" });
  assert.equal(storage.length, 0);
});

test("restores a whole-history backup in one write and merges overlapping copies", async () => {
  const source = new MemoryStorage();
  const makeTurn = (id, sentAt) => ({ id, sentAt, question: id, steps: [], answer: { text: id, ok: true } });
  storeChatTurn(source, "one", makeTurn("first", 1));
  storeChatTurn(source, "two", makeTurn("second", 2));
  storeChatTurn(source, "three", makeTurn("third", 3));
  const [third, second, first] = loadChatHistory(source);
  const destination = new MemoryStorage();
  storeChatTurn(destination, first.id, first.turns[0]);
  const archive = exportChatBackup([first, second, third]);
  const merged = await importChatHistory(destination, archive);
  assert.equal(merged.added, 2);
  assert.equal(merged.present, 1);
  assert.equal(destination.length, 2);
  assert.ok(isChatHistoryKey(destination.key(1)));
  assert.deepEqual(loadChatHistory(destination).map(({ id, title }) => [id, title]),
    [[merged.ids[2], third.title], [merged.ids[1], second.title], [first.id, first.title]]);

  storeChatTitle(destination, merged.ids[1], "Новое название");
  storeChatTurn(destination, merged.ids[1], makeTurn("follow-up", 4));
  assert.equal((await importChatHistory(destination, archive)).present, 3);
  assert.equal((await importChatHistory(destination, JSON.stringify(second))).added, 0);
  assert.equal(loadChatHistory(destination)[0].title, "Новое название");
  assert.equal(loadChatHistory(destination)[0].turns.length, 2);

  const before = [...destination.records];
  await assert.rejects(importChatHistory(destination, exportChatBackup([first, { ...third, turns: [] }])), /формате/u);
  assert.deepEqual([...destination.records], before);
});
