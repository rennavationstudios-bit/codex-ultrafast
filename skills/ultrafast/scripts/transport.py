"""Fail-closed Responses transport for explicit Astra Ultrafast coding."""

from __future__ import annotations

import http.client
import copy
import json
import math
import os
import re
import socket
import time
from pricing import confirmed_unsent

MODEL = "gpt-6-astra"
TIER = "ultrafast"
_TOKEN = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}")


def redact(value):
    """Sanitize diagnostics only. Never apply this to model/source payloads."""
    if isinstance(value, dict):
        return {redact(str(k)): redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if not isinstance(value, str):
        return value
    result = value
    secret = os.environ.get('OPENAI_API_KEY')
    if secret:
        result = result.replace(secret, "[REDACTED]")
    return _TOKEN.sub("[REDACTED]", result)


class Failure(Exception):
    def __init__(self, message, *, unknown=False, receipt=None):
        super().__init__(redact(message))
        self.unknown = unknown
        self.receipt = redact(receipt) if receipt else None


def replay_input(items):
    """Restore API metadata from ws1 SDK dumps; leave source/arguments exact.

    Older saved transcripts retain their original evidence.  Only outgoing
    typed response-item metadata is normalized, never nested source strings,
    function arguments, encrypted reasoning, or function_call_output values.
    """
    result = copy.deepcopy(items)
    if not isinstance(result, list):
        return result
    for item in result:
        if not isinstance(item, dict) or item.get('type') not in ('reasoning', 'message', 'function_call'):
            continue
        if item.get('type') == 'function_call' and 'async_' in item:
            if 'async' in item and item['async'] != item['async_']:
                raise Failure('Conflicting saved function-call API aliases')
            item['async'] = item.pop('async_')
        for key in list(item):
            if item[key] is None:
                del item[key]
    return result


def summary(receipts):
    keys = ("input_tokens", "cached_tokens", "output_tokens", "total_tokens")
    result = {key: (sum(r[key] for r in receipts) if all(type(r.get(key)) is int and r[key] >= 0 for r in receipts) else None)
              for key in keys}
    established = all((r.get('attempts', 1) == 1 or confirmed_unsent(r)) and r.get('outcome') != 'unknown'
                      and all(type(r.get(key)) is int and r[key] >= 0 for key in keys)
                      for r in receipts)
    result["complete_usage"] = established and all(result[key] is not None for key in keys)
    if any((r.get('attempts', 1) != 1 and not confirmed_unsent(r)) or r.get('outcome') == 'unknown' for r in receipts):
        result.update({key: None for key in keys})
    result["known_subtotals"] = {key: sum(r[key] for r in receipts if type(r.get(key)) is int and r[key] >= 0) for key in keys}
    result["tier_verified_on_all_calls"] = all(r.get("model") == MODEL and r.get("tier") == TIER for r in receipts)
    result["turns"] = len(receipts)
    result["latency_seconds"] = round(sum(float(r.get("latency_seconds", 0) or 0) for r in receipts), 3)
    return result


def finish_response(data, payload, *, latency_seconds=0, attempts=1,
                    request_id=None, organization=None, project=None):
    """Build one terminal receipt before validation; preserve model data exactly."""
    if not isinstance(data, dict):
        raise Failure('Invalid API response', unknown=True)
    usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
    details = usage.get('input_tokens_details') if isinstance(usage.get('input_tokens_details'), dict) else {}
    reasoning = data.get('reasoning') if isinstance(data.get('reasoning'), dict) else {}
    receipt = {
        'model': data.get('model'), 'tier': data.get('service_tier'),
        'reasoning_effort': reasoning.get('effort'),
        'input_tokens': usage.get('input_tokens'), 'cached_tokens': details.get('cached_tokens'),
        'cache_write_tokens': details.get('cache_write_tokens'),
        'output_tokens': usage.get('output_tokens'), 'total_tokens': usage.get('total_tokens'),
        'latency_seconds': round(latency_seconds, 3), 'attempts': attempts,
        'request_id': request_id, 'response_id': data.get('id'),
        'organization': organization, 'project': project,
    }
    incomplete = ('max_output_tokens' in payload and data.get('status') == 'incomplete'
                  and isinstance(data.get('incomplete_details'), dict)
                  and data['incomplete_details'].get('reason') == 'max_output_tokens')
    if data.get('model') != MODEL or data.get('service_tier') != TIER or (
            data.get('status') != 'completed' and not incomplete):
        raise Failure('Response model, tier, or status mismatch', receipt=receipt)
    result = copy.deepcopy(data)
    result['_receipt'] = receipt
    return result


class ResponsesClient:
    def __init__(self, *, timeout=120, connection_factory=None, sleeper=time.sleep,
                 organization=None, project=None):
        if organization is not None or project is not None:
            raise Failure("Use only your own OPENAI_API_KEY; organization/project overrides are unsupported")
        self.timeout = timeout
        self.organization = organization
        self.project = project
        self._factory = connection_factory or (lambda: http.client.HTTPSConnection("api.openai.com", timeout=timeout))
        self._connection = None
        self._sleep = sleeper
        self._context = None

    def configure_context(self, full_payload):
        if not isinstance(full_payload, dict) or 'input' not in full_payload:
            raise Failure('Invalid replay context')
        self._context = copy.deepcopy(full_payload)

    def _full_context(self, payload):
        request = copy.deepcopy(payload)
        if payload.get('store') is False and self._context is not None:
            request['input'] = copy.deepcopy(self._context['input'])
            request.pop('previous_response_id', None)
        if 'input' in request:
            request['input'] = replay_input(request['input'])
        return request

    def close(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def count_input_tokens(self, payload):
        """Count the full stored response chain without requesting generation."""
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            raise Failure("OPENAI_API_KEY is unavailable")
        allowed = ('input', 'instructions', 'previous_response_id', 'tools',
                   'tool_choice', 'reasoning', 'text', 'parallel_tool_calls', 'truncation')
        complete = self._full_context(payload)
        request = {k: v for k, v in complete.items() if k in allowed}
        request['model'] = MODEL
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        try:
            if self._connection is None:
                self._connection = self._factory()
            self._connection.request('POST', '/v1/responses/input_tokens',
                                     body=json.dumps(request, ensure_ascii=False).encode('utf-8'), headers=headers)
            response = self._connection.getresponse()
            raw = response.read()
            if response.status >= 400:
                # Keep only bounded diagnostic field names/codes, never echo
                # provider messages that could quote private source content.
                diagnostic = ''
                try:
                    error = json.loads(raw).get('error', {})
                    if isinstance(error, dict):
                        fields = [f'{name}={error[name]}' for name in ('code', 'param')
                                  if isinstance(error.get(name), str) and
                                  re.fullmatch(r'[A-Za-z0-9_.\[\]-]{1,160}', error[name])]
                        if fields: diagnostic = '; ' + ', '.join(fields)
                except (ValueError, AttributeError):
                    pass
                raise Failure(f"Input token count rejected (HTTP {response.status}{diagnostic}); no generation sent")
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get('object') != 'response.input_tokens' or type(data.get('input_tokens')) is not int or data['input_tokens'] < 0:
                raise Failure("Invalid input token count; no generation sent")
            return data['input_tokens']
        except (OSError, http.client.HTTPException, ValueError):
            self.close()
            raise Failure("Input token count unavailable; no generation sent") from None

    def call(self, payload, retry_limit=0):
        if not isinstance(payload, dict) or not isinstance(retry_limit, int) or not 0 <= retry_limit <= 1:
            raise Failure("Invalid request or retry limit")
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            raise Failure("OPENAI_API_KEY is unavailable")
        request = self._full_context(payload)
        request.update({"model": MODEL, "service_tier": TIER})
        body = json.dumps(request, ensure_ascii=False).encode("utf-8")
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        overall_started = time.monotonic()
        # The legacy argument is accepted, but no generation is automatically
        # replayed. The caller must establish rejection and fund any later send.
        for attempt in range(1):
            started = time.monotonic()
            try:
                if self._connection is None:
                    self._connection = self._factory()
                self._connection.request("POST", "/v1/responses", body=body, headers=headers)
                response = self._connection.getresponse()
                raw = response.read()
                request_id = response.getheader("x-request-id")
                returned_org = response.getheader("openai-organization")
                returned_project = response.getheader("openai-project")
            except (TimeoutError, socket.timeout):
                self.close()
                raise Failure("Response outcome unknown after timeout", unknown=True,
                              receipt={"outcome": "unknown", "attempts": attempt + 1,
                                       "latency_seconds": round(time.monotonic() - overall_started, 3)}) from None
            except (OSError, http.client.HTTPException):
                self.close()
                raise Failure("Response outcome unknown after connection failure", unknown=True,
                              receipt={"outcome": "unknown", "attempts": attempt + 1,
                                       "latency_seconds": round(time.monotonic() - overall_started, 3)}) from None
            latency = round(time.monotonic() - started, 3)
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                raise Failure("Invalid API response", unknown=True)
            if response.status >= 400:
                error = data.get('error') if isinstance(data, dict) else None
                valid_error = (isinstance(error, dict)
                               and isinstance(error.get('type'), str) and bool(error['type'].strip())
                               and isinstance(error.get('message'), str) and bool(error['message'].strip())
                               and (error.get('code') is None or (isinstance(error['code'], str) and bool(error['code'].strip()))))
                if response.status == 429 and valid_error and not any(data.get(k) for k in ('id', 'output', 'usage')):
                    code = error.get('code')
                    error_type = error.get('type')
                    retryable = code == 'rate_limit_exceeded' and error_type != 'insufficient_quota'
                    try:
                        retry_after = float(response.getheader('retry-after') or 1)
                        if not math.isfinite(retry_after) or retry_after < 0:
                            retry_after = 1
                    except (ValueError, TypeError):
                        retry_after = 1
                    confirmed = attempt == 0
                    receipt = {'outcome': 'rejected_before_generation' if confirmed else 'unknown', 'http_status': 429,
                               'error_code': redact(str(code))[:100], 'error_type': redact(str(error_type))[:100],
                               'error_message': redact(str(error.get('message', '')))[:2000],
                               'retryable': retryable, 'retry_after_seconds': retry_after,
                               'request_id': request_id, 'attempts': attempt + 1,
                               'latency_seconds': round(time.monotonic() - overall_started, 3)}
                    if confirmed:
                        receipt.update(input_tokens=0, cached_tokens=0, output_tokens=0, total_tokens=0,
                                       confirmed_no_generation=True, usage_source='local_rejection_accounting')
                    raise Failure(f"API rejected request (HTTP 429, {receipt['error_code']}): {receipt['error_message']}", unknown=not confirmed, receipt=receipt)
                raise Failure(f"API rejected request (HTTP {response.status})", unknown=True,
                              receipt={'outcome': 'unknown', 'attempts': 1,
                                       'http_status': response.status, 'request_id': request_id,
                                       'latency_seconds': round(time.monotonic() - overall_started, 3)})
            return finish_response(data, payload,
                                   latency_seconds=time.monotonic() - overall_started,
                                   attempts=1, request_id=request_id,
                                   organization=returned_org, project=returned_project)
        raise Failure("Retry limit exhausted")
