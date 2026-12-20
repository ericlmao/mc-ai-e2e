// Unit tests of the bot host's world maths and parsing: node --test lib/players/test/world.test.mjs
// (python3 -m unittest discover -s tests runs them too).
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  mcAngles, mineflayerAngles, lookAngles, faceId, placedPosition, faceCursor, visibleFace, componentText, signText,
  bookPages, parseDialog, pickButton, inputValues, fillTemplate, toNbt, checkConditions, stateMatches, blockState,
} from '../world.mjs';

const close = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) < eps, `${a} != ${b}`);

test('mineflayer angles convert to Minecraft degrees and back', () => {
  assert.deepEqual(mcAngles(Math.PI, 0), { yaw: 0, pitch: 0 });            // facing south
  assert.deepEqual(mcAngles(Math.PI / 2, 0), { yaw: 90, pitch: 0 });       // west
  assert.deepEqual(mcAngles(0, -Math.PI / 4), { yaw: 180, pitch: 45 });     // north, looking down
  assert.deepEqual(mcAngles(3 * Math.PI / 2, 0), { yaw: -90, pitch: 0 });  // east
  for (const [y, p] of [[0, 0], [45, 30], [-135, -60], [179, 89]]) {
    const m = mineflayerAngles(y, p);
    const back = mcAngles(m.yaw, m.pitch);
    close(back.yaw, y, 0.051); close(back.pitch, p, 0.051);
  }
});

test('look angles from an eye to a point match the client', () => {
  const eye = { x: 0, y: 0, z: 0 };
  assert.deepEqual(lookAngles(eye, { x: 0, y: 0, z: 1 }), { yaw: 0, pitch: 0 });
  close(lookAngles(eye, { x: -1, y: 0, z: 0 }).yaw, 90);
  close(lookAngles(eye, { x: 1, y: 0, z: 0 }).yaw, -90);
  close(lookAngles(eye, { x: 0, y: 0, z: -1 }).yaw, 180);
  close(lookAngles(eye, { x: 0, y: -1, z: 1 }).pitch, 45);
});

test('block faces: ids, the placed block, the cursor and the face seen from the eye', () => {
  assert.equal(faceId('up'), 1); assert.equal(faceId('EAST'), 5);
  assert.throws(() => faceId('top'), /face must be one of/);
  assert.deepEqual(placedPosition(1, 2, 3, 'up'), { x: 1, y: 3, z: 3 });
  assert.deepEqual(placedPosition(1, 2, 3, 'north'), { x: 1, y: 2, z: 2 });
  assert.deepEqual(faceCursor('west'), { x: 0, y: 0.5, z: 0.5 });
  assert.deepEqual(faceCursor('up'), { x: 0.5, y: 1, z: 0.5 });
  assert.equal(visibleFace({ x: 0.5, y: 5, z: 0.5 }, 0, 0, 0), 'up');
  assert.equal(visibleFace({ x: 5, y: 0.5, z: 0.6 }, 0, 0, 0), 'east');
  assert.equal(visibleFace({ x: 0.5, y: 1.6, z: -3 }, 0, 0, 0), 'north');
});

test('text components, signs and books read as plain text', () => {
  assert.equal(componentText({ text: 'a', extra: [{ text: 'b' }, 'c'] }), 'abc');
  assert.equal(componentText({ translate: 'gui.ok' }), 'gui.ok');
  assert.equal(componentText([{ '': 'x' }, 'y']), 'xy');
  assert.deepEqual(signText({ front_text: { messages: ['Hello', '{"text":"World"}', '', ''] }, is_waxed: 0 }),
    { front: ['Hello', 'World', '', ''], back: ['', '', '', ''], waxed: false });
  assert.equal(signText({ Items: [] }), null);
  assert.deepEqual(bookPages({ title: 'Guide', author: 'Op', pages: [{ content: 'one' }, { content: { text: 'two' } }] }),
    { title: 'Guide', author: 'Op', pages: ['one', 'two'] });
});

