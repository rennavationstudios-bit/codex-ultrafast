"""One replay-safe, persistent Responses WebSocket lane.

The transport intentionally owns no tool execution.  It only returns a fully
terminal, receipt-validated Responses object to the parent coding session.
"""

from __future__ import annotations

from copy import deepcopy
import os
import queue
import threading
import time

try:
    from .transport import MODEL, TIER, Failure, ResponsesClient, finish_response, redact, replay_input
except ImportError:  # Script execution and the test suite import from scripts/.
    from transport import MODEL, TIER, Failure, ResponsesClient, finish_response, redact, replay_input


_ROTATE_AFTER_SECONDS = 55 * 60
_HTTP_ERROR_CODES = frozenset((400, 401, 403, 404, 409, 422, 429, 500, 502, 503, 504))
_RECEIVER_QUEUE_SIZE = 256


def _mapping(value):
    """Return SDK event/response models as dictionaries without logging them."""
    if isinstance(value, dict):
        return value
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        # OpenAI SDK defaults preserve API aliases and exclude unset fields.
        # Plain model_dump() instead writes Python aliases such as async_ and
        # invents null defaults, which are not valid replay/count input.
        result = to_dict(mode="json", exclude_none=True)
        if isinstance(result, dict):
            return result
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        result = dump(mode="json", by_alias=True, exclude_unset=True, exclude_none=True)
        if isinstance(result, dict):
            return result
    values = getattr(value, "__dict__", None)
    return dict(values) if isinstance(values, dict) else None


def _field(value, name, default=None):
    data = _mapping(value)
    if data is not None:
        return data.get(name, default)
    return getattr(value, name, default)


def _int_status(event):
    for name in ("status_code", "http_status", "status"):
        value = _field(event, name)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdecimal():
            return int(value)
    error = _field(event, "error")
    for name in ("status_code", "http_status", "status"):
        value = _field(error, name)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdecimal():
            return int(value)
    return None


def _event_response_id(event):
    response = _mapping(_field(event, "response"))
    response_id = response.get("id") if response is not None else None
    return response_id if isinstance(response_id, str) and response_id else None


