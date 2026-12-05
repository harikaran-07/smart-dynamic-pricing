/* test_auto_restore.js — verifies:
 *   1. CSV formula-injection protection on exported CSVs (= + - @ prefixed with ')
 *   2. 404 -> silent auto re-upload -> retry once with new dataset_id
 */
"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..");

function makeDom() {
  const els = new Map();
  function makeEl(id) {
    return {
      id,
      value: "",
      textContent: "",
      innerHTML: "",
      style: {},
      className: "",
      disabled: false,
      classList: { toggle() {}, add() {}, remove() {} },
      setAttribute() {},
      getAttribute() { return ""; },
      addEventListener() {},
      querySelector() { return makeEl(""); },
      querySelectorAll() { return []; },
      appendChild() {},
      add() {},
      remove() {},
    };
  }
  const doc = {
    getElementById(id) {
      if (!els.has(id)) els.set(id, makeEl(id));
      return els.get(id);
    },
    createElement() { return makeEl(""); },
    querySelector() { return makeEl(""); },
    querySelectorAll() { return []; },
    addEventListener() {},
    dispatchEvent() {},
    head: { appendChild() {} },
    body: { appendChild() {} },
  };
  return doc;
}

// 1. Test formula-injection protection in engine.js
const engine = require(path.join(ROOT, "dashboard/engine.js"));
const unsafeCsv = engine.toCSV(
  ["product", "note"],
  [
    ["=CMD()", "+123", ],
    ["-1+1", "@SUM(A1)"],
    ["normal", 42],
  ],
  { formulaSafe: true }
);
const lines = unsafeCsv.split("\n");
assert(lines[1].startsWith("'=CMD(),'+123"), "prefixes = and + with quote: " + lines[1]);
assert(lines[2].startsWith("'-1+1,'@SUM"), "prefixes - and @ with quote: " + lines[2]);
assert(lines[3] === "normal,42", "leaves safe cells untouched: " + lines[3]);
console.log("  ✓ CSV formula-injection protection prefixes = + - @ with '");

// 2. Test 404 -> auto re-upload -> retry once using index.html's api() + upload.js restoreDataset()
(async () => {
  const html = fs.readFileSync(path.join(ROOT, "dashboard/index.html"), "utf8");
  const scriptMatches = html.match(/<script>([\s\S]*?)<\/script>/g);
  assert(scriptMatches && scriptMatches.length >= 1, "inline script found in index.html");
  const inlineJs = scriptMatches[scriptMatches.length - 1].replace(/^<script>|<\/script>$/g, "");

  const fetchCalls = [];
  let portfolioAttempts = 0;

  const mockFetch = async (url, opts) => {
    fetchCalls.push({ url, method: (opts && opts.method) || "GET", body: opts && opts.body });
    if (url.endsWith("/api/health")) {
      return { ok: true, status: 200, headers: { get: () => null }, text: async () => JSON.stringify({ status: "ok" }) };
    }
    if (url.endsWith("/api/dataset/upload")) {
      return {
        ok: true,
        status: 200,
        headers: { get: () => null },
        json: async () => ({ dataset_id: "restored-id-999", filename: "sales.csv", rows: 10 }),
      };
    }
    if (url.endsWith("/api/pricing/portfolio")) {
      portfolioAttempts += 1;
      if (portfolioAttempts === 1) {
        return {
          ok: false,
          status: 404,
          statusText: "Not Found",
          headers: { get: () => null },
          text: async () => JSON.stringify({ detail: "Dataset not found — upload it again." }),
        };
      }
      const sent = JSON.parse(opts.body);
      assert.strictEqual(sent.dataset_id, "restored-id-999", "retry uses restored dataset_id");
      return {
        ok: true,
        status: 200,
        headers: { get: () => null },
        text: async () => JSON.stringify({ items: [{ product: "P1" }] }),
      };
    }
    throw new Error("Unexpected fetch: " + url);
  };

  const sandbox = {
    window: null,
    document: makeDom(),
    location: { hash: "" },
    history: {},
    localStorage: { getItem: () => null, setItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    fetch: mockFetch,
    FormData: class { constructor() { this.items = []; } append(k, v, n) { this.items.push([k, v, n]); } },
    Blob: class { constructor(parts, opts) { this.parts = parts; this.opts = opts; } },
    AbortController: class { constructor() { this.signal = {}; } abort() {} },
    CustomEvent: class { constructor(n, d) { this.name = n; this.detail = d; } },
    Option: class { constructor(t, v) { this.text = t; this.value = v; } },
    PricingData: engine,
    setTimeout,
    clearTimeout,
    console,
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;

  vm.runInNewContext(fs.readFileSync(path.join(ROOT, "dashboard/upload.js"), "utf8"), sandbox);
  vm.runInNewContext(inlineJs, sandbox);

  // Seed cached CSV and stale datasetId
  await sandbox.PricingUI.saveCachedCsv("product_id,date,price,units_sold\nP1,2025-01-01,20,100\n", "sales.csv");
  sandbox.PricingBackend = { datasetId: "stale-id-000", fileName: "sales.csv" };

  const res = await sandbox.PricingApi.api("/api/pricing/portfolio", {
    dataset_id: "stale-id-000",
    objective: "profit",
    top: 10,
  });

  assert.strictEqual(portfolioAttempts, 2, "portfolio called twice (404 then retry)");
  assert(fetchCalls.some((c) => c.url.endsWith("/api/dataset/upload")), "auto re-upload triggered");
  assert.strictEqual(sandbox.PricingBackend.datasetId, "restored-id-999", "PricingBackend.datasetId updated");
  assert.strictEqual(res.items[0].product, "P1", "retried call returned data");
  console.log("  ✓ 404 triggers silent auto re-upload and retries once with new dataset_id");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
