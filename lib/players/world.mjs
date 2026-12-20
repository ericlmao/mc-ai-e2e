// Pure world maths and parsing of the bot host's recipes (mc-ai-e2e run on a bot): angles, block
// faces, dialogs, sign text, wait conditions. No mineflayer here, so test/world.test.mjs covers it.

// ---- angles ------------------------------------------------------------------------------------
// Minecraft: yaw 0 faces south (+z), 90 west (-x), degrees, growing clockwise seen from above;
// pitch +90 looks down. mineflayer: yaw = PI - radians(MC yaw), pitch = -radians(MC pitch).
const wrap180 = (d) => { let v = ((d + 180) % 360 + 360) % 360 - 180; if (v === -180) v = 180; return v; };
const round1 = (v) => Math.round(v * 10) / 10 || 0;   // never -0

export function mcAngles(yawRad, pitchRad) {
  return { yaw: round1(wrap180((Math.PI - yawRad) * 180 / Math.PI)), pitch: round1(-pitchRad * 180 / Math.PI) };
}

export function mineflayerAngles(yawDeg, pitchDeg) {
  return { yaw: Math.PI - yawDeg * Math.PI / 180, pitch: -pitchDeg * Math.PI / 180 };
}

// Minecraft yaw/pitch (degrees) from an eye position to a target point, as the client's look does.
export function lookAngles(eye, target) {
  const dx = target.x - eye.x, dy = target.y - eye.y, dz = target.z - eye.z;
  return { yaw: wrap180(Math.atan2(-dx, dz) * 180 / Math.PI) || 0, pitch: -Math.atan2(dy, Math.hypot(dx, dz)) * 180 / Math.PI || 0 };
}

// ---- block faces -------------------------------------------------------------------------------
// Direction ids as the protocol numbers them (block_dig, block_place).
export const FACES = ['down', 'up', 'north', 'south', 'west', 'east'];
export const FACE_VECTORS = {
  down: [0, -1, 0], up: [0, 1, 0], north: [0, 0, -1], south: [0, 0, 1], west: [-1, 0, 0], east: [1, 0, 0],
};

export function faceId(face) {
  const i = FACES.indexOf(String(face).toLowerCase());
  if (i < 0) throw new Error(`face must be one of ${FACES.join(', ')}, not ${face}`);
  return i;
}

// The block that placing against face of block (x, y, z) fills.
export function placedPosition(x, y, z, face) {
  const [dx, dy, dz] = FACE_VECTORS[FACES[faceId(face)]];
  return { x: x + dx, y: y + dy, z: z + dz };
}

// The cursor position (0-1 inside the block) at the centre of a face, as a click on it reports.
export function faceCursor(face) {
  const [dx, dy, dz] = FACE_VECTORS[FACES[faceId(face)]];
  return { x: 0.5 + dx / 2, y: 0.5 + dy / 2, z: 0.5 + dz / 2 };
}

// The face of block (x, y, z) that points most towards the eye (what a look at its centre hits).
export function visibleFace(eye, x, y, z) {
  const dx = eye.x - (x + 0.5), dy = eye.y - (y + 0.5), dz = eye.z - (z + 0.5);
  const ax = Math.abs(dx), ay = Math.abs(dy), az = Math.abs(dz);
  if (ay >= ax && ay >= az) return dy > 0 ? 'up' : 'down';
  if (ax >= az) return dx > 0 ? 'east' : 'west';
  return dz > 0 ? 'south' : 'north';
}

// ---- text components ---------------------------------------------------------------------------
// Plain text of a simplified (JSON-form) text component: a string, {text, extra}, {translate},
// or a list. Enough for dialogs, signs and books; chat goes through prismarine-chat.
export function componentText(c) {
  if (c == null) return '';
  if (typeof c === 'string') return c;
  if (typeof c === 'number' || typeof c === 'boolean') return String(c);
  if (Array.isArray(c)) return c.map(componentText).join('');
  let s = '';
  if (c.text != null) s += String(c.text);
  else if (c[''] != null) s += componentText(c['']);
  else if (c.translate != null) s += c.fallback ?? (c.with ? `${c.translate}(${c.with.map(componentText).join(', ')})` : c.translate);
  else if (c.keybind != null) s += c.keybind;
  else if (c.selector != null) s += c.selector;
  if (Array.isArray(c.extra)) s += c.extra.map(componentText).join('');
  return s;
}

