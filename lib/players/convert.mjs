// Pure conversions of the bot host (bot-host.mjs): wire data -> the mc-ai-e2e canonical forms that
// the real client's Groovy scripts produce too. No mineflayer import here, so the unit tests
// (test/convert.test.mjs) run without the installed dependencies.

// ---- NBT ---------------------------------------------------------------------------------------
// prismarine-nbt typed values ({type, value}) -> plain JSON values, as Mojang's NbtOps -> JsonOps
// conversion makes them: numbers stay numbers (bytes too), longs become numbers, lists and arrays
// become arrays, compounds objects.
export function simplifyNbt(v) {
  if (v === null || v === undefined) return v ?? null;
  if (typeof v === 'bigint') return Number(v);
  if (typeof v !== 'object') return v;
  if (Array.isArray(v)) return v.map(simplifyNbt);
  if (!('type' in v) || !('value' in v) || Object.keys(v).length > 3) {
    return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, simplifyNbt(x)]));
  }
  const { type, value } = v;
  switch (type) {
    case 'compound':
      return Object.fromEntries(Object.entries(value).map(([k, x]) => [k, simplifyNbt(x)]));
    case 'list':
      return (value?.value || []).map((x) => simplifyNbt({ type: value.type, value: x }));
    case 'long':
      return longOf(value);
    case 'longArray':
      return value.map(longOf);
    case 'byteArray': case 'intArray': case 'shortArray':
      return [...value];
    case 'end':
      return null;
    default:
      return value;
  }
}

function longOf(value) {
  if (typeof value === 'bigint') return Number(value);
  if (Array.isArray(value)) return Number((BigInt(value[0]) << 32n) | (BigInt(value[1]) & 0xffffffffn));
  return Number(value);
}

// ---- clicks ------------------------------------------------------------------------------------
// mc-ai-e2e click specs carry the Mojang ClickType name; window_click wants its mode number.
export const CLICK_MODES = { PICKUP: 0, QUICK_MOVE: 1, SWAP: 2, CLONE: 3, THROW: 4, QUICK_CRAFT: 5, PICKUP_ALL: 6 };
export const OUTSIDE = -999;

// A raw window_click without client-side prediction: no changed slots and no cursor, so the server
// finds the client out of step and sends every slot and the cursor back (its truth, not a guess).
export function clickPacket(windowId, stateId, slot, button, type) {
  const mode = CLICK_MODES[type];
  if (mode === undefined) throw new Error(`unknown click type ${type}`);
  return { windowId, stateId: stateId ?? 0, slot, mouseButton: button, mode, changedSlots: [], cursorItem: undefined };
}

// The client's slot checks, word for word (lib/groovy/click.groovy).
export function checkClicks(clicks, slotCount, menuSize) {
  const bad = clicks.find((c) => c[0] !== OUTSIDE && (c[0] < 0 || c[0] >= slotCount));
  if (bad) {
    return `slot ${bad[0]} is outside this menu (0-${slotCount - 1}: ${menuSize} menu slots, then the player inventory); ` +
      'the offhand has no slot here, use --offhand to swap a slot with it';
  }
  return null;
}

// A click by item (op click_guarded) carries a guard {containerId, title, revision, size, slot,
// item: {id, count, name?, lore?}} taken when it was selected: the clicks go out only while that
// very menu is open unchanged (same window, title, revision (the count of its changes) and menu
// size) and the slot, one of the menu's own (below size, not the player inventory), holds that
// stack. `menu` is the open menu now ({containerId, title, revision, size, slotCount, item:
// itemInfo of guard.slot}) or null. The reason the click is not sent, or null.
export function staleGuard(guard, menu) {
  if (!guard) return 'a guarded click needs its guard';
  if (!menu) return 'the menu closed before the click was sent';
  if (menu.containerId !== guard.containerId || menu.title !== guard.title || menu.revision !== guard.revision
    || menu.size !== guard.size || !(Number.isInteger(guard.slot) && guard.slot >= 0 && guard.slot < menu.size
      && guard.slot < menu.slotCount)) return 'the menu changed before the click was sent';
  const want = guard.item || {}, now = menu.item;
  const same = now && now.id === want.id && now.count === want.count && (now.name ?? null) === (want.name ?? null)
    && JSON.stringify(now.lore ?? []) === JSON.stringify(want.lore ?? []);
  return same ? null : `slot ${guard.slot} changed before the click was sent`;
}

