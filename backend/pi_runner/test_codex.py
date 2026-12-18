"""Unit tests for backend/pi_runner/codex.py. Pure Python, no Docker, no WSL.

Contract: docs/ai-capability-gap-plan-20261204/CODEX-PILOT-CONTRACT.md
section 3.9.
"""
import io
import json
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import uuid

from .codex import (
    CodexSession, map_event, engine_for_key, set_engine_for_session,
)
from .protocol import decode, encode, workspace_key
from .server import Broker, Ledger, Session
from .workspace import init_ledger, value_get, value_set, Rejected, dispatch as workspace_dispatch
from . import runtime_upgrade


def identity(**overrides):
    base = {'operationId': 'op-' + uuid.uuid4().hex, 'ownerId': 'fixture@example.invalid',
            'conversationId': 'conv-' + uuid.uuid4().hex, 'epoch': 1, 'generation': 1, 'seq': 1}
    base.update(overrides)
    return base


class CodexTestCase(unittest.TestCase):
    """Common fixture: a private temp dir holding a real (but tiny) Ledger,
    wired into a SimpleNamespace broker stub so a CodexSession can use
    value_get/value_set and ledger.event() exactly like it would against a
    real Broker, without any Docker/subprocess/HTTP dependency. The ledger's
    sqlite connection is always closed before the temp dir is torn down --
    otherwise Windows refuses to delete the still-open .sqlite3 file.
    """

    def make_broker(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ledger = Ledger(tmp / 'ledger.sqlite3')
        self.addCleanup(ledger.db.close)
        init_ledger(ledger)
        return SimpleNamespace(ledger=ledger, image='sha256:' + 'a' * 64, state=tmp,
                                gateway_url='http://127.0.0.1:8112/api/ai/pi/gateway',
                                save_session=lambda session: None)

    def make_session(self, cls=CodexSession, broker=None, **id_overrides):
        broker = broker or self.make_broker()
        ident = identity(**id_overrides)
        return cls(broker, ident, 'fixture-container', 'fixture-volume', [])


_HEX_TAG = {'r': 'a', 'c': 'b', 'm': 'c', 'e': 'd', 'x': 'e', 'y': 'f', 'z': '0', 'd': '1', 'a': '2'}


def hex_request_id(tag):
    """A requestId shaped exactly like bridge_request's own validator wants
    ([a-f0-9-]{36}, the same pattern as a UUID4's string form). Callers
    pass a mnemonic single-letter tag per test (not necessarily hex
    itself); it is mapped to a real hex digit here so every id this
    helper returns is guaranteed to pass that regex."""
    digit = _HEX_TAG[tag]
    return (digit * 8 + '-' + digit * 4 + '-' + digit * 4 + '-' + digit * 4 + '-' + digit * 12)


class MapEventTests(unittest.TestCase):
    def test_malformed_or_non_dict_event_is_unmapped(self):
        # A non-dict event (or no 'type' key at all) has nothing to report
        # and collapses to an empty codexType, never a crash or a literal
        # "None" string. A dict that does have a 'type' key, just not a
        # string one, still reports whatever value it actually got
        # (stringified) rather than discarding it.
        self.assertEqual(map_event(None), [{'type': 'codex_unmapped', 'codexType': ''}])
        self.assertEqual(map_event({'nope': 1}), [{'type': 'codex_unmapped', 'codexType': ''}])
        self.assertEqual(map_event({'type': 123}), [{'type': 'codex_unmapped', 'codexType': '123'}])

    def test_thread_started(self):
        out = map_event({'type': 'thread.started', 'thread_id': 'abc'})
        self.assertEqual(out, [{'type': 'codex_thread', 'threadId': 'abc'}])

    def test_thread_started_non_string_id_maps_to_none(self):
        out = map_event({'type': 'thread.started', 'thread_id': 42})
        self.assertEqual(out, [{'type': 'codex_thread', 'threadId': None}])

    def test_turn_started(self):
        self.assertEqual(map_event({'type': 'turn.started'}), [{'type': 'agent_start'}])

    def test_reasoning_item_never_falls_to_disk_except_its_completed_summary(self):
        # Batch 1 item 3: the raw/original reasoning text never falls to
        # disk at any point in its lifecycle (started/updated, or a
        # completed item with no text at all) -- only a *non-empty*
        # completed summary becomes a codex_reasoning_summary event, never
        # anything carrying encrypted_content or the original reasoning.
        for kind in ('item.started', 'item.updated'):
            self.assertEqual(map_event({'type': kind, 'item': {'type': 'reasoning', 'text': 'thinking...'}}), [])
        self.assertEqual(map_event({'type': 'item.completed', 'item': {'type': 'reasoning', 'text': None}}), [])
        self.assertEqual(map_event({'type': 'item.completed', 'item': {'type': 'reasoning'}}), [])
        self.assertEqual(map_event({'type': 'item.completed', 'item': {'type': 'reasoning', 'text': ''}}), [])

    def test_reasoning_item_completed_with_summary_text_maps_to_reasoning_summary(self):
        out = map_event({'type': 'item.completed', 'item': {'type': 'reasoning', 'text': '**Checking 30-day trend**'}})
        self.assertEqual(out, [{'type': 'codex_reasoning_summary', 'message': '**Checking 30-day trend**'}])

    def test_reasoning_summary_text_truncated_to_4000(self):
        long_text = 'x' * 5000
        out = map_event({'type': 'item.completed', 'item': {'type': 'reasoning', 'text': long_text}})
        self.assertEqual(len(out[0]['message']), 4000)
        self.assertEqual(out[0]['message'], long_text[:4000])

    def test_command_execution_started(self):
        out = map_event({'type': 'item.started', 'item': {'type': 'command_execution', 'id': 'c1', 'command': 'ls -la'}})
        self.assertEqual(out, [{'type': 'tool_execution_start', 'toolName': 'exec_command', 'toolCallId': 'c1', 'command': 'ls -la'}])

    def test_command_execution_completed(self):
        out = map_event({'type': 'item.completed', 'item': {
            'type': 'command_execution', 'id': 'c1', 'command': 'ls', 'aggregated_output': 'ok\n', 'exit_code': 0, 'status': 'completed'}})
        self.assertEqual(out, [{'type': 'tool_execution_end', 'toolName': 'exec_command', 'toolCallId': 'c1',
                                 'command': 'ls', 'output': 'ok\n', 'exitCode': 0, 'status': 'completed'}])

    def test_command_execution_truncates_command_head_and_output_tail(self):
        long_command = 'x' * 5000
        long_output = 'y' * 9000
        out = map_event({'type': 'item.completed', 'item': {
            'type': 'command_execution', 'id': 'c1', 'command': long_command, 'aggregated_output': long_output,
            'exit_code': 1, 'status': 'completed'}})
        self.assertEqual(len(out[0]['command']), 4000)
        self.assertEqual(out[0]['command'], long_command[:4000])
        self.assertEqual(len(out[0]['output']), 8000)
        self.assertEqual(out[0]['output'], long_output[-8000:])  # tail, not head

    def test_command_execution_non_int_exit_code_becomes_none(self):
        out = map_event({'type': 'item.completed', 'item': {
            'type': 'command_execution', 'id': 'c1', 'command': 'x', 'aggregated_output': '', 'exit_code': None, 'status': 'killed'}})
        self.assertIsNone(out[0]['exitCode'])

    def test_mcp_tool_call_started_and_completed(self):
        started = map_event({'type': 'item.started', 'item': {
            'type': 'mcp_tool_call', 'server': 'teruisi', 'tool': 'erp_stockquantity_get', 'arguments': {'a': 1}}})
        self.assertEqual(started, [{'type': 'tool_execution_start', 'toolName': 'system_tool', 'name': 'erp_stockquantity_get',
                                     'server': 'teruisi', 'arguments': {'a': 1}}])
        completed = map_event({'type': 'item.completed', 'item': {
            'type': 'mcp_tool_call', 'server': 'teruisi', 'tool': 'erp_stockquantity_get', 'arguments': {'a': 1},
            'result': {'content': [{'type': 'text', 'text': 'ok'}]}, 'error': None, 'status': 'completed'}})
        self.assertEqual(completed, [{'type': 'tool_execution_end', 'toolName': 'system_tool', 'name': 'erp_stockquantity_get',
                                       'server': 'teruisi', 'arguments': {'a': 1},
                                       'result': {'content': [{'type': 'text', 'text': 'ok'}]}, 'error': None, 'status': 'completed'}])

    def test_collab_tool_call_started_and_completed(self):
        # Batch 2 item 5: real shape confirmed against codex-cli 0.172.0
        # (containers/pi-agent/run_codex_batch2_probe*.py, 2026-12-07).
        started = map_event({'type': 'item.started', 'item': {
            'id': 'item_0', 'type': 'collab_tool_call', 'tool': 'spawn_agent',
            'sender_thread_id': 'root-thread', 'receiver_thread_ids': [], 'prompt': 'sub-agent task', 'agents_states': {}, 'status': 'in_progress'}})
        self.assertEqual(started, [{'type': 'codex_subagent', 'tool': 'spawn_agent', 'status': 'in_progress',
                                     'receiverCount': 0, 'prompt': 'sub-agent task'}])
        completed = map_event({'type': 'item.completed', 'item': {
            'id': 'item_0', 'type': 'collab_tool_call', 'tool': 'spawn_agent', 'sender_thread_id': 'root-thread',
            'receiver_thread_ids': ['sub-thread-1'], 'prompt': 'sub-agent task',
            'agents_states': {'sub-thread-1': {'status': 'pending_init', 'message': None}}, 'status': 'completed'}})
        self.assertEqual(completed, [{'type': 'codex_subagent', 'tool': 'spawn_agent', 'status': 'completed',
                                       'receiverCount': 1, 'prompt': 'sub-agent task'}])

    def test_collab_tool_call_never_forwards_agents_states_or_receiver_thread_ids(self):
        out = map_event({'type': 'item.completed', 'item': {
            'type': 'collab_tool_call', 'tool': 'wait_agent', 'receiver_thread_ids': ['t1', 't2'],
            'agents_states': {'t1': {'status': 'completed', 'message': 'THE SUBAGENT FINAL ANSWER TEXT'}}, 'status': 'completed'}})
        self.assertEqual(out, [{'type': 'codex_subagent', 'tool': 'wait_agent', 'status': 'completed', 'receiverCount': 2, 'prompt': None}])
        serialized = str(out)
        self.assertNotIn('THE SUBAGENT FINAL ANSWER TEXT', serialized)
        self.assertNotIn('t1', serialized)

    def test_collab_tool_call_prompt_truncated_to_500(self):
        out = map_event({'type': 'item.started', 'item': {'type': 'collab_tool_call', 'tool': 'spawn_agent', 'prompt': 'x' * 900, 'status': 'in_progress'}})
        self.assertEqual(len(out[0]['prompt']), 500)

    def test_collab_tool_call_non_list_receiver_thread_ids_becomes_zero(self):
        out = map_event({'type': 'item.completed', 'item': {'type': 'collab_tool_call', 'tool': 'send_input', 'receiver_thread_ids': 'not-a-list', 'status': 'completed'}})
        self.assertEqual(out[0]['receiverCount'], 0)

    def test_collab_tool_call_missing_prompt_stays_none(self):
        out = map_event({'type': 'item.completed', 'item': {'type': 'collab_tool_call', 'tool': 'close_agent', 'status': 'completed'}})
        self.assertIsNone(out[0]['prompt'])

    def test_collab_tool_call_tool_field_passed_through_verbatim_even_when_not_the_function_name(self):
        # Real-container probe (2026-12-07, run_codex_batch2_probe_wait.py)
        # found wait_agent's own call surfaces here as tool:"wait", not
        # "wait_agent" -- map_event never special-cases by value, it is a
        # pure pass-through; this pins that regardless of whether the
        # string happens to match a CODEX_MULTI_AGENT_TOOLS function name.
        out = map_event({'type': 'item.completed', 'item': {'type': 'collab_tool_call', 'tool': 'wait', 'status': 'completed'}})
        self.assertEqual(out[0]['tool'], 'wait')

    def test_file_change_completed_caps_at_50_changes(self):
        changes = [{'path': f'/workspace/outputs/f{i}.txt', 'kind': 'created'} for i in range(80)]
        out = map_event({'type': 'item.completed', 'item': {'type': 'file_change', 'changes': changes}})
        self.assertEqual(out[0]['toolName'], 'file_change')
        self.assertEqual(len(out[0]['changes']), 50)
        self.assertEqual(out[0]['changes'], changes[:50])

    def test_file_change_non_list_changes_becomes_empty(self):
        out = map_event({'type': 'item.completed', 'item': {'type': 'file_change', 'changes': 'not-a-list'}})
        self.assertEqual(out[0]['changes'], [])

    def test_agent_message_completed(self):
        out = map_event({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'final answer'}})
        self.assertEqual(out, [{'type': 'assistant_message', 'text': 'final answer'}])

    def test_agent_message_non_string_text_becomes_empty_string(self):
        out = map_event({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': None}})
        self.assertEqual(out, [{'type': 'assistant_message', 'text': ''}])

    def test_item_error_completed_maps_to_codex_notice_not_error(self):
        # Batch 1 item 2: an item-level error (config/deprecation/
        # model-rerouted) is a notice, not a turn failure -- the message
        # itself now travels (truncated), since 0.172.0 config/deprecation
        # text is meant to be user-visible (contract section 8).
        out = map_event({'type': 'item.completed', 'item': {'type': 'error', 'message': 'Model metadata for `operation-model` not found'}})
        self.assertEqual(out, [{'type': 'codex_notice', 'message': 'Model metadata for `operation-model` not found'}])

    def test_item_error_message_truncated_to_500(self):
        long_message = 'x' * 600
        out = map_event({'type': 'item.completed', 'item': {'type': 'error', 'message': long_message}})
        self.assertEqual(out[0]['type'], 'codex_notice')
        self.assertEqual(len(out[0]['message']), 500)
        self.assertEqual(out[0]['message'], long_message[:500])

    def test_item_error_non_string_message_becomes_empty_string(self):
        out = map_event({'type': 'item.completed', 'item': {'type': 'error', 'message': None}})
        self.assertEqual(out, [{'type': 'codex_notice', 'message': ''}])

    def test_unknown_item_type_is_unmapped(self):
        out = map_event({'type': 'item.completed', 'item': {'type': 'something_new'}})
        self.assertEqual(out, [{'type': 'codex_unmapped', 'codexType': 'something_new'}])

    def test_item_started_or_updated_with_no_terminal_mapping_is_dropped_or_unmapped(self):
        # command_execution/mcp_tool_call silently drop on 'item.updated'
        # (neither started nor completed -- there is no useful transition
        # to report). file_change/agent_message/error only map on
        # 'completed'; seeing them on 'started' falls through to the
        # generic codex_unmapped catch-all instead (contract 3.6's "其他未
        # 知类型" row), not a silent drop -- these item types are expected
        # to eventually arrive as 'completed', so a 'started' sighting of
        # them is itself unexpected shape worth recording as unmapped.
        self.assertEqual(map_event({'type': 'item.updated', 'item': {'type': 'command_execution', 'id': 'c', 'command': 'x'}}), [])
        self.assertEqual(map_event({'type': 'item.started', 'item': {'type': 'file_change', 'changes': []}}),
                          [{'type': 'codex_unmapped', 'codexType': 'file_change'}])
        self.assertEqual(map_event({'type': 'item.started', 'item': {'type': 'agent_message', 'text': 'x'}}),
                          [{'type': 'codex_unmapped', 'codexType': 'agent_message'}])

    def test_item_event_with_non_dict_item_is_unmapped(self):
        self.assertEqual(map_event({'type': 'item.completed', 'item': 'not-a-dict'}),
                          [{'type': 'codex_unmapped', 'codexType': 'item.completed'}])

    def test_turn_completed_usage(self):
        out = map_event({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}})
        self.assertEqual(out, [{'type': 'codex_usage', 'usage': {'input_tokens': 10, 'output_tokens': 5}}])

    def test_turn_completed_non_dict_usage_becomes_empty_dict(self):
        out = map_event({'type': 'turn.completed', 'usage': None})
        self.assertEqual(out, [{'type': 'codex_usage', 'usage': {}}])

    def test_turn_failed_sets_codex_turn_failed(self):
        self.assertEqual(map_event({'type': 'turn.failed'}), [{'type': 'error', 'code': 'codex_turn_failed'}])

    def test_bare_top_level_error_is_a_notice_not_a_turn_failure(self):
        # Batch 1 item 2 (contract section 8): a bare top-level `error`
        # event (e.g. "Reconnecting..." during a retry) is never itself a
        # turn failure in codex-cli 0.172.0 -- only turn.failed is. This
        # used to share codex_turn_failed with turn.failed; now it is a
        # notice instead, same as an item-level error.
        out = map_event({'type': 'error', 'message': 'Reconnecting...'})
        self.assertEqual(out, [{'type': 'codex_notice', 'message': 'Reconnecting...'}])

    def test_bare_top_level_error_without_message_becomes_empty_string(self):
        out = map_event({'type': 'error'})
        self.assertEqual(out, [{'type': 'codex_notice', 'message': ''}])

    def test_bare_top_level_error_message_truncated_to_500(self):
        long_message = 'y' * 600
        out = map_event({'type': 'error', 'message': long_message})
        self.assertEqual(len(out[0]['message']), 500)

    def test_unknown_top_level_type_is_unmapped_and_truncated_to_64(self):
        long_type = 'x' * 200
        out = map_event({'type': long_type})
        self.assertEqual(out, [{'type': 'codex_unmapped', 'codexType': long_type[:64]}])


class EngineStorageTests(CodexTestCase):
    def test_engine_defaults_to_pi_when_never_set(self):
        broker = self.make_broker()
        self.assertEqual(engine_for_key(broker, 'nonexistent-key'), 'pi')

    def test_set_engine_persists_and_is_read_back(self):
        session = self.make_session()
        set_engine_for_session(session, 'codex')
        self.assertEqual(engine_for_key(session.broker, session.key), 'codex')
        self.assertEqual(value_get(session, 'engine'), 'codex')


class CodexSessionBindTests(CodexTestCase):
    def test_bind_stores_model_and_gateway_without_any_rpc(self):
        session = self.make_session()
        session.write = MagicMock(side_effect=AssertionError('CodexSession.bind must never write to the container'))
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            session.bind(gateway, {'contextWindow': 1000, 'maxTokens': 100})
        self.assertEqual(session.gateway, gateway)
        self.assertEqual(session.model, {'contextWindow': 1000, 'maxTokens': 100})
        self.assertEqual(session.effective_model, {'contextWindow': 1000, 'maxTokens': 100})
        session.write.assert_not_called()

    def test_bind_carries_reasoning_effort_when_valid(self):
        session = self.make_session()
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            session.bind(gateway, {'contextWindow': 1000, 'maxTokens': 100, 'reasoningEffort': 'high'})
        self.assertEqual(session.model['reasoningEffort'], 'high')

    def test_bind_rejects_unsupported_reasoning_effort(self):
        session = self.make_session()
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            with self.assertRaisesRegex(ValueError, 'unsupported_thinking_level'):
                session.bind(gateway, {'contextWindow': 1000, 'maxTokens': 100, 'reasoningEffort': 'max'})

    def test_bind_rejects_missing_or_invalid_model_metadata(self):
        session = self.make_session()
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            with self.assertRaisesRegex(ValueError, 'model_metadata_required'):
                session.bind(gateway, {'contextWindow': 0, 'maxTokens': 100})

    def test_bind_rejects_malformed_gateway_shape_same_as_pi(self):
        session = self.make_session()
        with self.assertRaisesRegex(ValueError, 'invalid_gateway_binding'):
            session.bind({'url': 'http://wrong'}, {'contextWindow': 1000, 'maxTokens': 100})

    def test_bind_falls_back_to_thinking_level_when_reasoning_effort_absent(self):
        # Batch 1 item 5: Django's own model_binding sends 'thinkingLevel',
        # never 'reasoningEffort' -- this is the field CodexSession must
        # actually read for model_reasoning_effort to ever reach argv.
        session = self.make_session()
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            session.bind(gateway, {'contextWindow': 1000, 'maxTokens': 100, 'thinkingLevel': 'high'})
        self.assertEqual(session.model['reasoningEffort'], 'high')

    def test_bind_reasoning_effort_wins_over_thinking_level_when_both_present(self):
        session = self.make_session()
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            session.bind(gateway, {'contextWindow': 1000, 'maxTokens': 100, 'reasoningEffort': 'low', 'thinkingLevel': 'high'})
        self.assertEqual(session.model['reasoningEffort'], 'low')

    def test_bind_ignores_thinking_level_outside_the_five_codex_efforts(self):
        # 'off'/'max' are real Pi thinkingLevel values but not ones Codex
        # itself recognizes as model_reasoning_effort -- contract: "只接受
        # minimal/low/medium/high/xhigh，其余忽略", not a rejection.
        session = self.make_session()
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            session.bind(gateway, {'contextWindow': 1000, 'maxTokens': 100, 'thinkingLevel': 'off'})
        self.assertNotIn('reasoningEffort', session.model)
        # Review fix: 'off' is carried so the model catalog declares no effort.
        self.assertIs(session.model.get('reasoningOff'), True)

    def test_bind_maps_pi_max_thinking_level_to_codex_xhigh(self):
        session = self.make_session()
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            session.bind(gateway, {'contextWindow': 1000, 'maxTokens': 100, 'thinkingLevel': 'max'})
        self.assertEqual(session.model['reasoningEffort'], 'xhigh')
        self.assertNotIn('reasoningOff', session.model)

    def test_bind_without_either_reasoning_key_has_no_reasoning_effort(self):
        session = self.make_session()
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            session.bind(gateway, {'contextWindow': 1000, 'maxTokens': 100})
        self.assertNotIn('reasoningEffort', session.model)

    def test_bind_carries_supported_thinking_levels_through_for_the_model_catalog(self):
        # Batch 1 item 4: turn_start.model.supportedThinkingLevels is what
        # codex-host.mjs's per-turn model catalog JSON intersects against
        # the five Codex-recognized efforts.
        session = self.make_session()
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            session.bind(gateway, {'contextWindow': 1000, 'maxTokens': 100, 'supportedThinkingLevels': ['off', 'low', 'medium', 'max']})
        self.assertEqual(session.model['supportedThinkingLevels'], ['off', 'low', 'medium', 'max'])

    def test_bind_ignores_malformed_supported_thinking_levels(self):
        session = self.make_session()
        gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute'}):
            session.bind(gateway, {'contextWindow': 1000, 'maxTokens': 100, 'supportedThinkingLevels': 'not-a-list'})
        self.assertNotIn('supportedThinkingLevels', session.model)


class ThreadIdOnceTests(CodexTestCase):
    def test_first_thread_started_writes_codex_thread_id_once(self):
        session = self.make_session()
        session.active = session.identity
        thread_id = '01a2488b-bf6d-7843-9a52-d1d278db3f4e'
        session._apply_thread_started(thread_id)
        self.assertEqual(value_get(session, 'codexThreadId'), thread_id)
        self.assertEqual(session.thread_id, thread_id)
        self.assertIsNone(session.error)

    def test_same_thread_id_repeated_is_a_no_op(self):
        session = self.make_session()
        session.active = session.identity
        thread_id = '01a2488b-bf6d-7843-9a52-d1d278db3f4e'
        session._apply_thread_started(thread_id)
        session._apply_thread_started(thread_id)
        self.assertEqual(value_get(session, 'codexThreadId'), thread_id)
        self.assertIsNone(session.error)

    def test_changed_thread_id_is_fail_codex_thread_changed(self):
        session = self.make_session()
        session.active = session.identity
        session._apply_thread_started('01a2488b-bf6d-7843-9a52-d1d278db3f4e')
        session._apply_thread_started('11a2488b-bf6d-7843-9a52-d1d278db3f4e')
        self.assertEqual(session.phase, 'unknown')
        self.assertEqual(session.error, 'codex_thread_changed')

    def test_malformed_thread_id_shape_is_fail_codex_thread_changed(self):
        session = self.make_session()
        session.active = session.identity
        session._apply_thread_started('not-a-uuid-shape')
        self.assertEqual(session.phase, 'unknown')
        self.assertEqual(session.error, 'codex_thread_changed')
        self.assertIsNone(value_get(session, 'codexThreadId'))


class ApplyRecordAndTurnLifecycleTests(CodexTestCase):
    def setUp(self):
        self.session = self.make_session()
        self.session.active = self.session.identity
        self.session.phase = 'dispatching'
        self.session.deadline = time.monotonic() + 30

    def test_host_ready_sets_event(self):
        self.assertFalse(self.session.host_ready.is_set())
        self.session._apply_record({'t': 'host_ready', 'version': 'codex-bridge-v1', 'codex': '0.172.0'}, None)
        self.assertTrue(self.session.host_ready.is_set())

    def test_turn_accepted_wakes_the_matching_waiter_only(self):
        import queue
        wrong_waiter = queue.Queue(maxsize=1)
        right_waiter = queue.Queue(maxsize=1)
        self.session.turn_waiters = {'other-turn': wrong_waiter, self.session.identity['operationId']: right_waiter}
        self.session._apply_record({'t': 'turn_accepted', 'turnId': self.session.identity['operationId']}, None)
        self.assertTrue(right_waiter.get_nowait())
        self.assertTrue(wrong_waiter.empty())

    def test_full_turn_sequence_maps_events_and_settles(self):
        turn_id = self.session.identity['operationId']
        self.session._apply_record({'t': 'codex_event', 'turnId': turn_id, 'event': {'type': 'thread.started', 'thread_id': '01a2488b-bf6d-7843-9a52-d1d278db3f4e'}}, None)
        self.session._apply_record({'t': 'codex_event', 'turnId': turn_id, 'event': {'type': 'turn.started'}}, None)
        self.assertEqual(self.session.phase, 'running')
        self.session._apply_record({'t': 'codex_event', 'turnId': turn_id, 'event': {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'hi'}}}, None)
        self.session._apply_record({'t': 'codex_event', 'turnId': turn_id, 'event': {'type': 'turn.completed', 'usage': {}}}, None)
        with patch.object(self.session, 'complete'):
            self.session._apply_record({'t': 'turn_exit', 'turnId': turn_id, 'code': 0, 'signal': None, 'aborted': False}, None)
            time.sleep(0.05)  # complete() runs on its own thread
        self.assertIsNone(self.session.error)
        self.assertEqual(self.session.phase, 'settling')
        self.assertEqual(value_get(self.session, 'codexThreadId'), '01a2488b-bf6d-7843-9a52-d1d278db3f4e')

    def test_turn_exit_aborted_sets_error_aborted(self):
        turn_id = self.session.identity['operationId']
        with patch.object(self.session, 'complete'):
            self.session._apply_record({'t': 'turn_exit', 'turnId': turn_id, 'code': None, 'signal': 'SIGKILL', 'aborted': True}, None)
            time.sleep(0.05)
        self.assertEqual(self.session.error, 'aborted')
        self.assertEqual(self.session.phase, 'settling')

    def test_turn_exit_nonzero_code_sets_sanitized_codex_exit_code(self):
        turn_id = self.session.identity['operationId']
        with patch.object(self.session, 'complete'):
            self.session._apply_record({'t': 'turn_exit', 'turnId': turn_id, 'code': 70, 'signal': None, 'aborted': False}, None)
            time.sleep(0.05)
        self.assertEqual(self.session.error, 'codex_exit_70')

    def test_turn_exit_after_gateway_unknown_does_not_overwrite_error_with_exit_code(self):
        # Second-review fix (severe, contract 3.8): a bridge request
        # failure sets error='gateway_unknown' before Codex's own
        # non-zero exit is even observed. _apply_turn_exit must not then
        # clobber it with codex_exit_<n> -- gateway_unknown is itself
        # already a definitive "this must resolve to unknown" verdict.
        turn_id = self.session.identity['operationId']
        self.session.error = 'gateway_unknown'
        self.session.revoked = True
        with patch.object(self.session, 'complete'):
            self.session._apply_record({'t': 'turn_exit', 'turnId': turn_id, 'code': 1, 'signal': None, 'aborted': False}, None)
            time.sleep(0.05)
        self.assertEqual(self.session.error, 'gateway_unknown')
        self.assertEqual(self.session.phase, 'settling')

    def test_turn_exit_aborted_after_gateway_unknown_does_not_overwrite_error_with_aborted(self):
        # Same fix, but for the case where abort and a gateway failure
        # race: the turn_exit that eventually arrives is itself marked
        # aborted=True, which must not override the earlier gateway_unknown
        # verdict either.
        turn_id = self.session.identity['operationId']
        self.session.error = 'gateway_unknown'
        self.session.revoked = True
        with patch.object(self.session, 'complete'):
            self.session._apply_record({'t': 'turn_exit', 'turnId': turn_id, 'code': None, 'signal': 'SIGINT', 'aborted': True}, None)
            time.sleep(0.05)
        self.assertEqual(self.session.error, 'gateway_unknown')
        self.assertEqual(self.session.phase, 'settling')

    def test_turn_exit_code_zero_without_turn_completed_is_result_unknown(self):
        turn_id = self.session.identity['operationId']
        # codex exited 0 but never produced turn.completed -- an incomplete
        # turn must not be read as a quiet success (contract 3.8).
        self.session._apply_record({'t': 'turn_exit', 'turnId': turn_id, 'code': 0, 'signal': None, 'aborted': False}, None)
        self.assertEqual(self.session.phase, 'unknown')
        self.assertEqual(self.session.error, 'codex_turn_incomplete')

    def test_host_error_record_fails_unknown_with_rpc_protocol_unknown(self):
        self.session._apply_record({'t': 'host_error', 'code': 'codex_bridge_protocol_error'}, None)
        self.assertEqual(self.session.phase, 'unknown')
        self.assertEqual(self.session.error, 'rpc_protocol_unknown')

    def test_local_reject_is_recorded_as_an_event_not_an_error(self):
        turn_id = self.session.identity['operationId']
        self.session._apply_record({'t': 'local_reject', 'turnId': turn_id, 'method': 'GET', 'path': '/v1/models'}, None)
        self.assertIsNone(self.session.error)
        with self.session.broker.ledger.lock:
            rows = self.session.broker.ledger.db.execute(
                "SELECT record FROM events WHERE workspace=?", (self.session.key,)).fetchall()
        kinds = [decode(row[0])['type'] for row in rows]
        self.assertIn('codex_local_reject', kinds)

    def test_zombie_alert_is_recorded_as_an_event_and_never_fails_the_session(self):
        # Second-review item 3: codex-host.mjs's zombie_alert is purely
        # observational now that codex-reaper.py does the real reaping --
        # it must never set self.error or change self.phase.
        turn_id = self.session.identity['operationId']
        self.session._apply_record({'t': 'zombie_alert', 'code': 'codex_zombie_threshold_exceeded', 'count': 40}, None)
        self.assertIsNone(self.session.error)
        self.assertEqual(self.session.phase, 'dispatching')
        with self.session.broker.ledger.lock:
            rows = self.session.broker.ledger.db.execute(
                "SELECT record FROM events WHERE workspace=?", (self.session.key,)).fetchall()
        events = [decode(row[0]) for row in rows]
        alert = next(e for e in events if e['type'] == 'codex_zombie_alert')
        self.assertEqual(alert['code'], 'codex_zombie_threshold_exceeded')
        self.assertEqual(alert['count'], 40)

    def test_zombie_alert_without_an_active_job_is_dropped_not_raised(self):
        self.session.active = None
        self.session._apply_record({'t': 'zombie_alert', 'code': 'codex_proc_sweep_unreadable'}, None)  # must not raise

    def test_item_error_does_not_fail_the_session_by_itself(self):
        turn_id = self.session.identity['operationId']
        self.session._apply_record({'t': 'codex_event', 'turnId': turn_id, 'event': {
            'type': 'item.completed', 'item': {'type': 'error', 'message': 'tool blew up'}}}, None)
        self.assertIsNone(self.session.error)
        self.assertEqual(self.session.phase, 'dispatching')
        with self.session.broker.ledger.lock:
            rows = self.session.broker.ledger.db.execute(
                "SELECT record FROM events WHERE workspace=?", (self.session.key,)).fetchall()
        events = [decode(row[0]) for row in rows]
        notice = next(e for e in events if e['type'] == 'codex_notice')
        self.assertEqual(notice['message'], 'tool blew up')

    def test_bare_top_level_error_record_does_not_fail_the_session_either(self):
        turn_id = self.session.identity['operationId']
        self.session._apply_record({'t': 'codex_event', 'turnId': turn_id, 'event': {'type': 'error', 'message': 'Reconnecting...'}}, None)
        self.assertIsNone(self.session.error)
        self.assertEqual(self.session.phase, 'dispatching')

    def test_reasoning_summary_event_falls_to_disk_but_never_fails_the_session(self):
        turn_id = self.session.identity['operationId']
        self.session._apply_record({'t': 'codex_event', 'turnId': turn_id, 'event': {
            'type': 'item.completed', 'item': {'type': 'reasoning', 'text': 'Checking the data...'}}}, None)
        self.assertIsNone(self.session.error)
        with self.session.broker.ledger.lock:
            rows = self.session.broker.ledger.db.execute(
                "SELECT record FROM events WHERE workspace=?", (self.session.key,)).fetchall()
        events = [decode(row[0]) for row in rows]
        summary = next(e for e in events if e['type'] == 'codex_reasoning_summary')
        self.assertEqual(summary['message'], 'Checking the data...')

    def test_http_request_is_dispatched_to_bridge_request_on_its_own_thread(self):
        turn_id = self.session.identity['operationId']
        seen = threading.Event()
        calling_thread = []

        def fake_bridge_request(record):
            calling_thread.append(threading.current_thread())
            seen.set()
        self.session.bridge_request = fake_bridge_request
        self.session._apply_record({'t': 'http_request', 'turnId': turn_id, 'reqId': 'r1', 'route': 'responses', 'body': {}}, None)
        self.assertTrue(seen.wait(2))
        self.assertNotEqual(calling_thread[0], threading.current_thread())

    def test_codex_unmapped_events_never_fall_to_disk(self):
        turn_id = self.session.identity['operationId']
        before = self.session.broker.ledger.db.execute(
            "SELECT COUNT(*) FROM events WHERE workspace=?", (self.session.key,)).fetchone()[0]
        self.session._apply_record({'t': 'codex_event', 'turnId': turn_id, 'event': {'type': 'some.unknown.codex.event'}}, None)
        after = self.session.broker.ledger.db.execute(
            "SELECT COUNT(*) FROM events WHERE workspace=?", (self.session.key,)).fetchone()[0]
        self.assertEqual(before, after)

    def test_invalid_record_shape_raises(self):
        with self.assertRaises(ValueError):
            self.session._apply_record({'type': 'not-a-bridge-shape'}, None)  # 'type' not 't'
        with self.assertRaises(ValueError):
            self.session._apply_record('not-a-dict', None)


