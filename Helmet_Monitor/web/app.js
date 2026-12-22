'use strict';
/* SafeOn fleet monitor. 24 entries: H-001/H-002 are real units, H-003..H-024 are fixed demonstration entries.
   Data: GET /api/fleet, EventSource /api/fleet/stream (FleetState every 250 ms). Plain JS, no dependencies. */

const $ = id => document.getElementById(id);
const SVG_NS = 'http://www.w3.org/2000/svg';
const REAL_IDS = ['H-001', 'H-002'];
const DEFAULT_ID = 'H-001';
const FLOORS = [1, 2, 3];
const ACTIVE_LINK = ['opening', 'connected', 'retrying'];
const HISTORY_SPAN_MS = 60000;
const STREAM_TIMEOUT_MS = 3000;
const FLEET_ID = /^H-0(0[1-9]|1\d|2[0-4])$/;

let fleet = null;               // last FleetState actually received from the server
let serverPhase = 'connecting'; // connecting | ok | down
let lastMessageAt = 0, lastStreamOpen = 0, stream = null;
let soundOn = false, audioContext = null, lastBeep = 0, toastTimer = null;
let settingsDirty = false, settingsServerSig = '', settingsId = DEFAULT_ID; // form binding (never rebinds while dirty)
let selectedId = DEFAULT_ID;    // dashboard focus (any of the 24 entries)
let ctxId = DEFAULT_ID;         // real-device context for incident banner / controls
let activeFloor = 1, dashMode = 'list', builtFloor = 0;
let lastIncidentKey = '', clearTarget = null; // clearTarget: unit pinned when the clear dialog opened
let bannerId = null;            // unit shown in the global incident banner (independent of selectedId/ctxId/settingsId)
const incidentSeen = new Map(); // real id -> 'incidentId:critical' last seen (auto-select once per incident)
let route = { view: 'dashboard' };
let eventsSig = '', recentSig = '', portsSig = '', listSig = '', queueSig = '', markerSig = '';
let resizeQueued = false;
const busy = new Set();
let dangerId = null, responseAction = null, eventRequest = null;
const shownDangers = new Set();
try {
  for (const id of JSON.parse(sessionStorage.getItem('safeon.shownDangers') || '[]')) shownDangers.add(id);
} catch { /* The in-memory set remains available. */ }
const bootAt = Date.now();
const isServerReady = () => serverPhase === 'ok';

/* ---------- formatting ---------- */
const fmtDateTime = new Intl.DateTimeFormat('ko-KR', { timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
const fmtTimeOnly = new Intl.DateTimeFormat('ko-KR', { timeZone: 'Asia/Seoul', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
const fmtClock = new Intl.DateTimeFormat('ko-KR', { timeZone: 'Asia/Seoul', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
const isNum = v => typeof v === 'number' && Number.isFinite(v);
const fixed = (v, digits) => isNum(v) ? v.toFixed(digits) : '—';
const cmText = (mm, digits = 1) => isNum(mm) ? (mm / 10).toFixed(digits) : '—';
const trimNum = v => isNum(v) ? String(Math.round(v * 1000) / 1000) : '';
const dateTime = value => { const t = Date.parse(value); return Number.isNaN(t) ? '—' : fmtDateTime.format(new Date(t)); };
const timeOnly = value => { const t = Date.parse(value); return Number.isNaN(t) ? '—' : fmtTimeOnly.format(new Date(t)); };
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const helmetNo = id => { const n = Number(String(id).slice(2)); return Number.isFinite(n) ? n : 0; };
const padNo = id => String(helmetNo(id)).padStart(2, '0');

const WEAR = { worn: '착용', unworn: '미착용', unknown: '판정 불가' };
const MOVE = { moving: '움직임', still: '정지', unknown: '판정 불가' };
const SEVERITY = { danger: '위험', warning: '주의', info: '정보' };
const KIND = { online: '센서 연결', offline: '수신 중단', reboot: '장치 재시작', wear: '착용 판정', impact: '충격', immobility: '충격 후 정지', settings: '기준 변경', clear: '상황 해제',
  false_alarm: '이상 없음', medical_requested: '의무대 요청', reported_119: '119 신고', response_closed: '대응 종료' };
const RESPONSE_OPTIONS = {
  false_alarm: { title: '이상 없음 확인', confirm: '해결 완료', reason: true, copy: '현장 확인 결과와 해결 사유를 기록해 주세요.' },
  medical_requested: { title: '의무대 투입 요청 확인', confirm: '요청 기록', copy: '의무대에 투입을 요청한 뒤 대응 이력에 기록하세요.' },
  reported_119: { title: '119 신고 확인', confirm: '신고 완료', copy: '담당자가 직접 119에 신고한 뒤 신고 완료를 누르세요.' },
  response_closed: { title: '현장 대응 종료', confirm: '해결 완료', reason: true, copy: '대응이 끝난 것을 확인하고 종료 사유를 기록해 주세요.' },
};
const LINK = { idle: '연결 안 함', opening: '포트 여는 중', connected: '포트 열림', retrying: '재연결 대기', error: '오류', fixed: '고정' };
const TRANSPORT = { bluetooth: 'Bluetooth', usb: 'USB', serial: '시리얼' };
const DIRECTION = { outgoing: '발신', incoming: '수신' };
const SOURCE = { real: '실제 장치', fixed: '시연 고정' };
const ZONE_NAMES = { A: '골조 작업', B: '자재 구역', C: '이동·설비' };

function setText(id, text) { const el = $(id); if (el && el.textContent !== text) el.textContent = text; }
function setAttr(el, name, value) { if (el.getAttribute(name) !== String(value)) el.setAttribute(name, String(value)); }
function el(tag, className, text) { const node = document.createElement(tag); if (className) node.className = className; if (text != null) node.textContent = text; return node; }
function svg(tag, attrs, parent) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, String(v));
  if (parent) parent.append(node);
  return node;
}
function helmetIcon(cls) {
  const icon = svg('svg', { class: 'ico ' + (cls || ''), viewBox: '0 0 24 24', 'aria-hidden': 'true', focusable: 'false' });
  svg('path', { d: 'M4 16v-3a8 8 0 0 1 16 0v3M9.5 5.4v6M14.5 5.4v6M3 16h18v3H3z' }, icon);
  return icon;
}
function polar(cx, cy, r, deg) { const a = deg * Math.PI / 180; return [cx + r * Math.cos(a), cy + r * Math.sin(a)]; }
function arcPath(cx, cy, r, a0, a1) {
  if (a1 - a0 < 0.05) return '';
  const [x0, y0] = polar(cx, cy, r, a0), [x1, y1] = polar(cx, cy, r, a1);
  return `M${x0.toFixed(2)} ${y0.toFixed(2)}A${r} ${r} 0 ${a1 - a0 > 180 ? 1 : 0} 1 ${x1.toFixed(2)} ${y1.toFixed(2)}`;
}

/* ---------- fleet access ---------- */
const rawEntries = () => (fleet ? fleet.devices : []);
const rawEntry = id => rawEntries().find(e => e.id === id) || null;
const realEntries = () => rawEntries().filter(e => e.source === 'real');
const isRealId = id => { const e = rawEntry(id); return e ? e.source === 'real' : REAL_IDS.includes(id); };
const entryName = e => (e && e.device && e.device.name) || (e ? e.id : '—');
const zoneText = e => e ? `${e.floor}층 · ${e.zone} ${e.zone_name || ZONE_NAMES[e.zone] || ''}`.trim() : '—';

// While the server is unreachable every live sensor value of a real unit is withheld.
// The latched incident is kept exactly as last received. Fixed entries never change.
const viewCache = new Map();
function viewEntry(e) {
  if (!e) return null;
  if (e.source !== 'real' || isServerReady()) return e;
  let v = viewCache.get(e.id);
  if (v) return v;
  v = structuredClone(e);
  Object.assign(v.device, { online: false, wear: 'unknown', movement: 'unknown', severity: 'offline', accel_valid: false, distance_valid: false, distance_mm: null, distance_status: null, ax_g: null, ay_g: null, az_g: null, total_g: null, peak_g: null, session_peak_g: null, quiet_seconds: 0, saturated: false, accel_gap: false, age_seconds: null });
  v.history = [];
  viewCache.set(e.id, v);
  return v;
}
const entryView = id => viewEntry(rawEntry(id));
const liveHistory = s => (s && s.device.online ? s.history || [] : []);
const serverNow = s => { const t = Date.parse(fleet?.server_at || s?.server_at); return Number.isNaN(t) ? Date.now() : t; };

const incidentStatus = inc => inc.responses?.at(-1)?.title || (inc.acknowledged ? '인지 완료' : '미확인');
const incidentLevel = inc => inc.critical ? 'danger' : 'warning';
function incidentShort(inc) { return (inc.critical ? '위험 · 충격 후 정지' : movementRecovered(inc) ? '주의 · 움직임 확인' : '주의 · 충격 발생') + ' · ' + incidentStatus(inc); }
// Device state and incident severity are independent of acknowledgement.
function deviceState(e) {
  if (!e) return 'gray';
  if (e.source === 'fixed') return 'fixed';
  const d = e.device;
  if (d.incident) return d.incident.acknowledged ? 'alert-ack' : 'alert';
  if (!d.online) return 'gray';
  if (d.wear === 'unworn') return 'warn';
  if (d.wear === 'worn' && d.accel_valid && !sensorIssue(d)) return 'ok';
  return 'gray';
}
// Sensor quality problem of a worn, accel-valid unit (shown gray, never white "normal"). Pure display logic.
function sensorIssue(d) {
  if (d.accel_gap) return '가속도 수집 공백';
  if (d.saturated) return '측정 범위 확인';
  if (d.distance_valid !== true) return '센서 확인';
  return '';
}
function setMapDeviceState(node, entry) {
  const state = deviceState(entry);
  const incident = entry.device.incident;
  setAttr(node, 'data-state', state);
  setAttr(node, 'data-level', incident ? incidentLevel(incident) : state === 'warn' ? 'warning' : '');
}

function stateText(e) {
  if (!e) return '—';
  if (e.source === 'fixed') return '시연 고정';
  const d = e.device;
  if (!isServerReady()) return d.incident ? incidentShort(d.incident) + ' · 서버 응답 없음' : '서버 응답 없음';
  if (d.incident) return incidentShort(d.incident);
  if (!d.online) return ACTIVE_LINK.includes(e.connection?.state) ? '수신 없음 · ' + (LINK[e.connection.state] || e.connection.state) : '연결 안 함';
  if (d.wear === 'unworn') return '미착용';
  if (d.wear === 'worn' && d.accel_valid) { const issue = sensorIssue(d); return issue ? '착용 · ' + issue : '착용 · 정상 수신'; }
  return '판정 불가';
}
function linkText(s) {
  if (serverPhase === 'down') return '서버 응답 없음';
  if (!s) return '서버 연결 중';
  if (s.source === 'fixed') return '센서 없음 · 고정 표시';
  const d = s.device, c = s.connection || {};
  if (d.online) return '수신 중 · ' + (c.port || '—');
  if (c.state === 'connected') return '포트 열림 · 데이터 대기';
  if (c.state === 'retrying') return '재연결 대기 · ' + (c.port || '—');
  if (c.state === 'opening') return '포트 여는 중 · ' + (c.port || '—');
  return '연결 안 함';
}
function ageText(d) {
  if (!isServerReady()) return '—';
  if (!d.last_at) return '수신 기록 없음';
  const age = isNum(d.age_seconds) ? `${d.age_seconds.toFixed(1)}초 전` : '';
  return [age, timeOnly(d.last_at), d.online ? '' : '수신 중단'].filter(Boolean).join(' · ');
}
function sensorHealth(d) {
  if (!d.online) return '센서 데이터 대기';
  const issues = [];
  if (!d.distance_valid) issues.push('거리 데이터 없음');
  if (!d.accel_valid) issues.push('가속도 데이터 없음');
  if (d.accel_gap) issues.push('가속도 수집 공백');
  if (d.saturated) issues.push('가속도 측정 범위 도달');
  return issues.length ? issues.join(' · ') : '거리 · 가속도 정상';
}

/* ---------- selection context ---------- */
function bindSettings(id) {
  settingsId = id; settingsServerSig = ''; settingsDirty = false; portsSig = '';
  $('settings-error').hidden = true;
  $('port').value = '';
  renderPorts();
}
function setContext(id) {
  if (!isRealId(id) || ctxId === id) return;
  ctxId = id;
  // Unsaved edits stay bound to the previous unit; the form rebinds only when clean.
  if (!settingsDirty) bindSettings(id);
}
function setSelected(id, options = {}) {
  const entry = rawEntry(id);
  if (!entry && !FLEET_ID.test(id)) return false;
  selectedId = id;
  if (entry && FLOORS.includes(entry.floor)) activeFloor = entry.floor;
  if (isRealId(id)) setContext(id);
  if (options.render !== false) renderAll();
  return true;
}

/* ---------- utilities ---------- */
function toast(message, error = false) {
  const box = $('toast');
  box.textContent = message; box.className = 'toast' + (error ? ' error' : ''); box.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { box.hidden = true; }, 4000);
}
async function api(path, body = {}) {
  if (!isServerReady()) throw new Error('로컬 서버와 연결된 뒤 다시 시도하세요.');
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 8000);
  let response;
  try {
    response = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: controller.signal });
  } catch {
    throw new Error('서버에 요청하지 못했습니다. 서버 상태를 확인하세요.');
  } finally { clearTimeout(timer); }
  let data; try { data = await response.json(); } catch { data = {}; }
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '요청을 처리하지 못했습니다.');
  return data;
}
// Every device mutation goes through here: only a known real unit may be targeted.
function deviceApi(id, suffix, body = {}) {
  const entry = rawEntry(id);
  if (!entry || entry.source !== 'real') return Promise.reject(new Error(`${id}: 실제 장치가 아니어서 조작할 수 없습니다.`));
  return api(`/api/devices/${encodeURIComponent(id)}/${suffix}`, body);
}
async function mutate(key, task) {
  if (busy.has(key)) return;
  busy.add(key); renderAll();
  try { return await task(); }
  finally { busy.delete(key); renderAll(); }
}

