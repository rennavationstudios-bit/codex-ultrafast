# Operations and accounting

Keep stdin open for coding-serve using the native executor's supported persistent
stdin mode. Some Windows native executors require `tty:true`; verify actual
platform behavior and reuse the returned session ID with write_stdin. Terminal
output may contain echo/ANSI wrapping; use coding-status for an exact JSON snapshot.

Use `$ultrafast` for full coding. This public package contains only coding mode.

## Runtime and request flow

Use Python >=3.11 and requirements.txt (openai[realtime]==3.24.0). Use the consumer-local virtual environment Python executable. Start one
`coding-serve --run-id ACTUAL_THREAD_UUID --task-file ABSOLUTE_JSON --explicit`
process. Keep stdin open through native exec/write_stdin and retain its session ID.
Exactly one native parent controls a run. The helper emits JSONL and executes no
model-selected tools.

WebSocket is the default; `--transport http` selects the compatibility fallback.
Every generation explicitly requests gpt-6-astra / ultrafast. New coding runs use
store:false. A matching connection-local parent allows new function_call_output
items and steering to be sent with previous_response_id. The full known transcript,
including opaque reasoning, tool results, settings, and ledger, is stored locally.
After a completed turn loses its socket, the next funded turn sends full known
context without a parent ID. This does not re-execute completed tools.

Before every capped generation, HTTP input_tokens counts full context. It cannot
assume access to store:false state on a different connection. The persistent
client can reuse this counting connection. Generation remains on the WebSocket.
Earlier chained input is still billed; transport savings are latency savings,
not free tokens. HTTP fallback sends full context for new store:false sessions.
Legacy store:true sessions without replay history require their retained HTTP
parent and cannot silently migrate to WebSocket.

## Parent controls and effort

High is the new-run default. Explicit human overrides accept low, medium, high,
xhigh, or max. Returned effort is verified before tools execute. This does not
change the native parent model/effort.

Send one JSON object per line:

| Control | Purpose |
|---|---|
| `{"type":"status"}` | Read durable status. |
| `{"type":"tool-start","call_id":"EXACT_ID"}` | Acknowledge before native execution. |
| `{"type":"next","results":[{"call_id":"EXACT_ID","output":"ACTUAL_RESULT"}],"steering":""}` | Return every pending result and optional correction. |
| `{"type":"effort","reasoning_effort":"medium"}` | Human override for next generation at an idle boundary. |
| `{"type":"budget","budget_usd":"15"}` | Human changes the TOTAL cap to $15. |
| `{"type":"budget","unlimited":true}` | Human explicitly removes cap. |
| `{"type":"resume","steering":""}` | Continue the known unsent queued request. |
| `{"type":"stop"}` | Close an idle process, preserving state. |

After completion, next with empty results and nonempty human steering continues
the same run. Short CLI alternatives remain: coding-status, coding-budget,
coding-resume, and `coding-effort --run-id UUID --reasoning-effort medium`.
Budget and effort controls make no provider call and never reset spending.
Only the human can authorize budget/effort overrides; model output cannot.

## Repair and recovery

Return actual code/test/tool errors to Astra so it can diagnose, repair, and
continue. Never invent results or repeat an uncertain mutation. The serve loop
bounds automatic retries to two retries per incoming control for confirmed no-generation
transient failures, with backoff and a fresh durable reservation for each send.
Rate limits, lost cached parents, connection lifetime, and proven pre-send setup
failure can qualify. After that burst, the native parent diagnoses and repairs
the cause, then may explicitly resume the same run under its existing cap.
There is no permanent retry lockout for a confirmed no-generation failure.
Successful generation resets the diagnostic consecutive retry count.
Quota/auth/configuration problems need their cause fixed; retries alone do not fix
them. A 5xx, disconnect, timeout, or crash after send may be paid and cannot be
replayed without authoritative reconciliation.

