import json
import pathlib
import sys
import unittest
from datetime import date, timedelta
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'scripts'))
import budget
import pricing
from session import CodingSession, Failure
from transport import ResponsesClient
import test_session as support
from test_session import QueueClient, FakeConnection, FakeResponse, response


class CountClient(QueueClient):
    def __init__(self, replies, counts=(100,)):
        super().__init__(replies)
        self.counts = list(counts)
        self.counted = []

    def count_input_tokens(self, payload):
        self.counted.append(payload.copy())
        count = self.counts.pop(0)
        if isinstance(count, Exception):
            raise count
        return count


class BudgetTests(unittest.TestCase):
    setUp = support.SessionTests.setUp

    def test_price_snapshot_freshness_boundaries(self):
        snapshot = date.fromisoformat(pricing.PRICE_DATE)
        for age, expected in [(-1, False), (0, True), (30, True), (31, False)]:
            with self.subTest(age=age), patch('pricing.date', wraps=date) as clock:
                clock.today.return_value = snapshot + timedelta(days=age)
                self.assertEqual(pricing.fresh(), expected)

    def test_stale_capped_run_makes_no_provider_calls(self):
        client = CountClient([response(1)])
        snapshot = date.fromisoformat(pricing.PRICE_DATE)
        with patch('pricing.date', wraps=date) as clock:
            clock.today.return_value = snapshot + timedelta(days=31)
            result = CodingSession('stale-price', client).start(
                self.root, 'task', explicit=True, budget_usd='5')
        self.assertEqual(result['status'], 'budget_paused')
        self.assertIn('Refresh the official Ultrafast price table', result['error'])
        self.assertFalse(client.counted or client.payloads)

    def test_missing_budget_stops_before_any_provider_call(self):
        c = CountClient([response(1)])
        s = CodingSession('ask', c)
        result = s.start(self.root, 'task', explicit=True)
        self.assertEqual(result['status'], 'budget_paused')
        self.assertEqual(result['turns'], 0)
        self.assertFalse(c.payloads or c.counted)
        s.set_budget('5.00')
        self.assertFalse(c.payloads or c.counted)
        result = s.resume()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(len(c.payloads), 1)
        self.assertLessEqual(100 * 75000 + c.payloads[0]['max_output_tokens'] * 300000, 5 * budget.NANO)

    def test_budget_pause_preserves_outputs_and_resume_never_repeats_tools(self):
        c = CountClient([response(1, [('write_file', {'path': 'app.py', 'content': 'ok'})]), response(2)], [100, 1000, 1000])
        s = CodingSession('resume', c)
        r = s.start(self.root, 'task', explicit=True, budget_usd='0.05')
        output = [{'call_id': r['pending'][0]['call_id'], 'output': 'already written'}]
        r = s.advance(output, steering='verify it')
        self.assertEqual(r['status'], 'budget_paused')
        self.assertEqual(r['pending'], [])
        self.assertEqual(r['turns'], 1)
        self.assertEqual(len(c.payloads), 1)
        spent = r['budget']['estimated_spend_upper_usd']
        s.set_budget('1.00')
        self.assertEqual(s.status()['budget']['estimated_spend_upper_usd'], spent)
        r = CodingSession('resume', c).resume()
        self.assertEqual(r['status'], 'completed')
        self.assertEqual(c.payloads[-1]['input'][0]['output'], 'already written')
        self.assertEqual(c.payloads[-1]['input'][1]['content'], 'verify it')
        self.assertIsNone(c.counted[-1]['previous_response_id'])
        self.assertTrue(any(i.get('type') == 'function_call_output' for i in c.counted[-1]['input']))
        self.assertEqual(c.counted[-1]['tools'], c.payloads[-1]['tools'])

    def test_long_context_cannot_fit_no_generation(self):
        c = CountClient([], [300000])
        r = CodingSession('long', c).start(self.root, 'task', explicit=True, budget_usd='10')
        self.assertEqual(r['status'], 'budget_paused')
        self.assertFalse(c.payloads)
        self.assertEqual(budget.rates(272000), (75000, 6000, 300000))
        self.assertEqual(budget.rates(272001), (150000, 12000, 450000))

    def test_timeout_keeps_reserved_money_and_cannot_replay(self):
        c = CountClient([Failure('timeout', unknown=True)])
        s = CodingSession('unknown-budget', c)
        with self.assertRaises(Failure):
            s.start(self.root, 'task', explicit=True, budget_usd='5')
        r = s.status()
        self.assertGreater(float(r['budget']['reserved_usd']), 4.99)
        self.assertFalse(r['budget']['complete_accounting'])
        with self.assertRaises(Failure):
            s.set_budget('10')
        with self.assertRaises(Failure):
            s.resume()
        self.assertEqual(len(c.payloads), 1)

    def test_count_failure_retries_without_generation_or_lost_prompt(self):
        c = CountClient([response(1)], [Failure('count unavailable'), 100])
        s = CodingSession('count-retry', c)
        r = s.start(self.root, 'original task', explicit=True, budget_usd='5')
        self.assertEqual(r['status'], 'budget_paused')
        self.assertFalse(c.payloads)
        self.assertEqual(s.resume()['status'], 'completed')
        self.assertIn('original task', c.payloads[0]['input'][0]['content'])

    def test_explicit_unlimited_skips_count_and_no_output_cap(self):
        c = CountClient([response(1)])
        r = CodingSession('unlimited-budget', c).start(self.root, 'task', explicit=True, unlimited=True)
        self.assertEqual(r['status'], 'completed')
        self.assertFalse(c.counted)
        self.assertNotIn('max_output_tokens', c.payloads[0])

    def test_invalid_amounts_and_both_choices_are_rejected(self):
        for value in [True, 0, -1, 'NaN', 'Infinity', '1.001', None, 'abc']:
            with self.subTest(value=value), self.assertRaises(Failure):
                budget.amount(value)
        with self.assertRaises(Failure):
            budget.configure({}, '5', True)

    def test_missing_usage_keeps_reservation_and_prevents_next_paid_call(self):
        reply = response(1, [('list_files', {'path': '.'})])
        reply['_receipt'].pop('output_tokens')
        c = CountClient([reply], [100])
        s = CodingSession('usage-missing', c)
        r = s.start(self.root, 'task', explicit=True, budget_usd='5')
        self.assertFalse(r['budget']['complete_accounting'])
        r = s.advance([{'call_id': r['pending'][0]['call_id'], 'output': 'files'}])
        self.assertEqual(r['status'], 'budget_paused')
        self.assertEqual(len(c.payloads), 1)
        with self.assertRaises(Failure):
            s.set_budget('10')

    def test_confirmed_429_releases_current_reservation_and_preserves_request(self):
        receipt = {'outcome': 'rejected_before_generation', 'http_status': 429,
                   'retryable': True, 'confirmed_no_generation': True,
                   'input_tokens': 0, 'cached_tokens': 0, 'output_tokens': 0,
                   'total_tokens': 0, 'retry_after_seconds': 0}
        c = CountClient([Failure('rate limit', receipt=receipt), response(2)], [100, 100])
        s = CodingSession('rejected-429', c)
        with self.assertRaises(Failure):
            s.start(self.root, 'original task', explicit=True, budget_usd='5')
        r = s.status()
        self.assertEqual(r['status'], 'request_rejected')
        self.assertEqual(r['budget']['reserved_usd'], '0.000000000')
        self.assertEqual(r['budget']['remaining_usd'], '5.000000000')
        self.assertTrue(r['budget']['complete_accounting'])
        self.assertEqual(s.resume()['status'], 'completed')
        self.assertIn('original task', c.payloads[-1]['input'][0]['content'])

    def test_legacy_first_429_recovery_is_offline_same_cap_and_one_time(self):
        c = CountClient([Failure('API rejected request (HTTP 429)'), response(2)], [100, 100])
        s = CodingSession('legacy429', c)
        task = {'root': str(self.root), 'task': 'original task', 'budget_usd': '5'}
        with self.assertRaises(Failure):
            s.start(self.root, task['task'], explicit=True, budget_usd='5')
        old = s._read()
        old.pop('accounting_version')
        s._save(old)
        # A modern price snapshot cannot qualify for a historical reservation release.
        with self.assertRaisesRegex(Failure, 'Original budget or reservation mismatch'):
            s.recover_rejected_start(task, explicit=True)
        self.assertEqual(s._read(), old)
        old['budget']['price_date'] = '2026-10-03'
        old['budget']['reservation']['price_date'] = '2026-10-03'
        s._save(old)
        with self.assertRaises(Failure):
            s.recover_rejected_start(task)
        with self.assertRaises(Failure):
            s.recover_rejected_start(dict(task, budget_usd='10'), explicit=True)
        r = s.recover_rejected_start(task, explicit=True)
        self.assertEqual(len(c.payloads), 1)  # Recovery itself is offline.
        self.assertEqual(r['budget']['limit_usd'], '5.000000000')
        self.assertEqual(r['budget']['reserved_usd'], '0.000000000')
        with self.assertRaises(Failure):
            s.recover_rejected_start(task, explicit=True)
        self.assertEqual(s.resume(steering='Use new checkout; preserve finished tests')['status'], 'completed')
        self.assertEqual(c.payloads[-1]['input'][-1]['content'], 'Use new checkout; preserve finished tests')

    def test_legacy_recovery_refuses_timeout_and_later_attempt(self):
        for i, (error, unknown) in enumerate([('timeout', True), ('API rejected request (HTTP 503)', False)]):
            s = CodingSession('notlegacy'+str(i), CountClient([Failure(error, unknown=unknown)]))
            with self.assertRaises(Failure):
                s.start(self.root, 'task', explicit=True, budget_usd='5')
            with self.assertRaises(Failure):
                s.recover_rejected_start({'root': str(self.root), 'task': 'task', 'budget_usd': '5'}, explicit=True)

    def test_new_malformed_429_cannot_use_legacy_recovery(self):
        c = CountClient([Failure('API rejected request (HTTP 429)')])
        s = CodingSession('current-malformed429', c)
        with self.assertRaises(Failure):
            s.start(self.root, 'task', explicit=True, budget_usd='5')
        before = s.status()['budget']
        with self.assertRaises(Failure):
            s.recover_rejected_start({'root': str(self.root), 'task': 'task', 'budget_usd': '5'}, explicit=True)
        self.assertEqual(before, s.status()['budget'])

    def test_legacy_spend_imported_not_reset(self):
        s = CodingSession('legacy', CountClient([]))
        s._save({'status': 'awaiting_tools', 'root': str(self.root), 'turns': 1,
                 'receipts': [response(1)['_receipt']], 'pending': []})
        with self.assertRaises(Failure):
            s.set_budget('0.001')
        r = s.set_budget('5')
        self.assertEqual(r['budget']['estimated_spend_upper_usd'], '0.002250000')

    def test_unlimited_continuation_preserves_earlier_unknown_reservation(self):
        reply = response(1, [('list_files', {'path': '.'})])
        reply['_receipt'].pop('output_tokens')
        c = CountClient([reply, response(2)], [100])
        s = CodingSession('unknown-then-unlimited', c)
        r = s.start(self.root, 'task', explicit=True, budget_usd='5')
        reserved = r['budget']['reserved_usd']
        s.set_budget(unlimited=True)
        r = s.advance([{'call_id': r['pending'][0]['call_id'], 'output': 'files'}])
        self.assertEqual(r['status'], 'completed')
        self.assertEqual(r['budget']['reserved_usd'], reserved)
        self.assertFalse(r['budget']['complete_accounting'])
        with self.assertRaises(Failure):
            s.set_budget('10')

    def test_output_limit_pause_can_continue_after_increase(self):
        reply = response(1)
        reply.update(status='incomplete', incomplete_details={'reason': 'max_output_tokens'}, output=[])
        c = CountClient([reply, response(2)], [100, 200])
        s = CodingSession('output-end', c)
        r = s.start(self.root, 'task', explicit=True, budget_usd='1')
        self.assertEqual(r['status'], 'budget_paused')
        self.assertFalse(r['pending'])
        s.set_budget('2')
        self.assertEqual(s.resume()['status'], 'completed')
        self.assertEqual(c.payloads[-1]['previous_response_id'], 'resp1')

    def test_completed_steering_preserves_total_cap_and_prior_spend(self):
        c = CountClient([response(1, report='Review complete.'), response(2, report='Follow-up complete.')], [100, 100])
        s = CodingSession('completed-budget', c)
        first = s.start(self.root, 'Review the change', explicit=True, budget_usd='5.00')
        self.assertEqual(first['status'], 'completed')
        first_budget = first['budget']
        second = s.advance([], steering='Implement the review findings')
        self.assertEqual(second['status'], 'completed')
        self.assertEqual(second['budget']['limit_usd'], '5.000000000')
        self.assertGreater(float(second['budget']['estimated_spend_upper_usd']),
                           float(first_budget['estimated_spend_upper_usd']))
        self.assertEqual(second['budget']['reserved_usd'], '0.000000000')
        self.assertTrue(second['budget']['complete_accounting'])
        self.assertIsNone(c.counted[-1]['previous_response_id'])
        self.assertTrue(any(i.get('content') == 'Implement the review findings' for i in c.counted[-1]['input']))
        self.assertEqual(c.payloads[-1]['input'], [{'role': 'user', 'content': 'Implement the review findings'}])
        self.assertEqual(len(second['receipts']), 2)

    def test_lock_prevents_second_budget_writer(self):
        s = CodingSession('locked', CountClient([response(1)]))
        s.start(self.root, 'task', explicit=True)
        with s._lock(), self.assertRaises(Failure):
            s.set_budget('10')

    def test_cached_usage_and_reasoning_output_accounted(self):
        self.assertEqual(budget.receipt_cost({'input_tokens': 100, 'cached_tokens': 90, 'output_tokens': 20}), 7290000)
        self.assertIsNone(budget.receipt_cost({'input_tokens': 10, 'cached_tokens': 20, 'output_tokens': 0}))

    def test_existing_legacy_ledger_cannot_hide_unknown_retry_spend(self):
        receipt = dict(response(1)['_receipt'], attempts=2)
        state = {'turns': 1, 'receipts': [receipt], 'budget': {
            'limit_nano': 5 * budget.NANO, 'unlimited': False, 'spent_nano': 99,
            'reserved_nano': 123, 'complete': True, 'history': [], 'price_date': '2026-09-30'}}
        client = CountClient([], [100])
        with self.assertRaises(Failure):
            budget.configure(state, '10')
        with self.assertRaises(Failure):
            budget.prepare(state, {'input': 'continue'}, client)
        self.assertFalse(client.counted or client.payloads)
        self.assertFalse(budget.public(state)['complete_accounting'])
        self.assertEqual(state['budget']['spent_nano'], 99)
        self.assertEqual(state['budget']['reserved_nano'], 123)
        self.assertEqual(state['budget']['limit_nano'], 5 * budget.NANO)

    def test_existing_ledger_revalidation_is_monotonic(self):
        receipt = response(1)['_receipt']
        cost = budget.receipt_cost(receipt)
        for old_spent in (0, cost + 100):
            state = {'turns': 1, 'receipts': [receipt], 'budget': {
                'limit_nano': 5 * budget.NANO, 'unlimited': False, 'spent_nano': old_spent,
                'reserved_nano': 0, 'complete': True, 'history': [], 'price_date': '2026-09-30'}}
            budget.configure(state, '5')
            self.assertEqual(state['budget']['spent_nano'], max(old_spent, cost))
            self.assertTrue(state['budget']['complete'])


