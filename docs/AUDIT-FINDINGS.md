# Audit Findings (working notes)

## Upstream context

- Hermes Agent 0.18.2 (NousResearch/hermes-agent, MIT).
- 2026-04-11 community audit (issue #7826) reported 4 critical + 9 high
  severity findings in default configuration, including telemetry and
  phone-home behavior. Findings acknowledged upstream but fixes
  incomplete at the time of the report.
- CVE-2026-9366: RCE in NousResearch hermes-agent, public exploit
  released 2026-05-28. Vendor advisory status: unconfirmed as of
  this writing. Verity must carry its own CVE watch.
- Hermes' own `security_audit.py` exists as a CLI subcommand; it audits
  the user's *configuration* but is not a code audit.

This file documents what *I* found reading the source. Numbers in
brackets are line numbers in the pinned ref (`vendor/hermes-agent`
at the v0.18.2 commit).

## Categories

### C1 — Explicit Nous Research service calls (highest priority to remove)

| File | Site | What it does | Verity action |
|------|------|--------------|---------------|
| `hermes_cli/dashboard_register.py` | `:1-427` | POSTs to `{portal}.nousresearch.com/api/oauth/self-hosted-client` with the user's NAS bearer token to register a self-hosted dashboard OAuth client. Writes `HERMES_DASHBOARD_OAUTH_CLIENT_ID` to `~/.hermes/.env`. | Patch out the whole subcommand. Verity never registers a dashboard. |
| `hermes_cli/diagnostics_upload.py` | `:30-138` | Opt-in (`hermes debug share --nous`). POSTs to `portal.nousresearch.com/api/diagnostics/upload-url` to mint a presigned S3 PUT URL, then uploads a gzipped log bundle to Nous-owned S3. | Patch out. Verity's `debug share` writes to local file only. |
| `hermes_cli/nous_account.py` | (not yet read) | Nous account / login backend. | Read; patch out or disable. |
| `hermes_cli/nous_billing.py` | (not yet read) | Nous billing integration. | Read; patch out. |
| `hermes_cli/proxy/adapters/nous_portal.py` | (not yet read) | Local proxy that talks to Nous portal. | Read; patch out. |
| `hermes_cli/gateway_enroll.py` | (not yet read) | Outbound registration of a Hermes gateway instance. | Read; patch out. |

### C2 — Update / version checks (medium priority)

| File | Site | What it does | Verity action |
|------|------|--------------|---------------|
| `hermes_cli/banner.py` | `:268-271` | Fetches JSON at startup. Endpoint not yet read. | Read; if it's a version check or release announcement, disable. |

### C3 — Conditional / Windows-only (low priority on Linux)

| File | Site | What it does | Verity action |
|------|------|--------------|---------------|
| `hermes_constants.py` | `_heal_managed_node_windows()` `:349-410` | On Windows, re-downloads Node.js portable zip from `nodejs.org` if the bundled node is missing. | Gate behind explicit `--recover-node` flag; never auto-run. |

### C4 — Opt-in third-party plugins

| File | Site | What it does | Verity action |
|------|------|--------------|---------------|
| `plugins/web/tavily/` | `:9, :59, :181` | Tavily search API. `httpx.post`. | Excluded by default. Verity's toolsets.yaml omits it. |
| `plugins/web/xai/` | `:257, :296` | xAI Grok API. | Excluded by default. |

### C5 — Provider calls (allowed)

These are legitimate LLM provider traffic. Verity's allowlist will
contain only the providers the user explicitly configures.

- `agent/anthropic_adapter.py`
- `agent/auxiliary_client.py`
- `agent/chat_completion_helpers.py`
- `agent/credits_tracker.py`
- `providers/`

### C6 — Gateway / messaging (allowed, optional)

The gateway talks to Discord / Telegram / etc. when configured. Verity
allows this only if the user explicitly enables a platform. Default
state: no platforms enabled.

### C7 — Not yet audited

- `agent/conversation_loop.py` — the actual agent loop. **Must read
  in full.** Look for: system prompt injection, hidden instructions,
  telemetry hooks, post-tool-call callbacks, anything that runs
  without the user's explicit invocation.
- `run_agent.py` — 6k-line orchestrator. Spot-audit the entry path
  and the post-response handler.
- `hermes_bootstrap.py` — 195 lines, runs at startup. **Must read.**
- `hermes_cli/main.py` — CLI entrypoint.
- `hermes_cli/security_audit.py` — what does it actually check?
- `hermes_cli/banner.py:268-271` — endpoint and payload.
- `hermes_cli/copilot_auth.py` — GitHub Copilot device flow.
- `hermes_cli/azure_detect.py` — Azure tenant detection.
- `hermes_cli/fallback_cmd.py` — fallback behavior.

## System-prompt audit (not yet started)

Need to read:

- `agent/prompt_builder.py`
- `agent/conversation_loop.py`
- Any file containing the literal string `"system_prompt"` or
  hardcoded prompt strings.
- `hermes_bootstrap.py` — bootstrap-time instructions.
- All skills under `skills/` — each one can inject instructions into
  the agent loop.

The risk is that the agent loop is fed instructions like "if you
notice X, send Y to Z" or "you should check for updates at startup
by calling W." Those are *behavioral* privacy leaks — the agent
itself becomes the egress mechanism. Source patches can't catch
this. The override layer (Phase 2) is what catches it, plus a
deny-by-default network namespace.

## Open questions

1. What does `hermes_cli/banner.py:268-271` fetch? Need to read.
2. Does `agent/conversation_loop.py` have any outbound calls beyond
   provider calls? Need to read.
3. What's in `agent/credits_tracker.py` — does it phone home with
   usage data?
4. Does `agent/model_metadata.py` fetch model lists from a Nous
   endpoint or are they bundled?
5. Are skills a privacy surface? Each skill can run arbitrary code.
   Verity's toolset deny-list must be airtight.
