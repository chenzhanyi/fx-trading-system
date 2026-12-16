"""Interaction regression tests for the J.A.R.V.I.S. multi-layer core HUD."""
from __future__ import annotations

import mimetypes
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).parents[1]
CORE_JS = ROOT / "src/fx/web/static/js/core.js"
APP_CSS = ROOT / "src/fx/web/static/app.css"
NODE = shutil.which("node")


def _rules(css: str) -> list[tuple[str, str]]:
    return [(m.group(1).strip(), m.group(2)) for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css)]


def _min_size(rules: list[tuple[str, str]], selector_fragment: str) -> tuple[float, float]:
    width = height = 0.0
    for selectors, body in rules:
        if selector_fragment not in selectors:
            continue
        declarations = dict(re.findall(r"([\w-]+)\s*:\s*([^;]+)", body))
        for prop in ("min-width", "min-inline-size", "width", "inline-size"):
            m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)px\s*", declarations.get(prop, ""))
            if m:
                width = max(width, float(m.group(1)))
        for prop in ("min-height", "min-block-size", "height", "block-size"):
            m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)px\s*", declarations.get(prop, ""))
            if m:
                height = max(height, float(m.group(1)))
    return width, height


def test_core_hud_interactive_controls_have_44px_minimum():
    app_rules = _rules(APP_CSS.read_text(encoding="utf-8"))
    selectors = [
        ".core-link",
        ".core-crt-btn",
        ".core-fs",
        ".core-tactical",
        ".core-tactical-sec",
        ".core-wk-btn",
        ".core-orbit-node",
        ".core-sub-btn",
        ".core-dock-btn",
        ".core-dock-jarvis",
        ".core-modal-close",
        ".core-modal-tab",
        ".core-action-btn, .core-deep-link",
        ".core-nav-tile",
        ".core-pipe-node",
        ".core-risk-pill, .core-svc-chip",
        ".core-filter-btn",
        ".core-agent-chip",
        ".core-agent-send",
    ]
    for selector in selectors:
        width, height = _min_size(app_rules, selector)
        assert width >= 44, f"{selector} width {width} < 44"
        assert height >= 44, f"{selector} height {height} < 44"