class ResponsesWebSocketClient(ResponsesClient):
    """A single WebSocket connection that replays full context after any loss."""

    def __init__(self, *, timeout=120, connection_factory=None, clock=time.monotonic,
                 organization=None, project=None):
        super().__init__(timeout=timeout, organization=organization, project=project)
        self._socket_factory = connection_factory
        self._clock = clock
        self._socket = None
        self._socket_manager = None
        self._sdk_client = None
        self._socket_opened_at = None
        self._previous_response_id = None
        self._current_response_id = None
        self._seen_response_ids = set()
        self._replay_context = None
        self._receiver_queue = None
        self._receiver_stop = None
        self._receiver_thread = None

    def configure_context(self, full_payload):
        """Store the exact replayable context supplied by the owning session."""
        if not isinstance(full_payload, dict):
            raise Failure("Full WebSocket context must be an object")
        self._replay_context = deepcopy(full_payload)

    def close(self):
        socket_connection = self._socket
        manager = self._socket_manager
        sdk_client = self._sdk_client
        receiver_stop = self._receiver_stop
        receiver_thread = self._receiver_thread
        self._socket = None
        self._socket_manager = None
        self._sdk_client = None
        self._socket_opened_at = None
        self._previous_response_id = None
        self._current_response_id = None
        self._receiver_queue = None
        self._receiver_stop = None
        self._receiver_thread = None
        if receiver_stop is not None:
            receiver_stop.set()
        if socket_connection is not None:
            try:
                close = getattr(socket_connection, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass
        if manager is not None:
            # The current SDK manager owns only the connection; `__exit__` is
            # its documented cleanup protocol.  Calling it after connection
            # close is idempotent for the manager's owned connection.
            try:
                manager.__exit__(None, None, None)
            except Exception:
                pass
        if sdk_client is not None:
            try:
                sdk_client.close()
            except Exception:
                pass
        try:
            super().close()
        except Exception:
            pass
        if receiver_thread is not None and receiver_thread is not threading.current_thread():
            receiver_thread.join(timeout=0.2)

    def count_input_tokens(self, payload):
        """Count the stored full context over HTTP, never a socket-local parent ID."""
        context = deepcopy(self._replay_context if self._replay_context is not None else payload)
        if not isinstance(context, dict):
            raise Failure("Invalid input-token context")
        context.pop("previous_response_id", None)
        return super().count_input_tokens(context)

    def _make_connection(self):
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            raise Failure("OPENAI_API_KEY is unavailable")
        if self._socket_factory is not None:
            return self._socket_factory()
        try:
            from openai import OpenAI
        except ImportError:
            raise Failure("OpenAI WebSocket SDK dependency is unavailable") from None
        # A literal base URL prevents environment base_url overrides.  The SDK's
        # documented client timeout covers connection and receive operations.
        client = OpenAI(api_key=key, organization="", project="",
                        base_url="https://api.openai.com/v1",
                        websocket_base_url="wss://api.openai.com/v1", timeout=self.timeout,
                        max_retries=0)
        # `connect()` returns a manager in the current SDK; `.enter()` is the
        # documented persistent-connection operation.  Disable SDK reconnects:
        # a possibly sent response.create is never replayed by this helper.
        manager = client.responses.connect(
            websocket_connection_options={"open_timeout": self.timeout, "close_timeout": self.timeout},
            max_retries=0,
        )
        connection = manager.enter()
        self._sdk_client = client
        self._socket_manager = manager
        return connection

    @staticmethod
    def _receiver_put(received, stop, record):
        while not stop.is_set():
            try:
                received.put(record, timeout=0.1)
                return
            except queue.Full:
                continue

    def _start_receiver(self, connection):
        """Start exactly one bounded event reader for this socket lifetime."""
        received = queue.Queue(maxsize=_RECEIVER_QUEUE_SIZE)
        stop = threading.Event()

        def read_events():
            try:
                for event in connection:
                    if stop.is_set():
                        return
                    self._receiver_put(received, stop, ("event", event))
                    if stop.is_set():
                        return
            except BaseException as exc:
                self._receiver_put(received, stop, ("exception", exc))
            else:
                self._receiver_put(received, stop, ("eof", None))

        receiver = threading.Thread(target=read_events, name="responses-websocket-receiver", daemon=True)
        self._receiver_queue = received
        self._receiver_stop = stop
        self._receiver_thread = receiver
        receiver.start()

    def _ensure_connection(self):
        now = self._clock()
        if self._socket is not None and self._socket_opened_at is not None and now - self._socket_opened_at >= _ROTATE_AFTER_SECONDS:
            self.close()
        if self._socket is None:
            self._socket = self._make_connection()
            self._socket_opened_at = now
            self._start_receiver(self._socket)
        return self._socket

    @staticmethod
    def _request(payload, previous_response_id, full_context):
        source = deepcopy(payload)
        if not isinstance(source, dict):
            raise Failure("Invalid response payload")
        if previous_response_id is None:
            if not isinstance(full_context, dict) or "input" not in full_context:
                raise Failure("Full WebSocket replay context is unavailable")
            # Keep the exact configured history but take the current turn's
            # options, especially the freshly budgeted output limit.
            replay = deepcopy(full_context)
            replay.update({key: value for key, value in source.items()
                           if key not in ("input", "previous_response_id")})
            source = replay
            source.pop("previous_response_id", None)
        else:
            # The parent session supplies new input for each turn.  Static tool,
            # reasoning, and output settings remain exactly as supplied.
            source["previous_response_id"] = previous_response_id
        source["model"] = MODEL
        source["service_tier"] = TIER
        source["store"] = False
        if "input" in source:
            source["input"] = replay_input(source["input"])
        return source

    def _known_rejection(self, event, *, started, attempts, accepted):
        status = _int_status(event)
        error = _mapping(_field(event, "error")) or {}
        code = error.get("code", _field(event, "code"))
        request_id = (_field(event, "request_id") or _field(event, "x_request_id")
                      or error.get("request_id"))
        prior_missing = code == "previous_response_not_found"
        connection_limited = code == "websocket_connection_limit_reached"
        default_lane = _field(event, "stream_id") is None
        valid_error = (isinstance(error.get("message"), str) and bool(error["message"].strip())
                       and isinstance(error.get("type"), str) and bool(error["type"].strip())
                       and default_lane and _field(event, "response") is None
                       and _field(event, "output") is None)
        confirmed = not accepted and valid_error and (status == 429 or (status == 400 and (prior_missing or connection_limited)))
        retryable = confirmed and (prior_missing or connection_limited or (status == 429 and code == "rate_limit_exceeded"))
        if status in _HTTP_ERROR_CODES:
            self.close()  # Same-lane HTTP failures invalidate socket-local parents.
        receipt = {
            "outcome": "rejected_before_generation" if confirmed else "unknown",
            "http_status": status,
            "error_code": redact(str(code))[:100] if code is not None else None,
            "error_message": redact(str(error.get("message", _field(event, "message", ""))))[:2000],
            "request_id": request_id,
            "attempts": attempts,
            "latency_seconds": round(self._clock() - started, 3),
            "usage_source": "socket_rejection_without_generation" if confirmed else "unconfirmed_socket_error",
            "retryable": bool(retryable),
            "confirmed_no_generation": bool(confirmed),
        }
        if confirmed:
            receipt.update(input_tokens=0, cached_tokens=0, output_tokens=0, total_tokens=0,
                           usage_source="confirmed_socket_rejection_accounting")
        raise Failure("WebSocket request rejected before generation" if confirmed else "WebSocket response outcome unknown",
                      unknown=not confirmed, receipt=receipt)

    def _finish_terminal(self, response, request, *, started):
        response = _mapping(response)
        if response is None:
            self.close()
            raise Failure("Malformed terminal WebSocket response", unknown=True,
                          receipt={"outcome": "unknown", "attempts": 1,
                                   "latency_seconds": round(self._clock() - started, 3)})
        usage_missing = not isinstance(response.get("usage"), dict)
        status = response.get("status")
        known_budget_incomplete = (status == "incomplete" and "max_output_tokens" in request
                                   and isinstance(response.get("incomplete_details"), dict)
                                   and response["incomplete_details"].get("reason") == "max_output_tokens")
        try:
            result = finish_response(response, request,
                                     latency_seconds=round(self._clock() - started, 3),
                                     attempts=1,
                                     request_id=response.get("_request_id") or response.get("request_id"),
                                     organization=response.get("_organization"),
                                     project=response.get("_project"))
        except Failure as exc:
            # A terminal model/tier mismatch is known and must carry its receipt;
            # missing usage and failed/incomplete terminal states are never safe to
            # replay or expose to the tool loop.
            self.close()
            raise Failure(str(exc), unknown=(usage_missing or status in ("failed", "incomplete") or exc.unknown),
                          receipt=exc.receipt) from None
        if usage_missing:
            receipt = result.get("_receipt") if isinstance(result, dict) else None
            self.close()
            raise Failure("WebSocket terminal response is incomplete", unknown=True, receipt=receipt)
        if known_budget_incomplete:
            # It is receipt-validated, charged usage, and deliberately handed to
            # the session, which persists partial output and never executes tools.
            self.close()
            return result
        if status != "completed":
            receipt = result.get("_receipt") if isinstance(result, dict) else None
            self.close()
            raise Failure("WebSocket terminal response is incomplete", unknown=True, receipt=receipt)
        return result

    def _next_event_before_deadline(self, deadline):
        """Bound a single socket reader without per-event threads or polling."""
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise TimeoutError("WebSocket generation deadline elapsed")
        received = self._receiver_queue
        if received is None:
            raise RuntimeError("WebSocket receiver is unavailable")
        try:
            kind, value = received.get(timeout=remaining)
        except queue.Empty:
            self.close()
            raise TimeoutError("WebSocket generation deadline elapsed") from None
        if kind == "event":
            return value
        if kind == "exception":
            raise value
        if kind == "eof":
            raise StopIteration
        raise RuntimeError("Invalid WebSocket receiver record")

    def _unattributed_terminal(self, *, started, accepted):
        """Fail before receipt parsing so old response usage cannot settle this turn."""
        self.close()
        raise Failure("WebSocket terminal response is not attributable to the current request", unknown=True,
                      receipt={"outcome": "unknown", "accepted": accepted, "attempts": 1,
                               "latency_seconds": round(self._clock() - started, 3)})

    def call(self, payload, retry_limit=0):
        if not isinstance(payload, dict) or retry_limit != 0:
            raise Failure("WebSocket transport does not retry generation requests")
        started = self._clock()
        submitted = False
        try:
            connection = self._ensure_connection()
            requested_parent = payload.get("previous_response_id")
            use_cached_parent = (isinstance(self._previous_response_id, str)
                                 and requested_parent == self._previous_response_id)
            request = self._request(payload, self._previous_response_id if use_cached_parent else None,
                                    self._replay_context if self._replay_context is not None else payload)
            create = getattr(getattr(connection, "response", None), "create", None)
            if not callable(create):
                self.close()
                raise Failure("WebSocket SDK connection does not expose response.create")
            # Do not retry after this point: a transport fault can follow server
            # acceptance even when no event reaches this process.
            submitted = True
            create(**request)
        except Failure as exc:
            if submitted:
                raise
            receipt = exc.receipt or {"outcome": "not_sent", "attempts": 0,
                                       "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0,
                                       "total_tokens": 0, "usage_source": "local_no_send_accounting",
                                       "retryable": True, "confirmed_no_generation": True,
                                       "latency_seconds": round(self._clock() - started, 3)}
            raise Failure(str(exc), unknown=False, receipt=receipt) from None
        except Exception:
            self.close()
            if not submitted:
                raise Failure("WebSocket connection setup failed before send", unknown=False,
                              receipt={"outcome": "not_sent", "attempts": 0,
                                       "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0,
                                       "total_tokens": 0, "usage_source": "local_no_send_accounting",
                                       "retryable": True, "confirmed_no_generation": True,
                                       "latency_seconds": round(self._clock() - started, 3)}) from None
            raise Failure("WebSocket request outcome unknown before terminal response", unknown=True,
                          receipt={"outcome": "unknown", "attempts": 1,
                                   "latency_seconds": round(self._clock() - started, 3)}) from None

        accepted = False
        self._current_response_id = None
        payload_parent = payload.get("previous_response_id")
        if isinstance(payload_parent, str) and payload_parent:
            self._seen_response_ids.add(payload_parent)
        if isinstance(self._previous_response_id, str) and self._previous_response_id:
            self._seen_response_ids.add(self._previous_response_id)
        deadline = started + self.timeout
        try:
            while True:
                event = self._next_event_before_deadline(deadline)
                event_type = _field(event, "type")
                if event_type == "response.created":
                    response_id = _event_response_id(event)
                    if response_id is None or self._current_response_id is not None or response_id in self._seen_response_ids:
                        self._unattributed_terminal(started=started, accepted=accepted)
                    self._current_response_id = response_id
                    accepted = True
                    continue
                if event_type == "response.in_progress":
                    response_id = _event_response_id(event)
                    if self._current_response_id is None or response_id != self._current_response_id:
                        self._unattributed_terminal(started=started, accepted=accepted)
                    accepted = True
                    continue
                if event_type in ("error", "response.error"):
                    self._known_rejection(event, started=started, attempts=1, accepted=accepted)
                if event_type == "response.completed":
                    terminal = _field(event, "response", event)
                    terminal_id = _event_response_id(event)
                    if self._current_response_id is None or terminal_id != self._current_response_id or terminal_id in self._seen_response_ids:
                        self._unattributed_terminal(started=started, accepted=accepted)
                    result = self._finish_terminal(terminal, request, started=started)
                    if result.get("status") == "incomplete":
                        self._seen_response_ids.add(terminal_id)
                        return result
                    response_id = result.get("id") if isinstance(result, dict) else None
                    if not isinstance(response_id, str) or not response_id:
                        self.close()
                        raise Failure("Completed WebSocket response lacks an ID", unknown=True,
                                      receipt=result.get("_receipt") if isinstance(result, dict) else None)
                    self._previous_response_id = response_id
                    self._seen_response_ids.add(response_id)
                    self._current_response_id = None
                    return result
                if event_type in ("response.failed", "response.incomplete"):
                    terminal = _field(event, "response", event)
                    terminal_id = _event_response_id(event)
                    if self._current_response_id is None or terminal_id != self._current_response_id or terminal_id in self._seen_response_ids:
                        self._unattributed_terminal(started=started, accepted=accepted)
                    result = self._finish_terminal(terminal, request, started=started)
                    if result.get("status") == "incomplete":
                        self._seen_response_ids.add(terminal_id)
                        return result
                    self.close()
                    raise Failure("WebSocket terminal failure without a receipt", unknown=True)
        except Failure:
            raise
        except Exception:
            self.close()
            raise Failure("WebSocket response outcome unknown during event receive", unknown=True,
                          receipt={"outcome": "unknown", "accepted": accepted, "attempts": 1,
                                   "latency_seconds": round(self._clock() - started, 3)}) from None
        self.close()
        raise Failure("WebSocket ended before a terminal response", unknown=True,
                      receipt={"outcome": "unknown", "accepted": accepted, "attempts": 1,
                               "latency_seconds": round(self._clock() - started, 3)})
