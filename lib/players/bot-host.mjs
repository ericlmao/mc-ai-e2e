#!/usr/bin/env node
// mc-ai-e2e bot host: every bot player of one run, in one Node process (about 115 MB for one bot,
// 155 MB for four, against 1.1 GB for a real client). The supervisor starts it inside the run unit
// once the server is ready; mc-ai-e2e talks to it over PLAYERS_SOCKET (mode 0600) with one JSON line
// per request: {"calls": [{"op": ..., "player": ..., ...}, ...]} -> {"ok", "results": [...]}.
// Every value it returns has the shape of the matching lib/groovy/<name>.groovy result, so one
// renderer prints both (lib/mc_ai_e2e/drivers.py normalises what still differs).
//
// mineflayer defects on 1.21.11 handled here (see also convert.mjs):
// - a throwing listener on a packet event stops the packet parser for good (no kick, the bot goes
//   deaf): the client's emit is wrapped, so a throw is logged and the next packet still arrives;
// - its title, scoreboard, boss bar, tab list and team plugins mis-handle 1.20.3+ packets (title
//   NBT, the removed score `action` field): they are not loaded; the host reads those packets raw;
// - it ignores set_cursor_item (1.21.2+) and window_items.carriedItem: the host tracks the cursor;
// - its clickWindow predicts locally and refuses offhand swaps, double clicks, drags and outside
//   clicks: the host sends raw window_click packets and lets the server resync slots and cursor;
// - it never sends tick_end, which newer servers expect every tick;
// - it does not reconnect after a server restart: the supervisor re-spawns the bots.
import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import { createRequire } from 'node:module';
import {
  simplifyNbt, clickPacket, checkClicks, staleGuard, OUTSIDE, inventoryWindowSlot, containerInventorySlot, Registries, componentPatch,
  ScoreTable, bossBarUpdate, ChatLog, splitLines, encodeResponse,
} from './convert.mjs';
import {
  mcAngles, mineflayerAngles, lookAngles, FACES, FACE_VECTORS, faceId, placedPosition, faceCursor, visibleFace,
  signText, bookPages, parseDialog, pickButton, inputValues, fillTemplate, toNbt, checkConditions, blockState,
} from './world.mjs';

const MODULES = process.env.PLAYERS_MODULES;   // <cache>/players/<lock hash>
const SOCKET = process.env.PLAYERS_SOCKET;
const VERSION = process.env.MC_VERSION || '1.21.11';
const VIEW_DISTANCE = Number(process.env.VIEW_DISTANCE || 2);
const CHAT_LINES = Number(process.env.CHAT_LINES || 1000);
if (!MODULES || !SOCKET) { console.error('bot-host: PLAYERS_MODULES and PLAYERS_SOCKET are required'); process.exit(2); }
const require = createRequire(path.join(MODULES, 'package.json'));
const mineflayer = require('mineflayer');
const { Vec3 } = require('vec3');
const mcData = require('minecraft-data')(VERSION);
const ChatMessage = require('prismarine-chat')(VERSION);
const Item = require('prismarine-item')(VERSION);
const COMPONENT_NAMES = mcData.protocol?.types?.SlotComponentType?.[1]?.mappings || {};
const HAS_TICK_END = Boolean(mcData.protocol?.play?.toServer?.types?.packet_tick_end);
const SKIPPED_PLUGINS = ['title', 'scoreboard', 'boss_bar', 'tablist', 'team', 'book', 'fishing', 'villager',
  'enchantment_table', 'anvil', 'furnace', 'command_block', 'sound', 'particle', 'explosion', 'bed',
  'breath', 'rain', 'spawn_point', 'craft'];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (m) => console.error(`${new Date().toISOString().slice(11, 23)} ${m}`);
const ns = (id) => (id == null ? null : String(id).includes(':') ? String(id) : `minecraft:${id}`);
const GAME_MODES = ['survival', 'creative', 'adventure', 'spectator'];
const players = new Map();   // name -> player record

// ---- text --------------------------------------------------------------------------------------
function message(v) {
  if (v == null) return null;
  if (v instanceof ChatMessage) return v;
  if (typeof v === 'string') { try { return new ChatMessage(JSON.parse(v)); } catch { return new ChatMessage(v); } }
  if (typeof v === 'object' && 'type' in v && 'value' in v) return ChatMessage.fromNotch(v);
  return new ChatMessage(v);
}
function plain(v) { try { const m = message(v); return m == null ? null : m.toString(); } catch { return null; } }
function jsonOf(v) {
  if (v == null) return null;
  if (v instanceof ChatMessage) return v.json;
  if (typeof v === 'object' && 'type' in v && 'value' in v) return simplifyNbt(v);
  return v;
}
// --json carries {text, json}; plain output just the string (as hud.groovy's txt does)
const txt = (v, full) => (v == null ? null : full ? { text: plain(v), json: jsonOf(v) } : plain(v));

// ---- items -------------------------------------------------------------------------------------
function itemContext(p) {
  return {
    registry: (reg, i) => p.registries.name(reg, i),
    component: (i) => COMPONENT_NAMES[String(i)] ?? `component#${i}`,
    item: (slot) => {
      const it = slot && (slot.name ? slot : Item.fromNotch(slot));
      if (!it) return null;
      const patch = componentPatch(it.components, it.removedComponents, itemContext(p));
      return { id: ns(it.name), count: it.count, ...(Object.keys(patch).length ? { components: patch } : {}) };
    },
  };
}

function itemInfo(p, it, full = false) {
  if (!it) return null;
  const comp = (t) => (it.components || []).find((c) => c.type === t);
  const m = { id: ns(it.name), count: it.count };
  const named = comp('custom_name') || comp('item_name');
  if (named) m.name = plain(named.data);
  const lore = comp('lore');
  if (lore && lore.data?.length) m.lore = lore.data.map(plain);
  if (comp('tooltip_display')?.data?.hideTooltip) m.hidden = true;
  const maxDamage = comp('max_damage')?.data ?? it.maxDurability;
  if (maxDamage && !comp('unbreakable')) { m.damage = comp('damage')?.data ?? 0; m.maxDamage = maxDamage; }
  if (full) {
    if (named) m.nameJson = jsonOf(named.data);
    if (lore) m.loreJson = lore.data.map(jsonOf);
    m.components = componentPatch(it.components, it.removedComponents, itemContext(p));
  }
  return m;
}

// ---- screen ------------------------------------------------------------------------------------
function screenInfo(p, all = false, full = false) {
  const w = p.bot.currentWindow;
  if (!w && p.dialog) {
    // a 1.21.6+ server dialog: its body lines and buttons (run button label=... presses one)
    const d = p.dialog;
    return { open: true, container: false, cls: `Dialog(${d.type})`, title: d.title, body: d.body,
      widgets: [...d.inputs.map((i) => ({ type: `Input(${i.type})`, text: `${i.key}${i.label ? ` "${i.label}"` : ''} = ${JSON.stringify(i.initial)}` })),
        ...d.buttons.map((b) => ({ type: b.action ? `Button[${b.action.type}]` : 'Button', text: b.label }))] };
  }
  if (!w) return { open: false };
  const size = w.inventoryStart;
  const slots = [];
  w.slots.forEach((it, i) => { if (all || it) slots.push({ idx: i, menu: i < size, item: itemInfo(p, it, false) }); });
  const title = p.titles.get(w.id) ?? w.title;
  return {
    open: true, container: true, menuType: ns(w.type), title: plain(title), ...(full ? { titleJson: jsonOf(title) } : {}),
    containerId: w.id, size, slots, cursor: itemInfo(p, p.cursor, full),
  };
}
const screenKey = (p) => { const w = p.bot.currentWindow; return w ? { menuType: ns(w.type), title: plain(p.titles.get(w.id) ?? w.title), containerId: w.id } : null; };
const sameScreen = (a, b) => (a == null && b == null) || (a != null && b != null && a.containerId === b.containerId && a.title === b.title);

