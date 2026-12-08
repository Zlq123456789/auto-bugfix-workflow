"""The composer-entry injector must stay inert unless it is explicitly useful."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from bugfix_workflow import ui_injector

INJECT_JS = Path.home() / ".gemini/config/plugins/ha-auto-bugfix/native/composer-entry/inject.js"


def _find_node() -> str | None:
    candidates = [
        Path.home() / "Library/Application Support/Antigravity/bin/agy-node",
        shutil.which("node"),
    ]
    for cand in candidates:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _run_node(script: str) -> subprocess.CompletedProcess[str]:
    node = _find_node()
    if not node:
        pytest.skip("No Node runtime available")
    env = os.environ.copy()
    for key in list(env):
        if key in {"NODE_OPTIONS", "BASH_ENV", "PYTHONPATH", "NODE_USE_ENV_PROXY", "TOYBOX_SANDBOX_SOCK"} or key.startswith(
            ("SANDBOX_CENTER_", "CODEBUDDY_SANDBOX_")
        ):
            env.pop(key, None)
    return subprocess.run([node, "-e", script], env=env, capture_output=True, text=True, check=True)


def test_disabled_by_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HA_BUGFIX_NO_UI_ENTRY", "1")
    monkeypatch.setenv("HA_BUGFIX_ENTRY_DIR", str(tmp_path))
    assert ui_injector.start_injector() == "disabled"


def test_missing_injector_dir_is_skipped(monkeypatch, tmp_path):
    monkeypatch.delenv("HA_BUGFIX_NO_UI_ENTRY", raising=False)
    monkeypatch.setenv("HA_BUGFIX_ENTRY_DIR", str(tmp_path / "does-not-exist"))
    assert ui_injector.start_injector().startswith("skipped")


def test_already_running_short_circuits(monkeypatch, tmp_path):
    (tmp_path / "run.sh").write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.delenv("HA_BUGFIX_NO_UI_ENTRY", raising=False)
    monkeypatch.setenv("HA_BUGFIX_ENTRY_DIR", str(tmp_path))
    monkeypatch.setattr(ui_injector, "injector_running", lambda: True)
    assert ui_injector.start_injector() == "already running"


def test_injector_running_reads_lock(monkeypatch, tmp_path):
    import tempfile

    lock = tmp_path / "ha-bugfix-composer-entry.lock"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    lock.write_text("999999", encoding="utf-8")
    # A pid that cannot exist must not be reported as running.
    assert ui_injector.injector_running() is False
    lock.write_text(str(os.getpid()), encoding="utf-8")
    assert ui_injector.injector_running() is True


def test_inject_js_syntax():
    node = _find_node()
    if not node:
        pytest.skip("No Node runtime available")
    env = os.environ.copy()
    for key in list(env):
        if key in {"NODE_OPTIONS", "BASH_ENV", "PYTHONPATH", "NODE_USE_ENV_PROXY"} or key.startswith(
            ("SANDBOX_CENTER_", "CODEBUDDY_SANDBOX_")
        ):
            env.pop(key, None)
    res = subprocess.run([node, "--check", str(INJECT_JS)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_inject_js_upgrades_v1_and_opens_aux_pane_via_store():
    harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(INJECT_JS))}, 'utf8');

function makeEl(tag) {{
  return {{
    tagName: tag.toUpperCase(),
    id: '',
    type: '',
    title: '',
    className: '',
    innerHTML: '',
    textContent: '',
    attrs: {{}},
    children: [],
    parentNode: null,
    parentElement: null,
    listeners: {{}},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }},
    addEventListener(type, fn) {{ (this.listeners[type] ||= []).push(fn); }},
    appendChild(child) {{
      child.parentNode = this;
      child.parentElement = this;
      this.children.push(child);
      return child;
    }},
    removeChild(child) {{
      this.children = this.children.filter(c => c !== child);
      child.parentNode = null;
      child.parentElement = null;
    }},
    querySelector(sel) {{
      if (sel === ':scope > div') return this.children.find(c => c.tagName === 'DIV') || null;
      if (sel === '[data-ha-bugfix-entry="1"]') {{
        for (const c of this.children) {{
          if (c.getAttribute && c.getAttribute('data-ha-bugfix-entry') === '1') return c;
          const nested = c.querySelector && c.querySelector(sel);
          if (nested) return nested;
        }}
      }}
      return null;
    }},
    closest(sel) {{
      let cur = this;
      while (cur) {{
        if (sel === '[data-agent-composer-root]' && cur === footer) return footer;
        cur = cur.parentElement;
      }}
      return null;
    }},
    click() {{
      const ev = {{ preventDefault() {{}}, stopPropagation() {{}}, currentTarget: this }};
      for (const fn of this.listeners.click || []) fn(ev);
    }},
  }};
}}

const footer = makeEl('div');
const leftGroup = makeEl('div');
footer.appendChild(leftGroup);

// Simulate stale v1 button
const staleBtn = makeEl('button');
staleBtn.id = 'ha-bugfix-composer-entry';
staleBtn.setAttribute('data-ha-bugfix-entry', '1');
leftGroup.appendChild(staleBtn);

const dispatches = [];
const navCalls = [];
let sidebarClicked = false;

const store = {{
  getState: () => ({{
    sidePanelV2: {{ conversationPanes: {{}} }},
    sidePanel: {{ conversationPanes: {{}} }},
    mcpServerStatesApi: {{ queries: {{}} }},
  }}),
  dispatch: (action) => dispatches.push(action),
}};
const router = {{
  navigate: (opts) => navCalls.push(opts),
  buildRouteTree: () => ({{}}),
}};
footer.__reactFiber$test = {{
  tag: 10,
  memoizedProps: {{ value: {{ store }} }},
  return: {{
    tag: 10,
    memoizedProps: {{ value: router }},
    return: {{
      tag: 10,
      memoizedProps: {{ value: {{ cascadeId: 'test-conv-1' }} }},
      return: null,
    }},
  }},
}};

const sidebarLink = {{ click() {{ sidebarClicked = true; }} }};

const doc = {{
  body: makeEl('body'),
  createElement: makeEl,
  getElementById(id) {{
    const scan = (el) => {{
      if (el.id === id) return el;
      for (const c of el.children || []) {{
        const hit = scan(c);
        if (hit) return hit;
      }}
      return null;
    }};
    return scan(footer);
  }},
  querySelectorAll(sel) {{
    if (sel === '[data-agent-composer-root]') return [footer];
    if (sel === '[data-ha-bugfix-entry="1"], #ha-bugfix-composer-entry') {{
      const res = [];
      const scan = (el) => {{
        if (el.id === 'ha-bugfix-composer-entry' || (el.getAttribute && el.getAttribute('data-ha-bugfix-entry') === '1')) res.push(el);
        for (const c of el.children || []) scan(c);
      }};
      scan(footer);
      return res;
    }}
    return [];
  }},
  querySelector(sel) {{
    if (sel.includes('plugin-sidebar-sortable-item')) return sidebarLink;
    if (sel === '[data-testid="aux-pane-split"]') return footer;
    return null;
  }},
}};

const win = {{
  location: {{ pathname: '/c/test-conv-1', search: '?project=p1' }},
  __HA_BUGFIX_COMPOSER_OBSERVER__: {{ disconnect() {{}} }},
  addEventListener() {{}},
  removeEventListener() {{}},
}};
const ctx = vm.createContext({{
  window: win,
  document: doc,
  URLSearchParams,
  history: {{ pushState() {{}} }},
  PopStateEvent: function() {{}},
  setTimeout,
}});
const mountRes = vm.runInContext(src, ctx);
const secondRes = vm.runInContext(src, ctx);
const mountedBtn = doc.getElementById('ha-bugfix-composer-entry');
mountedBtn.click();
const searchResult = navCalls[0] && navCalls[0].search({{ project: 'p1', tab: 'old' }});

console.log(JSON.stringify({{
  mountRes,
  secondRes,
  version: mountedBtn.getAttribute('data-ha-bugfix-version'),
  staleStillPresent: leftGroup.children.includes(staleBtn),
  sidebarClicked,
  dispatches,
  searchResult,
  replace: navCalls[0] && navCalls[0].replace,
}}));
"""
    proc = _run_node(harness)
    data = json.loads(proc.stdout)
    assert data["mountRes"] == "mounted"
    assert data["secondRes"] == "already"
    assert data["version"] == "9"
    assert data["staleStillPresent"] is False
    assert data["sidebarClicked"] is False
    assert data["replace"] is True
    assert data["searchResult"] == {
        "project": "p1",
        "tab": "mcp_app__ha-auto-bugfix%5Fworkbench__open%5Fbugfix%5Fpanel",
    }
    assert len(data["dispatches"]) == 2
    assert data["dispatches"][0]["type"] == "sidePanelV2/setContent"
    assert data["dispatches"][0]["payload"]["panelScope"] == {"kind": "cascadeId", "cascadeId": "test-conv-1"}
    assert data["dispatches"][0]["payload"]["tabId"] == "mcp_app__ha-auto-bugfix%5Fworkbench__open%5Fbugfix%5Fpanel"
    assert data["dispatches"][0]["payload"]["content"]["type"] == "mcpAppView"
    assert data["dispatches"][1] == {
        "type": "sidePanel/setSidePanelOpen",
        "payload": {"panelScope": {"kind": "cascadeId", "cascadeId": "test-conv-1"}, "isOpen": True},
    }


