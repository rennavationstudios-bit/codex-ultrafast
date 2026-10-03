"""Literal released v2 HTTP shapes, without manufacturing new receipt flags."""
import copy
import unittest
import test_session as support
from test_session import LegacyHttpClient, response
from session import CodingSession, Failure
import budget


class HttpFixture(LegacyHttpClient):
    def __init__(self, replies):
        super().__init__(replies)
        self.counts = []

    def count_input_tokens(self, payload):
        self.counts.append(copy.deepcopy(payload))
        return 10


class LegacyRecoveryTests(unittest.TestCase):
    setUp = support.SessionTests.setUp

    def fixture(self, historical=False):
        receipt = {'outcome': 'rejected_before_generation', 'http_status': 429,
                   'attempts': 1, 'input_tokens': 0, 'cached_tokens': 0,
                   'output_tokens': 0, 'total_tokens': 0,
                   'usage_source': 'local_rejection_accounting',
                   'retryable': True, 'retry_after_seconds': 0,
                   'error_code': 'rate_limit_exceeded', 'error_type': 'rate_limit_error'}
        state = {'status': 'request_rejected', 'root': str(self.root), 'turns': 1,
                 'receipts': [receipt], 'pending': [], 'response_id': None, 'report': '',
                 'error': 'rate limited', 'reasoning_effort': 'high', 'accounting_version': 2,
                 'queued_payload': {'input': [{'role': 'user', 'content': 'saved task'}],
                                    'tools': [], 'tool_choice': 'auto', 'store': True,
                                    'reasoning': {'effort': 'high'}},
                 'budget': {'limit_nano': 5 * budget.NANO, 'unlimited': False,
                            'spent_nano': 0, 'reserved_nano': 0, 'complete': True,
                            'history': [{'limit_usd': '5.000000000', 'unlimited': False}],
                            'price_date': '2026-09-30'}}
        if historical:
            for key in ('retryable', 'retry_after_seconds', 'error_type'):
                receipt.pop(key)
            receipt.update(usage_source='legacy_http_rejection_accounting', error_code=None,
                           error_message='Original error body was not retained')
            state['recovery_history'] = [{'prior_error': 'API rejected request (HTTP 429)',
                'released_reservation_nano': 4999950000,
                'basis': 'Legacy recorded first HTTP 429; original request supplied by owning chat'}]
        return state

    def test_both_released_429_shapes_resume_same_cap_after_narrow_migration(self):
        for historical in (False, True):
            with self.subTest(historical=historical):
                client = HttpFixture([response(2)])
                session = CodingSession('literal-v2-'+str(historical), client)
                session._save(self.fixture(historical))
                result = session.resume()
                self.assertEqual(result['status'], 'completed')
                self.assertEqual(result['budget']['limit_usd'], '5.000000000')
                self.assertEqual(len(client.payloads), 1)
                self.assertTrue(client.payloads[0]['store'])
                self.assertEqual(client.payloads[0]['input'], [{'role': 'user', 'content': 'saved task'}])
                self.assertEqual(result['receipts'][0]['migration_basis'], 'released_v2_http_rejection')

    def test_ambiguous_or_unproven_old_rejections_never_upgrade(self):
        for name, change in (
            ('multi', lambda s: s['receipts'][0].update(attempts=2)),
            ('unknown', lambda s: s['receipts'][0].update(outcome='unknown')),
            ('nonzero', lambda s: s['receipts'][0].update(output_tokens=1)),
            ('quota', lambda s: s['receipts'][0].update(error_code='insufficient_quota')),
            ('explicit_false', lambda s: s['receipts'][0].update(confirmed_no_generation=False)),
            ('current', lambda s: s.update(accounting_version=3)),
            ('reserved', lambda s: s['budget'].update(reserved_nano=100)),
        ):
            with self.subTest(name=name):
                state = self.fixture(); change(state)
                client = HttpFixture([]); session = CodingSession('bad-'+name, client); session._save(state)
                with self.assertRaises(Failure):
                    session.resume()
                self.assertFalse(client.counts or client.payloads)
                saved = session._read()
                self.assertEqual(saved['budget']['limit_nano'], 5 * budget.NANO)
                self.assertEqual(saved['budget']['reserved_nano'], state['budget']['reserved_nano'])

    def test_already_recovered_receipt_needs_its_exact_recovery_provenance(self):
        state = self.fixture(True); state.pop('recovery_history')
        client = HttpFixture([]); session = CodingSession('unproven-recovery', client); session._save(state)
        with self.assertRaises(Failure):
            session.resume()
        self.assertFalse(client.counts or client.payloads)

    def test_effort_change_hydrates_legacy_payload_before_overriding(self):
        state = self.fixture()
        state.update(status='budget_paused', turns=0, receipts=[])
        reply = response(1); reply['reasoning'] = {'effort': 'medium'}
        client = HttpFixture([reply]); session = CodingSession('legacy-effort', client); session._save(state)
        before = copy.deepcopy(state['budget'])
        session.set_effort('medium')
        self.assertFalse(client.counts or client.payloads)
        self.assertEqual(session._read()['budget'], before)
        self.assertEqual(session.resume()['status'], 'completed')
        self.assertEqual(client.payloads[0]['reasoning'], {'effort': 'medium'})
        self.assertEqual(client.payloads[0]['tools'], [])
        self.assertEqual(client.payloads[0]['input'], state['queued_payload']['input'])


if __name__ == '__main__':
    unittest.main()
