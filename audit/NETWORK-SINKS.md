# Network sinks — completed audit (Phase 0)

See `docs/AUDIT-FINDINGS.md` for full file:line evidence. This file
is the table-of-contents view: every network egress site in Hermes
0.18.2, classified.

## C1 — Nous Portal / NAS (PATCH)

| Site | Direction | Trigger |
|------|-----------|---------|
| `hermes_cli/dashboard_register.py:30-80` | POST `portal.nousresearch.com/api/oauth/self-hosted-client` | `hermes dashboard register` (explicit CLI) |
| `hermes_cli/diagnostics_upload.py:30-80` | POST `portal.nousresearch.com/api/diagnostics/upload-url` + PUT presigned S3 | `hermes debug share --nous` (explicit opt-in) |
| `hermes_cli/nous_billing.py:294-297` | POST `portal.nousresearch.com/api/billing/...` | `hermes billing` subcommands |
| `hermes_cli/gateway_enroll.py:130-150` | POST `{connector}/relay/enroll` (typically Nous-hosted connector) | `hermes gateway enroll` |
| `hermes_cli/nous_account.py:322-430` | GET/POST `portal.nousresearch.com/api/account/...` | `hermes account`, plus per-turn from agent loop |
| `agent/conversation_loop.py:171` | call → nous_account.py | On Nous inference failure (loop body) |
| `agent/conversation_loop.py:272` | call → nous_account.py + refresh client creds | On Nous inference failure (loop body) |
| `agent/prompt_builder.py:1712-1744` | imports + behavioral injection | Every turn with Nous-managed tools |

## C2 — Update check (PATCH)

| Site | Direction | Trigger |
|------|-----------|---------|
| `hermes_cli/banner.py:265-275` | GET `pypi.org/pypi/hermes-agent/json` | Welcome banner / TUI badge |
| `hermes_cli/banner.py:212-250` | `git fetch origin` on local checkout | Update check, shallow-clone aware |

## C3 — Windows-only (GATE)

| Site | Direction | Trigger |
|------|-----------|---------|
| `hermes_constants.py:367-385` | GET `nodejs.org/dist/latest-v{MAJOR}.x/` + zip | Windows, missing bundled node |

## C4 — Opt-in plugins (DEFAULT DENY)

| Site | Direction | Trigger |
|------|-----------|---------|
| `plugins/web/tavily/provider.py:59, :181` | POST `api.tavily.com/search` | Tavily plugin enabled |
| `plugins/web/xai/provider.py:257` | POST `api.x.ai/v1/...` | xAI plugin enabled |
| `cua-driver` (PostHog) | implicit when `cua_telemetry != false` | cua plugin enabled |

## C5 — Provider calls (ALLOW ON EXPLICIT CONFIG)

| Provider | URL | Default in Verity |
|----------|-----|-------------------|
| Ollama | `localhost:11434` (configurable) | ALLOWED |
| Anthropic | `api.anthropic.com` | Allowed only if user adds API key |
| OpenAI | `api.openai.com` | Allowed only if user adds API key |
| OpenRouter | `openrouter.ai` | Allowed only if user adds API key |
| MiniMax | `api.minimax.io` | Already configured (your default) |
| Nous inference | `inference-api.nousresearch.com` | DENIED — to use Nous, user must explicitly opt in and confirm |
| Tavily/xAI/etc. | various | DENIED — plugins excluded from default toolsets |

## C6 — Local / opt-in (ALLOW ON EXPLICIT CONFIG)

| Site | Direction | Notes |
|------|-----------|-------|
| `tui_gateway/server.py` | localhost WS | Local only, never outbound |
| `gateway/platforms/discord.py` | `discord.com/api/...` | Allowed if Discord platform enabled |
| `gateway/platforms/telegram.py` | `api.telegram.org` | Allowed if Telegram platform enabled |
| `gateway/platforms/*.py` | various | Each platform gated by its own enable flag |

## Confirmations

- `agent/credits_tracker.py`, `agent/model_metadata.py`: import `requests`/`urllib.parse` but make no network calls in the agent loop. Purely string/URL handling. ✓
- `agent/conversation_loop.py`: only 6 C1 hits, all related to the single `nous_account` surface. Clean otherwise. ✓
- `hermes_bootstrap.py`: clean. UTF-8 plumbing only. ✓
- `run_agent.py`: only constructs `httpx.Client` for provider traffic; no C1. ✓

## Verification approach (Phase 3+)

Per-site enforcement verification:
1. Apply all 10 patches from `patches/`.
2. Run `hermes --version` (no network expected).
3. Run a dry-run agent loop with Nous as the configured provider.
   Expected: no DNS to `portal.nousresearch.com`, no outbound POSTs.
4. `tcpdump -i any -w /tmp/verity-smoke.pcap` running alongside.
5. Verify pcap only contains traffic to `api.minimax.io` (or Ollama).
6. Repeat with `_heal_managed_node_windows` mocked to run on Linux:
   confirm it errors out, not downloads.
