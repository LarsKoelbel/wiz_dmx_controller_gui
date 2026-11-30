'use strict';

// ================================================================== helpers
const $ = (s) => document.querySelector(s);
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
};
const CELL = 120;          // grid cell size in world pixels
const INSET = 9;           // gap between tile and cell border (room for group frames)
const UNI = 512;

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  };
  const r = await fetch('/api/' + path, opts);
  let j = {};
  try { j = await r.json(); } catch (_) { /* ignore */ }
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
// run an API call, report errors as pop-up, refresh state afterwards
const run = (p, okMsg) => p.then((r) => { if (okMsg) toast(okMsg, 'ok'); refresh(); return r; })
  .catch((e) => { toast(e.message, 'error'); refresh(); });

// ---------------------------------------------------------------- toasts
function toast(msg, level = 'info') {
  const box = $('#toasts');
  const t = el('div', 'toast ' + level, msg);
  const close = () => { t.classList.add('out'); setTimeout(() => t.remove(), 250); };
  t.addEventListener('click', close);
  box.append(t);
  while (box.children.length > 6) box.firstChild.remove();
  setTimeout(close, level === 'error' ? 9000 : level === 'warning' ? 7000 : 4000);
}

// ---------------------------------------------------------------- addresses
const toAbs = (u, a) => u * UNI + (a - 1);
const fromAbs = (n) => ({ universe: Math.floor(n / UNI), address: (n % UNI) + 1 });
function fmtAddr(u, a) {
  return a == null || u == null ? '' : `${u}.${String(a).padStart(3, '0')}`;
}
const fmtAbs = (n) => { const p = fromAbs(n); return fmtAddr(p.universe, p.address); };
function parseAddr(s) {
  s = s.trim();
  if (!s) return { universe: null, address: null };
  let m = s.match(/^(\d+)\s*[.:/]\s*(\d+)$/);
  if (m) return { universe: +m[1], address: +m[2] };
  m = s.match(/^\d+$/);
  if (m) { // absolute address: 1029 -> 2.005
    const n = +s;
    if (n < 1) return null;
    return fromAbs(n - 1);
  }
  return null;
}
const displayName = (l) => l.name || ((l.kind === 'socket' ? 'Socket ' : 'WiZ ') + l.mac.slice(-6));
const kindOf = (l) => (l && l.kind) || 'bulb';
const fpOf = (l) => S.kinds[kindOf(l)].footprint;
const ICONS = {
  bulb: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-3.6 10.8c.7.6 1.1 1.4 1.1 2.2h5c0-.8.4-1.6 1.1-2.2A6 6 0 0 0 12 3z"/></svg>',
  socket: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3.5" y="3.5" width="17" height="17" rx="5"/><circle cx="9" cy="12" r="1.4" fill="currentColor"/><circle cx="15" cy="12" r="1.4" fill="currentColor"/></svg>',
};
function icon(kind) {
  const s = el('span', 'kicon ' + kind);
  s.innerHTML = ICONS[kind] || ICONS.bulb;     // static markup, no user data
  s.title = kind === 'socket' ? 'Socket (1 channel)' : 'Bulb (6 channels)';
  return s;
}

// ---------------------------------------------------------------- colors
function kelvinRGB(k) {
  const t = k / 100;
  let r, g, b;
  if (t <= 66) {
    r = 255; g = 99.47 * Math.log(t) - 161.12;
    b = t <= 19 ? 0 : 138.52 * Math.log(t - 10) - 305.04;
  } else {
    r = 329.7 * Math.pow(t - 60, -0.1332); g = 288.12 * Math.pow(t - 60, -0.0755); b = 255;
  }
  return [r, g, b].map((v) => Math.max(0, Math.min(255, v)));
}
function pilotColor(p) {
  if (!p || !p.state) return null;
  if (p.temp == null && p.r == null) return '#f5b942';      // socket on
  const rgb = p.temp ? kelvinRGB(p.temp) : [p.r || 0, p.g || 0, p.b || 0];
  const f = 0.25 + 0.75 * ((p.dimming ?? 100) / 100);
  return `rgb(${rgb.map((v) => Math.round(v * f)).join(',')})`;
}
const hex2 = (v) => v.toString(16).padStart(2, '0');

function throttle(fn, ms) {
  let last = 0; let timer = null;
  return () => {
    const now = Date.now();
    if (now - last >= ms) { last = now; fn(); } else if (!timer) {
      timer = setTimeout(() => { timer = null; last = Date.now(); fn(); }, ms - (now - last));
    }
  };
}

// ================================================================== state
let S = null;
let selected = [];      // macs; last one is the primary (inspector)
const sigs = {};
let polling = null;
let connected = true;
let dragging = null;    // {mac, kind} during HTML5 drag
let lastMsgId = 0;
let blind = localStorage.getItem('wizdmx.blind') === '1';

const showLight = (mac) => S && S.lights.find((l) => l.mac === mac);
const newLight = (mac) => S && S.discovered.find((d) => d.mac === mac);
const primary = () => selected[selected.length - 1] || null;
const selectedShowLights = () => selected.map(showLight).filter(Boolean);
const groupOf = (mac) => S && S.groups.find((g) => g.members.includes(mac));
// the group whose members are exactly the current selection (if any)
const selectedGroup = () => S && S.groups.find((g) => g.members.length === selected.length &&
  g.members.every((m) => selected.includes(m)));

async function refresh() {
  try {
    const st = await api('state?since=' + lastMsgId + (blind ? '&output=0' : ''));
    S = st;
    if (!connected) { connected = true; toast('Connection to server restored', 'ok'); }
    ingestMessages(st.messages);
    render();
  } catch (e) {
    if (connected) {
      connected = false;
      toast('Server unreachable - is app.py running?', 'error');
      localMessage('error', 'Server unreachable: ' + e.message);
    }
    $('#artnetStatus').textContent = 'Server unreachable';
    $('#artnetStatus').className = 'pill error';
  }
}
function poll() {
  clearTimeout(polling);
  refresh().finally(() => { polling = setTimeout(poll, 250); });
}

function setSelection(list) {
  selected = [...new Set(list)];
  applySelectionClasses();
  api('arrange', { selected }).catch(() => {});
  if (S) render();
}
function clickSelect(mac, e) {
  if (e.ctrlKey || e.metaKey || e.shiftKey || multiMode) {
    const i = selected.indexOf(mac);
    setSelection(i >= 0 ? selected.filter((m) => m !== mac) : [...selected, mac]);
  } else {
    setSelection([mac]);
  }
}
// Shift+click on a tile: select every placed light in the rectangle spanned by the
// first selected light (the anchor) and the clicked light.
function rangeSelect(mac) {
  const first = showLight(selected[0]);
  const anchor = first && first.pos ? first : selected.map(showLight).find((l) => l && l.pos);
  const target = showLight(mac);
  if (!anchor || !target || !target.pos) { clickSelect(mac, { ctrlKey: true }); return; }
  const [x0, x1] = [anchor.pos[0], target.pos[0]].sort((a, b) => a - b);
  const [y0, y1] = [anchor.pos[1], target.pos[1]].sort((a, b) => a - b);
  const inRect = S.lights.filter((l) => l.pos && l.pos[0] >= x0 && l.pos[0] <= x1 &&
    l.pos[1] >= y0 && l.pos[1] <= y1).map((l) => l.mac);
  setSelection([anchor.mac, ...inRect.filter((m) => m !== anchor.mac && m !== mac), mac]);
}
let hoverMac = null;
function setHover(mac) {
  if (mac === hoverMac) return;
  hoverMac = mac;
  if (S && S.arrange.enabled) api('arrange', { hover: mac }).catch(() => {});
}

// ================================================================== render
function render() {
  if (!S) return;
  document.body.classList.toggle('arrange', S.arrange.enabled);
  $('#btnArrange').classList.toggle('on', S.arrange.enabled);
  $('#tabArrange').classList.toggle('on', S.arrange.enabled);
  $('#btnTest').classList.toggle('test-on', S.test.enabled);
  renderTest();
  $('#btnBlackout').classList.toggle('blackout-on', S.blackout);
  $('#blackoutBanner').hidden = !S.blackout;
  $('#btnTurnOff').disabled = !selectedShowLights().some((l) => l.ip);
  $('#btnCheck2').disabled = selectedShowLights().length === 0;
  $('#tabNew').textContent = S.discovered.length || '';
  $('#tabSel').textContent = selected.length || '';
  $('#menuBadge').textContent = $('#conBadge').textContent;
  $('#fileName').textContent = S.file.name || 'Untitled';
  $('#fileName').title = S.file.path || 'Not saved yet';
  $('#dirty').classList.toggle('on', S.file.dirty);
  const known = new Set([...S.lights.map((l) => l.mac), ...S.discovered.map((d) => d.mac)]);
  if (selected.some((m) => !known.has(m))) selected = selected.filter((m) => known.has(m));
  $('#btnPatch').disabled = selectedShowLights().length === 0;
  $('#btnUnpatch').disabled = !selectedShowLights().some((l) => l.address != null);
  $('#btnFlipX').disabled = !flipPlan('x').length;
  $('#btnFlipY').disabled = !flipPlan('y').length;

  renderArtnet();
  renderNetwork();
  renderDiscovery();
  renderLists();
  renderGroupList();
  renderWorld();
  if (needFit) { needFit = false; fitView(); }
  if (openPatchOnStart) { openPatchOnStart = false; setTimeout(openPatch, 0); }
  applySelectionClasses();
  updateLive();
  renderInspector();
}

