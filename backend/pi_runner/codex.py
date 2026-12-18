"""Codex engine session: runner-side half of codex-bridge-v1.

CodexSession replaces every Pi-RPC-shaped piece of Session with the
codex-bridge-v1 stdio protocol codex-host.mjs speaks (containers/pi-agent/
codex-host.mjs). It never sends a Pi RPC command and never imports
anything that assumes one. Everything that is genuinely engine-agnostic
(write()/read()'s byte-level framing via self.max_record, snapshot(),
complete() via Broker.transfer, bind()/_bind()'s gateway-shape check,
drain_stderr(), fail()) stays inherited from Session unchanged.

Contract: docs/ai-capability-gap-plan-20261204/CODEX-PILOT-CONTRACT.md
section three (runner layer).
"""
import hashlib
import queue
import re
import threading
import time

from .protocol import IDENTITY, decode, encode
from .server import Session

# codex-bridge-v1 stdio line limit (containers/pi-agent/codex-host.mjs's own
# MAX_BRIDGE_RECORD), matching backend/pi_runner/protocol.py's MAX_REQUEST
# (runner<->Django bound). Deliberately not Pi's MAX_RECORD (protocol.py,
# 4 MiB) -- that one bounds the unrelated runner<->Pi-container protocol and
# is never touched here; see codex-host.mjs's own comment on the same
# constant for why the two never share a value even though Pi's happens
# to also be a round number.
MAX_BRIDGE_RECORD = 12 * 1024 * 1024

HOST_READY_TIMEOUT_S = 35  # contract 3.2 step 3
TURN_ACCEPTED_TIMEOUT_S = 10  # contract 3.4
ABORT_TIMEOUT_S = 30  # contract 3.8, "abort 后 30 秒无 turn_exit"

# contract 4.2's tool_policy whitelist lives in Django (pi_codex.py, step 4);
# this module only needs the thread-id shape codex-host.mjs itself already
# validates (containers/pi-agent/codex-host.mjs's THREAD_ID_PATTERN) so the
# runner can recognize a well-formed thread.started payload.
THREAD_ID_PATTERN = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)

# Third-review correction (2026-12-06, real codex-cli 0.172.0, user's own
# local measurement): run inside a throwaway --rm container via
# upgrade_linux.run_volume_probe, exactly like workspace.HISTORY_FILE_PRESENT
# does for Pi's own stopped-history proof -- never `docker exec` into a
# stopped or not-yet-(re)created container (contract 7.2's resume path runs
# this before the real container for that call exists; only the volume is
# guaranteed to persist across a reclaim). CODEX_HOME lives at
# /workspace/codex-home (containers/pi-agent/codex-host.mjs's own `paths.
# codexHome`).
#
# This was originally written against a *guess* (session_index.jsonl) that
# turned out to be wrong: that file does not exist at all in codex-cli
# 0.172.0. The user's direct experiment established what `exec resume
# <thread_id>` actually needs: a file under `sessions/YYYY/MM/DD/` named
# `rollout-<timestamp>-<thread_id>.jsonl`, e.g. `sessions/2026/12/06/
# rollout-2026-12-06T10-06-44-01a2491a-85fc-7083-8458-fa50d8072e87.jsonl`. A
# CODEX_HOME containing only config.toml plus sessions/ with that file
# resumed successfully and returned the same thread_id; a CODEX_HOME
# missing sessions/ entirely failed resume outright ("thread/resume
# failed: no rollout found for thread id <id>", exit code 1). thread_id
# also shows up inside state_5.sqlite-wal and thread_history_1.sqlite-wal,
# but resume does not depend on either, confirmed by the same successful
# experiment never having kept those files. This probe therefore walks
# `sessions/` recursively (date-partitioned subdirectories, depth not
# otherwise assumed) for a regular file (never a symlink) whose name
# matches `rollout-*-<thread_id>.jsonl`; codex-host.mjs's own
# CODEX_HOME_RESUME_WHITELIST keeps exactly `sessions`, `config.toml` and
# `installation_id` across every per-turn cleanup for the same reason.
# thread_id is validated against THREAD_ID_PATTERN by the Python caller
# before it ever reaches this script's argv, so the only values spliced
# into the filename match here are already a fixed 8-4-4-4-12 hex shape --
# this still fails closed (prints 'false', never raises) on a merely-
# absent/empty sessions/ directory, and verify_stopped_history's caller
# treats "false" as Rejected, not as a pass.
THREAD_FILE_PRESENT = """import os, sys
thread_id = sys.argv[1]
suffix = '-' + thread_id + '.jsonl'
root = '/workspace/codex-home/sessions'
found = False
if os.path.isdir(root) and not os.path.islink(root):
    for current, _dirs, files in os.walk(root):
        for name in files:
            if not (name.startswith('rollout-') and name.endswith(suffix)):
                continue
            full = os.path.join(current, name)
            if os.path.islink(full):
                continue
            if os.path.isfile(full):
                found = True
                break
        if found:
            break
print('true' if found else 'false')
"""


