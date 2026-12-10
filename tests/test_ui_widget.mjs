import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { widgetProgram } from "../web/ui-widget.mjs";
import { openWidgetDraft, uiCodeProposal, uiEditScreen } from "../web/ui-buttons.mjs";

// Only the literal test fixtures below are evaluated in Node. Real widget code runs in a browser worker.
function fixture(js) {
  let last;
  const self = { postMessage: (state) => { last = structuredClone(state); } };
  vm.runInNewContext(widgetProgram(js), { self });
  return (action, initial) => {
    self.onmessage({ data: { action, values: {}, initial } });
    return last;
  };
}

test("a widget that starts from its HTML value counts from the first click", () => {
  const dispatch = fixture("function update(a, v, s) { return a === 'add' ? {n:s.n+1} : s; }");
  assert.equal(dispatch("init", { n: 0 }).n, 0);
  assert.equal(dispatch("add").n, 1);
  assert.equal(dispatch("add").n, 2);
});

test("explicit init values win and an invalid calculation reports an error", () => {
  const dispatch = fixture("function update(a, v, s) { return {n:a === 'init' ? 42 : NaN}; }");
  assert.equal(dispatch("init", { n: 0 }).n, 42);
  assert.throws(() => dispatch("calculate"), /число/);
});

test("follow-up context carries the whole active widget proposal including sibling changes", () => {
  const revision = "a".repeat(64);
  const move = { op: "move_block", id: "sidebar", placement: "right" };
  const changes = [move, { op: "add_block", block: { type: "widget", title: "Конвертер" } }];
  const proposal = { revision, changes, diff: "not needed by the model" };
  assert.deepEqual(openWidgetDraft({ proposal, screen: {} }), { revision, changes });
  assert.equal(openWidgetDraft(null), undefined);
  assert.equal(openWidgetDraft({ proposal }), undefined);
  assert.equal(openWidgetDraft({ proposal: { revision, changes: [move] }, screen: {} }), undefined);
});

test("extensions round-trip on the same layout block and a malformed import is rejected", () => {
  const source = { html: "<output>0</output>", css: "output{color:red}", js: "function update(){return {}}" };
  const block = { ...source, title: "Пример", type: "widget", placement: "chat_bottom", extensions: [source] };
  assert.deepEqual(uiEditScreen({ layout: { blocks: [block] } }).layout.blocks, [block]);
  const proposal = { revision: "a".repeat(64), file: "web/local-ui-buttons.mjs", diff: "",
    changes: [{ op: "add_block", block: { ...block, extensions: {} } }] };
  assert.equal(uiCodeProposal(proposal), undefined);
});
