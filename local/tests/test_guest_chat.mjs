import assert from "node:assert/strict";
import { test } from "node:test";

import { guestEvents } from "../web/guest-chat.mjs";

const ticket = "a".repeat(32);
const steps = { type: "step", id: 1, status: "running", title: "Выполняю" };
const answer = { type: "answer", ok: true, text: "Готово." };

test("continues polling the same guest job and cursor after temporary failures", async (t) => {
  t.mock.method(globalThis, "setTimeout", (callback) => queueMicrotask(callback));
  let polls = 0;
  const fetch = t.mock.method(globalThis, "fetch", async (url) => {
    if (url === "/api/chat") return Response.json({ ticket });
    polls++;
    assert.equal(url, `/api/chat?ticket=${ticket}&cursor=${polls === 1 ? 0 : 1}`);
    if (polls === 1) return Response.json({ state: "running", events: [steps], cursor: 1 });
    if (polls === 2) throw new TypeError("Network connection interrupted");
    if (polls === 3) return new Response(null, { status: 503 });
    if (polls === 4) return Response.json([]);
    return Response.json({ state: "done", events: [null, answer], cursor: 3 });
  });
  const updates = [];
  for await (const event of guestEvents("Посчитай")) {
    if (event.type === "data") updates.push(event.data[0]);
  }
  assert.deepEqual(updates, [steps, answer]);
  assert.equal(fetch.mock.calls.filter(({ arguments: [url] }) => url === "/api/chat").length, 1);
  assert.equal(polls, 5);
});

test("does not retry an expired guest ticket", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async (url) => url === "/api/chat"
    ? Response.json({ ticket }) : new Response(null, { status: 404 }));
  await assert.rejects(guestEvents("Посчитай").next(), /Запрос больше недоступен/u);
  assert.equal(fetch.mock.callCount(), 2);
});

test("limits repeated failures while polling so the interface can display the error", async (t) => {
  t.mock.method(globalThis, "setTimeout", (callback) => queueMicrotask(callback));
  const fetch = t.mock.method(globalThis, "fetch", async (url) => url === "/api/chat"
    ? Response.json({ ticket }) : new Response(null, { status: 502 }));
  await assert.rejects(guestEvents("Посчитай").next(), /Связь с домашней GPU прервалась/u);
  assert.equal(fetch.mock.callCount(), 5);
});