function renderArtnet() {
  const a = S.artnet; const p = $('#artnetStatus');
  if (!S.settings.artnet.enabled) { p.textContent = 'Art-Net off'; p.className = 'pill'; p.title = ''; return; }
  if (a.error) { p.textContent = 'Art-Net error'; p.className = 'pill error'; p.title = a.error; return; }
  const unis = Object.entries(a.universes).filter(([, age]) => age < 2).map(([u]) => u);
  if (a.active) {
    p.textContent = `Art-Net ● ${a.rate}/s · U ${unis.join(', ')}`;
    p.className = 'pill active';
  } else {
    p.textContent = 'Art-Net: no data';
    p.className = 'pill';
  }
  p.title = `Listening on ${S.settings.artnet.bind_ip}:${S.settings.artnet.port}\n` +
    `Packets: ${a.packets}\nSources: ${a.sources.join(', ') || '-'}`;
}

// persistent warning while the network is under high load (or a scan waits because of it)
function renderNetwork() {
  const n = S.network; const b = $('#netBanner');
  const show = n && (n.stressed || n.scan_paused_s > 0);
  b.hidden = !show;
  if (!show) return;
  let txt = `⚠ High network load: lights answer in ${n.rtt_ms ?? '?'} ms (normal ${n.baseline_ms ?? '?'} ms).`;
  if (n.scan_paused_s > 0) txt += ` Range scan paused, it tries again in ${n.scan_paused_s} s.`;
  else txt += ' Avoid range scans until it is back to normal.';
  b.textContent = txt;
}

function renderDiscovery() {
  const d = S.discovery; const st = $('#discoveryStatus');
  $('#btnDiscover').disabled = d.running;
  $('#btnScan').disabled = d.running;
  if (d.running) {
    st.textContent = {
      scan: `Scanning range… ${Math.round(d.progress * 100)} % (${d.found} found)`,
      update: `Update IP: searching by MAC… ${d.found} found`,
      'update-scan': `Update IP: scanning range… ${Math.round(d.progress * 100)} % (${d.found} found)`,
    }[d.mode] || `Searching… ${d.found} found`;
    if (d.paused) st.textContent += ' · paused: high network load';
  } else if (d.error) {
    st.textContent = 'Error: ' + d.error;
  } else if (d.finished) {
    st.textContent = `Last search: ${d.found} light(s) answered at ` +
      new Date(d.finished * 1000).toLocaleTimeString();
  } else {
    st.textContent = `Range ${S.settings.discovery.range_start} – ${S.settings.discovery.range_end}`;
  }
}

// ---------------------------------------------------------------- side lists
function makeDraggable(node, mac, kind) {
  node.draggable = true;
  node.addEventListener('dragstart', (e) => {
    dragging = { mac, kind };
    e.dataTransfer.setData('text/plain', JSON.stringify(dragging));
    e.dataTransfer.effectAllowed = 'move';
    // dragging an unselected item drags only that item
    if (!selected.includes(mac)) setSelection([mac]);
  });
  node.addEventListener('dragend', () => { dragging = null; clearGhosts(); });
}
function makeDropTarget(node, onDrop) {
  node.addEventListener('dragover', (e) => { e.preventDefault(); node.classList.add('dragover'); });
  node.addEventListener('dragleave', () => node.classList.remove('dragover'));
  node.addEventListener('drop', (e) => {
    e.preventDefault();
    node.classList.remove('dragover');
    if (dragging) onDrop(dragging);
  });
}

function listItem(mac, title, sub, kind, devKind) {
  const it = el('div', 'item');
  it.dataset.mac = mac;
  const lab = el('div', 'label');
  lab.append(el('div', '', title), el('div', 'sub', sub));
  it.append(el('span', 'dot'), icon(devKind), lab);
  makeDraggable(it, mac, kind);
  it.addEventListener('click', (e) => { clickSelect(mac, e); if (isMobile() && !multiMode) setTab('edit'); });
  it.addEventListener('mouseenter', () => setHover(mac));
  it.addEventListener('mouseleave', () => setHover(null));
  return it;
}

function renderLists() {
  const sig = JSON.stringify([S.discovered.map((d) => [d.mac, d.ip, d.kind]),
    S.lights.filter((l) => !l.pos).map((l) => [l.mac, l.ip, l.name, l.universe, l.address, l.kind])]);
  if (sig === sigs.lists) return;
  sigs.lists = sig;

  const nl = $('#newList'); nl.replaceChildren();
  S.discovered.forEach((d) => nl.append(
    listItem(d.mac, d.ip, d.mac + (d.module ? ' · ' + d.module : ''), 'new', d.kind)));
  if (!S.discovered.length) nl.append(el('div', 'empty', 'No new lights. Click "Find lights".'));
  $('#newCount').textContent = S.discovered.length || '';

  const ul = $('#unplacedList'); ul.replaceChildren();
  const unplaced = S.lights.filter((l) => !l.pos);
  unplaced.forEach((l) => ul.append(listItem(l.mac, displayName(l),
    `${l.ip}${l.address ? ' · ' + fmtAddr(l.universe, l.address) : ''}`, 'show', kindOf(l))));
  if (!unplaced.length) ul.append(el('div', 'empty', 'All lights in the show are on the grid.'));
  $('#unplacedCount').textContent = unplaced.length || '';
}

function conflicts() {
  const used = {}; const bad = new Set();
  S.lights.forEach((l) => {
    if (l.address == null) return;
    for (let i = 0; i < fpOf(l); i++) {
      const k = toAbs(l.universe, l.address) + i;
      if (used[k] && used[k] !== l.mac) { bad.add(l.mac); bad.add(used[k]); }
      used[k] = l.mac;
    }
  });
  return bad;
}

// ================================================================== canvas
const vp = $('#viewport');
const world = $('#world');
let view = { x: 40, y: 40, z: 1 };
let needFit = !localStorage.getItem('wizdmx.view');      // first visit: fit to the lights
try { Object.assign(view, JSON.parse(localStorage.getItem('wizdmx.view') || '{}')); } catch (_) { /* */ }