def _thread_file_present(broker, image, volume, thread_id):
    from .upgrade_linux import run_volume_probe
    if not isinstance(thread_id, str) or not THREAD_ID_PATTERN.fullmatch(thread_id):
        return False
    result = run_volume_probe(broker, image, volume, THREAD_FILE_PRESENT, thread_id)
    return result is True


def engine_for_key(broker, key):
    """Reads the persisted engine for a workspace key directly, without
    needing a constructed Session first (contract 3.1's rebuild_unknown_
    references needs to know which class to instantiate *before* it can
    build one). Looked up straight from workspace_values; defaults to
    'pi' exactly like value_get's own default-on-miss convention, since
    every workspace created before this feature existed is implicitly Pi.
    """
    with broker.ledger.lock:
        row = broker.ledger.db.execute(
            'SELECT value FROM workspace_values WHERE workspace=? AND name=?', (key, 'engine')).fetchone()
    return decode(row[0]) if row else 'pi'


def set_engine_for_session(session, engine):
    """Writes the engine marker into workspace_values the same way every
    other per-workspace value is persisted (workspace.value_set), once,
    at session-creation time. Never overwritten afterward -- there is no
    call site that changes an existing session's engine.
    """
    from .workspace import value_set
    value_set(session, 'engine', engine)


# ---------------------------------------------------------------------------
# map_event: pure function, contract 3.6. Input is one decoded Codex --json
# event (the `event` field of a codex_event codex-bridge-v1 record); output
# is a list of zero or more plain dicts shaped like the runner events Pi's
# own _apply_record already feeds into Ledger.event()/observe_event(). Never
# touches a Session, the ledger, or any lock -- CodexSession._apply_record
# is the only caller, and it is the one that actually writes these out.
# ---------------------------------------------------------------------------

_COMMAND_TRUNCATE = 4000
_OUTPUT_TAIL_TRUNCATE = 8000
# Batch 1 item 2 (contract section 8, "提示与失败区分"): an item-level error
# (config warning/deprecation/model-rerouted) or a bare top-level `error`
# event is never itself a turn failure in codex-cli 0.172.0 -- only
# `turn.failed` is. Both map to this same non-error notice event instead of
# `{'type':'error'}`, so CodexSession._apply_codex_event never sets
# self.error for them (see its own comment on mapped_type=='error').
_NOTICE_MESSAGE_TRUNCATE = 500
# Batch 1 item 3 (contract section 8, "思考摘要"): the model's own reasoning
# *summary* text (never the raw/original reasoning, never encrypted
# content) -- capped well under pi_runner.server's own public_value filter
# boundary and under the runner<->Django wire limits.
_REASONING_SUMMARY_TRUNCATE = 4000


def _truncate(text, limit, *, tail=False):
    if not isinstance(text, str):
        text = '' if text is None else str(text)
    if len(text) <= limit:
        return text
    return text[-limit:] if tail else text[:limit]


def _item_id(item):
    # CLI item IDs are unique within a turn. Do not derive a substitute from
    # a tool name, call order, arguments, or a provider-internal identifier.
    value = item.get('id') if isinstance(item, dict) else None
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9._:-]{1,160}', value) else None