/* ---------- clock + server status ---------- */
function tickClock() { setText('clock', fmtClock.format(new Date())); }
function renderServer() {
  const node = $('server-status');
  const cls = 'server-status' + (serverPhase === 'ok' ? ' online' : serverPhase === 'down' ? ' failed' : '');
  if (node.className !== cls) node.className = cls;
  setText('server-status-text', serverPhase === 'ok' ? '서버 연결됨' : serverPhase === 'down' ? '서버 응답 없음' : '서버 연결 중');
  $('server-down').hidden = serverPhase !== 'down';
}
function markServerDown() {
  if (serverPhase === 'down') return;
  serverPhase = 'down';
  renderAll();
}
function renderNav() {
  const link = $('nav-device');
  setAttr(link, 'href', '#/devices/' + ctxId);
  setText('nav-device-label', `${ctxId} 상세`);
}

/* ---------- ports + connection (bound to settingsId) ---------- */
function portLabel(item) {
  const transport = item.transport || (item.usb ? 'usb' : 'serial');
  const desc = String(item.description || '');
  const parts = [item.port, TRANSPORT[transport] || '시리얼'];
  if (item.bluetooth_name && !desc.includes(item.bluetooth_name)) parts.push(item.bluetooth_name);
  if (desc) parts.push(desc);
  const dir = DIRECTION[item.direction];
  if (dir && !desc.includes(dir)) parts.push(dir);
  if (item.in_use_by && item.in_use_by !== settingsId) parts.push(`${item.in_use_by} 사용 중`);
  return parts.join(' · ');
}
let portsData = [];
async function refreshPorts() {
  try {
    const response = await fetch('/api/ports', { cache: 'no-store' });
    if (!response.ok) throw new Error();
    const data = await response.json();
    portsData = Array.isArray(data.ports) ? data.ports : [];
    renderPorts();
  } catch { /* Server reachability is owned by the event stream. */ }
}
function renderPorts() {
  const select = $('port');
  const sig = JSON.stringify(portsData) + '|' + settingsId;
  const current = rawEntry(settingsId);
  const selected = select.value || current?.connection?.port || '';
  if (sig !== portsSig) {
    portsSig = sig;
    const options = [new Option('COM 포트 선택', '')];
    for (const item of portsData) {
      const option = new Option(portLabel(item), item.port);
      option.dataset.transport = item.transport || (item.usb ? 'usb' : 'serial');
      if (item.in_use_by && item.in_use_by !== settingsId) option.disabled = true;
      options.push(option);
    }
    select.replaceChildren(...options);
    if ([...select.options].some(o => o.value === selected && !o.disabled)) select.value = selected;
    else select.value = '';
  }
  if (!select.value) {
    // Only this unit's outgoing HELMET-00N port or a single free USB port is preselected.
    const btName = 'HELMET-' + settingsId.slice(2);
    const free = portsData.filter(p => !p.in_use_by || p.in_use_by === settingsId);
    const helmets = free.filter(p => p.bluetooth_name === btName && p.direction === 'outgoing');
    const usb = free.filter(p => p.usb);
    if (helmets.length === 1) select.value = helmets[0].port;
    else if (usb.length === 1) select.value = usb[0].port;
  }
  renderConnection(entryView(settingsId));
}
function renderConnection(s) {
  const select = $('port'), button = $('connect');
  const c = s?.connection, d = s?.device;
  const active = !!c && ACTIVE_LINK.includes(c.state);
  setText('connect-device', settingsId);
  setText('connect-bt-name', 'HELMET-' + settingsId.slice(2));
  setText('connect', active ? '연결 해제' : '장치 연결');
  button.disabled = !isServerReady() || !s || busy.has('connect:' + settingsId) || (!active && !select.value);
  select.disabled = active;
  setText('conn-state', c ? (LINK[c.state] || c.state) + (c.port ? ' · ' + c.port : '') : '—');
  setText('conn-message', c?.message || '—');
  const bluetooth = select.selectedOptions[0]?.dataset.transport === 'bluetooth';
  const btName = 'HELMET-' + settingsId.slice(2);
  let text;
  if (serverPhase === 'connecting') text = '로컬 서버에 연결하는 중입니다.';
  else if (!isServerReady()) text = '로컬 서버 연결이 끊겼습니다. BAT에서 서버 상태를 확인하세요.';
  else if (!s) text = `${settingsId} 항목을 서버에서 찾지 못했습니다.`;
  else if (d.online) text = c.port + ' · 센서 데이터 수신 중';
  else if (active) text = c.state === 'connected' ? (bluetooth ? `블루투스 데이터 수신 대기. ${btName}의 발신 COM 포트와 전원을 확인하세요.` : '포트는 열렸으나 센서 데이터가 없습니다. ESP32 코드와 통신 속도 115200을 확인하세요.') : (c.message || '');
  else {
    const hasPorts = [...select.options].some(o => o.value && !o.disabled);
    text = hasPorts ? (bluetooth ? `${btName}의 발신 COM 포트를 선택하고 장치를 연결하세요.` : `USB 또는 Bluetooth COM 포트를 선택해 ${settingsId}을(를) 연결하세요.`) : 'USB 연결 또는 Windows Bluetooth 페어링 후 포트 목록을 새로고침하세요.';
  }
  setText('connection-note', text);
}

/* ---------- incident banner (banner unit = bannerTarget(), all routes) ---------- */
function clearBlockReason(s) {
  if (!s || s.source !== 'real') return '실제 장치가 아닙니다.';
  const d = s.device;
  if (!isServerReady()) return '서버 응답이 돌아온 뒤 해제할 수 있습니다.';
  if (!d.online || !d.accel_valid || d.movement === 'unknown') return '가속도가 정상 수신될 때만 해제할 수 있습니다.';
  if (d.accel_gap) return '가속도 수집 공백이 있어 해제할 수 없습니다.';
  if (isNum(d.peak_g) && s.settings && d.peak_g >= s.settings.impact_g) return '충격 기준 이상의 가속도가 측정되는 중입니다.';
  return '';
}
// Confirm button in the clear dialog: same guards as the banner button plus the explicit checkbox.
function clearConfirmDisabled(s) {
  return !s || !s.device.incident || !!clearBlockReason(s) || !$('clear-check').checked || busy.has('clear:' + (clearTarget || ''));
}
// The dialog stays pinned to the unit it was opened for (clearTarget). It closes only on user cancel
// or when that unit's incident disappears; other incidents or context changes never retarget it.
function renderClearDialog() {
  const dialog = $('clear-dialog');
  if (!dialog.open) return;
  const s = entryView(clearTarget);
  if (!clearTarget || !s?.device.incident) { dialog.close(); return; }
  setText('clear-device', clearTarget);
  const reason = clearBlockReason(s);
  $('clear-confirm').disabled = clearConfirmDisabled(s);
  const box = $('clear-error');
  if (reason) {
    if (box.textContent !== reason) { box.textContent = reason; box.hidden = false; box.dataset.block = '1'; }
  } else if (box.dataset.block) {
    box.hidden = true; box.textContent = ''; delete box.dataset.block;
  }
}
// Banner unit: the context unit if it has an incident, otherwise the highest-priority real incident
// (unacknowledged first, then critical, then lowest helmet number). null when no real incident exists.
function bannerTarget() {
  const ctx = rawEntry(ctxId);
  if (ctx && ctx.source === 'real' && ctx.device.incident) return ctx.id;
  const items = realEntries().filter(e => e.device.incident).sort((a, b) =>
    Number(a.device.incident.acknowledged) - Number(b.device.incident.acknowledged)
    || Number(b.device.incident.critical) - Number(a.device.incident.critical)
    || helmetNo(a.id) - helmetNo(b.id));
  return items[0]?.id || null;
}
function renderIncidentOthers() {
  const box = $('incident-others');
  const others = realEntries().filter(o => o.id !== bannerId && o.device.incident);
  box.hidden = others.length === 0;
  const sig = others.map(o => o.id + ':' + o.device.incident.id + ':' + incidentShort(o.device.incident)).join(',');
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;
  box.replaceChildren(document.createTextNode('다른 장치 사고: '));
  others.forEach((o, i) => {
    const b = el('button', 'link-button', `${o.id} ${incidentShort(o.device.incident)}`);
    b.type = 'button'; b.dataset.select = o.id;
    box.append(b);
    if (i < others.length - 1) box.append(document.createTextNode(' · '));
  });
}
function renderIncident() {
  const banner = $('incident-banner');
  bannerId = bannerTarget();
  const s = entryView(bannerId);
  const inc = s?.device.incident;
  const live = $('incident-live');
  const id = bannerId || ctxId;
  setText('incident-device', id);
  setAttr($('incident-detail-link'), 'href', '#/devices/' + id);
  banner.hidden = !inc;
  if (!inc) {
    // Announce the clear once for the unit that was shown; otherwise only empty the region.
    const prev = lastIncidentKey.split(':')[0];
    if (prev && !rawEntry(prev)?.device.incident) live.textContent = `${prev} 사고 상태가 해제되었습니다.`;
    else if (lastIncidentKey) live.textContent = '';
    lastIncidentKey = '';
    return;
  }
  const d = s.device, set = s.settings || {};
  banner.classList.toggle('critical', !!inc.critical);
  setText('incident-level', inc.critical ? '위험' : '주의');
  const title = inc.critical ? '충격 후 움직임 없음' : '충격 발생 · 상태 확인';
  setText('incident-title', title);
  let status;
  if (!isServerReady()) status = '서버 응답 없음 · 마지막으로 받은 사고 상태';
  else if (inc.critical) status = '현장 확인 필요';
  else if (!d.online || !d.accel_valid) status = '가속도 수신 대기 · 정지 시간 측정 불가';
  else status = `연속 정지 ${Math.min(d.quiet_seconds, set.still_seconds).toFixed(1)} / ${trimNum(set.still_seconds)}초`;
  setText('incident-detail', `${d.name} · ${s.floor}층 ${s.zone} · ${timeOnly(inc.created_at)} 발생 · 최대 ${fixed(inc.peak_g, 2)} g · ${status}`);
  setText('incident-ack-state', incidentStatus(inc));
  $('ack-incident').disabled = !isServerReady() || inc.acknowledged || busy.has('ack:' + id);
  const hasDanger = !!inc.danger_event;
  $('incident-respond').hidden = false;
  $('incident-respond').textContent = hasDanger ? '위험 대응' : '충격 영상 확인';
  $('incident-respond').disabled = !isServerReady();
  $('clear-open').hidden = hasDanger;
  const reason = hasDanger ? '' : clearBlockReason(s);
  $('clear-open').disabled = !!reason || busy.has('clear:' + id);
  setText('clear-hint', reason);
  const key = `${id}:${inc.id}:${inc.critical}:${inc.acknowledged}`;
  if (key !== lastIncidentKey) {
    if (!lastIncidentKey.startsWith(`${id}:${inc.id}:${inc.critical}`)) live.textContent = `${id} ${d.name}. ${title}. ${inc.acknowledged ? '인지 완료' : '미확인'}.`;
    lastIncidentKey = key;
  }
}

/* ---------- danger response ---------- */
const movementRecovered = inc => !inc?.critical && inc?.observation?.startsWith('지속 움직임 확인');
const incidentPhaseKey = inc => `${inc.id}:${inc.critical ? 'danger' : 'warning'}`;
const dangerEntries = () => realEntries().filter(e => e.device.incident)
  .sort((a, b) => Number(b.device.incident.critical) - Number(a.device.incident.critical)
    || String(a.device.incident.created_at).localeCompare(String(b.device.incident.created_at)));
const activeDanger = () => dangerEntries().find(e => e.device.incident.id === dangerId);
const unseenDangers = () => dangerEntries().filter(e => !movementRecovered(e.device.incident) && !shownDangers.has(incidentPhaseKey(e.device.incident)));

function showDanger(e) {
  const dialog = $('danger-dialog');
  const incident = e?.device.incident;
  if (!incident || !isServerReady() || dialog.open || $('clear-dialog').open) return;
  dangerId = incident.id;
  setMenu(false, false);
  shownDangers.add(incidentPhaseKey(incident));
  try { sessionStorage.setItem('safeon.shownDangers', JSON.stringify([...shownDangers].slice(-100))); } catch { /* Storage can be disabled. */ }
  renderDangerContent(e);
  dialog.showModal();
  $('danger-title').focus();
}