// ---- hud ---------------------------------------------------------------------------------------
function titleState(p) {
  if (p.title.expires && Date.now() > p.title.expires) { p.title.text = null; p.title.sub = null; p.title.expires = 0; }
  return p.title;
}

function hud(p, full) {
  const bot = p.bot, e = bot.entity, t = titleState(p);
  const maxHealth = e?.attributes?.['minecraft:max_health']?.value ?? e?.attributes?.['minecraft:generic.max_health']?.value ?? 20;
  const sidebar = p.scores.sidebar((v) => plain(v));
  return {
    actionbar: txt(p.actionbar.text, full), actionbarVisible: Date.now() - p.actionbar.at < 3000,
    title: txt(t.text, full), subtitle: txt(t.sub, full), titleVisible: Boolean(t.text) && Date.now() < t.expires,
    bossbars: [...p.bossbars.values()].map((b) => ({ name: txt(b.title, full), progress: b.progress, color: b.color, overlay: b.overlay })),
    ...(sidebar ? { sidebar: { title: sidebar.title, lines: sidebar.lines } } : {}),
    tab: {
      header: txt(p.tab.header, full), footer: txt(p.tab.footer, full),
      players: Object.values(bot.players).map((pl) => {
        const raw = p.displayNames.get(pl.uuid);
        const team = p.scores.teamOf(pl.username);
        const display = raw != null ? plain(raw)
          : (team ? (plain(team.prefix) ?? '') : '') + pl.username + (team ? (plain(team.suffix) ?? '') : '');
        return { name: pl.username, display: full ? { text: display, json: raw != null ? jsonOf(raw) : display } : display,
          gameMode: GAME_MODES[pl.gamemode] ?? String(pl.gamemode), latency: pl.ping };
      }).sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0)),
    },
    ...(full && p.pack.last ? { resourcePack: { url: p.pack.last.url, hash: p.pack.last.hash, forced: p.pack.last.forced, answer: p.pack.last.answer, auto: p.pack.auto } } : {}),
    player: e && {
      x: e.position.x, y: e.position.y, z: e.position.z, yawRad: e.yaw, pitchRad: e.pitch,
      dimension: ns(bot.game?.dimension), gameMode: bot.game?.gameMode, health: bot.health, maxHealth,
      food: bot.food, level: bot.experience?.level ?? 0, xpProgress: bot.experience?.progress ?? 0,
    },
  };
}

// The item in mc-ai-e2e inventory index i (0-40), wherever mineflayer keeps it right now.
function invItem(p, i) {
  const w = p.bot.currentWindow;
  if (w && i <= 35) return w.slots[containerInventorySlot(w.inventoryStart, i)] ?? null;
  return p.bot.inventory.slots[inventoryWindowSlot(i)] ?? null;
}

function invInfo(p, full) {
  const s = p.bot.inventory.slots;
  const items = [];
  for (let i = 0; i <= 35; i++) { const it = invItem(p, i); if (it) items.push({ idx: i, item: itemInfo(p, it, full) }); }
  return {
    selected: p.bot.quickBarSlot, held: itemInfo(p, invItem(p, p.bot.quickBarSlot), true), offhand: itemInfo(p, s[45], full),
    armor: { head: itemInfo(p, s[5], full), chest: itemInfo(p, s[6], full), legs: itemInfo(p, s[7], full), feet: itemInfo(p, s[8], full) },
    items,
  };
}

// ---- one bot -----------------------------------------------------------------------------------
function newRecord(name) {
  return {
    name, bot: null, status: 'connecting', endReason: null, kicked: null, spawnMs: null, errors: [],
    chat: new ChatLog(CHAT_LINES), actionbar: { text: null, at: 0, seq: 0 },
    title: { text: null, sub: null, at: 0, seq: 0, expires: 0, times: [10, 70, 20] },
    scores: new ScoreTable(), bossbars: new Map(), tab: { header: null, footer: null }, displayNames: new Map(),
    registries: new Registries(), titles: new Map(), cursor: null, stateId: 0, changes: 0, opened: 0,
    lastCmdSeq: 0, tick: null, quitting: false,
    dialog: null, pack: { auto: 'accept', last: null }, signEditor: null, book: 0,
  };
}

function connect(name, req) {
  const old = players.get(name);
  if (old?.bot && old.status !== 'ended') throw new Error(`player ${name} is already connected`);
  const p = newRecord(name);
  if (old) { p.chat = old.chat; p.pack.auto = old.pack.auto; }   // a rejoin or a re-spawn keeps the chat history and pack policy
  players.set(name, p);
  const t0 = Date.now();
  const plugins = Object.fromEntries(SKIPPED_PLUGINS.map((k) => [k, false]));
  const bot = mineflayer.createBot({
    host: req.host || '127.0.0.1', port: req.port, username: name, auth: 'offline', version: VERSION,
    viewDistance: VIEW_DISTANCE, brand: 'vanilla', checkTimeoutInterval: 60000, hideErrors: true, logErrors: false, plugins,
  });
  p.bot = bot;
  const client = bot._client;
  const emit = client.emit;
  client.emit = function guarded(...args) {
    try { return emit.apply(this, args); } catch (e) { note(p, 'listener', e); return true; }
  };
  const on = (event, fn) => client.on(event, (...a) => { try { fn(...a); } catch (e) { note(p, event, e); } });
  on('registry_data', (d) => p.registries.add(d));
  on('packet', (d, meta) => {
    if (meta.name === 'window_items' || meta.name === 'set_slot') { if (d.stateId !== undefined) p.stateId = d.stateId; p.changes++; }
    else if (meta.name === 'set_cursor_item' || meta.name === 'close_window') p.changes++;
  });
  on('open_window', (d) => { p.titles.set(d.windowId, d.windowTitle); p.opened++; p.changes++; });
  on('set_cursor_item', (d) => { p.cursor = Item.fromNotch(d.contents); });
  on('window_items', (d) => { if (d.carriedItem !== undefined) p.cursor = Item.fromNotch(d.carriedItem); });
  const actionbar = (text) => { p.actionbar.text = text; p.actionbar.at = Date.now(); p.actionbar.seq++; };
  on('action_bar', (d) => actionbar(d.text));
  on('system_chat', (d) => { if (d.isActionBar) actionbar(d.content); });
  on('set_title_text', (d) => {
    const [fi, st, fo] = p.title.times;
    Object.assign(p.title, { text: d.text, at: Date.now(), seq: p.title.seq + 1, expires: Date.now() + (fi + st + fo) * 50 });
  });
  on('set_title_subtitle', (d) => { p.title.sub = d.text; p.title.seq++; });
  on('set_title_time', (d) => { p.title.times = [d.fadeIn, d.stay, d.fadeOut]; });
  on('clear_titles', (d) => { p.title.text = p.title.sub = null; p.title.expires = 0; if (d.reset) p.title.times = [10, 70, 20]; });
  on('scoreboard_objective', (d) => p.scores.objective(d));
  on('scoreboard_display_objective', (d) => p.scores.displaySlot(d));
  on('scoreboard_score', (d) => p.scores.score(d));
  on('reset_score', (d) => p.scores.reset(d));
  on('teams', (d) => p.scores.team(d));
  on('boss_bar', (d) => bossBarUpdate(p.bossbars, d));
  on('show_dialog', (d) => { p.dialog = dialogOf(p, d.dialog); p.changes++; });
  on('clear_dialog', () => { p.dialog = null; p.changes++; });
  on('add_resource_pack', (d) => packRequest(p, d));
  on('open_sign_entity', (d) => { p.signEditor = { x: d.location.x, y: d.location.y, z: d.location.z, front: d.isFrontText }; p.changes++; });
  on('open_book', () => { p.book++; p.changes++; });
  on('playerlist_header', (d) => { p.tab.header = d.header; p.tab.footer = d.footer; });
  on('player_info', (d) => {
    for (const e of d.data || []) if (e && 'displayName' in e) {
      if (e.displayName == null) p.displayNames.delete(e.uuid); else p.displayNames.set(e.uuid, e.displayName);
    }
  });
  bot.on('message', (m, position) => {
    try { if (position !== 'game_info') p.chat.push(m.toString(), m.json); } catch (e) { note(p, 'message', e); }
  });
  bot.on('kicked', (reason) => { p.kicked = plain(reason) ?? String(reason); log(`${name} kicked: ${p.kicked}`); });
  bot.on('error', (e) => note(p, 'error', e));
  bot.on('end', (reason) => {
    p.status = 'ended'; p.endReason = p.kicked ? `kicked: ${p.kicked}` : String(reason); p.endedAt = Date.now();
    if (p.tick) clearInterval(p.tick);
    if (!p.quitting) log(`${name} disconnected: ${p.endReason}`);
  });
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { if (p.status !== 'online') { bot.end('spawn timeout'); reject(new Error(`${name} did not spawn within 60 s`)); } }, 60000);
    bot.once('spawn', () => {
      clearTimeout(timer);
      p.status = 'online'; p.spawnMs = Date.now() - t0; p.spawnedAt = Date.now();
      if (HAS_TICK_END) p.tick = setInterval(() => { if (client.state === 'play') { try { client.write('tick_end', {}); } catch { /* closing */ } } }, 50);
      log(`${name} spawned in ${p.spawnMs} ms`);
      resolve({ player: name, spawnMs: p.spawnMs });
    });
    bot.once('end', () => { clearTimeout(timer); if (p.status !== 'online') reject(new Error(`${name} could not join: ${p.endReason}`)); });
  });
}

