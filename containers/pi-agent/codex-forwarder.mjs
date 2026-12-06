// Codex container in-process HTTP forwarder (section 2.6). Imported by
// codex-host.mjs; never imported from the Pi path. Listens on 127.0.0.1
// only and relays exactly two routes (`/v1/responses`, `/mcp`) to the
// runner over the codex-bridge-v1 stdio protocol that codex-host.mjs
// already speaks; every other path is rejected locally and reported via
// `onLocalReject` so the runner has evidence of it.
import { createServer } from 'node:http';
import { randomUUID, timingSafeEqual } from 'node:crypto';

export const MAX_RESPONSES_BODY = 8 * 1024 * 1024; // section 2.6
export const MAX_MCP_BODY = 1 * 1024 * 1024; // section 2.6
export const KEEPALIVE_INTERVAL_MS = 15000; // section 2.6

function readBody(req, limit) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > limit) { reject(new Error('body_too_large')); req.destroy(); return; }
      chunks.push(chunk);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

function writeJson(res, status, body) {
  const raw = JSON.stringify(body);
  res.writeHead(status, { 'content-type': 'application/json', 'content-length': Buffer.byteLength(raw) });
  res.end(raw);
}

function jsonRpcError(id, code, message) {
  return { jsonrpc: '2.0', id: id ?? null, error: { code, message } };
}