function observationCopy(e) {
  const inc = e.device.incident;
  if (inc.critical) return '센서 위험 판정 · 담당자 확인 전까지 유지';
  if (!isServerReady() || !e.device.online || !e.device.accel_valid)
    return '센서 수신 중단 · 무움직임 판정 중지 · 담당자 확인 필요';
  if (inc.observation && inc.observation !== '관찰 중')
    return inc.observation.replace(/ · 담당자 확인 필요/g, '') + ' · 담당자 확인 필요';
  return `무움직임 여부 관찰 중 · ${Number(e.device.quiet_seconds || 0).toFixed(1)} / ${e.settings?.still_seconds ?? 10}초`;
}
function otherCritical(currentId) {
  return dangerEntries().find(e => e.device.incident.critical && e.device.incident.id !== currentId);
}
function renderDangerContent(e) {
  const inc = e.device.incident;
  const event = inc.danger_event || { title: '충격 감지 · 주의', detail: '무움직임 여부를 확인하고 있습니다.', created_at: inc.created_at };
  shownDangers.add(incidentPhaseKey(inc));
  try { sessionStorage.setItem('safeon.shownDangers', JSON.stringify([...shownDangers].slice(-100))); } catch {}
  $('danger-dialog').classList.toggle('incident-warning', !inc.critical);
  $('danger-dialog').querySelector('.danger-label').textContent = inc.critical ? '위험' : '주의 · 충격 감지';
  $('danger-dialog').querySelector('.danger-choices').hidden = !inc.danger_event;
  $('danger-warning-clear').hidden = !!inc.danger_event;
  $('danger-warning-clear').disabled = !!clearBlockReason(entryView(e.id));
  $('danger-sensor-progress').textContent = observationCopy(e);
  const responses = inc.responses || [];
  const pending = unseenDangers().length;
  setText('danger-title', `${e.id} · ${entryName(e)}`);
  setText('danger-location', zoneText(e));
  setText('danger-reason', inc.critical ? [event.title, event.detail].filter(Boolean).join(' · ') : observationCopy(e));
  setText('danger-time', dateTime(event.created_at));
  setAttr($('danger-time'), 'datetime', event.created_at);
  setText('danger-camera-id', e.camera_id || '—');
  setAttr($('danger-device-link'), 'href', '#/devices/' + e.id);
  setAttr($('danger-event-link'), 'href', '#/incidents/' + e.id + '/' + encodeURIComponent(inc.id));
  const other = otherCritical(inc.id);
  $('danger-switch').hidden = !other;
  $('danger-switch').disabled = busy.has('response:' + dangerId);
  if (other) setText('danger-switch', `${entryName(other)} 위험 발생 · 바로 확인`);
  setText('danger-waiting', `대기 중인 충격·위험 ${pending}건`);
  $('danger-waiting').hidden = pending === 0;
  renderCamera($('danger-camera-screen'), e.camera_id, inc);
  setText('danger-response-status', responses.length ? `${incidentStatus(inc)} · ${dateTime(responses.at(-1).created_at)}` : '');
  $('danger-response-status').hidden = responses.length === 0;
  const saving = busy.has('response:' + dangerId);
  $('danger-dismiss').disabled = saving;
  for (const button of $('danger-dialog').querySelectorAll('[data-response]')) {
    if (button.dataset.response === 'response_closed') button.hidden = !responses.length;
    button.disabled = !isServerReady() || saving || responses.some(row => row.kind === button.dataset.response);
  }
  $('danger-response-cancel').disabled = saving;
  $('danger-response-confirm').disabled = !isServerReady() || saving;
}

function renderDanger() {
  const dialog = $('danger-dialog');
  if (dialog.open) {
    const current = activeDanger();
    if (current && !movementRecovered(current.device.incident)) renderDangerContent(current);
    else dialog.close();
  } else if (!dangerId) {
    showDanger(unseenDangers()[0]);
  }
}

// Camera track IDs and synthetic clips are not evidence of a helmet's identity.
function selectCameraPlayback(source, cameraId, entries, preferredIncident = null) {
  if (!source) return null;
  const incident = preferredIncident || entries.find(e => e.camera_id === cameraId && e.device?.incident)?.device.incident;
  const danger = !!(source.demo && source.danger_url && incident?.id && !movementRecovered(incident));
  return {
    url: danger ? source.danger_url : source.url,
    loop: !!source.demo && !danger,
    eventKey: danger ? incident.id : '',
    label: source.demo ? (danger ? '작업장 · 시연 영상' : '작업장') : '',
  };
}

const cameraPlaybackPositions = new Map();
function renderCamera(screen, cameraId, preferredIncident = null) {
  const source = fleet?.cameras?.[cameraId];
  const actualIncident = realEntries().find(e => e.camera_id === cameraId && e.device?.incident)?.device.incident;
  const playback = selectCameraPlayback(source, cameraId, realEntries(), preferredIncident || actualIncident);
  const key = source ? JSON.stringify([cameraId, playback.url, source.type, playback.eventKey, playback.loop]) : '';
  if (screen.dataset.source === key) {
    const badge = screen.querySelector('.camera-demo-label');
    if (badge && playback) badge.textContent = playback.label;
    return;
  }
  const previousKey = screen.dataset.source;
  screen.dataset.source = key;
  screen.querySelector('.camera-demo-label')?.remove();
  const previous = screen.querySelector('img, video');
  if (previous) {
    if (previous.tagName === 'VIDEO' && !previous.loop && Number.isFinite(previous.currentTime)) {
      cameraPlaybackPositions.set(previousKey, previous.currentTime);
      if (cameraPlaybackPositions.size > 100) cameraPlaybackPositions.delete(cameraPlaybackPositions.keys().next().value);
    }
    previous.remove();
    previous.removeAttribute('src');
    if (previous.tagName === 'VIDEO') previous.load();
  }
  const fallback = screen.querySelector('.cctv-text');
  fallback.hidden = false;
  fallback.textContent = source ? 'CCTV 연결 중' : 'CCTV 미연결';
  if (!source) return;
  const isVideo = source.type === 'video';
  const media = el(isVideo ? 'video' : 'img');
  media.hidden = true;
  if (isVideo) {
    media.autoplay = true; media.muted = true; media.playsInline = true; media.controls = true;
    media.loop = playback.loop;
    if (playback.eventKey) media.addEventListener('timeupdate', () => {
      if (media.isConnected && Number.isFinite(media.currentTime) && media.currentTime > 0)
        cameraPlaybackPositions.set(key, media.currentTime);
    });
    const resumeAt = cameraPlaybackPositions.get(key);
    if (playback.eventKey && resumeAt > 0) {
      media.addEventListener('loadedmetadata', () => {
        if (media.isConnected && Number.isFinite(media.duration)) {
          media.currentTime = Math.min(resumeAt, Math.max(0, media.duration - 0.05));
        }
      }, { once: true });
    }
    media.setAttribute('aria-label', cameraId + ' CCTV' + (playback.label ? ' · ' + playback.label : ''));
  } else media.alt = cameraId + ' CCTV';
  const timer = setTimeout(() => { if (media.isConnected && media.hidden) fallback.textContent = 'CCTV 미연결'; }, 8000);
  media.addEventListener(isVideo ? 'loadeddata' : 'load', () => {
    clearTimeout(timer);
    if (!media.isConnected) return;
    media.hidden = false; fallback.hidden = true;
  }, { once: true });
  media.addEventListener('error', () => {
    clearTimeout(timer);
    if (!media.isConnected) return;
    media.hidden = true; fallback.hidden = false;
    fallback.textContent = 'CCTV 미연결';
  }, { once: true });
  screen.append(media);
  media.src = playback.url;
  if (playback.label) {
    const badge = el('span');
    badge.className = 'camera-demo-label';
    badge.textContent = playback.label;
    screen.append(badge);
  }
}
function checkBeep() {
  if (!soundOn || Date.now() - lastBeep < 2500) return;
  const critical = realEntries().some(e => e.device.incident && e.device.incident.critical && !e.device.incident.acknowledged);
  if (critical) { beep(); lastBeep = Date.now(); }
}
function beep() {
  if (!audioContext || audioContext.state !== 'running') return;
  for (const offset of [0, 0.22]) {
    const oscillator = audioContext.createOscillator(), gain = audioContext.createGain(), start = audioContext.currentTime + offset;
    oscillator.frequency.value = 780;
    gain.gain.setValueAtTime(0, start); gain.gain.linearRampToValueAtTime(0.12, start + 0.015); gain.gain.linearRampToValueAtTime(0, start + 0.16);
    oscillator.connect(gain); gain.connect(audioContext.destination); oscillator.start(start); oscillator.stop(start + 0.18);
  }
}

/* ---------- charts (real device detail) ---------- */
const charts = {};

// 270-degree ring, open below. Angles in SVG degrees (0 = right, clockwise).
const RING = { cx: 140, cy: 132, r: 102, a0: 135, sweep: 270 };
function niceStep(raw) { for (const s of [5, 10, 20, 25, 50, 100, 200, 250, 500]) if (s >= raw) return s; return 1000; }
function buildWearGauge(set) {
  const root = $('wear-gauge');
  const keep = [...root.querySelectorAll('title,desc')];
  root.replaceChildren(...keep);
  const { cx, cy, r, a0, sweep } = RING;
  const maxMm = Math.max(200, Math.ceil(set.wear_off_min_mm * 1.4 / 50) * 50);
  const ang = mm => a0 + sweep * clamp(mm / maxMm, 0, 1);
  const ticks = svg('g', { class: 'g-ticks' }, root);
  const step = niceStep(maxMm / 25);
  for (let mm = 0; mm <= maxMm + 0.001; mm += step) {
    const [x1, y1] = polar(cx, cy, r + 14, ang(mm)), [x2, y2] = polar(cx, cy, r + 19, ang(mm));
    svg('line', { class: 'g-tick', x1, y1, x2, y2 }, ticks);
  }
  for (const key of ['wear_min_mm', 'wear_on_max_mm', 'wear_off_min_mm']) {
    const [x1, y1] = polar(cx, cy, r + 11, ang(set[key])), [x2, y2] = polar(cx, cy, r + 25, ang(set[key]));
    svg('line', { class: 'g-tick major', x1, y1, x2, y2 }, ticks);
  }
  const [lx0, ly0] = polar(cx, cy, r, a0), [lx1, ly1] = polar(cx, cy, r, a0 + sweep);
  svg('text', { class: 'g-label', x: lx0, y: ly0 + 30, 'text-anchor': 'middle' }, ticks).textContent = '0';
  svg('text', { class: 'g-label', x: lx1, y: ly1 + 30, 'text-anchor': 'middle' }, ticks).textContent = `${trimNum(maxMm / 10)} cm`;
  svg('path', { class: 'g-zone', d: arcPath(cx, cy, r - 18, ang(set.wear_min_mm), ang(set.wear_on_max_mm)) }, root);
  svg('path', { class: 'g-track', d: arcPath(cx, cy, r, a0, a0 + sweep), 'stroke-width': 14, pathLength: 1, 'stroke-dasharray': 1 }, root);
  const value = svg('path', { class: 'g-value', d: '', 'stroke-width': 14, pathLength: 1, 'stroke-dasharray': 1 }, root);
  charts.wear = { sig: JSON.stringify([set.wear_min_mm, set.wear_on_max_mm, set.wear_off_min_mm]), value, maxMm, ang };
}
function renderWear(s) {
  const set = s?.settings, d = s?.device;
  if (set) {
    const sig = JSON.stringify([set.wear_min_mm, set.wear_on_max_mm, set.wear_off_min_mm]);
    if (!charts.wear || charts.wear.sig !== sig) buildWearGauge(set);
  }
  const g = charts.wear;
  const mm = d && d.online && d.distance_valid && isNum(d.distance_mm) ? d.distance_mm : null;
  if (g) setAttr(g.value, 'd', mm == null ? '' : arcPath(RING.cx, RING.cy, RING.r, RING.a0, g.ang(Math.max(mm, g.maxMm * 0.004))));
  setText('wear-number', mm == null ? '—' : (mm / 10).toFixed(1));
  let caption;
  if (!s || !isServerReady()) caption = '서버 응답 대기';
  else if (!d.online) caption = '수신 대기';
  else if (mm == null) caption = '거리 측정 없음';
  else caption = '내부 거리' + (g && mm > g.maxMm ? ' · 눈금 초과' : '');
  setText('wear-readout-caption', caption);
  setText('wear-corner', !s || !d.online ? '수신 없음' : WEAR[d.wear] || '판정 불가');
  if (set) {
    setText('wear-foot-on', `${cmText(set.wear_min_mm)}–${cmText(set.wear_on_max_mm)} cm`);
    setText('wear-foot-off', `≥ ${cmText(set.wear_off_min_mm)} cm`);
    setText('wear-gauge-desc', mm == null ? `측정값 없음(${caption}). 착용 ${cmText(set.wear_min_mm)}–${cmText(set.wear_on_max_mm)} cm, 미착용 ${cmText(set.wear_off_min_mm)} cm 이상.` : `내부 거리 ${(mm / 10).toFixed(1)} cm, 판정 ${WEAR[d.wear]}. 착용 ${cmText(set.wear_min_mm)}–${cmText(set.wear_on_max_mm)} cm, 미착용 ${cmText(set.wear_off_min_mm)} cm 이상.`);
  } else {
    setText('wear-foot-on', '—'); setText('wear-foot-off', '—');
  }
}

