import importlib.util
import os
import queue
import subprocess
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from transport import Failure
from websocket_transport import ResponsesWebSocketClient


def response(response_id="resp_1", *, status="completed", usage=True, model="gpt-6-astra", tier="ultrafast", output=None):
    data = {"id": response_id, "status": status, "model": model, "service_tier": tier,
            "output": [] if output is None else output}
    if usage:
        data["usage"] = {"input_tokens": 3, "input_tokens_details": {"cached_tokens": 0},
                         "output_tokens": 2, "total_tokens": 5}
    return data


def terminal_events(data, event_type="response.completed"):
    return [{"type": "response.created", "response": {"id": data["id"]}},
            {"type": event_type, "response": data}]


class FakeConnection:
    def __init__(self, events, *, eof_after_batch=False):
        self._batches = list(events) if events and isinstance(events[0], list) else [list(events)]
        self._events = queue.Queue()
        self._sentinel = object()
        self._eof_after_batch = eof_after_batch
        self.requests = []
        self.closed = False
        self.response = self

    def create(self, **payload):
        self.requests.append(payload)
        batch = self._batches.pop(0) if self._batches else []
        for event in batch:
            self._events.put(event)
        if not batch or self._eof_after_batch:
            self._events.put(self._sentinel)

    def __iter__(self):
        while True:
            event = self._events.get()
            if event is self._sentinel:
                return
            yield event

    def close(self):
        self.closed = True
        self._events.put(self._sentinel)


class CloseFailingConnection(FakeConnection):
    def close(self):
        super().close()
        raise RuntimeError("simulated close failure")


class ErrorConnection(FakeConnection):
    def create(self, **payload):
        super().create(**payload)
        raise TimeoutError("simulated")


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