// ---- player inventory --------------------------------------------------------------------------
// mc-ai-e2e inventory indices (0-8 hotbar, 9-35 main, 36-39 armour feet..head, 40 offhand) -> the
// slots of mineflayer's inventory window (36-44 hotbar, 9-35 main, 5-8 head..feet, 45 offhand).
export function inventoryWindowSlot(i) {
  if (i >= 0 && i <= 8) return 36 + i;
  if (i >= 9 && i <= 35) return i;
  if (i >= 36 && i <= 39) return 8 - (i - 36);
  if (i === 40) return 45;
  return null;
}

// While a container is open, the server sends the player's own slots as the container's lower
// part (inventoryStart + 0-26 main, + 27-35 hotbar) and mineflayer keeps them only there.
export function containerInventorySlot(inventoryStart, i) {
  if (i >= 0 && i <= 8) return inventoryStart + 27 + i;
  if (i >= 9 && i <= 35) return inventoryStart + i - 9;
  return null;
}

// ---- registries --------------------------------------------------------------------------------
// Holder references arrive as numbers: the index into the registry the server sent during the
// configuration phase (registry_data), in the order it sent the entries.
export class Registries {
  constructor() { this.byId = new Map(); }
  add(packet) { this.byId.set(packet.id, (packet.entries || []).map((e) => e.key)); }
  name(registry, index) {
    const keys = this.byId.get(registry) || this.byId.get(`minecraft:${registry}`);
    const key = keys?.[index];
    return key == null ? `${registry}#${index}` : (key.includes(':') ? key : `minecraft:${key}`);
  }
}

// ---- data components ---------------------------------------------------------------------------
// One item's components on the wire (prismarine-item: [{type, data}] plus removedComponents) ->
// the DataComponentPatch as Mojang's codec writes it with JsonOps: "minecraft:<id>": value, and
// "!minecraft:<id>": {} for a removed default. ctx.registry(name, index) names holder ids,
// ctx.component(index) names data component types, ctx.item(slot) converts a nested stack.
const ns = (id) => (String(id).includes(':') ? String(id) : `minecraft:${id}`);
const dropEmpty = (o) => Object.fromEntries(Object.entries(o).filter(([, v]) => !(Array.isArray(v) && v.length === 0)));

export function componentValue(type, data, ctx) {
  switch (type) {
    case 'unbreakable':
      return {};
    case 'custom_data': case 'custom_name': case 'item_name':
      return simplifyNbt(data);
    case 'lore':
      return (data || []).map(simplifyNbt);
    case 'enchantments': case 'stored_enchantments':
      return Object.fromEntries((data?.enchantments || []).map((e) => [ctx.registry('enchantment', e.id), e.level]));
    case 'trim': {
      const ref = (h, reg, base) => (h?.[base] !== undefined ? ctx.registry(reg, h[base]) : simplifyNbt(h?.data ?? h));
      return { material: ref(data.material, 'trim_material', 'materialId'), pattern: ref(data.pattern, 'trim_pattern', 'patternId') };
    }
    case 'tooltip_display': {
      const out = {};
      if (data?.hideTooltip) out.hide_tooltip = true;
      if (data?.hiddenComponents?.length) out.hidden_components = data.hiddenComponents.map((i) => ns(ctx.component(i)));
      return out;
    }
    case 'custom_model_data':
      return dropEmpty({ floats: data.floats || [], flags: data.flags || [], strings: data.strings || [], colors: data.colors || [] });
    case 'bundle_contents': case 'charged_projectiles':
      return (data?.contents ?? data ?? []).map((s) => ctx.item(s)).filter(Boolean);
    case 'container':
      return (data?.contents ?? data ?? []).map((s, slot) => (s ? { slot, item: ctx.item(s) } : null))
        .filter((e) => e && e.item);
    default:
      return simplifyNbt(data);
  }
}

export function componentPatch(components, removed, ctx) {
  const out = {};
  for (const c of components || []) out[ns(c.type)] = componentValue(c.type, c.data, ctx);
  for (const r of removed || []) out[`!${ns(typeof r === 'number' ? ctx.component(r) : r)}`] = {};
  return out;
}

// ---- scoreboard --------------------------------------------------------------------------------
// mineflayer drops every score on 1.20.3+ (it checks the removed `action` field), so the host keeps
// this table from the raw packets. Sidebar lines as the vanilla client draws them: entries without
// a hidden (#) owner, highest score first, then by owner name, at most 15; text = team prefix +
// (the score's display name, else the owner) + team suffix.
export const SIDEBAR = 1;

export class ScoreTable {
  constructor() { this.objectives = new Map(); this.display = new Map(); this.scores = new Map(); this.teams = new Map(); }

  objective(p) {
    if (p.action === 1) { this.objectives.delete(p.name); this.scores.delete(p.name); return; }
    this.objectives.set(p.name, { name: p.name, displayText: p.displayText });
  }