function chartWidth(node, fallback) { const w = Math.round(node.getBoundingClientRect().width); return w > 40 ? w : fallback; }
function thresholdPill(parent, y, label, width) {
  const w = 14 + [...label].reduce((n, ch) => n + (/[ㄱ-힝]/.test(ch) ? 11 : 6.7), 0);
  const g = svg('g', {}, parent);
  svg('line', { class: 'l-thr', x1: 0, y1: y, x2: width, y2: y }, g);
  svg('rect', { class: 'l-pill', x: 0.5, y: y - 9, width: w, height: 18, rx: 2 }, g);
  svg('text', { class: 'l-pill-text', x: 7, y: y + 3.5 }, g).textContent = label;
  return w;
}
function renderImpact(s) {
  const root = $('impact-chart');
  if (!charts.impact) {
    const plot = svg('g', { class: 'trace-plot' }, root);
    const overlay = svg('g', {}, root);
    charts.impact = { plot, overlay };
  }
  const { plot, overlay } = charts.impact;
  const W = chartWidth(root, 336), H = 168, top = 14, base = H - 6;
  setAttr(root, 'viewBox', `0 0 ${W} ${H}`);
  const set = s?.settings, impact = set ? set.impact_g : 4;
  const BINS = 30, binMs = HISTORY_SPAN_MS / BINS, now = serverNow(s);
  const bins = new Array(BINS).fill(null);
  for (const h of liveHistory(s)) {
    if (!isNum(h.peak_g)) continue;
    const age = Math.max(0, now - h.at);
    if (age >= HISTORY_SPAN_MS) continue;
    const i = BINS - 1 - Math.floor(age / binMs);
    bins[i] = bins[i] == null ? h.peak_g : Math.max(bins[i], h.peak_g);
  }
  const values = bins.filter(v => v != null);
  const max = values.length ? Math.max(...values) : null;
  const yTop = Math.max(impact * 1.3, (max || 0) * 1.08, 2);
  const y = v => base - (v / yTop) * (base - top);
  overlay.replaceChildren();
  const pillW = thresholdPill(overlay, y(impact), `기준 ${impact.toFixed(1)} g`, W);
  const left = pillW + 14, right = W - 4;
  let peakIndex = -1;
  if (max != null && max >= impact) peakIndex = bins.indexOf(max);
  const frag = document.createDocumentFragment();
  bins.forEach((v, i) => {
    if (v == null) return;
    const x = left + (i + 0.5) * (right - left) / BINS;
    svg('line', { class: 'l-stem', x1: x, y1: base, x2: x, y2: y(v) }, frag);
    svg('circle', { class: 'l-dot' + (i === peakIndex ? ' is-peak' : ''), cx: x, cy: y(v), r: 3 }, frag);
  });
  plot.replaceChildren(frag);
  root.append(overlay);
  $('impact-empty').hidden = values.length > 0;
  setText('impact-empty', !s || !isServerReady() ? '서버 응답 대기' : !s.device.online ? '수신 중단 · 기록 없음' : '가속도 수신 대기');
  setText('impact-number', max == null ? '—' : max.toFixed(2));
  const d = s?.device;
  let corner = '수신 없음';
  if (d?.incident) corner = d.incident.critical ? '충격 후 정지' : '충격 발생';
  else if (d && d.online && d.accel_valid) corner = d.protocol === 'legacy' ? '감시 제한 (legacy)' : '현재 기준 미만';
  setText('impact-corner', corner);
  setText('impact-foot-threshold', set ? `≥ ${impact.toFixed(1)} g` : '—');
  setText('impact-foot-session', d && isNum(d.session_peak_g) ? `${d.session_peak_g.toFixed(2)} g` : '—');
  const over = values.filter(v => v >= impact).length;
  setText('impact-chart-desc', values.length ? `최근 60초를 2초 구간 ${BINS}개로 나눈 최대 가속도. 최대 ${max.toFixed(2)} g, 충격 기준 ${impact.toFixed(1)} g, 기준 이상 구간 ${over}개.` : '최근 60초 가속도 기록 없음.');
}

const SEMI = { cx: 150, cy: 148, r: 110 };
function buildMotionGauge(impact) {
  const root = $('motion-gauge');
  const keep = [...root.querySelectorAll('title,desc')];
  root.replaceChildren(...keep);
  const { cx, cy, r } = SEMI;
  const ang = g => 180 + 180 * clamp(g / impact, 0, 1);
  const ticks = svg('g', { class: 'g-ticks' }, root);
  const major = impact <= 8 ? 1 : 2, minor = major / 2;
  for (let g = 0; g <= impact + 1e-9; g += minor) {
    const isMajor = Math.abs(g / major - Math.round(g / major)) < 1e-6;
    const [x1, y1] = polar(cx, cy, r + 18, ang(g)), [x2, y2] = polar(cx, cy, r + (isMajor ? 28 : 23), ang(g));
    svg('line', { class: 'g-tick' + (isMajor ? ' major' : ''), x1, y1, x2, y2 }, ticks);
  }
  const [gx, gy] = polar(cx, cy, r + 32, ang(1));
  if (impact > 1.2) svg('text', { class: 'g-label', x: gx, y: gy, 'text-anchor': 'end' }, ticks).textContent = '1 g';
  svg('text', { class: 'g-label', x: cx - r, y: cy + 20, 'text-anchor': 'middle' }, ticks).textContent = '0';
  svg('text', { class: 'g-label', x: cx + r, y: cy + 20, 'text-anchor': 'middle' }, ticks).textContent = `${trimNum(impact)} g`;
  svg('path', { class: 'g-track', d: arcPath(cx, cy, r, 180, 360), 'stroke-width': 28, pathLength: 1, 'stroke-dasharray': 1 }, root);
  const value = svg('path', { class: 'g-value', d: '', 'stroke-width': 28, pathLength: 1, 'stroke-dasharray': 1 }, root);
  const needle = svg('line', { class: 'g-needle', x1: cx, y1: cy, x2: cx, y2: cy, visibility: 'hidden' }, root);
  charts.motion = { impact, value, needle, ang };
}
function renderMotion(s) {
  const set = s?.settings, d = s?.device;
  const impact = set ? set.impact_g : 4;
  if (!charts.motion || charts.motion.impact !== impact) buildMotionGauge(impact);
  const g = charts.motion, { cx, cy, r } = SEMI;
  const total = d && d.online && d.accel_valid && isNum(d.total_g) ? d.total_g : null;
  if (total == null) {
    setAttr(g.value, 'd', '');
    setAttr(g.needle, 'visibility', 'hidden');
  } else {
    const a = g.ang(total);
    setAttr(g.value, 'd', arcPath(cx, cy, r, 180, Math.max(a, 180.6)));
    const [x1, y1] = polar(cx, cy, r - 40, a), [x2, y2] = polar(cx, cy, r - 16, a);
    setAttr(g.needle, 'x1', x1.toFixed(2)); setAttr(g.needle, 'y1', y1.toFixed(2));
    setAttr(g.needle, 'x2', x2.toFixed(2)); setAttr(g.needle, 'y2', y2.toFixed(2));
    setAttr(g.needle, 'visibility', 'visible');
  }
  setText('motion-number', total == null ? '—' : total.toFixed(2));
  setText('motion-corner', d && d.online ? MOVE[d.movement] || '판정 불가' : '수신 없음');
  setText('motion-scale-max', `${impact.toFixed(1)} g`);
  setText('motion-peak', d && d.accel_valid && isNum(d.peak_g) ? `${d.peak_g.toFixed(2)} g` : '—');
  let quiet = '—';
  if (d?.incident) quiet = d.online && d.accel_valid && set ? `${Math.min(d.quiet_seconds, set.still_seconds).toFixed(1)} / ${trimNum(set.still_seconds)} s` : '측정 불가';
  else if (d && d.online) quiet = '사고 없음';
  setText('motion-quiet', quiet);
  setText('motion-gauge-desc', total == null ? '합성 가속도 측정값 없음.' : `합성 가속도 ${total.toFixed(2)} g (중력 포함, 속도 아님). 움직임 판정 ${MOVE[d.movement]}. 눈금 끝 ${impact.toFixed(1)} g.`);
}

// Minimal 60 s line trace (device page). Breaks the line at gaps.
function renderTrace(id, emptyId, s, key, scale, thresholds) {
  const root = $(id);
  if (!charts[id]) charts[id] = { plot: svg('g', { class: 'trace-plot' }, root), overlay: svg('g', {}, root) };
  const { plot, overlay } = charts[id];
  const W = chartWidth(root, 560), H = 160, top = 12, base = H - 8;
  setAttr(root, 'viewBox', `0 0 ${W} ${H}`);
  const now = serverNow(s);
  const points = liveHistory(s).filter(h => now - h.at < HISTORY_SPAN_MS && now - h.at >= -1000).map(h => ({ at: h.at, v: scale(h[key]) }));
  const valid = points.filter(p => isNum(p.v));
  const max = valid.length ? Math.max(...valid.map(p => p.v)) : null;
  const min = valid.length ? Math.min(...valid.map(p => p.v)) : null;
  const yTop = Math.max(...thresholds.map(t => t.value * 1.25), (max || 0) * 1.1, 1);
  const y = v => base - (clamp(v, 0, yTop) / yTop) * (base - top);
  overlay.replaceChildren();
  let left = 0;
  for (const t of thresholds) left = Math.max(left, thresholdPill(overlay, y(t.value), t.label, W));
  left += 14;
  const x = at => left + clamp(1 - (now - at) / HISTORY_SPAN_MS, 0, 1) * (W - 4 - left);
  let d = '', prev = null;
  for (const p of points) {
    if (!isNum(p.v)) { prev = null; continue; }
    d += (prev && p.at - prev.at <= 800 ? 'L' : 'M') + x(p.at).toFixed(1) + ' ' + y(p.v).toFixed(1);
    prev = p;
  }
  plot.replaceChildren();
  if (d) svg('path', { class: 't-line', d }, plot);
  root.append(overlay);
  $(emptyId).hidden = valid.length > 0;
  setText(emptyId, !s || !isServerReady() ? '서버 응답 대기' : !s.device.online ? '수신 중단 · 기록 없음' : key === 'distance_cm' ? '거리 수신 대기' : '가속도 수신 대기');
  return { min, max, count: valid.length };
}

/* ---------- dashboard: summary ---------- */
function renderSummary() {
  const sm = fleet?.summary || null;
  const reals = realEntries();
  const total = isNum(sm?.total) ? sm.total : rawEntries().length;
  const real = isNum(sm?.real) ? sm.real : reals.length;
  const fixedCount = isNum(sm?.fixed) ? sm.fixed : total - real;
  const online = !isServerReady() ? null : isNum(sm?.online) ? sm.online : reals.filter(e => e.device.online).length;
  const incidents = reals.filter(e => e.device.incident).length;
  const unack = reals.filter(e => e.device.incident && !e.device.incident.acknowledged).length;
  setText('sum-total', fleet ? String(total) : '—');
  setText('sum-real', fleet ? String(real) : '—');
  setText('sum-fixed', fleet ? String(fixedCount) : '—');
  setText('sum-online', online == null ? '—' : `${online} / ${real}`);
  setText('sum-incidents', fleet ? String(incidents) : '—');
  setText('sum-unack', fleet ? String(unack) : '—');
}

/* ---------- dashboard: list (24 tiles) ---------- */
function sortedEntries() { return rawEntries().slice().sort((a, b) => helmetNo(a.id) - helmetNo(b.id)); }
function buildList() {
  const list = $('helmet-list');
  const items = sortedEntries();
  const sig = items.map(e => e.id).join(',');
  if (sig === listSig) return;
  listSig = sig;
  const frag = document.createDocumentFragment();
  for (const e of items) {
    const li = el('li');
    const b = el('button', 'tile'); b.type = 'button'; b.dataset.id = e.id; b.setAttribute('aria-pressed', 'false');
    const head = el('span', 'tile-head');
    head.append(helmetIcon('ico-sm'), el('span', 'tile-id', e.id), el('i', 'tile-lamp'));
    const state = el('span', 'tile-state', '—');
    const meta = el('span', 'tile-meta');
    b.append(head, state, meta); li.append(b); frag.append(li);
  }
  list.replaceChildren(frag);
}
function updateTile(b, e) {
  setMapDeviceState(b, e);
  setAttr(b, 'aria-pressed', e.id === selectedId);
  const state = b.querySelector('.tile-state'), meta = b.querySelector('.tile-meta');
  const stateStr = stateText(e);
  if (state.textContent !== stateStr) state.textContent = stateStr;
  const metaStr = `${e.floor}층 ${e.zone}${e.source === 'real' ? ' · 실제' : ''}`;
  if (meta.textContent !== metaStr) meta.textContent = metaStr;
  const label = `${e.id} ${entryName(e)}, ${stateStr}, ${zoneText(e)}, ${SOURCE[e.source] || e.source}`;
  setAttr(b, 'aria-label', label);
}
function renderList() {
  $('list-empty').hidden = rawEntries().length > 0;
  setText('list-empty', serverPhase === 'down' ? '서버 응답 없음 · 목록을 받지 못했습니다' : '서버 응답 대기');
  buildList();
  for (const b of $('helmet-list').querySelectorAll('button.tile')) {
    const e = entryView(b.dataset.id);
    if (e) updateTile(b, e);
  }
}

