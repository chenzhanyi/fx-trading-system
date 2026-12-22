"""Node DOM and clock for the M6 route tests. Fetches are supplied by each test."""

import shutil
import subprocess
from pathlib import Path

import pytest

from test_console import DOM_SHIM


JS = Path(__file__).parents[1] / "src/fx/web/static/js"
NODE = shutil.which("node")

DOM = r'''
const assert = require("node:assert/strict");
const text = (node) => node.textContent;
const descendants = (node) => node.childNodes.flatMap((child) => [child, ...descendants(child)]);
const dataAttr = (key) => "data-" + key.replace(/[A-Z]/g, (letter) => "-" + letter.toLowerCase());

Object.assign(Node_.prototype, {
  appendChild(child) { return this.insertBefore(child, null); },
  insertBefore(child, next) {
    if (child === next) return child;
    child.parentNode?.removeChild(child);
    const index = next == null ? this.childNodes.length : this.childNodes.indexOf(next);
    assert.ok(index >= 0, "insertBefore reference belongs to this node");
    this.childNodes.splice(index, 0, child);
    child.parentNode = this;
    return child;
  },
  removeChild(child) {
    const index = this.childNodes.indexOf(child);
    assert.ok(index >= 0, "removeChild reference belongs to this node");
    if (child.contains(document.activeElement)) document.activeElement = document.body;
    this.childNodes.splice(index, 1);
    child.parentNode = null;
    return child;
  },
  replaceChild(child, previous) { this.insertBefore(child, previous); return this.removeChild(previous); },
  replaceChildren(...children) {
    while (this.firstChild) this.removeChild(this.firstChild);
    this.append(...children);
  },
  remove() { this.parentNode?.removeChild(this); },
  contains(node) { return node != null && (this === node || this.childNodes.some((child) => child.contains(node))); },
});
Object.defineProperties(Node_.prototype, {
  children: { get() { return this.childNodes.filter((child) => child.nodeType === 1); } },
  firstElementChild: { get() { return this.children[0] || null; } },
  lastChild: { get() { return this.childNodes.at(-1) || null; } },
  parentElement: { get() { return this.parentNode?.nodeType === 1 ? this.parentNode : null; } },
  nextSibling: { get() { return this.parentNode?.childNodes[this.parentNode.childNodes.indexOf(this) + 1] || null; } },
  isConnected: { get() { return document.body.contains(this); } },
  textContent: {
    get() { return this.nodeType === 3 ? this.data : this.childNodes.map(text).join(""); },
    set(value) {
      while (this.firstChild) this.removeChild(this.firstChild);
      if (value != null && value !== "") this.append(String(value));
    },
  },
});

function matchesPart(node, part) {
  if (node?.nodeType !== 1) return false;
  for (const [, attr, value] of part.matchAll(/\[([^=\]]+)(?:=["']?([^\]"']*)["']?)?\]/g)) {
    if (!node.hasAttribute(attr) || (value !== undefined && node.getAttribute(attr) !== value)) return false;
  }
  const plain = part.replace(/\[[^\]]+\]/g, "");
  const tag = plain.match(/^\w+/)?.[0];
  if (tag && tag.toUpperCase() !== node.tagName) return false;
  if (plain.includes(":focus") && document.activeElement !== node) return false;
  if (plain.includes(":checked") && !node.checked) return false;
  for (const [, prefix, value] of plain.matchAll(/([.#])([\w-]+)/g)) {
    if (prefix === "." ? !node.classList.contains(value) : node.id !== value) return false;
  }
  return true;
}
function matches(node, selector) {
  return selector.split(",").some((choice) => {
    const parts = choice.trim().match(/(?:\[[^\]]*\]|[^\s\[])+/g);
    if (!parts || !matchesPart(node, parts.pop())) return false;
    let ancestor = node.parentNode;
    for (const part of parts.reverse()) {
      while (ancestor && !matchesPart(ancestor, part)) ancestor = ancestor.parentNode;
      if (!ancestor) return false;
      ancestor = ancestor.parentNode;
    }
    return true;
  });
}

function dispatch(target, event) {
  event.target = target;
  for (let node = target; node; node = event.bubbles && node.parentNode) {
    event.currentTarget = node;
    for (const callback of node.listeners.get(event.type) || []) callback.call(node, event);
  }
  event.currentTarget = null;
  return !event.defaultPrevented;
}
globalThis.Event = globalThis.CustomEvent = class {
  constructor(type, options = {}) { this.type = type; Object.assign(this, options); }
  preventDefault() { this.defaultPrevented = true; }
};
class BrowserElement extends El_ {
  constructor(tag) {
    super(tag.toUpperCase());
    this.listeners = new Map();
    this.hidden = this.checked = this.disabled = this.open = false;
    this._scrollLeft = 0;
    this.scrollTop = 0;
    this.dataset = new Proxy({}, {
      get: (_, key) => this.getAttribute(dataAttr(key)) ?? undefined,
      set: (_, key, value) => { this.setAttribute(dataAttr(key), value); return true; },
    });
    this.classList = {
      contains: (name) => this.className.split(/\s+/).includes(name),
      add: (name) => { if (!this.classList.contains(name)) this.className = `${this.className} ${name}`.trim(); },
      remove: (name) => { this.className = this.className.split(/\s+/).filter((value) => value !== name).join(" "); },
      toggle: (name, on = !this.classList.contains(name)) => { this.classList[on ? "add" : "remove"](name); },
    };
  }
  get scrollLeft() { return this._scrollLeft; }
  set scrollLeft(value) { if (this.isConnected) this._scrollLeft = Number(value); }
  setAttribute(key, value) {
    this.attrs[key] = String(value);
    if (["hidden", "checked", "disabled", "open", "selected"].includes(key)) this[key] = true;
  }
  getAttribute(key) { return this.attrs[key] ?? (["hidden", "checked", "disabled", "open"].includes(key) && this[key] ? "" : null); }
  hasAttribute(key) { return this.getAttribute(key) !== null; }
  removeAttribute(key) {
    delete this.attrs[key];
    if (["hidden", "checked", "disabled", "open", "selected"].includes(key)) this[key] = false;
  }
  get className() { return this.attrs.class || ""; }
  set className(value) { this.setAttribute("class", value); }
  get id() { return this.attrs.id || ""; }
  set id(value) { this.setAttribute("id", value); }
  get options() { return this.querySelectorAll("option"); }
  get type() { return this.attrs.type || ""; }
  get value() {
    if (this.currentValue !== undefined) return this.currentValue;
    if (this.tagName === "SELECT") return (this.options.find((option) => option.selected) || this.options[0])?.value || "";
    return this.attrs.value ?? (this.tagName === "TEXTAREA" ? text(this) : "");
  }
  set value(value) { this.currentValue = String(value); }
  getClientRects() {
    for (let node = this; node?.nodeType === 1; node = node.parentNode) {
      if (node.hidden) return [];
      if (node !== this && node.tagName === "DETAILS" && !node.open && !node.firstElementChild?.contains(this)) return [];
    }
    return [{}];
  }
  querySelectorAll(selector) { return descendants(this).filter((child) => matches(child, selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) { return matches(this, selector) ? this : this.parentNode?.closest?.(selector) || null; }
  addEventListener(type, callback) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(callback);
  }
  removeEventListener(type, callback) { this.listeners.get(type)?.delete(callback); }
  dispatchEvent(event) { return dispatch(this, event); }
  click() { if (!this.disabled) this.dispatchEvent(new Event("click", { bubbles: true })); }
  focus() { if (this.isConnected && !this.disabled) document.activeElement = this; }
  scrollIntoView() {}
}

Object.assign(document, {
  createElement: (tag) => new BrowserElement(tag),
  createElementNS: (_, tag) => new BrowserElement(tag),
  documentElement: new BrowserElement("html"),
  body: new BrowserElement("body"),
  listeners: new Map(),
  addEventListener: BrowserElement.prototype.addEventListener,
  removeEventListener: BrowserElement.prototype.removeEventListener,
  dispatchEvent: BrowserElement.prototype.dispatchEvent,
  getElementById(id) { return this.body.querySelector(`#${id}`); },
  querySelector(selector) { return this.body.querySelector(selector); },
  querySelectorAll(selector) { return this.body.querySelectorAll(selector); },
});
const main = document.createElement("main");
main.id = "main";
document.body.append(main);
document.activeElement = document.body;
const findText = (root, selector, label) => root.querySelectorAll(selector).find((node) => text(node) === label);
globalThis.CSS = { escape: (value) => value };
globalThis.confirm = () => true;
globalThis.alert = (message) => { throw new Error(`Unexpected alert: ${message}`); };
globalThis.scrollTo = () => {};

const startTime = Date.parse("2026-11-28T00:00:00Z");
let now = startTime, timerId = 0;
const timers = new Map();
globalThis.Date = class extends Date {
  constructor(...args) { super(...(args.length ? args : [now])); }
  static now() { return now; }
};
globalThis.setTimeout = (callback, delay = 0) => {
  timers.set(++timerId, { callback, time: now + delay });
  return timerId;
};
globalThis.clearTimeout = (id) => timers.delete(id);
globalThis.requestAnimationFrame = (callback) => setTimeout(callback, 0);
globalThis.cancelAnimationFrame = clearTimeout;
function deferred() {
  let resolve, reject;
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}
async function flush() { for (let i = 0; i < 20; i++) await Promise.resolve(); }
async function advance(ms) {
  const end = now + ms;
  await flush();
  for (let count = 0; ; count++) {
    assert.ok(count < 1000, "polling did not advance the clock");
    const [id, next] = [...timers].sort((a, b) => a[1].time - b[1].time)[0] || [];
    if (!next || next.time > end) break;
    now = next.time;
    timers.delete(id);
    next.callback();
    await flush();
  }
  now = end;
  await flush();
}
'''


def run_dom(*scripts, code):
    if NODE is None:
        pytest.skip("沒有 node")
    # Load the same shared history service as index.html for either consumer.
    if {"screen.js", "data.js"}.intersection(scripts) and "market_sync.js" not in scripts:
        at = scripts.index("common.js") + 1
        scripts = (*scripts[:at], "market_sync.js", *scripts[at:])
    if "data.js" in scripts and "history_devices.js" not in scripts:
        at = scripts.index("data.js")
        scripts = (*scripts[:at], "history_devices.js", *scripts[at:])
    sources = [DOM_SHIM, DOM, *((JS / name).read_text(encoding="utf-8") for name in scripts)]
    sources.append("\n(async () => {\n" + code + "\n})().then(() => console.log('DOM checks completed'), "
                   "(error) => { console.error(error); process.exitCode = 1; });")
    result = subprocess.run([NODE], input="\n".join(sources), capture_output=True, text=True, timeout=15)
    assert result.returncode == 0 and result.stdout.rstrip().endswith("DOM checks completed"), result.stdout + result.stderr