class FakeProcDrivenFullTurnTests(CodexTestCase):
    """Contract 3.9: 'drive CodexSession with a fake proc (pipe pair)'.

    Unlike the other test classes above, which call _apply_record()
    directly, this drives the real Session.read() loop (inherited
    unchanged from Pi) over an actual byte stream standing in for the
    container's stdout, and captures what write() sends back as though
    it were the container's real stdin -- the same SimpleNamespace(stdout=
    io.BytesIO(...)) fake-proc idiom test_live_skill_change.py already
    uses for the Pi path, applied to the codex-bridge-v1 shape instead.
    """

    def make_fake_proc(self, lines):
        raw = b''.join(encode(line) + b'\n' for line in lines)
        return SimpleNamespace(stdout=io.BytesIO(raw))

    def make_still_running_fake_proc(self, lines, release_event):
        """Like make_fake_proc, but stdout blocks (rather than returning
        EOF) once the scripted lines run out, until release_event is set --
        standing in for a real codex-host.mjs, which never closes stdout
        just because one turn settled. Only the io.BytesIO stand-in's
        finite length, not anything under test, would otherwise race
        read() to a premature EOF (and the pi_process_exited fail() that
        follows) before this test gets to make its own assertions."""
        raw = b''.join(encode(line) + b'\n' for line in lines)
        buffer = io.BytesIO(raw)

        class StillRunningStdout:
            def readline(self, limit):
                data = buffer.readline(limit)
                if data:
                    return data
                release_event.wait()
                return b''

            def close(self):
                pass
        return SimpleNamespace(stdout=StillRunningStdout())

    def test_full_closed_loop_turn_start_through_http_response(self):
        session = self.make_session()
        job = session.identity
        session.active = job
        session.phase = 'dispatching'
        session.deadline = time.monotonic() + 30
        session.gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        value_set(session, 'admission', {'mode': 'execute', 'rootSessionId': job['conversationId'],
            'modeRevision': 1, 'admissionEpoch': 1, 'treeVersion': 1, 'scopeSha256': 'a' * 64})
        written = []
        write_lock = threading.Lock()

        def capture_write(record, expected_proc=None):
            with write_lock:
                written.append(record)
        session.write = capture_write

        req_id = hex_request_id('c')
        turn_id = job['operationId']
        release = threading.Event()
        proc = self.make_still_running_fake_proc([
            {'t': 'host_ready', 'version': 'codex-bridge-v1', 'codex': '0.172.0'},
            {'t': 'turn_accepted', 'turnId': turn_id},
            {'t': 'http_request', 'turnId': turn_id, 'reqId': req_id, 'route': 'responses', 'body': {'model': 'operation-model'}},
            {'t': 'codex_event', 'turnId': turn_id, 'event': {'type': 'thread.started', 'thread_id': '01a2488b-bf6d-7843-9a52-d1d278db3f4e'}},
            {'t': 'codex_event', 'turnId': turn_id, 'event': {'type': 'turn.started'}},
            {'t': 'codex_event', 'turnId': turn_id, 'event': {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'done'}}},
            {'t': 'codex_event', 'turnId': turn_id, 'event': {'type': 'turn.completed', 'usage': {}}},
            {'t': 'turn_exit', 'turnId': turn_id, 'code': 0, 'signal': None, 'aborted': False},
        ], release)
        session.proc = proc
        with patch.object(session, 'complete'):
            thread = threading.Thread(target=session.read, args=(proc,))
            thread.start()
            try:
                # turn_start -> turn_accepted is observed first (read()
                # applies records strictly in order, so by the time
                # http_request has been seen, turn_accepted has already
                # resolved begin_prompt's own waiter if one were pending --
                # here host_ready/turn_accepted/http_request are driven
                # directly over the pipe instead of through begin_prompt(),
                # closing exactly the loop contract 3.9 describes:
                # turn_start -> accepted -> http_request -> pending ->
                # gateway_response -> http_response).
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and req_id not in session.gateway_pending:
                    time.sleep(0.01)
                self.assertIn(req_id, session.gateway_pending, 'http_request over the pipe never reached gateway_pending')
                session.gateway_pending[req_id]['queue'].put({'status': 200, 'events': [
                    {'event': 'response.completed', 'data': {'type': 'response.completed'}}]})
                # _deliver_bridge_response's write() runs on
                # bridge_request's own thread, a separate race against
                # read()'s own progress through turn_exit -- wait on the
                # actual write, not merely on the session's phase.
                settle_deadline = time.monotonic() + 2
                while time.monotonic() < settle_deadline and not any(r.get('t') == 'http_response' for r in written):
                    time.sleep(0.01)
                while time.monotonic() < settle_deadline and session.phase not in {'settling', 'unknown'}:
                    time.sleep(0.01)
                self.assertTrue(session.host_ready.is_set())
                self.assertEqual(value_get(session, 'codexThreadId'), '01a2488b-bf6d-7843-9a52-d1d278db3f4e')
                self.assertIsNone(session.error)
                self.assertEqual(session.phase, 'settling')
                http_responses = [record for record in written if record.get('t') == 'http_response']
                self.assertEqual(len(http_responses), 1)
                self.assertEqual(http_responses[0]['reqId'], req_id)
                self.assertEqual(http_responses[0]['status'], 200)
                self.assertTrue(http_responses[0]['last'])
                with session.broker.ledger.lock:
                    status = session.broker.ledger.db.execute(
                        'SELECT status FROM gateway WHERE operation=? AND request=?', (job['operationId'], req_id)).fetchone()
                self.assertEqual(status[0], 'complete')
            finally:
                # Release the still-running stand-in's blocked readline so
                # the reader thread can exit cleanly instead of leaking a
                # thread blocked forever past the end of this test.
                release.set()
                thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_bridge_request_exception_over_the_pipe_never_replays_under_a_new_requestid(self):
        # Contract 3.8: a bridge request exception/timeout settles unknown
        # and must never be retried under a new requestId. This drives the
        # same http_request twice through the real read() loop -- the
        # second occurrence (simulating a runner replay attempt with the
        # identical reqId) must find nothing pending to attach to and must
        # not re-dispatch to Django a second time.
        session = self.make_session()
        job = session.identity
        session.active = job
        session.phase = 'dispatching'
        session.deadline = time.monotonic() - 1  # already expired -> every bridge_request fails fast
        session.gateway = {'url': session.broker.gateway_url, 'capability': 'x' * 32}
        written = []
        session.write = lambda record, expected_proc=None: written.append(record)
        req_id = hex_request_id('d')
        turn_id = job['operationId']
        proc = self.make_fake_proc([
            {'t': 'http_request', 'turnId': turn_id, 'reqId': req_id, 'route': 'responses', 'body': {}},
            {'t': 'http_request', 'turnId': turn_id, 'reqId': req_id, 'route': 'responses', 'body': {}},
        ])
        session.proc = proc
        thread = threading.Thread(target=session.read, args=(proc,))
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        # Each http_request line spawns its own daemon bridge_request
        # thread (contract 3.5: "开一个线程处理"); read() itself only
        # waits for those spawns, not for the threads it spawned to
        # finish writing their own 502s, so poll briefly for both.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len([r for r in written if r.get('t') == 'http_response']) < 2:
            time.sleep(0.01)
        http_responses = [r for r in written if r.get('t') == 'http_response']
        self.assertEqual(len(http_responses), 2)  # both attempts get told they failed
        self.assertTrue(all(r['status'] == 502 for r in http_responses))
        with session.broker.ledger.lock:
            rows = session.broker.ledger.db.execute(
                'SELECT COUNT(*) FROM gateway WHERE operation=? AND request=?', (job['operationId'], req_id)).fetchone()
        # Exactly one INSERT ever reaches the gateway table for this
        # reqId -- the first bridge_request call fails before reaching the
        # INSERT (deadline already elapsed), so even the "first" attempt
        # here never actually inserts; this asserts there is still no
        # duplicate/second row from the repeated reqId.
        self.assertLessEqual(rows[0], 1)