function applyView() {
  world.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.z})`;
  vp.style.backgroundSize = `${CELL * view.z}px ${CELL * view.z}px`;
  vp.style.backgroundPosition = `${view.x}px ${view.y}px`;
  $('#zoomLbl').textContent = Math.round(view.z * 100) + ' %';
  localStorage.setItem('wizdmx.view', JSON.stringify(view));
}
function zoomAt(cx, cy, factor) {
  const z = Math.min(3, Math.max(0.15, view.z * factor));
  const wx = (cx - view.x) / view.z; const wy = (cy - view.y) / view.z;
  view = { x: cx - wx * z, y: cy - wy * z, z };
  applyView();
}
function vpPoint(e) {
  const r = vp.getBoundingClientRect();
  return [e.clientX - r.left, e.clientY - r.top];
}
function cellAt(e) {
  const [cx, cy] = vpPoint(e);
  return [Math.floor((cx - view.x) / view.z / CELL), Math.floor((cy - view.y) / view.z / CELL)];
}
function fitView() {
  const placed = S ? S.lights.filter((l) => l.pos) : [];
  const r = vp.getBoundingClientRect();
  if (!placed.length) { view = { x: 40, y: 40, z: 1 }; applyView(); return; }
  const xs = placed.map((l) => l.pos[0]); const ys = placed.map((l) => l.pos[1]);
  const x0 = Math.min(...xs); const y0 = Math.min(...ys);
  const w = (Math.max(...xs) - x0 + 1) * CELL; const h = (Math.max(...ys) - y0 + 1) * CELL;
  const z = Math.min(1.5, Math.max(0.15, Math.min((r.width - 80) / w, (r.height - 80) / h)));
  view = { z, x: (r.width - w * z) / 2 - x0 * CELL * z, y: (r.height - h * z) / 2 - y0 * CELL * z };
  applyView();
}

vp.addEventListener('wheel', (e) => {
  e.preventDefault();
  const [cx, cy] = vpPoint(e);
  zoomAt(cx, cy, Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0015)));
}, { passive: false });
$('#zoomIn').addEventListener('click', () => { const r = vp.getBoundingClientRect(); zoomAt(r.width / 2, r.height / 2, 1.25); });
$('#zoomOut').addEventListener('click', () => { const r = vp.getBoundingClientRect(); zoomAt(r.width / 2, r.height / 2, 0.8); });
$('#zoomFit').addEventListener('click', fitView);

// pan / box select / pinch with pointer events
const pointers = new Map();
let gesture = null;
vp.addEventListener('pointerdown', (e) => {
  // tiles use HTML5 drag; only a right-button rectangle select may start on a tile
  if (e.target.closest('.tile') && e.pointerType === 'mouse' && e.button !== 2) return;
  pointers.set(e.pointerId, vpPoint(e));
  vp.setPointerCapture(e.pointerId);
  if (pointers.size === 2) {
    if (gesture) clearTimeout(gesture.timer);
    clearGhosts();
    const [a, b] = [...pointers.values()];
    gesture = { type: 'pinch', d: Math.hypot(a[0] - b[0], a[1] - b[1]), mid: [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2] };
    return;
  }
  const [cx, cy] = vpPoint(e);
  const box = e.button === 2 || (e.button === 0 && (e.shiftKey || e.ctrlKey || e.metaKey));
  gesture = { type: box ? 'box' : 'pan', sx: cx, sy: cy, view: { ...view }, moved: false, add: e.ctrlKey || e.metaKey };
  if (!box) vp.classList.add('panning');
  // touch: a long press on a light starts moving it, a quick drag pans
  const t = e.target.closest('.tile');
  gesture.onTile = !!t;
  if (t && e.pointerType !== 'mouse') {
    const g = gesture;
    g.tileMac = t.dataset.mac;
    g.timer = setTimeout(() => { if (gesture === g && !g.moved) startTouchDrag(g, t); }, 420);
  }
});
function startTouchDrag(g, tileEl) {
  g.type = 'tiledrag';
  vp.classList.remove('panning');
  if (!selected.includes(g.tileMac)) setSelection([g.tileMac]);
  if (navigator.vibrate) navigator.vibrate(25);
  const c = showLight(g.tileMac);
  g.cell = c && c.pos ? c.pos : null;
  world.querySelectorAll('.tile').forEach((n) => n.classList.toggle('dragging', selected.includes(n.dataset.mac)));
  if (g.cell) showGhosts(g.tileMac, g.cell);
  void tileEl;
}
vp.addEventListener('pointermove', (e) => {
  if (!pointers.has(e.pointerId) || !gesture) return;
  pointers.set(e.pointerId, vpPoint(e));
  if (gesture.type === 'pinch' && pointers.size === 2) {
    const [a, b] = [...pointers.values()];
    const d = Math.hypot(a[0] - b[0], a[1] - b[1]);
    const mid = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
    view.x += mid[0] - gesture.mid[0]; view.y += mid[1] - gesture.mid[1];
    zoomAt(mid[0], mid[1], d / gesture.d);
    gesture.d = d; gesture.mid = mid;
    return;
  }
  if (gesture.type === 'tiledrag') {
    gesture.cell = cellAt(e);
    showGhosts(gesture.tileMac, gesture.cell);
    return;
  }
  const [cx, cy] = vpPoint(e);
  const dx = cx - gesture.sx; const dy = cy - gesture.sy;
  if (Math.abs(dx) + Math.abs(dy) > (gesture.tileMac ? 8 : 4)) { gesture.moved = true; clearTimeout(gesture.timer); }
  if (gesture.type === 'pan') {
    view.x = gesture.view.x + dx; view.y = gesture.view.y + dy;
    applyView();
  } else if (gesture.type === 'box') {
    const b = $('#boxSel');
    Object.assign(b.style, {
      display: 'block', left: Math.min(cx, gesture.sx) + 'px', top: Math.min(cy, gesture.sy) + 'px',
      width: Math.abs(dx) + 'px', height: Math.abs(dy) + 'px',
    });
    gesture.ex = cx; gesture.ey = cy;
  }
});
function endPointer(e) {
  if (!pointers.has(e.pointerId)) return;
  pointers.delete(e.pointerId);
  vp.classList.remove('panning');
  const g = gesture;
  if (pointers.size > 0) return;
  gesture = null;
  if (!g) return;
  clearTimeout(g.timer);
  if (g.type === 'tiledrag') {
    clearGhosts();
    world.querySelectorAll('.tile.dragging').forEach((n) => n.classList.remove('dragging'));
    suppressClickUntil = Date.now() + 500;
    if (e.type === 'pointerup' && g.cell) run(api('light/place', { moves: planMoves(g.tileMac, g.cell) }));
    return;
  }
  if (g.type === 'pan' && !g.moved && e.type === 'pointerup') {
    if (!g.onTile && !multiMode) setSelection([]);   // tap on empty background
  } else if (g.type === 'box') {
    $('#boxSel').style.display = 'none';
    if (!g.moved) return;
    const toW = (x, y) => [(x - view.x) / view.z, (y - view.y) / view.z];
    const [x0, y0] = toW(Math.min(g.sx, g.ex), Math.min(g.sy, g.ey));
    const [x1, y1] = toW(Math.max(g.sx, g.ex), Math.max(g.sy, g.ey));
    const hit = S.lights.filter((l) => l.pos && l.pos[0] * CELL + CELL - INSET > x0 && l.pos[0] * CELL + INSET < x1 &&
      l.pos[1] * CELL + CELL - INSET > y0 && l.pos[1] * CELL + INSET < y1).map((l) => l.mac);
    setSelection(g.add ? [...selected, ...hit] : hit);
  }
}
vp.addEventListener('contextmenu', (e) => e.preventDefault());
vp.addEventListener('pointerup', endPointer);
vp.addEventListener('pointercancel', endPointer);
vp.addEventListener('mouseleave', () => setHover(null));

// ---------------------------------------------------------------- drop on canvas
// Which cells would the dragged light(s) end up in?
function planMoves(anchorMac, cell) {
  const group = (selected.includes(anchorMac) && selected.length > 1 ? selected : [anchorMac])
    .filter((m) => showLight(m) || newLight(m));
  if (group.length <= 1) return [{ mac: anchorMac, pos: cell }];
  const inGroup = new Set(group);
  const occupied = new Set(S.lights.filter((l) => l.pos && !inGroup.has(l.mac)).map((l) => l.pos.join(',')));
  const anchor = showLight(anchorMac);
  const keepLayout = anchor && anchor.pos;
  const moves = []; const used = new Set();
  if (keepLayout) {                 // placed lights keep their relative layout
    const dx = cell[0] - anchor.pos[0]; const dy = cell[1] - anchor.pos[1];
    group.forEach((m) => {
      const l = showLight(m);
      if (l && l.pos) {
        const p = [l.pos[0] + dx, l.pos[1] + dy];
        moves.push({ mac: m, pos: p }); used.add(p.join(','));
      }
    });
  }
  let x = cell[0];
  group.forEach((m) => {            // everything else: next free cells to the right
    const l = showLight(m);
    if (keepLayout && l && l.pos) return;
    while (occupied.has(`${x},${cell[1]}`) || used.has(`${x},${cell[1]}`)) x++;
    const p = [x, cell[1]];
    moves.push({ mac: m, pos: p }); used.add(p.join(','));
  });
  return moves;
}
function clearGhosts() { world.querySelectorAll('.ghost').forEach((g) => g.remove()); lastGhostKey = ''; }
let lastGhostKey = '';
vp.addEventListener('dragover', (e) => {
  if (!dragging) return;
  e.preventDefault();
  showGhosts(dragging.mac, cellAt(e));
});
function showGhosts(mac, cell) {
  const key = cell.join(',');
  if (key === lastGhostKey) return;
  clearGhosts();
  lastGhostKey = key;
  const moves = planMoves(mac, cell);
  const moving = new Set(moves.map((m) => m.mac));
  const blocked = new Set(S.lights.filter((l) => l.pos && !moving.has(l.mac)).map((l) => l.pos.join(',')));
  moves.forEach((m) => {
    const g = el('div', 'ghost' + (moves.length > 1 && blocked.has(m.pos.join(',')) ? ' bad' : ''));
    Object.assign(g.style, {
      left: m.pos[0] * CELL + INSET + 'px', top: m.pos[1] * CELL + INSET + 'px',
      width: CELL - 2 * INSET + 'px', height: CELL - 2 * INSET + 'px',
    });
    world.append(g);
  });
}
vp.addEventListener('dragleave', (e) => { if (!vp.contains(e.relatedTarget)) clearGhosts(); });
vp.addEventListener('drop', (e) => {
  e.preventDefault();
  clearGhosts();
  if (!dragging) return;
  run(api('light/place', { moves: planMoves(dragging.mac, cellAt(e)) }));
  dragging = null;
});

// ---------------------------------------------------------------- tiles
function renderWorld() {
  const bad = conflicts();
  const sig = JSON.stringify([[...bad], S.groups, S.lights.filter((l) => l.pos)
    .map((l) => [l.mac, l.pos, l.name, l.universe, l.address, l.ip, l.manual.enabled, l.kind, l.trigger])]);
  if (sig === sigs.world) return;
  sigs.world = sig;
  world.querySelectorAll('.tile, .gframe').forEach((t) => t.remove());
  if (!world.querySelector('.origin')) world.append(el('div', 'origin'));
  frameRects = []; labelRects = [];
  S.groups.forEach((g) => { const f = groupFrame(g); if (f) world.append(f); });
  S.lights.forEach((l) => { if (l.pos) world.append(tile(l, bad.has(l.mac))); });
}

// group frames: one rectangle around all members. Frames that overlap an earlier
// frame are inset a little, and name tabs that would collide are moved right.
let frameRects = [];
let labelRects = [];
function groupFrame(g) {
  const placed = g.members.map(showLight).filter((l) => l && l.pos);
  if (!placed.length) return null;
  const xs = placed.map((l) => l.pos[0]); const ys = placed.map((l) => l.pos[1]);
  const x0 = Math.min(...xs); const y0 = Math.min(...ys);
  const x1 = Math.max(...xs) + 1; const y1 = Math.max(...ys) + 1;
  const nOverlap = frameRects.filter((r) => r.x0 < x1 && x0 < r.x1 && r.y0 < y1 && y0 < r.y1).length;
  frameRects.push({ x0, y0, x1, y1 });
  const ins = 1 + Math.min(nOverlap, 2) * 3;
  const f = el('div', 'gframe');
  f.dataset.gid = g.id;
  Object.assign(f.style, {
    left: x0 * CELL + ins + 'px', top: y0 * CELL + ins + 'px', borderColor: g.color, background: g.color + '12',
    width: (x1 - x0) * CELL - 2 * ins + 'px', height: (y1 - y0) * CELL - 2 * ins + 'px',
  });
  const text = `${g.name} (${g.members.length})`;
  const w = 16 + text.length * 7.5;
  let lx = 10;
  const ly = y0 * CELL + ins;
  while (labelRects.some((r) => Math.abs(r.y - ly) < 20 && r.x < x0 * CELL + lx + w && x0 * CELL + lx < r.x + r.w)) lx += 12;
  labelRects.push({ x: x0 * CELL + lx, y: ly, w });
  const lab = el('div', 'glabel', text);
  lab.style.background = g.color;
  lab.style.left = lx + 'px';
  lab.style.top = '-11px';
  lab.title = 'Click to select the group, drag to move it';
  groupHandle(lab, g);
  f.append(lab);
  return f;
}
// click selects all members, drag moves the whole group
function groupHandle(node, g) {
  node.draggable = true;
  node.addEventListener('click', (e) => {
    e.stopPropagation();
    setSelection(e.ctrlKey || e.metaKey || multiMode ? [...selected, ...g.members] : g.members);
    if (isMobile() && node.classList.contains('item')) setTab('edit');
  });
  node.addEventListener('pointerdown', (e) => e.stopPropagation());
  node.addEventListener('dragstart', (e) => {
    const anchor = g.members.map(showLight).find((l) => l && l.pos) || showLight(g.members[0]);
    if (!anchor) { e.preventDefault(); return; }
    setSelection(g.members);
    dragging = { mac: anchor.mac, kind: 'show' };
    e.dataTransfer.setData('text/plain', JSON.stringify(dragging));
    e.dataTransfer.effectAllowed = 'move';
  });
  node.addEventListener('dragend', () => { dragging = null; clearGhosts(); });
}

function renderGroupList() {
  const sig = JSON.stringify(S.groups);
  if (sig === sigs.groups) return;
  sigs.groups = sig;
  const box = $('#groupList'); box.replaceChildren();
  S.groups.forEach((g) => {
    const it = el('div', 'item gitem');
    it.dataset.gid = g.id;
    const sq = el('span', 'swatchsq'); sq.style.background = g.color;
    it.append(sq, el('div', 'label', g.name), el('span', 'n', g.members.length));
    groupHandle(it, g);
    box.append(it);
  });
  if (!S.groups.length) box.append(el('div', 'empty', 'No groups yet.'));
  $('#groupCount').textContent = S.groups.length || '';
}

function createGroup() {
  const lights = selectedShowLights();
  if (!lights.length) { toast('Select lights in the show first', 'warning'); return; }
  const moved = lights.filter((l) => groupOf(l.mac)).length;
  const name = prompt(`Name for the new group (${lights.length} lights)` +
    (moved ? `\n${moved} of them will leave their current group.` : ''), `Group ${S.groups.length + 1}`);
  if (name === null) return;
  run(api('group/create', { name, macs: lights.map((l) => l.mac) }), `Group "${name}" created`);
}

function tile(l, conflict) {
  const t = el('div', 'tile');
  t.dataset.mac = l.mac;
  Object.assign(t.style, {
    left: l.pos[0] * CELL + INSET + 'px', top: l.pos[1] * CELL + INSET + 'px',
    width: CELL - 2 * INSET + 'px', height: CELL - 2 * INSET + 'px',
  });
  const top = el('div', 'top');
  top.append(el('span', 'dot'), icon(kindOf(l)), el('span', 'name', displayName(l)));
  const addr = el('div', 'addr' + (l.address == null ? ' none' : '') + (conflict ? ' conflict' : ''),
    l.address == null ? 'no address' : fmtAddr(l.universe, l.address));
  if (conflict) addr.title = 'DMX address overlaps with another light';
  if (kindOf(l) === 'socket') {
    const tr = el('span', 'trig', `≥${l.trigger}`); tr.title = `On at DMX value ${l.trigger} or higher`;
    addr.append(tr);
  }
  const bottom = el('div', 'bottom');
  const mb = el('button', 'mbtn' + (l.manual.enabled ? ' on' : ''), 'MAN');
  mb.title = l.manual.enabled ? 'Manual override ON: click to return to DMX' : 'Click to override DMX with manual values';
  mb.addEventListener('click', (e) => {
    e.stopPropagation();
    run(api('light/update', { mac: l.mac, manual: { enabled: !l.manual.enabled } }));
  });
  bottom.append(el('span', 'src'), mb);
  t.append(el('div', 'glow'), el('div', 'swatch'), top, addr, el('div', 'ip', l.ip || 'no IP'), bottom);
  makeDraggable(t, l.mac, 'show');
  t.addEventListener('click', (e) => {
    if (Date.now() < suppressClickUntil) return;
    if (isMobile() && !multiMode && selected.length === 1 && selected[0] === l.mac) { setTab('edit'); return; }
    if (e.shiftKey && !e.ctrlKey && !e.metaKey && selected.length) rangeSelect(l.mac);
    else clickSelect(l.mac, e);
  });
  t.addEventListener('mouseenter', () => setHover(l.mac));
  t.addEventListener('mouseleave', () => setHover(null));
  return t;
}

function applySelectionClasses() {
  document.querySelectorAll('.tile[data-mac], .item[data-mac]').forEach((n) => {
    n.classList.toggle('selected', selected.includes(n.dataset.mac));
  });
  const sg = selectedGroup();
  document.querySelectorAll('[data-gid]').forEach((n) => {
    n.classList.toggle('selected', !!sg && sg.id === n.dataset.gid);
  });
}

const SRC_LABEL = { dmx: 'DMX', manual: 'manual', arrange: 'off', highlight: 'highlight', identify: 'identify', test: 'test', blackout: 'blackout' };

// test pattern banner + outline on the light that is on right now
const PHASE_TXT = { on: 'switching on…', hold: 'on', off: 'switching off…' };
function renderTest() {
  const t = S.test; const b = $('#testBanner');
  b.hidden = !t.enabled;
  document.querySelectorAll('.tile.testing').forEach((n) => { if (!t.enabled || n.dataset.mac !== t.current) n.classList.remove('testing'); });
  if (!t.enabled) return;
  const l = showLight(t.current);
  const col = t.color ? `rgb(${t.color.join(',')})` : '#22c55e';
  b.replaceChildren();
  const sw = el('span', 'tsw'); sw.style.background = col;
  b.append('TEST PATTERN', sw,
    l ? `${t.index}/${t.total} · ${displayName(l)}${l.address != null ? ' (' + fmtAddr(l.universe, l.address) + ')' : ''} · ${PHASE_TXT[t.phase] || ''}` : 'starting…');
  if (t.missed && t.missed.length) b.append(el('span', 'miss', ` · last round no reply: ${t.missed.join(', ')}`));
  const tileEl = document.querySelector(`.tile[data-mac="${t.current}"]`);
  if (tileEl) { tileEl.classList.add('testing'); tileEl.style.setProperty('--tcol', col); }
}

function updateLive() {
  const statusOf = {};
  S.lights.forEach((l) => { statusOf[l.mac] = l.status; });
  S.discovered.forEach((d) => { statusOf[d.mac] = d.status; });
  document.querySelectorAll('.tile[data-mac], .item[data-mac]').forEach((n) => {
    const mac = n.dataset.mac;
    const status = statusOf[mac] || 'unknown';
    n.classList.toggle('offline', status === 'offline');
    const dot = n.querySelector('.dot');
    if (dot) {
      dot.className = 'dot ' + status;
      dot.title = { online: 'Online', offline: 'Not reachable', unknown: 'Not checked yet' }[status];
    }
    if (n.classList.contains('tile')) {
      if (blind) { n.querySelector('.src').textContent = status === 'offline' ? 'offline' : ''; return; }
      const o = S.output[mac];
      const col = pilotColor(o && o.pilot);
      n.querySelector('.swatch').style.background = col || '#000';
      n.querySelector('.glow').style.background = col || 'transparent';
      n.querySelector('.src').textContent = status === 'offline' ? 'offline'
        : (o && o.source ? SRC_LABEL[o.source] || o.source : 'no DMX');
    }
  });
  const ch = $('#liveChans');
  if (ch && !blind) {
    const o = S.output[primary()];
    ch.querySelectorAll('div').forEach((d, i) => {
      d.lastChild.textContent = o && o.channels ? o.channels[i] : '–';
    });
    const src = $('#liveSrc');
    if (src) src.textContent = o && o.source ? SRC_LABEL[o.source] || o.source : 'no DMX';
  }
}

// ================================================================== inspector
function field(label, input) {
  const f = el('div', 'field');
  f.append(el('label', '', label), input);
  return f;
}
function textInput(value, onChange, placeholder = '') {
  const i = el('input');
  i.value = value ?? '';
  i.placeholder = placeholder;
  i.addEventListener('change', () => onChange(i.value, i));
  i.addEventListener('keydown', (e) => { if (e.key === 'Enter') i.blur(); });
  return i;
}
function button(text, cls, onClick) {
  const b = el('button', cls, text);
  b.addEventListener('click', onClick);
  return b;
}

function renderInspector() {
  const ins = $('#inspector');
  const mac = primary();
  const l = showLight(mac); const d = newLight(mac);
  const sig = JSON.stringify([selected, l && { ...l, status: l.status === 'offline' }, d && [d.ip, d.status],
    S.settings.output.ct_min, S.settings.output.ct_max, S.groups,
    selectedShowLights().map((x) => [x.manual.enabled, x.manual.on, x.status, !!x.pos, x.kind])]);
  if (sig === sigs.inspector) return;
  if (ins.contains(document.activeElement) && document.activeElement !== ins) return;
  sigs.inspector = sig;
  ins.replaceChildren();

  if (!mac || (!l && !d)) {
    ins.append(el('h2', '', 'Light'), el('div', 'muted',
      'Select a light to edit it. Find new lights on the left and drag them onto the grid.'));
    return;
  }
  if (selected.length > 1) { renderMulti(ins); return; }

  if (!l) {
    ins.append(el('h2', '', 'New light'), el('h3', '', d.ip));
    if (d.status === 'offline') ins.append(el('div', 'offline-note', '● Not reachable'));
    const kv = el('div', 'kv');
    kv.append(el('span', '', 'MAC'), el('span', 'mono', d.mac),
      el('span', '', 'Type'), el('span', '', d.kind === 'socket' ? 'Socket' : 'Bulb'),
      el('span', '', 'Model'), el('span', '', d.module || '-'),
      el('span', '', 'Firmware'), el('span', '', d.fw || '-'));
    ins.append(kv, button('Place on grid', 'primary', () => placeOnGrid([mac])),
      button('Add to show (unplaced)', '', () => run(api('light/add', { mac }))),
      el('div', 'hint', 'Or drag it straight onto the grid.'));
    return;
  }

  ins.append(el('h2', '', 'Light'));
  if (!l.ip) ins.append(el('div', 'offline-note', '● No IP: light not found. Check power, then use "Update IP" or enter the IP.'));
  else if (l.status === 'offline') ins.append(el('div', 'offline-note', '● Not reachable: check power and Wi-Fi'));
  ins.append(field('Name', textInput(l.name, (v) => run(api('light/update', { mac, name: v })),
    displayName(l))));
  const kv = el('div', 'kv');
  kv.append(el('span', '', 'MAC'), el('span', 'mono', l.mac),
    el('span', '', 'Model'), el('span', '', l.module || '-'),
    el('span', '', 'Grid'), el('span', '', l.pos ? `x ${l.pos[0]}, y ${l.pos[1]}` : 'unplaced'));
  ins.append(kv);
  const g = groupOf(mac);
  if (g) {
    const row = el('div', 'ingroup');
    const sq = el('span', 'swatchsq'); sq.style.background = g.color;
    row.append(sq, `Group: ${g.name}`,
      button('Remove from group', 'small', () => run(api('group/update', { id: g.id, remove: [mac] }))));
    ins.append(row);
  }
  ins.append(field('IP address', textInput(l.ip, (v) => run(api('light/update', { mac, ip: v })))));
  const ksel = el('select', 'full');
  ksel.append(new Option('Bulb (6 channels)', 'bulb'), new Option('Socket (1 channel, on/off)', 'socket'));
  ksel.value = kindOf(l);
  ksel.addEventListener('change', () => run(api('light/update', { mac, kind: ksel.value })));
  ins.append(field('Type', ksel));
  if (kindOf(l) === 'socket') {
    const ti = textInput(l.trigger, (v) => run(api('light/update', { mac, trigger: v })));
    ti.type = 'number'; ti.min = 1; ti.max = 255;
    ins.append(field('Trigger value (on at DMX ≥ this value)', ti));
  }

  const addrInput = textInput(fmtAddr(l.universe, l.address), (v, i) => {
    const p = parseAddr(v);
    if (!p) { toast('Address format: universe.address, e.g. 2.005', 'error'); i.value = fmtAddr(l.universe, l.address); return; }
    run(api('light/update', { mac, ...p }));
  }, 'e.g. 2.005');
  const af = field('DMX address (universe.address)', addrInput);
  if (conflicts().has(mac)) af.append(el('div', 'warn', 'Overlaps with another light.'));
  ins.append(af);

  const live = el('div', 'box');
  const lh = el('div', 'muted');
  const srcSpan = el('span'); srcSpan.id = 'liveSrc';
  lh.append('Current values (', srcSpan, ')');
  const chans = el('div', 'chans'); chans.id = 'liveChans';
  S.kinds[kindOf(l)].channels.forEach((n) => { const c = el('div'); c.append(el('b', '', n), document.createTextNode('–')); chans.append(c); });
  live.append(lh, chans);
  ins.append(live, kindOf(l) === 'socket' ? socketManualBox(l) : manualBox(l));

  const actions = el('div', 'actions');
  actions.append(button('Check connection', '', () => checkConnection([l])));
  actions.append(button('Send turn-off', '', () => turnOff([l])));
  actions.append(button('Update IP', '', () => updateIps([l])));
  if (l.pos) actions.append(button('Take off grid', '', () => run(api('light/update', { mac, pos: null }))));
  else actions.append(button('Place on grid', 'primary', () => placeOnGrid([mac])));
  actions.append(button('Remove from show', 'danger', () => {
    if (confirm(`Remove ${displayName(l)} from the show?`)) run(api('light/remove', { mac }));
  }));
  ins.append(actions);
  updateLive();
}

function renderMulti(ins) {
  const lights = selectedShowLights();
  const nNew = selected.length - lights.length;
  ins.append(el('h2', '', 'Selection'), el('h3', '', `${selected.length} lights selected`));
  if (nNew) ins.append(el('div', 'muted', `${nNew} of them are not in the show yet.`));
  const off = lights.filter((l) => l.status === 'offline').length;
  if (off) ins.append(el('div', 'offline-note', `● ${off} not reachable`));
  const sg = selectedGroup();
  if (sg) {
    ins.append(el('div', 'muted', 'Group name and color'));
    const row = el('div', 'grouprow');
    const ci = el('input'); ci.type = 'color'; ci.value = sg.color;
    ci.addEventListener('change', () => run(api('group/update', { id: sg.id, color: ci.value })));
    const ni = textInput(sg.name, (v) => run(api('group/update', { id: sg.id, name: v })));
    ni.classList.add('gname');
    row.append(ci, ni);
    ins.append(row);
  }
  const bulbs = lights.filter((l) => kindOf(l) !== 'socket');
  const socks = lights.filter((l) => kindOf(l) === 'socket');
  if (bulbs.length) {
    ins.append(el('div', 'muted', `Manual values for ${bulbs.length} bulb(s)`),
      manualEditor(bulbs, 'Manual override (ignore DMX)',
        'Starts with the values of the last selected light. Moving a control sets that value on all selected bulbs; their other values stay as they are.'));
  }
  if (socks.length) ins.append(socketsManualBox(socks));
  const actions = el('div', 'actions');
  if (lights.length) {
    actions.append(button(`Patch ${lights.length} light(s)…`, 'primary', openPatch));
    if (lights.some((l) => l.address != null)) actions.append(button('Unpatch', '', unpatch));
    actions.append(button(`Check connection of ${lights.length} light(s)`, '', () => checkConnection(lights)));
    actions.append(button(`Send turn-off to ${lights.length} light(s)`, '', () => turnOff(lights)));
    const fx = flipPlan('x').length; const fy = flipPlan('y').length;
    if (fx || fy) {
      const pair = el('div', 'btnpair');
      const bx = button('⇆ Flip horizontally', '', () => flip('x')); bx.disabled = !fx;
      const by = button('⇅ Flip vertically', '', () => flip('y')); by.disabled = !fy;
      pair.append(bx, by);
      actions.append(pair);
    }
    if (sg) {
      actions.append(button('Ungroup', '', () => run(api('group/delete', { id: sg.id }), `Group "${sg.name}" removed`)));
    } else {
      actions.append(button('Create group (G)', '', createGroup));
      if (S.groups.length) {
        const sel = el('select', 'full');
        sel.append(new Option('Add to group…', ''));
        S.groups.forEach((x) => sel.append(new Option(x.name, x.id)));
        sel.addEventListener('change', () => {
          if (sel.value) run(api('group/update', { id: sel.value, add: lights.map((l) => l.mac) }), 'Added to group');
        });
        actions.append(sel);
      }
    }
    actions.append(button(`Update IP of ${lights.length} light(s)`, '', () => updateIps(lights)));
    if (lights.some((l) => l.pos)) {
      actions.append(button('Take off grid', '', () => run(api('light/place',
        { moves: lights.filter((l) => l.pos).map((l) => ({ mac: l.mac, pos: null })) }))));
    }
    actions.append(button('Remove from show', 'danger', () => {
      if (confirm(`Remove ${lights.length} light(s) from the show?`)) {
        run(api('light/remove', { macs: lights.map((l) => l.mac) }));
      }
    }));
  }
  const unplacedSel = selected.filter((m) => newLight(m) || (showLight(m) && !showLight(m).pos));
  if (unplacedSel.length) {
    actions.append(button(`Place ${unplacedSel.length} light(s) on grid`, '', () => placeOnGrid(unplacedSel)));
  }
  if (nNew) {
    actions.append(button(`Add ${nNew} new light(s) to show`, '', () => {
      Promise.all(selected.filter(newLight).map((mac) => api('light/add', { mac })))
        .then(refresh, (e) => toast(e.message, 'error'));
    }));
  }
  ins.append(actions);
}

function manualBox(l) {
  return manualEditor([l], 'Manual override (ignore DMX)',
    'If a color is set, the light shows the color. Otherwise it shows white at the White level and color temperature (CT).');
}

// Manual values for one or several bulbs. Every change is sent for all of them in one
// request, and only the value that was changed: each light keeps its other values.
function manualEditor(lights, title, hint) {
  const macs = lights.map((l) => l.mac);
  const m = { ...lights[lights.length - 1].manual };     // start from the last selected light
  const nOn = lights.filter((l) => l.manual.enabled).length;
  const box = el('div', 'box' + (nOn ? ' on' : ''));
  const sw = el('label', 'switchrow');
  const cb = el('input'); cb.type = 'checkbox';
  cb.checked = nOn === lights.length; cb.indeterminate = nOn > 0 && nOn < lights.length;
  cb.addEventListener('change', () => run(api('light/manual', { macs, manual: { enabled: cb.checked } })));
  sw.append(cb, title + (cb.indeterminate ? ` (${nOn} of ${lights.length} on)` : ''));
  box.append(sw);

  let pending = {};
  const flush = throttle(() => {
    const p = pending; pending = {};
    api('light/manual', { macs, manual: p }).catch((e) => toast(e.message, 'error'));
  }, 60);
  const send = (patch) => { Object.assign(pending, patch); Object.assign(m, patch); flush(); };

  const { ct_min: ctMin, ct_max: ctMax } = S.settings.output;
  const slider = (label, key, fmt) => {
    const row = el('div', 'slider');
    const r = el('input'); r.type = 'range'; r.min = 0; r.max = 255; r.value = m[key];
    const v = el('span', 'v', fmt(m[key]));
    r.addEventListener('input', () => { v.textContent = fmt(+r.value); send({ [key]: +r.value }); });
    row.append(el('span', '', label), r, v);
    return row;
  };
  box.append(slider('Dimmer', 'dimmer', (x) => Math.round(x / 2.55) + ' %'));
  const colorRow = el('div', 'slider');
  const ci = el('input'); ci.type = 'color';
  ci.value = '#' + hex2(m.r) + hex2(m.g) + hex2(m.b);
  const clr = button('✕', '', () => { ci.value = '#000000'; send({ r: 0, g: 0, b: 0 }); });
  clr.title = 'No color (use white instead)';
  ci.addEventListener('input', () => {
    const h = ci.value;
    send({ r: parseInt(h.slice(1, 3), 16), g: parseInt(h.slice(3, 5), 16), b: parseInt(h.slice(5, 7), 16) });
  });
  colorRow.append(el('span', '', 'Color'), ci, clr);
  box.append(colorRow);
  box.append(slider('White', 'w', (x) => Math.round(x / 2.55) + ' %'));
  box.append(slider('CT', 'ct', (x) => Math.round(ctMin + (ctMax - ctMin) * x / 255) + 'K'));
  box.append(el('div', 'hint', hint));
  return box;
}

// sockets in a multi-selection: one ON/OFF for all of them
function socketsManualBox(socks) {
  const macs = socks.map((l) => l.mac);
  const nOn = socks.filter((l) => l.manual.enabled).length;
  const box = el('div', 'box' + (nOn ? ' on' : ''));
  const sw = el('label', 'switchrow');
  const cb = el('input'); cb.type = 'checkbox';
  cb.checked = nOn === socks.length; cb.indeterminate = nOn > 0 && nOn < socks.length;
  cb.addEventListener('change', () => run(api('light/manual', { macs, manual: { enabled: cb.checked } })));
  sw.append(cb, `Manual override for ${socks.length} socket(s)`);
  const on = socks[socks.length - 1].manual.on !== false;
  const b = button(on ? 'ON' : 'OFF', 'sockbtn' + (on ? ' on' : ''),
    () => run(api('light/manual', { macs, manual: { on: !on } })));
  box.append(sw, b);
  return box;
}

function socketManualBox(l) {
  const mac = l.mac; const m = l.manual;
  const box = el('div', 'box' + (m.enabled ? ' on' : ''));
  const sw = el('label', 'switchrow');
  const cb = el('input'); cb.type = 'checkbox'; cb.checked = m.enabled;
  cb.addEventListener('change', () => run(api('light/update', { mac, manual: { enabled: cb.checked } })));
  sw.append(cb, 'Manual override (ignore DMX)');
  const on = m.on !== false;
  const b = button(on ? 'ON' : 'OFF', 'sockbtn' + (on ? ' on' : ''),
    () => run(api('light/update', { mac, manual: { on: !on } })));
  box.append(sw, b, el('div', 'hint', 'This is the socket state while the manual override is on.'));
  return box;
}

// ================================================================== patch dialog
function patchPlan() {
  const lights = selectedShowLights();
  const order = $('#patchOrder').value;
  const h = +$('#patchH').value; const v = +$('#patchV').value;
  const gap = Math.max(0, +$('#patchGap').value || 0);
  const placed = lights.filter((l) => l.pos).sort((a, b) => {
    const ax = a.pos[0] * h; const bx = b.pos[0] * h; const ay = a.pos[1] * v; const by = b.pos[1] * v;
    return order === 'x' ? (ax - bx || ay - by) : (ay - by || ax - bx);
  });
  return { list: [...placed, ...lights.filter((l) => !l.pos)], gap };
}
// fps: footprint of every light in patch order
function allocate(fps, start, gap) {
  const out = []; let a = start;
  fps.forEach((fp) => {
    if ((a % UNI) + fp > UNI) a = (Math.floor(a / UNI) + 1) * UNI;   // never split a light over two universes
    out.push(a); a += fp + gap;
  });
  return out;
}
function othersOccupied(macs) {
  const occ = new Set();
  S.lights.forEach((l) => {
    if (macs.has(l.mac) || l.address == null) return;
    for (let i = 0; i < fpOf(l); i++) occ.add(toAbs(l.universe, l.address) + i);
  });
  return occ;
}
const hits = (abs, occ, fp) => { for (let i = 0; i < fp; i++) if (occ.has(abs + i)) return true; return false; };

function suggestStart() {
  const lights = selectedShowLights();
  const patched = lights.filter((l) => l.address != null);
  if (patched.length) return Math.min(...patched.map((l) => toAbs(l.universe, l.address)));
  // lowest address where the whole selection fits without touching other lights
  const occ = othersOccupied(new Set(lights.map((l) => l.mac)));
  const gap = Math.max(0, +$('#patchGap').value || 0);
  const fps = patchPlan().list.map(fpOf);
  const ends = S.lights.filter((l) => l.address != null).map((l) => toAbs(l.universe, l.address) + fpOf(l));
  for (const c of [0, ...ends].sort((a, b) => a - b)) {
    if (!allocate(fps, c, gap).some((a, i) => hits(a, occ, fps[i]))) return c;
  }
  return 0;
}

function renderPatchPreview() {
  const { list, gap } = patchPlan();
  const p = parseAddr($('#patchStart').value);
  const tb = $('#patchRows'); tb.replaceChildren();
  const note = $('#patchNote');
  if (!list.length || !p || p.address == null || p.address < 1 || p.address > UNI) {
    note.textContent = 'Enter a start address like 2.001'; note.className = 'muted bad';
    $('#patchOk').disabled = true; return null;
  }
  const occ = othersOccupied(new Set(list.map((l) => l.mac)));
  const fps = list.map(fpOf);
  const addrs = allocate(fps, toAbs(p.universe, p.address), gap);
  let nBad = 0;
  list.forEach((l, i) => {
    const bad = hits(addrs[i], occ, fps[i]);
    if (bad) nBad++;
    const tr = el('tr', bad ? 'bad' : '');
    tr.append(el('td', '', i + 1), el('td', '', displayName(l)), el('td', 'mono', l.pos ? `${l.pos[0]}, ${l.pos[1]}` : '–'),
      el('td', 'mono', fmtAddr(l.universe, l.address) || '–'), el('td', 'mono', fmtAbs(addrs[i]) + (bad ? ' ⚠' : '')));
    tb.append(tr);
  });
  const last = addrs[addrs.length - 1] + fps[fps.length - 1] - 1;
  const tooHigh = fromAbs(last).universe > 32767;
  note.className = 'muted' + (nBad || tooHigh ? ' bad' : '');
  note.textContent = tooHigh ? 'Address range too high.'
    : nBad ? `${nBad} light(s) would overlap with other lights (⚠). You can still patch.`
      : `${list.length} lights, ${fps.reduce((a, b) => a + b, 0)} channels: ${fmtAbs(addrs[0])} – ${fmtAbs(last)}`;
  $('#patchOk').disabled = tooHigh;
  return list.map((l, i) => ({ mac: l.mac, ...fromAbs(addrs[i]) }));
}

function openPatch() {
  const lights = selectedShowLights();
  if (!lights.length) { toast('Select lights in the show first (Ctrl+click or Shift+drag)', 'warning'); return; }
  $('#patchCount').textContent = `${lights.length} light(s)`;
  $('#patchStart').value = fmtAbs(suggestStart());
  renderPatchPreview();
  const dlg = $('#dlgPatch'); dlg.returnValue = ''; dlg.showModal();
}
['#patchStart', '#patchOrder', '#patchH', '#patchV', '#patchGap'].forEach((s) => {
  $(s).addEventListener('input', renderPatchPreview);
});
$('#dlgPatch').addEventListener('close', () => {
  if ($('#dlgPatch').returnValue !== 'ok') return;
  const patch = renderPatchPreview();
  if (patch) run(api('light/patch', { patch }), `Patched ${patch.length} light(s)`);
});
$('#btnPatch').addEventListener('click', openPatch);

function unpatch() {
  const lights = selectedShowLights().filter((l) => l.address != null);
  if (!lights.length) { toast('None of the selected lights has an address', 'warning'); return; }
  if (!confirm(`Remove the DMX address of ${lights.length} light(s)?`)) return;
  run(api('light/unpatch', { macs: lights.map((l) => l.mac) }), `Unpatched ${lights.length} light(s)`);
}
$('#btnUnpatch').addEventListener('click', unpatch);

// Flip: reverse the address order of the selected placed lights in every row ('x')
// or every column ('y'), e.g. for a strip that was hung the wrong way around.
// Returns only the lights whose address actually changes.
function flipPlan(axis) {
  if (!S) return [];
  const lights = selectedShowLights().filter((l) => l.pos);
  const lines = {};
  lights.forEach((l) => {
    const key = axis === 'x' ? l.pos[1] : l.pos[0];          // same row / same column
    (lines[key] = lines[key] || []).push(l);
  });
  const out = [];
  Object.values(lines).forEach((line) => {
    if (line.length < 2) return;
    line.sort((a, b) => (axis === 'x' ? a.pos[0] - b.pos[0] : a.pos[1] - b.pos[1]));
    const addrs = line.map((l) => [l.universe, l.address]).reverse();
    line.forEach((l, i) => {
      const [u, a] = addrs[i];
      if (u !== l.universe || a !== l.address) out.push({ mac: l.mac, universe: u, address: a });
    });
  });
  return out;
}
function flip(axis) {
  const plan = flipPlan(axis);
  if (!plan.length) {
    toast(`Nothing to flip: select at least two lights in the same ${axis === 'x' ? 'row' : 'column'}`, 'warning');
    return;
  }
  run(api('light/patch', { patch: plan }),
    `Flipped ${axis === 'x' ? 'horizontally' : 'vertically'}: ${plan.length} address(es) changed`);
}
$('#btnFlipX').addEventListener('click', () => flip('x'));
$('#btnFlipY').addEventListener('click', () => flip('y'));

// ================================================================== console
let firstFetch = true;
const messages = [];
const LEVELS = { debug: 0, info: 1, warning: 2, error: 3 };
let unseen = { warning: 0, error: 0 };

function ingestMessages(list) {
  (list || []).forEach((m) => {
    lastMsgId = Math.max(lastMsgId, m.id);
    addMessage(m, !firstFetch);
  });
  firstFetch = false;
}
function localMessage(level, msg) {
  addMessage({ t: Date.now() / 1000, level, src: 'ui', msg }, false);
}
function addMessage(m, live) {
  messages.push(m);
  if (messages.length > 2000) messages.shift();
  appendLine(m);
  if (live && m.notify) toast(m.msg, m.level === 'debug' ? 'info' : m.level);
  if (live && $('#console').hidden && (m.level === 'warning' || m.level === 'error')) {
    unseen[m.level]++;
    updateBadge();
  }
}
function updateBadge() {
  const b = $('#conBadge');
  const n = unseen.warning + unseen.error;
  b.textContent = n || '';
  b.className = 'badge' + (unseen.error ? '' : ' warn');
}
function appendLine(m) {
  if (LEVELS[m.level] < LEVELS[$('#conLevel').value]) return;
  const body = $('#conBody');
  const stick = body.scrollTop + body.clientHeight >= body.scrollHeight - 4;
  const row = el('div', 'msg ' + m.level);
  row.append(el('span', 't', new Date(m.t * 1000).toLocaleTimeString()), el('span', 'lv', m.level),
    el('span', 'src', m.src), el('span', 'm', m.msg));
  body.append(row);
  while (body.children.length > 2000) body.firstChild.remove();
  if (stick) body.scrollTop = body.scrollHeight;
}
function rebuildConsole() {
  $('#conBody').replaceChildren();
  messages.forEach(appendLine);
  $('#conBody').scrollTop = $('#conBody').scrollHeight;
}
function toggleConsole(show) {
  const c = $('#console');
  c.hidden = show === undefined ? !c.hidden : !show;
  if (!c.hidden) {
    unseen = { warning: 0, error: 0 }; updateBadge();
    $('#conBody').scrollTop = $('#conBody').scrollHeight;
  }
}
$('#btnConsole').addEventListener('click', () => toggleConsole());
$('#conClose').addEventListener('click', () => toggleConsole(false));
$('#conLevel').addEventListener('change', rebuildConsole);
$('#conClear').addEventListener('click', () => { messages.length = 0; rebuildConsole(); });
const sendRaw = () => {
  const mac = primary();
  const payload = $('#rawCmd').value.trim();
  if (!payload) return;
  if (!mac) { toast('Select a light first', 'warning'); return; }
  api('debug/send', { mac, payload }).catch((e) => toast(e.message, 'error'));
};
$('#rawSend').addEventListener('click', sendRaw);
$('#rawCmd').addEventListener('keydown', (e) => { if (e.key === 'Enter') sendRaw(); });

// ================================================================== top bar
$('#btnDiag').addEventListener('click', () => window.open('/diag.html', '_blank'));
function selectAll() { if (S) setSelection(S.lights.map((l) => l.mac)); }
$('#btnBlackout').addEventListener('click', () => run(api('blackout', { enabled: !S.blackout })));
function turnOff(lights) {
  const ls = lights.filter((l) => l.ip);
  if (!ls.length) { toast('Select lights first', 'warning'); return; }
  api('light/off', { macs: ls.map((l) => l.mac) }).then((r) => {
    toast(`Turn-off sent to ${r.sent} light(s), ${r.confirmed} confirmed` +
      (r.missing.length ? ` - no answer: ${r.missing.slice(0, 5).join(', ')}${r.missing.length > 5 ? ' …' : ''}` : ''),
    r.missing.length ? 'warning' : 'ok');
  }).catch((e) => toast(e.message, 'error'));
}
$('#btnTurnOff').addEventListener('click', () => turnOff(selectedShowLights()));

// ---------------------------------------------------------------- connection check
let checkMacs = []; let checkFailed = [];
function signalText(rssi) {
  if (rssi == null) return ['–', ''];
  const q = rssi >= -60 ? ['good', 'good'] : rssi >= -72 ? ['ok', ''] : ['weak', 'warn'];
  return [`${rssi} dBm (${q[0]})`, q[1]];
}
function checkConnection(lights) {
  if (!lights.length) { toast('Select lights first', 'warning'); return; }
  checkMacs = lights.map((l) => l.mac);
  const dlg = $('#dlgCheck');
  $('#checkSummary').textContent = `Pinging ${lights.length} light(s)…`;
  $('#checkBody').replaceChildren();
  $('#checkAgain').disabled = true; $('#checkSelectFailed').disabled = true;
  if (!dlg.open) dlg.showModal();
  api('light/check', { macs: checkMacs }).then((r) => {
    checkFailed = r.failed.map((f) => f.mac);
    const total = r.responded.length + r.failed.length;
    $('#checkSummary').textContent = `${r.responded.length} of ${total} answered` +
      (r.failed.length ? `, ${r.failed.length} did not` : '') + (r.no_ip.length ? `, ${r.no_ip.length} without IP` : '') + '.';
    const t = el('table'); const tb = el('tbody');
    t.innerHTML = '<thead><tr><th>Light</th><th>IP</th><th>Reply</th><th>Wi-Fi signal</th><th>State</th></tr></thead>';
    const sect = (txt) => { const tr = el('tr', 'sect'); const td = el('td', '', txt); td.colSpan = 5; tr.append(td); tb.append(tr); };
    if (r.failed.length) {
      sect(`No answer (${r.failed.length})`);
      r.failed.forEach((f) => {
        const tr = el('tr', 'bad');
        tr.append(el('td', '', f.name), el('td', 'mono', f.ip), el('td', '', 'no answer'), el('td', '', '–'), el('td', '', '–'));
        tb.append(tr);
      });
    }
    if (r.no_ip.length) {
      sect(`No IP (${r.no_ip.length})`);
      r.no_ip.forEach((n) => { const tr = el('tr', 'bad'); tr.append(el('td', '', n), el('td', '', '–'), el('td', '', 'not sent'), el('td', '', '–'), el('td', '', '–')); tb.append(tr); });
    }
    if (r.responded.length) {
      sect(`Answered (${r.responded.length})`);
      r.responded.forEach((o) => {
        const tr = el('tr');
        const [sig, sc] = signalText(o.rssi);
        const rt = el('td', 'mono' + (o.rtt_ms > 300 ? ' warn' : ' good'), `${o.rtt_ms} ms`);
        tr.append(el('td', '', o.name), el('td', 'mono', o.ip), rt, el('td', sc, sig),
          el('td', '', o.on == null ? '–' : (o.on ? 'on' : 'off')));
        tb.append(tr);
      });
    }
    t.append(tb); $('#checkBody').replaceChildren(t);
    $('#checkSelectFailed').disabled = !checkFailed.length;
    refresh();
  }).catch((e) => { $('#checkSummary').textContent = 'Error: ' + e.message; })
    .finally(() => { $('#checkAgain').disabled = false; });
}
$('#btnCheck2').addEventListener('click', () => checkConnection(selectedShowLights()));
$('#checkAgain').addEventListener('click', () => checkConnection(checkMacs.map(showLight).filter(Boolean)));
$('#checkSelectFailed').addEventListener('click', () => { setSelection(checkFailed); $('#dlgCheck').close(); });
$('#btnTest').addEventListener('click', () => {
  if (!S.test.enabled && !confirm('Start the test pattern? It overrides DMX: every light is switched on and off in turn, all others are off.')) return;
  run(api('test', { enabled: !S.test.enabled }));
});
$('#btnArrange').addEventListener('click', () => {
  run(api('arrange', { enabled: !S.arrange.enabled, selected }));
});
$('#btnReset').addEventListener('click', () => {
  if (confirm('Reset: switch off all manual overrides and arrange mode?\nAfterwards only Art-Net controls the lights. Lights without DMX are switched off.')) {
    run(api('reset', {}));
  }
});
$('#btnDiscover').addEventListener('click', () => run(api('discover', { mode: 'broadcast' })));
$('#btnScan').addEventListener('click', () => {
  const d = S.settings.discovery;
  if (confirm(`Query every address from ${d.range_start} to ${d.range_end}? For a large range this takes a while.`)) {
    run(api('discover', { mode: 'scan' }));
  }
});
$('#btnCheck').addEventListener('click', () => run(api('health/check', {}), 'Checking all lights…'));
const probe = () => {
  const ip = $('#probeIp').value.trim();
  if (!ip) return;
  run(api('light/probe', { ip }).then((r) => { $('#probeIp').value = ''; setSelection([r.mac]); return r; }),
    'Light found');
};
$('#btnProbe').addEventListener('click', probe);
$('#probeIp').addEventListener('keydown', (e) => { if (e.key === 'Enter') probe(); });

makeDropTarget($('#unplacedList'), (d) => {
  const macs = selected.includes(d.mac) ? selected : [d.mac];
  run(api('light/place', { moves: macs.filter((m) => showLight(m) || newLight(m)).map((mac) => ({ mac, pos: null })) }));
});
makeDropTarget($('#newList'), (d) => {
  const l = showLight(d.mac);
  if (l && confirm(`Remove ${displayName(l)} from the show?`)) run(api('light/remove', { mac: d.mac }));
});

document.addEventListener('keydown', (e) => {
  const typing = /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName);
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); save(); return; }
  if (typing || document.querySelector('dialog[open]') || !S) return;
  if (e.key === 'Escape') setSelection([]);
  else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') {
    e.preventDefault(); selectAll();
  } else if (e.ctrlKey || e.metaKey || e.altKey) {
    /* leave other shortcuts to the browser */
  } else if (e.key === 'f' || e.key === 'F') fitView();
  else if (e.key === 'p' || e.key === 'P') openPatch();
  else if (e.key === 'g' || e.key === 'G') createGroup();
  else if (e.key === 'b' || e.key === 'B') setBlind(!blind);
  else if (e.key === 'a' || e.key === 'A') $('#btnArrange').click();
  else if (e.key === 't' || e.key === 'T') $('#btnTest').click();
  else if (e.key === '`' || e.key === '^') toggleConsole();
});