def test_inject_js_falls_back_to_titlebar_menu_without_store():
    harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(INJECT_JS))}, 'utf8');

function makeEl(tag) {{
  return {{
    tagName: tag.toUpperCase(),
    id: '',
    attrs: {{}},
    children: [],
    parentNode: null,
    parentElement: null,
    listeners: {{}},
    textContent: '',
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }},
    addEventListener(type, fn) {{ (this.listeners[type] ||= []).push(fn); }},
    dispatchEvent() {{}},
    appendChild(child) {{ child.parentNode = this; child.parentElement = this; this.children.push(child); return child; }},
    removeChild(child) {{ this.children = this.children.filter(c => c !== child); }},
    querySelector(sel) {{
      if (sel === ':scope > div') return this.children.find(c => c.tagName === 'DIV') || null;
      return null;
    }},
    closest() {{ return null; }},
    click() {{
      const ev = {{ preventDefault() {{}}, stopPropagation() {{}}, currentTarget: this }};
      for (const fn of this.listeners.click || []) fn(ev);
    }},
  }};
}}

const footer = makeEl('div');
const leftGroup = makeEl('div');
footer.appendChild(leftGroup);

const events = [];
const moreBtn = {{ click() {{ events.push('more'); }} }};
const triggerBtn = {{ dispatchEvent(ev) {{ events.push('hover'); }}, click() {{ events.push('plugins'); }} }};
const itemBtn = {{ textContent: 'HA Auto Bugfix', click() {{ events.push('item'); }} }};
const sidebarLink = {{ click() {{ events.push('sidebar'); }} }};

const doc = {{
  body: makeEl('body'),
  createElement: makeEl,
  getElementById(id) {{
    return leftGroup.children.find(c => c.id === id) || null;
  }},
  querySelectorAll(sel) {{
    if (sel === '[data-agent-composer-root]') return [footer];
    if (sel === '[data-testid="plugins-submenu-mcp-app-item"]') return events.includes('plugins') ? [itemBtn] : [];
    return [];
  }},
  querySelector(sel) {{
    if (sel === '[data-testid="titlebar-more-actions"]') return moreBtn;
    if (sel === '[data-testid="plugins-submenu-trigger"]') return events.includes('more') ? triggerBtn : null;
    if (sel.includes('plugin-sidebar-sortable-item')) return sidebarLink;
    return null;
  }},
}};

