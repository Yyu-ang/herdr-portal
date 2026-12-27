const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../board/web/app.js"), "utf8");
const state = { selected: { pane_id: "p1" } };
const elements = {};
const context = {
  state,
  $: id => elements[id] ??= { focus() {}, value: "draft" },
  findItem: pane_id => ({ pane_id, kind: "agent" }),
  apiFetch: async () => ({ ok: false, json: async () => ({delivery_state: "delivery_unknown", error: "check pane"}) }),
  setHint: text => context.hint = text,
  load: () => context.syncComposer(),
  updateOutput() {},
};
for (const [start, end] of [["function syncComposer", "function updateOutput"], ["async function sendMessage", "function autosize"]]) {
  vm.runInNewContext(source.slice(source.indexOf(start), source.indexOf(end)), context);
}
(async () => {
  await context.sendMessage();
  context.syncComposer();
  assert.equal(context.hint, "check pane");
  assert.equal(elements["composer-input"].value, "draft");
  state.selected = { pane_id: "p2" };
  context.syncComposer();
  assert.notEqual(context.hint, "check pane");
})();