const multi = {
  type: 'minecraft:multi_action', title: 'Pick one', body: { type: 'minecraft:plain_message', contents: 'Choose' },
  inputs: [{ type: 'minecraft:text', key: 'who', label: 'Name', initial: 'Ann' }, { type: 'minecraft:boolean', key: 'ok', label: 'OK' }],
  actions: [{ label: 'Hi', action: { type: 'run_command', command: 'me waves' } },
    { label: { text: 'Greet' }, action: { type: 'dynamic/run_command', template: 'me greets $(who) $(ok)' } },
    { label: 'Ping', action: { type: 'minecraft:custom', id: 'example:ping', payload: { n: 1 } } }],
  exit_action: { label: 'Back' },
};

test('dialogs parse into body, inputs and buttons with their actions', () => {
  const d = parseDialog(multi);
  assert.equal(d.type, 'multi_action'); assert.equal(d.title, 'Pick one'); assert.deepEqual(d.body, ['Choose']);
  assert.deepEqual(d.buttons.map((b) => b.label), ['Hi', 'Greet', 'Ping', 'Back']);
  assert.deepEqual(d.buttons[2].action, { type: 'custom', id: 'example:ping', payload: { n: 1 } });
  assert.equal(d.buttons[3].exit, true);
  assert.deepEqual(inputValues(d.inputs, { who: 'Zed' }), { who: 'Zed', ok: false });
  assert.equal(fillTemplate(d.buttons[1].action.template, inputValues(d.inputs)), 'me greets Ann false');
  const notice = parseDialog({ type: 'minecraft:notice', title: 'N' });
  assert.deepEqual(notice.buttons, [{ label: 'OK', action: null }]);
  const conf = parseDialog({ type: 'confirmation', title: 'C', yes: { label: 'Sure' }, no: { label: 'Nope' } });
  assert.deepEqual(conf.buttons.map((b) => b.label), ['Sure', 'Nope']);
  assert.equal(pickButton(d.buttons, 'Gre').label, 'Greet');
  assert.equal(pickButton(d.buttons, 'Hi', 1), null);
  assert.equal(parseDialog(null), null);
});

test('custom click payloads become typed NBT', () => {
  assert.deepEqual(toNbt({ n: 1, s: 'x', b: true, f: 1.5 }), { type: 'compound', name: '', value: {
    n: { type: 'int', value: 1 }, s: { type: 'string', value: 'x' }, b: { type: 'byte', value: 1 }, f: { type: 'double', value: 1.5 } } });
  assert.deepEqual(toNbt(['a', 'b']), { type: 'list', value: { type: 'string', value: ['a', 'b'] } });
});

test('wait conditions decide on a snapshot', () => {
  const snap = { chat: ['<a> hello there'], screen: { open: true, title: 'Season Vaults' }, actionbar: 'Charged', title: null,
    subtitle: null, entities: [{ type: 'minecraft:pig', name: null, distance: 3 }],
    block: { name: 'redstone_lamp', props: { lit: true } }, item: { id: 'minecraft:chest', count: 1 } };
  assert.deepEqual(checkConditions({ chat: 'hel+o', screen: 'Vaults', actionbar: '^Char' }, snap), []);
  assert.deepEqual(checkConditions({ screen: 'closed', title: 'Season' }, snap), ['screen', 'title']);
  assert.deepEqual(checkConditions({ entity: { type: 'minecraft:pig', range: 2 } }, snap), ['entity']);
  assert.deepEqual(checkConditions({ entity: { type: 'minecraft:cow', absent: true } }, snap), []);
  assert.deepEqual(checkConditions({ block: { is: 'redstone_lamp[lit=true]' }, slot: { item: 'minecraft:chest', count: 1 } }, snap), []);
  assert.deepEqual(checkConditions({ slot: { item: 'empty' }, hudTitle: 'x' }, snap), ['hudTitle', 'slot']);
  assert.ok(stateMatches('minecraft:oak_sign', 'oak_sign', { rotation: 8 }));
  assert.ok(!stateMatches('lever[powered=true]', 'lever', { powered: false }));
  assert.equal(blockState('lever', { powered: true, face: 'wall' }), 'minecraft:lever[face=wall,powered=true]');
});
