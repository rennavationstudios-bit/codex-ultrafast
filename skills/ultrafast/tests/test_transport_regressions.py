"""Offline regression fixtures for exact payloads and single-attempt accounting."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from transport import ResponsesClient, Failure, summary, MODEL, TIER
import pricing
import budget


class Reply:
    def __init__(self, status, data):
        self.status, self.data = status, data
    def read(self):
        return json.dumps(self.data).encode()
    def getheader(self, name):
        return None


class Connection:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
    def request(self, method, path, body, headers):
        self.sent.append((path, json.loads(body)))
    def getresponse(self):
        value = self.replies.pop(0)
        if isinstance(value, Exception):
            raise value
        return value
    def close(self):
        pass


def completed():
    return {'id': 'resp_fixture', 'model': MODEL, 'service_tier': TIER, 'status': 'completed',
            'output': [], 'usage': {'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120,
                                  'input_tokens_details': {'cached_tokens': 10}}}


class TransportRegressions(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'OPENAI_API_KEY': 'sk-synthetic_fixture_authorized_only'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_benign_and_explicit_credential_context_are_exact(self):
        source = ('headers = {Authorization: `Bearer ${token}`};\n'
                  'example = "Bearer YOUR_TOKEN";\n'
                  'key = "sk-synthetic_fixture_authorized_only";\n')
        data = completed()
        data['output'] = [{'type': 'function_call', 'call_id': 'fixture', 'name': 'write_file',
                           'arguments': json.dumps({'path': 'app.js', 'content': source})}]
        conn = Connection([Reply(200, data)])
        result = ResponsesClient(connection_factory=lambda: conn).call({'input': source})
        self.assertEqual(conn.sent[0][1]['input'], source)
        self.assertEqual(json.loads(result['output'][0]['arguments'])['content'], source)

    def test_503_then_success_is_not_automatically_sent(self):
        conn = Connection([Reply(503, {'error': {'type': 'server_error', 'message': 'Unavailable'}}),
                           Reply(200, completed())])
        with self.assertRaises(Failure) as raised:
            ResponsesClient(connection_factory=lambda: conn).call({'input': 'fixture'}, retry_limit=1)
        self.assertEqual(len(conn.sent), 1)
        self.assertTrue(raised.exception.unknown)
        self.assertFalse(summary([raised.exception.receipt])['complete_usage'])

    def test_legacy_two_attempt_success_is_not_complete(self):
        receipt = {'attempts': 2, 'input_tokens': 100, 'cached_tokens': 10,
                   'output_tokens': 20, 'total_tokens': 120}
        self.assertFalse(summary([receipt])['complete_usage'])
        self.assertIsNone(summary([receipt])['total_tokens'])
        self.assertEqual(summary([receipt])['known_subtotals']['total_tokens'], 120)
        self.assertIsNone(pricing.receipt_cost(receipt))

    def test_connection_timeout_and_500_have_no_second_send(self):
        for first in (TimeoutError(), OSError(), Reply(500, {'error': {'message': 'Unknown'}})):
            with self.subTest(first=type(first).__name__):
                conn = Connection([first, Reply(200, completed())])
                with self.assertRaises(Failure) as raised:
                    ResponsesClient(connection_factory=lambda: conn).call({'input': 'fixture'}, retry_limit=1)
                self.assertEqual(len(conn.sent), 1)
                self.assertTrue(raised.exception.unknown)

    def test_http_stateless_count_and_generation_replay_full_context(self):
        conn = Connection([Reply(200, {'object': 'response.input_tokens', 'input_tokens': 777}),
                           Reply(200, completed())])
        client = ResponsesClient(connection_factory=lambda: conn)
        full = {'input': [{'role': 'user', 'content': 'original'},
                          {'type': 'function_call_output', 'call_id': 'c1', 'output': 'saved'}],
                'tools': [], 'store': False}
        incremental = {'input': full['input'][1:], 'previous_response_id': 'socket_local',
                       'store': False, 'max_output_tokens': 123}
        client.configure_context(full)
        self.assertEqual(client.count_input_tokens(incremental), 777)
        client.call(incremental)
        for _, request in conn.sent:
            self.assertEqual(request['input'], full['input'])
            self.assertNotIn('previous_response_id', request)
        self.assertEqual(conn.sent[1][1]['max_output_tokens'], 123)

    def test_shared_current_long_context_rates_and_unknown_reservation(self):
        self.assertIs(budget.rates, pricing.rates)
        self.assertIs(budget.receipt_cost, pricing.receipt_cost)
        self.assertEqual(pricing.rates(272000), (75000, 6000, 300000))
        self.assertEqual(pricing.rates(272001), (150000, 12000, 450000))
        self.assertEqual(pricing.maximum_rates(), (150, 450))
        state = {'budget': {'current_reservation_nano': 1234, 'reserved_nano': 1234,
                            'spent_nano': 0, 'complete': True}}
        budget.settle(state, {'outcome': 'unknown', 'attempts': 1})
        self.assertEqual(state['budget']['reserved_nano'], 1234)
        self.assertFalse(state['budget']['complete'])

    def test_provider_usage_over_reservation_blocks_next_generation(self):
        state = {'budget': {'current_reservation_nano': 100, 'reserved_nano': 100,
                            'spent_nano': 0, 'complete': True, 'unlimited': False,
                            'limit_nano': 1000000000}}
        budget.settle(state, {'input_tokens': 100, 'cached_tokens': 0, 'output_tokens': 20})
        self.assertIn('exceeded', state['budget']['guard_error'])
        with self.assertRaises(Failure):
            budget.prepare(state, {}, None)

    def test_confirmed_local_no_send_is_zero_but_unproven_zero_is_unknown(self):
        receipt = dict(outcome='not_sent', attempts=0, confirmed_no_generation=True,
                       input_tokens=0, cached_tokens=0, output_tokens=0, total_tokens=0)
        self.assertEqual(pricing.receipt_cost(receipt), 0)
        self.assertTrue(summary([receipt])['complete_usage'])
        receipt['confirmed_no_generation'] = False
        self.assertIsNone(pricing.receipt_cost(receipt))
        self.assertFalse(summary([receipt])['complete_usage'])


if __name__ == '__main__':
    unittest.main()