def map_event(event):
    if not isinstance(event, dict) or not isinstance(event.get('type'), str):
        return [{'type': 'codex_unmapped', 'codexType': _truncate(event.get('type') if isinstance(event, dict) else None, 64)}]
    kind = event['type']
    if kind == 'thread.started':
        thread_id = event.get('thread_id')
        return [{'type': 'codex_thread', 'threadId': thread_id if isinstance(thread_id, str) else None}]
    if kind == 'turn.started':
        return [{'type': 'agent_start'}]
    if kind == 'item.started' or kind == 'item.updated' or kind == 'item.completed':
        item = event.get('item')
        if not isinstance(item, dict):
            return [{'type': 'codex_unmapped', 'codexType': _truncate(kind, 64)}]
        item_type = item.get('type')
        item_id = _item_id(item)
        call = {'toolCallId': item_id} if item_id else {}
        if item_type == 'reasoning':
            if kind == 'item.completed':
                text = item.get('text')
                if isinstance(text, str) and text:
                    return [{'type': 'codex_reasoning_summary', 'message': _truncate(text, _REASONING_SUMMARY_TRUNCATE)}]
            return []  # never falls to disk, matching Pi's own thinking-event handling
        if item_type == 'command_execution':
            if kind == 'item.started':
                return [{'type': 'tool_execution_start', 'toolName': 'exec_command', **call,
                         'command': _truncate(item.get('command'), _COMMAND_TRUNCATE)}]
            if kind == 'item.completed':
                return [{'type': 'tool_execution_end', 'toolName': 'exec_command', **call,
                         'command': _truncate(item.get('command'), _COMMAND_TRUNCATE),
                         'output': _truncate(item.get('aggregated_output'), _OUTPUT_TAIL_TRUNCATE, tail=True),
                         'exitCode': item.get('exit_code') if isinstance(item.get('exit_code'), int) else None,
                         'status': item.get('status')}]
            return []
        if item_type == 'mcp_tool_call':
            if kind == 'item.started':
                return [{'type': 'tool_execution_start', 'toolName': 'system_tool', **call, 'name': item.get('tool'),
                         'server': item.get('server'), 'arguments': item.get('arguments')}]
            if kind == 'item.completed':
                return [{'type': 'tool_execution_end', 'toolName': 'system_tool', **call, 'name': item.get('tool'),
                         'server': item.get('server'), 'arguments': item.get('arguments'),
                         'result': item.get('result'), 'error': item.get('error'), 'status': item.get('status')}]
            return []
        if item_type == 'collab_tool_call':
            # Batch 2 item 5 (task brief): one subagent event per
            # item.started/item.completed, carrying only tool, status, the
            # *count* of receiver_thread_ids (never the thread ids
            # themselves -- those are Codex-internal identifiers, not
            # something the UI needs to show or Django needs to store),
            # and a truncated prompt preview. Real-container probe
            # (2026-12-07, containers/pi-agent/run_codex_batch2_probe*.py)
            # confirmed the exact item shape: {id, type:'collab_tool_call',
            # tool, sender_thread_id, receiver_thread_ids, prompt,
            # agents_states, status}; `tool` is usually the collaborator
            # namespace function name (spawn_agent/send_input/close_agent/
            # resume_agent per CODEX_MULTI_AGENT_TOOLS in backend/
            # ai_assistant/pi_codex.py), but not always verbatim -- the same
            # probe found wait_agent's own call surfaces here as "wait", a
            # shorter internal label, not the function name. Passed through
            # untouched either way: this module never special-cases by
            # value, only the frontend's display label mapping (app/
            # ai-pi-agent-view.tsx's CODEX_SUBAGENT_TOOL_LABELS) needs to
            # know both spellings exist. `agents_states` -- which carries
            # each receiver's own completed `message` text once a
            # wait_agent call returns it (confirmed by the same probe) --
            # is deliberately never forwarded here: a spawned
            # collaborator's own answer text is not reviewed/bounded
            # content the way exec_command's output or an assistant_message
            # already is, and the task brief only ever asks for tool/
            # status/receiver count/prompt preview, never the collaborator
            # replies themselves.
            receivers = item.get('receiver_thread_ids')
            return [{'type': 'codex_subagent', 'tool': item.get('tool') if isinstance(item.get('tool'), str) else None,
                     'status': item.get('status') if isinstance(item.get('status'), str) else None,
                     'receiverCount': len(receivers) if isinstance(receivers, list) else 0,
                     'prompt': _truncate(item.get('prompt'), _NOTICE_MESSAGE_TRUNCATE) if item.get('prompt') is not None else None}]
        if item_type == 'file_change' and kind == 'item.completed':
            changes = item.get('changes')
            return [{'type': 'tool_execution_end', 'toolName': 'file_change', **call,
                     'changes': changes[:50] if isinstance(changes, list) else []}]
        if item_type == 'agent_message' and kind == 'item.completed':
            message = {'type': 'assistant_message', 'text': item.get('text') if isinstance(item.get('text'), str) else ''}
            # Only recognized public phase labels are meaningful. Older CLI
            # builds omit them entirely. Never infer a final answer from order.
            phase = item.get('phase')
            if phase in ('commentary', 'partial_answer', 'final_answer'):
                message['phase'] = phase
            return [message]
        if item_type == 'error' and kind == 'item.completed':
            # Batch 1 item 2: a config/deprecation/model-rerouted item-level
            # error is a notice, never a turn failure -- the message itself
            # is now allowed to travel (truncated), unlike the old
            # codex_item_error mapping that deliberately dropped it; this is
            # purposeful in 0.172.0 (ConfigWarning/DeprecationNotice text is
            # meant to be user-visible), not a relaxation of a secret-path
            # concern -- see codex_notice's own call site in Django (pi_
            # worker.ingest), which is Codex-session-only.
            message = item.get('message')
            return [{'type': 'codex_notice', 'message': _truncate(message, _NOTICE_MESSAGE_TRUNCATE)}]
        return [{'type': 'codex_unmapped', 'codexType': _truncate(item_type, 64)}]
    if kind == 'turn.completed':
        return [{'type': 'codex_usage', 'usage': event.get('usage') if isinstance(event.get('usage'), dict) else {}}]
    if kind == 'turn.failed':
        return [{'type': 'error', 'code': 'codex_turn_failed'}]
    if kind == 'error':
        # Batch 1 item 2 (contract section 8): a bare top-level `error`
        # event (e.g. "Reconnecting...", also seen mid-retry) is not itself
        # a turn failure in codex-cli 0.172.0 -- only turn.failed is. This
        # used to share the codex_turn_failed mapping with turn.failed;
        # splitting it out here keeps a transient/informational top-level
        # error from ever setting self.error, while turn.failed still does.
        message = event.get('message')
        return [{'type': 'codex_notice', 'message': _truncate(message, _NOTICE_MESSAGE_TRUNCATE)}]
    return [{'type': 'codex_unmapped', 'codexType': _truncate(kind, 64)}]