// ================================================================== files
const confirmDiscard = () => !S.file.dirty || confirm('Discard unsaved changes?');
$('#btnNew').addEventListener('click', () => {
  if (confirmDiscard()) { selected = []; run(api('show/new', {}), 'New show'); }
});

function fileList(box, files, onPick, onDouble) {
  box.replaceChildren();
  if (!files.length) box.append(el('div', 'muted', 'No saved shows yet'));
  files.forEach((f) => {
    const row = el('div');
    row.append(el('span', '', f.name), el('span', 'muted', new Date(f.modified * 1000).toLocaleString()));
    row.addEventListener('click', () => {
      box.querySelectorAll('.sel').forEach((n) => n.classList.remove('sel'));
      row.classList.add('sel'); onPick(f);
    });
    row.addEventListener('dblclick', () => onDouble(f));
    box.append(row);
  });
}

let saveFiles = [];
async function saveAs() {
  try { saveFiles = (await api('show/files')).files; } catch (e) { toast(e.message, 'error'); return; }
  const dlg = $('#dlgSave');
  $('#saveName').value = S.file.name || '';
  fileList($('#saveList'), saveFiles, (f) => { $('#saveName').value = f.name; },
    (f) => { $('#saveName').value = f.name; dlg.close('ok'); });
  dlg.returnValue = '';
  dlg.showModal();
  $('#saveName').select();
}
$('#dlgSave').addEventListener('close', () => {
  if ($('#dlgSave').returnValue !== 'ok') return;
  const name = $('#saveName').value.trim().replace(/\.json$/i, '');
  if (!name) return;
  let overwrite = false;
  if (saveFiles.some((f) => f.name.toLowerCase() === name.toLowerCase()) && name !== S.file.name) {
    if (!confirm(`A show named "${name}" already exists. Overwrite it?`)) return;
    overwrite = true;
  }
  run(api('show/save', { name, overwrite }), `Saved "${name}"`);
});
function save() {
  if (!S || !S.file.path) { saveAs(); return; }
  run(api('show/save', {}), 'Saved');
}
$('#btnSave').addEventListener('click', save);
$('#btnSaveAs').addEventListener('click', saveAs);

