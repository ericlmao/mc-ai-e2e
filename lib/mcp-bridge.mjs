#!/usr/bin/env node
// Persistent MCP bridge for one mc-ai-e2e run, started by the run's supervisor once the client's
// DebugBridge port is up. It keeps one `mcdev-mcp serve` child connected over stdio (restarted
// when it dies) and serves tool calls on a unix socket, so `mc-ai-e2e mc` skips mcdev-mcp start-up.
//
// Protocol: newline-delimited JSON, one request line -> one response line per connection turn.
//   request  {"calls": [{"name": "mc_chat_history", "arguments": {...}}, ...], "out_dir": "..."}
//            {"ping": true}
//            {"fps_hold": true|false} -> keep the client at its full frame rate (a recording runs)
//            {"list_tools": true} -> {"ok": true, "tools": [{"name", "required": [...], "optional": [...]}]}
//   response {"ok": true|false, "results": [{"name", "ms", "isError", "content": [...]}], "error"?}
// Calls run in order; the first call that returns isError or throws ends the request. Image
// content is written to out_dir and replaced by {"type": "image", "file": "<path>"}.
//
// Idle throttle: after IDLE_AFTER_SECONDS without a tool call (and no fps_hold), the client's
// frame limit drops to IDLE_FPS (llvmpipe renders every frame on the CPU, so this is most of an
// idle run's CPU); the next tool call restores FPS before it runs. The client keeps ticking at
// 20 TPS down to 2 fps (it runs up to 10 ticks per frame), so the server never times it out.
//
// The camera's bridge (SERVER_PORT=lease) reads the one allowed server port from ALLOW_FILE
// ({"port": N}, written by the camera for the run that holds its lease) at every join; without
// that file no join is allowed.
//
// Env: MCDEV_DIR, DEBUGBRIDGE_PORT, SERVER_PORT (required), BRIDGE_SOCKET (required), ALLOW_FILE,
//      OUT_DIR (default image dir), FPS (default 10), IDLE_FPS (0 = never throttle),
//      IDLE_AFTER_SECONDS (default 15).
import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const { MCDEV_DIR: dir, DEBUGBRIDGE_PORT: bridgePort, SERVER_PORT: serverPort,
  BRIDGE_SOCKET: socketPath } = process.env;
if (!dir || !bridgePort || !serverPort || !socketPath) {
  console.error('mcp-bridge: MCDEV_DIR, DEBUGBRIDGE_PORT, SERVER_PORT and BRIDGE_SOCKET must be set');
  process.exit(2);
}
const log = (m) => console.error(`${new Date().toISOString().slice(11, 19)} mcp-bridge: ${m}`);
const sdk = (p) => import(pathToFileURL(path.join(dir, 'node_modules/@modelcontextprotocol/sdk/dist/esm', p)).href);
const { Client } = await sdk('client/index.js');
const { StdioClientTransport } = await sdk('client/stdio.js');

const fps = Number(process.env.FPS || 10);
const idleFps = Number(process.env.IDLE_FPS || 0);
const idleAfterMs = 1000 * Number(process.env.IDLE_AFTER_SECONDS || 15);
let client = null;      // connected Client, or null while (re)starting
let starting = null;    // promise of the running start()
let restarts = 0;

async function start() {
  const transport = new StdioClientTransport({
    command: process.execPath,
    args: [path.join(dir, 'node_modules/mcdev-mcp/dist/cli.js'), 'serve'],
    env: { ...process.env, MCDEV_RUN_COMMAND: '1' },
    stderr: 'inherit',
  });
  const c = new Client({ name: 'mc-ai-e2e-bridge', version: '0.1' });
  c.onclose = () => {
    if (client === c) {
      log('mcdev-mcp exited; restarting it on the next request');
      client = null;
    }
  };
  await c.connect(transport);
  c.transportRef = transport;
  const r = await c.callTool({ name: 'mc_connect', arguments: { port: Number(bridgePort) } },
    undefined, { timeout: 60000 });
  log(`mcdev-mcp ${restarts > 1 ? 're' : ''}started (pid ${transport.pid}); mc_connect ` +
      `${r.isError ? 'failed: ' + JSON.stringify(r.content) : 'ok'}`);
  client = c;
  return c;
}

async function ensureClient() {
  if (client) return client;
  if (!starting) {
    const delay = restarts++ > 0 ? Math.min(5000, 250 * restarts) : 0;
    starting = new Promise((r) => setTimeout(r, delay)).then(start).finally(() => { starting = null; });
  }
  return starting;
}

// Defence in depth: the CLI applies the same guard before sending.
function guard(name, args) {
  if (name === 'mc_connect' && args.port !== undefined && Number(args.port) !== Number(bridgePort)) {
    return `mc_connect port ${args.port} is not this run's bridge ${bridgePort}`;
  }
  if (name === 'mc_join_server') {
    let allowed = serverPort;
    if (serverPort === 'lease') {
      try { allowed = String(JSON.parse(fs.readFileSync(process.env.ALLOW_FILE, 'utf8')).port); } catch {
        return 'mc_join_server: the camera is not leased to any run';
      }
    }
    const address = String(args.address || '');
    const i = address.lastIndexOf(':');
    const host = i < 0 ? address : address.slice(0, i);
    const port = i < 0 ? '' : address.slice(i + 1);
    if (!['127.0.0.1', 'localhost'].includes(host) || port !== allowed) {
      return `mc_join_server may only target 127.0.0.1:${allowed}, not ${JSON.stringify(address)}`;
    }
  }
  return null;
}

