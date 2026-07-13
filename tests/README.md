# Verity tests

This directory holds canned test batteries that `verity/selfdev.py`
runs during T1 (behavioral checks). The orchestrator picks the right
test based on the change type detected from the change description.

## Layout

```
tests/
├── patches/         — tests for changes that add/modify Hermes patches
├── netlock/         — tests for netlock.py changes
├── prompts/         — tests for system prompt changes
├── config/          — tests for verity/*.yaml changes
└── README.md        — this file
```

## Test authoring

Each test directory contains Python files that, when run, print a JSON
line on stdout: `{"passed": bool, "detail": str}`.

The test runner is `verity/selfdev.py::agent_test`. It runs the
file at `$VERITY_ROOT/.selfdev/agent-test.py` if present, after the
canned tests. If canned tests skip (missing deps) and no agent test
exists, the candidate is rejected.

## Conventions

- Tests must skip (return `passed: null`) when prerequisites are
  missing rather than fail.
- Tests must be deterministic. No random data, no time-dependent
  assertions.
- Tests must complete within 60 seconds (the orchestrator's timeout).
- Tests must not write to disk outside `$VERITY_ROOT/.selfdev/`.

## Current batteries

The orchestrator's built-in canned tests cover:

- `canned netlock:*` — 4 tests verifying blocked destinations raise
  NetworkLockError on urlopen, Request construction, and socket.connect
- `canned prompt:*` — 1 test verifying VERITY_SYSTEM_PROMPT env var
  prepends to the agent's stable prompt tier
- `canned patch:*` — basic netlock battery

These can be expanded by adding more `canned <class>:<test>` entries
to the `behavioral_checks` function in `verity/selfdev.py`.

## Adding a new canned test

For each test type, edit `verity/selfdev.py`'s `behavioral_checks`
function. Add a new entry to the appropriate branch's test list:

```python
results.append({
    "name": "canned <class>:<test>",
    "passed": <bool or None for skip>,
    "detail": <str>,
})
```

The agent may also generate its own tests via `.selfdev/agent-test.py`
when no canned test fits the change.
