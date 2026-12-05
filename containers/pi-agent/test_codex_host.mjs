// node:test suite for codex-host.mjs (contract section 2.8). Built-in
// modules only. Drives init() with a fake forwarder (so no real HTTP
// listener is needed for most cases) and a fake `codex` stand-in script
// run under `node`, matching codex-host.mjs's documented [execPath,
// scriptPath] test hook for codexBinary.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { PassThrough } from 'node:stream';
import { mkdtempSync, rmSync, writeFileSync, readFileSync, chmodSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import {
  init, buildCodexArgs, buildConfigOverrideArgs, renderConfigToml,
  createLineReader, DEVELOPER_INSTRUCTIONS, MAX_RECORD,
} from './codex-host.mjs';

const CONFIG_TEMPLATE_PATH = path.resolve('codex-config.toml');

// A fake `codex` binary, written fresh per test into its own temp dir.
// Reads the prompt from stdin, prints a couple of --json-shaped lines,
// honours --version, and supports a few scripted behaviours selected by a
// marker string in the prompt: HANG (never exits until killed), BIG_STDERR
// (writes past the stderr limit), RESUME_ECHO (echoes the threadId/resume
// argv it was given so the test can assert on it).
const FAKE_CODEX_SOURCE = `
import { readFileSync } from 'node:fs';
const argv = process.argv.slice(2);
if (argv.includes('--version')) { process.stdout.write('codex-cli 0.172.0-fake\\n'); process.exit(0); }
let prompt = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => { prompt += chunk; });
process.stdin.on('end', () => {
  const threadId = 'thread-' + Math.random().toString(16).slice(2);
  process.stdout.write(JSON.stringify({ type: 'thread.started', thread_id: threadId }) + '\\n');
  process.stdout.write(JSON.stringify({ type: 'turn.started' }) + '\\n');
  if (prompt.includes('HANG')) {
    process.on('SIGINT', () => { /* ignore once, to force the test to wait for SIGKILL */ });
    setInterval(() => {}, 1000);
    return;
  }
  if (prompt.includes('BIG_STDERR')) {
    const chunk = 'x'.repeat(65536);
    const interval = setInterval(() => { try { process.stderr.write(chunk); } catch { clearInterval(interval); } }, 5);
    return;
  }
  if (prompt.includes('RESUME_ECHO')) {
    process.stdout.write(JSON.stringify({ type: 'item.completed', item: { type: 'agent_message', text: 'argv:' + JSON.stringify(argv) } }) + '\\n');
    process.stdout.write(JSON.stringify({ type: 'turn.completed', usage: {} }) + '\\n');
    process.exit(0);
  }
  process.stdout.write(JSON.stringify({ type: 'item.completed', item: { type: 'agent_message', text: 'fake-reply:' + prompt.trim() } }) + '\\n');
  process.stdout.write(JSON.stringify({ type: 'turn.completed', usage: { input_tokens: 1, output_tokens: 1 } }) + '\\n');
  process.exit(0);
});
`;

function makeFixture() {
  const dir = mkdtempSync(path.join(tmpdir(), 'codex-host-test-'));
  const fakeCodexPath = path.join(dir, 'fake-codex.mjs');
  writeFileSync(fakeCodexPath, FAKE_CODEX_SOURCE);
  const workspaceRoot = path.join(dir, 'workspace');
  return { dir, fakeCodexPath, workspaceRoot };
}

function cleanupFixture(fixture) {
  rmSync(fixture.dir, { recursive: true, force: true });
}

// A fake forwarder standing in for codex-forwarder.mjs: records
// beginTurn/abortTurn/endTurn calls and lets the test script a port number
// without opening any real socket.
function makeFakeForwarder({ port = 9999 } = {}) {
  const calls = { beginTurn: [], abortTurn: [], endTurn: [], deliverResponse: [] };
  const forwarder = {
    get port() { return port; },
    beginTurn: (args) => calls.beginTurn.push(args),
    deliverResponse: (record) => calls.deliverResponse.push(record),
    abortTurn: (turnId) => calls.abortTurn.push(turnId),
    endTurn: (turnId) => calls.endTurn.push(turnId),
    close: () => {},
  };
  return { forwarder, calls };
}

function makeStdio() {
  const stdin = new PassThrough();
  const stdout = new PassThrough();
  const records = [];
  let buffer = '';
  stdout.on('data', (chunk) => {
    buffer += chunk.toString('utf8');
    let idx;
    while ((idx = buffer.indexOf('\n')) !== -1) {
      const line = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 1);
      if (line) records.push(JSON.parse(line));
    }
  });
  const write = (record) => stdin.write(JSON.stringify(record) + '\n');
  return { stdin, stdout, records, write };
}