let lastCall = Date.now();
let throttled = false;  // the client runs at idleFps
let hold = process.env.FPS_HOLD === '1';  // a recording runs: stay at full fps
let busy = false;       // a request is being served

async function setFps(limit) {
  const c = await ensureClient();
  const r = await c.callTool({ name: 'mc_execute', arguments: {
    code: `sync { mc.getFramerateLimitTracker().setFramerateLimit(${limit}) }; return ${limit}` } },
  undefined, { timeout: 30000 });
  if (r.isError) throw new Error(`frame limit ${limit}: ${JSON.stringify(r.content).slice(0, 200)}`);
}

async function wake(needsFrame) {
  if (!throttled) return;
  throttled = false;
  await setFps(fps);
  log(`frame limit back to ${fps} fps`);
  // the last frame is up to 1/idleFps old: let one frame at the full rate render first
  if (needsFrame) await new Promise((r) => setTimeout(r, Math.ceil(1000 / idleFps) + Math.ceil(2000 / fps)));
}

if (idleFps > 0) {
  setInterval(() => {
    if (throttled || hold || busy || !client || Date.now() - lastCall < idleAfterMs) return;
    throttled = true;
    queue = queue.then(() => (hold || busy || Date.now() - lastCall < idleAfterMs ? (throttled = false)
      : setFps(idleFps).then(() => log(`idle: frame limit ${idleFps} fps`))))
      .catch((e) => { throttled = false; log(`idle throttle failed: ${e.message || e}`); });
  }, 1000).unref();
}

async function handle(request) {
  if (request.fps_hold !== undefined) {
    hold = Boolean(request.fps_hold);
    if (hold) await wake(true);
    lastCall = Date.now();
    return { ok: true, hold };
  }
  if (request.ping) {
    await ensureClient();
    return { ok: true, pong: true, restarts: Math.max(0, restarts - 1) };
  }
  if (request.list_tools) {
    const c = await ensureClient();
    const { tools } = await c.listTools();
    return { ok: true, tools: tools.map((t) => {
      const required = t.inputSchema?.required || [];
      const all = Object.keys(t.inputSchema?.properties || {});
      return { name: t.name, required, optional: all.filter((k) => !required.includes(k)) };
    }) };
  }
  const outDir = request.out_dir || process.env.OUT_DIR || '.';
  const results = [];
  await wake((request.calls || []).some((c) => c.name === 'mc_screenshot' || c.name === 'mc_record_video'));
  for (const call of request.calls || []) {
    const args = call.arguments || {};
    const refused = guard(call.name, args);
    if (refused) return { ok: false, results, error: refused };
    const started = Date.now();
    let result;
    try {
      const c = await ensureClient();
      result = await c.callTool({ name: call.name, arguments: args }, undefined, { timeout: 600000 });
    } catch (e) {
      return { ok: false, results, error: `${call.name}: ${e.message || e}` };
    }
    let n = 0;
    const content = (result.content || []).map((item) => {
      if (item.type !== 'image') return item;
      fs.mkdirSync(outDir, { recursive: true });
      const ext = (item.mimeType || 'image/png').split('/')[1].replace('jpeg', 'jpg');
      const file = path.resolve(outDir, `${call.name}-${Date.now()}-${n++}.${ext}`);
      fs.writeFileSync(file, Buffer.from(item.data, 'base64'));
      return { type: 'image', file };
    });
    results.push({ name: call.name, ms: Date.now() - started, isError: Boolean(result.isError), content });
    if (result.isError) return { ok: false, results };
  }
  return { ok: true, results };
}

// One request at a time: mcdev-mcp holds a single DebugBridge session.
let queue = Promise.resolve();
const server = net.createServer((sock) => {
  let buffer = '';
  sock.setEncoding('utf8');
  sock.on('error', () => {});
  sock.on('data', (chunk) => {
    buffer += chunk;
    let nl;
    while ((nl = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, nl);
      buffer = buffer.slice(nl + 1);
      queue = queue.then(async () => {
        let response;
        busy = true;
        try {
          response = await handle(JSON.parse(line));
        } catch (e) {
          response = { ok: false, results: [], error: `bad request: ${e.message || e}` };
        } finally {
          busy = false;
          lastCall = Date.now();
        }
        if (!sock.destroyed) sock.write(JSON.stringify(response) + '\n');
      });
    }
  });
});

try { fs.unlinkSync(socketPath); } catch { /* not there */ }
process.umask(0o177); // the socket is created 0600
await ensureClient();
server.listen(socketPath, () => log(`listening on ${socketPath}`));

const shutdown = () => {
  try { fs.unlinkSync(socketPath); } catch { /* gone */ }
  const pid = client?.transportRef?.pid;
  try { if (pid) process.kill(pid, 'SIGTERM'); } catch { /* gone */ }
  process.exit(0);
};
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