const ctx = vm.createContext({{
  window: {{ location: {{ pathname: '/c/conv-2', search: '' }} }},
  document: doc,
  URLSearchParams,
  MouseEvent: function(name) {{ this.name = name; }},
  history: {{ pushState() {{ events.push('pushState'); }} }},
  PopStateEvent: function() {{}},
  setTimeout: (fn) => {{ fn(); return 0; }},
}});

vm.runInContext(src, ctx);
doc.getElementById('ha-bugfix-composer-entry').click();
console.log(JSON.stringify({{ events }}));
"""
    proc = _run_node(harness)
    data = json.loads(proc.stdout)
    assert "sidebar" not in data["events"]
    assert "pushState" not in data["events"]
    assert data["events"] == ["more", "hover", "plugins", "item"]


def test_inject_js_draft_bridge_ping_and_submit():
    harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(INJECT_JS))}, 'utf8');

function makeEl(tag) {{
  return {{
    tagName: tag.toUpperCase(),
    id: '',
    attrs: {{}},
    children: [],
    parentNode: null,
    parentElement: null,
    listeners: {{}},
    textContent: '',
    innerText: '',
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }},
    addEventListener(type, fn) {{ (this.listeners[type] ||= []).push(fn); }},
    dispatchEvent(ev) {{
      if (ev && ev.type === 'input') this.inputFired = true;
    }},
    focus() {{ this.focused = true; }},
    getBoundingClientRect() {{ return {{ width: 320, height: 48 }}; }},
    appendChild(child) {{ child.parentNode = this; child.parentElement = this; this.children.push(child); return child; }},
    removeChild(child) {{ this.children = this.children.filter(c => c !== child); }},
    querySelector(sel) {{
      if (sel === ':scope > div') return this.children.find(c => c.tagName === 'DIV') || null;
      return null;
    }},
    closest() {{ return footer; }},
  }};
}}

const footer = makeEl('div');
const leftGroup = makeEl('div');
footer.appendChild(leftGroup);

const ce = makeEl('div');
const submitted = [];
const box = {{
  submit() {{
    submitted.push(ce.textContent);
  }},
}};
ce.__reactFiber$test = {{
  tag: 10,
  memoizedProps: {{ value: {{ inputBoxRef: {{ current: box }} }} }},
  return: null,
}};

const doc = {{
  body: makeEl('body'),
  createElement: makeEl,
  getElementById(id) {{ return leftGroup.children.find(c => c.id === id) || null; }},
  querySelectorAll(sel) {{
    if (sel === '[data-agent-composer-root]') return [footer];
    if (sel.includes('Message input')) return [ce];
    return [];
  }},
  querySelector() {{ return null; }},
}};

const winListeners = {{}};
const win = {{
  location: {{ pathname: '/', search: '?project=p1', origin: 'https://127.0.0.1:62672' }},
  addEventListener(type, fn) {{ (winListeners[type] ||= []).push(fn); }},
  removeEventListener(type, fn) {{
    winListeners[type] = (winListeners[type] || []).filter(f => f !== fn);
  }},
}};

const ctx = vm.createContext({{
  window: win,
  document: doc,
  URLSearchParams,
  Event: function(type) {{ this.type = type; }},
  history: {{ pushState() {{}} }},
  PopStateEvent: function() {{}},
  setTimeout: (fn) => {{ fn(); return 0; }},
}});

vm.runInContext(src, ctx);
const handler = winListeners.message[0];
const replies = [];
const fakeSource = {{ postMessage(msg) {{ replies.push(msg); }} }};

// 1. Untrusted origin must be ignored
handler({{
  origin: 'https://evil.example',
  source: fakeSource,
  data: {{ type: 'ha-bugfix:draft-bridge-ping', requestId: 'p0' }},
}});

// 2. Trusted scf.usercontent.goog origin ping
handler({{
  origin: 'https://abc.scf.usercontent.goog',
  source: fakeSource,
  data: {{ type: 'ha-bugfix:draft-bridge-ping', requestId: 'p1' }},
}});

// 3. Sandboxed null origin submit
handler({{
  origin: 'null',
  source: fakeSource,
  data: {{ type: 'ha-bugfix:send-draft-message', requestId: 's1', text: '修复 HAFACTORY-219' }},
}});

console.log(JSON.stringify({{ replies, submitted, inputFired: Boolean(ce.inputFired), focused: Boolean(ce.focused) }}));
"""
    proc = _run_node(harness)
    data = json.loads(proc.stdout)
    assert data["submitted"] == ["修复 HAFACTORY-219"]
    assert data["inputFired"] is True
    assert data["focused"] is True
    assert data["replies"] == [
        {
            "type": "ha-bugfix:draft-bridge-pong",
            "requestId": "p1",
            "version": "9",
            "hasComposer": True,
        },
        {
            "type": "ha-bugfix:send-draft-result",
            "requestId": "s1",
            "ok": True,
            "error": "",
        },
    ]


def test_inject_js_draft_bridge_does_not_duplicate_when_paste_updates_async():
    harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(INJECT_JS))}, 'utf8');

function makeEl(tag) {{
  return {{
    tagName: tag.toUpperCase(),
    id: '',
    attrs: {{}},
    children: [],
    parentNode: null,
    parentElement: null,
    listeners: {{}},
    textContent: '',
    innerText: '',
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }},
    addEventListener(type, fn) {{ (this.listeners[type] ||= []).push(fn); }},
    dispatchEvent(ev) {{
      if (ev && ev.type === 'paste') {{
        ev.preventDefault();
        const pasted = ev.clipboardData.getData('text/plain');
        queueMicrotask(() => {{
          this.textContent += pasted;
        }});
        return false;
      }}
      if (ev && ev.type === 'input') this.inputFired = true;
      return true;
    }},
    focus() {{}},
    getBoundingClientRect() {{ return {{ width: 320, height: 48 }}; }},
    appendChild(child) {{ child.parentNode = this; child.parentElement = this; this.children.push(child); return child; }},
    removeChild(child) {{ this.children = this.children.filter(c => c !== child); }},
    querySelector(sel) {{
      if (sel === ':scope > div') return this.children.find(c => c.tagName === 'DIV') || null;
      return null;
    }},
    closest() {{ return footer; }},
  }};
}}