// Sign text of a simplified sign block entity (1.20+: front_text/back_text.messages).
export function signText(nbt) {
  if (!nbt) return null;
  const side = (t) => (t && Array.isArray(t.messages) ? t.messages.map((m) => {
    if (typeof m === 'string') { try { return componentText(JSON.parse(m)); } catch { return m; } }
    return componentText(m);
  }) : null);
  const front = side(nbt.front_text), back = side(nbt.back_text);
  if (!front && !back) return null;
  return { front: front ?? ['', '', '', ''], back: back ?? ['', '', '', ''], waxed: Boolean(nbt.is_waxed) };
}

// Pages of a written_book_content / writable_book_content component (simplified form).
export function bookPages(data) {
  if (!data) return null;
  const raw = (v) => (v && typeof v === 'object' && 'raw' in v ? v.raw : v);
  const pages = (data.pages || []).map((p) => {
    const v = raw(p?.content ?? p);
    if (typeof v === 'string') { try { return componentText(JSON.parse(v)); } catch { return v; } }
    return componentText(v);
  });
  return { title: data.title != null ? componentText(raw(data.title)) : null, author: data.author ?? null, pages };
}

// ---- dialogs (1.21.6+) -------------------------------------------------------------------------
const bare = (t) => String(t || '').replace(/^minecraft:/, '');

function actionOf(a) {
  if (!a) return null;
  const type = bare(a.type);
  const out = { type };
  for (const k of ['command', 'url', 'id', 'template', 'value', 'page']) if (a[k] != null) out[k] = a[k];
  if (a.payload !== undefined) out.payload = a.payload;
  if (a.additions !== undefined) out.additions = a.additions;
  if (a.dialog !== undefined) out.dialog = a.dialog;
  return out;
}

function buttonOf(b, fallback) {
  if (!b) return { label: fallback, action: null };
  return { label: b.label != null ? componentText(b.label) : fallback, action: actionOf(b.action) };
}

// A simplified dialog (show_dialog's inline NBT) -> {type, title, body[], inputs[], buttons[]},
// buttons in the order the client lays them out, each with the action it sends.
export function parseDialog(d) {
  if (!d || typeof d !== 'object') return null;
  const type = bare(d.type);
  const body = (Array.isArray(d.body) ? d.body : d.body != null ? [d.body] : []).map((b) => {
    if (bare(b.type) === 'item') return `[item ${b.item?.id ?? '?'}${b.description ? `] ${componentText(b.description.contents ?? b.description)}` : ']'}`;
    return componentText(b.contents ?? b);
  });
  const inputs = (d.inputs || []).map((i) => ({
    type: bare(i.type), key: i.key, label: i.label != null ? componentText(i.label) : null,
    initial: i.initial ?? (bare(i.type) === 'boolean' ? false : bare(i.type) === 'text' ? '' : (i.options?.find((o) => o.initial)?.id ?? i.options?.[0]?.id ?? null)),
  }));
  let buttons = [];
  if (type === 'notice') buttons = [buttonOf(d.action, 'OK')];
  else if (type === 'confirmation') buttons = [buttonOf(d.yes, 'Yes'), buttonOf(d.no, 'No')];
  else if (type === 'multi_action') buttons = (d.actions || []).map((b) => buttonOf(b, '?'));
  else if (type === 'dialog_list' || type === 'server_links') buttons = [];
  if (d.exit_action) buttons.push({ ...buttonOf(d.exit_action, 'Back'), exit: true });
  return { type, title: componentText(d.title), body, inputs, buttons, afterAction: bare(d.after_action || 'close') };
}

// The button labelled label (exact, else the first that contains it; index picks among matches).
export function pickButton(buttons, label, index = 0) {
  let c = buttons.filter((b) => b.label === label);
  if (!c.length) c = buttons.filter((b) => (b.label || '').includes(label));
  return c[index] ?? null;
}