class CountTransportTests(unittest.TestCase):
    setUp = support.TransportTests.setUp

    def test_count_error_retains_safe_field_diagnostic_not_echoed_source(self):
        conn = FakeConnection([FakeResponse(400, {'error': {
            'code': 'unknown_parameter', 'param': 'input[3].async_',
            'message': 'private source should not be echoed'}})])
        with self.assertRaises(Failure) as raised:
            ResponsesClient(connection_factory=lambda: conn).count_input_tokens({'input': 'x'})
        self.assertIn('input[3].async_', str(raised.exception))
        self.assertNotIn('private source', str(raised.exception))
        self.assertFalse(raised.exception.unknown)

    def test_exact_count_payload_and_scope(self):
        conn = FakeConnection([FakeResponse(200, {'object': 'response.input_tokens', 'input_tokens': 456})])
        client = ResponsesClient(connection_factory=lambda: conn)
        count = client.count_input_tokens({'input': [{'role': 'user', 'content': 'hello'}],
            'previous_response_id': 'resp-prev', 'tools': [], 'reasoning': {'effort': 'high'},
            'store': True, 'max_output_tokens': 999})
        self.assertEqual(count, 456)
        sent = conn.requests[0]
        self.assertEqual(sent[1], '/v1/responses/input_tokens')
        self.assertEqual(sent[2]['previous_response_id'], 'resp-prev')
        self.assertNotIn('store', sent[2])
        self.assertNotIn('max_output_tokens', sent[2])
        self.assertNotIn('service_tier', sent[2])

    def test_bad_counts_rejected_without_generation(self):
        for value in [-1, True, '100', None]:
            conn = FakeConnection([FakeResponse(200, {'object': 'response.input_tokens', 'input_tokens': value})])
            with self.assertRaises(Failure):
                ResponsesClient(connection_factory=lambda: conn).count_input_tokens({'input': 'x'})
            self.assertEqual(len(conn.requests), 1)

    def test_quota_429_retains_diagnostics_and_does_not_retry(self):
        conn = FakeConnection([FakeResponse(429, {'error': {
            'code': 'insufficient_quota', 'type': 'insufficient_quota',
            'message': 'No credits sk-testsecret123456'}})])
        with self.assertRaises(Failure) as e:
            ResponsesClient(connection_factory=lambda: conn).call({'input': 'x'})
        self.assertEqual(len(conn.requests), 1)
        self.assertEqual(e.exception.receipt['outcome'], 'rejected_before_generation')
        self.assertFalse(e.exception.receipt['retryable'])
        self.assertNotIn('sk-testsecret123456', str(e.exception))
        self.assertEqual(e.exception.receipt['error_code'], 'insufficient_quota')

    def test_503_then_429_does_not_erase_unknown_prior_attempt(self):
        conn = FakeConnection([FakeResponse(503, {'error': 'overloaded'}),
            FakeResponse(429, {'error': {'code': 'rate_limit_exceeded', 'type': 'rate_limit_error', 'message': 'Slow down'}})])
        with self.assertRaises(Failure) as e:
            ResponsesClient(connection_factory=lambda: conn, sleeper=lambda _: None).call({'input': 'x'})
        self.assertTrue(e.exception.unknown)
        self.assertEqual(e.exception.receipt['attempts'], 1)
        self.assertEqual(len(conn.requests), 1)
        self.assertNotIn('input_tokens', e.exception.receipt)

    def test_429_with_generation_evidence_cannot_release_reservation(self):
        conn = FakeConnection([FakeResponse(429, {'id': 'resp-synthetic', 'error': {'code': 'rate_limit_exceeded', 'type': 'rate_limit_error', 'message': 'Slow down'}})])
        with self.assertRaises(Failure) as e:
            ResponsesClient(connection_factory=lambda: conn).call({'input': 'x'}, retry_limit=0)
        self.assertTrue(e.exception.unknown)
        self.assertEqual(e.exception.receipt['outcome'], 'unknown')

    def test_malformed_429_does_not_claim_zero_spend(self):
        for error in ['unknown', {}, {'type': 'rate_limit_error'},
                      {'type': 123, 'code': 'rate_limit_exceeded', 'message': 'slow'},
                      {'type': 'rate_limit_error', 'code': [], 'message': 'slow'},
                      {'type': 'rate_limit_error', 'code': 'rate_limit_exceeded', 'message': ''}]:
            conn = FakeConnection([FakeResponse(429, {'error': error})])
            with self.assertRaises(Failure) as e:
                ResponsesClient(connection_factory=lambda: conn).call({'input': 'x'}, retry_limit=0)
            self.assertEqual(e.exception.receipt['outcome'], 'unknown')
            self.assertNotIn('input_tokens', e.exception.receipt)

    def test_count_timeout_is_safe_to_retry(self):
        conn = FakeConnection([TimeoutError()])
        with self.assertRaises(Failure) as e:
            ResponsesClient(connection_factory=lambda: conn).count_input_tokens({'input': 'x'})
        self.assertFalse(e.exception.unknown)


if __name__ == '__main__':
    unittest.main()