function note(p, kind, e) {
  const msg = String(e?.stack || e).slice(0, 600);
  p.errors.push({ t: Date.now(), kind, msg });
  if (p.errors.length > 50) p.errors.shift();
  log(`${p.name} ${kind}: ${msg.split('\n')[0]}`);
}

async function disconnect(p) {
  if (!p.bot || p.status === 'ended') return false;
  p.quitting = true;
  const ended = new Promise((r) => p.bot.once('end', r));
  p.bot.quit();
  await Promise.race([ended, sleep(3000)]);
  return true;
}

// ---- ops ---------------------------------------------------------------------------------------
function online(name) {
  const p = players.get(name);
  if (!p) throw new Error(`no player ${name} in this run`);
  if (p.status === 'ended') {
    throw new Error(`player ${name} is offline: ${p.endReason} (${Math.round((Date.now() - p.endedAt) / 1000)} s ago); `
      + `mc-ai-e2e rejoin <run> --as ${name} brings it back`);
  }
  if (p.status !== 'online') throw new Error(`player ${name} is not online (${p.status})`);
  return p;
}

async function settle(p, maxMs, extra = () => false) {
  // at least 200 ms (a server round trip), then 150 ms without a change, at most maxMs
  const t0 = Date.now();
  let last = t0, seen = p.changes;
  while (true) {
    await sleep(50);
    const now = Date.now();
    if (p.changes !== seen) { seen = p.changes; last = now; }
    if ((now - t0 >= 200 && now - last >= 150 && !extra()) || now - t0 >= maxMs) return last - t0;
  }
}