let openPick = null;
$('#btnOpen').addEventListener('click', async () => {
  if (!confirmDiscard()) return;
  const dlg = $('#dlgOpen');
  openPick = null;
  try {
    const r = await api('show/files');
    fileList($('#openList'), r.files, (f) => { openPick = f.name; $('#openOk').disabled = false; },
      (f) => { openPick = f.name; dlg.close('ok'); });
  } catch (e) { toast(e.message, 'error'); return; }
  $('#openOk').disabled = true;
  dlg.returnValue = '';
  dlg.showModal();
});
$('#dlgOpen').addEventListener('close', () => {
  if ($('#dlgOpen').returnValue === 'ok' && openPick) {
    selected = [];
    run(api('show/load', { name: openPick }).then((r) => { setTimeout(fitView, 300); return r; }),
      `Loaded "${openPick}"`);
  }
});

// ================================================================== settings
$('#btnSettings').addEventListener('click', () => {
  $('#settingsForm').querySelectorAll('input[name]').forEach((i) => {
    const [sec, key] = i.name.split('.');
    const v = S.settings[sec][key];
    if (i.type === 'checkbox') i.checked = !!v; else i.value = v;
  });
  const dlg = $('#dlgSettings'); dlg.returnValue = ''; dlg.showModal();
});
$('#dlgSettings').addEventListener('close', () => {
  if ($('#dlgSettings').returnValue !== 'ok') return;
  const out = {};
  $('#settingsForm').querySelectorAll('input[name]').forEach((i) => {
    const [sec, key] = i.name.split('.');
    out[sec] = out[sec] || {};
    out[sec][key] = i.type === 'checkbox' ? i.checked : (i.type === 'number' ? Number(i.value) : i.value.trim());
  });
  run(api('settings', out), 'Settings applied');
});

