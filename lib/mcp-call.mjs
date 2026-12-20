#!/usr/bin/env node
// Minimal stdio MCP client for mcdev-mcp, used by `mc-ai-e2e mc` and `mc-ai-e2e shot`.
//
//   node mcp-call.mjs list                                  print tools/list as JSON
//   node mcp-call.mjs <tool> '<json args>' [<tool> '<json>']...   call tools in sequence, one session
//
// Env: MCDEV_DIR       npm prefix holding mcdev-mcp and @modelcontextprotocol/sdk (required)
//      DEBUGBRIDGE_PORT the run's DebugBridge port (required; never scanned)
//      OUT_DIR         where image content is saved (default: current directory)
// Text results go to stdout. Each call's timing goes to stderr as `== <tool> <ms> ms [isError]`.
// Exit status: 0 when every call succeeded, 1 when any returned isError, 2 on usage errors.
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const dir = process.env.MCDEV_DIR;
if (!dir || !process.env.DEBUGBRIDGE_PORT) {
  console.error('mcp-call: MCDEV_DIR and DEBUGBRIDGE_PORT must be set');
  process.exit(2);
}
const sdk = (p) => import(pathToFileURL(path.join(dir, 'node_modules/@modelcontextprotocol/sdk/dist/esm', p)).href);
const { Client } = await sdk('client/index.js');
const { StdioClientTransport } = await sdk('client/stdio.js');

const transport = new StdioClientTransport({
  command: process.execPath,
  args: [path.join(dir, 'node_modules/mcdev-mcp/dist/cli.js'), 'serve'],
  env: { ...process.env, MCDEV_RUN_COMMAND: '1' },
  stderr: 'inherit',
});
const client = new Client({ name: 'mc-ai-e2e', version: '0.1' });
await client.connect(transport);

const args = process.argv.slice(2);
const outDir = process.env.OUT_DIR || '.';
let failed = false;
if (args[0] === 'list') {
  console.log(JSON.stringify((await client.listTools()).tools, null, 2));
} else {
  for (let i = 0; i < args.length; i += 2) {
    const name = args[i];
    const started = Date.now();
    const result = await client.callTool(
      { name, arguments: JSON.parse(args[i + 1] || '{}') }, undefined, { timeout: 600000 });
    const ms = Date.now() - started;
    let n = 0;
    for (const c of result.content || []) {
      if (c.type === 'image') {
        fs.mkdirSync(outDir, { recursive: true });
        const ext = (c.mimeType || 'image/png').split('/')[1].replace('jpeg', 'jpg');
        const file = path.resolve(outDir, `${name}-${Date.now()}-${n++}.${ext}`);
        fs.writeFileSync(file, Buffer.from(c.data, 'base64'));
        console.log(`[image saved ${file}]`);
      } else {
        console.log(c.type === 'text' ? c.text : JSON.stringify(c));
      }
    }
    failed ||= Boolean(result.isError);
    console.error(`== ${name} ${ms} ms${result.isError ? ' isError' : ''}`);
  }
}
// mcdev-mcp ignores stdin EOF, so the SDK's close() would wait 2 s before its own SIGTERM.
try { if (transport.pid) process.kill(transport.pid, 'SIGTERM'); } catch { /* already gone */ }
await client.close();
process.exit(failed ? 1 : 0);