async function opCmd(req) {
  // as cmd.groovy: remember chat, action bar, title and screen, send, then collect what changed
  // until waitMs, or 300 ms of quiet after the first chat line; waitScreenMs waits for a menu.
  const p = online(req.player);
  const base = { seq: p.chat.seq, ab: p.actionbar.seq, title: p.title.seq, screen: screenKey(p), opened: p.opened, at: Date.now() };
  p.lastCmdSeq = base.seq;
  const text = String(req.text);
  if (req.chat) return sayChat(p, req, base, text);
  p.bot.chat('/' + text.replace(/^\//, ''));
  const waitMs = Number(req.waitMs ?? 1500), waitScreen = Number(req.waitScreenMs || 0);
  let n = 0, firstAt = null, screenAt = null;
  while (true) {
    const now = Date.now();
    const got = p.chat.seq - base.seq;
    if (got !== n) { n = got; firstAt = now; }
    if (waitScreen && screenAt === null && p.opened > base.opened && p.bot.currentWindow) screenAt = now;
    const quiet = firstAt !== null && now - firstAt >= 300;
    if (waitScreen) {
      if (screenAt !== null && now - screenAt >= 300 && (firstAt === null || quiet)) break;
      if (now - base.at >= waitScreen) break;
    } else if (now - base.at >= waitMs || quiet) break;
    await sleep(50);
  }
  const t = titleState(p), scr = screenKey(p);
  return {
    lines: p.chat.since(base.seq).map((l) => (req.json ? { text: l.plain, json: l.json } : l.plain)),
    actionbar: p.actionbar.seq > base.ab ? txt(p.actionbar.text, false) : null,
    title: p.title.seq > base.title && (t.text || t.sub) ? { title: plain(t.text), subtitle: plain(t.sub) } : null,
    screen: sameScreen(scr, base.screen) ? null : (scr ?? { closed: true }),
    ms: Date.now() - base.at, mark: { addedTime: base.seq },
  };
}

// Plain chat (mc-ai-e2e say). The server echoes a player's chat to every player, the sender too, so
// the echo is the delivery receipt: say waits for it (at least echoMs) and fails when it does not
// come or the connection drops. A chat line sent in the first moments after a join, while the
// server is still busy with it, was the one observed to vanish; the first chat waits that out.
const CHAT_SETTLE_MS = 1500;
async function sayChat(p, req, base, text) {
  const since = Date.now() - p.spawnedAt;
  if (since < CHAT_SETTLE_MS) await sleep(CHAT_SETTLE_MS - since);
  const bot = p.bot;
  bot.chat(text);
  const limit = Math.max(Number(req.waitMs ?? 1500), Number(req.echoMs ?? 8000));
  const echoed = () => p.chat.since(base.seq).some((l) => l.plain.includes(text));
  const t0 = Date.now();
  while (Date.now() - t0 < limit && p.status === 'online' && !echoed()) await sleep(50);
  if (p.status !== 'online') {
    return { error: `the server dropped ${p.name}'s connection after the chat message (${p.endReason}); it was not delivered. `
      + 'mc-ai-e2e log R --tail 20 shows why; a memory-capped server that is short of memory does this' };
  }
  const echo = echoed();
  await sleep(300);
  const t = titleState(p), scr = screenKey(p);
  return {
    lines: p.chat.since(base.seq).map((l) => (req.json ? { text: l.plain, json: l.json } : l.plain)),
    actionbar: p.actionbar.seq > base.ab ? txt(p.actionbar.text, false) : null,
    title: p.title.seq > base.title && (t.text || t.sub) ? { title: plain(t.text), subtitle: plain(t.sub) } : null,
    screen: sameScreen(scr, base.screen) ? null : (scr ?? { closed: true }),
    ms: Date.now() - base.at, mark: { addedTime: base.seq }, echo, echoWaitMs: limit,
  };
}

async function opClick(req, guarded = false) {
  const p = online(req.player);
  if (guarded) {
    // a click by item: send only while the menu it was selected in is open unchanged
    const w = p.bot.currentWindow, slot = req.guard?.slot;
    const stale = staleGuard(req.guard, w && { containerId: w.id, title: plain(p.titles.get(w.id) ?? w.title),
      revision: p.changes, size: w.inventoryStart, slotCount: w.slots.length, item: itemInfo(p, w.slots[slot], false) });
    if (stale) return { stale };
  }
  const before = screenInfo(p);
  if (!before.open) return { error: 'no screen open' };
  const w = p.bot.currentWindow;
  const clicks = req.clicks.map((c) => [Number(c[0]), Number(c[1]), String(c[2])]);
  const bad = checkClicks(clicks, w.slots.length, before.size);
  if (bad) return { error: bad };
  for (const [slot, button, type] of clicks) {
    // The packet claims an empty cursor; the server only corrects a claim that is wrong, so an
    // empty cursor afterwards (an item dropped outside, put down) arrives as silence.
    p.cursor = null;
    p.bot._client.write('window_click', clickPacket(w.id, p.stateId, slot, button, type));
  }
  const settledMs = await settle(p, Number(req.maxMs || 1000));
  return { before, after: screenInfo(p), settledMs };
}

async function opClose(req) {
  const p = online(req.player);
  const before = screenKey(p);
  if (!before) return { error: 'no screen open' };
  p.bot.closeWindow(p.bot.currentWindow);
  await sleep(50);
  return { before, after: screenKey(p) };
}

function opItem(req) {
  const p = online(req.player);
  const w = p.bot.currentWindow, inv = p.bot.inventory.slots;
  let it, where = req.where;
  if (where === 'cursor') it = p.cursor;
  else if (where === 'held') it = invItem(p, p.bot.quickBarSlot);
  else if (where === 'offhand') it = inv[45];
  else {
    const i = Number(req.slot);
    if (w) {
      if (i < 0 || i >= w.slots.length) return { error: `slot ${i} is outside this menu (0-${w.slots.length - 1}); for the offhand use \`item offhand\`` };
      it = w.slots[i]; where = `menu slot ${i}`;
    } else {
      if (i < 0 || i > 40) return { error: `slot ${i} is outside the player inventory (0-40: 0-35 items, 36-39 armour, 40 offhand)` };
      it = invItem(p, i); where = `inventory slot ${i}`;
    }
  }
  const m = { where };
  if (!it) return m;
  m.item = itemInfo(p, it, false);
  const patch = componentPatch(it.components, it.removedComponents, itemContext(p));
  const only = req.only || null;
  const comps = {}, removed = [];
  for (const [k, v] of Object.entries(patch)) {
    if (k.startsWith('!')) { if (!only || only.includes(k.slice(1))) removed.push(k.slice(1)); }
    else if (!only || only.includes(k)) comps[k] = v;
  }
  if (only) for (const k of only) if (!(k in comps)) comps[k] = null;
  m.components = comps;
  if (removed.length) m.removed = removed;
  return m;
}

async function opUseBlock(req) {
  // Open a container block the way a right click does (for selftest; world recipes come later).
  const p = online(req.player);
  const block = p.bot.blockAt(new Vec3(req.x, req.y, req.z));
  if (!block) return { error: `block ${req.x} ${req.y} ${req.z} is not loaded` };
  const opened = p.opened;
  await p.bot.lookAt(block.position.offset(0.5, 0.5, 0.5), true);
  await p.bot.activateBlock(block);
  const t0 = Date.now();
  while (p.opened === opened && Date.now() - t0 < Number(req.timeoutMs || 6000)) await sleep(50);
  await settle(p, 1000);
  return { block: ns(block.name), screen: screenKey(p) };
}

// ---- world: recipes of mc-ai-e2e run on a bot (recipes.py validates the arguments) ----------------
const nbtPlain = (v) => (v && typeof v === 'object' && 'type' in v && 'value' in v ? simplifyNbt(v) : v);
const r2 = (v) => Math.round(v * 100) / 100;
const posOf = (v) => [r2(v.x), r2(v.y), r2(v.z)];
const eyeOf = (bot) => bot.entity.position.offset(0, bot.entity.eyeHeight ?? (bot.getControlState('sneak') ? 1.27 : 1.62), 0);
const facing = (bot) => mcAngles(bot.entity.yaw, bot.entity.pitch);

function dialogOf(p, holder) {
  // registryEntryHolder: an inline dialog ({data}) or a registry id ({id}) whose body only the
  // registry data of the configuration phase names
  if (holder && holder.data !== undefined) return { ...parseDialog(nbtPlain(holder.data)), raw: holder.data };
  const id = holder?.id != null ? p.registries.name('minecraft:dialog', holder.id - 1) : null;
  return { type: 'registry', title: id, body: [], inputs: [], buttons: [], afterAction: 'close', raw: null };
}

const PACK = { loaded: 0, declined: 1, accepted: 3, downloaded: 4 };
function packAnswer(p, req, accept) {
  const send = (r) => { try { p.bot._client.write('resource_pack_receive', { uuid: req.uuid, result: r }); } catch (e) { note(p, 'pack', e); } };
  if (accept) { send(PACK.accepted); send(PACK.downloaded); send(PACK.loaded); } else send(PACK.declined);
  req.answer = accept ? 'accepted' : 'declined';
}
function packRequest(p, d) {
  const req = { phase: p.bot._client.state, uuid: d.uuid, url: d.url, hash: d.hash, forced: Boolean(d.forced), prompt: d.promptMessage ? plain(d.promptMessage) : null, answer: null, at: Date.now() };
  p.pack.last = req;
  log(`${p.name} resource pack request ${d.url} (policy ${p.pack.auto})`);
  // a request during the join (configuration phase) holds the join until it is answered, so
  // `ask` waits only for requests in play; one at join follows accept
  const ask = p.pack.auto === 'ask' && p.bot._client.state === 'play';
  if (!ask) packAnswer(p, req, p.pack.auto !== 'decline');
}

function entityInfo(p, e, from) {
  const md = e.metadata || [];
  const customName = md[2] != null ? plain(md[2]) : null;
  const living = typeof md[9] === 'number';
  const items = [];
  const held = e.heldItem ?? e.equipment?.[0];
  if (held) items.push({ slot: 'mainhand', item: itemInfo(p, held) });
  if (e.equipment?.[1]) items.push({ slot: 'offhand', item: itemInfo(p, e.equipment[1]) });
  const type = ns(e.name ?? e.type);
  const out = { id: e.id, type, name: e.username ?? customName ?? null, pos: posOf(e.position),
    distance: r2(from ? e.position.distanceTo(from) : 0) };
  if (living) out.health = r2(md[9]);
  if (items.length) out.held = items;
  if (type === 'minecraft:item' && md[8]) {
    // a dropped stack with its data components, so "the thrown item carries no custom data" is one read
    const { nameJson, loreJson, ...stack } = itemInfo(p, md[8].name ? md[8] : Item.fromNotch(md[8]), true);
    out.item = stack;
  }
  return out;
}

function nearbyEntities(p, range = 16, type = null) {
  const me = p.bot.entity, from = me.position;
  return Object.values(p.bot.entities).filter((e) => e !== me && e.position && e.position.distanceTo(from) <= range
    && (!type || ns(e.name ?? e.type) === ns(type))).map((e) => entityInfo(p, e, from)).sort((a, b) => a.distance - b.distance);
}

function blockInfo(p, x, y, z) {
  const pos = new Vec3(x, y, z);
  const b = p.bot.blockAt(pos);
  if (!b) return { error: `block ${x} ${y} ${z} is not loaded (bots see 3 chunks around them)` };
  const props = b.getProperties ? b.getProperties() : {};
  const out = { pos: [x, y, z], block: ns(b.name), state: blockState(b.name, props), props };
  const col = p.bot.world.getColumn(x >> 4, z >> 4);
  const be = col?.getBlockEntity?.(new Vec3(x & 15, y, z & 15));
  if (be) {
    const nbt = nbtPlain(be);
    const sign = signText(nbt);
    if (sign) out.sign = sign;
    else out.blockEntity = Object.keys(nbt || {});
  }
  return out;
}

function lookTarget(p) {
  // what the crosshair hits: the nearer of the block (reach 4.5) and the entity (reach 3)
  const bot = p.bot, eye = eyeOf(bot);
  const b = bot.blockAtCursor(4.5);
  const e = bot.entityAtCursor(3);
  const bd = b ? b.position.offset(0.5, 0.5, 0.5).distanceTo(eye) : Infinity;
  const ed = e ? e.position.distanceTo(eye) : Infinity;
  const out = { ...facing(bot) };
  if (e && ed <= bd) return { ...out, type: 'ENTITY', entity: e.id, entityType: ns(e.name ?? e.type), name: e.username ?? (e.metadata?.[2] != null ? plain(e.metadata[2]) : null), distance: r2(ed) };
  if (b) return { ...out, type: 'BLOCK', block: ns(b.name), pos: [b.position.x, b.position.y, b.position.z], face: FACES[b.face] ?? null, distance: r2(bd) };
  return { ...out, type: 'MISS' };
}

async function turnTo(p, target) {
  const a = lookAngles(eyeOf(p.bot), target);
  const m = mineflayerAngles(a.yaw, a.pitch);
  await p.bot.look(m.yaw, m.pitch, true);
  await sleep(100);   // the rotation reaches the server with the next movement packet
}

function entityById(p, id) {
  const e = p.bot.entities[Number(id)];
  if (!e) throw new Error(`no entity ${id} near ${p.name} (mc-ai-e2e entities lists them)`);
  return e;
}

async function waitFor(fn, ms, step = 50) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) { const v = fn(); if (v) return v; await sleep(step); }
  return fn();
}

