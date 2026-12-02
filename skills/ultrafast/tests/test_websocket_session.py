import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'scripts'))
from session import CodingSession, Failure
from ultrafast import serve
from transport import MODEL, TIER
import pricing


def reply(number, calls=(), report='done', opaque=None):
    output = [{"type": "function_call", "call_id": f"call-{number}-{index}", "name": name,
               "arguments": json.dumps(args)} for index, (name, args) in enumerate(calls)]
    if not calls:
        output = [{"type": "message", "content": [{"type": "output_text", "text": report}]}]
    if opaque is not None:
        output.insert(0, {"type": "reasoning", "encrypted_content": opaque})
    return {"id": f"resp-{number}", "model": MODEL, "service_tier": TIER, "status": "completed", "output": output,
            "reasoning": {"effort": "high"}, "_receipt": {"model": MODEL, "tier": TIER, "input_tokens": 1,
            "cached_tokens": 0, "output_tokens": 1, "total_tokens": 2, "attempts": 1}}


class ContextClient:
    def __init__(self, replies): self.replies, self.contexts, self.calls = list(replies), [], []
    def configure_context(self, payload): self.contexts.append(payload)
    def count_input_tokens(self, payload): return len(json.dumps(payload))
    def call(self, payload, retry_limit=0):
        self.calls.append(payload)
        value = self.replies.pop(0)
        if isinstance(value, Exception):
            raise value
        return value
    def close(self): pass