const footer = makeEl('div');
const leftGroup = makeEl('div');
footer.appendChild(leftGroup);

const ce = makeEl('div');
const submitted = [];
let execCommandCalls = 0;
const box = {{
  submit() {{
    submitted.push(ce.textContent);
  }},
}};
ce.__reactFiber$test = {{
  tag: 10,
  memoizedProps: {{ value: {{ inputBoxRef: {{ current: box }} }} }},
  return: null,
}};

const doc = {{
  body: makeEl('body'),
  createElement: makeEl,
  execCommand() {{
    execCommandCalls += 1;
    return true;
  }},
  getElementById(id) {{ return leftGroup.children.find(c => c.id === id) || null; }},
  querySelectorAll(sel) {{
    if (sel === '[data-agent-composer-root]') return [footer];
    if (sel.includes('Message input')) return [ce];
    return [];
  }},
  querySelector() {{ return null; }},
}};

const winListeners = {{}};
const win = {{
  location: {{ pathname: '/', search: '?project=p1', origin: 'https://127.0.0.1:62672' }},
  addEventListener(type, fn) {{ (winListeners[type] ||= []).push(fn); }},
  removeEventListener(type, fn) {{
    winListeners[type] = (winListeners[type] || []).filter(f => f !== fn);
  }},
}};

function FakeClipboardEvent(type, init) {{
  this.type = type;
  this.clipboardData = init && init.clipboardData;
  this.defaultPrevented = false;
  this.preventDefault = () => {{ this.defaultPrevented = true; }};
}}
function FakeDataTransfer() {{
  this._data = {{}};
  this.setData = (k, v) => {{ this._data[k] = v; }};
  this.getData = (k) => this._data[k] || '';
}}

const ctx = vm.createContext({{
  window: win,
  document: doc,
  URLSearchParams,
  ClipboardEvent: FakeClipboardEvent,
  DataTransfer: FakeDataTransfer,
  Event: function(type) {{ this.type = type; }},
  history: {{ pushState() {{}} }},
  PopStateEvent: function() {{}},
  setTimeout,
  clearTimeout,
  queueMicrotask,
}});

vm.runInContext(src, ctx);
const handler = winListeners.message[0];
const replies = [];
const fakeSource = {{ postMessage(msg) {{ replies.push(msg); }} }};

handler({{
  origin: 'null',
  source: fakeSource,
  data: {{ type: 'ha-bugfix:send-draft-message', requestId: 's_async', text: 'line1\\nline2' }},
}});

setTimeout(() => {{
  console.log(JSON.stringify({{ submitted, execCommandCalls, replies }}));
}}, 160);
"""
    proc = _run_node(harness)
    data = json.loads(proc.stdout)
    assert data["execCommandCalls"] == 0
    assert data["submitted"] == ["line1\nline2"]
    assert data["replies"] == [
        {
            "type": "ha-bugfix:send-draft-result",
            "requestId": "s_async",
            "ok": True,
            "error": "",
        }
    ]


def test_lightweight_bridge_size_and_jsonrpc_handshake():
    bridge_dist = Path.home() / ".gemini/config/plugins/ha-auto-bugfix/mcp-bridge/dist/bridge.iife.js"
    raw = bridge_dist.read_text(encoding="utf-8")
    assert len(raw.encode("utf-8")) < 20_000, f"bridge.iife.js unexpectedly large: {len(raw)} bytes"

    harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(bridge_dist))}, 'utf8');

const parentSent = [];
const listeners = {{}};
const attrs = {{}};
const styleProps = {{}};
const docEl = {{
  dataset: {{}},
  style: {{ colorScheme: '', setProperty(k, v) {{ styleProps[k] = v; }} }},
  setAttribute(k, v) {{ attrs[k] = v; }},
}};
const doc = {{
  documentElement: docEl,
  body: null,
  addEventListener() {{}},
  querySelectorAll() {{ return []; }},
  createElement() {{ return {{ style: {{}} }}; }},
}};
const parentWin = {{
  postMessage(msg) {{
    parentSent.push(msg);
    if (msg.method === 'ui/initialize') {{
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{
              jsonrpc: '2.0',
              id: msg.id,
              result: {{
                protocolVersion: '2026-01-26',
                hostInfo: {{ name: 'Antigravity', version: '1.0' }},
                hostCapabilities: {{ serverTools: {{}}, message: {{ text: {{}} }}, updateModelContext: {{ text: {{}} }} }},
                hostContext: {{ theme: 'dark', styles: {{ variables: {{ '--color-background-primary': '#0d1117' }} }} }},
              }},
            }},
          }});
        }}
      }});
    }} else if (msg.method === 'tools/call') {{
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{
              jsonrpc: '2.0',
              id: msg.id,
              result: {{
                structuredContent: {{
                  status: 200,
                  content_type: 'application/json',
                  body_text: JSON.stringify({{ ok: true, path: msg.params.arguments.path }}),
                }},
              }},
            }},
          }});
        }}
      }});
    }} else if (msg.method === 'ui/message') {{
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{ source: parentWin, data: {{ jsonrpc: '2.0', id: msg.id, result: {{}} }} }});
        }}
      }});
    }}
  }},
}};
const win = {{
  parent: parentWin,
  top: parentWin,
  fetch: () => Promise.reject(new Error('orig fetch should not be called for /api/')),
  addEventListener(type, fn) {{ (listeners[type] ||= []).push(fn); }},
  removeEventListener(type, fn) {{ listeners[type] = (listeners[type] || []).filter(f => f !== fn); }},
  dispatchEvent() {{}},
  alert() {{}},
}};

const ctx = vm.createContext({{
  window: win,
  document: doc,
  Headers,
  Response,
  CustomEvent: function(name, opts) {{ this.type = name; this.detail = opts && opts.detail; }},
  MutationObserver: function() {{ return {{ observe() {{}} }}; }},
  setTimeout,
  clearTimeout,
  queueMicrotask,
}});

vm.runInContext(src, ctx);

(async () => {{
  await win.__AGY_MCP_APP__.ready;
  const resp = await win.fetch('/api/runs?summary=1');
  const json = await resp.json();
  await win.__AGY_MCP_APP__.sendMessage('hello');
  console.log(JSON.stringify({{
    canMsg: win.__AGY_MCP_APP__.canMessage(),
    theme: docEl.dataset.agyTheme,
    styleProps,
    json,
    methods: parentSent.filter(m => m.method).map(m => m.method),
    pingTypes: parentSent.filter(m => m.type).map(m => m.type),
  }}));
}})();
"""
    proc = _run_node(harness)
    data = json.loads(proc.stdout)
    assert data["canMsg"] is True
    assert data["theme"] == "dark"
    assert data["styleProps"] == {"--color-background-primary": "#0d1117"}
    assert data["json"] == {"ok": True, "path": "/api/runs?summary=1"}
    assert data["methods"] == ["ui/initialize", "ui/notifications/initialized", "tools/call", "ui/message"]
    assert "ha-bugfix:context-ping" in data["pingTypes"]