async function afterUse(p, base) {
  // what a right click caused: a menu, a dialog, a sign editor or a book, within 1.5 s
  await waitFor(() => p.opened > base.opened || p.dialog !== base.dialog || p.signEditor !== base.sign || p.book > base.book, 1000);
  await settle(p, 500);
  const out = {};
  if (p.opened > base.opened && p.bot.currentWindow) out.screen = screenKey(p);
  if (p.dialog && p.dialog !== base.dialog) out.dialog = p.dialog.title;
  if (p.signEditor && p.signEditor !== base.sign) out.signEditor = [p.signEditor.x, p.signEditor.y, p.signEditor.z];
  if (p.book > base.book) out.book = true;
  return out;
}
const useBase = (p) => ({ opened: p.opened, dialog: p.dialog, sign: p.signEditor, book: p.book });

async function rLook(p, a) {
  let target, entity = null;
  if (a.entity != null) {
    entity = entityById(p, a.entity);
    target = entity.position.offset(0, (entity.height ?? 1) / 2, 0);
  } else target = new Vec3(a.x + 0.5, a.y + 0.5, a.z + 0.5);
  await turnTo(p, target);
  let hit = lookTarget(p);
  if (a.entity == null && !(hit.type === 'BLOCK' && hit.pos[0] === a.x && hit.pos[1] === a.y && hit.pos[2] === a.z)) {
    // mineflayer's ray stops only at collision shapes, so it misses a button, a torch or a
    // flower that the client's outline ray hits; take the target unless something nearer blocks it
    const b = p.bot.blockAt(new Vec3(a.x, a.y, a.z));
    const d = target.distanceTo(eyeOf(p.bot));
    if (b && b.name !== 'air' && !(hit.type !== 'MISS' && hit.distance < d - 0.5) && d <= 5) {
      hit = { ...facing(p.bot), type: 'BLOCK', block: ns(b.name), pos: [a.x, a.y, a.z], face: visibleFace(eyeOf(p.bot), a.x, a.y, a.z), distance: r2(d) };
    }
  }
  const base = useBase(p);
  if (a.attack) {
    if (hit.type !== 'ENTITY') return { ...hit, error: `nothing to attack: the crosshair hits ${hit.type === 'BLOCK' ? hit.block : 'nothing'} (reach 3)` };
    const e = p.bot.entities[hit.entity], before = e.metadata?.[9];
    p.bot.attack(e);
    await sleep(400);
    return { ...hit, attacked: true, healthBefore: before ?? null, health: e.metadata?.[9] ?? null, alive: Boolean(p.bot.entities[hit.entity]) };
  }
  if (a.use) {
    if (hit.type === 'ENTITY') {
      const e = p.bot.entities[hit.entity];
      p.bot._client.write('use_entity', { target: e.id, mouse: 2, x: 0, y: (e.height ?? 1) / 2, z: 0, hand: 0, sneaking: p.bot.getControlState('sneak') });
      p.bot._client.write('use_entity', { target: e.id, mouse: 0, hand: 0, sneaking: p.bot.getControlState('sneak') });
      p.bot.swingArm();
    } else if (hit.type === 'BLOCK') {
      const b = p.bot.blockAt(new Vec3(...hit.pos));
      await p.bot.activateBlock(b, new Vec3(...FACE_VECTORS[hit.face || 'up']), new Vec3(...Object.values(faceCursor(hit.face || 'up'))));
    } else useItem(p, false);
    return { ...hit, used: true, ...(await afterUse(p, base)) };
  }
  return hit;
}

// ServerboundCustomClickActionPacket: Identifier, then the payload as lengthPrefixed(65536) of an
// optional tag (an END tag when absent). minecraft-data 3.119 describes it as a bool-prefixed
// optional NBT without the length, which the server misreads and kicks for, so the host takes
// minecraft-protocol's bytes of the id and the NBT and frames the payload itself.
function sendCustomClick(p, id, payload) {
  const c = p.bot._client;
  const full = c.serializer.createPacketBuffer({ name: 'custom_click_action', params: { id, nbt: payload } });
  const head = c.serializer.createPacketBuffer({ name: 'custom_click_action', params: { id } });
  const prefix = head.subarray(0, head.length - 1);                // packet id + identifier
  const tag = payload ? full.subarray(head.length) : Buffer.from([0]);   // after the 'present' byte
  c.writeRaw(Buffer.concat([prefix, varint(tag.length), tag]));
}
function varint(n) {
  const out = [];
  do { let b = n & 0x7f; n >>>= 7; if (n) b |= 0x80; out.push(b); } while (n);
  return Buffer.from(out);
}

let useSeq = 1000;
function useItem(p, offhand) {
  const f = facing(p.bot);
  p.bot._client.write('use_item', { hand: offhand ? 1 : 0, sequence: useSeq++, rotation: { x: f.yaw, y: f.pitch } });
}

async function rUse(p, a) {
  const offhand = a.hand === 'off';
  const held = itemInfo(p, offhand ? p.bot.inventory.slots[45] : invItem(p, p.bot.quickBarSlot));
  if (!held) return { error: `nothing in the ${offhand ? 'offhand' : 'main hand'}` };
  const base = useBase(p);
  useItem(p, offhand);
  if (a.hold) { await sleep(Number(a.hold)); p.bot._client.write('block_dig', { status: 5, location: { x: 0, y: 0, z: 0 }, face: 0, sequence: 0 }); }
  const out = await afterUse(p, base);
  return { used: held, hand: offhand ? 'off' : 'main', ...out, after: itemInfo(p, offhand ? p.bot.inventory.slots[45] : invItem(p, p.bot.quickBarSlot)) };
}