class BeginPromptTests(CodexTestCase):
    def test_turn_accepted_within_timeout_transitions_to_accepted_and_writes_response_event(self):
        session = self.make_session()
        job = session.identity
        session.active = job
        session.phase = 'dispatching'
        written = []
        session.write = lambda record: written.append(record)

        def accept_soon():
            time.sleep(0.05)
            waiter = session.turn_waiters.get(job['operationId'])
            if waiter:
                waiter.put_nowait(True)
        threading.Thread(target=accept_soon, daemon=True).start()
        session.begin_prompt(job, 'hello')
        self.assertEqual(session.phase, 'accepted')
        self.assertIsNone(session.error)
        self.assertEqual(written[0]['t'], 'turn_start')
        self.assertEqual(written[0]['prompt'], 'hello')

    def test_no_turn_accepted_within_timeout_fails_prompt_outcome_unknown(self):
        session = self.make_session()
        job = session.identity
        session.active = job
        session.phase = 'dispatching'
        session.write = MagicMock()
        with patch('pi_runner.codex.TURN_ACCEPTED_TIMEOUT_S', 0.05):
            session.begin_prompt(job, 'hello')
        self.assertEqual(session.phase, 'unknown')
        self.assertEqual(session.error, 'prompt_outcome_unknown')


class BridgeRequestTests(CodexTestCase):
    def setUp(self):
        self.session = self.make_session()
        self.job = self.session.identity
        self.session.active = self.job
        self.session.phase = 'running'
        self.session.deadline = time.monotonic() + 30
        self.session.gateway = {'url': self.session.broker.gateway_url, 'capability': 'x' * 32}
        # bridge_request's admission.check(self) needs a fence already
        # installed (pi_native.authorize's own equivalent check on the
        # Django side is the real gate for business-tool access; this
        # local fence only proves the session itself is in an executable
        # mode, matching Pi's gateway_call doing the same check).
        value_set(self.session, 'admission', {'mode': 'execute', 'rootSessionId': self.job['conversationId'],
            'modeRevision': 1, 'admissionEpoch': 1, 'treeVersion': 1, 'scopeSha256': 'a' * 64})
        self.written = []
        self.session.write = lambda record: self.written.append(record)

    def wait_for_pending(self, req_id, timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and req_id not in self.session.gateway_pending:
            time.sleep(0.01)
        return self.session.gateway_pending.get(req_id)

    def test_full_round_trip_responses_route_delivers_sse_events(self):
        req_id = hex_request_id('r')
        record = {'turnId': self.job['operationId'], 'reqId': req_id, 'route': 'responses', 'body': {'model': 'operation-model'}}
        thread = threading.Thread(target=self.session.bridge_request, args=(record,))
        thread.start()
        pending = self.wait_for_pending(req_id)
        self.assertIsNotNone(pending, 'bridge_request never registered a pending gateway request')
        pending['queue'].put({'status': 200, 'contentType': 'text/event-stream',
                               'events': [{'event': 'response.completed', 'data': {'type': 'response.completed'}}]})
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.written), 1)
        self.assertEqual(self.written[0]['t'], 'http_response')
        self.assertEqual(self.written[0]['status'], 200)
        self.assertTrue(self.written[0]['last'])
        self.assertEqual(self.written[0]['events'][0]['event'], 'response.completed')
        with self.session.broker.ledger.lock:
            status = self.session.broker.ledger.db.execute(
                'SELECT status FROM gateway WHERE operation=? AND request=?', (self.job['operationId'], req_id)).fetchone()
        self.assertEqual(status[0], 'complete')

    def test_large_events_are_chunked_under_1mib_per_http_response_part(self):
        req_id = hex_request_id('c')
        record = {'turnId': self.job['operationId'], 'reqId': req_id, 'route': 'responses', 'body': {}}
        thread = threading.Thread(target=self.session.bridge_request, args=(record,))
        thread.start()
        pending = self.wait_for_pending(req_id)
        big_events = [{'event': 'response.output_text.delta', 'data': {'delta': 'x' * 400000}} for _ in range(4)]
        pending['queue'].put({'status': 200, 'contentType': 'text/event-stream', 'events': big_events})
        thread.join(2)
        self.assertGreater(len(self.written), 1, 'expected more than one http_response part for >1MiB of events')
        for part in self.written[:-1]:
            self.assertFalse(part['last'])
        self.assertTrue(self.written[-1]['last'])
        parts = [p['part'] for p in self.written]
        self.assertEqual(parts, list(range(len(parts))))
        rebuilt = [event for part in self.written for event in part['events']]
        self.assertEqual(rebuilt, big_events)

    def test_mcp_route_sends_mcp_kind_and_delivers_json(self):
        req_id = hex_request_id('m')
        record = {'turnId': self.job['operationId'], 'reqId': req_id, 'route': 'mcp', 'body': {'method': 'tools/list', 'params': {}}}
        thread = threading.Thread(target=self.session.bridge_request, args=(record,))
        thread.start()
        pending = self.wait_for_pending(req_id)
        self.assertIsNotNone(pending)
        request_wire = pending['request']
        self.assertEqual(request_wire['kind'], 'codex_mcp')
        self.assertEqual(request_wire['mcp'], {'method': 'tools/list', 'params': {}})
        pending['queue'].put({'status': 200, 'json': {'tools': []}})
        thread.join(2)
        self.assertEqual(self.written[-1]['json'], {'tools': []})
        self.assertEqual(self.written[-1]['t'], 'http_response')

    def test_exception_during_dispatch_marks_gateway_unknown_and_returns_502_without_retry(self):
        req_id = hex_request_id('e')
        record = {'turnId': self.job['operationId'], 'reqId': req_id, 'route': 'responses', 'body': {}}
        self.session.deadline = time.monotonic() - 1  # already expired -> gateway_result_unknown branch
        self.session.bridge_request(record)
        self.assertEqual(self.session.error, 'gateway_unknown')
        self.assertTrue(self.session.revoked)
        self.assertEqual(self.written[-1]['status'], 502)
        self.assertEqual(self.written[-1]['json'], {'error': 'gateway_unknown'})
        self.assertNotIn(req_id, self.session.gateway_pending)

    def test_wrong_turn_id_is_rejected_as_operation_revoked_without_dispatch(self):
        # A mismatched turnId is a stale/foreign request, not evidence
        # against the *current* active operation -- the container still
        # gets told its request failed (502), but the real active job's
        # own error/revoked bookkeeping must be left alone.
        req_id = hex_request_id('x')
        record = {'turnId': 'not-the-active-turn', 'reqId': req_id, 'route': 'responses', 'body': {}}
        self.session.bridge_request(record)
        self.assertIsNone(self.session.error)
        self.assertFalse(self.session.revoked)
        self.assertEqual(self.written[-1]['status'], 502)
        self.assertEqual(self.written[-1]['turnId'], 'not-the-active-turn')
        self.assertNotIn(req_id, self.session.gateway_pending)

    def test_gateway_failure_then_nonzero_codex_exit_settles_as_unknown_not_failed(self):
        # Second-review fix (severe, contract 3.8), end to end through the
        # real (unmocked) complete(): a bridge request that fails sets
        # error='gateway_unknown'; Codex then typically exits non-zero
        # after receiving the 502 and reports that via a real turn_exit.
        # The final session phase after complete() runs must be 'unknown',
        # never 'failed' -- a real codex_exit_<n> must not have overwritten
        # the earlier gateway_unknown verdict.
        req_id = hex_request_id('e')
        record = {'turnId': self.job['operationId'], 'reqId': req_id, 'route': 'responses', 'body': {}}
        self.session.deadline = time.monotonic() - 1  # already expired -> fails immediately
        self.session.before_files = {}
        self.session.bridge_request(record)
        self.assertEqual(self.session.error, 'gateway_unknown')
        with patch.object(self.session.broker, 'transfer', return_value={'files': []}, create=True):
            self.session._apply_record({'t': 'turn_exit', 'turnId': self.job['operationId'], 'code': 1, 'signal': None, 'aborted': False}, None)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and self.session.phase == 'settling':
                time.sleep(0.01)
        self.assertEqual(self.session.phase, 'unknown')
        self.assertEqual(self.session.error, 'gateway_unknown')

    def test_gateway_failure_then_aborted_turn_exit_settles_as_unknown_not_aborted(self):
        # Same end-to-end check for the abort-races-with-gateway-failure
        # case: the eventual turn_exit carries aborted=True, which must
        # not turn the gateway_unknown verdict into a false 'aborted'
        # terminal phase either.
        req_id = hex_request_id('a')
        record = {'turnId': self.job['operationId'], 'reqId': req_id, 'route': 'responses', 'body': {}}
        self.session.deadline = time.monotonic() - 1
        self.session.before_files = {}
        self.session.bridge_request(record)
        self.assertEqual(self.session.error, 'gateway_unknown')
        with patch.object(self.session.broker, 'transfer', return_value={'files': []}, create=True):
            self.session._apply_record({'t': 'turn_exit', 'turnId': self.job['operationId'], 'code': None, 'signal': 'SIGINT', 'aborted': True}, None)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and self.session.phase == 'settling':
                time.sleep(0.01)
        self.assertEqual(self.session.phase, 'unknown')
        self.assertEqual(self.session.error, 'gateway_unknown')

    def test_unrecognized_route_is_rejected(self):
        req_id = hex_request_id('y')
        record = {'turnId': self.job['operationId'], 'reqId': req_id, 'route': 'not-a-real-route', 'body': {}}
        self.session.bridge_request(record)
        self.assertEqual(self.session.error, 'gateway_unknown')

    def test_non_200_response_always_delivers_json_even_if_an_events_key_is_also_present(self):
        # codex-forwarder.mjs's deliverResponse only ever reads `json` on a
        # non-200 status; branching here must follow status, not merely
        # whichever key happens to be present, so a stray `events: []`
        # alongside a 400 can never be mistaken for a successful SSE replay.
        req_id = hex_request_id('e')
        record = {'turnId': self.job['operationId'], 'reqId': req_id, 'route': 'responses', 'body': {}}
        thread = threading.Thread(target=self.session.bridge_request, args=(record,))
        thread.start()
        pending = self.wait_for_pending(req_id)
        pending['queue'].put({'status': 400, 'events': [], 'json': {'error': 'pi_codex_body_rejected'}})
        thread.join(2)
        self.assertEqual(self.written[-1]['status'], 400)
        self.assertEqual(self.written[-1]['json'], {'error': 'pi_codex_body_rejected'})
        self.assertNotIn('events', self.written[-1])

    def test_same_requestid_delivered_twice_is_not_redispatched(self):
        # Once bridge_request has popped a requestId out of gateway_pending
        # (normal completion), a second gateway_response for the same id
        # must not find a pending entry to attach to -- this mirrors Pi's
        # own "already completed" behavior and matters because contract
        # 3.5/3.8 forbid ever replaying a dispatched request.
        req_id = hex_request_id('z')
        record = {'turnId': self.job['operationId'], 'reqId': req_id, 'route': 'responses', 'body': {}}
        thread = threading.Thread(target=self.session.bridge_request, args=(record,))
        thread.start()
        pending = self.wait_for_pending(req_id)
        pending['queue'].put({'status': 200, 'events': []})
        thread.join(2)
        self.assertNotIn(req_id, self.session.gateway_pending)