def test_api_runs_summary_mode(tmp_path):
    from fastapi.testclient import TestClient
    from bugfix_workflow.config import Settings
    from bugfix_workflow.web.app import create_app

    repo = tmp_path / "repo"
    repo.mkdir()
    settings = Settings(target_repo_path=repo, runs_dir=tmp_path / "runs")
    app = create_app(settings=settings, env_path=tmp_path / ".env")
    client = TestClient(app)

    created = client.post("/api/runs/manual", data={"title": "摘要模式测试", "description": "详细报错描述"}).json()
    run_id = created["run_id"]

    full_list = client.get("/api/runs").json()["runs"]
    assert len(full_list) == 1
    assert "events" in full_list[0]
    assert "antigravity_prompt" in full_list[0]

    summary_list = client.get("/api/runs?summary=1").json()["runs"]
    assert len(summary_list) == 1
    item = summary_list[0]
    assert item["run_id"] == run_id
    assert item["bug"]["title"] == "摘要模式测试"
    assert "events" not in item
    assert "antigravity_prompt" not in item


def test_inject_js_iframe_loading_overlay_and_ready_dismissal():
    harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(INJECT_JS))}, 'utf8');

function makeEl(tag) {{
  const el = {{
    tagName: tag.toUpperCase(),
    id: '',
    className: '',
    innerHTML: '',
    textContent: '',
    style: {{}},
    attrs: {{}},
    children: [],
    parentNode: null,
    parentElement: null,
    listeners: {{}},
    classList: {{
      _items: new Set(),
      add(c) {{ this._items.add(c); }},
      contains(c) {{ return this._items.has(c); }},
    }},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }},
    addEventListener(type, fn) {{ (this.listeners[type] ||= []).push(fn); }},
    appendChild(child) {{
      child.parentNode = this;
      child.parentElement = this;
      this.children.push(child);
      return child;
    }},
    removeChild(child) {{
      this.children = this.children.filter(c => c !== child);
      child.parentNode = null;
      child.parentElement = null;
    }},
    querySelector() {{ return null; }},
    closest() {{ return null; }},
  }};
  return el;
}}

const head = makeEl('head');
const body = makeEl('body');
body.contains = (node) => {{
  const scan = (el) => {{
    if (el === node) return true;
    return (el.children || []).some(scan);
  }};
  return scan(body);
}};

const paneWrap = makeEl('div');
const iframe = makeEl('iframe');
iframe.setAttribute('title', 'AutoFlow');
const pingSent = [];
iframe.contentWindow = {{
  postMessage(msg) {{ pingSent.push(msg); }},
}};
paneWrap.appendChild(iframe);
body.appendChild(paneWrap);

const winListeners = {{}};
const scheduled = [];
const win = {{
  location: {{ pathname: '/c/conv-1', search: '', href: 'https://127.0.0.1:62672/c/conv-1', origin: 'https://127.0.0.1:62672' }},
  getComputedStyle(el) {{
    return el === paneWrap ? {{ position: 'static', display: 'block' }} : {{ display: 'block' }};
  }},
  addEventListener(type, fn) {{ (winListeners[type] ||= []).push(fn); }},
  removeEventListener(type, fn) {{
    winListeners[type] = (winListeners[type] || []).filter(f => f !== fn);
  }},
}};

const doc = {{
  head,
  body,
  documentElement: makeEl('html'),
  createElement: makeEl,
  getElementById(id) {{
    const scan = (el) => {{
      if (el.id === id) return el;
      for (const c of el.children || []) {{
        const hit = scan(c);
        if (hit) return hit;
      }}
      return null;
    }};
    return scan(head) || scan(body);
  }},
  querySelectorAll(sel) {{
    if (sel === 'iframe') return [iframe];
    return [];
  }},
  querySelector() {{ return null; }},
}};

const ctx = vm.createContext({{
  window: win,
  document: doc,
  URLSearchParams,
  history: {{ pushState() {{}} }},
  PopStateEvent: function() {{}},
  setTimeout(fn, ms) {{
    const id = scheduled.length + 1;
    scheduled.push({{ id, fn, ms, cleared: false }});
    return id;
  }},
  clearTimeout(id) {{
    const item = scheduled.find(s => s.id === id);
    if (item) item.cleared = true;
  }},
}});

vm.runInContext(src, ctx);

const overlay = paneWrap.children.find(c => c.className === 'ha-bugfix-loading-overlay');
const mountedBeforeReady = Boolean(overlay);
const parentPosSet = paneWrap.style.position;
const styleNode = doc.getElementById('ha-bugfix-frame-bg');
const hasLoaderCss = Boolean(styleNode && styleNode.textContent.includes('ha-bugfix-loading-overlay'));

