// Unit tests of the bot host's pure conversions: node --test lib/players/test/convert.test.mjs
// (python3 -m unittest discover -s tests runs them too).
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  simplifyNbt, clickPacket, checkClicks, staleGuard, inventoryWindowSlot, containerInventorySlot, Registries, componentPatch,
  ScoreTable, bossBarUpdate, ChatLog, splitLines, encodeResponse,
} from '../convert.mjs';

const nbtString = (value) => ({ type: 'string', value });

test('NBT simplifies as NbtOps -> JsonOps does', () => {
  const v = { type: 'compound', value: {
    flag: { type: 'byte', value: 1 }, n: { type: 'long', value: [0, 5] }, s: nbtString('x'),
    list: { type: 'list', value: { type: 'string', value: ['a', 'b'] } },
    ints: { type: 'intArray', value: [1, 2] }, deep: { type: 'compound', value: { '': nbtString('y') } },
  } };
  assert.deepEqual(simplifyNbt(v), { flag: 1, n: 5, s: 'x', list: ['a', 'b'], ints: [1, 2], deep: { '': 'y' } });
  assert.equal(simplifyNbt(null), null);
  assert.equal(simplifyNbt({ type: 'long', value: [1, 0] }), 2 ** 32);
});

test('click packets carry no prediction', () => {
  assert.deepEqual(clickPacket(3, 7, 16, 40, 'SWAP'),
    { windowId: 3, stateId: 7, slot: 16, mouseButton: 40, mode: 2, changedSlots: [], cursorItem: undefined });
  assert.equal(clickPacket(1, 0, -999, 0, 'PICKUP').mode, 0);
  assert.equal(clickPacket(1, 0, 4, 0, 'PICKUP_ALL').mode, 6);
  assert.equal(clickPacket(1, 0, -999, 4, 'QUICK_CRAFT').mode, 5);
  assert.throws(() => clickPacket(1, 0, 0, 0, 'NOPE'));
  assert.equal(checkClicks([[-999, 0, 'PICKUP'], [62, 0, 'PICKUP']], 63, 27), null);
  assert.match(checkClicks([[63, 0, 'PICKUP']], 63, 27), /slot 63 is outside this menu \(0-62: 27 menu slots/);
});

test('inventory indices map to mineflayer window slots', () => {
  assert.deepEqual([0, 8, 9, 35, 36, 39, 40, 41].map(inventoryWindowSlot), [36, 44, 9, 35, 8, 5, 45, null]);
  assert.deepEqual([0, 8, 9, 35, 36].map((i) => containerInventorySlot(27, i)), [54, 62, 27, 53, null]);
});

test('registry references resolve by the order of registry_data', () => {
  const r = new Registries();
  r.add({ id: 'minecraft:trim_material', entries: [{ key: 'minecraft:amethyst' }, { key: 'copper' }] });
  assert.equal(r.name('trim_material', 0), 'minecraft:amethyst');
  assert.equal(r.name('minecraft:trim_material', 1), 'minecraft:copper');
  assert.equal(r.name('trim_material', 9), 'trim_material#9');
});

test('components become the codec form', () => {
  const r = new Registries();
  r.add({ id: 'minecraft:trim_material', entries: [{ key: 'minecraft:amethyst' }] });
  r.add({ id: 'minecraft:trim_pattern', entries: [{ key: 'minecraft:bolt' }] });
  r.add({ id: 'minecraft:enchantment', entries: [{ key: 'minecraft:aqua_affinity' }, { key: 'minecraft:sharpness' }] });
  const names = { 4: 'unbreakable', 11: 'lore', 13: 'enchantments' };
  const ctx = { registry: (reg, i) => r.name(reg, i), component: (i) => names[i], item: (s) => ({ id: `minecraft:${s.name}`, count: s.count }) };
  const patch = componentPatch([
    { type: 'trim', data: { material: { materialId: 0 }, pattern: { patternId: 0 } } },
    { type: 'enchantments', data: { enchantments: [{ id: 1, level: 3 }] } },
    { type: 'tooltip_display', data: { hideTooltip: false, hiddenComponents: [13, 4] } },
    { type: 'custom_name', data: { type: 'compound', value: { text: nbtString('Blade'), italic: { type: 'byte', value: 0 } } } },
    { type: 'lore', data: [nbtString('one')] },
    { type: 'unbreakable', data: undefined },
    { type: 'damage', data: 5 },
    { type: 'custom_model_data', data: { floats: [1.5], flags: [], strings: [], colors: [] } },
    { type: 'bundle_contents', data: { contents: [{ name: 'diamond', count: 3 }] } },
  ], ['food'], ctx);
  assert.deepEqual(patch, {
    'minecraft:trim': { material: 'minecraft:amethyst', pattern: 'minecraft:bolt' },
    'minecraft:enchantments': { 'minecraft:sharpness': 3 },
    'minecraft:tooltip_display': { hidden_components: ['minecraft:enchantments', 'minecraft:unbreakable'] },
    'minecraft:custom_name': { text: 'Blade', italic: 0 },
    'minecraft:lore': ['one'],
    'minecraft:unbreakable': {},
    'minecraft:damage': 5,
    'minecraft:custom_model_data': { floats: [1.5] },
    'minecraft:bundle_contents': [{ id: 'minecraft:diamond', count: 3 }],
    '!minecraft:food': {},
  });
  const hidden = componentPatch([{ type: 'tooltip_display', data: { hideTooltip: true, hiddenComponents: [] } }], [], ctx);
  assert.deepEqual(hidden, { 'minecraft:tooltip_display': { hide_tooltip: true } });
});

test('the score table draws the sidebar as the vanilla client does', () => {
  const t = new ScoreTable();
  const text = (v) => (v == null ? null : typeof v === 'string' ? v : v.value);
  assert.equal(t.sidebar(text), null);
  t.objective({ name: 'sb', action: 0, displayText: nbtString('Stats') });
  t.displaySlot({ position: 1, name: 'sb' });
  t.score({ itemName: 'beta', scoreName: 'sb', value: 2 });
  t.score({ itemName: 'alpha', scoreName: 'sb', value: 2 });
  t.score({ itemName: 'top', scoreName: 'sb', value: 9, display_name: nbtString('Top!') });
  t.score({ itemName: '#hidden', scoreName: 'sb', value: 99 });
  t.team({ team: 't', mode: 'add', prefix: nbtString('[P] '), suffix: nbtString(' *'), players: ['beta'] });
  assert.deepEqual(t.sidebar(text), { title: 'Stats', lines: [
    { text: 'Top!', score: 9 }, { text: 'alpha', score: 2 }, { text: '[P] beta *', score: 2 }] });
  t.reset({ entity_name: 'top', objective_name: undefined });
  t.team({ team: 't', mode: 'leave', players: ['beta'] });
  assert.deepEqual(t.sidebar(text).lines.map((l) => l.text), ['alpha', 'beta']);
  for (let i = 0; i < 20; i++) t.score({ itemName: `p${String(i).padStart(2, '0')}`, scoreName: 'sb', value: 0 });
  assert.equal(t.sidebar(text).lines.length, 15);
  t.objective({ name: 'sb', action: 1 });
  assert.equal(t.sidebar(text), null);
});

test('boss bars follow add, update and remove', () => {
  const bars = new Map();
  bossBarUpdate(bars, { entityUUID: 'u', action: 0, title: 'T', health: 0.5, color: 2, dividers: 1 });
  bossBarUpdate(bars, { entityUUID: 'u', action: 2, health: 0.25 });
  assert.deepEqual(bars.get('u'), { title: 'T', progress: 0.25, color: 'RED', overlay: 'NOTCHED_6' });
  bossBarUpdate(bars, { entityUUID: 'u', action: 1 });
  assert.equal(bars.size, 0);
});

test('chat history keeps its limit and numbers every line', () => {
  const log = new ChatLog(3);
  for (const s of ['a', 'b', 'c', 'd']) log.push(s, s);
  assert.deepEqual(log.recent(10, false), [{ addedTime: 4, plain: 'd' }, { addedTime: 3, plain: 'c' }, { addedTime: 2, plain: 'b' }]);
  assert.deepEqual(log.since(3).map((l) => l.plain), ['d']);
  assert.deepEqual(log.recent(1, true), [{ addedTime: 4, plain: 'd', json: 'd' }]);
});

test('request framing: complete lines only; one response line', () => {
  assert.deepEqual(splitLines('{"a":1}\n{"b"'), { lines: ['{"a":1}'], rest: '{"b"' });
  assert.deepEqual(splitLines('\n\n'), { lines: [], rest: '' });
  const line = encodeResponse([{ op: 'ping', ok: true, value: { n: 1n } }, { op: 'x', ok: false, error: 'e' }]);
  assert.ok(line.endsWith('\n'));
  assert.deepEqual(JSON.parse(line), { ok: false, results: [{ op: 'ping', ok: true, value: { n: 1 } }, { op: 'x', ok: false, error: 'e' }] });
});

test('a click by item goes out only into the unchanged menu it was selected in', () => {
  const item = { id: 'minecraft:emerald', count: 1, name: 'Buy', lore: ['Price: 5'] };
  const guard = { containerId: 3, title: 'Shop', revision: 7, size: 27, slot: 11, item };
  const menu = { containerId: 3, title: 'Shop', revision: 7, size: 27, slotCount: 63, item: { ...item, damage: 0 } };
  assert.equal(staleGuard(guard, menu), null);
  assert.equal(staleGuard({ ...guard, item: { id: 'minecraft:stone', count: 2 } }, { ...menu, item: { id: 'minecraft:stone', count: 2 } }), null);
  assert.equal(staleGuard(null, menu), 'a guarded click needs its guard');
  assert.equal(staleGuard(guard, null), 'the menu closed before the click was sent');
  for (const changed of [{ containerId: 4 }, { title: 'Bank' }, { revision: 8 }, { slotCount: 9 }, { size: 54 }]) {
    assert.equal(staleGuard(guard, { ...menu, ...changed }), 'the menu changed before the click was sent');
  }
  // only the menu's own slots: never one of the player inventory below it, whatever the guard says
  for (const slot of [27, 30, 62, -1, 1.5, '11', undefined]) {
    assert.equal(staleGuard({ ...guard, slot }, menu), 'the menu changed before the click was sent');
  }
  assert.equal(staleGuard({ ...guard, size: undefined }, menu), 'the menu changed before the click was sent');
  assert.equal(staleGuard({ ...guard, revision: undefined }, menu), 'the menu changed before the click was sent');
  for (const now of [null, { ...item, count: 2 }, { ...item, name: 'Sell' }, { ...item, lore: ['Price: 6'] },
    { id: 'minecraft:emerald', count: 1, lore: ['Price: 5'] }]) {
    assert.equal(staleGuard(guard, { ...menu, item: now }), 'slot 11 changed before the click was sent');
  }
});