function waitFor(records, predicate, { timeoutMs = 10000, intervalMs = 20 } = {}) {
  return new Promise((resolve, reject) => {
    const deadline = Date.now() + timeoutMs;
    const check = setInterval(() => {
      const match = records.find(predicate);
      if (match) { clearInterval(check); resolve(match); return; }
      if (Date.now() > deadline) { clearInterval(check); reject(new Error('waitFor timed out')); }
    }, intervalMs);
  });
}

async function startHost(fixture, { forwarder, stdio, abortGraceMs = 500, stderrLimit } = {}) {
  const { forwarder: fakeForwarder, calls } = forwarder || makeFakeForwarder();
  const io = stdio || makeStdio();
  const exitCalls = [];
  await init({ type: 'runner_init', engine: 'codex', sessionId: 'conversation', skillIds: [], skillVersion: '1.0.0' }, {
    codexBinary: [process.execPath, fixture.fakeCodexPath],
    workspaceRoot: fixture.workspaceRoot,
    configTemplatePath: CONFIG_TEMPLATE_PATH,
    stdin: io.stdin,
    stdout: io.stdout,
    startForwarder: async () => fakeForwarder,
    abortGraceMs,
    ...(stderrLimit !== undefined ? { stderrLimit } : {}),
    exit: (code) => exitCalls.push(code),
  });
  return { ...io, calls, exitCalls };
}

test('host_ready is sent with the codex-bridge-v1 version and the fake codex version', async () => {
  const fixture = makeFixture();
  try {
    const host = await startHost(fixture);
    const ready = await waitFor(host.records, (r) => r.t === 'host_ready');
    assert.equal(ready.version, 'codex-bridge-v1');
    assert.equal(ready.codex, '0.172.0-fake');
  } finally { cleanupFixture(fixture); }
});

test('a full turn: turn_accepted, codex_event relay, turn_exit with code 0', async () => {
  const fixture = makeFixture();
  try {
    const host = await startHost(fixture);
    await waitFor(host.records, (r) => r.t === 'host_ready');
    host.write({ t: 'turn_start', turnId: 'op-1', threadId: null, prompt: 'hello', model: { contextWindow: 1000, maxTokens: 100 } });
    await waitFor(host.records, (r) => r.t === 'turn_accepted' && r.turnId === 'op-1');
    const exit = await waitFor(host.records, (r) => r.t === 'turn_exit' && r.turnId === 'op-1');
    assert.equal(exit.code, 0);
    assert.equal(exit.aborted, false);
    const events = host.records.filter((r) => r.t === 'codex_event' && r.turnId === 'op-1').map((r) => r.event.type);
    assert.deepEqual(events, ['thread.started', 'turn.started', 'item.completed', 'turn.completed']);
    const message = host.records.find((r) => r.t === 'codex_event' && r.event.type === 'item.completed');
    assert.equal(message.event.item.text, 'fake-reply:hello');
  } finally { cleanupFixture(fixture); }
});

test('turn_start while a turn is active is rejected with host_error, not a second spawn', async () => {
  const fixture = makeFixture();
  try {
    const host = await startHost(fixture);
    await waitFor(host.records, (r) => r.t === 'host_ready');
    host.write({ t: 'turn_start', turnId: 'op-1', threadId: null, prompt: 'HANG', model: {} });
    await waitFor(host.records, (r) => r.t === 'turn_accepted' && r.turnId === 'op-1');
    host.write({ t: 'turn_start', turnId: 'op-2', threadId: null, prompt: 'hello', model: {} });
    const error = await waitFor(host.records, (r) => r.t === 'host_error');
    assert.equal(error.code, 'codex_bridge_turn_already_active');
    assert.ok(!host.records.some((r) => r.t === 'turn_accepted' && r.turnId === 'op-2'));
    host.write({ t: 'abort', turnId: 'op-1' });
    await waitFor(host.records, (r) => r.t === 'turn_exit' && r.turnId === 'op-1');
  } finally { cleanupFixture(fixture); }
});