class CodexSession(Session):
    def __init__(self, broker, identity, container, volume, skills):
        super().__init__(broker, identity, container, volume, skills)
        self.max_record = MAX_BRIDGE_RECORD
        self.engine = 'codex'
        self.saw_turn_completed = False
        self.thread_id = None
        self.host_ready = threading.Event()
        self._startup_wakeup = None
        self.turn_waiters = {}  # turnId -> queue.Queue(maxsize=1) for turn_accepted
        self.turn_exit_waiters = {}  # turnId -> queue.Queue(maxsize=1) for turn_exit

    def read(self, proc=None):
        proc = proc or self.proc
        try:
            super().read(proc)
        finally:
            with self.lock:
                if self.proc is proc and self._startup_wakeup is not None:
                    self._startup_wakeup.set()

    # -----------------------------------------------------------------
    # 3.2 start
    # -----------------------------------------------------------------
    def start(self, labels=None, history=None):
        if labels is None:
            labels = self.image_labels()
        if labels.get('teruisi.pi.codex') is None:
            raise ValueError('workspace_codex_image_required')
        # An earlier image may speak v2 but lack the private part-digest
        # contract. Negotiate before ingress, never discover this at ACK.
        self.artifact_protocol = 2 if (
            labels.get('teruisi.pi.artifacts') == '2'
            and labels.get('teruisi.pi.artifact-parts') == '1') else None
        self.native_capabilities = True
        self.local_restore_protocol = False
        self.local_bound = False
        self.workspace_version = labels.get('teruisi.pi.workspace')
        self.skill_version = getattr(self, 'skill_version', '1.0.0')
        self.commands = []
        proc = self.broker.popen(['start', '--attach', '--interactive', self.container])
        ready = threading.Event()
        wakeup = threading.Event()
        with self.lock:
            self.proc = proc
            self.host_ready = ready
            self._startup_wakeup = wakeup
        threading.Thread(target=self.read, args=(proc,), daemon=True).start()
        threading.Thread(target=self.drain_stderr, args=(proc,), daemon=True).start()
        self.write({'type': 'runner_init', 'engine': 'codex', 'sessionId': 'conversation', 'skillIds': [], 'skillVersion': '1.0.0'}, expected_proc=proc)
        wakeup.wait(HOST_READY_TIMEOUT_S)
        if not ready.is_set():
            raise ValueError('codex_startup_failed')
        self.baseline_processes = set(self.broker.process_inventory(self))
        from .workspace import value_set
        value_set(self, 'baselineProcesses', sorted(self.baseline_processes))

    # -----------------------------------------------------------------
    # 3.3 capability binding -- no RPC, no container command.
    # -----------------------------------------------------------------
    _REASONING_EFFORTS = {'minimal', 'low', 'medium', 'high', 'xhigh'}

    def _bind_settings(self, gateway, model=None, admission=None):
        from .admission import install, check
        if admission is not None:
            install(self, admission)
        fence = check(self)
        if model is None:
            model = getattr(self, 'model', None)
        if (not isinstance(model, dict)
                or any(type(model.get(k)) is not int or model[k] < 1 for k in ('contextWindow', 'maxTokens'))):
            raise ValueError('model_metadata_required')
        projected = {k: model[k] for k in ('contextWindow', 'maxTokens') if k in model}
        # Batch 1 item 5 (contract section 8, "思考档位生效"): Django's own
        # model_binding (backend/ai_assistant/pi_native.py) sends the
        # requested level under 'thinkingLevel', never 'reasoningEffort' --
        # CodexSession used to only ever read the latter, which this
        # workspace's own session.bind() call site never sends, so
        # model_reasoning_effort was never actually put on the Codex argv
        # (codex-host.mjs's buildConfigOverrideArgs). 'reasoningEffort' is
        # still read first (and still wins) in case any future caller binds
        # using that key directly -- 'thinkingLevel' is only consulted when
        # 'reasoningEffort' is absent or None, never both at once. Values
        # outside the five Codex-recognized efforts (e.g. Pi's own 'off'/
        # 'max') are silently ignored here, exactly like the contract's "只
        # 接受 minimal/low/medium/high/xhigh，其余忽略" -- not a rejection,
        # since a 'thinkingLevel' this session doesn't yet support (off/max)
        # is also not a shape error the way an explicit, out-of-range
        # 'reasoningEffort' is (test_bind_rejects_unsupported_reasoning_
        # effort's own 'max' case stays a hard ValueError for that key).
        effort = model.get('reasoningEffort')
        if effort is not None:
            if effort not in self._REASONING_EFFORTS:
                raise ValueError('unsupported_thinking_level')
            projected['reasoningEffort'] = effort
        else:
            level = model.get('thinkingLevel')
            # Review fix: Pi's 'max' maps to Codex's highest effort; 'off'
            # must reach the model catalog so Codex sends no effort at all.
            if level == 'max':
                level = 'xhigh'
            if isinstance(level, str) and level in self._REASONING_EFFORTS:
                projected['reasoningEffort'] = level
            elif level == 'off':
                projected['reasoningOff'] = True
        # Batch 1 item 4 (contract section 8, "模型参数"): carried through so
        # turn_start.model.supportedThinkingLevels reaches codex-host.mjs's
        # per-turn model catalog JSON (containers/pi-agent/codex-host.mjs's
        # buildModelCatalog) -- never validated against the five Codex
        # efforts here, since Django's own set (off/minimal/low/medium/
        # high/xhigh/max, pi_workspace.effective_model) is a superset and
        # the catalog builder itself is the one that intersects it with
        # what Codex recognizes.
        supported = model.get('supportedThinkingLevels')
        if isinstance(supported, list) and all(isinstance(level, str) for level in supported):
            projected['supportedThinkingLevels'] = supported
        self.model = projected
        self.effective_model = dict(projected)
        self.gateway = gateway
        self.local_bound = False

    # -----------------------------------------------------------------
    # 3.4 begin_prompt
    # -----------------------------------------------------------------
    def begin_prompt(self, job, message):
        from .workspace import value_get
        turn_id = job['operationId']
        self.saw_turn_completed = False  # fresh per turn; see _apply_turn_exit
        waiter = queue.Queue(maxsize=1)
        with self.lock:
            self.turn_waiters[turn_id] = waiter
        self.write({'t': 'turn_start', 'turnId': turn_id, 'threadId': value_get(self, 'codexThreadId'),
                    'prompt': message, 'model': getattr(self, 'model', {}),
                    **({'artifactFolder': self.artifacts.folder} if getattr(self, 'artifacts', None) else {})})
        try:
            waiter.get(timeout=TURN_ACCEPTED_TIMEOUT_S)
            accepted = True
        except queue.Empty:
            accepted = False
        finally:
            with self.lock:
                self.turn_waiters.pop(turn_id, None)
        if not accepted:
            self.fail('prompt_outcome_unknown')
            return
        with self.lock:
            if self.phase == 'dispatching':
                self.phase = 'accepted'
        event = self.broker.ledger.event(self, {'type': 'response', 'id': job['operationId'] + ':prompt',
                                                 'success': True, 'data': {'disposition': 'started'}})
        self.prompt_response_seq = event['eventSeq']

    # -----------------------------------------------------------------
    # 3.5 bridge_request -- container http_request -> pendingGatewayRequests
    # -> bridge() -> pi_gateway.execute() -> gateway_response, unchanged.
    # -----------------------------------------------------------------
    def bridge_request(self, record):
        turn_id = record.get('turnId')
        req_id = record.get('reqId')
        route = record.get('route')
        try:
            with self.lock:
                job = self.active
            if (not job or not self.gateway or self.revoked or self.phase not in {'dispatching', 'accepted', 'running'}
                    or turn_id != job['operationId'] or not isinstance(req_id, str) or not re.fullmatch(r'[a-f0-9-]{36}', req_id)):
                raise ValueError('operation_revoked')
            kind = 'codex_model' if route == 'responses' else 'codex_mcp' if route == 'mcp' else None
            if kind is None:
                raise ValueError('invalid_gateway_request')
            payload = {'kind': kind, 'requestId': req_id, 'capability': self.gateway['capability']}
            if kind == 'codex_model':
                payload['body'] = record.get('body')
            else:
                payload['mcp'] = record.get('body')
            from .admission import check as admission_check
            payload['admission'] = admission_check(self)
            wire = {**{k: job[k] for k in IDENTITY}, **payload}
            raw = encode(wire)
            digest = hashlib.sha256(raw).hexdigest()
            with self.broker.ledger.lock, self.broker.ledger.db:
                self.broker.ledger.db.execute('INSERT INTO gateway VALUES (?,?,?,?)', (job['operationId'], req_id, digest, 'dispatching'))
            pending = {'request': wire, 'queue': queue.Queue(maxsize=1)}
            with self.lock:
                self.gateway_pending[req_id] = pending
            while True:
                if self.active is not job or self.revoked:
                    raise ValueError('operation_revoked')
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError('gateway_result_unknown')
                try:
                    response = pending['queue'].get(timeout=min(.5, remaining))
                    break
                except queue.Empty:
                    continue
            if self.active is not job or self.revoked:
                raise ValueError('operation_revoked')
            with self.broker.ledger.lock, self.broker.ledger.db:
                self.broker.ledger.db.execute('UPDATE gateway SET status=? WHERE operation=? AND request=?', ('complete', job['operationId'], req_id))
            with self.lock:
                self.gateway_pending.pop(req_id, None)
            self._deliver_bridge_response(turn_id, req_id, response)
        except Exception:
            with self.lock:
                job = self.active
                if job is not None and job.get('operationId') == turn_id and not self.revoked and self.phase not in {'disposed', 'frozen', 'freezing'}:
                    self.error = 'gateway_unknown'
                    self.revoked = True
                    self.broker.ledger.event(self, {'type': 'gateway_unknown'}, job)
                self.gateway_pending.pop(req_id, None)
            try:
                self.write({'t': 'http_response', 'turnId': turn_id, 'reqId': req_id, 'status': 502,
                            'json': {'error': 'gateway_unknown'}, 'last': True})
            except (OSError, ValueError):
                pass

    def _deliver_bridge_response(self, turn_id, req_id, response):
        """Writes one gateway response back to the container as one or more
        http_response records, each <=1 MiB of `events`/`json`, per
        contract 3.5 step 4. `response` here is exactly the dict Django's
        gateway_response command delivered (the `response` field of
        {'requestId','response'} -- see Broker.execute's gateway_response
        branch, unchanged).
        """
        status = response.get('status', 200) if isinstance(response, dict) else 502
        content_type = response.get('contentType') if isinstance(response, dict) else None
        # Only an actual 200 ever carries `events` (contract 4.2 step 6: the
        # SSE replay shape is specific to a successful model_relay/mcp
        # result). Every non-200 status goes through codex-forwarder.mjs's
        # own non-200 branch, which only ever looks at `json`
        # (codex-forwarder.mjs's deliverResponse) -- branching on the
        # status itself here, rather than merely on which key happens to
        # be present, keeps that in sync even if a future caller ever
        # mis-shapes a non-200 response with a stray empty `events` list.
        if status == 200 and isinstance(response, dict) and isinstance(response.get('events'), list):
            events = response['events']
            if not events:
                self.write({'t': 'http_response', 'turnId': turn_id, 'reqId': req_id, 'status': status,
                            'contentType': content_type, 'events': [], 'part': 0, 'last': True})
                return
            part = 0
            chunk = []
            chunk_bytes = 0
            for item in events:
                size = len(encode(item))
                if chunk and chunk_bytes + size > 1024 * 1024:
                    self.write({'t': 'http_response', 'turnId': turn_id, 'reqId': req_id, 'status': status,
                                'contentType': content_type, 'events': chunk, 'part': part, 'last': False})
                    part += 1
                    chunk = []
                    chunk_bytes = 0
                chunk.append(item)
                chunk_bytes += size
            self.write({'t': 'http_response', 'turnId': turn_id, 'reqId': req_id, 'status': status,
                        'contentType': content_type, 'events': chunk, 'part': part, 'last': True})
        else:
            body = response.get('json') if isinstance(response, dict) else {'error': 'gateway_unknown'}
            self.write({'t': 'http_response', 'turnId': turn_id, 'reqId': req_id, 'status': status,
                        'contentType': content_type, 'json': body, 'part': 0, 'last': True})

    # -----------------------------------------------------------------
    # 3.6 _apply_record -- codex-bridge-v1 shape (keyed by 't'), never the
    # Pi RPC shape (keyed by 'type'). The only record kinds codex-host.mjs
    # ever writes to stdout are host_ready/turn_accepted/http_request/
    # codex_event/local_reject/turn_exit/host_error (contract section 2.5).
    # -----------------------------------------------------------------
    def _apply_record(self, record, proc):
        if not isinstance(record, dict) or not isinstance(record.get('t'), str):
            raise ValueError('invalid_rpc_record')
        kind = record['t']
        if kind == 'host_ready':
            if proc is None or self.proc is proc:
                self.host_ready.set()
                if self._startup_wakeup is not None:
                    self._startup_wakeup.set()
            return
        if kind == 'turn_accepted':
            waiter = self.turn_waiters.get(record.get('turnId'))
            if waiter:
                waiter.put_nowait(True)
            return
        if kind == 'http_request':
            threading.Thread(target=self.bridge_request, args=(record,), daemon=True).start()
            return
        if kind == 'local_reject':
            if self.active:
                self.broker.ledger.event(self, {'type': 'codex_local_reject', 'method': record.get('method'), 'path': record.get('path')})
            return
        if kind == 'codex_event':
            self._apply_codex_event(record)
            return
        if kind == 'turn_exit':
            self._apply_turn_exit(record)
            return
        if kind == 'host_error':
            self.fail('rpc_protocol_unknown')
            return
        if kind == 'zombie_alert':
            # Second-review item 3 (changed approach): now that
            # codex-reaper.py does the real reaping, this is a non-fatal
            # observational signal (contract 2.6) -- it is recorded as
            # evidence when there is an active job to attach it to, but
            # never fails the session or changes its phase. codex-host.mjs
            # may still send this without an active turn in flight (e.g.
            # a check right after an abort settles); dropping it silently
            # in that case matches local_reject's own convention above.
            if self.active:
                self.broker.ledger.event(self, {'type': 'codex_zombie_alert', 'code': record.get('code'), 'count': record.get('count')})
            return

    def _apply_codex_event(self, record):
        if not self.active or ('turnId' in record and record['turnId'] != self.active['operationId']):
            return
        for mapped in map_event(record.get('event')):
            mapped_type = mapped.get('type')
            if mapped_type == 'codex_thread':
                self._apply_thread_started(mapped.get('threadId'))
                continue
            if mapped_type == 'codex_unmapped':
                continue  # contract 4.7: never falls to disk
            if mapped_type in ('assistant_message', 'codex_subagent'):
                item_id = _item_id(record['event'].get('item'))
                if item_id:
                    mapped['messageId' if mapped_type == 'assistant_message' else 'toolCallId'] = item_id
            item = self.broker.ledger.event(self, mapped)
            if self.phase in {'disposed', 'frozen', 'freezing', 'unknown'}:
                continue
            if mapped_type == 'agent_start':
                self.phase = 'running'
            elif mapped_type == 'codex_usage':
                self.saw_turn_completed = True
            # Contract section 8 (batch 1 item 2): only turn.failed (mapped
            # code codex_turn_failed) sets the session-level error. A
            # per-item error or a bare top-level `error` event is now mapped
            # to codex_notice, not 'error' at all -- it is reported as an
            # event but does NOT by itself fail the whole turn; the turn's
            # own eventual turn_exit code is still the authority on the
            # outcome.
            elif mapped_type == 'error' and mapped.get('code') == 'codex_turn_failed':
                self.error = 'codex_turn_failed'
            self._last_event_seq = item['eventSeq']

    def _apply_thread_started(self, thread_id):
        if not isinstance(thread_id, str) or not THREAD_ID_PATTERN.fullmatch(thread_id):
            self.fail('codex_thread_changed')
            return
        from .workspace import value_get, value_set
        existing = value_get(self, 'codexThreadId')
        if existing is not None and existing != thread_id:
            self.fail('codex_thread_changed')
            return
        if existing is None:
            value_set(self, 'codexThreadId', thread_id)
        self.thread_id = thread_id
        if self.active:
            self.broker.ledger.event(self, {'type': 'codex_thread', 'threadId': thread_id})

    def _apply_turn_exit(self, record):
        turn_id = record.get('turnId')
        waiter = self.turn_exit_waiters.get(turn_id)
        if waiter:
            waiter.put_nowait(record)
        if not self.active or self.active['operationId'] != turn_id:
            return
        if self.phase in {'disposed', 'frozen', 'freezing', 'unknown'}:
            return
        # Second-review fix (severe, contract 3.8): a bridge_request
        # failure (3.5 step 5) already recorded error='gateway_unknown'
        # and revoked=True *before* this turn_exit ever arrives -- Codex
        # itself then typically exits non-zero after its own request got
        # the 502, and would otherwise reach the `else` branch below and
        # overwrite 'gateway_unknown' with 'codex_exit_<code>', turning a
        # genuinely unknown result into a false 'failed' (or, if aborted
        # also raced in, a false 'aborted'). complete() (server.py) only
        # ever reads self.error=='gateway_unknown' to decide unknown, so
        # once it is set here it must never be replaced by anything this
        # function would otherwise compute from `record`.
        already_unknown = self.error == 'gateway_unknown'
        aborted = bool(record.get('aborted'))
        code = record.get('code')
        if already_unknown:
            pass  # keep the gateway_unknown verdict; do not touch error
        elif aborted:
            self.error = 'aborted'
        elif code == 0 and self.saw_turn_completed:
            pass  # normal settlement, no error
        elif code == 0 and not self.saw_turn_completed:
            # codex exited 0 without ever reporting turn.completed -- an
            # incomplete turn is a result-unknown condition (contract 3.8),
            # not a quiet success.
            self.fail('codex_turn_incomplete')
            return
        else:
            safe_code = re.sub(r'[^a-z_0-9]', '_', str(code if code is not None else 'none')).lower()
            self.error = ('codex_exit_' + safe_code)[:64]
        self.phase = 'settling'
        event = self.broker.ledger.event(self, {'type': 'agent_settled'})
        self.settled_event_seq = event['eventSeq']
        threading.Thread(target=self.complete, daemon=True).start()

    # -----------------------------------------------------------------
    # 3.7 helper used by server.py's abort branch: writes {'t':'abort'} and
    # waits (bounded) for the matching turn_exit, per contract 3.8's "abort
    # 后 30 秒无 turn_exit -> fail('abort_unknown')".
    # -----------------------------------------------------------------
    def send_abort(self, turn_id):
        waiter = queue.Queue(maxsize=1)
        with self.lock:
            self.turn_exit_waiters[turn_id] = waiter
        try:
            self.write({'t': 'abort', 'turnId': turn_id})
            try:
                waiter.get(timeout=ABORT_TIMEOUT_S)
            except queue.Empty:
                self.fail('abort_unknown')
        finally:
            with self.lock:
                self.turn_exit_waiters.pop(turn_id, None)

    # -----------------------------------------------------------------
    # 7.2: idle stop/resume history, implemented independently of Pi's
    # register_session()-based record_stop_history/verify_stopped_history.
    # -----------------------------------------------------------------
    def record_stop_history(self):
        from .workspace import value_get, value_set
        value_set(self, 'stoppedHistory', {'threadId': value_get(self, 'codexThreadId'), 'seq': self.last_seq})

    def verify_stopped_history(self):
        """Contract 7.2. Unlike Pi's own verify_stopped_history, this must
        not trust workspace_values alone: a session whose persisted
        codexThreadId points at a thread that CODEX_HOME no longer
        actually has evidence for (volume tampered with, partial restore,
        etc.) must come back Rejected, not silently resume against a
        thread_id argv string that `codex exec resume` will reject or,
        worse, silently start a *new* thread under.

        At the point this runs (server.py's reclaim_stopped/start_stopped,
        both before the real container is (re)created for this call), the
        container may not exist yet -- only the volume persists across a
        reclaim. So this probes the *volume*, the same way Pi's own
        verify_stopped_history does (upgrade_linux.run_volume_probe: a
        throwaway --rm container, read-only volume-nocopy mount, no exec
        into anything), never `docker exec` into a stopped/absent
        container.
        """
        from .workspace import value_get, Rejected
        proof = value_get(self, 'stoppedHistory')
        thread_id = value_get(self, 'codexThreadId')
        if proof is None:
            if thread_id is not None or self.last_seq != 0:
                raise Rejected('workspace_history_unverified')
            return {'threadId': None, 'seq': self.last_seq}
        if proof.get('threadId') != thread_id or proof.get('seq') != self.last_seq:
            raise Rejected('workspace_history_unverified')
        if thread_id is not None and not _thread_file_present(self.broker, self.image, self.volume, thread_id):
            raise Rejected('workspace_history_unverified')
        return proof
