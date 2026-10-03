# Native tool bridge

The helper manages model state; it never executes arbitrary model commands.
The surrounding Codex task executes the API agent's function calls through its
normal native tools, with the current task's permissions and user instructions.
This is the concrete tool boundary available in the desktop runtime: API
responses cannot directly call this task's MCP or native tool functions.

`pending` entries contain `call_id`, `name`, `arguments`, and execution state.
In coding-serve, acknowledge each call with a tool-start control before native
execution. Return a JSON array
`[{"call_id":"EXACT_ID","output":"ACTUAL_RESULT"}]` for every pending call.
Include errors/denials as outputs. Preserve ordering for dependent actions.
Never replay an already executed mutation. Check current filesystem state after
an interruption before returning its result; do not repeat an uncertain command.

| Function | Native execution |
|---|---|
| list_files(path) | Scoped `rg --files` or directory inventory; omit unrelated `.git` contents. |
| read_file(path) | Read the exact authorized source file; bound output without rewriting it. |
| write_file(path,content) | Apply exact supplied content with native file tools; no parent rewrite. |
| delete_file(path) | Delete the requested file using the native task's existing scope and authorization. |
| run_command(command,cwd) | Native `exec_command` in the supplied cwd, using the current permissions. Return exit code and bounded actual output. |
| inspect_diff(path) | Scoped `git diff` and untracked-file evidence; no commit/push implied. |

The task root is the default working directory, not an extra filesystem sandbox.
Absolute paths, sibling repositories, symlinks and ordinary files with names such
as credentials.py are passed to the native executor. Apply the same scope and
permission decisions that direct Codex would use, including existing approvals
for external actions. Do not create a second confirmation gate. Recheck paths and
complete commands before execution, and return exact relevant results to OpenAI.
The consumer must authorize source/tool context sent to OpenAI. Respect their
privacy and project policies; payloads and source are not automatically redacted. Keep transport authentication out of diagnostics
and user-facing reports. Normal full-access work proceeds without user prompts;
only genuinely missing authority or decisions require user input. Use shell-safe
quoting and the native task's normal deletion rules.

For needed capabilities outside these functions, supply them through an approved
native command or return an honest capability limitation. The API agent decides
the next action. Do not silently substitute a local/cheaper model or pretend a
browser/GUI check ran. User corrections can be provided as new task instructions
via the documented continuation; do not reset the response chain.