const handler = winListeners.message[0];
// Untrusted origin must not dismiss the overlay
handler({{
  origin: 'https://evil.example',
  source: iframe.contentWindow,
  data: {{ type: 'ha-bugfix:app-ready' }},
}});
const hiddenAfterEvil = overlay.classList.contains('is-hidden');

// Trusted origin dismisses the overlay and removes it on transition completion
handler({{
  origin: 'https://abc.scf.usercontent.goog',
  source: iframe.contentWindow,
  data: {{ type: 'ha-bugfix:app-ready' }},
}});
const hiddenAfterReady = overlay.classList.contains('is-hidden');
const removeTimer = scheduled.find(s => !s.cleared && s.ms === 280);
if (removeTimer) removeTimer.fn();
const overlayRemoved = !paneWrap.children.includes(overlay);

console.log(JSON.stringify({{
  mountedBeforeReady,
  parentPosSet,
  hasLoaderCss,
  pingSent,
  hiddenAfterEvil,
  hiddenAfterReady,
  overlayRemoved,
  iframeReadyAttr: iframe.getAttribute('data-ha-bugfix-ready'),
}}));
"""
    proc = _run_node(harness)
    data = json.loads(proc.stdout)
    assert data["mountedBeforeReady"] is True
    assert data["parentPosSet"] == "relative"
    assert data["hasLoaderCss"] is True
    assert data["pingSent"] == [{"type": "ha-bugfix:ping-ready"}]
    assert data["hiddenAfterEvil"] is False
    assert data["hiddenAfterReady"] is True
    assert data["overlayRemoved"] is True
    assert data["iframeReadyAttr"] == "1"


def test_index_html_has_boot_splash_and_ready_signal():
    from bugfix_workflow.mcp_server import bugfix_app_html

    html = bugfix_app_html()
    assert 'id="appBootSplash"' in html
    assert 'id="bootSplashStatus"' in html
    assert "dismissBootSplash" in html
    assert "ha-bugfix:app-ready" in html
    assert "ha-bugfix:ping-ready" in html


def test_inject_js_pending_run_handoff_across_iframe_remount():
    harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(INJECT_JS))}, 'utf8');

function makeEl(tag) {{
  return {{
    tagName: tag.toUpperCase(),
    id: '',
    attrs: {{}},
    children: [],
    parentNode: null,
    parentElement: null,
    listeners: {{}},
    textContent: '',
    innerText: '',
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }},
    addEventListener(type, fn) {{ (this.listeners[type] ||= []).push(fn); }},
    dispatchEvent() {{}},
    focus() {{}},
    getBoundingClientRect() {{ return {{ width: 320, height: 48 }}; }},
    appendChild(child) {{ child.parentNode = this; child.parentElement = this; this.children.push(child); return child; }},
    removeChild(child) {{ this.children = this.children.filter(c => c !== child); }},
    querySelector(sel) {{
      if (sel === ':scope > div') return this.children.find(c => c.tagName === 'DIV') || null;
      return null;
    }},
    closest() {{ return footer; }},
  }};
}}

const footer = makeEl('div');
const leftGroup = makeEl('div');
footer.appendChild(leftGroup);

const ce = makeEl('div');
let shouldFailSubmit = false;
const box = {{
  submit() {{
    if (shouldFailSubmit) throw new Error('submit failed');
  }},
}};
ce.__reactFiber$test = {{
  tag: 10,
  memoizedProps: {{ value: {{ inputBoxRef: {{ current: box }} }} }},
  return: null,
}};

const doc = {{
  body: makeEl('body'),
  createElement: makeEl,
  getElementById(id) {{ return leftGroup.children.find(c => c.id === id) || null; }},
  querySelectorAll(sel) {{
    if (sel === '[data-agent-composer-root]') return [footer];
    if (sel.includes('Message input')) return [ce];
    return [];
  }},
  querySelector() {{ return null; }},
}};

const winListeners = {{}};
const win = {{
  location: {{ pathname: '/', search: '?project=p1', origin: 'https://127.0.0.1:62672' }},
  addEventListener(type, fn) {{ (winListeners[type] ||= []).push(fn); }},
  removeEventListener(type, fn) {{
    winListeners[type] = (winListeners[type] || []).filter(f => f !== fn);
  }},
}};

const ctx = vm.createContext({{
  window: win,
  document: doc,
  URLSearchParams,
  Event: function(type) {{ this.type = type; }},
  history: {{ pushState() {{}} }},
  PopStateEvent: function() {{}},
  setTimeout: (fn) => {{ fn(); return 0; }},
}});

vm.runInContext(src, ctx);
const handler = winListeners.message[0];
const oldReplies = [];
const newReplies = [];
const otherProjReplies = [];
const oldIframeWin = {{ postMessage(msg) {{ oldReplies.push(msg); }} }};
const newIframeWin = {{ postMessage(msg) {{ newReplies.push(msg); }} }};
const otherIframeWin = {{ postMessage(msg) {{ otherProjReplies.push(msg); }} }};

// 1. Draft iframe submits with runId -> old iframe context-ping must NOT consume its own handoff
handler({{
  origin: 'null',
  source: oldIframeWin,
  data: {{
    type: 'ha-bugfix:send-draft-message',
    requestId: 's1',
    text: 'run task',
    runId: 'run_123',
    projectId: 'p1',
    repoPath: '/repo/p1',
  }},
}});
handler({{
  origin: 'https://abc.scf.usercontent.goog',
  source: oldIframeWin,
  data: {{ type: 'ha-bugfix:context-ping', requestId: 'c_old' }},
}});

// 2. Remounted iframe in same project gets pendingRunId='run_123'
handler({{
  origin: 'https://abc.scf.usercontent.goog',
  source: newIframeWin,
  data: {{ type: 'ha-bugfix:context-ping', requestId: 'c_new_1' }},
}});

// 3. Mismatched project context must NOT receive pendingRunId
win.location.search = '?project=p2';
handler({{
  origin: 'https://abc.scf.usercontent.goog',
  source: otherIframeWin,
  data: {{ type: 'ha-bugfix:context-ping', requestId: 'c_other' }},
}});
win.location.search = '?project=p1';

// 4. Ack clears pendingRunId
handler({{
  origin: 'https://abc.scf.usercontent.goog',
  source: newIframeWin,
  data: {{ type: 'ha-bugfix:ack-pending-run', runId: 'run_123' }},
}});
handler({{
  origin: 'https://abc.scf.usercontent.goog',
  source: newIframeWin,
  data: {{ type: 'ha-bugfix:context-ping', requestId: 'c_new_2' }},
}});

// 5. Failed draft submit clears pendingRunId
shouldFailSubmit = true;
handler({{
  origin: 'null',
  source: oldIframeWin,
  data: {{
    type: 'ha-bugfix:send-draft-message',
    requestId: 's2',
    text: 'run task fail',
    runId: 'run_fail',
    projectId: 'p1',
  }},
}});
handler({{
  origin: 'https://abc.scf.usercontent.goog',
  source: newIframeWin,
  data: {{ type: 'ha-bugfix:context-ping', requestId: 'c_after_fail' }},
}});

console.log(JSON.stringify({{
  oldPong: oldReplies.find(m => m.requestId === 'c_old'),
  newPong1: newReplies.find(m => m.requestId === 'c_new_1'),
  otherPong: otherProjReplies.find(m => m.requestId === 'c_other'),
  newPong2: newReplies.find(m => m.requestId === 'c_new_2'),
  failResult: oldReplies.find(m => m.requestId === 's2'),
  afterFailPong: newReplies.find(m => m.requestId === 'c_after_fail'),
}}));
"""
    proc = _run_node(harness)
    data = json.loads(proc.stdout)
    assert data["oldPong"]["pendingRunId"] == ""
    assert data["newPong1"]["pendingRunId"] == "run_123"
    assert data["otherPong"]["pendingRunId"] == ""
    assert data["newPong2"]["pendingRunId"] == ""
    assert data["failResult"]["ok"] is False
    assert data["afterFailPong"]["pendingRunId"] == ""