@pytest.mark.skipif(NODE is None, reason="沒有 node")
def test_core_hud_modals_orbitals_preview_and_agent(tmp_path: Path):
    script = r"""
const assert = require('node:assert/strict');

class ClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  add(...xs) { xs.forEach((x) => this.set.add(x)); this._sync(); }
  remove(...xs) { xs.forEach((x) => this.set.delete(x)); this._sync(); }
  toggle(x, force) {
    const on = force === undefined ? !this.set.has(x) : !!force;
    if (on) this.set.add(x); else this.set.delete(x);
    this._sync();
    return on;
  }
  contains(x) { return this.set.has(x); }
  _sync() { this.el._className = [...this.set].join(' '); }
}

class El {
  constructor(tag) {
    this.tagName = tag;
    this.childNodes = [];
    this.style = { setProperty() {} };
    this.dataset = {};
    this.attrs = {};
    this.handlers = {};
    this.classList = new ClassList(this);
    this._className = '';
    this.hidden = false;
    this.disabled = false;
    this.clientWidth = 200;
    this.scrollWidth = 100;
    this.scrollTop = 0;
    this.scrollHeight = 120;
    this.width = 200;
    this.height = 200;
    this._text = '';
  }
  get className() { return this._className; }
  set className(v) {
    this._className = String(v || '');
    this.classList.set = new Set(this._className.split(/\s+/).filter(Boolean));
  }
  get textContent() {
    return (this._text || '') + this.childNodes.map((c) => c.textContent || '').join('');
  }
  set textContent(v) {
    this._text = String(v ?? '');
    this.childNodes = [];
  }
  appendChild(node) { this.childNodes.push(node); node.parentNode = this; return node; }
  append(...nodes) {
    nodes.forEach((node) => {
      if (node !== null && node !== undefined && node !== false) {
        this.appendChild(node instanceof El ? node : Object.assign(new El('#text'), { textContent: String(node) }));
      }
    });
  }
  removeChild(node) { this.childNodes = this.childNodes.filter((item) => item !== node); return node; }
  get firstChild() { return this.childNodes[0] || null; }
  get parentElement() { return this.parentNode || null; }
  get children() { return this.childNodes.filter((c) => c.tagName !== '#text'); }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  getAttribute(key) { return this.attrs[key] ?? this[key] ?? null; }
  contains(node) { return this === node || this.childNodes.some(child => child.contains(node)); }
  closest(selector) {
    for (let el = this; el; el = el.parentNode) {
      if (selector === '[hidden], [inert]' && (el.hidden || el.inert)) return el;
      if (selector === 'dialog.core-review' && el.classList?.contains('core-review')) return el;
    }
    return null;
  }
  querySelectorAll(selector) {
    return findAll(this, (el) => el !== this && (['button', 'a', 'input'].includes(el.tagName) || el.tabIndex === 0));
  }
  getClientRects() { return this.closest('[hidden], [inert]') ? [] : [this.getBoundingClientRect()]; }
  dispatchEvent(event) { this.handlers[event.type]?.(event); }
  addEventListener(key, handler) { this.handlers[key] = handler; }
  focus() { document.activeElement = this; }
  getBoundingClientRect() { return { width: 320, height: 320 }; }
  getContext() { return new Proxy({}, { get: (target, key) => target[key] || (target[key] = () => {}) }); }
}

globalThis.Node = El;
const listeners = {};
globalThis.document = {
  activeElement: null,
  createElement: (tag) => new El(tag),
  createTextNode: (text) => Object.assign(new El('#text'), { textContent: String(text) }),
  addEventListener: (key, handler) => { (listeners[key] ||= []).push(handler); },
  removeEventListener: (key, handler) => { listeners[key] = (listeners[key] || []).filter((item) => item !== handler); },
  fullscreenEnabled: false,
  fullscreenElement: null,
  exitFullscreen() {},
};

const apiResponses = {
  '/api/operations': {
    services: [
      { id: 'console', name: '控制台', state: 'ready', detail: 'HTTP 就緒', last_success_utc: '2026-12-03T16:00:00Z', success_meaning: '健康檢查通過' },
      { id: 'shadow', name: '影子運行', state: 'ready', detail: '巡檢正常', pause_summary: '每日額度已滿，暫停至明日' },
    ],
    dependencies: [{ id: 'cot', name: 'COT 資料庫', state: 'available' }],
    cot_report: { state: 'synced' },
    pull: { state: 'idle' },
  },
  '/api/shadow/workers': {
    pool: [
      { id: 'local', usable: true, total_mib: 32768, live_free_mib: 16384, free_floor_mib: 4096, used_mib: 4096, budget_mib: 16384, shadow: 2, shadow_mib: 2048, burst_mib: 0, reserve_mib: 4096 },
      { id: 'windows-office', usable: true, total_mib: 16384, live_free_mib: 8192, free_floor_mib: 2048, used_mib: 2048, budget_mib: 8192, shadow: 1, shadow_mib: 2048, burst_mib: 0, reserve_mib: 2048 },
    ],
    workers: [
      { id: 'windows-office', hostname: 'win-office', state: 'ready', enabled: true, resource_limits: { cpu_percent: 75, memory_mib: 4096 } },
    ],
  },
};
const apiRequests = [], writes = [];
const guardPath = '/api/operations/shadow-guard';
apiResponses[guardPath] = { enabled:true, mode:'allow', revision:2, equity:10123, included:{alpha:true}, ready:true };
apiResponses['/api/operations/service-log/shadow'] = { service:'shadow', streams:{out:{state:'ok',lines:['真實日誌測試']}} };
let confirmed = true;
let guardReadError = "", assistantProposal = null;
const batchReplies = [];

globalThis.window = globalThis;
window.FX = {
  views: {},
  status: {
    gen: { running: 1, queued: 2, awaiting: 1, awaiting_questions: 3, needs_you: 1, max_parallel: 3, frozen: 4, total: 10, paused: false },
    screen: { running: 1, queued: 1, active: [{ code: 'G-01', name: 'TrendAlpha', state: 'running', progress: '50%', progress_detail: { completed: 2, total: 4 } }] },
    tune: { running: 1, queued: 0, active: [{ strategy: 'G-01', name: 'TrendAlpha', status: 'running', cases_done: 12, cases_total: 24 }] },
    bridge: { level: 'warn', running: true, sources: [{ id: 'mt4-a', server: 'Broker-Demo', state: 'degraded', state_label: '延遲偏高', session_status: '開盤' }] },
  },
  setTitle() {},
  num: (v, d = 0) => Number(v).toFixed(d),
  fmtTime: () => '12:00:00',
  tzLabel: () => 'UTC+8',
  h(tag, attrs, ...kids) {
    const m = tag.match(/^([a-z0-9]+)((?:[.#][\w-]+)*)$/i);
    const el = new El(m ? m[1] : tag);
    if (m && m[2]) for (const part of m[2].match(/[.#][\w-]+/g)) {
      if (part[0] === '.') el.classList.add(part.slice(1)); else el.id = part.slice(1);
    }
    if (attrs) for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k.startsWith('on') && typeof v === 'function') el.handlers[k.slice(2)] = v;
      else if (k.startsWith('aria-')) el.setAttribute(k, v);
      else if (k === 'data-focus-key') el.dataset.focusKey = String(v);
      else if (k === 'class') el.className = v;
      else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
      else if (k in el && typeof v !== 'string') el[k] = v;
      else el[k] = v;
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid !== null && kid !== undefined && kid !== false) el.appendChild(kid instanceof El ? kid : Object.assign(new El('#text'), { textContent: String(kid) }));
    }
    return el;
  },
  clear(el) {
    if (document.activeElement !== el && el.contains(document.activeElement)) document.activeElement = null;
    el.childNodes.forEach((c) => { c.parentNode = null; });
    el.childNodes = [];
    return el;
  },
  fill(el, ...kids) { el.childNodes = []; kids.flat(Infinity).forEach((k) => k && el.appendChild(k)); return el; },
  get(url) {
    apiRequests.push(url);
    return url === guardPath && guardReadError ? Promise.reject(new Error(guardReadError)) : Promise.resolve(apiResponses[url]);
  },
  confirmCoreAction: async () => confirmed,
  async post(path, body) {
    writes.push({path, body});
    if (path === guardPath) return apiResponses[path] = {...apiResponses[path], mode:body.mode, revision:body.revision+1};
    if (path === '/api/operations/connectivity') return {ok:false, checked_at:'2026-12-04T05:00:00Z',
      results:[{id:'worker:office',name:'辦公室探測',ok:false,ms:149,detail:'測試逾時'}]};
    if (path === '/api/operations/assistant') return {answer:'辦公室工作站已就緒', proposal:assistantProposal};
    if (path === '/api/shadow/_auto') return {enabled:true, pending:[]};
    if (path.startsWith('/api/batches/')) {
      assert.ok(batchReplies.length, 'unexpected batch submission');
      const reply = batchReplies.shift();
      if (reply instanceof Error) throw reply;
      return reply;
    }
    throw Error('意料之外的請求');
  },
};

const storage = new Map();
globalThis.localStorage = { getItem: (k) => (storage.has(k) ? storage.get(k) : null), setItem: (k, v) => storage.set(k, String(v)) };
let reduceMotion = false;
globalThis.matchMedia = (query) => ({ matches: reduceMotion && query === '(prefers-reduced-motion: reduce)' });
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
window.ResizeObserver = ResizeObserver;
globalThis.requestAnimationFrame = () => 1;
globalThis.cancelAnimationFrame = () => {};
let nextTid = 0;
const timeouts = new Map();
globalThis.setTimeout = (fn, delay) => { const id = ++nextTid; timeouts.set(id, { fn, delay }); return id; };
globalThis.clearTimeout = (id) => timeouts.delete(id);
globalThis.setInterval = () => ++nextTid;
globalThis.clearInterval = () => {};
globalThis.performance = { now: () => 2000 };
globalThis.devicePixelRatio = 1;
const hudMocks = {...FX};

""" + CORE_JS.with_name("common.js").read_text(encoding="utf-8") + r"""
Object.assign(FX, hudMocks);
""" + CORE_JS.read_text(encoding="utf-8") + r"""

const findAll = (root, pred, out = []) => {
  if (pred(root)) out.push(root);
  for (const child of root.childNodes || []) findAll(child, pred, out);
  return out;
};
const findOne = (root, pred) => findAll(root, pred)[0] || null;
async function flush() { for (let i = 0; i < 10; i++) await Promise.resolve(); }
const fireKey = (opts) => (listeners.keydown || []).slice().forEach((fn) => fn({ preventDefault() {}, ...opts }));
const firePointerDown = (target) => (listeners.pointerdown || []).slice().forEach((fn) => fn({ target }));

(async () => {
  const main = new El('main');
  const view = FX.views.core(main);
  assert.deepEqual(apiRequests, ['/api/operations', '/api/shadow/workers']);
  assert.ok(FX.core && typeof FX.core.derive === 'function');
  await flush();

  const hud = findOne(main, (el) => el.className === 'core-hud');
  assert.ok(hud);
  const grid = findOne(hud, (el) => el.classList.contains('core-grid'));
  assert.match(grid.children.at(-1).textContent, /^\[\s*服務\s*\]/);
  assert.doesNotMatch(grid.textContent, /幾何形態|正八面體|弧度線條|示波波形|自動跟隨/);

  // 0. CRT scanline & flicker toggle (default ON, persists to localStorage).
  const scanOverlay = findOne(hud, (el) => el.classList.contains('core-scan'));
  const crtBtn = findOne(hud, (el) => el.classList.contains('core-crt-btn'));
  assert.ok(scanOverlay && crtBtn);
  assert.equal(hud.dataset.crt, 'on');
  assert.equal(crtBtn.attrs['aria-pressed'], 'true');
  assert.equal(crtBtn.textContent, '橫紋：開');
  assert.equal(scanOverlay.hidden, false);
  crtBtn.handlers.click();
  assert.equal(hud.dataset.crt, 'off');
  assert.equal(crtBtn.attrs['aria-pressed'], 'false');
  assert.equal(crtBtn.textContent, '橫紋：關');
  assert.equal(scanOverlay.hidden, true);
  assert.equal(storage.get('fx.core.crt'), '0');
  crtBtn.handlers.click();
  assert.equal(hud.dataset.crt, 'on');
  assert.equal(crtBtn.attrs['aria-pressed'], 'true');
  assert.equal(crtBtn.textContent, '橫紋：開');
  assert.equal(scanOverlay.hidden, false);
  assert.equal(storage.get('fx.core.crt'), '1');

  // 1. Orbital nodes open corresponding modal tabs.
  const orbitals = findAll(hud, (el) => el.classList.contains('core-orbit-node'));
  assert.equal(orbitals.length, 4);
  orbitals[0].handlers.click(); // Market & Bridge
  const modal = findOne(hud, (el) => el.classList.contains('core-modal'));
  assert.equal(modal.hidden, false);
  assert.ok(modal.textContent.includes('Broker-Demo'));
  assert.ok(modal.textContent.includes('SSH 行情轉接'));

  // 2. Switch across tabs & interact with research stages, shadow risk pills, compute scan.
  const tabs = findAll(modal, (el) => el.classList.contains('core-modal-tab'));
  assert.equal(tabs.length, 6);
  tabs.find((t) => t.textContent === '策略研究流').handlers.click();
  const pipeNodes = findAll(modal, (el) => el.classList.contains('core-pipe-node'));
  assert.equal(pipeNodes.length, 5);
  pipeNodes.find((n) => n.textContent.includes('策略篩選')).handlers.click();
  assert.ok(modal.textContent.includes('TrendAlpha'));
  pipeNodes.find((n) => n.textContent.includes('已凍結庫')).handlers.click();
  assert.ok(modal.textContent.includes('已凍結策略'));

  tabs.find((t) => t.textContent === '影子與風控').handlers.click();
  await flush();
  const riskPills = findAll(modal, (el) => el.classList.contains('core-risk-pill'));
  assert.equal(riskPills.length, 3);
  confirmed = false;
  await riskPills[2].handlers.click(); await flush();
  assert.equal(writes.length, 0);
  confirmed = true;
  await findAll(modal, (el) => el.classList.contains('core-risk-pill'))[2].handlers.click(); await flush();
  assert.deepEqual(writes[0], {path:guardPath,body:{mode:'halted',revision:2}});
  assert.ok(modal.textContent.includes('目前人工模式：停入場'));
  const guardButtons = () => findAll(modal, (el) => el.classList.contains('core-risk-pill'));
  const guardState = (values) => {
    Object.assign(apiResponses[guardPath], values);
    (listeners['fx-status'] || []).forEach(fn => fn({detail: FX.status}));
    return guardButtons().map(button => button.disabled);
  };
  assert.deepEqual(guardState({mode:'allow',error:'測試巡檢失敗'}), [true,false,false]);
  assert.ok(modal.textContent.includes('目前人工模式：允許') && modal.textContent.includes('測試巡檢失敗'));
  await guardButtons()[1].handlers.click(); await flush();
  assert.deepEqual(writes.at(-1), {path:guardPath,body:{mode:'reduce_only',revision:3}});
  assert.deepEqual(guardState({}), [true,true,false]);
  assert.deepEqual(guardState({revision:null}), [true,true,true]);
  assert.deepEqual(guardState({revision:4,mode:'unknown'}), [true,true,true]);
  assert.deepEqual(guardState({mode:'allow',enabled:false}), [true,true,true]);
  assert.deepEqual(guardState({enabled:true}), [true,false,false]);
  let finishReview;
  confirmed = new Promise(resolve => { finishReview = resolve; });
  const writesBeforeReview = writes.length;
  const reviewGuard = guardButtons()[1].handlers.click();
  guardState({revision:5});
  finishReview(true);
  await reviewGuard; await flush();
  assert.equal(writes.length, writesBeforeReview);
  assert.ok(modal.textContent.includes('帳戶狀態已更新，請重新確認。'));
  confirmed = true;
  guardReadError = '帳戶 API 讀取失敗';
  await guardButtons()[1].handlers.click(); await flush();
  assert.deepEqual(guardButtons().map(button => button.disabled), [true,true,true]);
  assert.ok(modal.textContent.includes(guardReadError));
  guardReadError = '';
  tabs.find((t) => t.textContent === '算力與診斷').handlers.click();
  const scanBtn = findOne(modal, (el) => el.classList.contains('core-action-btn') && el.textContent.includes('執行連線檢查'));
  scanBtn.handlers.click(); scanBtn.handlers.click(); await flush();
  assert.equal(writes.filter(w=>w.path.includes('connectivity')).length, 1);
  assert.ok(modal.textContent.includes('測試逾時') && modal.textContent.includes('149 ms'));

  // A filled CSS entrance keeps its pending finished promise when reversed mid-flight.
  function entranceAnimation(animationName) {
    let resolve, reject;
    return {
      animationName, currentTime: 200, playbackRate: 1, playState: 'finished', finished: Promise.resolve(),
      reverse() {
        if (this.playState !== 'running') {
          this.finished = new Promise((done, fail) => { resolve = done; reject = fail; });
        }
        this.playbackRate *= -1;
        this.playState = 'running';
      },
      finish() {
        this.currentTime = this.playbackRate < 0 ? 0 : 200;
        this.playState = 'finished';
        resolve?.();
      },
      cancel() {
        this.currentTime = null;
        this.playState = 'idle';
        reject?.(new Error('Animation canceled'));
      },
    };
  }
  const entranceNames = ['core-backdrop-enter', 'core-win-enter'];
  let motions = entranceNames.map(entranceAnimation);
  modal.getAnimations = (options) => options?.subtree ? motions : [motions[0]];
  const closeButton = findOne(modal, (el) => el.classList.contains('core-modal-close'));

  // A queued second close leaves the exit moving in the same direction.
  fireKey({ key: 'Escape' });
  closeButton.handlers.click();
  assert.equal(modal.hidden, false);
  assert.equal(modal.inert, true);
  assert.ok(motions.every((motion) => motion.playbackRate < 0));

  // Reopening halfway through the exit must survive the old completion callback.
  motions.forEach((motion) => { motion.currentTime = 90; });
  orbitals[0].handlers.click();
  assert.equal(modal.inert, false);
  assert.ok(motions.every((motion) => motion.playbackRate > 0));
  motions.forEach((motion) => motion.finish());
  await flush();
  assert.equal(modal.hidden, false);

  // Keep the dialog visible until both its backdrop and window finish exiting.
  closeButton.handlers.click();
  motions[0].finish();
  await flush();
  assert.equal(modal.hidden, false);
  motions[1].finish();
  await flush();
  assert.equal(modal.hidden, true);

  motions = entranceNames.map(entranceAnimation);
  reduceMotion = true;
  orbitals[0].handlers.click();
  assert.equal(modal.hidden, false);
  fireKey({ key: 'Escape' });
  assert.equal(modal.hidden, true);
  reduceMotion = false;
  delete modal.getAnimations;

  // 3. Clicking canvas opens diagnostics & triggers pulse ring.
  const canvas = findOne(hud, (el) => el.className === 'core-canvas');
  canvas.handlers.click();
  assert.equal(modal.hidden, false);
  assert.ok(modal.textContent.includes('穩定度構成明細'));
  fireKey({ key: 'Escape' });
  assert.equal(modal.hidden, true);

  // 4. Open diagnostics from the dock, preview each form, then resume automatic selection.
  const dock = findOne(hud, (el) => el.classList.contains('core-dock'));
  const diagnosticsBtn = findOne(dock, (el) => el.tagName === 'button' && el.textContent === '全息檢視');
  diagnosticsBtn.handlers.click({currentTarget: diagnosticsBtn});
  assert.equal(modal.hidden, false);
  assert.equal(document.activeElement, closeButton);
  fireKey({key: 'Tab', shiftKey: true});
  assert.equal(document.activeElement, modal.querySelectorAll('button').at(-1));
  fireKey({key: 'Tab'});
  assert.equal(document.activeElement, closeButton);
  const shapes = ['正八面體', '弧度線條', '示波波形'];
  const labels = ['自動跟隨', ...shapes.map((shape) => `預覽：${shape}`)];
  const formButton = (label) => findOne(modal, (el) => el.tagName === 'button' && el.textContent === label);
  const assertSelection = (selected) => {
    for (const label of labels) {
      const button = formButton(label);
      assert.ok(button, label);
      assert.equal(button.attrs['aria-pressed'], String(label === selected), label);
      assert.equal(button.classList.contains('on'), label === selected, label);
    }
  };
  assertSelection('自動跟隨');
  const telemetry = () => (listeners['fx-status'] || []).forEach(fn => fn({detail: FX.status}));
  formButton('預覽：弧度線條').focus();
  telemetry();
  assert.equal(document.activeElement, formButton('預覽：弧度線條'));
  for (const shape of shapes) {
    const label = `預覽：${shape}`;
    formButton(label).handlers.click();
    assertSelection(label);
    assert.ok(modal.textContent.includes(`預覽檢視：${shape}`));
  }
  formButton('自動跟隨').handlers.click();
  assertSelection('自動跟隨');
  assert.ok(modal.textContent.includes('系統自動判定：'));
  fireKey({ key: 'Escape' });
  assert.equal(modal.hidden, true);
  assert.equal(document.activeElement, diagnosticsBtn);

  // 5. Clicking service opens Service Tactical Inspector instead of leaving page.
  const svcBtns = findAll(hud, (el) => el.classList.contains('core-svc'));
  assert.equal(svcBtns.length, 2);
  svcBtns[1].handlers.click({currentTarget: svcBtns[1]});
  const svcModal = findOne(hud, (el) => el.classList.contains('core-svc-modal'));
  assert.equal(svcModal.hidden, false);
  await flush();
  assert.ok(svcModal.textContent.includes('真實日誌測試'));
  assert.ok(svcModal.textContent.includes('前往完整系統頁'));
  const serviceClose = findOne(svcModal, el => el.classList.contains('core-modal-close'));
  assert.equal(document.activeElement, serviceClose);
  fireKey({key: 'Tab', shiftKey: true});
  assert.equal(document.activeElement.textContent, '關閉小頁');
  fireKey({key: 'Tab'});
  assert.equal(document.activeElement, serviceClose);
  fireKey({key: '/', target: serviceClose});
  fireKey({key: 'Escape'});
  assert.equal(svcModal.hidden, false);
  assert.equal(document.activeElement, serviceClose);
  telemetry();
  fireKey({ key: 'Escape' });
  assert.equal(svcModal.hidden, true);
  assert.equal(document.activeElement, findOne(hud, el => el.dataset.focusKey === 'service:shadow'));

  // 6. The event drawer animates between the rendered heights of its filters.
  const subBtn = findOne(hud, (el) => el.classList.contains('core-sub-btn'));
  subBtn.handlers.click();
  const eventsDrawer = findOne(hud, (el) => el.classList.contains('core-events'));
  assert.equal(eventsDrawer.hidden, false);
  const filterBtns = findAll(eventsDrawer, (el) => el.classList.contains('core-filter-btn'));
  function checkFilter(label) {
    for (const button of filterBtns) {
      assert.equal(button.attrs['aria-pressed'], String(button.textContent === label), button.textContent);
    }
  }
  function chooseFilter(label) {
    filterBtns.find((button) => button.textContent === label).handlers.click();
    checkFilter(label);
  }
  const eventsBody = findOne(eventsDrawer, (el) => el.classList.contains('core-events-body'));
  let heightLimit = Infinity;
  const naturalHeight = () => Math.min(heightLimit, 100 + 50 * eventsBody.children.length);
  const heightMotions = [];
  Object.defineProperty(eventsDrawer, 'offsetHeight', { get() {
    const motion = heightMotions.at(-1);
    return motion?.playState === 'running' ? motion.visibleHeight : naturalHeight();
  } });
  eventsDrawer.animate = (frames, options) => {
    assert.ok((options?.duration ?? options) > 0);
    const motion = {
      frames, playState: 'running', visibleHeight: parseFloat(frames[0].height),
      cancel() { this.playState = 'idle'; this.oncancel?.(); },
    };
    heightMotions.push(motion);
    return motion;
  };

  checkFilter('全部');
  const allHeight = eventsDrawer.offsetHeight;
  chooseFilter('嚴重');
  assert.ok(eventsDrawer.textContent.includes('沒有事件紀錄'));
  const emptyHeight = naturalHeight();
  assert.ok(emptyHeight < allHeight);
  assert.equal(heightMotions.length, 1);
  assert.deepEqual(heightMotions[0].frames.map((f) => f.height), [`${allHeight}px`, `${emptyHeight}px`]);

  // Another click near the end of the collapse should expand from that visible height.
  const midway = emptyHeight + 10;
  heightMotions[0].visibleHeight = midway;
  chooseFilter('預警');
  assert.ok(eventsDrawer.textContent.includes('橋接狀態'));
  const warningHeight = naturalHeight();
  assert.ok(warningHeight > midway);
  assert.equal(heightMotions[0].playState, 'idle');
  assert.equal(heightMotions.length, 2);
  assert.deepEqual(heightMotions[1].frames.map((f) => f.height), [`${midway}px`, `${warningHeight}px`]);

  reduceMotion = true;
  chooseFilter('全部');
  assert.equal(heightMotions[1].playState, 'idle');
  assert.equal(eventsDrawer.offsetHeight, allHeight);
  assert.equal(heightMotions.length, 2);
  reduceMotion = false;

  heightLimit = emptyHeight;
  chooseFilter('預警');
  assert.equal(eventsDrawer.offsetHeight, heightLimit);
  assert.equal(heightMotions.length, 2);
  const eventDock = findOne(hud, el => el.classList.contains('core-dock-btn') && el.textContent.startsWith('事件流'));
  const alertBadge = findOne(eventDock, el => el.classList.contains('core-dock-badge'));
  const alertCount = Number(alertBadge.textContent);
  const healthyOps = {services:[{id:'console',name:'控制台',state:'ready'}],dependencies:[]};
  const fault = {error:'測試巡檢失敗'}, withFault = {...healthyOps,shadow_portfolio:fault};
  const isolated = FX.core.derive({}, withFault, false);
  assert.deepEqual([isolated.mode,isolated.cause,isolated.stability], ['critical','portfolio',90]);
  assert.ok(isolated.breakdown.some(line => line.includes(fault.error)));
  assert.ok(FX.core.buildMessages({},withFault,false)[0].includes(fault.error));
  const hold = FX.core.settleMode(null,isolated,true);
  assert.equal(hold.mode,'critical');
  assert.equal(FX.core.settleMode(hold,FX.core.derive({},healthyOps,false),true).mode,'normal');
  const serviceAndFault = {...withFault,services:[{id:'console',name:'控制台',state:'stopped'}]};
  const combined = FX.core.derive({},serviceAndFault,false);
  assert.equal(combined.cause,'service');
  assert.ok(combined.notes[0].includes('控制台') && combined.breakdown.some(line => line.includes(fault.error)));
  assert.equal(FX.core.derive({},serviceAndFault,true).cause,'unreachable');
  apiResponses['/api/operations'].shadow_portfolio = {error:'測試巡檢失敗'};
  telemetry();
  assert.equal(hud.dataset.mode,'critical');
  assert.equal(findOne(hud,el => el.classList.contains('core-stext')).textContent,'嚴重・組合模擬帳戶巡檢異常');
  assert.ok(findOne(hud,el => el.classList.contains('core-legend') && el.title?.includes('組合模擬帳戶巡檢異常')));
  chooseFilter('嚴重');
  assert.equal(Number(alertBadge.textContent), alertCount + 1);
  const portfolioEvent = findOne(eventsBody, el => el.classList.contains('core-event-item') && el.textContent.includes('影子組合'));
  assert.ok(portfolioEvent.classList.contains('critical') && portfolioEvent.textContent.includes('測試巡檢失敗'));
  assert.ok(findOne(portfolioEvent, el => el.href === '#/risk'));
  findOne(portfolioEvent, el => el.textContent === '開啟工作台' && el.tagName === 'button').handlers.click();
  await flush();
  assert.equal(modal.hidden, false);
  assert.ok(modal.textContent.includes('組合模擬帳戶的人工護欄'));
  tabs.find(t => t.textContent === '核心全息檢視').handlers.click();
  assert.ok(modal.textContent.includes('組合模擬帳戶巡檢異常：測試巡檢失敗（−10）'));
  assert.ok(modal.textContent.includes('系統自動判定：嚴重異常：組合模擬帳戶巡檢異常'));
  delete apiResponses['/api/operations'].shadow_portfolio;
  telemetry();
  assert.equal(Number(alertBadge.textContent), alertCount);
  assert.equal(hud.dataset.mode,'warning'); // The pre-existing bridge and shadow pause still need attention.
  assert.ok(!modal.textContent.includes('測試巡檢失敗'));
  fireKey({ key: 'Escape' });
  assert.equal(eventsDrawer.hidden, true);

  // 7. Jarvis Agent drawer: '/' ignored in input, opened otherwise, handles slash & natural queries.
  const agentDrawer = findOne(hud, (el) => el.classList.contains('core-agent'));
  assert.equal(agentDrawer.hidden, true);
  fireKey({ key: '/', target: { tagName: 'INPUT' } });
  assert.equal(agentDrawer.hidden, true);
  fireKey({ key: '/', target: { tagName: 'DIV' } });
  assert.equal(agentDrawer.hidden, false);

  const agentInput = findOne(agentDrawer, (el) => el.classList.contains('core-agent-input'));
  const agentForm = findOne(agentDrawer, (el) => el.classList.contains('core-agent-form'));
  agentInput.value = '/open 全息';
  agentForm.handlers.submit({preventDefault() {}});
  await flush();
  assert.equal(agentDrawer.hidden, true);
  assert.equal(modal.hidden, false);
  assert.equal(document.activeElement, closeButton);
  fireKey({key: 'Escape'});
  fireKey({key: '/', target: {tagName: 'DIV'}});
  agentInput.value = '各工作站算力狀況如何？';
  agentForm.handlers.submit({ preventDefault() {} });
  await flush();
  assert.equal(writes.at(-1).path, '/api/operations/assistant');
  assert.ok(agentDrawer.textContent.includes('辦公室工作站'));

  agentInput.value = '/scan';
  agentForm.handlers.submit({ preventDefault() {} });
  await flush();
  const act = txt => findOne(agentDrawer, el=>el.classList.contains('core-action-btn') && el.textContent===txt);
  assert.ok(act('確認執行'));
  const originalCount = writes.length;
  act('取消').handlers.click();
  assert.equal(writes.length, originalCount);
  agentInput.value='/scan'; agentForm.handlers.submit({ preventDefault() {} }); await flush();
  const send = act('確認執行').handlers.click; send(); send(); await flush();
  assert.equal(writes.length, originalCount+1);
  assert.ok(agentDrawer.textContent.includes('有項目未通過'));

  // Batch responses belong to the submitted request. Each partial receipt requires a new click.
  const batchWrites = () => writes.filter(w => w.path.startsWith('/api/batches/'));
  const batchId = 'native:alpha';
  const newestCard = () => findAll(agentDrawer, el => el.classList.contains('core-agent-msg') && el.classList.contains('agent')).at(-1);
  const control = (label) => findOne(newestCard(), el => el.tagName === 'button' && el.textContent === label);
  async function askAssistant(text) {
    agentInput.value = text; agentForm.handlers.submit({preventDefault() {}});
    await flush();
  }
  assistantProposal = {kind:'open',href:'#/shadow'};
  await askAssistant('哪些策略有資格納入影子？');
  assert.ok(findOne(newestCard(), el => el.href === '#/shadow'));
  assert.equal(control('確認執行'), null);
  assistantProposal = {kind:'confirm',label:'掃描整個策略庫，按可用容量為合格策略建立影子管道並指派執行位置',
    path:'/api/shadow/_auto',body:{},target:'all'};
  await askAssistant('執行整個策略庫自動納入');
  assert.equal(control('確認執行'), null);
  assert.equal(writes.filter(w => w.path === '/api/shadow/_auto').length, 0);
  const enroll = control('確認整庫建立並指派').handlers.click;
  await submitOnce(enroll);
  assert.equal(writes.filter(w => w.path === '/api/shadow/_auto').length, 1);
  const prepareBatch = async (action, requestId) => {
    assistantProposal = {kind:'confirm', label:'測試批次控制', target:batchId,
      path:'/api/batches/' + encodeURIComponent(batchId) + '/' + action, body:{request_id:requestId, version:'v1'}};
    await askAssistant('處理批次');
    return control('確認執行').handlers.click;
  };
  const partial = (id, extra = {}) => ({ok:false, message:'批次控制有待續做',
    receipt:{request_id:id,state:'partial',retry_eligible:true,completed_steps:['control_marker'],
      pending_steps:['save_generation'],failed_step:'save_generation'}, ...extra});
  const conflict = (body) => Object.assign(new Error('提交失敗（409）'), {status:409,body});
  async function submitOnce(button) { button(); button(); await flush(); }
  const pause = await prepareBatch('pause', 'request-a');
  const original = {path:assistantProposal.path,body:{...assistantProposal.body}};
  batchReplies.push(conflict(partial('request-a')));
  await submitOnce(pause);
  assert.deepEqual(batchWrites(), [original]);
  assert.ok(newestCard().textContent.includes('已完成：批次旗標') && newestCard().textContent.includes('待處理：保存控制世代'));
  const retry = control('確認續做未完成步驟').handlers.click, cancelRetry = control('取消續做').handlers.click;
  pause(); await flush(); assert.equal(batchWrites().length, 1);
  batchReplies.push(partial('request-a', {batch:{id:batchId,round:'native',control_receipt:{
    request_id:'request-a',requested_version:'v1',action:'pause',batch_id:batchId,round:'native'}}}));
  await submitOnce(retry);
  assert.deepEqual(batchWrites(), [original,original]);
  cancelRetry(); retry(); await flush();
  assert.ok(control('確認續做未完成步驟'));
  assert.equal(batchWrites().length, 2);
  batchReplies.push({ok:true,message:'暫停已完成',receipt:{request_id:'request-a',state:'complete',
    retry_eligible:false,completed_steps:['control_marker','save_generation'],pending_steps:[]}});
  await submitOnce(control('確認續做未完成步驟').handlers.click);
  assert.deepEqual(batchWrites(), [original,original,original]);
  assert.ok(newestCard().textContent.includes('暫停已完成') && !control('確認續做未完成步驟'));

  const resume = await prepareBatch('resume','request-b');
  batchReplies.push(conflict(partial('request-b')));
  await submitOnce(resume);
  const abandoned = control('確認續做未完成步驟').handlers.click;
  control('取消續做').handlers.click(); abandoned(); await flush();
  assert.equal(batchWrites().length, 4);
  assert.ok(newestCard().textContent.includes('已取消續做') && newestCard().textContent.includes('已完成：批次旗標'));
  assert.ok(findOne(newestCard(), el => el.href === '#/system'));

  for (const invalid of [
    partial('different-request'),
    partial('request-c', {batch:{id:'different-batch'}}),
    partial('request-c', {batch:{id:batchId,control_receipt:{requested_version:'v2'}}}),
    partial('request-c', {batch:{id:batchId,control_receipt:{action:'resume'}}}),
    partial('request-c', {batch:{id:batchId,round:'native',control_receipt:{round:'first'}}}),
    partial('request-c', {batch:{id:batchId,control_receipt:{retry_eligible:false}}}),
    partial('request-c', {receipt:{...partial('request-c').receipt,retry_eligible:false}}),
  ]) {
    const cancel = await prepareBatch('cancel','request-c'), previous = batchWrites().length;
    batchReplies.push(conflict(invalid));
    await submitOnce(cancel);
    assert.equal(batchWrites().length, previous + 1);
    assert.equal(control('確認續做未完成步驟'), null);
    assert.ok(findOne(newestCard(), el => el.href === '#/system'));
    assert.ok(newestCard().textContent.includes(JSON.stringify(invalid,null,2)));
  }
  assistantProposal = null;

  // 7b. Clicking outside agent drawer closes it; inside or wake button keeps it open.
  const agentWakeBtn = findOne(hud, (el) => el.classList.contains('core-dock-jarvis'));
  assert.ok(agentWakeBtn);
  firePointerDown(agentInput);
  assert.equal(agentDrawer.hidden, false);
  firePointerDown(agentWakeBtn);
  assert.equal(agentDrawer.hidden, false);
  firePointerDown(canvas);
  assert.equal(agentDrawer.hidden, true);
  fireKey({ key: '/', target: { tagName: 'DIV' } });
  assert.equal(agentDrawer.hidden, false);

  // 8. Destroy cleans up keydown and pointerdown listeners.
  let reviewCancelled = false;
  hud.addEventListener('fx-core-dispose', () => { reviewCancelled = true; });
  view.destroy();
  assert.equal(reviewCancelled, true);
  fireKey({ key: 'Escape' });
  firePointerDown(canvas);
  assert.equal(agentDrawer.hidden, false); // No longer reacted after destroy.

  console.log('ok');
})().catch((err) => { console.error(err); process.exitCode = 1; });
"""
    path = tmp_path / "core_hud_interactions.js"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_optional_chromium_hud_overlay_geometry_and_navigation():
    playwright = pytest.importorskip("playwright.sync_api")
    static = CORE_JS.parents[1]
    services = [{"id": str(n), "name": f"服務 {n}", "state": "ready"} for n in range(10)]
    shadow_detail = "進程存活，正在等待工作站回報最新行情與影子帳本的同步狀態。"
    services.append({"id": "shadow", "name": "影子帳本", "state": "ready", "detail": shadow_detail})
    responses = {
        "/api/operations": {"services": services},
        "/api/shadow/workers": {"pool": [], "workers": []},
        "/api/operations/shadow-guard": {"enabled": True, "mode": "allow", "revision": 1},
    }
    writes = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != "hud.test":
            return route.abort()
        if route.request.method != "GET":
            writes.append(url.path)
            return route.fulfill(status=403, json={})
        if url.path.startswith("/api/"):
            return route.fulfill(json=responses.get(url.path, {}))
        file = static / ("index.html" if url.path == "/" else url.path.removeprefix("/static/"))
        if file.is_file():
            return route.fulfill(path=file, content_type=mimetypes.guess_type(file)[0])
        return route.fulfill(status=404)

    in_viewport = """el => {
      const r = el.getBoundingClientRect();
      return r.height > 0 && r.top >= 0 && r.bottom <= innerHeight + 1;
    }"""
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(executable_path=os.environ.get("M5_CHROMIUM_EXECUTABLE"))
        except playwright.Error as exc:
            pytest.skip(f"Chromium 無法在此環境啟動：{exc}")
        page = browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", serve)
        page.goto("http://hud.test/#/system")
        page.goto("http://hud.test/#/core")
        page.locator(".core-sub-btn").click()
        assert page.locator(".core-events").evaluate(in_viewport)
        page.keyboard.press("Escape")
        page.locator(".core-svc").last.click()
        assert page.locator(".core-svc-window").evaluate(in_viewport)
        page.keyboard.press("Escape")
        page.locator(".core-dock-jarvis").click()
        agent = page.locator(".core-agent-input")
        agent.fill("/help")
        agent.press("Enter")
        assert page.locator(".core-agent-msg.agent").last.evaluate(in_viewport)
        assert agent.evaluate(in_viewport)
        agent.fill("/open 全息")
        agent.press("Enter")
        assert page.locator(".core-agent").is_hidden()
        assert page.locator(".core-modal .core-modal-close").evaluate("el => el === document.activeElement")
        page.keyboard.press("Escape")

        shadow_summary = page.locator(".core-shadow").filter(has_text=shadow_detail)
        shadow_summary.wait_for()
        summaries = page.locator("button.core-tactical-sec")
        assert summaries.count() == 2
        for width, height in [(390, 844), (1280, 600)]:
            page.set_viewport_size({"width": width, "height": height})
            for button in summaries.all():
                button.hover()
                assert button.evaluate("""el => {
                    const box = el.getBoundingClientRect();
                    const bottom = el.lastElementChild.getBoundingClientRect().bottom;
                    return bottom <= box.bottom - parseFloat(getComputedStyle(el).paddingBottom);
                }"""), button.inner_text()
        assert shadow_summary.evaluate("el => el.clientHeight > parseFloat(getComputedStyle(el).lineHeight)")

        page.set_viewport_size({"width": 1440, "height": 900})
        page.locator(".core-fs").click()
        page.locator(".core-hud.is-fs").wait_for()
        assert page.locator(".core-sub-btn").evaluate("""el => {
          const r = el.getBoundingClientRect();
          return [.15, .5, .85].every(x => el.contains(document.elementFromPoint(r.x + x*r.width, r.y + r.height/2)));
        }""")
        page.locator(".core-sub-btn").click()
        assert page.locator(".core-events").is_visible()
        page.keyboard.press("Escape")
        page.locator(".core-fs").click()
        page.locator(".core-dock").get_by_role("button", name="影子風控").click()
        page.locator(".core-risk-pill").nth(1).click()
        page.locator("dialog.core-review[open]").wait_for()
        page.go_back()
        page.wait_for_function("location.hash === '#/system' && !document.querySelector('dialog.core-review, .core-hud')")
        assert not writes and not errors
        browser.close()


def test_core_polls_pause_when_hidden_and_copy_avoids_internal_names():
    """審查 2026-12-06：核心頁輪詢走 FX.visiblePoll（頁面隱藏即暫停）；介面文字不露接口路徑、原始 JSON 或代號字樣。"""
    source = CORE_JS.read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)
    assert re.search(r"FX\.visiblePoll\(async \(signal\) => \{\s*try \{\s*const o = await FX\.get\(\"/api/operations\"", code)
    assert re.search(r"FX\.visiblePoll\(async \(signal\) => \{\s*try \{\s*const w = await FX\.get\(\"/api/shadow/workers\"", code)
    assert "setTimeout(poll" not in code and "setTimeout(pollWk" not in code
    strings = re.findall(r'"([^"\n]*)"|`([^`\n]*)`', code)
    visible = [a or b for a, b in strings]
    assert not [s for s in visible if "J.A.R.V.I.S" in s or s.startswith("ID:") or "ID: " in s]
    assert not [s for s in visible if re.search(r"[\u4e00-\u9fff].*/api/|/api/.*[\u4e00-\u9fff]", s)]
    assert "msg.params = proposal.label + \"\\n\" + proposal.path" not in code