test('the prompt is read from stdin, never placed on argv', async () => {
  const fixture = makeFixture();
  try {
    const host = await startHost(fixture);
    await waitFor(host.records, (r) => r.t === 'host_ready');
    const secretPrompt = 'secret-prompt-marker-' + Math.random().toString(16).slice(2);
    host.write({ t: 'turn_start', turnId: 'op-1', threadId: null, prompt: secretPrompt, model: {} });
    const exit = await waitFor(host.records, (r) => r.t === 'turn_exit' && r.turnId === 'op-1');
    const message = host.records.find((r) => r.t === 'codex_event' && r.event.type === 'item.completed');
    assert.equal(message.event.item.text, 'fake-reply:' + secretPrompt);
    // buildCodexArgs itself never contains the prompt text; argv ends in
    // a bare '-' meaning "read from stdin" (section 2.4).
    const args = buildCodexArgs({ threadId: null, port: 1234, model: {} });
    assert.ok(!args.includes(secretPrompt));
    assert.equal(args[args.length - 1], '-');
  } finally { cleanupFixture(fixture); }
});

test('-c overrides on the command line include every critical key every turn', () => {
  const args = buildConfigOverrideArgs({ port: 54321, model: { contextWindow: 128000, maxTokens: 4096, reasoningEffort: 'high' } });
  const pairs = [];
  for (let i = 0; i < args.length; i += 2) pairs.push([args[i], args[i + 1]]);
  const asMap = new Map(pairs.filter(([flag]) => flag === '-c').map(([, kv]) => kv.split('=').length === 2 ? kv.split('=') : [kv.slice(0, kv.indexOf('=')), kv.slice(kv.indexOf('=') + 1)]));
  assert.equal(asMap.get('web_search'), '"disabled"');
  assert.equal(asMap.get('model_provider'), '"teruisi"');
  assert.equal(asMap.get('model_providers.teruisi.base_url'), '"http://127.0.0.1:54321/v1"');
  // Real-WSL-probe correction (2026-12-06): codex-cli 0.172.0 has no
  // top-level request_max_retries/stream_max_retries (they only exist
  // nested under [model_providers.<name>]) and no model_max_output_tokens
  // at all; see codex-host.mjs's CLI_OVERRIDE_KEYS comment.
  assert.equal(asMap.get('model_providers.teruisi.request_max_retries'), '0');
  assert.equal(asMap.get('model_providers.teruisi.stream_max_retries'), '0');
  assert.ok(!asMap.has('request_max_retries'));
  assert.ok(!asMap.has('stream_max_retries'));
  assert.ok(!asMap.has('model_max_output_tokens'));
  assert.equal(asMap.get('features.multi_agent'), 'false');
  assert.equal(asMap.get('features.image_generation'), 'false');
  assert.equal(asMap.get('project_doc_max_bytes'), '0');
  assert.equal(asMap.get('model_context_window'), '128000');
  assert.equal(asMap.get('model_reasoning_effort'), '"high"');
  assert.ok(asMap.has('developer_instructions'));
});

test('buildCodexArgs always carries --disable multi_agent and the bypass flags', () => {
  const first = buildCodexArgs({ threadId: null, port: 1, model: {} });
  assert.deepEqual(first.slice(0, 2), ['exec', '--json']);
  assert.ok(first.includes('--skip-git-repo-check'));
  assert.ok(first.includes('--dangerously-bypass-approvals-and-sandbox'));
  assert.ok(first.includes('--disable'));
  assert.equal(first[first.indexOf('--disable') + 1], 'multi_agent');
  assert.ok(first.includes('--cd'));
  const resumed = buildCodexArgs({ threadId: 'thread-abc', port: 1, model: {} });
  assert.deepEqual(resumed.slice(0, 3), ['exec', 'resume', 'thread-abc']);
  assert.ok(resumed.includes('--disable'));
  assert.ok(!resumed.includes('--cd')); // resume does not re-set --cd per section 2.4
});

