# ADR-004 — Untrusted code runs in an executor worker with no secrets

**Status:** Proposed · 2026-12-17

## Context
`create_tool` writes a Python module and imports it; `run_shell`, `git_clone`, `git_commit_push` and the
generated-tool loader (`extensions/agent_tools.py`) all run inside the process that holds `BITUNIX_SECRET_KEY`
and `LLM_API_KEY` in `os.environ`. The model chooses those tool calls. A prompt injection or a buggy generated
tool is therefore a path to key exfiltration and unauthorised orders.

## Decision
- Move all model-authored and shell/git execution into an `executor` service.
- The executor holds **no** long-lived secrets; it receives a short-lived, single-purpose capability token per job.
- Jobs are submitted over a small protocol (`submit`, `status`, `cancel`) with CPU/memory/time limits and an
  egress allowlist that does not include the exchange host.
- Custom tools are registered in the core as **descriptors** (name, schema, code hash); execution happens only
  in the worker. The core image does not import `extensions`.
- `run_shell`/`git_*`/`create_tool` require the `exec` scope, which is never granted to the default API token or
  the OpenAI-compatible endpoint.

## Consequences
**Easier:** a prompt-injected model cannot reach keys or the exchange from generated code; the blast radius of a
runaway job is one container; the boundary is a build-time property (the core image simply does not contain the
code).
**Harder:** a second deployable and a job protocol; custom tools have higher latency and must be stateless.
**Rejected:** in-process execution with a "trusted" flag (the flag is set by the model's caller); a full
microVM per tool call (overkill at this scale — revisit if the job protocol is abused).