/* ---------- dashboard: floor plan ---------- */
// ViewBox 1000 x 620. Server positions are percentages: x% * 10, y% * 6.2.
const X = p => +(p * 10).toFixed(1), Y = p => +(p * 6.2).toFixed(1);
const ROOMS = [['A', 6, 12, 40, 76], ['B', 55, 12, 94, 47], ['C', 55, 60, 94, 86]];
function planDoor(g, x0, y0, x1, y1, swing) {
  // Gap in the wall plus a quarter-circle swing (dx, dy = swing direction in viewBox units).
  svg('line', { class: 'p-gap', x1: X(x0), y1: Y(y0), x2: X(x1), y2: Y(y1) }, g);
  const len = Math.hypot(X(x1) - X(x0), Y(y1) - Y(y0));
  const hx = X(x0), hy = Y(y0);
  const ex = hx + swing[0] * len, ey = hy + swing[1] * len;
  svg('line', { class: 'p-door', x1: hx, y1: hy, x2: ex, y2: ey }, g);
  svg('path', { class: 'p-door-arc', d: `M${ex} ${ey}A${len} ${len} 0 0 ${swing[2]} ${X(x1)} ${Y(y1)}` }, g);
}
function buildFloorPlan(floor) {
  const root = $('floor-plan');
  root.replaceChildren();
  const g = svg('g', {}, root);
  svg('rect', { class: 'p-floor', x: X(3), y: Y(7), width: X(94), height: Y(86) }, g);
  // corridor centre lines (vertical between A and B/C, horizontal between B and C)
  svg('line', { class: 'p-center', x1: X(47.5), y1: Y(12), x2: X(47.5), y2: Y(76) }, g);
  svg('line', { class: 'p-center', x1: X(55), y1: Y(53.5), x2: X(94), y2: Y(53.5) }, g);
  for (const [key, x0, y0, x1, y1] of ROOMS) {
    svg('rect', { class: 'p-room', x: X(x0), y: Y(y0), width: X(x1 - x0), height: Y(y1 - y0) }, g);
    svg('text', { class: 'p-zone-key', x: X(x0) + 14, y: Y(y0) + 28 }, g).textContent = key;
    svg('text', { class: 'p-zone-name', x: X(x0) + 36, y: Y(y0) + 28 }, g).textContent = ZONE_NAMES[key];
  }
  // columns
  for (const [cx, cy] of [[12, 42], [34, 42], [12, 70], [34, 70], [47.5, 20], [47.5, 38], [72, 30], [72, 72]]) {
    svg('rect', { class: 'p-column', x: X(cx) - 5, y: Y(cy) - 5, width: 10, height: 10 }, g);
  }
  // elevator + stairs in the vertical corridor
  svg('rect', { class: 'p-core', x: X(42.5), y: Y(60), width: X(10), height: Y(12) }, g);
  svg('text', { class: 'p-note', x: X(47.5), y: Y(66) + 4, 'text-anchor': 'middle' }, g).textContent = 'EV';
  svg('rect', { class: 'p-core', x: X(42.5), y: Y(77), width: X(10), height: Y(14) }, g);
  for (let i = 1; i < 7; i++) svg('line', { class: 'p-step', x1: X(42.5), y1: Y(77 + i * 2), x2: X(52.5), y2: Y(77 + i * 2) }, g);
  svg('text', { class: 'p-note', x: X(47.5), y: Y(94.5) + 1, 'text-anchor': 'middle' }, g).textContent = '계단';
  // doors: A right wall, B left wall, C left wall; ground-floor entrance on the outer bottom wall
  planDoor(g, 40, 60, 40, 66, [1, 0, 1]);
  planDoor(g, 55, 36, 55, 42, [-1, 0, 0]);
  planDoor(g, 55, 68, 55, 74, [-1, 0, 0]);
  if (floor === 1) {
    planDoor(g, 60, 93, 66, 93, [0, -1, 1]);
    svg('text', { class: 'p-note', x: X(63), y: Y(97.5), 'text-anchor': 'middle' }, g).textContent = '출입구';
  } else {
    for (const wx of [60, 70, 80]) svg('line', { class: 'p-window', x1: X(wx), y1: Y(93), x2: X(wx + 5), y2: Y(93) }, g);
  }
  for (const wx of [10, 20, 30]) svg('line', { class: 'p-window', x1: X(wx), y1: Y(7), x2: X(wx + 5), y2: Y(7) }, g);
  svg('rect', { class: 'p-wall-outer', x: X(3), y: Y(7), width: X(94), height: Y(86) }, g);
  svg('text', { class: 'p-floor-tag', x: X(3), y: Y(4.5) }, g).textContent = `${floor}F`;
  svg('text', { class: 'p-note', x: X(97), y: Y(4.5), 'text-anchor': 'end' }, g).textContent = '축척 없음';
}
function renderMap() {
  if (builtFloor !== activeFloor) { buildFloorPlan(activeFloor); builtFloor = activeFloor; }
  for (const tab of $('floor-tabs').querySelectorAll('[role="tab"]')) {
    const on = Number(tab.dataset.floor) === activeFloor;
    setAttr(tab, 'aria-selected', on);
    setAttr(tab, 'tabindex', on ? '0' : '-1');
  }
  setAttr($('map-panel'), 'aria-labelledby', 'floor-tab-' + activeFloor);
  const items = sortedEntries().filter(e => e.floor === activeFloor);
  setText('map-floor-label', `${activeFloor}층 · ${items.length}대 · 수동 배치`);
  const box = $('map-markers');
  const sig = activeFloor + ':' + items.map(e => e.id).join(',');
  if (sig !== markerSig) {
    markerSig = sig;
    const frag = document.createDocumentFragment();
    for (const e of items) {
      const b = el('button', 'marker'); b.type = 'button'; b.dataset.id = e.id; b.setAttribute('aria-pressed', 'false');
      const body = el('span', 'marker-body'); body.append(helmetIcon(''));
      const no = el('span', 'marker-no', padNo(e.id));
      const src = el('span', 'marker-src', e.source === 'fixed' ? '고정' : '실제');
      const tag = el('span', 'marker-tag'); tag.hidden = true;
      b.append(body, no, src, tag); frag.append(b);
    }
    box.replaceChildren(frag);
  }
  for (const b of box.querySelectorAll('button.marker')) {
    const e = entryView(b.dataset.id);
    if (!e) continue;
    const px = clamp(isNum(e.position?.x) ? e.position.x : 50, 2, 98), py = clamp(isNum(e.position?.y) ? e.position.y : 50, 2, 98);
    const left = px + '%', top = py + '%';
    if (b.style.left !== left) b.style.left = left;
    if (b.style.top !== top) b.style.top = top;
    setMapDeviceState(b, e);
    const selected = e.id === selectedId;
    setAttr(b, 'aria-pressed', selected);
    const stateStr = stateText(e);
    setAttr(b, 'aria-label', `${e.id} ${entryName(e)}, ${stateStr}, ${zoneText(e)}, ${SOURCE[e.source] || e.source}`);
    const tag = b.querySelector('.marker-tag');
    const inc = e.source === 'real' ? e.device.incident : null;
    const show = selected && !!inc;
    if (tag.hidden === show) tag.hidden = !show;
    if (show) {
      const text = incidentShort(inc);
      if (tag.textContent !== text) tag.textContent = text;
      tag.classList.toggle('left', px > 70);
    }
  }
}

/* ---------- dashboard: incident queue + selected panel + recent ---------- */
function renderQueue() {
  const items = realEntries().map(viewEntry).filter(e => e.device.incident)
    .sort((a, b) => (a.device.incident.danger_event?.id ?? Infinity) - (b.device.incident.danger_event?.id ?? Infinity)
      || Number(a.device.incident.acknowledged) - Number(b.device.incident.acknowledged) || helmetNo(a.id) - helmetNo(b.id));
  const unack = items.filter(e => !e.device.incident.acknowledged).length;
  setText('queue-count', fleet ? `${unack} 미확인 · ${items.length} 진행 중` : '—');
  setText('jump-queue', items.length ? `긴급 알림 ${items.length}건` : '긴급 알림');
  $('queue-empty').hidden = items.length > 0;
  setText('queue-empty', fleet ? '유지 중인 사고가 없습니다.' : '서버 응답 대기');
  const sig = items.map(e => `${e.id}:${e.device.incident.id}:${incidentShort(e.device.incident)}:${e.id === selectedId}`).join(',') + '|' + serverPhase;
  if (sig === queueSig) return;
  queueSig = sig;
  const frag = document.createDocumentFragment();
  for (const e of items) {
    const inc = e.device.incident;
    const li = el('li');
    const b = el('button', 'queue-item'); b.type = 'button'; b.dataset.select = e.id; b.setAttribute('aria-pressed', String(e.id === selectedId));
    if (inc.danger_event) b.dataset.danger = e.id;
    setAttr(b, 'data-level', incidentLevel(inc));
    const main = el('span', 'queue-main');
    main.append(el('span', 'queue-id', `${e.id} · ${entryName(e)}`), el('span', 'queue-text', incidentShort(inc)));
    const meta = el('span', 'queue-meta', `${e.floor}층 ${e.zone} · ${timeOnly(inc.danger_event?.created_at || inc.created_at)}`);
    b.append(el('i', 'queue-lamp'), main, meta);
    li.append(b); frag.append(li);
  }
  $('alert-queue').replaceChildren(frag);
}
function renderSelected() {
  const e = entryView(selectedId);
  const note = $('sel-note');
  if (!e) {
    setText('sel-title', selectedId); setText('sel-source', '—');
    for (const id of ['sel-state', 'sel-zone', 'sel-link', 'sel-last', 'sel-incident']) setText(id, '—');
    note.hidden = false; note.textContent = serverPhase === 'down' ? '서버 응답이 없어 장치 목록을 받지 못했습니다.' : '서버 응답 대기';
    $('sel-detail-link').hidden = true; $('sel-settings-link').hidden = true;
    setText('cctv-camera', '—'); setText('cctv-meta', '—');
    return;
  }
  const real = e.source === 'real', d = e.device;
  setText('sel-title', `${e.id} · ${entryName(e)}`);
  setText('sel-source', SOURCE[e.source] || e.source);
  setText('sel-state', stateText(e));
  setText('sel-zone', zoneText(e));
  setText('sel-link', linkText(e));
  setText('sel-last', real ? ageText(d) : '없음 · 센서 없음');
  let incident = '—';
  if (real && d.incident) incident = incidentShort(d.incident) + ' · ' + timeOnly(d.incident.created_at);
  else if (real && !isServerReady()) incident = '없음 (마지막 수신 기준)';
  else if (real && d.online && d.accel_valid) incident = '없음';
  else if (real) incident = '없음 · 가속도 미수신으로 감시 불가';
  else incident = '없음 · 고정 표시';
  setText('sel-incident', incident);
  note.hidden = real;
  if (!real) note.textContent = '시연 고정 항목입니다. 센서 값 · 기록 · 조작이 없으며 실제 수신 수에 포함되지 않습니다.';
  const detail = $('sel-detail-link'), settings = $('sel-settings-link');
  detail.hidden = false; setAttr(detail, 'href', '#/devices/' + e.id); detail.textContent = real ? '장치 상세' : '고정 항목 정보';
  settings.hidden = !real;
  setText('cctv-camera', e.camera_id || '—');
  setText('cctv-meta', `${e.floor}층 ${e.zone} 구역`);
}
function renderRecent() {
  const events = (fleet?.events || []).slice(0, 5);
  const sig = events.map(e => e.id + ':' + e.acknowledged_at).join(',');
  if (sig === recentSig) return;
  recentSig = sig;
  $('recent-empty').hidden = events.length > 0;
  setText('recent-empty', fleet ? '기록된 이벤트가 없습니다.' : '서버 응답 대기');
  const frag = document.createDocumentFragment();
  for (const e of events) {
    const li = el('li'), a = el('a');
    a.href = '#/events/' + e.id;
    const glyph = el('span', 'sev-glyph ' + e.severity); glyph.setAttribute('aria-hidden', 'true');
    const title = el('span', 'ev-title', `${e.device_id || DEFAULT_ID} · ${e.title}`);
    title.append(el('span', 'sr-only', ` (${SEVERITY[e.severity] || '정보'})`));
    const time = el('time', 'ev-time', timeOnly(e.created_at)); time.dateTime = e.created_at;
    a.append(glyph, title, time); li.append(a); frag.append(li);
  }
  $('recent-list').replaceChildren(frag);
}
function renderDashboard() {
  renderSummary();
  $('list-panel').hidden = dashMode !== 'list';
  $('map-panel').hidden = dashMode !== 'map';
  $('floor-tabs').hidden = dashMode !== 'map';
  setAttr($('mode-list'), 'aria-pressed', dashMode === 'list');
  setAttr($('mode-map'), 'aria-pressed', dashMode === 'map');
  if (dashMode === 'list') renderList(); else renderMap();
  renderQueue();
  renderSelected();
  renderRecent();
}

