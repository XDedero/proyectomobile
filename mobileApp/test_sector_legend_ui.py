"""Verify PWA sector legend collapse/expand, label suppression, zoom framing, and outside click deselection."""
from pathlib import Path
import shutil
import subprocess
import unittest


class SectorLegendUiTests(unittest.TestCase):
    def test_plan_sectors_legend_collapse_focus_labels_and_cache(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js no disponible para ejecutar la prueba JS de plan-sectors.')
        root = Path(__file__).resolve().parent
        viewer_path = (root / 'static/mobileApp/pdf-viewer.js').as_posix()
        geometry_path = (root / 'static/mobileApp/sector-geometry.js').as_posix()
        sectors_path = (root / 'static/mobileApp/plan-sectors.js').as_posix()

        check_syntax = subprocess.run(
            [node, '--check', str(root / 'static/mobileApp/plan-sectors.js')],
            capture_output=True, text=True,
        )
        self.assertEqual(check_syntax.returncode, 0, check_syntax.stderr)
        check_viewer = subprocess.run(
            [node, '--check', str(root / 'static/mobileApp/pdf-viewer.js')],
            capture_output=True, text=True,
        )
        self.assertEqual(check_viewer.returncode, 0, check_viewer.stderr)

        script = f"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const byIdMap = new Map();
const docListeners = new Map();
let hitTarget = null;

function createEl(tag, ns = '') {{
  const attrs = new Map();
  const classes = new Set();
  const listeners = new Map();
  const dataset = {{}};
  const style = {{}};
  const el = {{
    tagName: String(tag).toUpperCase(),
    namespaceURI: ns,
    id: '',
    hidden: false,
    disabled: false,
    checked: false,
    value: '',
    textContent: '',
    title: '',
    className: '',
    style,
    dataset,
    children: [],
    parentNode: null,
    clientWidth: 800,
    clientHeight: 600,
    replaceCalls: 0,
    set innerHTML(v) {{ this._html = v; }},
    get innerHTML() {{ return this._html || ''; }},
    set className(val) {{
      classes.clear();
      for (const token of String(val || '').split(/\\s+/).filter(Boolean)) classes.add(token);
      el._className = [...classes].join(' ');
    }},
    get className() {{ return [...classes].join(' '); }},
    classList: {{
      add(...cs) {{ cs.forEach(c => classes.add(c)); }},
      remove(...cs) {{ cs.forEach(c => classes.delete(c)); }},
      toggle(c, force) {{
        const on = force === undefined ? !classes.has(c) : Boolean(force);
        if (on) classes.add(c); else classes.delete(c);
        return on;
      }},
      contains(c) {{ return classes.has(c); }},
    }},
    setAttribute(k, v) {{
      attrs.set(k, String(v));
      if (k === 'class') el.className = v;
      if (k.startsWith('data-')) {{
        const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        dataset[camel] = String(v);
      }}
    }},
    getAttribute(k) {{ return k === 'class' ? el.className : (attrs.get(k) ?? null); }},
    append(...nodes) {{
      for (const n of nodes) {{
        if (!n) continue;
        if (n.tagName === 'FRAG') {{
          el.append(...n.children);
          continue;
        }}
        n.parentNode = el;
        el.children.push(n);
      }}
    }},
    insertBefore(node, ref) {{
      node.parentNode = el;
      const idx = el.children.indexOf(ref);
      if (idx >= 0) el.children.splice(idx, 0, node);
      else el.children.push(node);
    }},
    replaceChildren(...nodes) {{
      el.replaceCalls += 1;
      for (const child of el.children) child.parentNode = null;
      el.children = [];
      el.append(...nodes);
    }},
    remove() {{
      const idx = el.parentNode?.children.indexOf(el) ?? -1;
      if (idx >= 0) el.parentNode.children.splice(idx, 1);
      el.parentNode = null;
    }},
    contains(other) {{
      let cur = other;
      while (cur) {{
        if (cur === el) return true;
        cur = cur.parentNode;
      }}
      return false;
    }},
    closest(selector) {{
      const parts = selector.split(',').map(s => s.trim()).filter(Boolean);
      let cur = el;
      while (cur) {{
        for (const sel of parts) {{
          if (sel.startsWith('.') && cur.classList?.contains(sel.slice(1))) return cur;
          if (sel.startsWith('#') && cur.id === sel.slice(1)) return cur;
        }}
        cur = cur.parentNode;
      }}
      return null;
    }},
    querySelectorAll(selector) {{
      const parts = selector.split(',').map(s => s.trim()).filter(Boolean);
      const out = [];
      const walk = (node) => {{
        for (const child of node.children || []) {{
          for (const sel of parts) {{
            if (sel.startsWith('.') && child.classList?.contains(sel.slice(1))) {{ out.push(child); break; }}
            if (sel.startsWith('#') && child.id === sel.slice(1)) {{ out.push(child); break; }}
            if (sel === 'li' && child.tagName === 'LI') {{ out.push(child); break; }}
          }}
          walk(child);
        }}
      }};
      walk(el);
      return out;
    }},
    querySelector(selector) {{ return el.querySelectorAll(selector)[0] || (selector === '.sector-editor-dock-header' ? ensureById('sectorEditorDockHeader') : null); }},
    addEventListener(type, fn) {{
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    }},
    removeEventListener() {{}},
    dispatchEvent(evt) {{
      evt.target ??= el;
      evt.currentTarget = el;
      evt.preventDefault ??= () => {{}};
      evt.stopImmediatePropagation ??= () => {{}};
      let cur = evt.target;
      const chain = [];
      while (cur) {{ chain.push(cur); cur = cur.parentNode; }}
      for (const node of chain) {{
        for (const fn of (node === el ? listeners.get(evt.type) : node._listeners?.get(evt.type)) || []) {{
          fn(evt);
        }}
      }}
      return true;
    }},
    click() {{
      el.dispatchEvent({{ type: 'click', target: el, preventDefault() {{}} }});
    }},
    focus() {{}},
    hasPointerCapture() {{ return false; }},
    releasePointerCapture() {{}},
    setPointerCapture() {{}},
    getBoundingClientRect() {{ return {{ left: 0, top: 0, width: 800, height: 600 }}; }},
    _listeners: listeners,
  }};
  return el;
}}

function ensureById(id, tag = 'div') {{
  if (!byIdMap.has(id)) {{
    const el = createEl(tag);
    el.id = id;
    byIdMap.set(id, el);
  }}
  return byIdMap.get(id);
}}

for (const id of [
  'pdfSectorActions', 'fullscreenPlanMenu', 'fullscreenEditSectors',
  'btnPdfCreateSector', 'fullscreenCreateSector', 'btnPdfSectors', 'fullscreenSectors',
  'btnPdfEditSectors', 'btnSectorSave', 'btnSectorCancel', 'btnSectorUndoPoint',
  'btnSectorPaint', 'btnSectorTransform', 'btnSectorUndo', 'sectorBrushWidth',
  'sectorEditShape', 'sectorEditColor', 'sectorKeepRatio', 'sectorEditingName',
  'sectorBrushTools', 'sectorFigureTools', 'sectorEditShapeField', 'sectorDrawingHint',
  'btnPlanFullscreenMenu', 'btnStartSectorDrawing', 'btnCreatePlanSector', 'btnSectorBack',
  'planSectorRows', 'planSectorMembers', 'sectorName', 'sectorShape', 'sectorColor',
  'sectorPalette', 'planSectorsModalTitle', 'planSectorSettingsTitle',
  'sectorEditorDockBody', 'btnSectorDockToggle'
]) {{
  ensureById(id);
}}

const frame = createEl('div');
frame.className = 'plan-view-frame';
const viewport = createEl('div');
viewport.className = 'pdf-plan-viewport';
frame.append(viewport);

class ElementStub {{}}
const sandbox = {{
  console, Math, Map, Set, JSON, Date, Number, String, Boolean, Array, Object,
  DOMPoint: class {{ constructor(x, y) {{ this.x = x; this.y = y; }} matrixTransform() {{ return this; }} }},
  Element: Object,
  Event: function (t) {{ return {{ type: t }}; }},
  AbortController: class {{ constructor() {{ this.signal = {{}}; }} abort() {{}} }},
  ResizeObserver: class {{ observe() {{}} disconnect() {{}} }},
  defaultPlanButtonColor: '#2563eb',
  appState: {{ user: {{ id: 1, username: 'tester' }} }},
  bootstrap: {{ Modal: class {{ show() {{}} hide() {{}} }} }},
  csrfToken: () => 'tok',
  innerWidth: 1280,
  innerHeight: 900,
  addEventListener() {{}},
  requestAnimationFrame: () => 0,
  cancelAnimationFrame: () => {{}},
  setTimeout, clearTimeout,
  document: {{
    body: createEl('body'),
    getElementById: (id) => ensureById(id),
    createElement: (tag) => createEl(tag),
    createElementNS: (ns, tag) => createEl(tag, ns),
    createDocumentFragment: () => createEl('frag'),
    elementFromPoint: () => hitTarget,
    addEventListener(type, fn) {{
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    }},
  }},
}};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

vm.runInContext(fs.readFileSync({viewer_path!r}, 'utf8'), sandbox);
vm.runInContext(fs.readFileSync({geometry_path!r}, 'utf8'), sandbox);

const viewer = new sandbox.window.PdfPlanViewer(viewport);
viewer.page = {{}};
viewer.pageNumber = 1;
viewer.baseViewport = {{ width: 1000, height: 500 }};
viewer.scale = viewer.fitScale();
let stageChanges = 0;
let renderSchedules = 0;
viewer.scheduleRender = () => {{ renderSchedules += 1; }};
viewport.addEventListener('plan-view-changed', () => {{ stageChanges += 1; }});

const plan = {{
  id: 55,
  pages: [{{ width: 1000, height: 500 }}],
  markers: [],
  permissions: {{ can_edit_sectors: false, can_create_sectors: false }},
  sectors: [
    {{ id: 's1', page: 1, name: 'Sala Calderas', color: '#22c55e', shape: 'rectangle', x: 250, y: 150, width: 120, height: 80, rotation: 0 }},
    {{ id: 's2', page: 1, name: 'Tablero Norte', color: '#3b82f6', shape: 'circle', x: 750, y: 360, width: 80, height: 80, rotation: 25 }},
  ],
}};
const context = {{
  plan,
  viewport,
  viewer,
  setMode: async () => {{}},
  isBusy: () => false,
}};
sandbox.window.projectWorkspace = {{ active: context, update() {{}}, dirty() {{}} }};

vm.runInContext(fs.readFileSync({sectors_path!r}, 'utf8'), sandbox);

const layer = viewport.querySelector('.plan-sectors-layer');
const legend = frame.querySelector('.plan-sector-legend');
const toggle = legend.querySelector('.plan-sector-legend-toggle');
const title = legend.querySelector('.plan-sector-legend-title');
const legendList = legend.querySelector('.plan-sector-legend-list');
const items = legend.querySelectorAll('.sector-legend-item');

assert.ok(layer, 'SVG layer should mount');
assert.ok(legend && !legend.hidden, 'Legend should be visible');
assert.equal(title.textContent, 'Sectores');
assert.equal(title.hidden, false);
assert.equal(legend.querySelectorAll('li').length, 2, 'Preserve li rows for legend compatibility');
assert.equal(layer.querySelectorAll('.sector-label').length, 0, 'Sector labels must be hidden by default');
assert.equal(toggle.getAttribute('aria-expanded'), 'true');
assert.equal(toggle.textContent, '−');
assert.equal(legendList.hidden, false);

// Repeated render and pure zoom event must not rebuild SVG or legend DOM
const svgCallsBefore = layer.replaceCalls;
const legendCallsBefore = legendList.replaceCalls;
sandbox.window.planSectors.render(context);
viewport.dispatchEvent({{ type: 'plan-view-changed' }});
assert.equal(layer.replaceCalls, svgCallsBefore, 'Unchanged re-render/zoom must not rebuild SVG layer');
assert.equal(legendList.replaceCalls, legendCallsBefore, 'Unchanged re-render/zoom must not rebuild legend list');

// Minimize / maximize legend without rebuilding DOM
toggle.click();
assert.equal(legend.classList.contains('is-collapsed'), true);
assert.equal(legendList.hidden, true);
assert.equal(title.hidden, false);
assert.equal(title.textContent, 'Sectores');
assert.equal(toggle.getAttribute('aria-expanded'), 'false');
assert.equal(toggle.textContent, '+');
assert.equal(layer.replaceCalls, svgCallsBefore);
toggle.click();
assert.equal(title.hidden, false);
assert.equal(title.textContent, 'Sectores');
assert.equal(toggle.textContent, '−');
assert.equal(legend.classList.contains('is-collapsed'), false);
assert.equal(legendList.hidden, false);
assert.equal(toggle.getAttribute('aria-expanded'), 'true');

// Selecting first label frames sector, zooms in gently, and displays ONLY its label
const fitScale = viewer.fitScale();
stageChanges = 0;
renderSchedules = 0;
const svgBeforeSelect = layer.replaceCalls;
const gBefore1 = layer.querySelectorAll('.plan-sector')[0];
items[0].click();
assert.equal(layer.replaceCalls, svgBeforeSelect, 'Selecting legend label must patch group in O(1), never redraw whole layer');
assert.equal(items[0].classList.contains('is-selected'), true);
assert.equal(items[0].getAttribute('aria-selected'), 'true');
assert.equal(gBefore1.classList.contains('is-legend-selected'), true);
assert.equal(layer.querySelectorAll('.sector-legend-frame').length, 1);
assert.equal(layer.querySelectorAll('.sector-label').length, 1);
assert.equal(layer.querySelector('.sector-label').textContent, 'Sala Calderas');
assert.ok(viewer.scale >= fitScale * 1.34 && viewer.scale <= fitScale * 2.51, 'Zoom must stay within bounded gentle range');
assert.equal(stageChanges, 1, 'Focus zoom emits at most 1 layout change');
assert.equal(renderSchedules, 1, 'Focus zoom schedules 1 PDF render');

// Switching to second label unframes first and shows second label
items[1].click();
assert.equal(items[0].classList.contains('is-selected'), false);
assert.equal(items[1].classList.contains('is-selected'), true);
assert.equal(layer.querySelectorAll('.sector-label').length, 1);
assert.equal(layer.querySelector('.sector-label').textContent, 'Tablero Norte');

// Dragging on the plan (pan) must NOT deselect the sector
const fireDoc = (type, evt) => {{ for (const fn of docListeners.get(type) || []) fn(evt); }};
hitTarget = viewport;
fireDoc('pointerdown', {{ button: 0, isPrimary: true, pointerId: 1, clientX: 200, clientY: 200, pointerType: 'mouse', target: viewport }});
fireDoc('pointermove', {{ pointerId: 1, clientX: 240, clientY: 230 }});
fireDoc('pointerup', {{ pointerId: 1, clientX: 240, clientY: 230, target: viewport }});
assert.equal(layer.querySelectorAll('.sector-label').length, 1, 'Pan drag must keep legend selection');

// Clean click outside legend deselects sector and hides frame + label
fireDoc('pointerdown', {{ button: 0, isPrimary: true, pointerId: 2, clientX: 300, clientY: 300, pointerType: 'mouse', target: viewport }});
fireDoc('pointerup', {{ pointerId: 2, clientX: 301, clientY: 301, target: viewport }});
assert.equal(items[1].classList.contains('is-selected'), false);
assert.equal(items[1].getAttribute('aria-selected'), 'false');
assert.equal(layer.querySelectorAll('.sector-legend-frame').length, 0);
assert.equal(layer.querySelectorAll('.sector-label').length, 0);
console.log('ALL SECTOR LEGEND UI CHECKS PASSED');
"""
        done = subprocess.run([node, '-e', script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, f'STDOUT:\n{done.stdout}\nSTDERR:\n{done.stderr}')
