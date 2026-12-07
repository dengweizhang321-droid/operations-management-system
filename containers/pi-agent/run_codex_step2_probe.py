"""One-off real WSL Docker probe for contract step 2 (codex-bridge-v1).

Not part of the shipped container image or runner; this is a throwaway
verification script run once from the repo root, matching
containers/pi-agent/run_real_wsl.py's style of talking to WSL docker via
subprocess, and server.py's `container_args()` flags verbatim (that method
itself is never imported or modified here -- the flags are copied by hand
per the contract's explicit instruction for the step-2 probe).

Acts as the fake runner: sends runner_init{engine:"codex"}, then a
turn_start, replies to http_request records with a scripted Responses SSE
(first turn calls exec_command echo ok, second turn is plain text) and one
MCP tools/list + tools/call round, then aborts a third (deliberately
hanging) turn and checks `docker top` for leftover processes. Finally
resumes with the first turn's thread_id.
"""
import argparse
import json
import re
import subprocess
import threading
import time
import uuid


DISTRIBUTION = 'TERUISI-Pandas'


def docker(*args, timeout=30, check=True):
    process = subprocess.run(['wsl', '-d', DISTRIBUTION, '--exec', '/usr/bin/docker', *args],
        capture_output=True, timeout=timeout)
    if check and process.returncode != 0:
        raise RuntimeError('docker %s failed: %s' % (args, process.stderr.decode(errors='replace')))
    return process.stdout.decode(errors='replace'), process.stderr.decode(errors='replace')


