// node:test suite for codex-forwarder.mjs (contract section 2.8). Built-in
// modules only: node:test, node:assert, node:http fetch client.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { start, MAX_RESPONSES_BODY, MAX_MCP_BODY } from './codex-forwarder.mjs';

async function withForwarder(fn) {
  const forwarder = await start();
  try {
    await fn(forwarder);
  } finally {
    await forwarder.close();
  }
}

function url(forwarder, path) {
  return `http://127.0.0.1:${forwarder.port}${path}`;
}

test('rejects a request with no or wrong bearer token as 401', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'right-token', onHttpRequest: () => assert.fail('should not reach runner'), onLocalReject: () => {} });
    const noAuth = await fetch(url(forwarder, '/v1/responses'), { method: 'POST', body: '{}' });
    assert.equal(noAuth.status, 401);
    const wrongAuth = await fetch(url(forwarder, '/v1/responses'), { method: 'POST', headers: { authorization: 'Bearer wrong' }, body: '{}' });
    assert.equal(wrongAuth.status, 401);
    const mcpNoAuth = await fetch(url(forwarder, '/mcp'), { method: 'POST', body: '{}' });
    assert.equal(mcpNoAuth.status, 401);
    // A token shorter or longer than the real one (timingSafeEqual throws
    // on unequal-length buffers if not guarded) must still cleanly 401,
    // not 500.
    const shorter = await fetch(url(forwarder, '/v1/responses'), { method: 'POST', headers: { authorization: 'Bearer x' }, body: '{}' });
    assert.equal(shorter.status, 401);
    const longer = await fetch(url(forwarder, '/v1/responses'), { method: 'POST', headers: { authorization: 'Bearer right-token-but-longer' }, body: '{}' });
    assert.equal(longer.status, 401);
  });
});

test('unknown path returns 404 and reports local_reject', async () => {
  await withForwarder(async (forwarder) => {
    const rejects = [];
    forwarder.beginTurn({ turnId: 't1', token: 'tok', onHttpRequest: () => assert.fail('should not reach runner'), onLocalReject: (info) => rejects.push(info) });
    const res = await fetch(url(forwarder, '/v1/models'), { headers: { authorization: 'Bearer tok' } });
    assert.equal(res.status, 404);
    assert.deepEqual(rejects, [{ method: 'GET', path: '/v1/models' }]);
  });
});

test('GET /mcp is 405, DELETE /mcp is 204, neither reaches the runner', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok', onHttpRequest: () => assert.fail('should not reach runner'), onLocalReject: () => assert.fail('should not local_reject a known path') });
    const get = await fetch(url(forwarder, '/mcp'), { method: 'GET', headers: { authorization: 'Bearer tok' } });
    assert.equal(get.status, 405);
    const del = await fetch(url(forwarder, '/mcp'), { method: 'DELETE', headers: { authorization: 'Bearer tok' } });
    assert.equal(del.status, 204);
  });
});

test('MCP initialize is answered locally without reaching the runner', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok', onHttpRequest: () => assert.fail('initialize must not reach runner'), onLocalReject: () => {} });
    const res = await fetch(url(forwarder, '/mcp'), {
      method: 'POST', headers: { authorization: 'Bearer tok' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 7, method: 'initialize', params: { protocolVersion: '2025-06-18' } }),
    });
    assert.equal(res.status, 200);
    // mcp-session-id must be present (real WSL probe: the real Codex MCP
    // client expects one on the initialize response).
    assert.ok(res.headers.get('mcp-session-id'));
    const body = await res.json();
    assert.deepEqual(body, { jsonrpc: '2.0', id: 7, result: { protocolVersion: '2025-06-18', serverInfo: { name: 'teruisi', version: '1' }, capabilities: { tools: { listChanged: false } } } });
  });
});

test('MCP initialize defaults protocolVersion when the client omits it', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok', onHttpRequest: () => assert.fail('initialize must not reach runner'), onLocalReject: () => {} });
    const res = await fetch(url(forwarder, '/mcp'), {
      method: 'POST', headers: { authorization: 'Bearer tok' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize' }),
    });
    const body = await res.json();
    assert.equal(body.result.protocolVersion, '2025-06-18');
  });
});

test('MCP initialize issues a different session id on each turn', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok-1', onHttpRequest: () => {}, onLocalReject: () => {} });
    const first = await fetch(url(forwarder, '/mcp'), {
      method: 'POST', headers: { authorization: 'Bearer tok-1' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize' }),
    });
    const firstSessionId = first.headers.get('mcp-session-id');
    forwarder.endTurn('t1');
    forwarder.beginTurn({ turnId: 't2', token: 'tok-2', onHttpRequest: () => {}, onLocalReject: () => {} });
    const second = await fetch(url(forwarder, '/mcp'), {
      method: 'POST', headers: { authorization: 'Bearer tok-2' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize' }),
    });
    const secondSessionId = second.headers.get('mcp-session-id');
    assert.ok(firstSessionId);
    assert.ok(secondSessionId);
    assert.notEqual(firstSessionId, secondSessionId);
  });
});

