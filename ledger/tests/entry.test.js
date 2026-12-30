const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {test} = require("node:test");
const {runInNewContext} = require("node:vm");

const page = {document: {querySelector: () => null}};
runInNewContext(readFileSync(require.resolve("../static/ledger/entry.js"), "utf8"), page);

test("메모에서 원 단위 정수만 부호를 유지해 합산한다", () => {
  assert.equal(page.memoAmount("12월 30일 점심 8,000원,커피4500 원\n할인 -1,500원"), 11000n);
  assert.equal(page.memoAmount("환불 -2500원"), -2500n);
  assert.equal(page.memoAmount("1,000원,500원 -1500원"), 0n);
  assert.equal(page.memoAmount("2명 3000 1만원 3천원 1.5원 12,34원"), null);
});
