// Run with: node --test extension/tests/*.test.js   (Node's built-in runner, no npm install)
const test = require("node:test");
const assert = require("node:assert/strict");
const {
  idKeys, buildIndex, lookup, isLocalServer, tooltip, forChannel, slackTs, buildSlackIndex, slackLookup,
} = require("../match.js");

const HEX = "18c2f0a1b2c3d4e5";
const DEC = BigInt("0x" + HEX).toString();

test("idKeys normalizes Gmail's two thread-id spellings to the same hex key", () => {
  assert.deepEqual(idKeys(HEX.toUpperCase()), [HEX]);
  assert.deepEqual(idKeys(`#thread-f:${DEC}`), [HEX]);
  assert.deepEqual(idKeys(`thread-f:${DEC}`), [HEX]);
  assert.deepEqual(idKeys(DEC), [DEC, HEX]); // X-GM-THRID from an mbox import
});

test("idKeys ignores empty and junk input", () => {
  assert.deepEqual(idKeys(null), []);
  assert.deepEqual(idKeys(""), []);
  assert.deepEqual(idKeys("#thread-f:not-a-number"), []);
});

test("a gmail-sync item (hex thread id) matches a Gmail row", () => {
  const index = buildIndex([{ id: "m1", thread_id: HEX, score: 0.8, tier: "needs_you", why: "x" }]);
  assert.equal(lookup(index, [`#thread-f:${DEC}`]).id, "m1");
  assert.equal(lookup(index, [HEX]).id, "m1");
});

test("an mbox item (decimal X-GM-THRID) matches a Gmail row's legacy hex id", () => {
  const index = buildIndex([{ id: "<abc@x>", thread_id: DEC, score: 0.6, tier: "needs_you", why: "x" }]);
  assert.equal(lookup(index, [HEX]).id, "<abc@x>");
});

test("the highest-scoring item wins for a thread", () => {
  const index = buildIndex([
    { id: "a", thread_id: HEX, score: 0.3, tier: "worth_a_look", why: "" },
    { id: "b", thread_id: HEX, score: 0.9, tier: "needs_you", why: "" },
  ]);
  assert.equal(lookup(index, [HEX]).id, "b");
});

test("rows with no match, or no ids, return null", () => {
  const index = buildIndex([{ id: "m1", thread_id: HEX, score: 0.8, tier: "needs_you", why: "" }]);
  assert.equal(lookup(index, ["ffff"]), null);
  assert.equal(lookup(index, []), null);
  assert.equal(lookup(buildIndex(undefined), [HEX]), null);
});

test("isLocalServer only accepts plain http on this machine", () => {
  assert.ok(isLocalServer("http://127.0.0.1:8000"));
  assert.ok(isLocalServer("http://localhost:9000/"));
  assert.ok(!isLocalServer("https://127.0.0.1:8000"));
  assert.ok(!isLocalServer("http://example.com:8000"));
  assert.ok(!isLocalServer("http://127.0.0.1.evil.com"));
  assert.ok(!isLocalServer("http://user@127.0.0.1:8000"));
  assert.ok(!isLocalServer("http://127.0.0.1:8000/api?x=1"));
  assert.ok(!isLocalServer("not a url"));
});

test("tooltip explains the tier, score and reason", () => {
  const t = tooltip({ tier: "needs_you", score: 0.734, why: "Priya · asks you a direct question" });
  assert.equal(t, "Signal · Needs you (0.73) — Priya · asks you a direct question");
});

// ------------------------------------------------------------------ Slack
const TS = "1763139600.000200";
const PARENT = "1763139000.000100";

test("slackTs pulls the ts out of signalbox ids and Slack's data-item-key", () => {
  assert.equal(slackTs(`general-${TS}`), TS);      // signalbox id from an export: <channel>-<ts>
  assert.equal(slackTs(`D0123ABC-${TS}`), TS);
  assert.equal(slackTs(TS), TS);                   // data-item-key / thread_id
  assert.equal(slackTs("m0042"), null);
  assert.equal(slackTs("<abc@x.org>"), null);
  assert.equal(slackTs(null), null);
});

test("forChannel splits a mixed feed; items without a channel count as email", () => {
  const items = [{ id: "a", channel: "slack" }, { id: "b", channel: "email" }, { id: "c" }];
  assert.deepEqual(forChannel(items, "slack").map((i) => i.id), ["a"]);
  assert.deepEqual(forChannel(items, "email").map((i) => i.id), ["b", "c"]);
  assert.deepEqual(forChannel(undefined, "slack"), []);
});

test("a Slack item matches its own message row", () => {
  const index = buildSlackIndex([{ id: `general-${TS}`, thread_id: null, score: 0.8, tier: "needs_you", why: "" }]);
  assert.deepEqual(slackLookup(index, TS), { item: index.messages.get(TS), inThread: false });
  assert.equal(slackLookup(index, "1700000000.000001"), null);
  assert.equal(slackLookup(index, "date-divider"), null);
});

test("a thread reply that needs you also marks the thread's parent row", () => {
  const reply = { id: `dev-${TS}`, thread_id: PARENT, score: 0.9, tier: "needs_you", why: "" };
  const index = buildSlackIndex([reply]);
  assert.deepEqual(slackLookup(index, PARENT), { item: reply, inThread: true });
  assert.deepEqual(slackLookup(index, TS), { item: reply, inThread: false });
});

test("a parent's own score beats a reply's, and the highest reply wins", () => {
  const parent = { id: `dev-${PARENT}`, thread_id: PARENT, score: 0.3, tier: "worth_a_look", why: "" };
  const low = { id: "dev-1763139601.000001", thread_id: PARENT, score: 0.4, tier: "worth_a_look", why: "" };
  const high = { id: "dev-1763139602.000001", thread_id: PARENT, score: 0.95, tier: "needs_you", why: "" };
  let index = buildSlackIndex([low, high]);
  assert.equal(slackLookup(index, PARENT).item, high);
  index = buildSlackIndex([parent, low, high]);
  assert.deepEqual(slackLookup(index, PARENT), { item: parent, inThread: false });
});

test("email items in a mixed feed never match Slack rows", () => {
  const index = buildSlackIndex([{ id: "<abc@x.org>", thread_id: "18c2f0a1b2c3d4e5", score: 0.9, tier: "needs_you" }]);
  assert.equal(index.messages.size + index.threads.size, 0);
});
