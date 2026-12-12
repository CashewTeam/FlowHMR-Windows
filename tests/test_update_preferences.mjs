import assert from "node:assert/strict";
import { setImmediate } from "node:timers/promises";
import { test } from "node:test";
import { initUpdates } from "../tools/web/static/js/update.js";

// Exercise the same update controller as WebView2, without a network or real clock.
async function start(t, saved = {}) {
  const nodes = new Map();
  function get(id) {
    if (!nodes.has(id)) nodes.set(id, Object.assign(new EventTarget(), {
      open: false, show() { this.open = true; },
      setAttribute() {}, removeAttribute() {}, replaceChildren() {},
      classList: { toggle(key, on) { this[key] = on; } },
    }));
    return nodes.get(id);
  }
  let tick;
  t.mock.method(globalThis, "setInterval", (fn) => { tick = fn; return 1; });
  t.mock.method(globalThis, "clearInterval", () => { tick = null; });
  const calls = [];
  const preferences = { auto_check: true, show_popup: true, ignored_version: null, ...saved };
  const state = { version: "0.4.3", status: "idle", releases: [], preferences };
  const api = {
    async confirm_update_boot() {},
    async get_update_state() { return structuredClone(state); },
    async check_updates(manual) {
      calls.push(manual);
      if (api.offline) throw new Error("offline");
      Object.assign(state, { status: "available", target: api.latest, downloadable: true });
      return structuredClone(state);
    },
    async set_update_preference(key, value) {
      preferences[key] = value;
      return structuredClone(preferences);
    },
    latest: "0.4.4",
  };
  globalThis.window = Object.assign(new EventTarget(), { pywebview: { api } });
  globalThis.document = { getElementById: get, querySelectorAll: () => [], querySelector: () => null };
  globalThis.MutationObserver = class {};
  globalThis.HTMLElement = class {};
  initUpdates()();
  await setImmediate();
  return { get, calls, preferences, api, timer: () => tick };
}

test("disabling automatic checks leaves manual checks and downloads available", async (t) => {
  const { calls, get, timer } = await start(t, { auto_check: false });
  assert.deepEqual(calls, []);
  assert.equal(timer(), undefined);
  get("btnUpdate").dispatchEvent(new Event("click"));
  await setImmediate();
  assert.deepEqual(calls, [true]);
  assert.equal(get("updateDownload").classList.hidden, false);
});

test("silent checks keep the badge without opening the dialog", async (t) => {
  const { calls, get } = await start(t, { show_popup: false });
  assert.deepEqual(calls, [false]);
  assert.equal(get("updateDialog").open, false);
  assert.equal(get("btnUpdate").classList["has-update"], true);
});

test("ignoring a release hides only its own notification", async (t) => {
  const { api, get, timer } = await start(t, { ignored_version: "0.4.4" });
  assert.equal(get("updateDialog").open, false);
  assert.equal(get("btnUpdate").classList["has-update"], false);
  api.latest = "0.4.5";
  timer()();
  await setImmediate();
  assert.equal(get("updateDialog").open, true);
  assert.equal(get("updateIgnore").checked, false);
});

test("an ignored version can be restored while offline", async (t) => {
  const { api, get, preferences } = await start(t, { auto_check: false, ignored_version: "0.4.4" });
  api.offline = true;
  get("btnUpdate").dispatchEvent(new Event("click"));
  await setImmediate();
  assert.equal(get("updateIgnoreRow").classList.hidden, false);
  assert.equal(get("updateIgnore").checked, true);
  get("updateIgnore").checked = false;
  get("updateIgnore").dispatchEvent(new Event("change"));
  await setImmediate();
  assert.equal(preferences.ignored_version, null);
});