class AbortTests(CodexTestCase):
    def test_send_abort_writes_abort_record_and_resolves_on_turn_exit(self):
        session = self.make_session()
        turn_id = session.identity['operationId']
        written = []
        session.write = lambda record: written.append(record)

        def respond_soon():
            time.sleep(0.05)
            session._apply_record({'t': 'turn_exit', 'turnId': turn_id, 'code': None, 'signal': 'SIGINT', 'aborted': True}, None)
        threading.Thread(target=respond_soon, daemon=True).start()
        with patch.object(session, 'complete'):
            session.send_abort(turn_id)
        self.assertEqual(written[0], {'t': 'abort', 'turnId': turn_id})
        self.assertNotIn(turn_id, session.turn_exit_waiters)

    def test_send_abort_without_turn_exit_fails_abort_unknown(self):
        session = self.make_session()
        turn_id = session.identity['operationId']
        session.write = MagicMock()
        with patch('pi_runner.codex.ABORT_TIMEOUT_S', 0.05):
            session.send_abort(turn_id)
        self.assertEqual(session.phase, 'unknown')
        self.assertEqual(session.error, 'abort_unknown')


class EngineMismatchAndImageLabelTests(CodexTestCase):
    def test_broker_create_rejects_codex_without_codex_label(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        broker = object.__new__(Broker)
        broker.lock = threading.RLock()
        broker.state = tmp
        broker.ledger = Ledger(broker.state / 'ledger.sqlite3')
        self.addCleanup(broker.ledger.db.close)
        init_ledger(broker.ledger)
        broker.namespace = 'pi-test-codex'
        broker.image = 'sha256:' + 'b' * 64
        broker.gateway_url = 'http://127.0.0.1:49159/api/ai/pi/gateway'
        broker.closing = False
        broker.sessions = {}
        broker.limits = {'workspaceBytes': 8388608, 'workspaceFiles': 100, 'idleSeconds': 1, 'maxSessions': 8}
        # A real image always has teruisi.pi.native-capabilities (contract
        # 1.4: one image serves both engines) -- only teruisi.pi.codex is
        # the thing an un-upgraded/pre-pilot image would be missing.
        broker.docker_command = MagicMock(return_value=encode([{'Config': {'Labels': {'teruisi.pi.native-capabilities': '1'}}}]))
        broker.container_exists = MagicMock(return_value=False)
        broker.managed_containers = MagicMock(return_value=[])
        job = {**identity(), 'command': 'create', 'payload': {'engine': 'codex',
               'gateway': {'url': broker.gateway_url, 'capability': 'x' * 32}, 'model': {'contextWindow': 1000, 'maxTokens': 100}}}
        with self.assertRaisesRegex(ValueError, '^workspace_codex_image_required$'):
            broker.create(job)

    def test_broker_create_rejects_unknown_engine_value(self):
        broker = object.__new__(Broker)
        broker.lock = threading.RLock()
        job = {**identity(), 'command': 'create', 'payload': {'engine': 'not-a-real-engine'}}
        with self.assertRaisesRegex(ValueError, '^invalid_engine$'):
            broker.create(job)

    def test_existing_session_engine_mismatch_is_rejected(self):
        broker = object.__new__(Broker)
        broker.lock = threading.RLock()
        job = identity()
        key = workspace_key(job)
        session = Session(SimpleNamespace(image='sha256:' + 'a' * 64), job, 'c', 'v', [])
        broker.sessions = {key: session}
        with self.assertRaisesRegex(ValueError, '^engine_mismatch$'):
            broker.create({**job, 'command': 'create', 'payload': {'engine': 'codex'}})


class WorkspaceDispatchGateTests(CodexTestCase):
    def test_control_commands_are_rejected_for_codex_sessions(self):
        session = self.make_session()
        session.phase = 'idle'
        job = {**session.identity, 'command': 'workspace', 'payload': {
            'action': 'control', 'controlId': 'c1', 'controlSeq': 1, 'command': 'bash',
            'payload': {'command': 'echo hi', 'excludeFromContext': True}}}
        with self.assertRaisesRegex(Rejected, '^engine_unsupported$'):
            workspace_dispatch(session, job)

    def test_state_action_still_works_for_codex_sessions(self):
        session = self.make_session()
        session.phase = 'idle'
        job = {**session.identity, 'command': 'workspace', 'payload': {'action': 'state'}}
        result = workspace_dispatch(session, job)
        self.assertEqual(result['workspace']['environmentStatus'], 'idle')

    def test_reclaim_stopped_control_is_allowed_for_codex_sessions(self):
        session = self.make_session()
        session.phase = 'stopped'
        expected = {
            'workspaceId': session.key,
            'containerId': 'a' * 64,
            'image': 'sha256:' + 'b' * 64,
            'volume': 'pi-agent-v1-test-workspace',
            'lastSeq': 1,
        }
        session.broker.reclaim_stopped = MagicMock(return_value={**expected, 'containerRemoved': True, 'volumePreserved': True})
        job = {**session.identity, 'command': 'workspace', 'payload': {
            'action': 'control', 'controlId': 'c-reclaim-1', 'controlSeq': 1, 'command': 'reclaim_stopped',
            'payload': {'expected': expected, 'requireLocalRestore': False, 'admission': {'mode': 'execute', 'admissionEpoch': 1}}}}
        with patch('pi_runner.admission.check', return_value={'mode': 'execute', 'admissionEpoch': 1}):
            result = workspace_dispatch(session, job)
        self.assertEqual(result['control']['status'], 'completed')
        session.broker.reclaim_stopped.assert_called_once()


class IdleStopHistoryTests(CodexTestCase):
    def make_session_with_docker(self, docker_command):
        session = self.make_session()
        session.broker.docker_command = docker_command
        session.image = 'sha256:' + 'a' * 64
        session.volume = 'fixture-volume'
        return session

    def test_record_then_verify_round_trips_when_the_volume_proves_the_thread_file(self):
        session = self.make_session_with_docker(MagicMock(return_value=b'true'))
        session.active = session.identity
        session._apply_thread_started('01a2488b-bf6d-7843-9a52-d1d278db3f4e')
        session.last_seq = 3
        session.record_stop_history()
        proof = session.verify_stopped_history()
        self.assertEqual(proof, {'threadId': '01a2488b-bf6d-7843-9a52-d1d278db3f4e', 'seq': 3})
        # Second-review item 2: verified via a throwaway --rm volume probe
        # (upgrade_linux.run_volume_probe), never `docker exec` into the
        # (possibly not-yet-existing) container.
        args = session.broker.docker_command.call_args[0][0]
        self.assertEqual(args[0], 'run')
        self.assertIn('--rm', args)
        self.assertIn('type=volume,src=fixture-volume,dst=/workspace,readonly,volume-nocopy', args)
        self.assertIn('01a2488b-bf6d-7843-9a52-d1d278db3f4e', args)

    def test_verify_rejected_when_the_volume_has_no_evidence_of_the_thread(self):
        # Second/third-review fix: a persisted codexThreadId whose
        # sessions/.../rollout-*.jsonl file is missing/gone must not be
        # trusted just because workspace_values still agrees with itself --
        # resume must fail closed to Rejected, not silently proceed.
        session = self.make_session_with_docker(MagicMock(return_value=b'false'))
        session.active = session.identity
        session._apply_thread_started('01a2488b-bf6d-7843-9a52-d1d278db3f4e')
        session.last_seq = 3
        session.record_stop_history()
        with self.assertRaisesRegex(Rejected, '^workspace_history_unverified$'):
            session.verify_stopped_history()

    def test_verify_before_any_thread_and_zero_seq_is_a_clean_empty_proof(self):
        # No thread_id yet -> _thread_file_present is never even reached
        # (nothing to probe for); docker_command must not be called.
        session = self.make_session_with_docker(MagicMock(side_effect=AssertionError('must not probe when there is no thread_id yet')))
        proof = session.verify_stopped_history()
        self.assertEqual(proof, {'threadId': None, 'seq': 0})

    def test_verify_without_recording_but_nonzero_seq_is_unverified(self):
        session = self.make_session_with_docker(MagicMock(side_effect=AssertionError('must not reach the volume probe without a proof record')))
        session.last_seq = 1
        with self.assertRaisesRegex(Rejected, '^workspace_history_unverified$'):
            session.verify_stopped_history()

    def test_verify_after_proof_mismatches_current_thread_is_unverified(self):
        session = self.make_session_with_docker(MagicMock(side_effect=AssertionError('must not reach the volume probe on a proof/thread mismatch')))
        session.active = session.identity
        session._apply_thread_started('01a2488b-bf6d-7843-9a52-d1d278db3f4e')
        session.last_seq = 1
        session.record_stop_history()
        # Simulate the persisted thread id changing after the stop evidence
        # was recorded (should never happen in practice -- codexThreadId is
        # write-once -- but verify_stopped_history must still notice a
        # mismatch rather than trust the stale proof blindly).
        value_set(session, 'stoppedHistory', {'threadId': 'a-different-thread-id-shape', 'seq': 1})
        with self.assertRaisesRegex(Rejected, '^workspace_history_unverified$'):
            session.verify_stopped_history()

    def test_monitor_dispatches_codex_record_stop_history_not_pi(self):
        # server.py's monitor() must call the override, never the free
        # workspace.record_stop_history function, for a CodexSession.
        session = self.make_session()
        with patch('pi_runner.workspace.record_stop_history', side_effect=AssertionError('must not call Pi record_stop_history for Codex')):
            session.record_stop_history()  # the override itself must not raise


class ThreadFilePresentProbeTests(unittest.TestCase):
    """Unit coverage for codex._thread_file_present's own script (run
    locally under this interpreter, not inside a container -- the
    container-boundary plumbing (run_volume_probe's docker invocation) is
    covered by IdleStopHistoryTests' mocked docker_command above).

    Third-review correction (2026-12-06, real codex-cli 0.172.0): the
    file shape searched for is sessions/YYYY/MM/DD/rollout-<timestamp>-
    <threadId>.jsonl, confirmed by the user's own direct experiment
    (session_index.jsonl, the original guess, does not exist in this
    version at all).
    """

    def run_script(self, thread_id, *, rollout_thread_id=None, as_symlink=False, no_sessions_dir=False):
        """Builds a fixture CODEX_HOME/sessions/2026/12/06/rollout-...jsonl
        (unless no_sessions_dir) naming rollout_thread_id (defaults to
        thread_id itself), then runs THREAD_FILE_PRESENT's own body
        against it, probing for `thread_id`."""
        import subprocess
        import sys
        import tempfile
        from .codex import THREAD_FILE_PRESENT
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp) / 'codex-home'
            codex_home.mkdir()
            if not no_sessions_dir:
                day_dir = codex_home / 'sessions' / '2026' / '12' / '06'
                day_dir.mkdir(parents=True)
                named = rollout_thread_id if rollout_thread_id is not None else thread_id
                real_file = Path(tmp) / 'real-rollout.jsonl'
                real_file.write_text('{}', encoding='utf-8')
                target = day_dir / f'rollout-2026-12-06T10-06-44-{named}.jsonl'
                if as_symlink:
                    try:
                        target.symlink_to(real_file)
                    except OSError as error:
                        # Creating a real filesystem symlink needs an
                        # elevated/Developer-Mode privilege on Windows
                        # that is not guaranteed in every environment
                        # this suite runs in; the real container always
                        # runs as an unprivileged Linux uid where this
                        # call always succeeds. Skip rather than fail
                        # when the host itself cannot grant it, same as
                        # any other environment-gated test.
                        raise unittest.SkipTest(f'cannot create a real filesystem symlink here: {error}')
                else:
                    target.write_text('{}', encoding='utf-8')
            # The script's hardcoded /workspace/codex-home/sessions path is
            # exactly what it sees inside the real --rm probe container
            # (the volume is mounted at /workspace); outside a container
            # there is no way to make that absolute path resolve into this
            # temp dir without root, so the script body is run here
            # against an equivalent rewritten path instead -- this only
            # tests the script's own logic (filename matching/symlink
            # rejection), not the container-mount plumbing, which
            # ThreadFilePresentDispatchTests and IdleStopHistoryTests'
            # mocked docker_command cover.
            # repr(), not a bare str() substitution: the real Windows temp
            # path contains backslashes (e.g. "...\Users\..."), and
            # splicing those raw into a single-quoted Python string
            # literal can misparse as a \U-style escape (this is purely a
            # test-harness artifact of rewriting the path for a non-
            # container run; the real script only ever receives thread_id
            # via argv, never a spliced path literal).
            script = THREAD_FILE_PRESENT.replace("'/workspace/codex-home/sessions'", repr(str(codex_home / 'sessions')))
            result = subprocess.run([sys.executable, '-c', script, thread_id], capture_output=True, timeout=10)
            return result.stdout.decode().strip()

    def test_file_exists_with_matching_thread_id_is_true(self):
        thread_id = '01a2491a-85fc-7083-8458-fa50d8072e87'
        self.assertEqual(self.run_script(thread_id), 'true')

    def test_no_sessions_directory_at_all_is_false_not_an_error(self):
        thread_id = '01a2491a-85fc-7083-8458-fa50d8072e87'
        self.assertEqual(self.run_script(thread_id, no_sessions_dir=True), 'false')

    def test_rollout_file_present_for_a_different_thread_id_is_false(self):
        thread_id = '01a2491a-85fc-7083-8458-fa50d8072e87'
        other = 'ffffffff-ffff-ffff-ffff-ffffffffffff'
        self.assertEqual(self.run_script(thread_id, rollout_thread_id=other), 'false')

    def test_symlinked_rollout_file_is_rejected_as_false(self):
        thread_id = '01a2491a-85fc-7083-8458-fa50d8072e87'
        self.assertEqual(self.run_script(thread_id, as_symlink=True), 'false')