def test_bridge_recovers_pending_run_from_context_pong_and_forwards_run_id():
    bridge_dist = Path.home() / ".gemini/config/plugins/ha-auto-bugfix/mcp-bridge/dist/bridge.iife.js"
    harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(bridge_dist))}, 'utf8');

const parentSent = [];
const selectedRuns = [];
const readyEvents = [];
const listeners = {{}};
const docEl = {{ dataset: {{}}, style: {{ colorScheme: '', setProperty() {{}} }}, setAttribute() {{}} }};
const doc = {{ documentElement: docEl, body: null, addEventListener() {{}}, querySelectorAll() {{ return []; }}, createElement() {{ return {{ style: {{}} }}; }} }};
const parentWin = {{
  postMessage(msg) {{
    parentSent.push(msg);
    if (msg.method === 'ui/initialize') {{
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{
              jsonrpc: '2.0',
              id: msg.id,
              result: {{
                protocolVersion: '2026-01-26',
                hostCapabilities: {{ serverTools: {{}}, updateModelContext: {{ text: {{}} }} }},
                hostContext: {{ theme: 'dark' }},
              }},
            }},
          }});
        }}
      }});
    }} else if (msg.type === 'ha-bugfix:context-ping') {{
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{
              type: 'ha-bugfix:context-pong',
              requestId: msg.requestId,
              context: {{ projectId: 'p1', projectName: 'proj-1', repoPath: '/repo/p1', viewMode: 'conversation' }},
              pendingRunId: 'run_recovered_1',
            }},
          }});
        }}
      }});
    }} else if (msg.type === 'ha-bugfix:draft-bridge-ping') {{
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{ type: 'ha-bugfix:draft-bridge-pong', requestId: msg.requestId, hasComposer: true }},
          }});
        }}
      }});
    }} else if (msg.type === 'ha-bugfix:send-draft-message') {{
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{ type: 'ha-bugfix:send-draft-result', requestId: msg.requestId, ok: true }},
          }});
        }}
      }});
    }}
  }},
}};
const win = {{
  parent: parentWin,
  top: parentWin,
  fetch: () => Promise.reject(new Error('orig fetch unused')),
  selectRun(rid) {{ selectedRuns.push(rid); }},
  addEventListener(type, fn) {{ (listeners[type] ||= []).push(fn); }},
  removeEventListener(type, fn) {{ listeners[type] = (listeners[type] || []).filter(f => f !== fn); }},
  dispatchEvent(ev) {{ if (ev && ev.type === 'agy-mcp-ready') readyEvents.push(ev.detail); }},
  alert() {{}},
}};

const ctx = vm.createContext({{
  window: win,
  document: doc,
  Headers,
  Response,
  CustomEvent: function(name, opts) {{ this.type = name; this.detail = opts && opts.detail; }},
  MutationObserver: function() {{ return {{ observe() {{}} }}; }},
  setTimeout,
  clearTimeout,
  queueMicrotask,
}});

vm.runInContext(src, ctx);