  displaySlot(p) { if (p.name) this.display.set(p.position, p.name); else this.display.delete(p.position); }

  score(p) {
    if (!this.scores.has(p.scoreName)) this.scores.set(p.scoreName, new Map());
    this.scores.get(p.scoreName).set(p.itemName, { value: p.value, display: p.display_name ?? null });
  }

  reset(p) {
    for (const [objective, table] of this.scores) {
      if (p.objective_name == null || p.objective_name === objective) table.delete(p.entity_name);
    }
  }

  team(p) {
    const mode = p.mode;
    if (mode === 'remove' || mode === 1) { this.teams.delete(p.team); return; }
    const team = this.teams.get(p.team) || { players: new Set(), prefix: null, suffix: null };
    if (mode === 'add' || mode === 'change' || mode === 0 || mode === 2) { team.prefix = p.prefix ?? null; team.suffix = p.suffix ?? null; }
    for (const player of p.players || []) {
      if (mode === 'leave' || mode === 4) team.players.delete(player); else team.players.add(player);
    }
    this.teams.set(p.team, team);
  }

  teamOf(entry) {
    for (const team of this.teams.values()) if (team.players.has(entry)) return team;
    return null;
  }

  // text(nbt) -> plain string. Returns null without a sidebar objective.
  sidebar(text) {
    const name = this.display.get(SIDEBAR);
    const objective = name && this.objectives.get(name);
    if (!objective) return null;
    const rows = [...(this.scores.get(name) || new Map()).entries()].filter(([owner]) => !owner.startsWith('#'))
      .sort((a, b) => b[1].value - a[1].value || (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0)).slice(0, 15);
    return {
      title: text(objective.displayText) ?? name,
      lines: rows.map(([owner, s]) => {
        const team = this.teamOf(owner);
        const shown = s.display != null ? text(s.display) : owner;
        return { text: (team ? (text(team.prefix) ?? '') : '') + shown + (team ? (text(team.suffix) ?? '') : ''), score: s.value };
      }),
    };
  }
}

// ---- boss bars ---------------------------------------------------------------------------------
export const BOSS_COLORS = ['PINK', 'BLUE', 'RED', 'GREEN', 'YELLOW', 'PURPLE', 'WHITE'];
export const BOSS_OVERLAYS = ['PROGRESS', 'NOTCHED_6', 'NOTCHED_10', 'NOTCHED_12', 'NOTCHED_20'];

export function bossBarUpdate(bars, p) {
  const id = String(p.entityUUID);
  if (p.action === 1) { bars.delete(id); return; }
  const bar = bars.get(id) || { title: null, progress: 0, color: 'PINK', overlay: 'PROGRESS' };
  if (p.action === 0 || p.action === 3) bar.title = p.title;
  if (p.action === 0 || p.action === 2) bar.progress = p.health;
  if (p.action === 0 || p.action === 4) { bar.color = BOSS_COLORS[p.color] ?? String(p.color); bar.overlay = BOSS_OVERLAYS[p.dividers] ?? String(p.dividers); }
  bars.set(id, bar);
}

// ---- chat history ------------------------------------------------------------------------------
// The real client keeps 100 lines; the host keeps more so `chat --since-mark` loses none.
export class ChatLog {
  constructor(limit = 1000) { this.limit = limit; this.lines = []; this.seq = 0; }
  push(plain, json) {
    this.seq += 1;
    this.lines.push({ addedTime: this.seq, plain, json });
    if (this.lines.length > this.limit) this.lines.shift();
    return this.seq;
  }
  // newest first, as mc_chat_history returns them
  recent(limit, withJson) {
    return this.lines.slice(-Math.max(0, limit)).reverse().map((l) => (withJson ? { ...l } : { addedTime: l.addedTime, plain: l.plain }));
  }
  since(seq) { return this.lines.filter((l) => l.addedTime > seq); }
}

// ---- unix-socket request framing ---------------------------------------------------------------
// Requests are one JSON line each: {"calls": [{"op": ..., "player": ..., ...}, ...]}; the calls run
// in order and the first failure stops the rest. The answer is one line {"ok", "results": [...]}
// where each result is {"op", "ok", "value"|"error", "ms"}.
export function splitLines(buffer) {
  const parts = buffer.split('\n');
  const rest = parts.pop();
  return { lines: parts.filter((l) => l.trim()), rest };
}

export function encodeResponse(results) {
  return JSON.stringify({ ok: results.every((r) => r.ok), results },
    (k, v) => (typeof v === 'bigint' ? Number(v) : v)) + '\n';
}