async function rBreak(p, a) {
  const pos = new Vec3(a.x, a.y, a.z);
  const b = p.bot.blockAt(pos);
  if (!b) return { error: `block ${a.x} ${a.y} ${a.z} is not loaded` };
  if (b.name === 'air') return { error: `block ${a.x} ${a.y} ${a.z} is already air` };
  const face = a.face ? new Vec3(...FACE_VECTORS[FACES[faceId(a.face)]]) : 'auto';
  const t0 = Date.now(), before = ns(b.name), expected = p.bot.digTime(b);
  let failed = null;
  const dig = p.bot.dig(b, true, face).catch((e) => { failed = String(e?.message || e); });
  const limit = Number(a.timeoutMs || 20000);
  await Promise.race([dig, sleep(limit)]);
  const now = p.bot.blockAt(pos);
  const broken = now && now.name !== b.name;
  if (!broken) { try { p.bot.stopDigging(); } catch { /* not digging */ } }
  return { block: before, broken: Boolean(broken), ms: Date.now() - t0, expectedMs: expected, now: now ? ns(now.name) : null,
    ...(failed && !broken ? { error: `not broken: ${failed}` } : !broken ? { error: `not broken within ${limit} ms` } : {}) };
}

async function rPlace(p, a) {
  const face = a.face || 'up';
  const ref = p.bot.blockAt(new Vec3(a.x, a.y, a.z));
  if (!ref) return { error: `block ${a.x} ${a.y} ${a.z} is not loaded` };
  const held = itemInfo(p, invItem(p, p.bot.quickBarSlot));
  if (!held) return { error: 'nothing in the main hand to place' };
  const dest = placedPosition(a.x, a.y, a.z, face);
  const cursor = faceCursor(face);
  await turnTo(p, new Vec3(a.x + cursor.x, a.y + cursor.y, a.z + cursor.z));
  const base = useBase(p);
  const destPos = new Vec3(dest.x, dest.y, dest.z);
  const was = p.bot.blockAt(destPos)?.name;
  await p.bot.activateBlock(ref, new Vec3(...FACE_VECTORS[FACES[faceId(face)]]), new Vec3(cursor.x, cursor.y, cursor.z));
  await waitFor(() => p.bot.blockAt(destPos)?.name !== was, 1500);
  const extra = await afterUse(p, base);
  const now = p.bot.blockAt(destPos);
  const placed = now && now.name !== was;
  return { against: ns(ref.name), face, pos: [dest.x, dest.y, dest.z], block: now ? blockState(now.name, now.getProperties()) : null,
    placed: Boolean(placed), held, ...extra, ...(placed ? {} : { error: `nothing placed at ${dest.x} ${dest.y} ${dest.z} (still ${now ? ns(now.name) : '?'})` }) };
}

const MOVE_KEYS = { up: 'forward', down: 'back', left: 'left', right: 'right' };
async function rWalk(p, a) {
  const bot = p.bot, start = bot.entity.position.clone(), t0 = Date.now();
  const limit = Number(a.timeoutMs || 15000);
  const extras = ['sprint', 'jump', 'sneak'].filter((k) => a[k]);
  const toTarget = a.x != null;
  const control = toTarget ? 'forward' : MOVE_KEYS[a.key || 'up'];
  const dist = () => Math.hypot(bot.entity.position.x - start.x, bot.entity.position.z - start.z);
  const left = () => Math.hypot(a.x - bot.entity.position.x, a.z - bot.entity.position.z);
  const steer = async () => { const pos = bot.entity.position; const ang = lookAngles(pos, new Vec3(a.x, pos.y, a.z)); await bot.look(mineflayerAngles(ang.yaw, 0).yaw, bot.entity.pitch, true); };
  if (toTarget) await steer();
  for (const k of extras) bot.setControlState(k, true);
  bot.setControlState(control, true);
  let ok = false;
  try {
    while (Date.now() - t0 < limit) {
      await sleep(50);
      if (toTarget) { if (left() <= 0.35) { ok = true; break; } if (left() > 1) await steer(); }
      else if (dist() >= Number(a.blocks)) { ok = true; break; }
    }
  } finally {
    bot.setControlState(control, false);
    for (const k of extras) if (k !== 'sneak' || !p.sneaking) bot.setControlState(k, false);
  }
  await sleep(150);
  const end = bot.entity.position;
  return { moved: r2(dist()), ms: Date.now() - t0, pos: posOf(end), ok, ...(ok ? {} : { error: `stopped after ${r2(dist())} blocks in ${limit} ms (blocked?)` }) };
}

async function rHold(p, a) {
  const bot = p.bot, start = bot.entity.position.clone();
  bot.setControlState(a.control, true);
  await sleep(Number(a.ms));
  if (a.control !== 'sneak' || !p.sneaking) bot.setControlState(a.control, false);
  await sleep(150);
  return { control: a.control, ms: Number(a.ms), moved: r2(bot.entity.position.distanceTo(start)), pos: posOf(bot.entity.position) };
}

async function rJump(p) {
  const bot = p.bot, y0 = bot.entity.position.y;
  let peak = y0;
  bot.setControlState('jump', true);
  const t0 = Date.now();
  while (Date.now() - t0 < 700) { await sleep(25); peak = Math.max(peak, bot.entity.position.y); if (Date.now() - t0 > 100) bot.setControlState('jump', false); }
  bot.setControlState('jump', false);
  return { jumped: peak - y0 > 0.5, rise: r2(peak - y0), pos: posOf(bot.entity.position) };
}

function rToggle(p, a, control) {
  const on = a.on !== false;
  p.bot.setControlState(control, on);
  if (control === 'sneak') p.sneaking = on;
  return { [control]: on };
}

function digAction(p, status) {
  p.bot._client.write('block_dig', { status, location: { x: 0, y: 0, z: 0 }, face: 0, sequence: 0 });
}

async function rOffhand(p) {
  const before = { held: itemInfo(p, invItem(p, p.bot.quickBarSlot)), offhand: itemInfo(p, p.bot.inventory.slots[45]) };
  digAction(p, 6);
  await settle(p, 1000);
  return { before, held: itemInfo(p, invItem(p, p.bot.quickBarSlot)), offhand: itemInfo(p, p.bot.inventory.slots[45]) };
}

async function rDrop(p, a) {
  const held = itemInfo(p, invItem(p, p.bot.quickBarSlot));
  if (!held) return { error: 'nothing in the main hand to drop' };
  digAction(p, a.stack ? 3 : 4);
  // the server trusts the client to have predicted the drop and sends no slot update for it
  const slot = inventoryWindowSlot(p.bot.quickBarSlot), it = p.bot.inventory.slots[slot];
  if (it) { if (a.stack || it.count <= 1) p.bot.inventory.updateSlot(slot, null); else { it.count -= 1; p.bot.inventory.updateSlot(slot, it); } }
  await settle(p, 1000);
  return { dropped: held.id, stack: Boolean(a.stack), held: itemInfo(p, invItem(p, p.bot.quickBarSlot)) };
}

async function rPickup(p, a) {
  const bot = p.bot;
  const items = Object.values(bot.entities).filter((e) => ns(e.name ?? e.type) === 'minecraft:item' && (a.entity == null || e.id === Number(a.entity)));
  const range = Number(a.range || 8);
  const e = items.map((x) => [x, x.position.distanceTo(bot.entity.position)]).filter(([, d]) => d <= range).sort((x, y) => x[1] - y[1])[0]?.[0];
  if (!e) return { error: a.entity != null ? `no item entity ${a.entity} within ${range} blocks` : `no item on the ground within ${range} blocks` };
  const info = entityInfo(p, e, bot.entity.position);
  let collected = false;
  const onCollect = (collector, c) => { if (c?.id === e.id && collector?.id === bot.entity.id) collected = true; };
  bot.on('playerCollect', onCollect);
  const t0 = Date.now();
  try {
    const walk = rWalk(p, { x: e.position.x, z: e.position.z, timeoutMs: Number(a.timeoutMs || 10000) });
    await Promise.race([walk, waitFor(() => collected || !bot.entities[e.id], Number(a.timeoutMs || 10000))]);
    await waitFor(() => collected || !bot.entities[e.id], 1500);
    bot.clearControlStates();
  } finally { bot.removeListener('playerCollect', onCollect); }
  await settle(p, 500);
  const gone = !bot.entities[e.id];
  return { entity: e.id, item: info.item ?? null, collected: collected || gone, byMe: collected, ms: Date.now() - t0, pos: posOf(bot.entity.position),
    ...(collected || gone ? {} : { error: `item ${e.id} still on the ground at ${posOf(e.position).join(' ')}` }) };
}