(async () => {{
  await win.__AGY_MCP_APP__.ready;
  const recovered = win.__AGY_MCP_APP__.getPendingRunId();
  win.__AGY_MCP_APP__.ackPendingRun(recovered);
  const afterAck = win.__AGY_MCP_APP__.getPendingRunId();
  await win.__AGY_MCP_APP__.sendMessage('hello draft', {{ runId: 'run_draft_2' }});
  console.log(JSON.stringify({{
    recovered,
    afterAck,
    selectedRuns,
    readyEvents,
    rememberMsg: parentSent.find(m => m.type === 'ha-bugfix:remember-pending-run'),
    ackMsg: parentSent.find(m => m.type === 'ha-bugfix:ack-pending-run'),
    draftSendMsg: parentSent.find(m => m.type === 'ha-bugfix:send-draft-message'),
  }}));
}})();
"""
    proc = _run_node(harness)
    data = json.loads(proc.stdout)
    assert data["recovered"] == "run_recovered_1"
    assert data["afterAck"] == ""
    assert data["selectedRuns"] == ["run_recovered_1"]
    assert data["readyEvents"][0]["pendingRunId"] == "run_recovered_1"
    assert data["ackMsg"] == {"type": "ha-bugfix:ack-pending-run", "runId": "run_recovered_1"}
    assert data["rememberMsg"] == {
        "type": "ha-bugfix:remember-pending-run",
        "runId": "run_draft_2",
        "projectId": "p1",
        "repoPath": "/repo/p1",
    }
    assert data["draftSendMsg"]["runId"] == "run_draft_2"
    assert data["draftSendMsg"]["projectId"] == "p1"
    assert data["draftSendMsg"]["repoPath"] == "/repo/p1"


def test_bridge_hydrates_existing_img_src_mutations_and_reopens():
    bridge_dist = Path.home() / ".gemini/config/plugins/ha-auto-bugfix/mcp-bridge/dist/bridge.iife.js"
    harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(bridge_dist))}, 'utf8');

const listeners = {{}};
const apiFetchCalls = [];
let observerCallback = null;
let observedArgs = null;
let blobSeq = 0;

function makeImg(initialSrc = '') {{
  let _src = initialSrc;
  return {{
    nodeType: 1,
    tagName: 'IMG',
    dataset: {{}},
    get src() {{ return _src; }},
    set src(val) {{
      _src = String(val ?? '');
      if (observerCallback) {{
        observerCallback([{{ type: 'attributes', target: this, attributeName: 'src' }}]);
      }}
    }},
    getAttribute(name) {{ return name === 'src' ? _src : null; }},
    removeAttribute(name) {{
      if (name === 'src') {{
        _src = '';
        if (observerCallback) {{
          observerCallback([{{ type: 'attributes', target: this, attributeName: 'src' }}]);
        }}
      }}
    }},
  }};
}}

const lightboxImg = makeImg('');
const docEl = {{ dataset: {{}}, style: {{ colorScheme: '', setProperty() {{}} }}, setAttribute() {{}} }};
const bodyEl = {{
  nodeType: 1,
  querySelectorAll() {{ return []; }},
}};
const doc = {{
  documentElement: docEl,
  body: bodyEl,
  addEventListener() {{}},
  querySelectorAll() {{ return []; }},
  createElement() {{ return {{ style: {{}} }}; }},
}};

const parentWin = {{
  postMessage(msg) {{
    if (msg.method === 'ui/initialize') {{
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{
              jsonrpc: '2.0',
              id: msg.id,
              result: {{
                protocolVersion: '2026-01-26',
                hostCapabilities: {{ serverTools: {{}}, message: {{ text: {{}} }} }},
                hostContext: {{ theme: 'dark' }},
              }},
            }},
          }});
        }}
      }});
      return;
    }}
    if (msg.method === 'tools/call' && msg.params && msg.params.name === 'bugfix_api') {{
      apiFetchCalls.push(msg.params.arguments.path);
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{
              jsonrpc: '2.0',
              id: msg.id,
              result: {{
                structuredContent: {{
                  status: 200,
                  content_type: 'image/png',
                  body_base64: Buffer.from('PNGDATA').toString('base64'),
                }},
              }},
            }},
          }});
        }}
      }});
    }}
  }},
}};

const win = {{
  parent: parentWin,
  top: parentWin,
  fetch: () => Promise.reject(new Error('orig fetch unused')),
  addEventListener(type, fn) {{ (listeners[type] ||= []).push(fn); }},
  removeEventListener(type, fn) {{ listeners[type] = (listeners[type] || []).filter(f => f !== fn); }},
  dispatchEvent() {{}},
  alert() {{}},
}};

const ctx = vm.createContext({{
  window: win,
  document: doc,
  Headers,
  Response,
  Blob,
  URL: {{
    createObjectURL() {{ return `blob:mock/${{++blobSeq}}`; }},
  }},
  atob: (s) => Buffer.from(s, 'base64').toString('binary'),
  btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
  CustomEvent: function(name, opts) {{ this.type = name; this.detail = opts && opts.detail; }},
  MutationObserver: function(cb) {{
    observerCallback = cb;
    return {{
      observe(target, opts) {{ observedArgs = {{ hasTarget: target === bodyEl, opts }}; }},
    }};
  }},
  setTimeout,
  clearTimeout,
  queueMicrotask,
}});

vm.runInContext(src, ctx);

(async () => {{
  await win.__AGY_MCP_APP__.ready;
  lightboxImg.src = '/api/runs/r1/attachments/a.png';
  await new Promise(r => setTimeout(r, 20));
  const firstSrc = lightboxImg.src;

  lightboxImg.removeAttribute('src');
  lightboxImg.src = '/api/runs/r1/attachments/a.png';
  const reopenSrcSync = lightboxImg.src;
  const resolved = await win.__AGY_MCP_APP__.resolveImageUrl('/api/runs/r1/attachments/a.png');

  console.log(JSON.stringify({{
    observedArgs,
    apiFetchCalls,
    firstSrc,
    reopenSrcSync,
    resolved,
  }}));
}})();
"""
    proc = _run_node(harness)
    data = json.loads(proc.stdout)
    assert data["observedArgs"]["hasTarget"] is True
    assert data["observedArgs"]["opts"]["attributes"] is True
    assert "src" in data["observedArgs"]["opts"]["attributeFilter"]
    assert data["apiFetchCalls"] == ["/api/runs/r1/attachments/a.png"]
    assert data["firstSrc"] == "blob:mock/1"
    assert data["reopenSrcSync"] == "blob:mock/1"
    assert data["resolved"] == "blob:mock/1"
