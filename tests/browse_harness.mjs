// Renders the Movies web frontend in Node for the browse tests.
//
// movies.js is a browser script (it reaches for #video, #app and the
// bulk bar at load and boots by fetching api/state), so it runs here
// inside a vm context over a stand-in DOM: every element is a stub that
// records innerHTML, textContent, dataset and event handlers, and
// querySelector answers "#id" selectors only. Nothing parses HTML; the
// tests read the markup the app wrote. The /api/state payload on stdin
// is the real one (the Flask test client serves it from a disposable
// library), so the routing and rendering under test are the shipped
// code over the shipped API shape.
//
// Usage: node browse_harness.mjs <movies.js> '<json steps>' < state.json
//   steps: [{"hash": "#/"}, {"hash": "#/folder/Show"}, {"type": "ep"},
//           {"click": "back"}]
// Output: {"renders": {"<hash>": "<html>", ...}, "errors": [...]}
//   The html is #app's innerHTML with the #home-body placeholder
//   replaced by the body the app rendered into it.

import fs from "node:fs";
import vm from "node:vm";

const [,, jsPath, stepsJson] = process.argv;
const state = JSON.parse(fs.readFileSync(0, "utf8"));
const steps = JSON.parse(stepsJson || "[]");

class El {
  constructor(tag, id) {
    this.tagName = (tag || "div").toUpperCase();
    this.id = id || "";
    this.innerHTML = "";
    this.textContent = "";
    this.value = "";
    this.dataset = {};
    this.style = {};
    this.handlers = {};
    this.disabled = false;
    this.isConnected = true;
    this.selectionStart = 0;
    this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
  }
  addEventListener(type, fn) { (this.handlers[type] ||= []).push(fn); }
  fire(type) { for (const fn of this.handlers[type] || []) fn({ currentTarget: this, target: this }); }
  querySelector(sel) { return sel.startsWith("#") ? byId(sel.slice(1)) : null; }
  querySelectorAll() { return []; }
  getAttribute() { return null; }
  append() {} remove() {} focus() {} select() {} setSelectionRange() {}
}

const els = new Map();
const byId = (id) => {
  if (!els.has(id)) els.set(id, new El("div", id));
  return els.get(id);
};
const body = new El("body");
const document = {
  getElementById: byId,
  querySelector: (sel) => (sel.startsWith("#") ? byId(sel.slice(1)) : null),
  querySelectorAll: () => [],
  createElement: (tag) => new El(tag),
  addEventListener() {},
  body,
};
const location = { hash: "" };
const windowHandlers = {};
const unref = (t) => { t.unref(); return t; };
const ctx = {
  document, location, body,
  window: { addEventListener: (type, fn) => { (windowHandlers[type] ||= []).push(fn); }, scrollTo() {} },
  history: { length: 1, replaceState() {}, back() {} },
  fetch: (url) => {
    ctx.fetches.push(url);
    return new Promise((resolve) => unref(setTimeout(() => resolve({ ok: true, json: async () => state }), 0)));
  },
  fetches: [],
  setTimeout: (fn, ms, ...a) => unref(setTimeout(fn, ms, ...a)),
  clearTimeout, setInterval: () => unref(setInterval(() => {}, 1e9)), clearInterval,
  console, URLSearchParams,
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(jsPath, "utf8"), ctx, { filename: jsPath });

const rendered = () => {
  const app = byId("app").innerHTML;
  return app.replace('<div id="home-body"></div>', byId("home-body").innerHTML);
};
const errors = [];
const out = { renders: {}, errors, fetches: ctx.fetches };
const settle = () => new Promise((r) => setTimeout(r, 25));

try {
  await settle();  // boot(): the first state fetch and render
  for (const step of steps) {
    // A real browser fires hashchange whenever a step moves the hash
    // (navigation, a search typed on a folder page, the back arrow).
    const before = location.hash;
    try {
      if (step.hash !== undefined && step.hash !== null) location.hash = step.hash;
      if (step.type !== undefined) {
        const s = byId("search");
        s.value = step.type;
        s.selectionStart = step.type.length;
        s.fire("input");
      }
      if (step.click) byId(step.click).fire("click");
      if (step.hash !== undefined || location.hash !== before) {
        for (const fn of windowHandlers.hashchange || []) fn({});
      }
      await settle();
      out.renders[step.label || step.hash || step.type || step.click] = rendered();
    } catch (e) {
      errors.push({ step, error: String(e && e.stack || e) });
    }
  }
} catch (e) {
  errors.push({ step: "boot", error: String(e && e.stack || e) });
}
process.stdout.write(JSON.stringify(out));