Read coding-status before recovery. OS process locks release on owner death;
leftover lock filenames do not block status/recovery. Atomic state replacement
allows status reads without taking the generation lock. A sent marker and its
reservation survive crashes. Changing cap, effort, transport, or process does
not resolve unknown/in_flight outcomes.

Tool-start acknowledgments survive crashes. If an action started but its result
is absent, inspect its actual effects and return the reconciled result. Saved
results are durably queued before the next generation so that crash recovery
does not run them again. A transient token-count failure is safe to retry because
generation has not started. Output-budget pauses require a human funding decision
when more funding is needed; partial function calls are never executed.

Sockets rotate while idle after 55 minutes, before the documented 60-minute limit.
Errors/disconnects invalidate cached response state. SDK retries/reconnect replay
are disabled. Receive has a deadline. Stop controls are processed while idle;
terminating during generation leaves its outcome and charge uncertain. Closing
a socket does not prove server cancellation or zero cost. No Realtime cancel
event or background-only REST cancellation is assumed.

The narrow coding-recover-rejection migration remains for coherent historical
first-request HTTP429 failures with no generation or prior spend. It requires
original task provenance and matching cap/root/effort. It cannot recover timeouts
or later ambiguous attempts. Never replace/reset state to force recovery.

## Spending and exact data

Keep the actual thread UUID across restart/compaction. Every run requires a human
cap or explicit unlimited. Do not create another run, bypass the meter, or let
model commands change funding. scripts/pricing.py is the shared integer-nanodollar
definition for coding ceilings. Full input is reserved at cache-write
rates; max_output_tokens derives from remaining dollars and includes reasoning.
Known usage settles reservations; unresolved usage holds them. A later success
cannot erase an earlier uncertain charge. Usage exceeding its reservation blocks
further generation pending reconciliation.

Verified December 2, 2026 against the [Ultrafast pricing table](https://developers.openai.com/api/docs/pricing?latest-pricing=ultrafast).
For up to 272,000 input tokens, input, cache reads, default 30-minute cache writes,
and output cost $60, $6, $75, and $300 per million tokens, respectively.
Above that threshold the rates are $120, $12, $150, and $450. Missing
cache-write details are conservatively priced as writes. Tables expire after
30 days. Refresh the dated table from the official pricing source before it expires;
verify every rate and threshold, update PRICE_DATE, and rerun offline budget tests.
Do not bypass freshness checks or silently assume old prices. Ambiguous retries are
disabled. A legacy multi-attempt receipt never claims complete usage.

This is a conservative local token-charge limit, not an account-level billing
control. It excludes taxes, other chats, paid native tool services and other API usage. Provider pricing/count changes can invalidate estimates.
Unlimited skips financial preflight but never permits uncertain generation replay.
Missing usage is unknown, not zero. Receipts expose actual identity, effort, tokens,
IDs, and model wall time, excluding native tool execution.

State under `$CODEX_HOME/ultrafast-runs` can contain exact source/tool/model content
and credentials authorized for OpenAI. Do not publish recovery state. Payloads
are not automatically redacted or blocked. Transport authentication remains in
memory/headers and is excluded from diagnostics. Only the process OPENAI_API_KEY is used. No credentials or billing accounts
are created by this helper. No-cloud/private-only material stays excluded.

One implicit lane suffices; stream_id multiplexing is unnecessary. generate:false
warmup is deferred: no measured benefit here and no established free billing.
setup-check is entirely offline and reports key presence only. Tests use mocked networking.

Sources checked October 3, 2026:
[Ultrafast](https://developers.openai.com/api/docs/guides/ultrafast-mode),
[WebSockets](https://developers.openai.com/api/docs/guides/websocket-mode),
[state](https://developers.openai.com/api/docs/guides/conversation-state),
[pricing](https://developers.openai.com/api/docs/pricing?latest-pricing=ultrafast),
[model](https://developers.openai.com/api/docs/models/gpt-6-astra),
[SDK](https://github.com/openai/openai-python).
