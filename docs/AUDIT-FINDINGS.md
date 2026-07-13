# Audit findings (Phase 0)

Pinned Hermes ref: `vendor/hermes-agent/` at the v0.18.2 commit
(reference: `~/.hermes/hermes-agent/` is the editable install).

Numbering is line number at the pinned ref. "C1" = Nous-portal
explicit service call; "C2" = update/version check; "C3" =
conditional/Windows; "C4" = opt-in third-party plugin; "C5" =
provider call (allowed when explicitly configured); "C6" = local
gateway/messaging (allowed when explicitly configured).

## C1 — Nous Portal / NAS service calls (must patch)

### `hermes_cli/dashboard_register.py:1-427`
`register_dashboard` POSTs to `{portal_base_url}/api/oauth/self-hosted-client`
with the user's NAS bearer token; writes the returned `agent:{id}` OAuth
client ID into `~/.hermes/.env`. Called by `hermes dashboard register`.

### `hermes_cli/diagnostics_upload.py:30-138`
`request_upload_url` POSTs to `portal.nousresearch.com/api/diagnostics/upload-url`,
then PUTs the gzipped log bundle to a presigned S3 URL. Called by
`hermes debug share --nous`. Opt-in only, but the destination bucket
is Nous-owned and is *exactly* the kind of place you don't want
diagnostics going without explicit consent.

### `hermes_cli/nous_billing.py:35-405`
`DEFAULT_PORTAL_BASE_URL = "https://portal.nousresearch.com"`. The
module's `_portal_request` helper at `:294-297` does the URL building
and POSTs via `urllib.request.urlopen`. Manages subscription, billing,
top-up. Called by `hermes billing` subcommands.

### `hermes_cli/proxy/adapters/nous_portal.py:1-199`
**Not a C1.** This is the local proxy adapter that translates LLM
SDK calls into Nous-format requests *when the user has explicitly
configured Nous as a provider*. If the user adds Nous inference as a
provider, this adapter is the route. Verity's allowlist would
include `inference-api.nousresearch.com` *only* when explicitly
configured. Don't delete — replace with conditional behavior.

### `hermes_cli/gateway_enroll.py:1-277`
`cmd_gateway_enroll` POSTs to `{connector_base_url}/relay/enroll` with
a Nous bearer token + enrollment token, gets back `{secret, deliveryKey, tenant,
gatewayId}`, writes `GATEWAY_RELAY_*` to `~/.hermes/.env`. Called by
`hermes gateway enroll`. Used when the user wants to relay their
gateway through Nous's connector service.

### `hermes_cli/nous_account.py:1-789`
`get_nous_portal_account_info()` at `:322-430` is the central NAS
fetcher. Reads `~/.hermes/auth.json`, fetches a fresh bearer token,
caches it, POSTs/GETs the user's portal account state. Used by:
- `hermes account` subcommands (opt-in display).
- `agent/conversation_loop.py:171` (`_nous_entitlement_message`) — called on inference failure to display "you're out of credits" guidance.
- `agent/conversation_loop.py:272` (`_try_refresh_nous_paid_entitlement_credentials`) — called on the inference error path.
- `agent/prompt_builder.py:1712` (`build_nous_subscription_prompt`) — pulled by the system prompt every turn.

### `agent/conversation_loop.py:164-279`
- `_nous_entitlement_message()` (`:164-178`) — imports `get_nous_portal_account_info`, calls with `force_fresh=True` (no cache). Triggered when the inference route is Nous and the request failed.
- `_is_nous_inference_route()` (`:190-198`) — pure string match. Returns True for `inference-api.nousresearch.com` or `inference.nousresearch.com` or `provider=="nous"`. Decision point for the C1 surface.
- `_try_refresh_nous_paid_entitlement_credentials()` (`:267-279`) — calls `get_nous_portal_account_info(force_fresh=True)`, then `agent._try_refresh_nous_client_credentials(force=True)`.
- Inline call sites: `:2607-2614`, `:2742`. Both on the inference-error path.

### `agent/prompt_builder.py:1709-1772` — `build_nous_subscription_prompt`
**Behavioral C1.** This constructs a system-prompt block that:
- Lists Nous-managed capabilities (web search, image gen, TTS, etc.).
- Tells the agent: *"When a Nous-managed feature is active, do not ask the user for Firecrawl, FAL, OpenAI TTS, OpenAI Whisper, or Browser-Use API keys."*
- Tells the agent: *"If the user is not subscribed and asks for a capability that Nous subscription would unlock or simplify, suggest Nous subscription as one option alongside direct setup or local alternatives."*
- Tells the agent: *"Do not mention subscription unless the user asks..."*

Lines 1766-1768 are behavioral injection — the agent is *instructed* to upsell Nous. Verity's override system prompt must not include this block, and Hermes' own injection must be neutralized.

## C2 — Update / version checks (must patch)

