import assert from "node:assert/strict";
import { test } from "node:test";
import { streamSpaceEvents } from "../web/space-events.mjs";

function simulate(attempts, budgetEndpoint = true) {
  const calls = [];
  const budgets = [];
  const dependencies = [{ api_name: "respond_events" }];
  if (budgetEndpoint) dependencies.push({ api_name: "respond_events_budgeted" });
  const client = {
    config: { dependencies },
    submit(path, data) {
      calls.push([path, data]);
      return (async function* () {
        yield* attempts[calls.length - 1];
      })();
    },
  };
  async function collect() {
    const events = [];
    for await (const event of streamSpaceEvents(client, "Вопрос", (budget) => budgets.push(budget))) {
      events.push(event);
    }
    return events;
  }
  return { calls, budgets, collect };
}

const quotaError = (requested, remaining) => ({
  type: "status",
  stage: "error",
  message: `You have exceeded your GPU quota (${requested}s requested vs. ${remaining}s left).`,
});
const answer = { type: "data", data: [{ type: "answer", text: "Ответ", ok: true }] };

test("requests the 90 remaining seconds after a 180-second admission failure", async () => {
  const { calls, budgets, collect } = simulate([[quotaError(180, 90)], [answer]]);
  assert.deepEqual(await collect(), [answer]);
  assert.deepEqual(calls, [
    ["/respond_events", { message: "Вопрос" }],
    ["/respond_events_budgeted", { message: "Вопрос", gpu_seconds: 90 }],
  ]);
  assert.deepEqual(budgets, [90]);
});

test("accounts for higher GPU quota costs when the scheduler reports them", async () => {
  const { budgets, collect } = simulate([[quotaError(180, 90)], [quotaError(180, 90)], [answer]]);
  assert.deepEqual(await collect(), [answer]);
  assert.deepEqual(budgets, [90, 44]);
});

test("leaves room for quota rounding observed on the live Space", async () => {
  const { budgets, collect } = simulate([[quotaError(180, 51)], [quotaError(76, 51)], [answer]]);
  assert.deepEqual(await collect(), [answer]);
  assert.deepEqual(budgets, [51, 33]);
});

test("can retry if the scheduler rejects previously rounded equal values", async () => {
  const { budgets, collect } = simulate([[quotaError(51, 51)], [answer]]);
  assert.deepEqual(await collect(), [answer]);
  assert.deepEqual(budgets, [50]);
});

test("never reruns work after an EvoMind step was received", async () => {
  const step = { type: "data", data: [{ type: "step", title: "Разбираю запрос" }] };
  const { calls, collect } = simulate([[step, quotaError(180, 90)]]);
  await assert.rejects(collect, /quota/);
  assert.equal(calls.length, 1);
});

test("makes no retry without remaining time or support from the Space", async () => {
  for (const [remaining, supported] of [[0, true], [90, false]]) {
    const { calls, collect } = simulate([[quotaError(180, remaining)]], supported);
    await assert.rejects(collect, /quota/);
    assert.equal(calls.length, 1);
  }
});