async function rSign(p, a) {
  let ed = p.signEditor;
  if (a.x != null) {
    const pos = new Vec3(a.x, a.y, a.z);
    const b = p.bot.blockAt(pos);
    if (!b || !/sign/.test(b.name)) return { error: `no sign at ${a.x} ${a.y} ${a.z} (${b ? ns(b.name) : 'not loaded'})` };
    if (!ed || ed.x !== a.x || ed.y !== a.y || ed.z !== a.z) {
      const base = p.signEditor;
      await turnTo(p, pos.offset(0.5, 0.5, 0.5));
      await p.bot.activateBlock(b);
      ed = await waitFor(() => (p.signEditor !== base ? p.signEditor : null), 2000);
      if (!ed) return { error: `the sign at ${a.x} ${a.y} ${a.z} did not open its editor (waxed, or another player edits it)` };
    }
  }
  if (!ed) return { error: 'no sign editor open: give x= y= z= of the sign, or place a sign first' };
  const lines = [1, 2, 3, 4].map((i) => String(a[`line${i}`] ?? ''));
  const front = a.back ? false : ed.front;
  p.bot._client.write('update_sign', { location: { x: ed.x, y: ed.y, z: ed.z }, isFrontText: front, text1: lines[0], text2: lines[1], text3: lines[2], text4: lines[3] });
  p.signEditor = null;
  await sleep(400);
  const now = blockInfo(p, ed.x, ed.y, ed.z);
  return { pos: [ed.x, ed.y, ed.z], side: front ? 'front' : 'back', sent: lines, sign: now.sign ?? null };
}

async function rAnvil(p, a) {
  const w = p.bot.currentWindow;
  if (!w || ns(w.type) !== 'minecraft:anvil') return { error: `no anvil open (${w ? ns(w.type) : 'no screen'}); open one with run look x= y= z= use=true` };
  p.bot._client.write('name_item', { name: String(a.name ?? a.text ?? '') });
  await settle(p, 1500);
  return { name: String(a.name ?? a.text ?? ''), input: itemInfo(p, w.slots[0]), result: itemInfo(p, w.slots[2]) };
}

function rBook(p, a) {
  const it = a.slot != null ? invItem(p, Number(a.slot)) : a.hand === 'off' ? p.bot.inventory.slots[45] : invItem(p, p.bot.quickBarSlot);
  if (!it) return { error: 'no item there' };
  const comp = (it.components || []).find((c) => c.type === 'written_book_content' || c.type === 'writable_book_content');
  if (!comp) return { error: `${ns(it.name)} is not a book with pages` };
  const d = comp.data || {};
  const pages = (d.pages || []).map((pg) => ({ content: nbtPlain(pg?.content ?? pg) }));
  return { item: ns(it.name), ...bookPages({ title: d.rawTitle ?? d.title ?? null, author: d.author ?? null, pages }) };
}

function dialogInfo(p) {
  const d = p.dialog;
  if (!d) return null;
  return { type: d.type, title: d.title, body: d.body, inputs: d.inputs, buttons: d.buttons.map((b) => ({ label: b.label, action: b.action?.type ?? null, ...(b.exit ? { exit: true } : {}) })) };
}