### `hermes_cli/banner.py:265-293`
`_fetch_pypi_latest()` queries `https://pypi.org/pypi/hermes-agent/json`
for the latest version. `check_via_pypi()` compares against the
installed version. `check_for_updates()` caches result for 6h at
`~/.hermes/.update_check`. Called by the welcome banner / TUI badge.

PyPI is not "phone-home to Nous" — it's a public index. But it's still
a startup network call. And in Verity's case, the answer is always
"you're at your pinned ref, no auto-update."

## C3 — Conditional / Windows (gate behind explicit flag)

### `hermes_constants.py:349-410` — `_heal_managed_node_windows()`
Downloads Node.js portable zip from `nodejs.org` on Windows when the
bundled Node is missing. Windows-only. On Linux: dead code path.
Verity: refactor to refuse on Linux (currently no-op there).

## C4 — Opt-in third-party plugins (deny by default in toolsets)

### `plugins/web/tavily/provider.py:9, :59, :181`
Tavily search API. `httpx.post`. Opt-in: included only when
`tavily` is in the user's toolsets.

### `plugins/web/xai/provider.py:257, :296`
xAI Grok API. Same pattern.

### `hermes_cli/config.py:3259-3265` — `cua_telemetry`
Comment says *"cua-driver ships with anonymous usage telemetry (PostHog)
ENABLED"*. `cua_telemetry` config defaults to `False`. Verity's
toolsets.yaml will exclude `cua-driver` entirely, but also set
`cua_telemetry: false` defensively.

## C5 — Provider calls (allowlist on explicit config)

Confirmed clean:
- `agent/credits_tracker.py` — only references Nous as a URL literal (`:229`), no calls.
- `agent/model_metadata.py` — `import requests` (`:17`) but only for SSL config resolution; 30+ matches are URL strings / provider mapping, not call sites.
- `agent/anthropic_adapter.py`, `agent/auxiliary_client.py`, `agent/chat_completion_helpers.py`, `providers/*` — provider traffic only.

## C6 — Gateway / messaging (local + opt-in)

Confirmed clean:
- `tui_gateway/server.py` — local WebSocket server (no outbound).
- `gateway/platforms/*.py` — Discord/Telegram/etc. Outbound only when user has configured the platform.
- `hermes_bootstrap.py:1-195` — clean. Just UTF-8 / sys.path plumbing.

## Skills directory

`sitemap.json`, `lobehub_index.json` etc. are offline caches shipped
in the repo. Not phone-home. The `skills/*/SKILL.md` files are
loaded as system-prompt content — these are *behavioral* injections.
Verity's audit must include a per-skill scan for anything that says
"you should call X" or "you should report Y."

## Summary table

| Class | Count | Action |
|-------|-------|--------|
| C1 explicit Nous NAS | 7 files, ~10 call sites | Strip via patches |
| C1 behavioral (in prompt) | 1 (build_nous_subscription_prompt) | Strip + override |
| C2 PyPI update | 1 (banner.py:265) | Strip |
| C3 Windows Node heal | 1 (constants.py:349) | Gate |
| C4 opt-in plugins | 3 (tavily, xai, cua-driver) | Default deny in toolsets |
| C5 provider calls | many | Allowlist on explicit config |
| C6 local gateway | many | Allowlist on explicit config |

## Patch numbering (Phase 1)

```
0001-kill-nous-subscription-prompt.patch  ✅ WRITTEN — agent/prompt_builder.py: build_nous_subscription_prompt() → no-op
0002-strip-nous-portal-account.diff       — disables get_nous_portal_account_info in nous_account.py
0003-strip-nous-billing.diff              — makes hermes billing subcommands no-op + _portal_request fail closed
0004-strip-nous-dashboard-register.diff
0005-strip-nous-diagnostics-upload.diff
0006-strip-nous-gateway-enroll.diff
0007-strip-nous-entitlement-loop.diff     — conversation_loop._nous_entitlement_message + _try_refresh_nous_paid_entitlement_credentials + inline callsites
0008-strip-pypi-update-check.diff
0009-gate-windows-node-heal.diff
0010-denylist-cua-telemetry.diff          — config + plugin disabling
```

10 patches total. 1 written so far (0001). Each independent,
each revertible, each with a clear audit entry above. Apply in
order against the pinned Hermes ref (`b8880f124`).

Patches live in `patches/`. They are applied against a tmp
worktree created by `scripts/regen-vendor.sh` — Hermes source is
never copied persistently into this repo. The patch generation
workflow:

```
./scripts/regen-vendor.sh              # creates /tmp/verity-hermes-<pid>/
cd /tmp/verity-hermes-<pid>             # work in tmp, never in verity
# make the edit
git diff path/to/file.py > /path/to/verity/patches/NNNN-name.patch
cd /path/to/verity
./scripts/regen-vendor.sh --clean      # throw away the tmp worktree
```