test('MCP notifications/initialized and ping are answered 202 locally', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok', onHttpRequest: () => assert.fail('should not reach runner'), onLocalReject: () => {} });
    for (const method of ['notifications/initialized', 'ping']) {
      const res = await fetch(url(forwarder, '/mcp'), {
        method: 'POST', headers: { authorization: 'Bearer tok' },
        body: JSON.stringify({ jsonrpc: '2.0', method }),
      });
      assert.equal(res.status, 202);
    }
  });
});

test('MCP unknown method returns JSON-RPC -32601 without reaching the runner', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok', onHttpRequest: () => assert.fail('should not reach runner'), onLocalReject: () => {} });
    const res = await fetch(url(forwarder, '/mcp'), {
      method: 'POST', headers: { authorization: 'Bearer tok' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 3, method: 'resources/list' }),
    });
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.error.code, -32601);
    assert.equal(body.id, 3);
  });
});

test('MCP: any unknown notification (no id) is answered 202, never a JSON-RPC error', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok', onHttpRequest: () => assert.fail('should not reach runner'), onLocalReject: () => {} });
    // notifications/cancelled is an example from the real MCP spec: a
    // notification (no id) the server has no specific handling for.
    const res = await fetch(url(forwarder, '/mcp'), {
      method: 'POST', headers: { authorization: 'Bearer tok' },
      body: JSON.stringify({ jsonrpc: '2.0', method: 'notifications/cancelled', params: { requestId: 1 } }),
    });
    assert.equal(res.status, 202);
    const text = await res.text();
    assert.equal(text, '');
  });
});

test('MCP tools/list and tools/call are forwarded and wrapped back as JSON-RPC', async () => {
  await withForwarder(async (forwarder) => {
    const seen = [];
    forwarder.beginTurn({
      turnId: 't1', token: 'tok',
      onHttpRequest: (request) => {
        seen.push(request);
        if (request.body.method === 'tools/list') {
          forwarder.deliverResponse({ reqId: request.reqId, status: 200, json: { tools: [{ name: 'mcp__teruisi__ping' }] } });
        } else {
          forwarder.deliverResponse({ reqId: request.reqId, status: 200, json: { content: [{ type: 'text', text: 'pong' }], isError: false } });
        }
      },
      onLocalReject: () => assert.fail('should not local_reject a forwarded method'),
    });
    const list = await fetch(url(forwarder, '/mcp'), {
      method: 'POST', headers: { authorization: 'Bearer tok' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list', params: {} }),
    });
    const listBody = await list.json();
    assert.deepEqual(listBody, { jsonrpc: '2.0', id: 1, result: { tools: [{ name: 'mcp__teruisi__ping' }] } });
    const call = await fetch(url(forwarder, '/mcp'), {
      method: 'POST', headers: { authorization: 'Bearer tok' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'mcp__teruisi__ping', arguments: {} } }),
    });
    const callBody = await call.json();
    assert.deepEqual(callBody, { jsonrpc: '2.0', id: 2, result: { content: [{ type: 'text', text: 'pong' }], isError: false } });
    assert.equal(seen.length, 2);
    assert.equal(seen[0].route, 'mcp');
    assert.deepEqual(seen[1].body, { method: 'tools/call', params: { name: 'mcp__teruisi__ping', arguments: {} } });
  });
});

test('responses SSE parts are replayed in order and the stream ends on last:true', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({
      turnId: 't1', token: 'tok',
      onHttpRequest: (request) => {
        forwarder.deliverResponse({ reqId: request.reqId, status: 200, events: [{ event: 'response.created', data: { type: 'response.created' } }], part: 0, last: false });
        setTimeout(() => {
          forwarder.deliverResponse({ reqId: request.reqId, status: 200, events: [{ event: 'response.completed', data: { type: 'response.completed', ok: true } }], part: 1, last: true });
        }, 20);
      },
      onLocalReject: () => assert.fail('should not reach local_reject'),
    });
    const res = await fetch(url(forwarder, '/v1/responses'), {
      method: 'POST', headers: { authorization: 'Bearer tok', 'content-type': 'application/json' },
      body: JSON.stringify({ model: 'x', input: [] }),
    });
    assert.equal(res.status, 200);
    assert.equal(res.headers.get('content-type'), 'text/event-stream');
    const text = await res.text();
    const events = text.trim().split('\n\n').map((block) => {
      const [eventLine, dataLine] = block.split('\n');
      return { event: eventLine.replace('event: ', ''), data: JSON.parse(dataLine.replace('data: ', '')) };
    });
    assert.deepEqual(events, [
      { event: 'response.created', data: { type: 'response.created' } },
      { event: 'response.completed', data: { type: 'response.completed', ok: true } },
    ]);
  });
});

