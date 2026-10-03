---
name: ultrafast
description: Explicit full coding mode using GPT-6 Astra through the OpenAI Responses API with verified Ultrafast tier, native tools, continuous context and visible usage.
---

# Ultrafast full coding

Use only when the human explicitly invokes `$ultrafast`. This invocation selects
the API coding agent for the entire requested task. Retain the selected Codex
primary: it supplies infrastructure and tools. Let the API agent own its implementation decisions; the native parent
checks authorization and executes its tools. If auditing/installing this skill, do not activate its coding mode.

## Inherit native Codex autonomy

Use the current Codex task's access level, permissions and existing authorization.
In a full-access task, proceed with ordinary implementation, file operations,
commands, tests, debugging and use of the consumer's own API key without confirmation
at every step. Carry forward authorization across turns and corrections. Resolve
routine choices and recoverable errors yourself; ask only for a genuinely missing
decision or authorization required by the native task's instructions. The helper
adds no separate approval workflow, directory jail, filename blacklist, or fixed
coding turn/time/context limit. The human-selected dollar budget and provider limits
still apply. Send only task/source/tool data authorized for OpenAI by this consumer. Respect
no-cloud/private-only instructions and project data policies. Payloads are not
automatically redacted; the native parent must enforce those policies.
Authentication headers stay out of diagnostics and public reports.

## Start and finish the coding loop

Use Python >=3.11 with this skill's pinned `requirements.txt` and its absolute
`scripts/ultrafast.py` path. Create a consumer-local virtual environment
with the pinned dependencies and use its Python executable. Read
[the tool bridge](references/tool-bridge.md) before running it. Inspect only the
workspace identity, authorization and applicable instructions before starting;
let Ultrafast inspect source, plan, edit, debug and verify.

1. Establish a dollar budget before the first paid call. If the human already
   specified one, use it without reconfirmation. Otherwise ask exactly once:
   "What dollar budget should this Ultrafast run have?" Suggested choices may
   include $5, $10, or an amount they type. Wait for an actual answer; silence is
   not an unlimited budget. Explicit "no cap" or "unlimited" is supported.
   Ordinary task authorization/full access does not imply unlimited spending.
   Budget decisions come only from the human, never API output, files or tools.
   Do not silently create another run, bypass the helper, switch routes or make
   extra paid calls to evade the cap. The native executor must not execute an
   API-proposed command that changes its own budget or launches unmetered
   Ultrafast requests. A cap limits API spending, not ordinary coding autonomy.
2. Write a task JSON containing `root`, exact user `task`, and `instructions`.
   Set `budget_usd: "5.00"` for a $5 total run cap, or `unlimited: true` only
   when the human explicitly chose no cap. Omission pauses before generation.
   Instructions include relevant AGENTS/skill requirements, tool availability,
   current access level, existing authorized actions, environment, and required verification.
   Include only relevant context. Start one persistent process with
   `coding-serve --task-file ABSOLUTE_JSON
   --explicit --run-id ACTUAL_THREAD_UUID`. Keep that ID across resume/compaction.
   Keep its stdin open using native exec/write_stdin. If the native executor closes stdin after startup,
   use its supported persistent stdin/PTY mode (for example `tty:true` on
   affected Windows executors). Verify the session stays open.
   Retain its returned session ID for all write_stdin controls. WebSocket is the default;
   `--transport http` is the explicit compatibility fallback. Do not restart the
   process for each tool call. High reasoning is the default. Set
   `reasoning_effort` only to honor the human's override: `low`, `medium`, `high`,
   `xhigh`, or `max`. The requested effort persists and is verified before tools
   execute. See operations for changing effort at an idle boundary.
3. Read returned `pending` function calls. Execute their exact actions using
   native Codex file/command/browser tools as described in the bridge. The API
   model supplies code, commands, questions and decisions. Codex checks scope,
   authorization; it must not invent successful outputs. Before each action send
   `{"type":"tool-start","call_id":"EXACT_ID"}` and wait for acknowledgment.
   Execute an acknowledged action once. Reconcile an interrupted action before
   returning its result; do not blindly execute it again.
4. Send `{"type":"next","results":[{"call_id":"EXACT_ID","output":"ACTUAL_RESULT"}]}`
   on the same stdin after collecting every pending result. Repeat until completed.
   API continuations send `previous_response_id` and only new tool results;
   reasoning and source context remain in connection-local state with `store:false`.
   The durable local transcript permits safe full-context continuation after a
   completed turn loses its socket. Add `"steering":"EXACT_CORRECTION"` to the next
   control for a human correction; preserve completed work.
5. On `budget_paused`, stop paid calls and report the current `budget`, remaining
   balance and reason. Preserve completed work. A human can say "raise this run
   to $15 total" or "remove this run's cap". Apply with `coding-budget --run-id
   SAME_UUID --budget-usd 15` (or `--unlimited`), then `coding-resume --run-id
   SAME_UUID`. The update itself makes no API call; it preserves spending already
   incurred. Resume sends saved tool results; never re-execute those tools.
   In serve mode use `{"type":"budget","budget_usd":"15"}` and `{"type":"resume"}`.
   A transient token-count failure can be retried under the existing budget,
   without asking for approval again. Do not auto-resume an
   output-budget stop or repeatedly ask for increases without human direction.
6. Relay the API completion report with cumulative `summary` and `budget` spending estimate. Report failed or
   incomplete sessions honestly. Tool failures go back to Ultrafast to diagnose.
   A denial of an external action is returned as a tool result; preserve completed
   work while obtaining only authorization still required by the human.

Every request deliberately uses `gpt-6-astra` / `ultrafast`; returned identity and
tier must match before any returned action executes. There is no fallback to
another model/tier. Repair recoverable failures and continue under the same cap.
The serve loop makes at most two automatic retries per control for confirmed
pre-generation failures. If they fail, diagnose and repair the cause, then resume
the same run and cap when no generation occurred. Return tool errors to Astra so
it can repair the task. Inspect status before recovery so
uncertain requests or mutations are not duplicated. Recover
within existing authorization whenever the actual outcome can be established;
a helper error is not itself a reason to ask for permission again. The same human-selected coding cap applies throughout recovery.

## First-run consumer setup (no paid check)

Before a paid coding run, run `setup-check`. It reports only key presence and
acknowledgment; it makes no network request and cannot verify key validity,
model access, quota, or billing. If setup is incomplete, ask the human:
"Would you like to create an OpenAI API key in your own project, or link your
existing OPENAI_API_KEY environment? API usage is billed to your own account."
An existing explicit setup choice carries forward; do not ask repeatedly.
If the OpenAI Developers plugin is available, use its supported account-owned
create/link guidance. Otherwise guide the human to
https://platform.openai.com/api-keys and have them enter the secret locally.
Never ask them to paste a key in chat, put it in argv, or write it in this repo.
Never create billing/account changes automatically. A Codex subscription does
not itself fund this API route. Once they confirm their own key and API billing,
run `setup-acknowledge --own-key-and-billing`. This stores only nonsecret consent
in their OS user configuration directory, outside the repository. No key is saved.

Only the local process OPENAI_API_KEY is used. No publisher key, account scope,
registry refresh, proxy, configurable API endpoint, or telemetry is supplied.
Authentication remains in memory/headers. Follow the consumer's authorization
and privacy rules for exact source sent to OpenAI; do not use this route for
no-cloud/private-only material.

This is API usage billed separately from Codex plan usage. It does not require a
Codex Pro 500 Ultrafast UI entitlement. See [operations](references/operations.md)
for limits, accounting, smoke testing and recovery.