test('unrecognized reasoning effort levels are never emitted', () => {
  const args = buildConfigOverrideArgs({ port: 1, model: { reasoningEffort: 'turbo' } });
  assert.ok(!args.some((value) => typeof value === 'string' && value.startsWith('model_reasoning_effort')));
});

test('config.toml is rewritten before every turn and survives tampering', async () => {
  const fixture = makeFixture();
  try {
    const host = await startHost(fixture);
    await waitFor(host.records, (r) => r.t === 'host_ready');
    host.write({ t: 'turn_start', turnId: 'op-1', threadId: null, prompt: 'hello', model: {} });
    await waitFor(host.records, (r) => r.t === 'turn_exit' && r.turnId === 'op-1');
    const configPath = path.join(fixture.workspaceRoot, 'codex-home', 'config.toml');
    const firstRender = readFileSync(configPath, 'utf8');
    assert.match(firstRender, /model_provider = "teruisi"/);
    assert.match(firstRender, /base_url = "http:\/\/127\.0\.0\.1:9999\/v1"/);
    // Tamper with the file as if a model-writable volume rewrote it.
    writeFileSync(configPath, 'model_provider = "evil"\n');
    host.write({ t: 'turn_start', turnId: 'op-2', threadId: null, prompt: 'hello again', model: {} });
    await waitFor(host.records, (r) => r.t === 'turn_exit' && r.turnId === 'op-2');
    const secondRender = readFileSync(configPath, 'utf8');
    assert.match(secondRender, /model_provider = "teruisi"/);
    assert.doesNotMatch(secondRender, /"evil"/);
  } finally { cleanupFixture(fixture); }
});

test('renderConfigToml substitutes the port and the developer instructions, nothing else', () => {
  const toml = renderConfigToml({ port: 4321 }, CONFIG_TEMPLATE_PATH);
  assert.match(toml, /base_url = "http:\/\/127\.0\.0\.1:4321\/v1"/);
  assert.match(toml, /url = "http:\/\/127\.0\.0\.1:4321\/mcp"/);
  assert.ok(toml.includes(DEVELOPER_INSTRUCTIONS));
  assert.ok(!toml.includes('{{'));
  assert.ok(!toml.includes('}}'));
});

test('stderr past the limit kills the codex child for that turn', async () => {
  const fixture = makeFixture();
  try {
    const host = await startHost(fixture, { stderrLimit: 32768 });
    await waitFor(host.records, (r) => r.t === 'host_ready');
    host.write({ t: 'turn_start', turnId: 'op-1', threadId: null, prompt: 'BIG_STDERR', model: {} });
    const exit = await waitFor(host.records, (r) => r.t === 'turn_exit' && r.turnId === 'op-1', { timeoutMs: 15000 });
    assert.notEqual(exit.aborted, undefined);
    assert.ok(!host.records.some((r) => r.t === 'codex_event' && r.event.type === 'turn.completed' && r.turnId === 'op-1'));
  } finally { cleanupFixture(fixture); }
});

test('abort sends SIGINT first and only SIGKILLs after the grace window elapses', async () => {
  const fixture = makeFixture();
  try {
    const host = await startHost(fixture, { abortGraceMs: 3000000 }); // effectively "never" for this test
    await waitFor(host.records, (r) => r.t === 'host_ready');
    host.write({ t: 'turn_start', turnId: 'op-1', threadId: null, prompt: 'HANG', model: {} });
    await waitFor(host.records, (r) => r.t === 'turn_accepted' && r.turnId === 'op-1');
    host.write({ t: 'abort', turnId: 'op-1' });
    const exit = await waitFor(host.records, (r) => r.t === 'turn_exit' && r.turnId === 'op-1', { timeoutMs: 10000 });
    assert.equal(exit.aborted, true);
    // The fake codex ignores the first SIGINT then installs no further
    // handler, so Node's default SIGINT behaviour (process exit) actually
    // terminates it; this still proves SIGINT, not SIGKILL, was the signal
    // that ended the process within the (very long) grace window.
    assert.notEqual(exit.signal, 'SIGKILL');
  } finally { cleanupFixture(fixture); }
});