// Values of a dialog's inputs: initial values, overridden by the caller's {key: value}.
export function inputValues(inputs, given = {}) {
  const out = {};
  for (const i of inputs) out[i.key] = i.key in given ? given[i.key] : i.initial;
  return out;
}

// dynamic/run_command: $(key) in the template replaced by the input values.
export function fillTemplate(template, values) {
  return String(template).replace(/\$\(([A-Za-z0-9_]+)\)/g, (_, k) => (k in values ? String(values[k]) : ''));
}

// A plain JSON value -> typed NBT for a custom_click_action payload.
export function toNbt(v) {
  if (v == null) return { type: 'compound', name: '', value: {} };
  if (typeof v === 'string') return { type: 'string', value: v };
  if (typeof v === 'boolean') return { type: 'byte', value: v ? 1 : 0 };
  if (typeof v === 'number') return Number.isInteger(v) ? { type: 'int', value: v } : { type: 'double', value: v };
  if (Array.isArray(v)) {
    const items = v.map(toNbt);
    return { type: 'list', value: { type: items[0]?.type ?? 'end', value: items.map((i) => i.value) } };
  }
  return { type: 'compound', name: '', value: Object.fromEntries(Object.entries(v).map(([k, x]) => [k, toNbt(x)])) };
}

// ---- wait conditions ---------------------------------------------------------------------------
// The conditions come from mc-ai-e2e (recipes.py parse_wait); the host reads a snapshot of the
// player's state and this decides each one. snap: {chat: [lines since start], screen: {open,
// title}, actionbar, title, subtitle, entities: [{type, name, distance}], block: {name, props},
// item: {id, count} | null}.
export function checkConditions(conds, snap) {
  const failed = [];
  const rx = (s) => new RegExp(s);
  if (conds.chat != null && !snap.chat.some((l) => rx(conds.chat).test(l))) failed.push('chat');
  if (conds.screen != null) {
    const s = snap.screen;
    const ok = conds.screen === 'open' ? s.open : conds.screen === 'closed' ? !s.open : s.open && rx(conds.screen).test(s.title || '');
    if (!ok) failed.push('screen');
  }
  if (conds.title != null && !(snap.screen.open && snap.screen.title === conds.title)) failed.push('title');
  if (conds.actionbar != null && !(snap.actionbar != null && rx(conds.actionbar).test(snap.actionbar))) failed.push('actionbar');
  if (conds.hudTitle != null && !rx(conds.hudTitle).test([snap.title, snap.subtitle].filter(Boolean).join(' | ') || '\u0000')) failed.push('hudTitle');
  if (conds.entity != null) {
    const e = conds.entity;
    const hit = snap.entities.some((x) => (e.type == null || x.type === e.type) && (e.name == null || rx(e.name).test(x.name || ''))
      && x.distance <= (e.range ?? 16));
    if (hit === Boolean(e.absent)) failed.push('entity');
  }
  if (conds.block != null && !(snap.block && stateMatches(conds.block.is, snap.block.name, snap.block.props))) failed.push('block');
  if (conds.slot != null) {
    const it = snap.item, want = conds.slot;
    const ok = want.item === 'empty' ? it == null : it != null && it.id === want.item && (want.count == null || it.count === want.count);
    if (!ok) failed.push('slot');
  }
  return failed;
}

// Does a block (name, properties) match "id" or "id[k=v,...]" (only the given properties count)?
export function stateMatches(want, name, props) {
  const m = String(want).match(/^([^[\]]+)(?:\[(.*)\])?$/);
  if (!m) return false;
  const id = (s) => (String(s).includes(':') ? String(s) : `minecraft:${s}`);
  if (id(m[1]) !== id(name)) return false;
  for (const kv of (m[2] || '').split(',').filter(Boolean)) {
    const [k, v] = kv.split('=');
    if (String((props || {})[k.trim()]) !== String(v).trim()) return false;
  }
  return true;
}

// "minecraft:redstone_lamp[lit=true]" from a block name and its properties (as F3 shows it).
export function blockState(name, props) {
  const id = String(name).includes(':') ? String(name) : `minecraft:${name}`;
  const keys = Object.keys(props || {}).sort();
  return keys.length ? `${id}[${keys.map((k) => `${k}=${props[k]}`).join(',')}]` : id;
}
