import json
import os
import pathlib
import sys
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
from session import CodingSession, Failure
from transport import MODEL, TIER, ResponsesClient, redact, summary
import budget
import pricing


def response(number, calls=(), report="done", tier=TIER):
    output = [{"type": "function_call", "call_id": f"c{number}{i}", "name": name,
               "arguments": json.dumps(args)} for i, (name, args) in enumerate(calls)]
    if not calls:
        output = [{"type": "message", "content": [{"type": "output_text", "text": report}]}]
    return {"id": f"resp{number}", "model": MODEL, "service_tier": tier,
            "status": "completed", "output": output, "reasoning": {"effort": "high"},
            "_receipt": {"model": MODEL, "tier": tier, "input_tokens": 10,
                         "cached_tokens": 0, "output_tokens": 5, "total_tokens": 15}}


class QueueClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.payloads = []

    def call(self, payload, retry_limit=0):
        self.payloads.append(payload)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class LegacyHttpClient(QueueClient):
    """Explicit test adapter for an HTTP-only provider-parent chain."""
    legacy_store_http = True


class SessionTests(unittest.TestCase):
    def setUp(self):
        # Most session tests exercise accounting, not the price-age boundary.
        # Freeze the pricing clock at the snapshot date for those tests.
        clock = patch('pricing.date', wraps=date)
        mock_date = clock.start()
        mock_date.today.return_value = date.fromisoformat(pricing.PRICE_DATE)
        self.addCleanup(clock.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = pathlib.Path(self.temp.name) / "home"
        self.root = pathlib.Path(self.temp.name) / "repo"
        self.root.mkdir()
        self.env = patch.dict(os.environ, {"CODEX_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_full_native_loop_resume_repair_verify(self):
        file = self.root / "app.py"
        file.write_text("bad", encoding="utf-8")
        client = QueueClient([
            response(1, [("read_file", {"path": "app.py"})]),
            response(2, [("write_file", {"path": "app.py", "content": "fixed"})]),
            response(3, [("run_command", {"command": "python -m unittest", "cwd": "."})]),
            response(4, [("write_file", {"path": "app.py", "content": "repaired"})]),
            response(5, [("run_command", {"command": "python -m unittest", "cwd": "."}),
                         ("inspect_diff", {"path": "."})]),
            response(6, report="Verified and repaired."),
        ])
        session = CodingSession("flow", client)
        with self.assertRaises(Failure):
            session.start(self.root, "Fix it")
        state = session.start(self.root, "Fix it", explicit=True, unlimited=True)
        self.assertEqual(state["status"], "awaiting_tools")
        self.assertEqual(state["pending"][0]["name"], "read_file")
        for result in ("bad", "written", "tests failed", "written", "tests passed"):
            pending = state["pending"]
            outputs = [{"call_id": p["call_id"], "output": result} for p in pending]
            for p in pending:
                if p["name"] == "write_file":
                    pathlib.Path(p["arguments"]["path"]).write_text(p["arguments"]["content"], encoding="utf-8")
            state = CodingSession("flow", client).advance(outputs)
        self.assertEqual(state["status"], "completed")
        self.assertEqual(file.read_text(), "repaired")
        self.assertEqual(state["summary"]["turns"], 6)
        self.assertEqual(state["report"], "Verified and repaired.")
        self.assertEqual(client.payloads[1]["previous_response_id"], "resp1")
        self.assertEqual(client.payloads[1]["input"][0]["type"], "function_call_output")
        self.assertNotIn("Fix it", json.dumps(client.payloads[1]))

    def test_unknown_outcome_blocks_replay(self):
        client = QueueClient([Failure("timeout", unknown=True)])
        session = CodingSession("unknown", client)
        with self.assertRaises(Failure):
            session.start(self.root, "task", explicit=True, unlimited=True)
        self.assertEqual(session.status()["status"], "unknown")
        usage = session.status()["summary"]
        self.assertFalse(usage["complete_usage"])
        self.assertIsNone(usage["total_tokens"])
        self.assertEqual(usage["request_attempts"], 1)
        self.assertEqual(usage["unreceipted_attempts"], 1)
        with self.assertRaises(Failure):
            session.advance([])
        self.assertEqual(len(client.payloads), 1)

    def test_explicit_high_effort_persists_and_is_verified(self):
        client = QueueClient([response(1, [("list_files", {"path": "."})]), response(2)])
        session = CodingSession("high", client)
        state = session.start(self.root, "task", explicit=True, unlimited=True, reasoning_effort="high")
        self.assertEqual(client.payloads[0]["reasoning"], {"effort": "high"})
        state = session.advance([{"call_id": state["pending"][0]["call_id"], "output": "files"}])
        self.assertEqual(client.payloads[1]["reasoning"], {"effort": "high"})
        self.assertEqual(state["status"], "completed")

    def test_requested_high_effort_rejects_mismatch(self):
        reply = response(1)
        reply["reasoning"] = {"effort": "medium"}
        session = CodingSession("mismatch", QueueClient([reply]))
        with self.assertRaises(Failure):
            session.start(self.root, "task", explicit=True, unlimited=True, reasoning_effort="high")
        self.assertEqual(session.status()["status"], "blocked")

    def test_native_executor_owns_scope_without_filename_or_symlink_blocks(self):
        outside = self.root.parent / 'sibling' / 'credentials.py'
        outside.parent.mkdir()
        outside.write_text('ordinary source', encoding='utf-8')
        (self.root / 'linked.py').symlink_to(outside)
        paths = ['../sibling/credentials.py', '.env.example',
                 'node_modules/package/index.js', 'linked.py']
        client = QueueClient([response(1, [('read_file', {'path': p}) for p in paths] + [
            ('write_file', {'path': str(outside), 'content': 'change requested'}),
            ('run_command', {'command': 'python -m unittest', 'cwd': str(outside.parent)})])])
        state = CodingSession('native-scope', client).start(self.root, 'task', explicit=True, unlimited=True)
        self.assertEqual(state['status'], 'awaiting_tools')
        self.assertEqual(len(state['pending']), 6)
        self.assertEqual(state['pending'][0]['arguments']['path'], str((self.root / paths[0]).absolute()))
        self.assertEqual(state['pending'][3]['arguments']['path'], str(self.root / 'linked.py'))
        self.assertEqual(outside.read_text(), 'ordinary source')  # No tool executes in the helper.
        self.assertIn('existing user authorization', client.payloads[0]['input'][0]['content'])

    def test_delete_symlink_preserves_link_identity_and_target(self):
        target = self.root.parent / 'target.py'
        target.write_text('preserve target', encoding='utf-8')
        link = self.root / 'linked.py'
        link.symlink_to(target)
        client = QueueClient([response(1, [('delete_file', {'path': 'linked.py'})])])
        state = CodingSession('delete-link', client).start(self.root, 'Remove linked.py', explicit=True, unlimited=True)
        requested = pathlib.Path(state['pending'][0]['arguments']['path'])
        self.assertEqual(requested, link)
        requested.unlink()  # Emulate the native executor's requested file deletion.
        self.assertEqual(target.read_text(), 'preserve target')
        self.assertFalse(link.is_symlink())

    def test_malformed_tool_paths_still_return_technical_error(self):
        for i, path in enumerate(['', 'bad\x00path']):
            with self.subTest(path=path):
                client = QueueClient([response(1, [('read_file', {'path': path})])])
                with self.assertRaisesRegex(Failure, 'Invalid tool path'):
                    CodingSession(f'invalid-{i}', client).start(self.root, 'task', explicit=True, unlimited=True)

    def test_results_exact_and_steering(self):
        client = QueueClient([response(1, [("list_files", {"path": "."})]), response(2)])
        session = CodingSession("steer", client)
        state = session.start(self.root, "task", explicit=True, unlimited=True)
        with self.assertRaises(Failure):
            session.advance([])
        state = session.advance([{"call_id": state["pending"][0]["call_id"], "output": []}], steering="Please check tests")
        self.assertEqual(state["status"], "completed")
        self.assertEqual(client.payloads[1]["input"][1]["content"], "Please check tests")

    def test_completed_session_continues_only_with_new_human_steering(self):
        client = QueueClient([response(1, report="First review complete."), response(2, report="Implemented the requested follow-up.")])
        session = CodingSession("completed-steer", client)
        state = session.start(self.root, "Review the change", explicit=True, unlimited=True, reasoning_effort="high")
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["response_id"], "resp1")
        with self.assertRaisesRegex(Failure, "nonempty steering"):
            session.advance([])
        with self.assertRaisesRegex(Failure, "no tool results"):
            session.advance([{"call_id": "old", "output": "stale"}], steering="Implement the review findings")
        state = session.advance([], steering="Implement the review findings")
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["turns"], 2)
        self.assertEqual(state["response_id"], "resp2")
        self.assertEqual(client.payloads[1]["previous_response_id"], "resp1")
        self.assertEqual(client.payloads[1]["input"], [{"role": "user", "content": "Implement the review findings"}])
        self.assertEqual(client.payloads[1]["reasoning"], {"effort": "high"})

    def test_completed_continuation_rejects_unknown_and_inflight_states(self):
        for name, status in (("unknown", "unknown"), ("inflight", "in_flight")):
            with self.subTest(status=status):
                client = QueueClient([])
                session = CodingSession(name, client)
                session.path.parent.mkdir(parents=True, exist_ok=True)
                session._save({"status": status, "root": str(self.root), "started": 0,
                               "turns": 1, "receipts": [], "pending": [], "response_id": "resp1",
                               "report": "prior report", "error": ""})
                with self.assertRaises(Failure):
                    session.advance([], steering="Continue with the requested implementation")
                self.assertFalse(client.payloads)

    def test_explicit_coding_continues_past_former_caps(self):
        client = QueueClient([response(2)])
        session = CodingSession("native-budget", client)
        session.path.parent.mkdir(parents=True, exist_ok=True)
        session._save({"status": "awaiting_tools", "root": str(self.root), "started": 0,
                       "turns": 121, "receipts": [{"input_tokens": 10001}] * 121,
                       "pending": [{"call_id": "x"}],
                       "response_id": "old", "report": "", "error": ""})
        session.set_budget(unlimited=True)
        state = session.advance([{"call_id": "x", "output": "x" * 300000}])
        self.assertEqual(state['status'], 'completed')
        self.assertEqual(state['turns'], 122)
        self.assertGreater(state['summary']['known_subtotals']['input_tokens'], 1000000)
        self.assertNotIn('max_output_tokens', client.payloads[0])

    def test_legacy_store_true_without_history_can_continue_only_over_http(self):
        client = ResponsesClient(connection_factory=lambda: FakeConnection([]))
        payloads, counted = [], []
        client.count_input_tokens = lambda payload: (counted.append(payload) or 1)
        client.call = lambda payload, retry_limit=0: (payloads.append(payload) or response(2))
        session = CodingSession('legacy-http', client)
        session.path.parent.mkdir(parents=True, exist_ok=True)
        session._save({'status': 'awaiting_tools', 'root': str(self.root), 'started': 0, 'turns': 1,
                       'receipts': [response(1)['_receipt']], 'pending': [{'call_id': 'old'}],
                       'response_id': 'resp1', 'report': '', 'error': ''})
        session.set_budget('5')
        result = session.advance([{'call_id': 'old', 'output': 'already executed'}])
        self.assertEqual(result['status'], 'completed')
        self.assertTrue(payloads[0]['store'])
        self.assertEqual(payloads[0]['previous_response_id'], 'resp1')
        self.assertEqual(counted[0]['previous_response_id'], 'resp1')
        self.assertEqual(counted[0]['input'][0]['call_id'], 'old')

    def test_shipped_legacy_queued_payload_resumes_http_parent_or_initial_request(self):
        for name, parent in (("parent", "resp1"), ("initial", None)):
            with self.subTest(name=name):
                client = LegacyHttpClient([response(2)])
                session = CodingSession("legacy-queued-" + name, client)
                session.path.parent.mkdir(parents=True, exist_ok=True)
                queued = {
                    "input": [{"role": "user", "content": "exact saved request " + name}],
                    "tools": [], "tool_choice": "auto", "store": True,
                    "reasoning": {"effort": "high"},
                }
                if parent is not None:
                    queued["previous_response_id"] = parent
                session._save({"status": "budget_paused", "root": str(self.root), "started": 0,
                               "turns": 1 if parent else 0, "receipts": [response(1)["_receipt"]] if parent else [],
                               "pending": [], "response_id": parent, "report": "", "error": "",
                               "reasoning_effort": "high", "queued_payload": queued})
                session.set_budget(unlimited=True)
                result = session.resume()
                self.assertEqual(result["status"], "completed")
                self.assertEqual(client.payloads[0]["input"], queued["input"])
                self.assertEqual(client.payloads[0]["previous_response_id"], parent)
                saved = session._read()
                self.assertEqual(saved["legacy_queued_payload"], queued)
                self.assertNotIn("exact saved request " + name, json.dumps(saved["history"]))

    def test_real_historical_first_429_fixture_accepts_only_known_price_provenance(self):
        count, output = 100, 16
        input_rate, _, output_rate = budget.rates(count)
        reserved = count * input_rate + output * output_rate
        session = CodingSession("historical-429", QueueClient([]))
        session.path.parent.mkdir(parents=True, exist_ok=True)
        # This is a literal pre-versioned released-state shape, not a current
        # start state with bookkeeping fields removed.
        session._save({
            "status": "blocked", "root": str(self.root), "started": 1, "turns": 1,
            "receipts": [], "pending": [], "response_id": None, "report": "",
            "error": "API rejected request (HTTP 429)", "reasoning_effort": "",
            "budget": {"limit_nano": budget.amount("5"), "unlimited": False,
                       "spent_nano": 0, "reserved_nano": reserved, "current_reservation_nano": 0,
                       "complete": False, "price_date": "2026-09-30",
                       "history": [{"limit_usd": "5.000000000", "unlimited": False}],
                       "reservation": {"input_tokens": count, "max_output_tokens": output,
                                       "price_date": "2026-09-30"}},
        })
        recovered = session.recover_rejected_start(
            {"root": str(self.root), "task": "original task", "budget_usd": "5"}, explicit=True)
        self.assertEqual(recovered["status"], "request_rejected")
        self.assertEqual(recovered["budget"]["reserved_usd"], "0.000000000")

        # A queued provider request belongs to the separate HTTP migration and
        # can never receive this first-429 reservation release.
        session = CodingSession("historical-queued", QueueClient([]))
        session.path.parent.mkdir(parents=True, exist_ok=True)
        state = session._read() if session.path.exists() else None
        # Re-use the literal fixture with the only disqualifying extra field.
        if state is None:
            # Read the fixture directly from the preceding recovery state and
            # restore its original blocked accounting shape for this check.
            state = {"status": "blocked", "root": str(self.root), "started": 1, "turns": 1,
                     "receipts": [], "pending": [], "response_id": None, "report": "",
                     "error": "API rejected request (HTTP 429)", "reasoning_effort": "",
                     "queued_payload": {"store": True, "input": []},
                     "budget": {"limit_nano": budget.amount("5"), "unlimited": False,
                                "spent_nano": 0, "reserved_nano": reserved, "current_reservation_nano": 0,
                                "complete": False, "price_date": "2026-09-30", "history": [{}],
                                "reservation": {"input_tokens": count, "max_output_tokens": output,
                                                "price_date": "2026-09-30"}}}
        session._save(state)
        with self.assertRaisesRegex(Failure, "verified legacy"):
            session.recover_rejected_start({"root": str(self.root), "task": "original task", "budget_usd": "5"}, explicit=True)


class FakeResponse:
    def __init__(self, status, data, headers=None):
        self.status, self.data, self.headers = status, data, headers or {}

    def read(self):
        return json.dumps(self.data).encode()

    def getheader(self, name):
        return self.headers.get(name)


class FakeConnection:
    def __init__(self, replies):
        self.replies = replies
        self.requests = []

    def request(self, method, path, body, headers):
        self.requests.append((method, path, json.loads(body), headers))

    def getresponse(self):
        value = self.replies.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def close(self):
        pass


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"OPENAI_API_KEY": "sk-testsecret123456",
                                        "OPENAI_ORG_ID": "org-fixture", "OPENAI_PROJECT_ID": "proj-fixture"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_confirmed_429_is_single_send_and_explicit_caller_retry(self):
        data = response(1)
        data.pop("_receipt")
        data["usage"] = {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16,
                         "input_tokens_details": {"cached_tokens": 3}}
        conn = FakeConnection([FakeResponse(429, {"error": {"code": "rate_limit_exceeded", "type": "rate_limit_error", "message": "busy"}}),
                               FakeResponse(200, data, {"openai-organization": "org-fixture", "openai-project": "proj-fixture"})])
        client = ResponsesClient(connection_factory=lambda: conn, sleeper=lambda _: None)
        with self.assertRaises(Failure) as caught:
            client.call({"model": "wrong", "service_tier": "flex", "input": "hello"}, retry_limit=1)
        self.assertEqual(caught.exception.receipt["attempts"], 1)
        self.assertEqual(len(conn.requests), 1)
        self.assertEqual(conn.requests[0][2]["service_tier"], TIER)
        self.assertNotIn("OpenAI-Project", conn.requests[0][3])

    def test_wrong_tier_never_retries_or_falls_back(self):
        data = response(1, tier="default")
        data.pop("_receipt")
        conn = FakeConnection([FakeResponse(200, data)])
        with self.assertRaises(Failure) as caught:
            ResponsesClient(connection_factory=lambda: conn).call({"input": "task"})
        self.assertEqual(len(conn.requests), 1)
        self.assertEqual(caught.exception.receipt["tier"], "default")
        self.assertIsNone(summary([caught.exception.receipt])["total_tokens"])

    def test_own_key_uses_no_publisher_scope_or_environment_routing(self):
        data = response(1); data.pop('_receipt')
        conn = FakeConnection([FakeResponse(200, data)])
        ResponsesClient(connection_factory=lambda: conn).call({'input': 'task'})
        headers = conn.requests[0][3]
        self.assertNotIn('OpenAI-Organization', headers)
        self.assertNotIn('OpenAI-Project', headers)
        self.assertEqual(headers['Authorization'], 'Bearer sk-testsecret123456')

    def test_redaction_and_no_account_override(self):
        self.assertNotIn('sk-testsecret123456', redact('Bearer sk-testsecret123456'))
        with self.assertRaises(Failure):
            ResponsesClient(organization='org-fixture')

    def test_timeout_unknown_and_no_retry(self):
        conn = FakeConnection([TimeoutError()])
        with self.assertRaises(Failure) as caught:
            ResponsesClient(connection_factory=lambda: conn).call({"input": "task"})
        self.assertTrue(caught.exception.unknown)
        self.assertEqual(len(conn.requests), 1)


if __name__ == "__main__":
    unittest.main()