async function rButton(p, a) {
  const d = p.dialog;
  if (!d) {
    if (p.bot.currentWindow) return { error: 'a bot can press dialog buttons only; this is a container menu: use click' };
    return { error: 'no dialog open' };
  }
  const b = pickButton(d.buttons, String(a.label), Number(a.index || 0));
  if (!b) return { error: `no button labelled ${a.label} on the dialog; have: ${d.buttons.map((x) => x.label).join(', ')}` };
  const act = b.action || {};
  const values = inputValues(d.inputs, a.inputs || {});
  let sent;
  const before = { seq: p.chat.seq };
  if (act.type === 'run_command') { p.bot.chat('/' + String(act.command).replace(/^\//, '')); sent = `command /${String(act.command).replace(/^\//, '')}`; }
  else if (act.type === 'dynamic/run_command') { const c = fillTemplate(act.template, values).replace(/^\//, ''); p.bot.chat('/' + c); sent = `command /${c}`; }
  else if (act.type === 'custom' || act.type === 'dynamic/custom') {
    const payload = act.type === 'custom' ? (act.payload != null ? toNbt(act.payload) : undefined) : toNbt({ ...values, ...(act.additions || {}) });
    sendCustomClick(p, act.id, payload);
    sent = `custom ${act.id}${payload ? ' ' + JSON.stringify(simplifyNbt(payload)) : ''}`;
  } else if (act.type === 'show_dialog') { p.dialog = act.dialog && typeof act.dialog === 'object' ? { ...parseDialog(act.dialog), raw: null } : p.dialog; sent = 'show_dialog'; }
  else sent = act.type ? `${act.type} (client side only, nothing sent)` : 'nothing (a plain close button)';
  if (d.afterAction !== 'none' && act.type !== 'show_dialog' && p.dialog === d) p.dialog = null;
  await sleep(500);
  return { pressed: b.label, sent, lines: p.chat.since(before.seq).map((l) => l.plain), dialog: dialogInfo(p) };
}

function rPack(p, a) {
  if (a.auto) p.pack.auto = String(a.auto);
  const req = p.pack.last;
  if (a.accept !== undefined || !a.auto) {
    if (!req) return { error: 'no resource pack request yet', auto: p.pack.auto };
    if (req.answer && !a.again) return { url: req.url, hash: req.hash, answer: req.answer, auto: p.pack.auto, note: 'already answered (by the auto policy)' };
    packAnswer(p, req, a.accept !== false);
  }
  return { url: req?.url ?? null, hash: req?.hash ?? null, answer: req?.answer ?? null, auto: p.pack.auto };
}

function waitSnapshot(p, conds, base) {
  const t = titleState(p), w = p.bot.currentWindow;
  const scr = w ? { open: true, title: plain(p.titles.get(w.id) ?? w.title) } : p.dialog ? { open: true, title: p.dialog.title } : { open: false, title: null };
  const snap = { chat: p.chat.since(base).map((l) => l.plain), screen: scr, actionbar: Date.now() - p.actionbar.at < 3000 ? plain(p.actionbar.text) : null,
    title: Date.now() < t.expires ? plain(t.text) : null, subtitle: Date.now() < t.expires ? plain(t.sub) : null, entities: [], block: null, item: null };
  if (conds.entity) snap.entities = nearbyEntities(p, conds.entity.range ?? 16);
  if (conds.block) { const b = p.bot.blockAt(new Vec3(conds.block.x, conds.block.y, conds.block.z)); snap.block = b ? { name: b.name, props: b.getProperties() } : null; }
  if (conds.slot) {
    const s = conds.slot.where;
    const it = s === 'held' ? invItem(p, p.bot.quickBarSlot) : s === 'offhand' ? p.bot.inventory.slots[45] : s === 'cursor' ? p.cursor
      : p.bot.currentWindow ? p.bot.currentWindow.slots[Number(s)] : invItem(p, Number(s));
    snap.item = it ? { id: ns(it.name), count: it.count } : null;
  }
  return snap;
}

async function rWait(p, a) {
  const conds = a.conditions || {};
  const base = p.chat.seq, t0 = Date.now(), limit = Number(a.timeoutMs || 10000);
  let failed = [], snap;
  while (true) {
    snap = waitSnapshot(p, conds, base);
    failed = checkConditions(conds, snap);
    if (!failed.length) return { ok: true, ms: Date.now() - t0, screen: snap.screen.title };
    if (Date.now() - t0 >= limit) break;
    await sleep(100);
  }
  const last = { screen: snap.screen.open ? snap.screen.title : null, chat: snap.chat.slice(-3) };
  if (conds.block) last.block = snap.block ? blockState(snap.block.name, snap.block.props) : null;
  if (conds.slot) last.item = snap.item;
  if (conds.entity) last.entities = snap.entities.slice(0, 3).map((e) => `${e.type} ${e.distance}`);
  const seen = Object.entries(last).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(', ');
  return { error: `timed out after ${limit} ms waiting for ${failed.join(', ')}; last: ${seen}` };
}

const RECIPES = {
  look: rLook, use: rUse, break: rBreak, place: rPlace, walk: rWalk, jump: rJump,
  sneak: (p, a) => rToggle(p, a, 'sneak'), sprint: (p, a) => rToggle(p, a, 'sprint'),
  offhand: rOffhand, drop: rDrop, pickup: rPickup, sign: rSign, anvil: rAnvil, book: rBook, hold: rHold,
  type: (p, a) => (ns(p.bot.currentWindow?.type) === 'minecraft:anvil' ? rAnvil(p, { name: a.text })
    : { error: 'a bot can type only into an anvil (run type text=...); for a sign use run sign, for chat mc-ai-e2e say; other text fields need the real client (mc-ai-e2e camera <run> on)' }),
  dialog: (p) => dialogInfo(p) ?? { error: 'no dialog open' }, button: rButton, pack: rPack, wait: rWait,
};

async function opRecipe(req) {
  const p = online(req.player);
  const fn = RECIPES[req.name];
  if (!fn) return { error: `no bot recipe ${req.name}` };
  return fn(p, req.args || {});
}

function memory() {
  const smaps = fs.readFileSync('/proc/self/smaps_rollup', 'utf8');
  const kb = (k) => Number((smaps.match(new RegExp(`^${k}:\\s+(\\d+)`, 'm')) || [])[1] || 0);
  const heap = process.memoryUsage();
  return { pid: process.pid, rssMB: Math.round(kb('Rss') / 1024), pssMB: Math.round(kb('Pss') / 1024),
    heapUsedMB: Math.round(heap.heapUsed / 2 ** 20), heapTotalMB: Math.round(heap.heapTotal / 2 ** 20), players: players.size };
}

function listPlayers() {
  return [...players.values()].map((p) => {
    const e = p.status === 'online' ? p.bot.entity : null;
    return { name: p.name, online: p.status === 'online', status: p.status, reason: p.status === 'ended' ? p.endReason : null,
      endedAgoS: p.status === 'ended' ? Math.round((Date.now() - p.endedAt) / 1000) : null,
      position: e ? { x: e.position.x, y: e.position.y, z: e.position.z, dimension: ns(p.bot.game?.dimension) } : null,
      spawnMs: p.spawnMs, errors: p.errors.length };
  });
}

const OPS = {
  ping: () => ({ pong: true, pid: process.pid }),
  spawn: (r) => connect(r.player, r),
  quit: async (r) => { const p = players.get(r.player); if (!p) throw new Error(`no player ${r.player}`); const was = await disconnect(p); players.delete(r.player); return { removed: r.player, wasOnline: was }; },
  rejoin: async (r) => {
    const p = players.get(r.player);
    if (!p) throw new Error(`no player ${r.player} in this run`);
    const t0 = Date.now(); const left = await disconnect(p);
    await connect(r.player, r);
    return { left, ms: Date.now() - t0 };
  },
  list: () => listPlayers(),
  stats: () => memory(),
  errors: (r) => (r.player ? online(r.player).errors : [...players.values()].flatMap((p) => p.errors.map((e) => ({ player: p.name, ...e })))),
  cmd: opCmd,
  chat: (r) => { const p = players.get(r.player); if (!p) throw new Error(`no player ${r.player} in this run`); return { messages: p.chat.recent(Number(r.limit || 20), Boolean(r.json)), lastCmd: { addedTime: p.lastCmdSeq } }; },
  // revision (the count of window changes) only for a click by item, which hands it back as its guard
  screen: (r) => { const p = online(r.player); return { ...screenInfo(p, Boolean(r.all), Boolean(r.json)), ...(r.revision ? { revision: p.changes } : {}) }; },
  click: opClick,
  click_guarded: (r) => opClick(r, true),
  close: opClose,
  inv: (r) => invInfo(online(r.player), Boolean(r.json)),
  item: opItem,
  hud: (r) => hud(online(r.player), Boolean(r.json)),
  hotbar: (r) => { const p = online(r.player); p.bot.setQuickBarSlot(Number(r.slot)); return { selected: p.bot.quickBarSlot, held: itemInfo(p, invItem(p, p.bot.quickBarSlot)) }; },
  use_block: opUseBlock,
  recipe: opRecipe,
  look: (r) => lookTarget(online(r.player)),
  entities: (r) => { const p = online(r.player); return { pos: posOf(p.bot.entity.position), entities: nearbyEntities(p, Number(r.range || 16), r.type || null) }; },
  block: (r) => blockInfo(online(r.player), Number(r.x), Number(r.y), Number(r.z)),
  exit: () => { setTimeout(shutdown, 50); return { exiting: true }; },
};

async function handle(line) {
  let req;
  try { req = JSON.parse(line); } catch (e) { return encodeResponse([{ op: null, ok: false, error: `bad request: ${e.message}` }]); }
  const results = [];
  for (const call of req.calls || []) {
    const t0 = Date.now();
    const fn = OPS[call.op];
    try {
      if (!fn) throw new Error(`unknown op ${call.op}`);
      const value = await fn(call);
      if (value && typeof value === 'object' && !Array.isArray(value) && typeof value.error === 'string') {
        results.push({ op: call.op, ok: false, error: value.error, ms: Date.now() - t0 });
      } else results.push({ op: call.op, ok: true, value, ms: Date.now() - t0 });
    } catch (e) {
      results.push({ op: call.op, ok: false, error: String(e?.message || e), ms: Date.now() - t0 });
    }
    if (!results.at(-1).ok) break;
  }
  return encodeResponse(results);
}

async function shutdown() {
  for (const p of players.values()) { try { await disconnect(p); } catch { /* closing */ } }
  try { fs.unlinkSync(SOCKET); } catch { /* gone */ }
  process.exit(0);
}

try { fs.unlinkSync(SOCKET); } catch { /* none */ }
const server = net.createServer((sock) => {
  let buffer = '';
  sock.on('data', async (d) => {
    buffer += d;
    const { lines, rest } = splitLines(buffer);
    buffer = rest;
    for (const line of lines) sock.write(await handle(line));
  });
  sock.on('error', () => {});
});
const umask = process.umask(0o177);   // the socket is created 0600
server.listen(SOCKET, () => { process.umask(umask); log(`bot host listening on ${SOCKET} (pid ${process.pid}, mineflayer, ${VERSION})`); });
for (const sig of ['SIGTERM', 'SIGINT']) process.on(sig, () => { shutdown(); });
process.on('uncaughtException', (e) => log(`uncaught: ${e?.stack || e}`));
process.on('unhandledRejection', (e) => log(`unhandled: ${e?.stack || e}`));
