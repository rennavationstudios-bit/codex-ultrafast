"""Persistent, parent-executed coding tool loop. This module executes no model tool."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
import re
import tempfile
import time
from contextlib import contextmanager

try:
    from .transport import Failure, ResponsesClient, summary
    from .locking import FileLock, LockUnavailable
except ImportError:
    from transport import Failure, ResponsesClient, summary
    from locking import FileLock, LockUnavailable
import budget

NAMES = ("list_files", "read_file", "write_file", "delete_file", "run_command", "inspect_diff")
FIELDS = {"list_files": {"path": "string"}, "read_file": {"path": "string"},
          "write_file": {"path": "string", "content": "string"}, "delete_file": {"path": "string"},
          "run_command": {"command": "string", "cwd": "string"}, "inspect_diff": {"path": "string"}}
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,100}$")
_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# The released first-request-429 state was written while the published rates
# carried this date.  The rates are unchanged, but recovery must identify that
# historical ledger explicitly instead of accepting arbitrary stale pricing.
# Only the price snapshots shipped with the historical first-request 429 state qualify.
_LEGACY_RECOVERY_PRICE_DATES = frozenset(("2026-09-30", "2026-10-03"))


def _tools():
    return [{"type": "function", "name": name,
             "description": ("Request the native Codex parent to " + name.replace("_", " ") +
                             " using the native Codex task's existing permissions and authorization. "
                             "Relative paths use the task's working directory."),
             "strict": True,
             "parameters": {"type": "object", "properties": {key: {"type": typ} for key, typ in fields.items()},
                            "required": list(fields), "additionalProperties": False}}
            for name, fields in FIELDS.items()]


def _tool_path(root, raw):
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise Failure("Invalid tool path")
    path = pathlib.Path(raw)
    return str((path if path.is_absolute() else pathlib.Path(root) / path).absolute())


def _pending(response, root):
    output = response.get("output")
    if not isinstance(output, list):
        raise Failure("Missing response output")
    seen, calls = set(), []
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        call_id, name = item.get("call_id"), item.get("name")
        if not isinstance(call_id, str) or not call_id or call_id in seen or name not in NAMES:
            raise Failure("Invalid model tool request")
        seen.add(call_id)
        try:
            args = json.loads(item.get("arguments", ""))
        except (ValueError, TypeError):
            raise Failure("Invalid model tool arguments") from None
        fields = FIELDS[name]
        if not isinstance(args, dict) or set(args) != set(fields) or not all(isinstance(args[k], str) for k in fields):
            raise Failure("Invalid model tool arguments")
        if name == "run_command":
            args["cwd"] = _tool_path(root, args["cwd"])
            if not args["command"] or "\x00" in args["command"]:
                raise Failure("Invalid command")
        else:
            args["path"] = _tool_path(root, args["path"])
        calls.append({"call_id": call_id, "name": name, "arguments": args, "execution": "not_started"})
    return calls


def _digest(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CodingSession:
    def __init__(self, path, client=None, clock=time.time):
        from setup import codex_home
        home = codex_home()
        run_dir = home / "ultrafast-runs"; run_dir.mkdir(parents=True, exist_ok=True)
        supplied = pathlib.Path(path)
        if supplied.is_absolute():
            target = supplied.resolve(strict=False)
            if not target.is_relative_to(run_dir.resolve()):
                raise Failure("Session state must stay under CODEX_HOME/ultrafast-runs")
        else:
            if not _ID.fullmatch(str(path)):
                raise Failure("Invalid session identifier")
            target = run_dir / (str(path) if str(path).endswith(".json") else str(path) + ".json")
        self.path, self.client, self._clock = target, client or ResponsesClient(), clock

    @contextmanager
    def _lock(self):
        lock = FileLock(self.path.with_suffix(self.path.suffix + ".lock"))
        try: lock.acquire()
        except LockUnavailable: raise Failure("Session is locked") from None
        try: yield
        finally: lock.release()

    def _read(self):
        if not self.path.exists(): raise Failure("Session does not exist")
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(value, dict): raise Failure("Invalid session state")
        return value

    def _save(self, state):
        """Durably save replay data exactly; diagnostics alone may be redacted by transport."""
        fd, temp = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                try: os.chmod(temp, 0o600)
                except OSError: pass
                json.dump(state, out, ensure_ascii=False, indent=2); out.flush(); os.fsync(out.fileno())
            os.replace(temp, self.path)
        finally:
            if os.path.exists(temp): os.unlink(temp)

    def _public(self, state):
        receipts = state.get("receipts", []); usage = summary(receipts)
        unreceipted = max(0, state.get("turns", 0) - len(receipts))
        usage.update(request_attempts=state.get("turns", 0), unreceipted_attempts=unreceipted)
        if unreceipted: usage.update(complete_usage=False, tier_verified_on_all_calls=False, input_tokens=None, cached_tokens=None, output_tokens=None, total_tokens=None)
        return {"status": state["status"], "root": state["root"], "pending": state.get("pending", []),
                "response_id": state.get("response_id"), "turns": state.get("turns", 0), "summary": usage,
                "report": state.get("report", ""), "error": state.get("error", ""), "receipts": receipts,
                "budget": budget.public(state), "retry_not_before": state.get("retry_not_before")}

    def status(self):
        # Atomic replace gives a valid old/new snapshot without acquiring owner lock.
        return self._public(self._read())

    @staticmethod
    def _settings(effort):
        value = {"tools": _tools(), "tool_choice": "auto", "store": False}
        if effort: value["reasoning"] = {"effort": effort}
        return value

    @classmethod
    def _start_payload(cls, root, task, instructions, effort):
        prompt = ("Coding task with working directory: " + root + "\n" + task +
                  "\nNative Codex parent is the authorization and execution boundary. "
                  "Inherit its current access level and existing user authorization. "
                  "Proceed autonomously with authorized implementation, commands, tests, debugging, "
                  "and shared credential reuse; do not ask the user to approve the same work again. "
                  "Resolve routine choices and recoverable tool errors yourself. "
                  "Ask only when a required decision or authorization is genuinely missing under "
                  "the native task's instructions. Preserve authorized source, context, and actual tool outputs exactly; "
                  "use transport diagnostics for credential redaction and never log authentication material. "
                  "Use the provided functions for file inspection, edits, tests, and diff checks. "
                  "Do not claim a tool ran until its matching result is returned. "
                  "Finish with a concise report only after verification.\n" + instructions)
        value = cls._settings(effort); value["input"] = [{"role": "user", "content": prompt}]; return value

    def start(self, root, task, instructions="", explicit=False, reasoning_effort="high", budget_usd=None, unlimited=False, serve=False):
        if explicit is not True: raise Failure("Explicit Ultrafast invocation required")
        if not isinstance(task, str) or not task.strip() or not isinstance(instructions, str): raise Failure("Invalid coding task")
        reasoning_effort = "high" if reasoning_effort in (None, "") else reasoning_effort
        if reasoning_effort not in _EFFORTS: raise Failure("Unsupported explicit reasoning effort")
        root_path = pathlib.Path(root)
        if not root_path.is_dir(): raise Failure("Working directory must exist")
        with self._lock():
            if self.path.exists(): raise Failure("Session already exists; resume with advance")
            start = self._start_payload(str(root_path.resolve()), task, instructions, reasoning_effort)
            state = {"version": 3, "store": False, "protocol": "serve" if serve else "legacy", "status": "ready", "root": str(root_path.resolve()), "started": self._clock(),
                     "turns": 0, "receipts": [], "pending": [], "response_id": None, "report": "", "error": "", "reasoning_effort": reasoning_effort,
                     "history": copy.deepcopy(start["input"]), "settings": self._settings(reasoning_effort)}
            if budget_usd is not None or unlimited: budget.configure(state, budget_usd, unlimited)
            self._save(state); return self._turn(state, start["input"], initial=True)

    def ack_tool_start(self, call_id):
        """Record parent intent before native execution. No executor exists here."""
        with self._lock():
            state = self._read()
            if state.get("status") != "awaiting_tools" or not isinstance(call_id, str): raise Failure("No pending tool call to acknowledge")
            for item in state.get("pending", []):
                if item.get("call_id") == call_id:
                    if item.get("execution") != "not_started": raise Failure("Tool call was already acknowledged")
                    item.update(execution="started", started_at=self._clock()); self._save(state); return self._public(state)
            raise Failure("Unknown pending tool call")

    def _record_results(self, state, results, steering, require_ack):
        if not isinstance(results, list) or not isinstance(steering, str): raise Failure("Invalid tool results or steering")
        pending = state.get("pending", []); by_id = {r.get("call_id"): r for r in results if isinstance(r, dict)}
        if len(by_id) != len(results) or set(by_id) != {p.get("call_id") for p in pending}: raise Failure("Tool results must match all pending call IDs exactly")
        items = []
        for request in pending:
            given = by_id[request["call_id"]]
            if set(given) != {"call_id", "output"}: raise Failure("Invalid tool result")
            if require_ack and request.get("execution") != "started": raise Failure("Parent must acknowledge tool start before returning its result")
            output = given["output"] if isinstance(given["output"], str) else json.dumps(given["output"], ensure_ascii=False)
            request.update(execution="result_recorded", result=output)
            items.append({"type": "function_call_output", "call_id": request["call_id"], "output": output})
        if steering: items.append({"role": "user", "content": steering})
        state["pending_tool_results"] = copy.deepcopy(items)
        state["tool_history"] = state.get("tool_history", []) + copy.deepcopy(pending)
        state["history"].extend(copy.deepcopy(items)); state["pending"] = []
        # If the process dies here, `resume` can fund these exact durable
        # results. It cannot cause a parent tool to run a second time.
        state.update(status="budget_paused", queued_items=copy.deepcopy(items))
        self._save(state)
        return items

    def advance(self, results=None, steering=""):
        with self._lock():
            state = self._read()
            if state.get("status") in ("in_flight", "unknown"): raise Failure("Previous request outcome unknown; do not replay", unknown=True)
            self._ensure_state(state)
            if state.get("status") == "completed":
                if results or not isinstance(steering, str) or not steering.strip(): raise Failure("Completed sessions require nonempty steering and no tool results to continue")
                return self._turn(state, [{"role": "user", "content": steering}])
            if state.get("status") != "awaiting_tools": raise Failure("Session has no pending tool calls")
            return self._turn(state, self._record_results(state, results, steering, state.get("protocol") == "serve"))

    def recover_rejected_start(self, task, explicit=False):
        """One-time offline migration of the shipped first-request-429 state."""
        if explicit is not True or not isinstance(task, dict):
            raise Failure("Explicit recovery with the original task JSON is required")
        with self._lock():
            state = self._read(); ledger = state.get("budget", {}); reservation = ledger.get("reservation", {})
            if not (state.get("status") == "blocked" and "accounting_version" not in state and
                    state.get("error") == "API rejected request (HTTP 429)" and state.get("turns") == 1 and
                    state.get("receipts") == [] and state.get("pending") == [] and state.get("response_id") is None and
                    not state.get("report") and not state.get("queued_payload") and ledger.get("spent_nano") == 0 and ledger.get("complete") is False and
                    ledger.get("unlimited") is False and not ledger.get("current_reservation_nano") and
                    len(ledger.get("history", [])) == 1):
                raise Failure("Not the verified legacy first-request 429 recovery case")
            count, output = reservation.get("input_tokens"), reservation.get("max_output_tokens")
            if type(count) is not int or count < 0 or type(output) is not int or not 16 <= output <= budget.MAX_OUTPUT:
                raise Failure("Invalid legacy reservation")
            input_rate, _, output_rate = budget.rates(count); expected = count * input_rate + output * output_rate
            if (ledger.get("reserved_nano") != expected or expected > ledger.get("limit_nano", 0) or
                    ledger.get("price_date") not in _LEGACY_RECOVERY_PRICE_DATES or
                    reservation.get("price_date") != ledger.get("price_date") or
                    budget.amount(task.get("budget_usd")) != ledger["limit_nano"] or task.get("unlimited", False) is not False):
                raise Failure("Original budget or reservation mismatch")
            root = str(pathlib.Path(task.get("root", "")).resolve())
            state_effort = state.get("reasoning_effort", "")
            task_effort = task.get("reasoning_effort")
            if not task_effort:
                task_effort = state_effort if state.get("version", 0) < 3 else (state_effort or "high")
            if root != state.get("root") or task_effort != state_effort:
                raise Failure("Original task root or effort mismatch")
            if not isinstance(task.get("task"), str) or not task["task"].strip() or not isinstance(task.get("instructions", ""), str):
                raise Failure("Invalid original task")
            queued = self._start_payload(root, task["task"], task.get("instructions", ""), state.get("reasoning_effort", ""))["input"]
            # Legacy states have no replay source.  Recovery is the one verified
            # exception: the human supplied original task becomes that source.
            state.setdefault("history", copy.deepcopy(queued)); state.setdefault("settings", self._settings(state.get("reasoning_effort", "")))
            state.setdefault("protocol", "legacy")
            receipt = {"outcome": "rejected_before_generation", "http_status": 429, "attempts": 1,
                       "usage_source": "legacy_http_rejection_accounting", "input_tokens": 0, "cached_tokens": 0,
                       "output_tokens": 0, "total_tokens": 0, "error_code": None,
                       "error_message": "Original error body was not retained", "retryable": True,
                       "confirmed_no_generation": True}
            state["recovery_history"] = [{"prior_error": state["error"], "released_reservation_nano": expected,
                                          "basis": "Legacy recorded first HTTP 429; original request supplied by owning chat"}]
            state["receipts"].append(receipt); ledger.update(complete=True, reserved_nano=0); ledger.pop("reservation", None)
            state.update(status="request_rejected", accounting_version=3, queued_items=queued, error="")
            self._save(state); return self._public(state)

    def set_budget(self, budget_usd=None, unlimited=False):
        with self._lock():
            state = self._read()
            if state.get("status") in ("in_flight", "unknown"): raise Failure("Resolve the previous request outcome before changing its budget")
            budget.configure(state, budget_usd, unlimited); self._save(state); return self._public(state)

    def set_effort(self, reasoning_effort):
        """Set parent-selected effort for the next funded generation only."""
        if reasoning_effort not in _EFFORTS:
            raise Failure("Unsupported explicit reasoning effort")
        with self._lock():
            state = self._read()
            if state.get("status") in ("in_flight", "unknown"):
                raise Failure("Resolve the previous request outcome before changing effort")
            self._migrate_legacy_queued_payload(state)
            self._ensure_state(state)
            state["reasoning_effort"] = reasoning_effort
            # Preserve legacy store=true transport selection while replacing only
            # the static generation setting used by the next preflight/send.
            state["settings"]["reasoning"] = {"effort": reasoning_effort}
            if isinstance(state.get("attempt"), dict) and state["attempt"].get("state") == "prepared":
                full = self._full_payload(state)
                state["attempt"].update(superseded_by_effort=reasoning_effort,
                                        full_payload=full, payload_sha256=_digest(full))
            self._save(state)
            return self._public(state)

    def resume(self, steering=""):
        with self._lock():
            state = self._read()
            self._migrate_legacy_queued_payload(state)
            if state.get("status") not in ("budget_paused", "request_rejected") or not state.get("queued_items"): raise Failure("No unsent budget-paused request to resume")
            if self._clock() < state.get("retry_not_before", 0): return self._public(state)
            if not isinstance(steering, str): raise Failure("Invalid steering")
            items = copy.deepcopy(state["queued_items"])
            if state.get("status") == "request_rejected":
                if not self._retryable_rejection(state.get("receipts", [])[-1] if state.get("receipts") else None):
                    raise Failure("Only a verified pre-generation rejection can be retried")
                # This counter is diagnostic only.  The serve loop limits its
                # own automatic burst per incoming control; after a parent has
                # repaired a verified no-generation cause, an explicit resume
                # may reuse this exact reservation/cap safely.
                state["verified_retry_attempts"] = state.get("verified_retry_attempts", 0) + 1
            if steering:
                addition = {"role": "user", "content": steering}
                items.append(addition)
                # Queued base input was already committed. Commit only the new
                # steering before any further count/send and preserve it once.
                state["history"].append(copy.deepcopy(addition))
            state["queued_items"] = copy.deepcopy(items)
            self._save(state)
            return self._turn(state, items, already_committed=True)

    def _full_payload(self, state):
        value = copy.deepcopy(state["settings"])
        if value.get("store") is True:
            value.update(input=copy.deepcopy(state.get("queued_items", [])),
                         previous_response_id=state.get("response_id"))
        else:
            value.update(input=copy.deepcopy(state["history"]), previous_response_id=None)
        return value

    def _legacy_http_client(self):
        """Whether this client can safely retain a provider-side store=true chain.

        The exact HTTP client is the compatibility default.  Test/adaptor
        clients can make this an explicit opt-in without making WebSocket
        subclasses accidentally eligible.
        """
        return (type(self.client) is ResponsesClient or
                getattr(self.client, "legacy_store_http", False) is True or
                not callable(getattr(self.client, "configure_context", None)))

    def _migrate_legacy_queued_payload(self, state):
        """Hydrate a shipped HTTP-only paused/rejected payload without history.

        Old versions persisted the complete provider request as
        ``queued_payload``.  It is enough to resume an HTTP store=true chain,
        including its initial request (no parent id), but it cannot hydrate a
        replaying WebSocket.  Keep all accounting and retry state untouched.
        """
        if (state.get("status") not in ("budget_paused", "request_rejected") or
                state.get("queued_items") is not None or "queued_payload" not in state):
            return
        payload = state.get("queued_payload")
        if not isinstance(payload, dict) or payload.get("store") is not True or not isinstance(payload.get("input"), list):
            raise Failure("Invalid legacy queued request")
        if not self._legacy_http_client():
            raise Failure("Old store=true session lacks replay history and cannot use the new transport")
        parent = payload.get("previous_response_id")
        response_id = state.get("response_id")
        if parent is not None and not isinstance(parent, str):
            raise Failure("Invalid legacy provider parent")
        if response_id is not None:
            if not isinstance(response_id, str) or parent != response_id:
                raise Failure("Legacy queued request has a different provider parent")
        elif parent is not None:
            raise Failure("Initial legacy queued request cannot have a provider parent")
        settings = {key: copy.deepcopy(payload[key]) for key in ("tools", "tool_choice", "store", "reasoning") if key in payload}
        if settings.get("store") is not True:
            raise Failure("Invalid legacy queued request settings")
        if "settings" in state and state["settings"] != settings:
            raise Failure("Legacy queued request settings mismatch")
        state.setdefault("settings", settings)
        # There is deliberately no reconstructed history: HTTP uses the saved
        # provider parent and this exact queued input.
        state.setdefault("history", [])
        state.setdefault("protocol", "legacy")
        state["queued_items"] = copy.deepcopy(payload["input"])
        state["legacy_queued_payload"] = copy.deepcopy(payload)
        self._migrate_legacy_rejection(state)
        self._save(state)

    @staticmethod
    def _migrate_legacy_rejection(state):
        """Recognize only the released v2 HTTP receipt formats without new flags.

        No reservation is released here.  The old helper already settled its
        confirmed 429; incomplete/multi-attempt ledgers remain blocked.
        """
        if state.get("accounting_version") != 2 or state.get("status") != "request_rejected":
            return
        receipts = state.get("receipts", [])
        if not receipts or not isinstance(receipts[-1], dict):
            return
        receipt = receipts[-1]
        if (receipt.get("outcome") != "rejected_before_generation" or
                receipt.get("http_status") != 429 or type(receipt.get("attempts")) is not int or
                receipt["attempts"] != 1 or "confirmed_no_generation" in receipt or
                not all(type(receipt.get(k)) is int and receipt[k] == 0 for k in
                        ("input_tokens", "cached_tokens", "output_tokens", "total_tokens"))):
            return
        ledger = budget.validated_ledger(state)
        if not ledger.get("complete") or ledger.get("reserved_nano") or ledger.get("current_reservation_nano"):
            return
        normal = (receipt.get("usage_source") == "local_rejection_accounting" and
                  receipt.get("retryable") is True and receipt.get("error_code") == "rate_limit_exceeded" and
                  receipt.get("error_type") != "insufficient_quota")
        recovery = state.get("recovery_history", [])
        historical = (receipt.get("usage_source") == "legacy_http_rejection_accounting" and
                      state.get("turns") == 1 and len(receipts) == 1 and state.get("response_id") is None and
                      ledger.get("spent_nano") == 0 and ledger.get("unlimited") is False and
                      len(recovery) == 1 and isinstance(recovery[0], dict) and
                      recovery[0].get("prior_error") == "API rejected request (HTTP 429)" and
                      recovery[0].get("basis") == "Legacy recorded first HTTP 429; original request supplied by owning chat" and
                      type(recovery[0].get("released_reservation_nano")) is int and
                      0 < recovery[0]["released_reservation_nano"] <= ledger.get("limit_nano", 0))
        if normal or historical:
            receipt.update(confirmed_no_generation=True, retryable=True,
                           migration_basis="released_v2_http_rejection")

    def _ensure_state(self, state):
        """Hydrate only the harmless legacy shape; never invent old source history."""
        settings = state.get("settings")
        # This check is deliberately before count/send and applies after an
        # HTTP hydration too.  A live WebSocket cannot reconstruct a provider
        # store=true chain from an empty legacy history.
        if isinstance(settings, dict) and settings.get("store") is True and not self._legacy_http_client():
            raise Failure("Old store=true session lacks replay history and cannot use the new transport")
        if "settings" not in state:
            # A legacy store=true chain can continue over deliberately selected
            # HTTP, which retains its provider parent. A WebSocket needs source
            # history to hydrate after connection loss and must fail closed.
            if not self._legacy_http_client():
                raise Failure("Old store=true session lacks replay history and cannot use the new transport")
            state["settings"] = {"tools": _tools(), "tool_choice": "auto", "store": True}
            if state.get("reasoning_effort"):
                state["settings"]["reasoning"] = {"effort": state["reasoning_effort"]}
            state["history"] = []
            state.setdefault("protocol", "legacy")

    @staticmethod
    def _retryable_rejection(receipt):
        zero_generation = isinstance(receipt, dict) and all(type(receipt.get(name)) is int and receipt[name] == 0 for name in
                                                              ("input_tokens", "cached_tokens", "output_tokens", "total_tokens"))
        safe_codes = {"previous_response_not_found", "local_connection_setup_failed", "websocket_connection_limit_reached"}
        return (zero_generation and receipt.get("confirmed_no_generation") is True and receipt.get("retryable") is True and
                receipt.get("outcome") in {"rejected_before_generation", "not_sent"} and
                (receipt.get("outcome") == "not_sent" or receipt.get("http_status") == 429 or
                 receipt.get("error_code") in safe_codes))

    def _turn(self, state, items, initial=False, already_committed=False):
        if not isinstance(items, list): raise Failure("Invalid continuation input")
        self._ensure_state(state)
        if not initial and not already_committed and not state.get("pending_tool_results"): state["history"].extend(copy.deepcopy(items))
        state.update(status="budget_paused", queued_items=copy.deepcopy(items), accounting_version=3)
        full = self._full_payload(state)
        state["attempt"] = {"id": state.get("turns", 0) + 1, "full_payload": copy.deepcopy(full), "payload_sha256": _digest(full), "state": "prepared"}
        self._save(state)
        configure = getattr(self.client, "configure_context", None)
        if full.get("store") is False and callable(configure): configure(copy.deepcopy(full))
        try: funded = budget.prepare(state, full, self.client)
        except Failure as exc: state["error"] = str(exc); self._save(state); return self._public(state)
        state["attempt"].update(state="sent", funded_payload=copy.deepcopy(funded)); state.update(status="in_flight", error="", turns=state.get("turns", 0)+1, pending=[]); self._save(state)
        # Carry the budgeted output ceiling into the incremental socket request;
        # HTTP replaces only input/parent with configured full context.
        outbound = copy.deepcopy(funded); outbound.update(input=copy.deepcopy(items), previous_response_id=state.get("response_id"))
        try: response = self.client.call(outbound, retry_limit=0)
        except Failure as exc:
            budget.settle(state, exc.receipt)
            if exc.receipt: state["receipts"].append(exc.receipt)
            state.update(status="unknown" if exc.unknown else "blocked", error=str(exc))
            if self._retryable_rejection(exc.receipt):
                state.update(status="request_rejected", queued_items=copy.deepcopy(items),
                             retry_not_before=self._clock()+exc.receipt.get("retry_after_seconds", 1))
            self._save(state); raise
        except Exception:
            budget.settle(state, None); state.update(status="unknown", error="Unexpected transport outcome"); self._save(state); raise Failure("Unexpected transport outcome", unknown=True) from None
        receipt = response.get("_receipt"); budget.settle(state, receipt)
        if not isinstance(receipt, dict): state.update(status="blocked", error="Missing response receipt"); self._save(state); raise Failure("Missing response receipt")
        if state.get("reasoning_effort") and (response.get("reasoning") or {}).get("effort") != state["reasoning_effort"]:
            state["receipts"].append(receipt); state.update(status="blocked", error="Response reasoning effort mismatch"); self._save(state); raise Failure("Response reasoning effort mismatch")
        response_id = response.get("id")
        if not isinstance(response_id, str) or not response_id:
            state["receipts"].append(receipt); state.update(status="blocked", error="Missing response ID"); self._save(state); raise Failure("Missing response ID")
        state["receipts"].append(receipt); state["response_id"] = response_id; state["history"].extend(copy.deepcopy(response.get("output", [])))
        state["verified_retry_attempts"] = 0
        state.pop("queued_items", None); state.pop("pending_tool_results", None); state["attempt"]["state"] = "completed"
        if response.get("status") == "incomplete":
            if any(isinstance(item, dict) and item.get("type") == "function_call" for item in response.get("output", [])): state.update(status="blocked", error="Output budget ended during a function call; preserve partial response for recovery")
            else:
                continuation = {"role": "user", "content": "Continue the task from the saved response."}
                state["history"].append(copy.deepcopy(continuation))
                state.update(status="budget_paused", queued_items=[continuation], error="Output budget reached; raise this run's total cap to continue")
            self._save(state); return self._public(state)
        try: calls = _pending(response, state["root"])
        except Failure as exc: state.update(status="blocked", error=str(exc)); self._save(state); raise
        state["pending"] = calls
        if calls: state["status"] = "awaiting_tools"
        else:
            report = [part.get("text", "") for item in response.get("output", []) if isinstance(item, dict) and item.get("type") == "message" for part in item.get("content", []) if isinstance(part, dict) and part.get("type") == "output_text"]
            if not any(text.strip() for text in report): state.update(status="blocked", error="Response had no final report or tool calls"); self._save(state); raise Failure("Response had no final report or tool calls")
            state.update(status="completed", report="\n".join(report))
        self._save(state); return self._public(state)