class LineReader(threading.Thread):
    def __init__(self, stream, on_line):
        super().__init__(daemon=True)
        self.stream = stream
        self.on_line = on_line

    def run(self):
        buffer = b''
        while True:
            # read(65536) on a buffered pipe blocks until 65536 bytes are
            # actually available or EOF -- wrong for a line protocol where a
            # single record (e.g. host_ready) is a few dozen bytes. read1()
            # returns as soon as at least one underlying read syscall has
            # data, which is what a byte-stream line reader needs here.
            chunk = self.stream.read1(65536)
            if not chunk:
                break
            buffer += chunk
            while b'\n' in buffer:
                line, buffer = buffer.split(b'\n', 1)
                if line:
                    self.on_line(line)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--image', default='pi-codex-probe:step2')
    parser.add_argument('--container', default='pi-codex-probe-step2-run')
    parser.add_argument('--volume', default='pi-codex-probe-step2-vol')
    args = parser.parse_args()

    # Exact flags from backend/pi_runner/server.py Broker.container_args(),
    # minus --name/--label (those are session-identity specific) and using
    # --rm for a one-off probe instead of the runner's create+start+dispose
    # lifecycle. Everything isolation-relevant is unchanged.
    docker('volume', 'rm', '-f', args.volume, check=False)
    docker('rm', '-f', args.container, check=False)
    run_args = ['run', '-i', '--name', args.container,
        '--network=none', '--read-only', '--user=65532:65532', '--cap-drop=ALL', '--security-opt=no-new-privileges:true',
        '--cpus=1', '--memory=1g', '--memory-swap=1g', '--pids-limit=128', '--ulimit=nofile=256:256', '--ulimit=core=0:0', '--ulimit=fsize=67108864:67108864',
        '--log-driver=none', '--ipc=private', '--cgroupns=private', '--shm-size=16m', '--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=128m,mode=1777',
        '--mount', 'type=volume,src=' + args.volume + ',dst=/workspace', '--workdir=/workspace', args.image]

    process = subprocess.Popen(['wsl', '-d', DISTRIBUTION, '--exec', '/usr/bin/docker', *run_args],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    records = []
    lock = threading.Lock()
    seen_tools = set()
    seen_local_rejects = []
    responses_call_count = [0]
    mcp_call_count = [0]
    thread_id_holder = {}

    def write(record):
        line = (json.dumps(record) + '\n').encode('utf-8')
        try:
            process.stdin.write(line)
            process.stdin.flush()
        except OSError as error:
            print('WRITE FAILED:', error, 'process poll:', process.poll())
            raise

    turn_call_counts = {}
    turn_text_fragments = {}

    # Batch 1 items 2/4: the real per-request `reasoning` object (effort/
    # summary), recorded per call so the summary can assert the model
    # catalog + bound thinkingLevel actually reached the provider request.
    seen_reasoning = []

    def respond_responses(record):
        responses_call_count[0] += 1
        turn_id = record['turnId']
        turn_call_counts[turn_id] = turn_call_counts.get(turn_id, 0) + 1
        call_number = turn_call_counts[turn_id]
        body = record['body']
        seen_reasoning.append(body.get('reasoning'))
        for tool in body.get('tools', []):
            if tool.get('type') == 'function':
                seen_tools.add(tool.get('name'))
            else:
                # Namespace tools (e.g. mcp__teruisi, multi_agent_v1) are
                # recorded as "namespace:<name>" so the summary can tell
                # them apart from a flat function and check for the exact
                # expected namespace name (check: mcp__teruisi present).
                seen_tools.add('%s:%s' % (tool.get('type'), tool.get('name')))
        response_id = 'resp-' + uuid.uuid4().hex
        if call_number == 1:
            # First model call of this turn: instruct an exec_command call.
            # Codex executes it locally, then calls back with
            # function_call_output appended -- that is call_number == 2.
            # The abort-probe turn specifically asks for a setsid-detached
            # background job (second-review item 6: this is exactly the
            # shape killGroup()'s process-group SIGKILL cannot reach on its
            # own, since setsid makes it the leader of a brand new group).
            call_id = 'call-' + uuid.uuid4().hex
            if turn_id == 'probe-turn-abort':
                # Real exec_command schema (confirmed from the actual tools
                # array in a prior run): `cmd` is a plain string run via a
                # PTY, NOT an argv array -- an array silently produces
                # "failed to parse function arguments" and the command
                # never runs at all, which is exactly the bug this fix
                # corrects (an earlier revision of this probe never
                # actually executed exec_command for real).
                shell_cmd = 'setsid sleep 300 < /dev/null > /workspace/outputs/setsid-marker.log 2>&1 & echo started-detached-sleep'
            else:
                shell_cmd = 'echo ok'
            arguments = json.dumps({'cmd': shell_cmd})
            events = [
                {'event': 'response.created', 'data': {'type': 'response.created', 'response': {'id': response_id}}},
                {'event': 'response.output_item.added', 'data': {'type': 'response.output_item.added', 'output_index': 0,
                    'item': {'type': 'function_call', 'id': 'item-1', 'call_id': call_id, 'name': 'exec_command', 'arguments': arguments}}},
                {'event': 'response.output_item.done', 'data': {'type': 'response.output_item.done', 'output_index': 0,
                    'item': {'type': 'function_call', 'id': 'item-1', 'call_id': call_id, 'name': 'exec_command', 'arguments': arguments}}},
                {'event': 'response.completed', 'data': {'type': 'response.completed', 'response': {'id': response_id,
                    'output': [{'type': 'function_call', 'call_id': call_id, 'name': 'exec_command', 'arguments': arguments}],
                    'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15}}}},
            ]
            write({'t': 'http_response', 'reqId': record['reqId'], 'status': 200, 'contentType': 'text/event-stream', 'events': events, 'part': 0, 'last': True})
            return
        if call_number == 2:
            # Second call of this turn: ask the model to use the MCP tool
            # once. Real Codex 0.172.0 exposes MCP tools as a single
            # namespace entry {"type":"namespace","name":"mcp__teruisi",
            # "tools":[{"type":"function","name":"<raw tool name>",...}]},
            # not as flat mcp__teruisi__<tool> functions. The matching
            # function_call therefore carries both "namespace" and the raw
            # tool "name" (contract step 2, check c/corrected per the real
            # MCP handshake fix).
            namespace_tool = next((t for t in body.get('tools', []) if t.get('type') == 'namespace' and t.get('name') == 'mcp__teruisi'), None)
            mcp_raw_tool_name = next((t['name'] for t in (namespace_tool or {}).get('tools', []) if 'teruisi_ping' in t.get('name', '')), None)
            if mcp_raw_tool_name:
                call_id = 'call-' + uuid.uuid4().hex
                call_item = {'type': 'function_call', 'id': 'item-2', 'call_id': call_id, 'namespace': 'mcp__teruisi', 'name': mcp_raw_tool_name, 'arguments': '{}'}
                events = [
                    {'event': 'response.created', 'data': {'type': 'response.created', 'response': {'id': response_id}}},
                    {'event': 'response.output_item.added', 'data': {'type': 'response.output_item.added', 'output_index': 0, 'item': call_item}},
                    {'event': 'response.output_item.done', 'data': {'type': 'response.output_item.done', 'output_index': 0, 'item': call_item}},
                    {'event': 'response.completed', 'data': {'type': 'response.completed', 'response': {'id': response_id,
                        'output': [call_item], 'usage': {'input_tokens': 11, 'output_tokens': 4, 'total_tokens': 15}}}},
                ]
                write({'t': 'http_response', 'reqId': record['reqId'], 'status': 200, 'contentType': 'text/event-stream', 'events': events, 'part': 0, 'last': True})
                return
        # Final answer: a reasoning summary item first (batch 1 item 3 --
        # verifies the summary reaches the host's own codex_event output as
        # item.completed{type:'reasoning', text}), then stream output_text
        # deltas, then response.completed.
        final_text = 'the command printed ok'
        turn_text_fragments[turn_id] = final_text
        reasoning_summary_text = '**Checking command result**\nThe command ran fine.'
        events = [
            {'event': 'response.created', 'data': {'type': 'response.created', 'response': {'id': response_id}}},
            {'event': 'response.output_item.added', 'data': {'type': 'response.output_item.added', 'output_index': 0,
                'item': {'type': 'reasoning', 'id': 'reasoning-1', 'summary': []}}},
            {'event': 'response.output_item.done', 'data': {'type': 'response.output_item.done', 'output_index': 0,
                'item': {'type': 'reasoning', 'id': 'reasoning-1', 'summary': [{'type': 'summary_text', 'text': reasoning_summary_text}]}}},
            {'event': 'response.output_item.added', 'data': {'type': 'response.output_item.added', 'output_index': 1,
                'item': {'type': 'message', 'id': 'msg-1', 'role': 'assistant', 'content': []}}},
            {'event': 'response.output_text.delta', 'data': {'type': 'response.output_text.delta', 'output_index': 1, 'delta': 'the command printed '}},
            {'event': 'response.output_text.delta', 'data': {'type': 'response.output_text.delta', 'output_index': 1, 'delta': 'ok'}},
            {'event': 'response.output_item.done', 'data': {'type': 'response.output_item.done', 'output_index': 1,
                'item': {'type': 'message', 'id': 'msg-1', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': final_text}]}}},
            {'event': 'response.completed', 'data': {'type': 'response.completed', 'response': {'id': response_id,
                'output': [{'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': reasoning_summary_text}]},
                           {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': final_text}]}],
                'usage': {'input_tokens': 12, 'output_tokens': 6, 'total_tokens': 18}}}},
        ]
        write({'t': 'http_response', 'reqId': record['reqId'], 'status': 200, 'contentType': 'text/event-stream', 'events': events, 'part': 0, 'last': True})

    def respond_mcp(record):
        mcp_call_count[0] += 1
        body = record['body']
        method = body.get('method')
        if method == 'tools/list':
            write({'t': 'http_response', 'reqId': record['reqId'], 'status': 200, 'contentType': 'application/json',
                'json': {'tools': [{'name': 'teruisi_ping', 'description': 'Replies pong', 'inputSchema': {'type': 'object', 'properties': {}}}]}})
            return
        if method == 'tools/call':
            write({'t': 'http_response', 'reqId': record['reqId'], 'status': 200, 'contentType': 'application/json',
                'json': {'content': [{'type': 'text', 'text': 'pong'}], 'isError': False}})
            return
        write({'t': 'http_response', 'reqId': record['reqId'], 'status': 400, 'contentType': 'application/json', 'json': {'error': 'unexpected_mcp_method'}})

    def on_line(raw):
        try:
            record = json.loads(raw.decode('utf-8'))
        except Exception:
            print('NON-JSON STDOUT LINE:', raw[:500])
            return
        with lock:
            records.append(record)
        print('HOST>', json.dumps(record)[:400])
        if record.get('t') == 'http_request':
            if record.get('route') == 'responses':
                respond_responses(record)
            elif record.get('route') == 'mcp':
                respond_mcp(record)
        elif record.get('t') == 'local_reject':
            seen_local_rejects.append((record.get('method'), record.get('path')))
        elif record.get('t') == 'codex_event':
            event = record.get('event') or {}
            if event.get('type') == 'thread.started':
                thread_id_holder[record['turnId']] = event.get('thread_id')

    def on_stderr(raw):
        print('STDERR>', raw.decode(errors='replace')[:400])

    LineReader(process.stdout, on_line).start()
    LineReader(process.stderr, on_stderr).start()

    def wait_for(predicate, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with lock:
                match = next((r for r in records if predicate(r)), None)
            if match:
                return match
            time.sleep(0.1)
        raise TimeoutError('timed out waiting for predicate')

    write({'type': 'runner_init', 'engine': 'codex', 'sessionId': 'conversation', 'skillIds': [], 'skillVersion': '1.0.0'})
    host_ready = wait_for(lambda r: r.get('t') == 'host_ready')
    print('\n=== host_ready ===', host_ready)

    # Batch 1 items 2/4/5: reasoningEffort + supportedThinkingLevels here
    # simulate what the fixed CodexSession._bind_settings now projects from
    # Django's model_binding (contract section 8 item 5) -- this probe
    # talks directly to codex-host.mjs, bypassing the runner, so it cannot
    # exercise _bind_settings itself (covered instead by backend/pi_runner/
    # test_codex.py's own CodexSessionBindTests); it can and does exercise
    # codex-host.mjs's own consumption of that already-projected model dict
    # (buildModelCatalog/buildConfigOverrideArgs).
    write({'t': 'turn_start', 'turnId': 'probe-turn-1', 'threadId': None,
        'prompt': 'Run `echo ok` using exec_command, then also call the teruisi_ping MCP tool once, then tell me the result in one sentence.',
        'model': {'contextWindow': 128000, 'maxTokens': 4096, 'reasoningEffort': 'medium',
                  'supportedThinkingLevels': ['off', 'minimal', 'low', 'medium', 'high', 'max']}})
    wait_for(lambda r: r.get('t') == 'turn_exit' and r.get('turnId') == 'probe-turn-1', timeout=90)
    thread_id = thread_id_holder.get('probe-turn-1')
    print('\n=== turn 1 thread_id ===', thread_id)

    # --- abort probe: a turn whose scripted response never answers, so the
    # codex child would otherwise hang forever; abort must end it (and any
    # exec_command grandchildren) with no leftovers. The exec_command it
    # runs backgrounds a `setsid sleep 300 &` (second-review item 6):
    # setsid detaches it into its own new process group, so killGroup()'s
    # SIGKILL to codex's group cannot reach it on its own -- only the
    # /proc sweep can.
    write({'t': 'turn_start', 'turnId': 'probe-turn-abort', 'threadId': None,
        'prompt': 'Run exec_command with a command that detaches a background sleep, then answer.', 'model': {}})
    time.sleep(3)  # give exec_command time to actually start the detached sleep
    pre_abort_top, _ = docker('top', args.container, check=False)
    print('\n=== docker top before abort (expect sleep 300 present) ===\n', pre_abort_top)
    write({'t': 'abort', 'turnId': 'probe-turn-abort'})
    wait_for(lambda r: r.get('t') == 'turn_exit' and r.get('turnId') == 'probe-turn-abort', timeout=30)
    time.sleep(1)
    top_out, _ = docker('top', args.container, check=False)
    print('\n=== docker top after abort (check f/item 6: expect only entrypoint.mjs, no sleep) ===\n', top_out)

    # --- resume probe: second turn with the first turn's thread_id.
    write({'t': 'turn_start', 'turnId': 'probe-turn-resume', 'threadId': thread_id,
        'prompt': 'Resumed: did you remember the previous answer? Reply in one short sentence.', 'model': {}})
    wait_for(lambda r: r.get('t') == 'turn_exit' and r.get('turnId') == 'probe-turn-resume', timeout=90)

    process.stdin.close()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()

    print('\n=== SUMMARY ===')
    print('responses calls:', responses_call_count[0])
    print('mcp calls:', mcp_call_count[0])
    print('tools seen by provider:', sorted(seen_tools))
    print('has web_search:', any('web_search' in t for t in seen_tools))
    print('has multi_agent_v1 namespace:', any(t == 'namespace:multi_agent_v1' for t in seen_tools))
    print('has mcp__teruisi namespace (check: namespace tool shape):', any(t == 'namespace:mcp__teruisi' for t in seen_tools))
    # check (d): any path other than /v1/responses and /mcp (notably
    # /v1/models, /v1/responses/compact) would show up here, since the
    # forwarder's only non-local_reject routes are those two.
    print('local_reject paths (whitelist-boundary evidence for check d):', seen_local_rejects)
    # Batch 1 items 2/4: with the model catalog in place and agents.enabled
    # (not the deprecated features.multi_agent) suppressing subagents, no
    # turn should ever see a "Model metadata ... not found" or
    # "[features].multi_agent is deprecated" item.completed error.
    item_errors = [r['event']['item'].get('message') for r in records if r.get('t') == 'codex_event'
        and (r.get('event') or {}).get('type') == 'item.completed'
        and (r['event'].get('item') or {}).get('type') == 'error']
    print('item.completed error/notice messages (expect empty list, batch 1 items 2/4):', item_errors)
    top_level_errors = [r['event'].get('message') for r in records if r.get('t') == 'codex_event'
        and (r.get('event') or {}).get('type') == 'error']
    print('top-level error-event messages (contract 8 notice path, informational):', top_level_errors)
    print('reasoning object seen per responses call (batch 1 items 2/4/5):', seen_reasoning)
    # Batch 1 item 3: the reasoning summary text emitted above must appear
    # verbatim as an item.completed{type:'reasoning', text} codex_event,
    # which is what CodexSession.map_event turns into codex_reasoning_summary.
    reasoning_summaries = [r['event']['item'].get('text') for r in records if r.get('t') == 'codex_event'
        and (r.get('event') or {}).get('type') == 'item.completed'
        and (r['event'].get('item') or {}).get('type') == 'reasoning']
    print('item.completed reasoning summaries seen (batch 1 item 3, expect the fake summary text):', reasoning_summaries)
    agent_messages = [r['event']['item']['text'] for r in records if r.get('t') == 'codex_event'
        and (r.get('event') or {}).get('type') == 'item.completed'
        and (r['event'].get('item') or {}).get('type') == 'agent_message']
    print('agent_message texts:', agent_messages)
    print('fake SSE final text fragments per turn (for check e):', turn_text_fragments)
    for turn, expected in turn_text_fragments.items():
        matched = [m for m in agent_messages if m == expected]
        print(f'  turn {turn}: agent_message exact match to fake output_text concatenation ->', bool(matched))
    host_errors = [r for r in records if r.get('t') == 'host_error']
    print('host_error records:', host_errors)
    mcp_tools_list_calls = [r for r in records if r.get('t') == 'http_request' and r.get('route') == 'mcp'
        and (r.get('body') or {}).get('method') == 'tools/list']
    print('mcp tools/list requests (check: Codex actually called tools/list):', len(mcp_tools_list_calls))
    mcp_tool_calls_made = [r for r in records if r.get('t') == 'http_request' and r.get('route') == 'mcp'
        and (r.get('body') or {}).get('method') == 'tools/call']
    print('mcp tools/call requests (check: Codex dispatched the namespace call to MCP):', [c['body'] for c in mcp_tool_calls_made])
    # Per the coordinator's real-hardware finding: the --json envelope type
    # stays item.started/item.completed, and it is the nested item's own
    # type that is "mcp_tool_call" (server/tool/arguments/result/status),
    # the same pattern command_execution and agent_message already follow.
    mcp_tool_call_events = [r for r in records if r.get('t') == 'codex_event'
        and (r['event'].get('item') or {}).get('type') == 'mcp_tool_call']
    print('mcp_tool_call-shaped codex_events (check: event stream has mcp_tool_call):', len(mcp_tool_call_events))
    for event in mcp_tool_call_events:
        print('  ', json.dumps(event)[:300])
    with open('step2-probe-records.jsonl', 'w', encoding='utf-8') as handle:
        for record in records:
            handle.write(json.dumps(record) + '\n')


if __name__ == '__main__':
    main()