/* ---------- device detail ---------- */
function renderDeviceReal(s) {
  renderWear(s); renderImpact(s); renderMotion(s);
  const d = s?.device, set = s?.settings;
  if (!d || !set) {
    for (const id of ['d-wear', 'd-distance', 'd-distance-status', 'd-impact', 'd-peak', 'd-session-peak', 'd-movement', 'd-total', 'd-axes', 'd-quiet', 'd-port', 'd-conn', 'd-last', 'd-protocol', 'd-health', 'd-saturated', 'd-gap', 'd-zone', 'd-camera', 'trace-dist-range', 'trace-acc-range']) setText(id, '—');
    setText('d-online', serverPhase === 'down' ? '서버 응답 없음' : '서버 응답 대기');
    $('d-protocol-note').hidden = true;
    renderTrace('trace-distance', 'trace-distance-empty', null, 'distance_cm', v => v, [{ value: 10, label: '착용' }]);
    renderTrace('trace-accel', 'trace-accel-empty', null, 'total_g', v => v, [{ value: 4, label: '충격' }]);
    return;
  }
  const online = d.online;
  setText('d-wear', online ? WEAR[d.wear] || '판정 불가' : '판정 불가 · 수신 없음');
  setText('d-distance', online && d.distance_valid && isNum(d.distance_mm) ? `${(d.distance_mm / 10).toFixed(1)} cm (${Math.round(d.distance_mm)} mm)` : '—');
  setText('d-distance-status', online && d.distance_status != null ? `${d.distance_status}${d.distance_status === 0 ? ' · 정상' : d.distance_status === 255 ? ' · 센서 API 오류' : ' · 측정 오류'}` : '—');
  setText('d-impact', d.incident ? (d.incident.critical ? '충격 후 움직임 없음' : '충격 발생') : online && d.accel_valid ? '기준 미만' : '감시 불가 · 가속도 없음');
  setText('d-peak', online && d.accel_valid ? `${fixed(d.peak_g, 2)} g` : '—');
  setText('d-session-peak', isServerReady() && isNum(d.session_peak_g) ? `${d.session_peak_g.toFixed(2)} g` : '—');
  setText('d-movement', online ? MOVE[d.movement] || '판정 불가' : '판정 불가');
  setText('d-total', online && d.accel_valid ? `${fixed(d.total_g, 3)} g` : '—');
  setText('d-axes', online && d.accel_valid ? `${fixed(d.ax_g, 3)} / ${fixed(d.ay_g, 3)} / ${fixed(d.az_g, 3)} g` : '—');
  setText('d-quiet', d.incident ? (online && d.accel_valid ? `${Math.min(d.quiet_seconds, set.still_seconds).toFixed(1)} / ${trimNum(set.still_seconds)} 초` : '측정 불가') : '사고 없음');
  setText('d-online', !isServerReady() ? '서버 응답 없음' : online ? '수신 중' : '수신 없음');
  setText('d-port', s.connection?.port || '—');
  setText('d-conn', s.connection ? `${LINK[s.connection.state] || s.connection.state} · ${s.connection.message || ''}` : '—');
  setText('d-last', ageText(d));
  setText('d-protocol', !online || !d.protocol ? '—' : d.protocol === 'legacy' ? '기본 텍스트 (legacy) · 충격 감시 제한' : 'JSON v1');
  $('d-protocol-note').hidden = !(online && d.protocol === 'legacy');
  setText('d-health', sensorHealth(d));
  const json = online && d.protocol === 'json';
  setText('d-saturated', !online ? '—' : !json ? '정보 없음 (legacy)' : d.saturated ? '도달 · 실제 값은 더 클 수 있음' : '아니오');
  setText('d-gap', !online ? '—' : !json ? '정보 없음 (legacy)' : d.accel_gap ? '공백 있음 · 정지 시간 초기화' : '없음');
  setText('d-zone', `${zoneText(s)} · 수동 배치`);
  setText('d-camera', `${s.camera_id || '—'} · ${fleet?.cameras?.[s.camera_id] ? '영상 주소 등록' : '영상 미연결'}`);
  const dist = renderTrace('trace-distance', 'trace-distance-empty', s, 'distance_cm', v => v, [
    { value: set.wear_on_max_mm / 10, label: `착용 ${cmText(set.wear_on_max_mm)} cm` },
    { value: set.wear_off_min_mm / 10, label: `미착용 ${cmText(set.wear_off_min_mm)} cm` }]);
  setText('trace-dist-range', dist.count ? `${dist.min.toFixed(1)}–${dist.max.toFixed(1)} cm` : '—');
  setText('trace-dist-desc', dist.count ? `최근 60초 내부 거리 ${dist.min.toFixed(1)}–${dist.max.toFixed(1)} cm. 착용 상한 ${cmText(set.wear_on_max_mm)} cm, 미착용 하한 ${cmText(set.wear_off_min_mm)} cm.` : '최근 60초 거리 기록 없음.');
  const acc = renderTrace('trace-accel', 'trace-accel-empty', s, 'total_g', v => v, [{ value: set.impact_g, label: `충격 ${set.impact_g.toFixed(1)} g` }]);
  setText('trace-acc-range', acc.count ? `${acc.min.toFixed(2)}–${acc.max.toFixed(2)} g` : '—');
  setText('trace-acc-desc', acc.count ? `최근 60초 합성 가속도 ${acc.min.toFixed(2)}–${acc.max.toFixed(2)} g. 충격 기준 ${set.impact_g.toFixed(1)} g.` : '최근 60초 가속도 기록 없음.');
}
function renderDevice() {
  const id = route.id;
  const e = entryView(id);
  const chooser = $('device-chooser');
  const chooserValue = REAL_IDS.includes(id) ? id : ctxId;
  if (chooser.value !== chooserValue) chooser.value = chooserValue;
  setText('device-id', id);
  const isFixed = !!e && e.source === 'fixed';
  $('device-fixed').hidden = !isFixed;
  $('device-real').hidden = isFixed;
  if (isFixed) {
    setText('device-title', entryName(e));
    setText('device-lede', '시연용 고정 항목 · 실제 센서 없음');
    setText('fx-state', '착용 · 시연 고정');
    setText('fx-zone', zoneText(e));
    setText('fx-camera', `${e.camera_id || '—'} · 영상 미연결`);
    return;
  }
  setText('device-title', e ? entryName(e) : id);
  setText('device-lede', e ? `ESP32 · HELMET-${id.slice(2)} · ${zoneText(e)} · 수동 배치` : (serverPhase === 'down' ? '서버 응답 없음' : '서버 응답 대기'));
  renderDeviceReal(e);
}

/* ---------- events ---------- */
function eventMatches(e, query, device, severity, ack) {
  if (device !== 'all' && (e.device_id || DEFAULT_ID) !== device) return false;
  if (severity !== 'all' && e.severity !== severity) return false;
  if (ack === 'open' && (e.acknowledged_at || e.severity === 'info')) return false;
  if (ack === 'done' && !e.acknowledged_at) return false;
  if (!query) return true;
  const hay = [e.id, e.device_id, e.device_name, e.title, e.detail, KIND[e.kind] || e.kind, SEVERITY[e.severity]].join(' ').toLowerCase();
  return hay.includes(query);
}
function ackCell(e) {
  const cell = el('td');
  if (e.acknowledged_at) { cell.className = 'mono'; cell.textContent = '인지 ' + timeOnly(e.acknowledged_at); }
  else if (e.severity === 'info') { cell.className = 'mono'; cell.textContent = '—'; }
  else {
    const b = el('button', 'button ack-button', '인지');
    b.type = 'button'; b.dataset.eventId = e.id;
    b.setAttribute('aria-label', `${e.id}번 ${e.device_id || ''} ${e.title} 인지`);
    b.disabled = !isServerReady() || busy.has('event:' + e.id);
    cell.append(b);
  }
  return cell;
}
let incidentHistory = null;
function loadIncidentHistory() {
  if (!route.incidentId) return;
  const key = route.deviceId + '/' + route.incidentId;
  if (incidentHistory?.key === key && (incidentHistory.loading || Date.now() - incidentHistory.at < 3000)) return;
  const request = {key, at: Date.now(), loading: true, events: incidentHistory?.key === key ? incidentHistory.events : []};
  incidentHistory = request;
  fetch('/api/devices/' + route.deviceId + '/incidents/' + encodeURIComponent(route.incidentId) + '/events')
    .then(r => { if (!r.ok) throw new Error(); return r.json(); })
    .then(data => { request.events = data.events; })
    .catch(() => { request.error = true; })
    .finally(() => { request.loading = false; request.at = Date.now(); if (incidentHistory === request && route.incidentId) { eventsSig = ''; renderEvents(); } });
}
function renderEvents() {
  loadIncidentHistory();
  const scoped = !!route.incidentId;
  $('incident-history-context').hidden = !scoped;
  $('incident-history-all').hidden = !scoped;
  if (scoped) setText('incident-history-context', `${route.deviceId} · 사고 ${route.incidentId.slice(0,8)} · 해당 사고 기록 (최근 최대 1,000건)`);
  const all = scoped ? (incidentHistory?.events || []) : (fleet?.events || []);
  const query = $('event-search').value.trim().toLowerCase(), device = $('event-device-filter').value, severity = $('event-filter').value, ack = $('event-ack-filter').value;
  const list = all.filter(e => eventMatches(e, query, device, severity, ack));
  const sig = [query, device, severity, ack, isServerReady(), [...busy].join(), list.map(e => e.id + ':' + e.acknowledged_at).join(',')].join('|');
  if (sig === eventsSig) return;
  eventsSig = sig;
  setText('event-count', scoped ? (incidentHistory?.error ? '사고 이력을 불러오지 못했습니다. 다시 시도 중입니다.' : incidentHistory?.loading ? '사고 이력 불러오는 중' : `해당 사고 ${list.length}건 표시`) : fleet ? `최근 ${all.length}건 중 ${list.length}건 표시 · 실제 장치 합산 · 화면 100건, CSV 100,000건` : (serverPhase === 'down' ? '서버 응답 없음' : '서버 응답 대기'));
  $('events-empty').hidden = list.length > 0;
  setText('events-empty', all.length ? '조건에 맞는 이벤트가 없습니다.' : '기록된 이벤트가 없습니다.');
  const frag = document.createDocumentFragment();
  for (const e of list) {
    const row = el('tr');
    const id = el('td', 'mono', String(e.id));
    const time = el('td', 'mono', dateTime(e.created_at));
    const dev = el('td', 'mono'); const devLink = el('a', '', e.device_id || DEFAULT_ID); devLink.href = '#/devices/' + (e.device_id || DEFAULT_ID); dev.append(devLink);
    const sev = el('td'); const label = el('span', 'sev ' + e.severity);
    const glyph = el('i', 'sev-glyph ' + e.severity); glyph.setAttribute('aria-hidden', 'true');
    label.append(glyph, document.createTextNode(SEVERITY[e.severity] || '정보')); sev.append(label);
    const title = el('td'); const link = el('a', '', e.title); link.href = '#/events/' + e.id; title.append(link);
    if (e.detail) title.append(el('small', '', e.detail));
    const peak = el('td', 'num', isNum(e.peak_g) ? e.peak_g.toFixed(2) + ' g' : '—');
    row.append(id, time, dev, sev, title, peak, ackCell(e));
    frag.append(row);
  }
  $('events-body').replaceChildren(frag);
}
function loadEventDetail(id, recent) {
  if (!isServerReady()) return;
  const related = recent?.incident_id || (eventRequest?.id === id ? eventRequest.data?.incident_id : null);
  const responseIds = related ? (fleet?.events || []).filter(e => e.incident_id === related && RESPONSE_OPTIONS[e.kind])
    .map(e => e.id).join(',') : '';
  const key = [id, recent?.acknowledged_at, responseIds].join(':');
  if (eventRequest?.key === key) return;
  const pending = { id, key, data: eventRequest?.id === id ? eventRequest.data : null, error: '' };
  eventRequest = pending;
  fetch('/api/events/' + id).then(async response => {
    if (response.status === 404) throw new Error('이벤트 기록을 찾을 수 없습니다.');
    if (!response.ok) throw new Error('이벤트 기록을 불러오지 못했습니다.');
    pending.data = await response.json();
  }).catch(error => { pending.error = error.message; }).finally(() => {
    if (eventRequest === pending && route.view === 'event' && route.id === id) renderEventDetail();
  });
}

function renderEventDetail() {
  const id = route.id;
  const recent = (fleet?.events || []).find(item => item.id === id);
  loadEventDetail(id, recent);
  const request = eventRequest?.id === id ? eventRequest : null;
  const e = recent || request?.data;
  const fields = $('event-fields');
  const responses = request?.data?.responses || [];
  const responseList = $('event-response-list');
  const responseSig = responses.map(row => row.id).join(',');
  $('event-responses').hidden = !responses.length;
  if (responseList.dataset.sig !== responseSig) {
    responseList.dataset.sig = responseSig;
    responseList.replaceChildren(...responses.map(row => {
      const item = el('li');
      const time = el('time', 'mono-meta', dateTime(row.created_at));
      time.dateTime = row.created_at;
      const when = el('p');
      when.append(time);
      item.append(el('strong', '', row.title), when);
      if (row.detail) item.append(el('p', '', row.detail));
      return item;
    }));
  }
  $('event-missing').hidden = !!e || !request?.error;
  if (request?.error) setText('event-missing', request.error);
  setText('event-kicker', `이벤트 #${id}`);
  if (!e) {
    setText('event-title', `이벤트 #${id}`);
    setText('event-lede', request?.error || (isServerReady() ? '이벤트 기록 조회 중' : '서버 응답 대기'));
    delete fields.dataset.sig;
    fields.replaceChildren(); $('event-ack').hidden = true; setText('event-ack-text', '—'); $('event-device-link').hidden = true;
    return;
  }
  const deviceId = e.device_id || DEFAULT_ID;
  const owner = rawEntry(deviceId);
  setText('event-title', e.title);
  setText('event-lede', `${deviceId} ${e.device_name || entryName(owner)} · ${SEVERITY[e.severity] || '정보'} · ${dateTime(e.created_at)} · ${KIND[e.kind] || e.kind}`);
  const sig = JSON.stringify(e) + (owner?.device?.incident?.id || '');
  if (fields.dataset.sig !== sig) {
    fields.dataset.sig = sig;
    const current = owner?.device?.incident && e.incident_id === owner.device.incident.id;
    const rows = [
      ['번호', String(e.id)], ['장치', `${deviceId} · ${e.device_name || entryName(owner)}`], ['발생 시각', dateTime(e.created_at)], ['종류', `${KIND[e.kind] || e.kind} (${e.kind})`],
      ['등급', SEVERITY[e.severity] || e.severity], ['내용', e.title], ['상세', e.detail || '—'],
      ['최대 가속도', isNum(e.peak_g) ? e.peak_g.toFixed(2) + ' g' : '—'],
      ['사고 묶음', e.incident_id ? e.incident_id.slice(0, 8) + (current ? ' · 현재 유지 중인 사고' : '') : '—'],
      ['인지 시각', e.acknowledged_at ? dateTime(e.acknowledged_at) : '—']];
    fields.replaceChildren(...rows.map(([k, v]) => { const div = el('div'); div.append(el('dt', '', k), el('dd', '', v)); return div; }));
  }
  const needsAck = !e.acknowledged_at && e.severity !== 'info';
  $('event-ack').hidden = !needsAck;
  $('event-ack').disabled = !isServerReady() || busy.has('event:' + e.id);
  setText('event-ack-text', e.acknowledged_at ? `${dateTime(e.acknowledged_at)}에 인지했습니다.` : e.severity === 'info' ? '정보 이벤트는 인지가 필요 없습니다.' : '아직 인지하지 않았습니다.');
  const link = $('event-device-link'); link.hidden = false; setAttr(link, 'href', '#/devices/' + deviceId); link.textContent = `${deviceId} 장치 상세`;
}