class WebsocketSessionTests(unittest.TestCase):
    def setUp(self):
        clock = patch('pricing.date', wraps=date)
        mock_date = clock.start()
        mock_date.today.return_value = date.fromisoformat(pricing.PRICE_DATE)
        self.addCleanup(clock.stop)
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.home = pathlib.Path(self.temp.name) / 'home'; self.root = pathlib.Path(self.temp.name) / 'repo'; self.root.mkdir()
        self.env = patch.dict(os.environ, {'CODEX_HOME': str(self.home)}); self.env.start(); self.addCleanup(self.env.stop)

    def test_store_false_full_replay_and_opaque_reasoning_are_exact(self):
        source = 'const token = "synthetic-not-a-key";\n'
        client = ContextClient([reply(1, [('write_file', {'path': 'a.js', 'content': source})], opaque='opaque-reasoning'), reply(2, report='verified')])
        session = CodingSession('replay', client)
        first = session.start(self.root, 'write source', explicit=True, unlimited=True, reasoning_effort='high', serve=True)
        self.assertFalse(client.contexts[0]['store'])
        self.assertIn('opaque-reasoning', json.dumps(session._read()['history']))
        call_id = first['pending'][0]['call_id']
        session.ack_tool_start(call_id)
        done = session.advance([{'call_id': call_id, 'output': 'written exact output'}])
        self.assertEqual(done['status'], 'completed')
        self.assertIsNone(client.contexts[1]['previous_response_id'])
        self.assertIn('opaque-reasoning', json.dumps(client.contexts[1]))
        replay_call = next(item for item in client.contexts[1]['input'] if item.get('type') == 'function_call')
        self.assertEqual(json.loads(replay_call['arguments'])['content'], source)
        self.assertIn('written exact output', json.dumps(session._read()['tool_history']))

    def test_started_without_result_blocks_redelivery_after_restart(self):
        client = ContextClient([reply(1, [('read_file', {'path': 'a.py'})])])
        session = CodingSession('started', client)
        state = session.start(self.root, 'read', explicit=True, unlimited=True, serve=True)
        session.ack_tool_start(state['pending'][0]['call_id'])
        restarted = CodingSession('started', ContextClient([]))
        status = restarted.status()
        self.assertEqual(status['pending'][0]['execution'], 'started')
        with self.assertRaisesRegex(Failure, 'already acknowledged'):
            restarted.ack_tool_start(status['pending'][0]['call_id'])
        # A reconciled result can be recorded, but the helper never re-delivers
        # this started call to an executor.

    def test_inflight_attempt_after_lock_release_never_resumes(self):
        session = CodingSession('unknown', ContextClient([]))
        session.path.parent.mkdir(parents=True, exist_ok=True)
        session._save({'status': 'in_flight', 'root': str(self.root), 'turns': 1, 'receipts': [], 'pending': [],
                       'response_id': None, 'report': '', 'error': '', 'attempt': {'state': 'sent'}})
        reopened = CodingSession('unknown', ContextClient([]))
        with self.assertRaisesRegex(Failure, 'outcome unknown'):
            reopened.advance([])

    def test_hydrated_legacy_store_true_is_blocked_before_websocket_count_or_send(self):
        client = ContextClient([])
        session = CodingSession('legacy-websocket', client)
        session.path.parent.mkdir(parents=True, exist_ok=True)
        session._save({'status': 'budget_paused', 'root': str(self.root), 'started': 0,
                       'turns': 1, 'receipts': [reply(1)['_receipt']], 'pending': [],
                       'response_id': 'resp-old', 'report': '', 'error': '',
                       'settings': {'tools': [], 'tool_choice': 'auto', 'store': True,
                                    'reasoning': {'effort': 'high'}}, 'history': [],
                       'queued_items': [{'type': 'function_call_output', 'call_id': 'old', 'output': 'saved'}]})
        session.set_budget(unlimited=True)
        with self.assertRaisesRegex(Failure, 'lacks replay history'):
            session.resume()
        self.assertEqual(client.contexts, [])
        self.assertEqual(client.calls, [])

    def test_serve_never_auto_continues_and_control_ids_cannot_duplicate(self):
        client = ContextClient([reply(1, [('list_files', {'path': '.'})]), reply(2, report='done')])
        session = CodingSession('serve', client)
        task = {'root': str(self.root), 'task': 'list', 'explicit': True, 'unlimited': True}
        wire = io.StringIO('\n'.join([json.dumps({'type': 'status'}), json.dumps({'type': 'tool-start', 'call_id': 'call-1-0'}),
            json.dumps({'type': 'tool-start', 'call_id': 'call-1-0'}), json.dumps({'type': 'next', 'results': [{'call_id': 'call-1-0', 'output': '[]'}]}), json.dumps({'type': 'stop'})]) + '\n')
        out = io.StringIO(); serve(session, task=task, input_stream=wire, output_stream=out)
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(any('already acknowledged' in event.get('error', '') for event in events))
        self.assertEqual(events[-1]['status'], 'completed')

    def test_default_high_and_explicit_effort_override_are_persisted(self):
        high = ContextClient([reply(1, report='high')])
        CodingSession('default-high', high).start(self.root, 'task', explicit=True, unlimited=True)
        self.assertEqual(high.calls[0]['reasoning'], {'effort': 'high'})
        medium_reply = reply(1, report='medium'); medium_reply['reasoning'] = {'effort': 'medium'}
        medium = ContextClient([medium_reply])
        result = CodingSession('medium', medium).start(self.root, 'task', explicit=True, unlimited=True, reasoning_effort='medium')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(medium.calls[0]['reasoning'], {'effort': 'medium'})

    def test_resume_commits_steering_once_after_verified_rejection(self):
        rejection = Failure('busy', receipt={'outcome': 'rejected_before_generation', 'http_status': 429,
                            'input_tokens': 0, 'cached_tokens': 0, 'output_tokens': 0, 'total_tokens': 0,
                            'retry_after_seconds': 0, 'attempts': 1, 'retryable': True, 'confirmed_no_generation': True})
        client = ContextClient([rejection, reply(2, report='recovered')])
        session = CodingSession('steering', client)
        with self.assertRaises(Failure):
            session.start(self.root, 'task', explicit=True, unlimited=True)
        state = session.resume('use the repaired checkout')
        self.assertEqual(state['status'], 'completed')
        self.assertEqual(session._read()['verified_retry_attempts'], 0)
        history = session._read()['history']
        self.assertEqual(sum(item.get('content') == 'use the repaired checkout' for item in history if isinstance(item, dict)), 1)
        self.assertEqual(sum(item.get('content') == 'use the repaired checkout' for item in client.contexts[-1]['input'] if isinstance(item, dict)), 1)

    def test_saved_tool_results_are_resumable_without_reexecuting_tools(self):
        client = ContextClient([reply(1, [('read_file', {'path': 'a.py'})]), reply(2, report='done')])
        session = CodingSession('durable-tools', client)
        first = session.start(self.root, 'task', explicit=True, unlimited=True, serve=True)
        session.ack_tool_start(first['pending'][0]['call_id'])
        with session._lock():
            state = session._read()
            session._record_results(state, [{'call_id': first['pending'][0]['call_id'], 'output': 'contents'}], '', True)
        restarted = CodingSession('durable-tools', client)
        self.assertEqual(restarted.status()['status'], 'budget_paused')
        final = restarted.resume()
        self.assertEqual(final['status'], 'completed')
        self.assertEqual(len(client.calls), 2)
        self.assertIn('contents', json.dumps(client.contexts[-1]['input']))

    def test_manual_verified_rejection_resume_remains_available_after_prior_failures(self):
        def rejected():
            return Failure('busy', receipt={'outcome': 'rejected_before_generation', 'http_status': 429,
                           'input_tokens': 0, 'cached_tokens': 0, 'output_tokens': 0, 'total_tokens': 0,
                           'retry_after_seconds': 0, 'attempts': 1, 'retryable': True, 'confirmed_no_generation': True})
        client = ContextClient([rejected(), rejected(), rejected(), reply(4, report='repaired')])
        session = CodingSession('retry-cap', client)
        with self.assertRaises(Failure): session.start(self.root, 'task', explicit=True, unlimited=True)
        with self.assertRaises(Failure): session.resume()
        with self.assertRaises(Failure): session.resume()
        self.assertEqual(session.resume()['status'], 'completed')
        self.assertEqual(len(client.calls), 4)

    def test_nonretryable_or_nonzero_rejection_never_sends_a_second_generation(self):
        receipt = {'outcome': 'rejected_before_generation', 'http_status': 429, 'retryable': False,
                   'input_tokens': 0, 'cached_tokens': 0, 'output_tokens': 0, 'total_tokens': 0,
                   'retry_after_seconds': 0, 'attempts': 1, 'confirmed_no_generation': True}
        client = ContextClient([Failure('insufficient quota', receipt=receipt)])
        session = CodingSession('no-retry', client)
        with self.assertRaises(Failure): session.start(self.root, 'task', explicit=True, unlimited=True)
        with self.assertRaisesRegex(Failure, 'No unsent'):
            session.resume()
        self.assertEqual(len(client.calls), 1)

    def test_confirmed_not_sent_receipt_releases_to_the_bounded_resume_path(self):
        receipt = {'outcome': 'not_sent', 'attempts': 0, 'confirmed_no_generation': True, 'retryable': True,
                   'input_tokens': 0, 'cached_tokens': 0, 'output_tokens': 0, 'total_tokens': 0,
                   'retry_after_seconds': 0}
        client = ContextClient([Failure('local setup unavailable', receipt=receipt), reply(2, report='recovered')])
        session = CodingSession('not-sent', client)
        with self.assertRaises(Failure): session.start(self.root, 'task', explicit=True, unlimited=True)
        self.assertEqual(session.status()['status'], 'request_rejected')
        self.assertEqual(session.resume()['status'], 'completed')

    @staticmethod
    def _safe_retry_receipt(*, code=None):
        return {'outcome': 'rejected_before_generation', 'http_status': 429, 'error_code': code,
                'attempts': 1, 'confirmed_no_generation': True, 'retryable': True,
                'input_tokens': 0, 'cached_tokens': 0, 'output_tokens': 0, 'total_tokens': 0,
                'retry_after_seconds': 0}

    def test_serve_retries_initial_verified_429_once_without_duplicate_output(self):
        client = ContextClient([Failure('busy', receipt=self._safe_retry_receipt()), reply(2, report='recovered')])
        out = io.StringIO()
        serve(CodingSession('serve-initial-retry', client), task={'root': str(self.root), 'task': 'task', 'explicit': True, 'unlimited': True},
              input_stream=io.StringIO(), output_stream=out, sleeper=lambda _: None)
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['status'], 'completed')
        self.assertEqual(len(client.calls), 2)

    def test_auto_retry_burst_stops_after_two_then_parent_resume_can_recover_same_cap(self):
        retry = self._safe_retry_receipt()
        client = ContextClient([Failure('busy', receipt=retry), Failure('busy', receipt=retry),
                                Failure('busy', receipt=retry), reply(4, report='repaired after parent fix')])
        session = CodingSession('serve-repair-resume', client)
        out = io.StringIO()
        serve(session, task={'root': str(self.root), 'task': 'task', 'explicit': True, 'budget_usd': '5'},
              input_stream=io.StringIO(), output_stream=out, sleeper=lambda _: None)
        paused = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual(paused['status'], 'request_rejected')
        self.assertEqual(paused['budget']['limit_usd'], '5.000000000')
        self.assertEqual(paused['budget']['reserved_usd'], '0.000000000')
        self.assertEqual(len(client.calls), 3)
        recovered = session.resume()
        self.assertEqual(recovered['status'], 'completed')
        self.assertEqual(recovered['budget']['limit_usd'], '5.000000000')
        self.assertEqual(len(client.calls), 4)

    def test_serve_retries_next_prior_parent_rejection(self):
        retry = self._safe_retry_receipt(code='previous_response_not_found')
        client = ContextClient([reply(1, [('list_files', {'path': '.'})]), Failure('lost parent', receipt=retry), reply(3, report='recovered')])
        wire = io.StringIO('\n'.join([json.dumps({'type': 'tool-start', 'call_id': 'call-1-0'}),
            json.dumps({'type': 'next', 'results': [{'call_id': 'call-1-0', 'output': '[]'}]})]) + '\n')
        out = io.StringIO()
        serve(CodingSession('serve-next-retry', client), task={'root': str(self.root), 'task': 'task', 'explicit': True, 'unlimited': True},
              input_stream=wire, output_stream=out, sleeper=lambda _: None)
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(events[-1]['status'], 'completed')
        self.assertEqual(len(client.calls), 3)

    def test_serve_never_retries_unknown_or_insufficient_quota(self):
        for name, failure in (
            ('unknown', Failure('timeout', unknown=True, receipt={'outcome': 'unknown', 'attempts': 1})),
            ('quota', Failure('quota', receipt={**self._safe_retry_receipt(), 'retryable': False})),
        ):
            with self.subTest(name=name):
                client = ContextClient([failure]); out = io.StringIO()
                serve(CodingSession('serve-' + name, client), task={'root': str(self.root), 'task': 'task', 'explicit': True, 'unlimited': True},
                      input_stream=io.StringIO(), output_stream=out, sleeper=lambda _: None)
                events = [json.loads(line) for line in out.getvalue().splitlines()]
                self.assertIn('error', events[-1])
                self.assertEqual(len(client.calls), 1)

    def test_serve_reports_long_retry_backoff_without_sending_again(self):
        receipt = self._safe_retry_receipt(); receipt['retry_after_seconds'] = 31
        client = ContextClient([Failure('busy', receipt=receipt)])
        out = io.StringIO()
        serve(CodingSession('serve-long-backoff', client), task={'root': str(self.root), 'task': 'task', 'explicit': True, 'unlimited': True},
              input_stream=io.StringIO(), output_stream=out, sleeper=lambda _: None, clock=lambda: 0)
        event = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual(event['status'], 'request_rejected')
        self.assertIsInstance(event['retry_not_before'], float)
        self.assertEqual(len(client.calls), 1)

    def test_serve_waits_short_backoff_then_retries_with_same_clock(self):
        now, sleeps = [100.0], []
        receipt = self._safe_retry_receipt(); receipt['retry_after_seconds'] = 2
        client = ContextClient([Failure('busy', receipt=receipt), reply(2, report='recovered')])
        session = CodingSession('serve-short-backoff', client, clock=lambda: now[0])
        def sleep(seconds):
            sleeps.append(seconds); now[0] += seconds
        out = io.StringIO()
        serve(session, task={'root': str(self.root), 'task': 'task', 'explicit': True, 'unlimited': True},
              input_stream=io.StringIO(), output_stream=out, sleeper=sleep, clock=lambda: now[0])
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1])['status'], 'completed')
        self.assertEqual(sleeps, [2])
        self.assertEqual(len(client.calls), 2)

    def test_max_output_continuation_is_saved_in_full_replay_history(self):
        incomplete = reply(1, report='partial')
        incomplete.update(status='incomplete', incomplete_details={'reason': 'max_output_tokens'})
        client = ContextClient([incomplete, reply(2, report='finished')])
        session = CodingSession('continuation', client)
        paused = session.start(self.root, 'task', explicit=True, unlimited=True)
        self.assertEqual(paused['status'], 'budget_paused')
        self.assertEqual(session.resume()['status'], 'completed')
        expected = 'Continue the task from the saved response.'
        history = session._read()['history']
        self.assertEqual(sum(item.get('content') == expected for item in history if isinstance(item, dict)), 1)
        self.assertEqual(sum(item.get('content') == expected for item in client.contexts[-1]['input'] if isinstance(item, dict)), 1)

    def test_parent_effort_control_changes_next_idle_generation_only(self):
        second = reply(2, report='done'); second['reasoning'] = {'effort': 'medium'}
        client = ContextClient([reply(1, [('list_files', {'path': '.'})]), second])
        session = CodingSession('effort', client)
        first = session.start(self.root, 'task', explicit=True, unlimited=True, serve=True)
        session.set_effort('medium')
        session.ack_tool_start(first['pending'][0]['call_id'])
        final = session.advance([{'call_id': first['pending'][0]['call_id'], 'output': '[]'}])
        self.assertEqual(final['status'], 'completed')
        self.assertEqual(client.calls[0]['reasoning'], {'effort': 'high'})
        self.assertEqual(client.calls[1]['reasoning'], {'effort': 'medium'})
        with self.assertRaisesRegex(Failure, 'Unsupported'):
            session.set_effort('unsafe')


if __name__ == '__main__':
    unittest.main()