class WebSocketTransportTests(unittest.TestCase):
    def setUp(self):
        self.old_key = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "test-key"

    def tearDown(self):
        if self.old_key is None:
            os.environ.pop("OPENAI_API_KEY", None)
        else:
            os.environ["OPENAI_API_KEY"] = self.old_key

    def client(self, connections, clock=None):
        iterator = iter(connections)
        return ResponsesWebSocketClient(connection_factory=lambda: next(iterator), clock=clock or Clock())

    def test_sequential_tool_turns_send_incremental_input_after_terminal(self):
        first = FakeConnection([
            terminal_events(response("resp_a")),
            terminal_events(response("resp_b")),
        ])
        client = self.client([first])
        client.configure_context({"input": [{"role": "user", "content": "full"}], "tools": [{"name": "x"}],
                                  "reasoning": {"effort": "high"}, "text": {"format": {"type": "text"}}})
        client.call({"input": [{"role": "user", "content": "full"}], "tools": [{"name": "x"}]})
        client.call({"previous_response_id": "resp_a", "input": [{"type": "function_call_output", "call_id": "c", "output": "ok"}],
                     "tools": [{"name": "x"}], "reasoning": {"effort": "high"}, "text": {"format": {"type": "text"}}})
        self.assertEqual(first.requests[1]["previous_response_id"], "resp_a")
        self.assertEqual(first.requests[1]["input"][0]["call_id"], "c")
        self.assertEqual(first.requests[1]["tools"], [{"name": "x"}])
        self.assertFalse(first.requests[1]["store"])

    def test_fresh_connection_replays_full_context_without_parent(self):
        connection = FakeConnection(terminal_events(response()))
        client = self.client([connection])
        client.configure_context({"previous_response_id": "old", "input": "entire history", "tools": []})
        client.call({"previous_response_id": "resp_local", "input": "increment"})
        sent = connection.requests[0]
        self.assertEqual(sent["input"], "entire history")
        self.assertNotIn("previous_response_id", sent)
        self.assertEqual(sent["model"], "gpt-6-astra")

    def test_rotation_at_idle_boundary_replays_full_context(self):
        clock = Clock()
        old = FakeConnection(terminal_events(response("resp_a")))
        new = FakeConnection(terminal_events(response("resp_b")))
        client = self.client([old, new], clock)
        client.configure_context({"input": "history"})
        client.call({"input": "history"})
        clock.value = 55 * 60
        client.call({"input": "increment"})
        self.assertTrue(old.closed)
        self.assertEqual(new.requests[0]["input"], "history")
        self.assertNotIn("previous_response_id", new.requests[0])

    def test_missing_parent_400_is_confirmed_rejection_and_evicts(self):
        conn = FakeConnection([{"type": "error", "status_code": 400,
                                 "error": {"type": "invalid_request_error", "code": "previous_response_not_found", "message": "gone"}}])
        client = self.client([conn])
        with self.assertRaises(Failure) as raised:
            client.call({"input": "x"})
        self.assertFalse(raised.exception.unknown)
        self.assertEqual(raised.exception.receipt["outcome"], "rejected_before_generation")
        self.assertEqual(raised.exception.receipt["input_tokens"], 0)
        self.assertTrue(raised.exception.receipt["retryable"])
        self.assertTrue(raised.exception.receipt["confirmed_no_generation"])
        self.assertTrue(conn.closed)

    def test_rate_limit_and_other_lane_errors_evict_cache(self):
        for status in (429, 401, 500):
            with self.subTest(status=status):
                conn = FakeConnection([{"type": "error", "status_code": status,
                                        "error": {"type": "rate_limit_error", "code": "rate_limit_exceeded", "message": "no"}}])
                client = self.client([conn])
                with self.assertRaises(Failure) as raised:
                    client.call({"input": "x"})
                self.assertEqual(raised.exception.unknown, status != 429)
                self.assertTrue(conn.closed)

    def test_insufficient_quota_is_confirmed_but_not_retryable(self):
        conn = FakeConnection([{"type": "error", "status_code": 429,
                                "error": {"type": "rate_limit_error", "code": "insufficient_quota", "message": "quota"}}])
        with self.assertRaises(Failure) as raised:
            self.client([conn]).call({"input": "x"})
        self.assertFalse(raised.exception.unknown)
        self.assertFalse(raised.exception.receipt["retryable"])
        self.assertTrue(raised.exception.receipt["confirmed_no_generation"])

    def test_documented_error_shape_without_a_request_id_is_confirmed(self):
        conn = FakeConnection([{"type": "error", "status": 400,
                                "error": {"type": "invalid_request_error", "code": "previous_response_not_found",
                                          "message": "gone", "param": "previous_response_id"}}])
        with self.assertRaises(Failure) as raised:
            self.client([conn]).call({"input": "x"})
        self.assertFalse(raised.exception.unknown)
        self.assertTrue(raised.exception.receipt["retryable"])

    def test_named_lane_error_remains_unknown(self):
        conn = FakeConnection([{"type": "error", "status": 400, "stream_id": "not-default",
                                "error": {"type": "invalid_request_error", "code": "previous_response_not_found", "message": "gone"}}])
        with self.assertRaises(Failure) as raised:
            self.client([conn]).call({"input": "x"})
        self.assertTrue(raised.exception.unknown)

    def test_eof_before_and_after_acceptance_are_unknown(self):
        for events, accepted in (([], False), ([{"type": "response.created", "response": {"id": "resp_active"}}], True)):
            with self.subTest(accepted=accepted):
                client = self.client([FakeConnection(events, eof_after_batch=True)])
                with self.assertRaises(Failure) as raised:
                    client.call({"input": "x"})
                self.assertTrue(raised.exception.unknown)
                self.assertEqual(raised.exception.receipt["accepted"], accepted)

    def test_timeout_and_create_exception_do_not_retry_or_fallback(self):
        conn = ErrorConnection([])
        client = self.client([conn])
        with self.assertRaises(Failure) as raised:
            client.call({"input": "x"})
        self.assertTrue(raised.exception.unknown)
        self.assertEqual(len(conn.requests), 1)

    def test_rate_limit_after_response_created_is_unknown_not_zero_accounted(self):
        conn = FakeConnection([
            {"type": "response.created"},
            {"type": "error", "status_code": 429,
             "error": {"type": "rate_limit_error", "code": "rate_limit_exceeded", "message": "late"}},
        ])
        with self.assertRaises(Failure) as raised:
            self.client([conn]).call({"input": "x"})
        self.assertTrue(raised.exception.unknown)
        self.assertNotIn("input_tokens", raised.exception.receipt)

    def test_cached_parent_requires_matching_payload_parent(self):
        conn = FakeConnection([
            terminal_events(response("resp_a")),
            terminal_events(response("resp_b")),
        ])
        client = self.client([conn])
        client.configure_context({"input": "full history"})
        client.call({"input": "first"})
        client.call({"previous_response_id": "different", "input": "increment"})
        self.assertEqual(conn.requests[1]["input"], "full history")
        self.assertNotIn("previous_response_id", conn.requests[1])

    def test_duplicate_prior_terminal_before_next_created_is_unknown_without_stale_usage(self):
        conn = FakeConnection([
            terminal_events(response("resp_a")),
            [{"type": "response.completed", "response": response("resp_a")},
             {"type": "response.created", "response": {"id": "resp_b"}},
             {"type": "response.completed", "response": response("resp_b")}],
        ])
        client = self.client([conn])
        client.configure_context({"input": "history"})
        client.call({"input": "history"})
        with self.assertRaises(Failure) as raised:
            client.call({"previous_response_id": "resp_a", "input": "next"})
        self.assertTrue(raised.exception.unknown)
        self.assertNotIn("total_tokens", raised.exception.receipt)
        self.assertEqual(len(conn.requests), 2)
        self.assertTrue(conn.closed)

    def test_created_response_and_different_completed_response_are_unknown_without_usage(self):
        conn = FakeConnection([
            {"type": "response.created", "response": {"id": "resp_expected"}},
            {"type": "response.completed", "response": response("resp_other")},
        ])
        with self.assertRaises(Failure) as raised:
            self.client([conn]).call({"input": "x"})
        self.assertTrue(raised.exception.unknown)
        self.assertNotIn("total_tokens", raised.exception.receipt)
        self.assertTrue(conn.closed)

    def test_real_sdk_manager_is_entered_with_reconnects_disabled(self):
        connection = FakeConnection([])

        class Manager:
            def __init__(self):
                self.entered = False

            def enter(self):
                self.entered = True
                return connection

            def __exit__(self, *args):
                return None

        manager = Manager()

        class Responses:
            def connect(self, **kwargs):
                self.kwargs = kwargs
                return manager

        responses = Responses()

        class OpenAI:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.responses = responses

            def close(self):
                return None

        prior = sys.modules.get("openai")
        sys.modules["openai"] = types.SimpleNamespace(OpenAI=OpenAI)
        try:
            client = ResponsesWebSocketClient(timeout=7)
            self.assertIs(client._make_connection(), connection)
            self.assertTrue(manager.entered)
            self.assertEqual(responses.kwargs["max_retries"], 0)
            self.assertEqual(responses.kwargs["websocket_connection_options"]["open_timeout"], 7)
        finally:
            if prior is None:
                sys.modules.pop("openai", None)
            else:
                sys.modules["openai"] = prior
        with self.assertRaises(Failure):
            client.call({"input": "x"}, retry_limit=1)

    def test_partial_function_arguments_are_not_returned_before_terminal(self):
        conn = FakeConnection([
            {"type": "response.created", "response": {"id": "resp_1"}},
            {"type": "response.function_call_arguments.delta", "delta": "{\\\"path\\\":"},
            {"type": "response.completed", "response": response(output=[{"type": "message", "content": []}])},
        ])
        data = self.client([conn]).call({"input": "x"})
        self.assertEqual(data["status"], "completed")
        self.assertEqual(len(conn.requests), 1)

    def test_failed_incomplete_and_missing_usage_are_unknown_with_receipt(self):
        cases = [response(status="failed"), response(status="incomplete"), response(usage=False)]
        for terminal in cases:
            with self.subTest(status=terminal["status"], usage="usage" in terminal):
                client = self.client([FakeConnection(terminal_events(terminal))])
                with self.assertRaises(Failure) as raised:
                    client.call({"input": "x"})
                self.assertTrue(raised.exception.unknown)
                self.assertIsNotNone(raised.exception.receipt)

    def test_model_tier_mismatch_is_known_and_never_retries(self):
        conn = FakeConnection(terminal_events(response(model="wrong")))
        client = self.client([conn])
        with self.assertRaises(Failure) as raised:
            client.call({"input": "x"})
        self.assertFalse(raised.exception.unknown)
        self.assertIsNotNone(raised.exception.receipt)
        self.assertEqual(len(conn.requests), 1)

    def test_known_budget_incomplete_returns_receipted_partial_and_rotates_socket(self):
        terminal = response(status="incomplete", output=[{"type": "message", "content": []}])
        terminal["incomplete_details"] = {"reason": "max_output_tokens"}
        conn = FakeConnection(terminal_events(terminal, "response.incomplete"))
        client = self.client([conn])
        result = client.call({"input": "x", "max_output_tokens": 16})
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["_receipt"]["total_tokens"], 5)
        self.assertTrue(conn.closed)
        self.assertIsNone(client._previous_response_id)

    def test_terminal_close_failure_cannot_mask_receipted_validation_error(self):
        conn = CloseFailingConnection(terminal_events(response(model="wrong")))
        with self.assertRaises(Failure) as raised:
            self.client([conn]).call({"input": "x"})
        self.assertFalse(raised.exception.unknown)
        self.assertEqual(raised.exception.receipt["model"], "wrong")

    def test_pre_send_setup_failure_is_confirmed_local_no_send(self):
        client = ResponsesWebSocketClient(connection_factory=lambda: (_ for _ in ()).throw(OSError("offline")))
        with self.assertRaises(Failure) as raised:
            client.call({"input": "x"})
        self.assertFalse(raised.exception.unknown)
        self.assertEqual(raised.exception.receipt["outcome"], "not_sent")
        self.assertTrue(raised.exception.receipt["retryable"])
        self.assertEqual(raised.exception.receipt["total_tokens"], 0)

    @unittest.skipUnless(importlib.util.find_spec('openai'), 'Optional installed SDK contract needs pinned requirements')
    def test_installed_runtime_sdk_contract_with_mocked_wire(self):
        runtime = Path(sys.executable)
        self.assertTrue(runtime.exists())
        program = r'''
import json
from openai import OpenAI
from openai.resources.responses.responses import ResponsesConnectionManager

class Wire:
    def __init__(self): self.sent = []
    def send(self, data): self.sent.append(data)
    def recv(self): raise RuntimeError("no receive in offline contract")
    def close(self, **kwargs): pass

wire = Wire()
original = ResponsesConnectionManager._connect_ws
ResponsesConnectionManager._connect_ws = lambda self, query, headers: wire
try:
    client = OpenAI(api_key="offline-test-key", base_url="https://api.openai.com/v1", websocket_base_url="wss://api.openai.com/v1", max_retries=0)
    manager = client.responses.connect(max_retries=0)
    connection = manager.enter()
    connection.response.create(model="gpt-6-astra", input="offline", store=False)
    event = json.loads(wire.sent[0])
    assert event["type"] == "response.create"
    assert event["model"] == "gpt-6-astra"
finally:
    ResponsesConnectionManager._connect_ws = original
'''
        completed = subprocess.run([str(runtime), "-B", "-c", program], capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    @unittest.skipUnless(importlib.util.find_spec('openai'), 'Optional SDK serialization contract needs pinned requirements')
    def test_sdk_nested_output_replay_preserves_wire_names_and_only_returned_fields(self):
        from openai.types.responses import Response, ResponseFunctionToolCall, ResponseReasoningItem
        from websocket_transport import _mapping
        call_wire = {'type': 'function_call', 'id': 'fc_test', 'call_id': 'call_test',
                     'name': 'write_file', 'arguments': '{"content":"Bearer ${token}"}', 'async': True}
        reasoning_wire = {'type': 'reasoning', 'id': 'rs_test', 'summary': [],
                          'encrypted_content': 'opaque-encrypted-context'}
        call = ResponseFunctionToolCall.model_validate(call_wire)
        reasoning = ResponseReasoningItem.model_validate(reasoning_wire)
        # This real SDK model reproduces the live bug: model_dump supplies
        # async_ plus absent caller/namespace/status fields.
        typed = Response.model_construct(output=[reasoning, call])
        mapped = _mapping(typed)
        self.assertEqual(mapped, {'output': [reasoning_wire, call_wire]})
        self.assertNotIn('async_', mapped['output'][1])
        self.assertNotIn('caller', mapped['output'][1])
        self.assertNotIn('status', mapped['output'][0])

    def test_saved_ws1_metadata_replays_without_mutating_source_or_history(self):
        from transport import replay_input
        source = 'Bearer ${token}; async_=null; status=null'
        history = [
            {'type': 'reasoning', 'id': 'rs', 'summary': [], 'status': None,
             'content': None, 'encrypted_content': 'opaque'},
            {'type': 'function_call', 'id': 'fc', 'call_id': 'c', 'name': 'write_file',
             'arguments': source, 'async_': None, 'caller': None, 'namespace': None, 'status': 'completed'},
            {'type': 'function_call_output', 'call_id': 'c', 'output': source},
        ]
        normalized = replay_input(history)
        self.assertNotIn('status', normalized[0])
        self.assertNotIn('async_', normalized[1])
        self.assertNotIn('async', normalized[1])
        self.assertEqual(normalized[1]['arguments'], source)
        self.assertEqual(normalized[2]['output'], source)
        self.assertIn('async_', history[1])
        payload = {'input': history, 'store': False}
        self.assertEqual(ResponsesWebSocketClient._request(payload, None, payload)['input'], normalized)
        from transport import ResponsesClient
        self.assertEqual(ResponsesClient()._full_context(payload)['input'], normalized)
        with self.assertRaises(Failure):
            replay_input([{'type': 'function_call', 'async_': True, 'async': False}])


if __name__ == "__main__":
    unittest.main()
