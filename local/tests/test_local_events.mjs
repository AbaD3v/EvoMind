import assert from "node:assert/strict";
import { test } from "node:test";

import { streamLocalEvents } from "../web/local-events.mjs";

const step = { type: "step", id: 1, status: "running", title: "Думаю" };
const answer = { type: "answer", ok: true, text: "Готово." };
const ndjson = (...frames) => frames.map((frame) => `${JSON.stringify(frame)}\n`).join("");

test("reconnects to the same local request after a truncated response", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    calls.push(url);
    if (url === "/api/chat") {
      assert.equal(JSON.parse(options.body).request_id, "request-1");
      return new Response(ndjson(step) + '{"type":"ans');
    }
    return new Response(ndjson(null, step, answer));
  });
  const updates = [];
  let reconnects = 0;
  for await (const event of streamLocalEvents("Посчитай", "request-1", undefined, undefined, {
    onReconnect: () => {
      reconnects++;
      updates.length = 0;
    },
  })) updates.push(event.data[0]);
  assert.deepEqual(calls, ["/api/chat", "/api/chat/resume?request_id=request-1"]);
  assert.equal(reconnects, 1);
  assert.deepEqual(updates, [step, answer]);
});

test("keeps the local busy response and does not try to resume a rejected request", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => new Response(
    JSON.stringify({ error: "Модель занята." }), { status: 409 },
  ));
  const stream = streamLocalEvents("Посчитай", "request-2", undefined, undefined, {
    onReconnect: () => assert.fail("A rejected request cannot be resumed"),
  });
  await assert.rejects(stream.next(), { message: "Модель занята.", status: 409 });
  assert.equal(fetch.mock.callCount(), 1);
});

test("retries an unaccepted request while the cancelled model is winding down", async (t) => {
  const delays = [];
  t.mock.method(globalThis, "setTimeout", (callback, delay) => {
    delays.push(delay);
    queueMicrotask(callback);
  });
  const payloads = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url, "/api/chat");
    assert.equal(options.method, "POST");
    payloads.push(JSON.parse(options.body));
    if (payloads.length < 3) return Response.json({ code: "model_stopping" }, { status: 409 });
    return new Response(ndjson(answer));
  });
  const updates = [];
  for await (const event of streamLocalEvents("12+2", "after-cancel")) updates.push(event);
  assert.deepEqual(updates, [{ type: "status", stage: "stopping_previous" }, { type: "data", data: [answer] }]);
  assert.deepEqual(delays, [250, 500]);
  assert.deepEqual(payloads, Array(3).fill({ message: "12+2", request_id: "after-cancel" }));
});

test("shows the local server's validation message", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json(
    { error: "Не удалось прочитать контекст запроса." }, { status: 400 },
  ));
  const stream = streamLocalEvents("Посчитай", "bad-context", undefined, undefined, {
    onReconnect: () => assert.fail("Validation errors cannot be resumed"),
  });
  await assert.rejects(stream.next(), { message: "Не удалось прочитать контекст запроса.", status: 400 });
  assert.equal(fetch.mock.callCount(), 1);
});

test("stops reconnecting when the replay also ends without a final answer", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => new Response(""));
  const stream = streamLocalEvents("Посчитай", "request-3", undefined, undefined, {
    resume: true,
    onReconnect: () => {},
  });
  await assert.rejects(stream.next(), /до получения ответа/);
  assert.deepEqual(fetch.mock.calls.map(({ arguments: args }) => args[0]), [
    "/api/chat/resume?request_id=request-3", "/api/chat/resume?request_id=request-3",
  ]);
});