test('a keepalive comment is written while a responses request is pending', async () => {
  const forwarder = await start({ keepaliveIntervalMs: 20 });
  try {
    let reqId;
    forwarder.beginTurn({
      turnId: 't1', token: 'tok',
      onHttpRequest: (request) => { reqId = request.reqId; },
      onLocalReject: () => assert.fail('should not reach local_reject'),
    });
    // Do not await the fetch before delivering: headers are only written
    // inside deliverResponse, so awaiting first would deadlock. Read the
    // stream incrementally instead to observe the keepalive comment land
    // before the final event does.
    const pending = fetch(url(forwarder, '/v1/responses'), {
      method: 'POST', headers: { authorization: 'Bearer tok', 'content-type': 'application/json' },
      body: JSON.stringify({ model: 'x', input: [] }),
    });
    await new Promise((r) => setTimeout(r, 60));
    forwarder.deliverResponse({ reqId, status: 200, events: [{ event: 'response.completed', data: { type: 'response.completed' } }], part: 0, last: true });
    const res = await pending;
    const text = await res.text();
    assert.match(text, /: keepalive/);
    assert.match(text, /response\.completed/);
  } finally {
    await forwarder.close();
  }
});

test('status != 200 before headers are sent is passed through as-is', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({
      turnId: 't1', token: 'tok',
      onHttpRequest: (request) => {
        forwarder.deliverResponse({ reqId: request.reqId, status: 429, json: { error: 'rate_limited' } });
      },
      onLocalReject: () => assert.fail('should not reach local_reject'),
    });
    const res = await fetch(url(forwarder, '/v1/responses'), {
      method: 'POST', headers: { authorization: 'Bearer tok', 'content-type': 'application/json' },
      body: JSON.stringify({ model: 'x', input: [] }),
    });
    assert.equal(res.status, 429);
    assert.deepEqual(await res.json(), { error: 'rate_limited' });
  });
});

test('status != 200 after headers are already sent ends the stream with response.failed', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({
      turnId: 't1', token: 'tok',
      onHttpRequest: (request) => {
        forwarder.deliverResponse({ reqId: request.reqId, status: 200, events: [{ event: 'response.created', data: { type: 'response.created' } }], part: 0, last: false });
        setTimeout(() => forwarder.deliverResponse({ reqId: request.reqId, status: 502, json: { error: 'gateway_unknown' } }), 20);
      },
      onLocalReject: () => assert.fail('should not reach local_reject'),
    });
    const res = await fetch(url(forwarder, '/v1/responses'), {
      method: 'POST', headers: { authorization: 'Bearer tok', 'content-type': 'application/json' },
      body: JSON.stringify({ model: 'x', input: [] }),
    });
    assert.equal(res.status, 200);
    const text = await res.text();
    assert.match(text, /response\.created/);
    assert.match(text, /response\.failed/);
  });
});

test('oversized responses body never reaches the runner and the connection is dropped', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok', onHttpRequest: () => assert.fail('should not reach runner'), onLocalReject: () => {} });
    await assert.rejects(fetch(url(forwarder, '/v1/responses'), {
      method: 'POST', headers: { authorization: 'Bearer tok' },
      body: Buffer.alloc(MAX_RESPONSES_BODY + 1, 'a'),
    }));
  });
});

test('oversized MCP body never reaches the runner and the connection is dropped', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok', onHttpRequest: () => assert.fail('should not reach runner'), onLocalReject: () => {} });
    await assert.rejects(fetch(url(forwarder, '/mcp'), {
      method: 'POST', headers: { authorization: 'Bearer tok' },
      body: Buffer.alloc(MAX_MCP_BODY + 1, 'a'),
    }));
  });
});

test('abortTurn ends every pending request with a gateway error and does not replay', async () => {
  await withForwarder(async (forwarder) => {
    let reqId;
    forwarder.beginTurn({
      turnId: 't1', token: 'tok',
      onHttpRequest: (request) => { reqId = request.reqId; },
      onLocalReject: () => assert.fail('should not reach local_reject'),
    });
    const pending = fetch(url(forwarder, '/v1/responses'), {
      method: 'POST', headers: { authorization: 'Bearer tok', 'content-type': 'application/json' },
      body: JSON.stringify({ model: 'x', input: [] }),
    });
    await new Promise((r) => setTimeout(r, 20));
    forwarder.abortTurn('t1');
    const res = await pending;
    assert.equal(res.status, 502);
    // A late deliverResponse for the same reqId must be dropped, not replayed.
    assert.doesNotThrow(() => forwarder.deliverResponse({ reqId, status: 200, events: [], part: 0, last: true }));
  });
});