// ================================================================== update IP
function updateIps(lights) {
  if (S.discovery.running) { toast('A search is already running - try again in a moment', 'warning'); return; }
  if (!confirm(`Remove the IP of ${lights.length} light(s) and find them again by MAC address?\n` +
    'If the broadcast does not reach all of them, the IP range is scanned (a few seconds).')) return;
  run(api('light/update_ip', { macs: lights.map((l) => l.mac) }));
}

// ================================================================== place on grid
// Put lights in the next free cells of the row in the middle of the view.
function placeOnGrid(macs) {
  const r = vp.getBoundingClientRect();
  const cy = Math.floor((r.height / 2 - view.y) / view.z / CELL);
  let x = Math.floor((r.width / 2 - view.x) / view.z / CELL);
  const occupied = new Set(S.lights.filter((l) => l.pos && !macs.includes(l.mac)).map((l) => l.pos.join(',')));
  const moves = macs.map((mac) => {
    while (occupied.has(`${x},${cy}`)) x++;
    const pos = [x, cy]; occupied.add(pos.join(',')); x++;
    return { mac, pos };
  });
  run(api('light/place', { moves }), `Placed ${moves.length} light(s)`).then(() => { if (isMobile()) setTab('grid'); });
}

// ================================================================== mobile mode
let multiMode = false;
let suppressClickUntil = 0;
const mobileQuery = window.matchMedia('(max-width: 760px)');
const isMobile = () => mobileQuery.matches;
function setTab(tab) {
  document.body.dataset.tab = tab;
  document.querySelectorAll('#tabbar [data-tab]').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  document.body.classList.remove('menu-open');
}
document.querySelectorAll('#tabbar [data-tab]').forEach((b) => b.addEventListener('click', () => setTab(b.dataset.tab)));
$('#tabArrange').addEventListener('click', () => $('#btnArrange').click());
$('#btnMenu').addEventListener('click', (e) => { e.stopPropagation(); document.body.classList.toggle('menu-open'); });
$('#hdrActions').addEventListener('click', (e) => {
  if (e.target.closest('button')) document.body.classList.remove('menu-open');
});
document.addEventListener('pointerdown', (e) => {
  if (document.body.classList.contains('menu-open') && !e.target.closest('#hdrActions, #btnMenu')) {
    document.body.classList.remove('menu-open');
  }
});
$('#btnMulti').addEventListener('click', () => {
  multiMode = !multiMode;
  $('#btnMulti').classList.toggle('on', multiMode);
});
$('#btnHelp').addEventListener('click', () => { $('#helpPop').hidden = !$('#helpPop').hidden; });
$('#helpPop').addEventListener('click', () => { $('#helpPop').hidden = true; });
mobileQuery.addEventListener('change', () => { document.body.classList.toggle('mobile', isMobile()); setTab('grid'); });
document.body.classList.toggle('mobile', isMobile());
setTab('grid');

// ================================================================== blind
function setBlind(on) {
  blind = on;
  localStorage.setItem('wizdmx.blind', on ? '1' : '0');
  document.body.classList.toggle('blind', on);
  $('#btnBlind').classList.toggle('blind-on', on);
  $('#btnBlind').textContent = on ? 'Blind ●' : 'Blind';
  if (on) document.querySelectorAll('.chans div').forEach((d) => { d.lastChild.textContent = '–'; });
  if (S) updateLive();
}
$('#btnBlind').addEventListener('click', () => setBlind(!blind));

// ================================================================== start
setBlind(blind);
const hs = location.hash.match(/select=([0-9a-f,]+)/i);   // deep link: #select=<mac>[,<mac>]
if (hs) selected = hs[1].toLowerCase().split(',');
if (/console/.test(location.hash)) toggleConsole(true);
let openPatchOnStart = /patch/.test(location.hash);
applyView();
poll();
