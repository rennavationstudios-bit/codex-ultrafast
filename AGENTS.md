# Public Ultrafast skill repository

This repository distributes a local Codex skill, not a hosted service. Preserve consumer-owned OPENAI_API_KEY authentication, fixed official OpenAI endpoints, no telemetry, no publisher account routing, and no automatic paid setup checks. Never include credentials, local transcripts, account IDs, real task IDs or user recovery state in a release.

Install with `python install.py --dry-run`, then `python install.py`. The installer refuses overwrite. See README.md for dependency setup and consumer-owned billing acknowledgment. Installation does not activate `$ultrafast`.

Run offline tests with `python run_tests.py`. Preserve high default/human effort overrides, persistent WebSocket/store:false, native parent tool authority, same-run budget/recovery invariants, and unknown-outcome guards.
