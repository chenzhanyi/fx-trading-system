"""Audio lifecycle regression checks for the real core page script (isolated fake browser)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

CORE_JS = Path(__file__).parents[1] / "src/fx/web/static/js/core.js"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_core_audio_gesture_and_repeated_teardown(tmp_path: Path):
    script = r"""
const assert = require('node:assert/strict');
const elements = [];
class El {
  constructor(tag) {
    this.tagName = tag;
    this.className = tag.split('.').slice(1).join(' ');
    this.childNodes = [];
    this.style = { setProperty() {} };
    this.dataset = {};
    this.attrs = {};
    this.handlers = {};
    this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
    this.clientWidth = 100;
    this.scrollWidth = 100;
    this.width = 100;
    this.height = 50;
    elements.push(this);
  }
  appendChild(node) { this.childNodes.push(node); node.parentNode = this; return node; }
  append(...nodes) {
    nodes.forEach((node) => this.appendChild(typeof node === "string" ? new El("#text") : node));
  }
  removeChild(node) { this.childNodes = this.childNodes.filter((item) => item !== node); return node; }
  get firstChild() { return this.childNodes[0] || null; }
  get parentElement() { return this.parentNode || null; }
  setAttribute(key, value) { this.attrs[key] = value; }
  addEventListener(key, handler) { this.handlers[key] = handler; }
  getBoundingClientRect() { return { width: 100, height: 50 }; }
  getContext() { return new Proxy({}, { get: (target, key) => target[key] || (target[key] = () => {}) }); }
}
globalThis.Node = El;
const listeners = {};
globalThis.document = {
  createElement: (tag) => new El(tag),
  createTextNode: (text) => Object.assign(new El("#text"), { textContent: text }),
  addEventListener: (key, handler) => { (listeners[key] ||= []).push(handler); },
  removeEventListener: (key, handler) => { listeners[key] = (listeners[key] || []).filter((item) => item !== handler); },
  fullscreenEnabled: false,
  fullscreenElement: null,
  exitFullscreen() {
    this.fullscreenElement = null;
    (listeners.fullscreenchange || []).slice().forEach((handler) => handler());
  },
};
const apiRequests = [];
globalThis.window = globalThis;
window.FX = {
  views: {}, status: {}, setTitle() {}, num: String, fmtTime: () => "", tzLabel: () => "",
  h(tag, attrs, ...kids) {
    const el = new El(tag.split(/[.#]/)[0]);
    el.className = tag.split(".").slice(1).join(" ");
    if (attrs) for (const [key, value] of Object.entries(attrs)) {
      if (key.startsWith("on")) el.handlers[key.slice(2)] = value;
      else if (key === "class") el.className = value;
      else if (key === "style") Object.assign(el.style, value);
      else el[key] = value;
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid != null && kid !== false) el.appendChild(kid instanceof El ? kid : Object.assign(new El("#text"), { textContent: String(kid) }));
    }
    return el;
  },
  clear(el) { el.childNodes = []; },
  fill(el, ...kids) { el.childNodes = []; kids.forEach((kid) => el.appendChild(kid)); },
  get(url) { apiRequests.push(url); return new Promise(() => {}); },
  visiblePoll(read) {
    let alive = true;
    return { refresh() { if (alive) read({ aborted: false }); }, destroy() { alive = false; } };
  },
};
let soundPreference = null;
globalThis.localStorage = { getItem: () => soundPreference, setItem: (_key, value) => { soundPreference = value; } };
globalThis.matchMedia = () => ({ matches: false });
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
window.ResizeObserver = ResizeObserver;
globalThis.requestAnimationFrame = () => 1;
globalThis.cancelAnimationFrame = () => {};
let timerId = 0;
const scheduledTimeouts = new Map();
globalThis.setTimeout = (callback, delay) => {
  const id = ++timerId;
  scheduledTimeouts.set(id, { callback, delay });
  return id;
};
globalThis.clearTimeout = (id) => scheduledTimeouts.delete(id);
globalThis.setInterval = () => ++timerId;
globalThis.clearInterval = () => {};
globalThis.performance = { now: () => 0 };
globalThis.devicePixelRatio = 1;
const pending = [];
const instances = [];
let fetched = [];
let failResumeSynchronously = false;
let failCloseSynchronously = false;
globalThis.fetch = (url) => { fetched.push(url); return Promise.reject(Error("unexpected fetch")); };
class AC {
  constructor() {
    this.state = "suspended";
    this.currentTime = 0;
    this.destination = {};
    this.resumeCount = 0;
    this.closeCount = 0;
    this.nodes = 0;
    instances.push(this);
  }
  resume() {
    this.resumeCount++;
    if (failResumeSynchronously) { failResumeSynchronously = false; throw Error("resume failed"); }
    return new Promise((resolve, reject) => pending.push({
      resolve: () => { this.state = "running"; resolve(); }, reject,
    }));
  }
  close() {
    this.closeCount++;
    if (failCloseSynchronously) { failCloseSynchronously = false; throw Error("close failed"); }
    return new Promise((resolve, reject) => {
      this._closeResolve = () => { this.state = "closed"; resolve(); };
      this._closeReject = reject;
    });
  }
  createGain() {
    this.nodes++;
    return { gain: { setValueAtTime() {}, exponentialRampToValueAtTime() {} }, connect() {} };
  }
  createOscillator() {
    this.nodes++;
    return { frequency: { setValueAtTime() {}, exponentialRampToValueAtTime() {} }, connect() {}, start() {}, stop() {} };
  }
}
globalThis.AudioContext = AC;
""" + CORE_JS.read_text(encoding="utf-8") + r"""
const main = new El("main");
const gesture = (type = "click", isTrusted = true) => {
  (listeners[type] || []).slice().forEach((handler) => handler({ isTrusted }));
};
const soundButton = () => elements.filter((el) => el.className === "core-link" && el.handlers.click).at(-1);
const clickSound = (isTrusted = true) => soundButton().handlers.click({ isTrusted });
async function flush() { for (let i = 0; i < 8; i++) await Promise.resolve(); }

(async () => {
  // Repeated route mounts have no eager context or boot asset request.
  for (let i = 0; i < 3; i++) {
    const view = FX.views.core(main);
    assert.equal(soundButton()["aria-label"], "系統音效");
    assert.equal(soundButton()["aria-pressed"], "true");
    assert.equal(instances.length, i);
    assert.equal(apiRequests.length, (i + 1) * 2);
    assert.deepEqual(fetched, []);
    gesture("click", false);
    assert.equal(instances.length, i);
    gesture();
    const context = instances[i];
    assert.equal(context.resumeCount, 1);
    if (i === 0) {
      clickSound();
      assert.equal(soundButton().attrs["aria-pressed"], "false");
      clickSound();
      assert.equal(context.resumeCount, 1); // Reuses the pending gesture resume.
    }
    const closing = view.destroy();
    view.destroy();
    assert.equal(context.closeCount, 1);
    pending[i].resolve();
    await flush();
    assert.equal(context.nodes, 0); // Resume completion after destroy schedules no sound.
    context._closeResolve();
    await closing;
    assert.equal(context.closeCount, 1);
  }

  // Successful user-gesture resume plays synthesized notes.
  const successfulView = FX.views.core(main);
  gesture("keydown");
  const successful = instances.at(-1);
  pending.at(-1).resolve();
  await flush();
  assert.ok(successful.nodes > 0);
  const successClose = successfulView.destroy();
  successful._closeResolve();
  await successClose;

  // Muted core ignores gestures without creating a context.
  soundPreference = "0";
  const mutedView = FX.views.core(main);
  const beforeMutedGesture = instances.length;
  gesture();
  assert.equal(instances.length, beforeMutedGesture);
  clickSound(false);
  assert.equal(soundPreference, "0");
  assert.equal(instances.length, beforeMutedGesture);
  mutedView.destroy();
  soundPreference = null;

  // Synchronous resume failure can be retried by the sound enable click.
  const retryView = FX.views.core(main);
  failResumeSynchronously = true;
  gesture();
  const retryContext = instances.at(-1);
  assert.equal(retryContext.resumeCount, 1);
  clickSound(); // Disable.
  clickSound(); // Enable and retry.
  assert.equal(retryContext.resumeCount, 2);
  failCloseSynchronously = true;
  const retryClose = retryView.destroy();
  retryView.destroy();
  assert.equal(retryContext.closeCount, 1);
  await retryClose;
  pending.at(-1).resolve();
  await flush();
  assert.equal(retryContext.nodes, 0);

  // Async resume rejection and close rejection are caught.
  const rejectingView = FX.views.core(main);
  gesture();
  const rejected = instances.at(-1);
  pending.at(-1).reject(Error("resume rejected"));
  rejected.close = () => { rejected.closeCount++; return Promise.reject(Error("close rejected")); };
  await flush();
  await rejectingView.destroy();
  assert.equal(rejected.nodes, 0);

  // Close is skipped when a browser has already closed the context.
  const externalView = FX.views.core(main);
  gesture();
  const external = instances.at(-1);
  external.state = "closed";
  external.resume = () => { throw Error("closed context must not resume"); };
  externalView.destroy();
  assert.equal(external.closeCount, 0);

  // A quick native fullscreen exit invalidates the delayed pseudo-fullscreen fallback.
  document.fullscreenEnabled = true;
  const fullscreenView = FX.views.core(main);
  const fullscreenButton = elements.filter((el) => el.className === "core-fs").at(-1);
  const requestFullscreen = function () {
    const root = this;
    return Promise.resolve().then(() => {
      document.fullscreenElement = root;
      (listeners.fullscreenchange || []).slice().forEach((handler) => handler());
    });
  };
  // The root element is the `this` receiver for requestFullscreen.
  const hud = elements.filter((el) => el.className === "core-hud").at(-1);
  hud.requestFullscreen = requestFullscreen;
  fullscreenButton.handlers.click();
  const fallback = [...scheduledTimeouts.values()].find((timer) => timer.delay === 700);
  assert.ok(fallback);
  await flush();
  assert.equal(fullscreenButton.textContent, "✕ 退出全屏");
  document.exitFullscreen();
  assert.equal(fullscreenButton.textContent, "⛶ 全屏");
  fallback.callback(); // Simulate the timer already queued when native exit completes.
  assert.equal(fullscreenButton.textContent, "⛶ 全屏");
  fullscreenView.destroy();

  // An immediate request rejection commits fallback and disarms its old timer.
  const rejectedFullscreenView = FX.views.core(main);
  const rejectedFullscreenButton = elements.filter((el) => el.className === "core-fs").at(-1);
  const rejectedHud = elements.filter((el) => el.className === "core-hud").at(-1);
  rejectedHud.requestFullscreen = () => Promise.reject(Error("fullscreen denied"));
  rejectedFullscreenButton.handlers.click();
  const rejectedFallback = [...scheduledTimeouts.entries()].map(([id, timer]) => ({ id, ...timer })).find((timer) => timer.delay === 700);
  assert.ok(rejectedFallback);
  await flush();
  assert.equal(rejectedFullscreenButton.textContent, "✕ 退出全屏");
  assert.equal(scheduledTimeouts.has(rejectedFallback.id), false);
  (listeners.keydown || []).slice().forEach((handler) => handler({ key: "Escape", isTrusted: false }));
  assert.equal(rejectedFullscreenButton.textContent, "⛶ 全屏");
  rejectedFallback.callback(); // A queued timer after Escape must not reopen the overlay.
  assert.equal(rejectedFullscreenButton.textContent, "⛶ 全屏");
  rejectedFullscreenView.destroy();
  assert.deepEqual(fetched, []);
  console.log("ok");
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    path = tmp_path / "core_audio_lifecycle.js"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