/* ---------- settings form (bound to settingsId) ---------- */
const FIELDS = ['helmet_name', 'wear_min_mm', 'wear_on_max_mm', 'wear_off_min_mm', 'wear_confirm_seconds', 'impact_g', 'still_delta_g', 'still_seconds', 'settle_seconds', 'stale_seconds'];
const LIMITS = { wear_min_mm: [1, 500], wear_on_max_mm: [2, 1500], wear_off_min_mm: [3, 2000], wear_confirm_seconds: [0.2, 5], impact_g: [1.5, 16], still_delta_g: [0.01, 1], still_seconds: [3, 120], settle_seconds: [0.5, 10], stale_seconds: [1, 10] };
const FIELD_LABEL = { helmet_name: '안전모 이름', wear_min_mm: '유효 최소 거리', wear_on_max_mm: '착용 거리 상한', wear_off_min_mm: '미착용 거리 하한', wear_confirm_seconds: '상태 확인 시간', impact_g: '충격 기준', still_delta_g: '정지 변화량 상한', still_seconds: '정지 지속 시간', settle_seconds: '충격 직후 제외', stale_seconds: '수신 끊김 기준' };
const field = key => $('s-' + key);
const toDisplay = (key, v) => key === 'helmet_name' ? String(v ?? '') : key.endsWith('_mm') ? trimNum(v / 10) : trimNum(v);
const settingsEntry = () => { const e = rawEntry(settingsId); return e && e.source === 'real' && e.settings ? e : null; };

function fillForm(settings) {
  for (const key of FIELDS) { field(key).value = toDisplay(key, settings[key]); field(key).removeAttribute('aria-invalid'); }
  $('settings-error').hidden = true;
}
function readForm() {
  const values = {}, errors = [];
  for (const key of FIELDS) {
    const node = field(key), raw = node.value.trim();
    node.removeAttribute('aria-invalid');
    if (key === 'helmet_name') {
      if (raw.length < 1 || raw.length > 30) errors.push([key, '안전모 이름은 1~30자로 입력하세요.']);
      values[key] = raw; continue;
    }
    const num = raw === '' ? NaN : Number(raw);
    const mm = key.endsWith('_mm');
    const [lo, hi] = LIMITS[key];
    if (!Number.isFinite(num)) { errors.push([key, `${FIELD_LABEL[key]}: 숫자를 입력하세요.`]); continue; }
    const value = mm ? Math.round(num * 1000) / 100 : num; // cm -> mm (0.01 mm precision)
    values[key] = value;
    if (value < lo || value > hi) errors.push([key, `${FIELD_LABEL[key]}: ${mm ? trimNum(lo / 10) : lo}~${mm ? trimNum(hi / 10) : hi} ${mm ? 'cm' : key.endsWith('_g') ? 'g' : '초'} 범위로 입력하세요.`]);
  }
  if (isNum(values.wear_min_mm) && isNum(values.wear_on_max_mm) && isNum(values.wear_off_min_mm) && !(values.wear_min_mm < values.wear_on_max_mm && values.wear_on_max_mm < values.wear_off_min_mm)) {
    errors.push(['wear_on_max_mm', '거리 기준은 유효 최소 < 착용 상한 < 미착용 하한 순서여야 합니다.']);
  }
  return { values, errors };
}
function formDiffers() {
  const s = settingsEntry();
  if (!s) return false;
  return FIELDS.some(key => field(key).value.trim() !== toDisplay(key, s.settings[key]));
}
function renderSettingsForm() {
  const s = settingsEntry();
  const chooser = $('settings-device');
  if (chooser.value !== settingsId) chooser.value = settingsId;
  setText('criteria-device', settingsId);
  const note = $('settings-device-note');
  const pinned = settingsDirty && ctxId !== settingsId;
  note.hidden = !pinned;
  if (pinned) note.textContent = `${settingsId} 편집 중 · 저장하거나 되돌린 뒤 ${ctxId}(으)로 바꿀 수 있습니다`;
  if (s) {
    const sig = JSON.stringify(s.settings);
    if (sig !== settingsServerSig) {
      const changedUnderEdit = settingsDirty && settingsServerSig !== '';
      settingsServerSig = sig;
      // Never overwrite an operator's unsaved edits from the 250 ms stream.
      if (!settingsDirty) fillForm(s.settings);
      else if (changedUnderEdit) toast(`${settingsId}의 판정 기준이 서버에서 바뀌었습니다. 편집 중인 값은 유지합니다.`);
    }
  }
  $('settings-save').disabled = !isServerReady() || busy.has('settings:' + settingsId) || !s;
  $('settings-revert').disabled = !settingsDirty || !s;
  setText('settings-dirty', !s ? '—' : busy.has('settings:' + settingsId) ? '저장 중' : settingsDirty ? '저장 안 된 변경' : '저장된 값');
}
function fillSettingSpans(s) {
  setText('guide-device', ctxId);
  if (!s || !s.settings) { setText('criteria-summary', '—'); return; }
  const set = s.settings;
  for (const node of document.querySelectorAll('[data-setting]')) { const v = trimNum(set[node.dataset.setting]); if (node.textContent !== v) node.textContent = v; }
  for (const node of document.querySelectorAll('[data-setting-cm]')) { const v = cmText(set[node.dataset.settingCm]); if (node.textContent !== v) node.textContent = v; }
  setText('criteria-summary', `${ctxId} · 착용 ≤ ${cmText(set.wear_on_max_mm)} cm · 미착용 ≥ ${cmText(set.wear_off_min_mm)} cm · 충격 ≥ ${set.impact_g.toFixed(1)} g · 정지 ${trimNum(set.still_seconds)}초`);
}

/* ---------- render root ---------- */
function renderAll() {
  viewCache.clear();
  renderServer();
  renderNav();
  renderIncident();
  renderIncidentOthers();
  renderClearDialog();
  renderDanger();
  renderCamera($('selected-camera-screen'), route.view === 'dashboard' && !$('danger-dialog').open ? rawEntry(selectedId)?.camera_id : null);
  renderConnection(entryView(settingsId));
  renderSettingsForm();
  fillSettingSpans(entryView(ctxId));
  switch (route.view) {
    case 'dashboard': renderDashboard(); break;
    case 'device': renderDevice(); break;
    case 'events': renderEvents(); break;
    case 'event': renderEventDetail(); break;
    default: break;
  }
}
// A new incident (new incident id on a real unit) selects that unit and its floor once, on the dashboard only.
// Escalation of the same incident (impact -> critical) is announced but never re-selects.
function detectIncidents(hadFleet) {
  for (const e of realEntries()) {
    const inc = e.device.incident;
    const key = inc ? `${inc.id}:${inc.critical}` : '';
    const seen = incidentSeen.get(e.id);
    if (key === seen) continue;
    incidentSeen.set(e.id, key);
    if (!inc || !hadFleet || seen === undefined) continue;
    const sameIncident = seen && seen.split(':')[0] === inc.id;
    // Auto-selection is frozen while the clear dialog is open so its pinned target and focus stay put.
    if (!sameIncident && route.view === 'dashboard' && !$('clear-dialog').open) setSelected(e.id, { render: false });
    else if (e.id !== bannerTarget()) $('incident-live').textContent = `${e.id} ${e.device.name}. ${inc.critical ? '충격 후 움직임 없음' : '충격 발생'}. 미확인.`;
  }
}
function onSnapshot(state) {
  if (!state || !Array.isArray(state.devices)) return;
  const hadFleet = fleet !== null;
  fleet = state;
  lastMessageAt = Date.now();
  serverPhase = 'ok';
  if (!rawEntry(selectedId)) selectedId = rawEntry(DEFAULT_ID) ? DEFAULT_ID : (state.devices[0]?.id || DEFAULT_ID);
  if (!isRealId(ctxId)) { const first = realEntries()[0]; if (first) { ctxId = first.id; if (!settingsDirty) bindSettings(first.id); } }
  detectIncidents(hadFleet);
  renderAll();
}

/* ---------- routing ---------- */
const TITLES = { dashboard: '현장 관제', events: '이벤트 기록', event: '이벤트 상세', settings: '연결 · 판정 기준', guide: '운영 안내', notfound: '없는 화면' };
const NAV_FOR = { dashboard: 'dashboard', device: 'device', events: 'events', event: 'events', settings: 'settings', guide: 'guide' };
function parseRoute() {
  let hash;
  try { hash = decodeURIComponent(location.hash.replace(/^#/, '')); } catch { hash = location.hash.replace(/^#/, ''); }
  if (!hash || hash === '/') return { view: 'dashboard', redirect: '#/dashboard' };
  const parts = hash.split('/').filter(Boolean);
  if (parts.length === 3 && parts[0] === 'incidents' && REAL_IDS.includes(parts[1]) && /^[a-zA-Z0-9_-]{1,128}$/.test(parts[2])) return { view: 'events', deviceId: parts[1], incidentId: parts[2] };
  const [head, arg] = parts;
  if (parts.length === 1 && head === 'dashboard') return { view: 'dashboard' };
  if (head === 'devices' && parts.length === 1) return { view: 'device', id: ctxId, redirect: '#/devices/' + ctxId };
  if (head === 'devices' && parts.length === 2) {
    const id = String(arg).toUpperCase();
    if (FLEET_ID.test(id)) return id === arg ? { view: 'device', id } : { view: 'device', id, redirect: '#/devices/' + id };
    return { view: 'notfound', reason: `등록되지 않은 장치입니다(${arg}). 이 관제는 H-001부터 H-024까지 24대를 다룹니다.` };
  }
  if (parts.length === 1 && head === 'events') return { view: 'events' };
  if (head === 'events' && parts.length === 2 && /^\d{1,12}$/.test(arg)) return { view: 'event', id: Number(arg) };
  if (parts.length === 1 && head === 'settings') return { view: 'settings' };
  if (parts.length === 1 && head === 'guide') return { view: 'guide' };
  return { view: 'notfound', reason: '주소를 확인하세요. 사용 가능한 화면: 현장 관제, 장치 상세, 이벤트 기록, 연결 · 판정 기준, 운영 안내.' };
}
function applyRoute(moveFocus) {
  const next = parseRoute();
  if (next.redirect) history.replaceState(null, '', next.redirect);
  if (route?.incidentId && next.view === 'events' && !next.incidentId) {
    $('event-search').value = '';
    $('event-device-filter').value = 'all';
    $('event-filter').value = 'all';
    $('event-ack-filter').value = 'all';
  }
  route = next;
  if (route.incidentId) {
    $('event-search').value = '';
    $('event-device-filter').value = route.deviceId;
    $('event-filter').value = 'all';
    $('event-ack-filter').value = 'all';
  }
  eventRequest = null;
  if (route.view === 'device') setSelected(route.id, { render: false });
  for (const v of document.querySelectorAll('[data-view]')) v.hidden = v.dataset.view !== route.view;
  for (const a of document.querySelectorAll('[data-nav]')) {
    if (a.dataset.nav === NAV_FOR[route.view]) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  }
  document.title = `${route.view === 'event' ? `이벤트 #${route.id}` : route.view === 'device' ? `${route.id} 상세` : TITLES[route.view]} · SafeOn`;
  if (route.view === 'notfound') setText('nf-text', route.reason);
  setMenu(false, false);
  eventsSig = ''; recentSig = ''; queueSig = ''; markerSig = '';
  renderAll();
  if (moveFocus && !$('danger-dialog').open) {
    window.scrollTo(0, 0);
    document.querySelector(`[data-view="${route.view}"] h1`)?.focus({ preventScroll: true });
  }
}

/* ---------- menu (disclosure) ---------- */
const menuButton = $('menu-toggle'), menu = $('site-menu');
function setMenu(open, returnFocus) {
  menu.hidden = !open;
  menuButton.setAttribute('aria-expanded', String(open));
  setText('menu-toggle-label', open ? '메뉴 닫기' : '메뉴 열기');
  if (!open && returnFocus) menuButton.focus();
}
menuButton.addEventListener('click', () => setMenu(menu.hidden, false));
menu.addEventListener('click', event => { if (event.target.closest('a')) setMenu(false, false); });
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !menu.hidden && !$('clear-dialog').open && !$('danger-dialog').open) { event.preventDefault(); setMenu(false, true); }
});
document.addEventListener('click', event => {
  if (!menu.hidden && !menu.contains(event.target) && !menuButton.contains(event.target)) setMenu(false, false);
});
document.addEventListener('focusin', event => {
  if (!menu.hidden && !menu.contains(event.target) && !menuButton.contains(event.target)) setMenu(false, false);
});
$('skip-link').addEventListener('click', event => { event.preventDefault(); document.querySelector(`[data-view="${route.view}"] h1`)?.focus(); });