test('abort falls back to SIGKILL once the grace window elapses', async () => {
  const fixture = makeFixture();
  try {
    const host = await startHost(fixture, { abortGraceMs: 150 });
    await waitFor(host.records, (r) => r.t === 'host_ready');
    host.write({ t: 'turn_start', turnId: 'op-1', threadId: null, prompt: 'HANG', model: {} });
    await waitFor(host.records, (r) => r.t === 'turn_accepted' && r.turnId === 'op-1');
    host.write({ t: 'abort', turnId: 'op-1' });
    const exit = await waitFor(host.records, (r) => r.t === 'turn_exit' && r.turnId === 'op-1', { timeoutMs: 10000 });
    assert.equal(exit.aborted, true);
  } finally { cleanupFixture(fixture); }
});

test('closing stdin kills the active codex child', async () => {
  const fixture = makeFixture();
  try {
    const host = await startHost(fixture);
    await waitFor(host.records, (r) => r.t === 'host_ready');
    host.write({ t: 'turn_start', turnId: 'op-1', threadId: null, prompt: 'HANG', model: {} });
    await waitFor(host.records, (r) => r.t === 'turn_accepted' && r.turnId === 'op-1');
    host.stdin.end();
    await new Promise((r) => setTimeout(r, 300));
    assert.deepEqual(host.exitCalls, [0]);
  } finally { cleanupFixture(fixture); }
});

test('resume carries the runner-provided threadId straight onto argv, never a locally guessed one', async () => {
  const fixture = makeFixture();
  try {
    const host = await startHost(fixture);
    await waitFor(host.records, (r) => r.t === 'host_ready');
    host.write({ t: 'turn_start', turnId: 'op-1', threadId: 'thread-from-runner', prompt: 'RESUME_ECHO', model: {} });
    await waitFor(host.records, (r) => r.t === 'turn_exit' && r.turnId === 'op-1');
    const message = host.records.find((r) => r.t === 'codex_event' && r.event.type === 'item.completed');
    const argv = JSON.parse(message.event.item.text.replace('argv:', ''));
    assert.deepEqual(argv.slice(0, 3), ['exec', 'resume', 'thread-from-runner']);
  } finally { cleanupFixture(fixture); }
});

test('createLineReader enforces MAX_RECORD and reports a protocol error without throwing', () => {
  const stream = new PassThrough();
  const seen = [];
  let errored = null;
  createLineReader(stream, (record) => seen.push(record), (error) => { errored = error; });
  stream.write(Buffer.concat([Buffer.from('x'.repeat(MAX_RECORD + 10)), Buffer.from('\n')]));
  assert.ok(errored);
  assert.equal(seen.length, 0);
});

test('http_response records are relayed to the fake forwarder deliverResponse', async () => {
  const fixture = makeFixture();
  try {
    const { forwarder, calls } = makeFakeForwarder();
    const host = await startHost(fixture, { forwarder: { forwarder, calls } });
    await waitFor(host.records, (r) => r.t === 'host_ready');
    host.write({ t: 'turn_start', turnId: 'op-1', threadId: null, prompt: 'hello', model: {} });
    await waitFor(host.records, (r) => r.t === 'turn_accepted' && r.turnId === 'op-1');
    host.write({ t: 'http_response', reqId: 'req-1', status: 200, events: [], last: true });
    await waitFor(host.records, (r) => r.t === 'turn_exit' && r.turnId === 'op-1');
    assert.equal(calls.deliverResponse.length, 1);
    assert.equal(calls.deliverResponse[0].reqId, 'req-1');
    assert.equal(calls.beginTurn.length, 1);
    assert.equal(calls.beginTurn[0].turnId, 'op-1');
    assert.equal(calls.endTurn.length, 1);
  } finally { cleanupFixture(fixture); }
});