class ThreadFilePresentDispatchTests(unittest.TestCase):
    def test_rejects_malformed_thread_id_without_calling_docker(self):
        from .codex import _thread_file_present
        broker = SimpleNamespace(docker_command=MagicMock(side_effect=AssertionError('must not probe a malformed thread_id')))
        self.assertFalse(_thread_file_present(broker, 'sha256:' + 'a' * 64, 'v', 'not-a-uuid-shape'))

    def test_true_result_from_run_volume_probe_passes_through(self):
        from .codex import _thread_file_present
        broker = SimpleNamespace(docker_command=MagicMock(return_value=b'true'))
        self.assertTrue(_thread_file_present(broker, 'sha256:' + 'a' * 64, 'v', '01a2488b-bf6d-7843-9a52-d1d278db3f4e'))

    def test_false_result_from_run_volume_probe_passes_through(self):
        from .codex import _thread_file_present
        broker = SimpleNamespace(docker_command=MagicMock(return_value=b'false'))
        self.assertFalse(_thread_file_present(broker, 'sha256:' + 'a' * 64, 'v', '01a2488b-bf6d-7843-9a52-d1d278db3f4e'))


class UpgradeBlocksOnOpenCodexSessionsTests(unittest.TestCase):
    def make_ledger(self, path):
        connection = sqlite3.connect(path)
        connection.executescript('''
            CREATE TABLE sessions (workspace TEXT PRIMARY KEY, status TEXT);
            CREATE TABLE workspace_values (workspace TEXT, name TEXT, value BLOB);
        ''')
        self.addCleanup(connection.close)
        return connection

    def test_no_ledger_file_is_not_blocked(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime_upgrade.blocked_codex_sessions(tmp / 'missing.sqlite3')  # must not raise

    def test_open_codex_session_blocks(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = tmp / 'ledger.sqlite3'
        connection = self.make_ledger(path)
        connection.execute("INSERT INTO sessions VALUES ('w1','idle')")
        connection.execute("INSERT INTO workspace_values VALUES ('w1','engine',?)", (encode('codex'),))
        connection.commit()
        with self.assertRaisesRegex(ValueError, '^codex_session_blocks_upgrade$'):
            runtime_upgrade.blocked_codex_sessions(path)

    def test_disposed_codex_session_does_not_block(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = tmp / 'ledger.sqlite3'
        connection = self.make_ledger(path)
        connection.execute("INSERT INTO sessions VALUES ('w1','disposed')")
        connection.execute("INSERT INTO workspace_values VALUES ('w1','engine',?)", (encode('codex'),))
        connection.commit()
        runtime_upgrade.blocked_codex_sessions(path)  # must not raise

    def test_frozen_codex_session_does_not_block(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = tmp / 'ledger.sqlite3'
        connection = self.make_ledger(path)
        connection.execute("INSERT INTO sessions VALUES ('w1','frozen')")
        connection.execute("INSERT INTO workspace_values VALUES ('w1','engine',?)", (encode('codex'),))
        connection.commit()
        runtime_upgrade.blocked_codex_sessions(path)  # must not raise

    def test_open_pi_session_does_not_block(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = tmp / 'ledger.sqlite3'
        connection = self.make_ledger(path)
        connection.execute("INSERT INTO sessions VALUES ('w1','idle')")
        connection.execute("INSERT INTO workspace_values VALUES ('w1','engine',?)", (encode('pi'),))
        connection.commit()
        runtime_upgrade.blocked_codex_sessions(path)  # must not raise

    def test_session_with_no_engine_value_at_all_does_not_block(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = tmp / 'ledger.sqlite3'
        connection = self.make_ledger(path)
        connection.execute("INSERT INTO sessions VALUES ('w1','idle')")
        connection.commit()
        runtime_upgrade.blocked_codex_sessions(path)  # must not raise

    def test_mixed_sessions_count_only_open_codex_ones(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = tmp / 'ledger.sqlite3'
        connection = self.make_ledger(path)
        connection.execute("INSERT INTO sessions VALUES ('w1','idle')")
        connection.execute("INSERT INTO workspace_values VALUES ('w1','engine',?)", (encode('codex'),))
        connection.execute("INSERT INTO sessions VALUES ('w2','disposed')")
        connection.execute("INSERT INTO workspace_values VALUES ('w2','engine',?)", (encode('codex'),))
        connection.execute("INSERT INTO sessions VALUES ('w3','idle')")
        connection.execute("INSERT INTO workspace_values VALUES ('w3','engine',?)", (encode('pi'),))
        connection.commit()
        with self.assertRaisesRegex(ValueError, '^codex_session_blocks_upgrade$'):
            runtime_upgrade.blocked_codex_sessions(path)


class HealthReportsOpenCodexSessionCountTests(CodexTestCase):
    def test_health_counts_only_non_disposed_non_frozen_codex_sessions(self):
        broker = object.__new__(Broker)
        broker.lock = threading.RLock()
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        broker.state = tmp
        broker.ledger = Ledger(broker.state / 'ledger.sqlite3')
        self.addCleanup(broker.ledger.db.close)
        init_ledger(broker.ledger)
        broker.namespace = 'pi-test-health'
        broker.image = 'sha256:' + 'a' * 64
        broker.closing = False
        broker.docker_command = MagicMock(return_value=encode({'SecurityOptions': ['rootless', 'seccomp'], 'CgroupVersion': '2',
            'CgroupDriver': 'systemd', 'MemoryLimit': True, 'SwapLimit': True, 'PidsLimit': True, 'CpuCfsQuota': True, 'OSType': 'linux'}))
        shared_broker = SimpleNamespace(ledger=broker.ledger, image=broker.image, state=tmp,
                                         gateway_url='http://127.0.0.1:8112/api/ai/pi/gateway')
        open_codex = CodexSession(shared_broker, identity(), 'c1', 'v1', [])
        open_codex.phase = 'idle'
        disposed_codex = CodexSession(shared_broker, identity(), 'c2', 'v2', [])
        disposed_codex.phase = 'disposed'
        pi_session = Session(shared_broker, identity(), 'c3', 'v3', [])
        pi_session.phase = 'idle'
        broker.sessions = {'k1': open_codex, 'k2': disposed_codex, 'k3': pi_session}
        with patch.object(Broker, 'preflight', lambda self: None):
            result = broker.health()
        self.assertEqual(result['codexOpenSessionCount'], 1)


class CodexResumeStartAndQuotaProfileTests(CodexTestCase):
    def _labels(self):
        return {'teruisi.pi.native-capabilities': '1', 'teruisi.pi.codex': '1', 'teruisi.pi.workspace': '2'}

    def test_restart_after_idle_stop_waits_for_fresh_host_ready_before_process_inventory(self):
        events = []

        class PipeProc:
            def __init__(self, delay_s):
                self._delay_s = delay_s
                self._ready = threading.Event()
                self._closed = threading.Event()
                self._emitted = False
                self.stdin = SimpleNamespace(
                    write=lambda data: self._ready.set(),
                    flush=lambda: None,
                    close=lambda: self._closed.set(),
                )
                self.stderr = io.BytesIO(b'')
                self.stdout = self

            def readline(self, limit=-1):
                if not self._emitted:
                    self._ready.wait(2)
                    if self._delay_s:
                        time.sleep(self._delay_s)
                    self._emitted = True
                    events.append('host_ready_emitted')
                    return encode({'t': 'host_ready', 'version': 'codex-bridge-v1', 'codex': '0.172.0'}) + b'\n'
                self._closed.wait(2)
                return b''

            def close(self):
                self._closed.set()

        procs = [PipeProc(0.0), PipeProc(0.08)]
        broker = self.make_broker()
        broker.popen = lambda args: procs.pop(0)

        def fake_inventory(sess):
            events.append('process_inventory')
            return ['1:100']

        broker.process_inventory = fake_inventory
        session = self.make_session(broker=broker)

        # First start sets host_ready.
        session.start(self._labels())
        self.assertTrue(session.host_ready.is_set())
        first_proc = session.proc
        first_proc.close()
        session.proc = None
        session.phase = 'stopped'
        events.clear()

        # Second start (simulating start_stopped after idle stop) must wait for
        # the new process's host_ready before calling process_inventory.
        session.start(self._labels())
        self.assertEqual(events, ['host_ready_emitted', 'process_inventory'])
        self.assertTrue(session.host_ready.is_set())
        session.proc.close()

    def test_restart_early_process_eof_fails_immediately_without_waiting_full_timeout(self):
        class DeadProc:
            def __init__(self):
                self.stdin = SimpleNamespace(write=lambda data: None, flush=lambda: None, close=lambda: None)
                self.stdout = io.BytesIO(b'')
                self.stderr = io.BytesIO(b'')

        broker = self.make_broker()
        broker.popen = lambda args: DeadProc()
        broker.process_inventory = lambda sess: ['1:100']
        session = self.make_session(broker=broker)
        # Simulate stale True left over from an earlier boot.
        session.host_ready.set()

        t0 = time.monotonic()
        with self.assertRaisesRegex(ValueError, '^codex_startup_failed$'):
            session.start(self._labels())
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0)

    def test_container_args_and_inspect_accept_both_legacy_and_expanded_resource_profiles(self):
        broker = object.__new__(Broker)
        broker.namespace = 'pi-agent-v1'
        broker.image = 'sha256:' + 'a' * 64
        ident = identity()
        key = workspace_key(ident)
        container_name = broker.namespace + '-' + key[:32]
        volume_name = container_name + '-workspace'
        session = SimpleNamespace(key=key, container=container_name, volume=volume_name,
                                  image=broker.image, container_id=None)

        args = broker.container_args(session)
        for expected_flag in ('--cpus=2', '--memory=2g', '--memory-swap=2g', '--pids-limit=512',
                              '--ulimit=fsize=268435456:268435456',
                              '--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=512m,mode=1777'):
            self.assertIn(expected_flag, args)

        def make_inspect_payload(mem, swap, cpus, pids):
            return [{
                'Id': 'c' * 64,
                'Name': '/' + container_name,
                'Image': broker.image,
                'Config': {'User': '65532:65532', 'Labels': {'teruisi.pi.workspace': key, 'teruisi.pi.namespace': broker.namespace}},
                'Mounts': [{'Type': 'volume', 'Name': volume_name, 'Destination': '/workspace'},
                           {'Type': 'tmpfs', 'Destination': '/tmp'}],
                'HostConfig': {
                    'NetworkMode': 'none', 'ReadonlyRootfs': True, 'Privileged': False,
                    'Binds': None, 'Devices': None, 'CapDrop': ['ALL'],
                    'SecurityOpt': ['no-new-privileges:true'], 'IpcMode': 'private',
                    'CgroupnsMode': 'private', 'LogConfig': {'Type': 'none'},
                    'Memory': mem, 'MemorySwap': swap, 'NanoCpus': cpus, 'PidsLimit': pids,
                },
            }]

        vol_payload = [{'Name': volume_name, 'Driver': 'local', 'Options': None,
                        'Labels': {'teruisi.pi.workspace': key, 'teruisi.pi.namespace': broker.namespace}}]

        for mem, swap, cpus, pids in (
            (1073741824, 1073741824, 1000000000, 128),  # pre-existing stopped container
            (2147483648, 2147483648, 2000000000, 512),  # newly created container
        ):
            session.container_id = None
            broker.docker_command = lambda cmd, maximum=0, m=mem, s=swap, c=cpus, p=pids: (
                encode(vol_payload) if cmd[0] == 'volume' else encode(make_inspect_payload(m, s, c, p))
            )
            inspected = broker.inspect(session)
            self.assertEqual(inspected['Id'], 'c' * 64)

        for bad in (
            (2147483648, 1073741824, 2000000000, 512),
            (4294967296, 4294967296, 4000000000, 512),
            (1073741824, 1073741824, 1000000000, 1024),
        ):
            session.container_id = None
            broker.docker_command = lambda cmd, maximum=0, b=bad: (
                encode(vol_payload) if cmd[0] == 'volume' else encode(make_inspect_payload(*b))
            )
            with self.assertRaisesRegex(ValueError, '^container_contract_mismatch$'):
                broker.inspect(session)


if __name__ == '__main__':
    unittest.main()
