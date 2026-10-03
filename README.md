# Ultrafast Coding for Codex

A portable, explicitly invoked Codex skill that runs a full coding task through
OpenAI Responses with `gpt-6-astra`, the `ultrafast` service tier, high reasoning
by default, a persistent WebSocket, and `store:false`. Codex retains native tool
execution and authorization; the API agent proposes the work. Version 0.1.0.

**Bring your own OpenAI API key. Every consumer uses their own OpenAI account,
project, quota and billing.** API charges are separate from Codex subscriptions.
This repository contains no publisher credential, account/project routing,
proxy, hosted service, arbitrary endpoint setting or telemetry. Access to this
model/tier depends on your API account; mismatches stop without fallback.

## Ask Codex to install

Copy this into a Codex chat:

> Install the public Ultrafast Coding skill from https://github.com/rennavationstudios-bit/codex-ultrafast. Read its README and SKILL.md. Inspect the source, use the installer without overwriting any existing skill, create a Python 3.11+ local virtual environment, and install its pinned requirements. Run all offline tests and setup-check; do not make paid smoke calls. Ask whether I want to create an OpenAI API key in my own project or link my existing OPENAI_API_KEY. Guide me through supported OpenAI Developers plugin setup if available, otherwise the official dashboard and local secret entry. Never ask me to paste the key in chat, pass it in argv, save it in the repo, or use the publisher's account. I pay my own API usage. Record the nonsecret setup acknowledgment only after I explicitly confirm my own key and billing. Installation must not activate $ultrafast or change my selected Codex model.

## Manual installation

Clone this repository, then run from its root:

```text
python install.py --dry-run
python install.py
```

The default discovery location is `~/.agents/skills/ultrafast`. Use
`--dest /absolute/path/to/ultrafast` for a custom exact skill directory.
An existing destination makes installation fail without overwrite. The supported
`$skill-installer` can alternatively install this repository's `skills/ultrafast`.
`CODEX_HOME` controls runtime state only (default `~/.codex`).
Python must be 3.11 or newer. Create a virtual environment outside this repository,
for example `<CODEX_HOME>/tools/ultrafast-runtime`, then install
`~/.agents/skills/ultrafast/requirements.txt` with that environment's `python -m pip install -r`.
On Windows its Python is `Scripts/python.exe`; on macOS/Linux it is `bin/python`.
Use that Python for every runtime command. Restart Codex to discover the skill
if necessary. From the cloned repository, run `<runtime-python> run_tests.py`
after installing the dependencies so the SDK serialization checks also run.
No provider call is needed for installation or offline tests.

## Your own key and API billing

Create a key in **your own** project at [OpenAI API keys](https://platform.openai.com/api-keys),
or link an existing process `OPENAI_API_KEY`. The optional
[OpenAI Developers plugin](https://developers.openai.com/learn/developers-codex-plugin)
can guide supported create/link setup for your account. Review the
[official quickstart](https://developers.openai.com/api/docs/quickstart) for local environment setup.
Do not put the key in chat, command arguments, this repo, a task file or a transcript.
This helper never collects or stores it. Use your terminal or trusted local secret
manager; restart your launch environment if needed so Codex's child process sees it.
The runtime does not load dotenv files. If a plugin creates a local environment
file, follow its supported local launch/setup guidance to export OPENAI_API_KEY
to the child process without reading the secret into chat.
Never automate purchases, billing changes or account changes during installation.

```text
<runtime-python> <skill>/scripts/ultrafast.py setup-check
```

This is a **no-network** presence check, not authentication or access validation.
After you explicitly confirm that the key and API billing are your own:

```text
<runtime-python> <skill>/scripts/ultrafast.py setup-acknowledge --own-key-and-billing
```

The marker contains only consent/version, under Windows LocalAppData or
macOS/Linux XDG_CONFIG_HOME (default `~/.config`), outside the repository.
Deleting `codex-ultrafast/own-api-consent.json` revokes that local acknowledgment.
The key remains exclusively in your process environment. Runtime paid commands
fail before a provider call when this setup is incomplete. No free smoke call is
assumed or included.

## Use

Ask Codex: `Use $ultrafast to implement and verify this task. Budget: $5 total.`
You can explicitly override reasoning with low, medium, high, xhigh or max.
If you omit a dollar cap, the skill asks once and waits for your answer; unlimited
requires your explicit instruction. The local budget is a conservative token-cost
estimate, not an account-level spending guarantee; taxes and other services are
outside it. The dated pricing table expires after 30 days and must be verified
against current official pricing before refresh; stale estimates are never a bypass.

The same run and cap survive repairs. Confirmed no-generation transient failures
allow a bounded retry burst and later repaired resume. Unknown sent outcomes,
timeouts, crashes or uncertain tool mutations must be reconciled, never blindly
replayed. Returned model, service tier and reasoning effort are checked before
native tools execute. See [SKILL.md](skills/ultrafast/SKILL.md),
[operations](skills/ultrafast/references/operations.md) and
[tool bridge](skills/ultrafast/references/tool-bridge.md).

Source/tool/model transcripts are stored locally under `<CODEX_HOME>/ultrafast-runs`.
They may contain private project content. Keep them out of Git and release files;
`store:false` does not mean no local transcript or no provider processing.
The native parent must enforce your privacy, scope and existing authorization.
Do not invoke this route for no-cloud/private-only tasks.

## Verification and license

Offline unit tests mock provider transports and use temporary local state.
CI installs pinned requirements, then runs those tests on Windows, Linux and macOS
with socket networking blocked and no API credential. Without the optional SDK,
the two SDK serialization contract tests are skipped; install requirements to exercise it.
Live provider eligibility/billing is not proven by offline tests.
MIT licensed; copyright David Renna. No optional private Advisor dependency is included.