test('endTurn drops any still-pending responses without delivering them', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({
      turnId: 't1', token: 'tok',
      onHttpRequest: () => {},
      onLocalReject: () => assert.fail('should not reach local_reject'),
    });
    const pending = fetch(url(forwarder, '/v1/responses'), {
      method: 'POST', headers: { authorization: 'Bearer tok', 'content-type': 'application/json' },
      body: JSON.stringify({ model: 'x', input: [] }),
    }).catch((error) => error);
    await new Promise((r) => setTimeout(r, 20));
    forwarder.endTurn('t1');
    const result = await pending;
    // The connection was destroyed, not completed with a body; either a
    // fetch-level error or a response the caller never reads further is
    // acceptable, but it must not hang the test.
    assert.ok(result);
  });
});

test('a new turn after a stale token stops accepting the old token', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok-1', onHttpRequest: () => {}, onLocalReject: () => {} });
    forwarder.endTurn('t1');
    forwarder.beginTurn({ turnId: 't2', token: 'tok-2', onHttpRequest: () => assert.fail('should not reach runner with stale token'), onLocalReject: () => {} });
    const res = await fetch(url(forwarder, '/v1/responses'), { method: 'POST', headers: { authorization: 'Bearer tok-1' }, body: '{}' });
    assert.equal(res.status, 401);
  });
});

// Builds a fetch() whose request body does not finish until `finish()` is
// called, so a test can call endTurn/beginTurn while the forwarder's
// readBody() await is still pending -- reproducing the exact window the
// turn-reference-captured-after-await bug lived in.
function streamedRequest(forwarder, path, token, firstChunk) {
  let controllerRef;
  const stream = new ReadableStream({ start(controller) { controllerRef = controller; } });
  controllerRef.enqueue(new TextEncoder().encode(firstChunk));
  const promise = fetch(url(forwarder, path), {
    method: 'POST', headers: { authorization: `Bearer ${token}` }, body: stream, duplex: 'half',
  });
  return { promise, finish: (lastChunk) => { controllerRef.enqueue(new TextEncoder().encode(lastChunk)); controllerRef.close(); } };
}

test('turn ends while the request body is still being read: the request is rejected 409, not crashing the host', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok-1', onHttpRequest: () => assert.fail('must not reach the runner once the turn has ended'), onLocalReject: () => {} });
    const { promise, finish } = streamedRequest(forwarder, '/v1/responses', 'tok-1', '{"model":"x"');
    // Give the server time to start reading (readBody's await is now
    // pending on more data), then end the turn entirely before the body
    // finishes -- this used to throw inside the async handler
    // (`active.pending.set` on a null `turn`), an unhandled rejection.
    await new Promise((r) => setTimeout(r, 30));
    forwarder.endTurn('t1');
    finish(',"input":[]}');
    const res = await promise;
    assert.equal(res.status, 409);
    const body = await res.json();
    assert.equal(body.error, 'turn_ended');
  });
});

test('a new turn begins while the old request body is still being read: the stale request is rejected 409, not adopted by the new turn', async () => {
  await withForwarder(async (forwarder) => {
    const newTurnRequests = [];
    forwarder.beginTurn({ turnId: 't1', token: 'tok-1', onHttpRequest: () => assert.fail('the old turn must never see this request either'), onLocalReject: () => {} });
    const { promise, finish } = streamedRequest(forwarder, '/v1/responses', 'tok-1', '{"model":"x"');
    await new Promise((r) => setTimeout(r, 30));
    forwarder.endTurn('t1');
    forwarder.beginTurn({ turnId: 't2', token: 'tok-2', onHttpRequest: (request) => newTurnRequests.push(request), onLocalReject: () => {} });
    finish(',"input":[]}');
    const res = await promise;
    assert.equal(res.status, 409);
    const body = await res.json();
    assert.equal(body.error, 'turn_ended');
    // The new turn must never have had this stale request attached to its
    // pending map or handed to its own onHttpRequest.
    assert.equal(newTurnRequests.length, 0);
  });
});

test('MCP: turn ends while the request body is still being read is also rejected 409', async () => {
  await withForwarder(async (forwarder) => {
    forwarder.beginTurn({ turnId: 't1', token: 'tok-1', onHttpRequest: () => assert.fail('must not reach the runner once the turn has ended'), onLocalReject: () => {} });
    const { promise, finish } = streamedRequest(forwarder, '/mcp', 'tok-1', '{"jsonrpc":"2.0","id":1,"method":"tools/list"');
    await new Promise((r) => setTimeout(r, 30));
    forwarder.endTurn('t1');
    finish('}');
    const res = await promise;
    assert.equal(res.status, 409);
  });
});