// Starts the forwarder. Returns the control surface codex-host.mjs drives:
// - `port`: the loopback port actually bound (0 means "let the OS pick").
// - `beginTurn({turnId, token, onHttpRequest, onLocalReject})`: arms the
//   forwarder for one turn; only requests bearing this turn's token are
//   accepted.
// - `deliverResponse(record)`: feeds a `http_response` record back to the
//   pending request matching `record.reqId`.
// - `abortTurn(turnId)`: ends every pending HTTP response for that turn
//   with a 502 and clears the turn state.
// - `endTurn(turnId)`: like abortTurn's bookkeeping half, called once a
//   turn has naturally finished, so late/unmatched responses are dropped
//   per section 2.7 ("直接丢弃，不重放").
// - `close()`: stops the listener.
export function start({ host = '127.0.0.1', port = 0, keepaliveIntervalMs = KEEPALIVE_INTERVAL_MS } = {}) {
  let turn = null; // { turnId, token, onHttpRequest, onLocalReject, pending: Map<reqId, {res, parts, timer}> }

  // Second-review item 7: a plain === comparison on the bearer token
  // leaks timing information proportional to how many leading bytes
  // match. timingSafeEqual needs equal-length buffers or it throws, so a
  // length mismatch is treated as "not matching" outright -- that branch
  // only reveals the fixed expected length, never anything about the
  // value the caller sent, so it does not reopen the same side channel.
  function withinTurn(authorization) {
    if (!turn || typeof authorization !== 'string') return false;
    const expected = Buffer.from(`Bearer ${turn.token}`, 'utf8');
    const actual = Buffer.from(authorization, 'utf8');
    if (actual.length !== expected.length) return false;
    return timingSafeEqual(actual, expected);
  }

  // The keepalive comment is the only thing that can hit the wire before
  // the runner answers. If it fires first it must send the real SSE
  // headers explicitly (and record pending.headersSent), never let a bare
  // res.write() silently auto-send Node's default (bodyless, wrong
  // content-type) 200 headers -- that would make a genuine non-200 runner
  // reply land in the "headers already sent" branch for no reason.
  function startKeepalive(pending) {
    const timer = setInterval(() => {
      try {
        if (!pending.headersSent) {
          pending.headersSent = true;
          pending.res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' });
        }
        pending.res.write(': keepalive\n\n');
      } catch { /* client gone */ }
    }, keepaliveIntervalMs);
    pending.res.on('close', () => clearInterval(timer));
    return timer;
  }

  // `activeAtEntry` is the turn object captured the instant the bearer
  // token was validated (createServer's callback, before any await). Body
  // reading is async and can take a while for a slow/large upload; during
  // that window the turn can end (turn -> null, active.pending.set would
  // throw on null) or a new turn can begin (turn -> a different object,
  // which would wrongly adopt a request authenticated against the old
  // token). Re-checking `turn === activeAtEntry` after the await is the
  // only correct way to know the turn this request started in is still
  // the one running; every await below is also wrapped so nothing here
  // can become an unhandled rejection that takes the whole host down.
  async function handleResponses(req, res, activeAtEntry) {
    try {
      let raw;
      // An oversized body is answered by dropping the connection outright,
      // not by writing a 413: HTTP/1.1 does not let a server cleanly answer
      // while the client is still mid-upload on the same connection, and
      // Codex itself is the only possible caller inside this container, so
      // a hard abort is simpler than fighting that semantics for no real
      // gain.
      try { raw = await readBody(req, MAX_RESPONSES_BODY); }
      catch { req.destroy(); res.destroy(); return; }
      if (turn !== activeAtEntry) { writeJson(res, 409, { error: 'turn_ended' }); return; }
      let body;
      try { body = JSON.parse(raw.toString('utf8')); }
      catch { writeJson(res, 400, { error: 'invalid_json' }); return; }
      if (body === null || typeof body !== 'object' || Array.isArray(body)) { writeJson(res, 400, { error: 'invalid_body' }); return; }
      const reqId = randomUUID();
      const pending = { res, headersSent: false, keepalive: null };
      activeAtEntry.pending.set(reqId, pending);
      pending.keepalive = startKeepalive(pending);
      res.on('close', () => { if (activeAtEntry.pending.get(reqId) === pending) activeAtEntry.pending.delete(reqId); });
      activeAtEntry.onHttpRequest({ reqId, route: 'responses', body });
    } catch { try { res.destroy(); } catch { /* already gone */ } }
  }

  async function handleMcp(req, res, activeAtEntry) {
    try {
      let raw;
      try { raw = await readBody(req, MAX_MCP_BODY); }
      catch { req.destroy(); res.destroy(); return; }
      if (turn !== activeAtEntry) { writeJson(res, 409, { error: 'turn_ended' }); return; }
      let rpc;
      try { rpc = JSON.parse(raw.toString('utf8')); }
      catch { writeJson(res, 200, jsonRpcError(null, -32700, 'parse error')); return; }
      const id = rpc && typeof rpc === 'object' ? rpc.id : null;
      const method = rpc && typeof rpc === 'object' ? rpc.method : undefined;
      if (method === 'initialize') {
        // MCP requires protocolVersion in the initialize result (echo the
        // client's requested version, or the latest known one if it didn't
        // send one); omitting it is why Codex silently dropped this server
        // and never called tools/list in the first real-WSL probe.
        // listChanged:false and a session id on the response header are
        // both things the real Codex MCP client expects to see.
        const protocolVersion = (rpc.params && rpc.params.protocolVersion) || '2025-06-18';
        res.setHeader('mcp-session-id', randomUUID());
        writeJson(res, 200, { jsonrpc: '2.0', id, result: { protocolVersion, serverInfo: { name: 'teruisi', version: '1' }, capabilities: { tools: { listChanged: false } } } });
        return;
      }
      if (method === 'notifications/initialized' || method === 'ping') { res.writeHead(202).end(); return; }
      // Any other notification (no id -- per JSON-RPC 2.0, a request
      // without an id, e.g. notifications/cancelled) is acknowledged with
      // a bare 202 and never answered with a JSON-RPC error: Codex is not
      // expecting a reply to a notification it didn't ask one for.
      if (id === undefined || id === null) { res.writeHead(202).end(); return; }
      if (method === 'tools/list' || method === 'tools/call') {
        const reqId = randomUUID();
        const pending = { res, headersSent: false, rpcId: id };
        activeAtEntry.pending.set(reqId, pending);
        res.on('close', () => { if (activeAtEntry.pending.get(reqId) === pending) activeAtEntry.pending.delete(reqId); });
        activeAtEntry.onHttpRequest({ reqId, route: 'mcp', body: { method, params: rpc.params } });
        return;
      }
      writeJson(res, 200, jsonRpcError(id, -32601, 'method not found'));
    } catch { try { res.destroy(); } catch { /* already gone */ } }
  }

  const server = createServer((req, res) => {
    const authorization = req.headers['authorization'];
    const url = req.url || '/';
    const path = url.split('?')[0];
    if (path === '/v1/responses' && req.method === 'POST') {
      if (!withinTurn(authorization)) { res.writeHead(401).end(); return; }
      handleResponses(req, res, turn);
      return;
    }
    if (path === '/mcp') {
      if (!withinTurn(authorization)) { res.writeHead(401).end(); return; }
      if (req.method === 'POST') { handleMcp(req, res, turn); return; }
      if (req.method === 'GET') { res.writeHead(405).end(); return; }
      if (req.method === 'DELETE') { res.writeHead(204).end(); return; }
      res.writeHead(405).end();
      return;
    }
    if (!withinTurn(authorization)) { res.writeHead(401).end(); return; }
    turn.onLocalReject({ method: req.method, path });
    res.writeHead(404).end();
  });

  function beginTurn({ turnId, token, onHttpRequest, onLocalReject }) {
    turn = { turnId, token, onHttpRequest, onLocalReject, pending: new Map() };
  }

  function finishPendingWithGatewayError(reqId, pending) {
    if (pending.keepalive) clearInterval(pending.keepalive);
    if (pending.rpcId !== undefined) {
      writeJson(pending.res, 200, jsonRpcError(pending.rpcId, -32000, 'gateway_unknown'));
      return;
    }
    if (!pending.headersSent) { writeJson(pending.res, 502, { error: 'gateway_unknown' }); return; }
    try {
      pending.res.write(`event: response.failed\ndata: ${JSON.stringify({ type: 'response.failed', error: 'gateway_unknown' })}\n\n`);
    } catch { /* client gone */ }
    pending.res.end();
  }

  function deliverResponse(record) {
    if (!turn) return;
    const pending = turn.pending.get(record.reqId);
    if (!pending) return; // Codex already disconnected; never replay (section 2.7).
    if (record.status !== 200) {
      if (!pending.headersSent) {
        if (pending.keepalive) clearInterval(pending.keepalive);
        if (pending.rpcId !== undefined) {
          writeJson(pending.res, 200, jsonRpcError(pending.rpcId, -32000, (record.json && record.json.error) || 'gateway_error'));
        } else {
          writeJson(pending.res, record.status, record.json ?? { error: 'gateway_error' });
        }
        turn.pending.delete(record.reqId);
        return;
      }
      try { pending.res.write(`event: response.failed\ndata: ${JSON.stringify(record.json ?? { type: 'response.failed' })}\n\n`); } catch { /* gone */ }
      pending.res.end();
      turn.pending.delete(record.reqId);
      return;
    }
    if (pending.rpcId !== undefined) {
      writeJson(pending.res, 200, { jsonrpc: '2.0', id: pending.rpcId, result: record.json });
      turn.pending.delete(record.reqId);
      return;
    }
    if (!pending.headersSent) {
      pending.headersSent = true;
      pending.res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' });
    }
    for (const item of record.events || []) {
      pending.res.write(`event: ${item.event}\ndata: ${JSON.stringify(item.data)}\n\n`);
    }
    if (record.last) {
      if (pending.keepalive) clearInterval(pending.keepalive);
      pending.res.end();
      turn.pending.delete(record.reqId);
    }
  }

  function abortTurn(turnId) {
    if (!turn || turn.turnId !== turnId) return;
    for (const [reqId, pending] of turn.pending) finishPendingWithGatewayError(reqId, pending);
    turn.pending.clear();
  }

  function endTurn(turnId) {
    if (!turn || turn.turnId !== turnId) return;
    for (const [, pending] of turn.pending) {
      try { pending.res.destroy(); } catch { /* already gone */ }
    }
    turn = null;
  }

  const listening = new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, host, () => resolve());
  });

  return listening.then(() => ({
    get port() { return server.address().port; },
    beginTurn,
    deliverResponse,
    abortTurn,
    endTurn,
    close: () => new Promise((resolve) => server.close(resolve)),
  }));
}