/* ---------- dashboard interactions ---------- */
function setMode(mode) {
  if (dashMode === mode) return;
  dashMode = mode;
  renderAll();
}
for (const [button, heading] of [['jump-queue', 'queue-title'], ['jump-recent', 'recent-title']]) {
  $(button).addEventListener('click', () => {
    $(heading).focus({ preventScroll: true });
    $(heading).scrollIntoView({ block: 'start' });
  });
}
$('mode-list').addEventListener('click', () => setMode('list'));
$('mode-map').addEventListener('click', () => setMode('map'));
function setFloor(floor, focusTab) {
  if (!FLOORS.includes(floor)) return;
  activeFloor = floor;
  renderAll();
  if (focusTab) $('floor-tab-' + floor).focus();
}
$('floor-tabs').addEventListener('click', event => {
  const tab = event.target.closest('[role="tab"]');
  if (tab) setFloor(Number(tab.dataset.floor), false);
});
$('floor-tabs').addEventListener('keydown', event => {
  const i = FLOORS.indexOf(activeFloor);
  let next = null;
  if (event.key === 'ArrowRight') next = FLOORS[(i + 1) % FLOORS.length];
  else if (event.key === 'ArrowLeft') next = FLOORS[(i - 1 + FLOORS.length) % FLOORS.length];
  else if (event.key === 'Home') next = FLOORS[0];
  else if (event.key === 'End') next = FLOORS[FLOORS.length - 1];
  if (next != null) { event.preventDefault(); setFloor(next, true); }
});
$('helmet-list').addEventListener('click', event => {
  const b = event.target.closest('button.tile');
  if (b) setSelected(b.dataset.id);
});
$('map-markers').addEventListener('click', event => {
  const b = event.target.closest('button.marker');
  if (b) setSelected(b.dataset.id);
});
// Keyboard focus on a marker also links it to the right-hand panel.
$('map-markers').addEventListener('focusin', event => {
  const b = event.target.closest('button.marker');
  if (b && b.dataset.id !== selectedId) setSelected(b.dataset.id);
});
document.addEventListener('click', event => {
  const b = event.target.closest('button[data-select]');
  if (b) setSelected(b.dataset.select);
});

/* ---------- actions ---------- */
$('refresh-ports').addEventListener('click', refreshPorts);
$('port').addEventListener('change', () => renderConnection(entryView(settingsId)));
$('connect').addEventListener('click', () => {
  const id = settingsId;
  mutate('connect:' + id, async () => {
    try {
      const entry = rawEntry(id);
      const active = ACTIVE_LINK.includes(entry?.connection?.state);
      if (!active && !$('port').value) throw new Error('COM 포트를 선택하세요.');
      await deviceApi(id, active ? 'disconnect' : 'connect', active ? {} : { port: $('port').value });
    } catch (error) { toast(error.message, true); }
  });
});
$('ack-incident').addEventListener('click', () => {
  const id = bannerId; // the unit shown in the banner, never the settings-bound unit
  if (!id || $('ack-incident').disabled) return;
  mutate('ack:' + id, async () => {
    try { await deviceApi(id, 'incident/ack', {}); toast(`${id} 사고를 인지했습니다. 사고 상태는 해제 전까지 유지됩니다.`); }
    catch (error) { toast(error.message, true); }
  });
});
function openClearFor(id) {
  if (!id || clearBlockReason(entryView(id))) return;
  clearTarget = id; // pinned until the dialog closes
  setText('clear-device', clearTarget);
  const box = $('clear-error');
  $('clear-check').checked = false; box.hidden = true; box.textContent = ''; delete box.dataset.block; $('clear-confirm').disabled = true;
  $('clear-dialog').showModal();
}
$('clear-open').addEventListener('click', () => { if (!$('clear-open').disabled) openClearFor(bannerId); });
$('danger-warning-clear').addEventListener('click', () => {
  const entry = activeDanger();
  if (!entry || entry.device.incident.critical || $('danger-warning-clear').disabled) return;
  openClearFor(entry.id);
  $('danger-dialog').close();
});
$('clear-check').addEventListener('change', () => { $('clear-confirm').disabled = clearConfirmDisabled(entryView(clearTarget)); });
$('clear-cancel').addEventListener('click', () => $('clear-dialog').close());
$('clear-dialog').addEventListener('close', () => {
  clearTarget = null;
  if ($('incident-banner').hidden) document.querySelector(`[data-view="${route.view}"] h1`)?.focus({ preventScroll: true });
  else ($('clear-open').hidden ? $('incident-respond') : $('clear-open')).focus({ preventScroll: true });
  renderAll();
});
$('clear-confirm').addEventListener('click', () => {
  const id = clearTarget; // pinned unit, not ctx/settings
  // Busy and block guards are checked here, before mutate() sets the busy flag and re-renders.
  if (!id || busy.has('clear:' + id) || clearConfirmDisabled(entryView(id))) return;
  mutate('clear:' + id, async () => {
    try { await deviceApi(id, 'incident/clear', { confirm: true }); $('clear-dialog').close(); toast(`${id} 현장 확인 후 상황을 해제했습니다.`); }
    catch (error) { const box = $('clear-error'); box.textContent = error.message; box.hidden = false; delete box.dataset.block; }
  });
});

const dangerDialog = $('danger-dialog');
const responseForm = $('danger-response-form');
const responseReason = $('danger-response-reason');
const responseError = $('danger-response-error');

function closeResponseForm() {
  responseAction = null;
  responseForm.hidden = true;
  responseError.hidden = true;
  responseReason.value = '';
  responseReason.required = false;
}

function openDangerFor(id) {
  showDanger(rawEntry(id));
  renderAll();
}

$('incident-respond').addEventListener('click', () => openDangerFor(bannerId));
$('alert-queue').addEventListener('click', event => {
  const item = event.target.closest('button[data-danger]');
  if (item) openDangerFor(item.dataset.danger);
});
$('danger-switch').addEventListener('click', () => {
  if (busy.has('response:' + dangerId)) return;
  const next = otherCritical(dangerId);
  if (!next) return;
  closeResponseForm();
  dangerId = next.device.incident.id;
  renderDangerContent(next);
  $('danger-title').focus();
});
$('danger-dismiss').addEventListener('click', () => dangerDialog.close());
dangerDialog.addEventListener('cancel', event => {
  if (busy.has('response:' + dangerId)) event.preventDefault();
});
dangerDialog.addEventListener('close', () => {
  dangerId = null;
  closeResponseForm();
  renderCamera($('danger-camera-screen'), null);
  renderAll();
});
for (const id of ['danger-device-link', 'danger-event-link']) {
  $(id).addEventListener('click', event => {
    if (busy.has('response:' + dangerId)) event.preventDefault();
    else dangerDialog.close();
  });
}
dangerDialog.addEventListener('click', event => {
  const button = event.target.closest('button[data-response]');
  const current = activeDanger();
  if (!button || button.disabled || !current?.device.incident.danger_event) return;
  closeResponseForm();
  responseAction = button.dataset.response;
  const option = RESPONSE_OPTIONS[responseAction];
  const warning = current.device.incident.danger_event;
  setText('danger-response-title', option.title);
  setText('danger-response-copy', responseAction === 'reported_119'
    ? `${zoneText(current)} · ${warning.title}. ${option.copy}` : option.copy);
  setText('danger-response-confirm', option.confirm);
  $('danger-reason-field').hidden = !option.reason;
  responseReason.required = !!option.reason;
  responseForm.hidden = false;
  (option.reason ? responseReason : $('danger-response-confirm')).focus();
});
$('danger-response-cancel').addEventListener('click', () => {
  const from = dangerDialog.querySelector(`[data-response="${responseAction}"]`);
  closeResponseForm();
  from?.focus();
});
responseForm.addEventListener('submit', event => {
  event.preventDefault();
  const current = activeDanger(), action = responseAction;
  if (!current?.device.incident.danger_event || !action || !isServerReady()) return;
  const incidentId = current.device.incident.id;
  const key = 'response:' + incidentId;
  const reason = responseReason.value.trim();
  if (RESPONSE_OPTIONS[action].reason && !reason) {
    responseError.textContent = '해결 사유를 입력하세요.';
    responseError.hidden = false;
    responseReason.focus();
    return;
  }
  mutate(key, async () => {
    responseError.hidden = true;
    try {
      const result = await deviceApi(current.id, 'incident/response', {
        event_id: current.device.incident.danger_event.id, action, reason, confirm: true,
      });
      if (RESPONSE_OPTIONS[action].reason) toast(result.response.title);
      if (dangerId !== incidentId) return;
      closeResponseForm();
      if (RESPONSE_OPTIONS[action].reason) {
        dangerDialog.close();
      } else {
        $('danger-title').focus();
      }
    } catch (error) {
      if (dangerId === incidentId) {
        responseError.textContent = error.message;
        responseError.hidden = false;
      } else toast(error.message, true);
    }
  });
});

async function ackEvent(id) {
  await mutate('event:' + id, async () => {
    try { await api(`/api/events/${encodeURIComponent(id)}/ack`, {}); }
    catch (error) { toast(error.message, true); }
  });
}
$('events-body').addEventListener('click', event => {
  const button = event.target.closest('button[data-event-id]');
  if (button && !button.disabled) ackEvent(Number(button.dataset.eventId));
});
$('event-ack').addEventListener('click', () => { if (route.view === 'event') ackEvent(route.id); });
for (const id of ['event-search', 'event-device-filter', 'event-filter', 'event-ack-filter']) $(id).addEventListener('input', () => renderEvents());
$('event-filters').addEventListener('submit', event => event.preventDefault());
$('event-filters').addEventListener('reset', () => setTimeout(() => {
  if (route.incidentId) location.hash = '#/events';
  else renderEvents();
}, 0));

$('device-chooser').addEventListener('change', () => {
  const id = $('device-chooser').value;
  if (REAL_IDS.includes(id)) location.hash = '#/devices/' + id;
});
$('settings-device').addEventListener('change', () => {
  const id = $('settings-device').value;
  if (id === settingsId) return;
  if (settingsDirty) {
    $('settings-device').value = settingsId;
    toast(`${settingsId}에 저장 안 된 변경이 있습니다. 저장하거나 되돌린 뒤 장치를 바꾸세요.`, true);
    return;
  }
  bindSettings(id);
  setSelected(id);
});

$('sound-toggle').addEventListener('click', async () => {
  try {
    if (!audioContext) audioContext = new AudioContext();
    await audioContext.resume();
    soundOn = !soundOn;
    $('sound-toggle').textContent = soundOn ? '경고음 켜짐 · 끄기' : '경고음 켜기';
    $('sound-toggle').setAttribute('aria-pressed', String(soundOn));
    if (soundOn) beep();
  } catch { toast('이 브라우저에서는 경고음을 사용할 수 없습니다.', true); }
});

const form = $('settings-form');
form.addEventListener('input', () => { settingsDirty = formDiffers(); renderSettingsForm(); });
$('settings-revert').addEventListener('click', () => {
  const s = settingsEntry();
  if (!s) return;
  fillForm(s.settings); settingsDirty = false;
  if (settingsId !== ctxId) bindSettings(ctxId);
  renderAll();
});
form.addEventListener('submit', event => {
  event.preventDefault();
  const id = settingsId;
  const { values, errors } = readForm();
  const box = $('settings-error');
  if (errors.length) {
    for (const [key] of errors) field(key).setAttribute('aria-invalid', 'true');
    box.textContent = errors.map(e => e[1]).join(' ');
    box.hidden = false;
    field(errors[0][0]).focus();
    return;
  }
  box.hidden = true;
  mutate('settings:' + id, async () => {
    try {
      await deviceApi(id, 'settings', values);
      settingsDirty = false;
      // The next snapshot carries the server-normalized values and refills the form.
      const s = settingsEntry();
      if (s && settingsId === id) fillForm(Object.assign({}, s.settings, values));
      toast(`${id} 판정 기준을 저장했습니다. 착용 · 정지 판정을 다시 시작합니다.`);
    } catch (error) { box.textContent = error.message; box.hidden = false; }
  });
});
window.addEventListener('beforeunload', event => { if (settingsDirty) { event.preventDefault(); event.returnValue = ''; } });

/* ---------- stream ---------- */
function openStream() {
  if (stream) stream.close();
  lastStreamOpen = Date.now();
  stream = new EventSource('/api/fleet/stream');
  stream.onmessage = event => {
    let state;
    try { state = JSON.parse(event.data); } catch (error) { console.error('스냅샷 해석 오류', error); return; }
    try { onSnapshot(state); } catch (error) { console.error('화면 갱신 오류', error); }
  };
  stream.onerror = () => {
    markServerDown();
    if (stream.readyState === EventSource.CLOSED) setTimeout(openStream, 3000);
  };
}
// Watchdog: a silent stream (hung server) counts as server down.
setInterval(() => {
  const now = Date.now();
  if (serverPhase === 'ok' && now - lastMessageAt > STREAM_TIMEOUT_MS) markServerDown();
  if (serverPhase === 'connecting' && now - bootAt > STREAM_TIMEOUT_MS + 1000) markServerDown();
  if (serverPhase === 'down' && now - lastStreamOpen > 8000) openStream();
  tickClock();
  checkBeep();
}, 1000);

let observedWidth = 0;
new ResizeObserver(entries => {
  const width = Math.round(entries[0].contentRect.width);
  if (width === observedWidth || resizeQueued) return;
  observedWidth = width;
  resizeQueued = true;
  requestAnimationFrame(() => { resizeQueued = false; renderAll(); });
}).observe(document.querySelector('main'));
window.addEventListener('hashchange', () => applyRoute(true));

tickClock();
applyRoute(false);
openStream();
fetch('/api/fleet', { cache: 'no-store' }).then(r => (r.ok ? r.json() : null)).then(state => { if (state && !fleet) onSnapshot(state); }).catch(() => {});
refreshPorts();
setInterval(refreshPorts, 5000);
