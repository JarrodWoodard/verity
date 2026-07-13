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

## Patch numbering (Phase 1) — ACTUAL STATE

```
0001-kill-nous-subscription-prompt.patch       ✅  prompt_builder.py behavioral injection -> no-op
0002-disable-nous-account-fetch.patch          ✅  nous_account.py:563 _fetch_nous_account_info -> {}
0003-disable-nous-billing-request.patch        ✅  nous_billing.py:266 _request -> BillingError raise
0004-disable-dashboard-register.patch          ✅  dashboard_register.py:93 _register_self_hosted_client -> RuntimeError
0005-disable-diagnostics-upload.patch          ✅  diagnostics_upload.py request_upload_url -> RuntimeError
0006-disable-gateway-enroll.patch              ✅  gateway_enroll.py _post_enroll -> RuntimeError
0007-noop-agent-loop-entitlement-blocked.patch ✅  NO-OP — agent-loop Nous calls blocked transitively by patch 0002
0008-disable-pypi-update-check.patch           ✅  banner.py:265 _fetch_pypi_latest -> None
0009-gate-windows-node-heal.patch              ✅  constants.py:349 _heal_managed_node_windows -> no-op (gated behind VERITY_RECOVER_NODE=1)
0010-denylist-cua-telemetry.patch              ⚠️  PLACEHOLDER — defaults already False upstream; defense lives in Phase 2 toolsets.yaml
```

10 patches total. 8 are real source patches, 1 is a documented
no-op (0007), 1 is a placeholder explaining why no source change
is needed yet (0010). All apply cleanly to the pinned Hermes ref
(`b8880f124`). All runtime-verified where applicable.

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

### Verification standard applied to each patch

For every patch 0001-0009:

1. `git apply --check` against a pristine tree at the pinned ref
   exits 0.
2. After apply, the affected function still has the right
   signature so callers don't break.
3. The function body is what the patch says it is — confirmed by
   AST parse (`type(node.body[-1]).__name__` matches expectation).
4. Runtime tripwire test: replace `urllib.request.urlopen` with a
   tripwire that records any calls, invoke the patched function,
   assert zero recorded calls.

### Patch 0007 rationale

The conversation_loop.py agent-loop C1 surface reaches Nous Portal
through `get_nous_portal_account_info()` in nous_account.py, whose
network egress `_fetch_nous_account_info` is disabled by patch
0002. Therefore the agent loop's phone-home is already blocked at
the source. No additional conversation_loop.py patch is needed.

Defense-in-depth happens at Phase 2 (toolsets.yaml omits Nous) and
Phase 3 (network namespace blocks inference-api.nousresearch.com).

### Patch 0010 rationale

cua-driver's `cua_telemetry` default is already `False` upstream
(see `hermes_cli/config.py:3259-3265`). If a future Hermes release
flips that default, the defense is:

  1. Phase 2 toolsets.yaml omits `cua-driver` from default toolsets.
  2. The toolset deny-list is enforced at hermes startup.

This is more robust than patching config.py (which upstream could
restructure). Patch 0010 remains as a placeholder so the audit
numbering stays stable.

### Patch 0011 rationale

`agent/system_prompt.py` is where the agent's stable prompt tier is
assembled. Verity adds a 9-line block that reads `VERITY_SYSTEM_PROMPT`
from the environment and prepends it to `stable_parts` ahead of
SOUL.md and DEFAULT_AGENT_IDENTITY. Verity's `main.py` sets this env
var to the contents of `verity/system_prompt.md` before launching
Hermes, so Verity's identity takes precedence over upstream defaults.

The patch is the smallest possible integration point — it doesn't
modify any of the existing prompt-building logic, just adds one
injection. Fully revertible with `git apply -R`.

## Phase 2 — Override layer

```
verity/
├── system_prompt.md       — Verity's identity, capabilities, constraints (prepended to agent prompt)
├── toolsets.yaml          — default-deny list + allowed messaging platforms
├── providers.yaml         — provider allowlist + network allowlist
├── main.py                — entrypoint; validates config before launching Hermes
└── patches/
    └── 0011-verity-system-prompt-hook.patch  — Hermes reads VERITY_SYSTEM_PROMPT env var, prepends to stable tier
```

### Verification

- **Patch 0011:** apply-check exits 0; runtime test confirms
  `VERITY_SYSTEM_PROMPT` is prepended to the stable tier ahead of
  SOUL.md and DEFAULT_AGENT_IDENTITY; without the env var, no
  injection; whitespace-only treated as not-set.
- **main.py --check:**
  - Valid config (provider=minimax, base_url=api.minimax.io) → exit 0
  - Denied provider (nous) → exit 1, 3 violations reported
  - Bad base_url (evil.example.com) → exit 1, 1 violation reported
  - Excluded toolset (hermes-nous-portal) → exit 1, 1 violation reported
- **main.py audit providers / audit toolsets:** shows current config.

### What Phase 2 catches that patches alone don't

- **Behavioral leaks that future Hermes releases might introduce.**
  If patch 0001 is somehow reverted or bypassed, Verity's prompt
  (which is prepended *first*) tells the agent to refuse any
  Nous-related upsell anyway.
- **Toolset re-introduction.** If a future Hermes release enables
  `hermes-cua` by default, the toolset deny-list refuses to start.
- **Provider drift.** If a user accidentally switches to a denied
  provider, the entrypoint refuses to launch.

## Phase 3 — Network namespace + Python netlock

Two independent layers:

```
verity/netlock.py        — Python-level egress filter (Layer 2)
scripts/airgap.sh        — OS-level network namespace + iptables (Layer 3)
```

### verity/netlock.py

Monkeypatches at install() time:
- `urllib.request.urlopen` and `urllib.request.Request`
- `httpx.get`, `httpx.post`, `httpx.Client.send`
- `requests.get/post/put/patch/delete/head`, `requests.Session.send`
- `aiohttp.ClientSession._request`
- `websockets.connect`
- `socket.socket.connect` (lowest-level belt-and-suspenders)

Allowlist comes from `verity/providers.yaml` `network_allowlist:`,
with pre-resolution: every hostname is resolved at install() time
and the resulting IPs are added to the in-memory allowlist. This
handles the case where urlopen does its own DNS first and passes
an IP literal.

Verified behaviors (7/7 tests pass):
- `urlopen("https://portal.nousresearch.com/...")` → NetworkLockError
- `urlopen("https://api.minimax.io/v1/models")` → reaches network (allowed)
- `urlopen("http://127.0.0.1:11434/...")` → allowed (localhost)
- `socket.connect(("portal.nousresearch.com", 443))` → NetworkLockError
- `socket.connect(("127.0.0.1", 80))` → allowed
- `Request("https://portal.nousresearch.com/...")` → NetworkLockError at construction
- `socket.connect(("10.0.0.1", 80))` → allowed (RFC1918 private)

### scripts/airgap.sh

Pre-flight checks:
- `unshare`, `iptables` or `nft` available
- Detect privilege model (root vs user namespace)
- Pre-resolve all allowlisted domains to IPs
- Print summary of allowlisted IPs

Modes:
- `--check`: validate config, don't launch
- `--allow HOST`: append a domain to providers.yaml
- default: `unshare -n` into a new namespace, apply iptables/nft
  rules (drop everything except allowlisted IPs + loopback),
  set `VERITY_SYSTEM_PROMPT` and `VERITY_NETLOCK=1`, exec main.py.

### Privilege requirements for Layer 3

Verified during this turn:
- The namespace can be created without root (via `unshare -U -n --map-root-user`)
- BUT: netfilter modules cannot be loaded from inside an unprivileged
  user namespace. iptables/nft will fail with "RULE_APPEND failed".
- For full Layer 3 enforcement, run `sudo scripts/airgap.sh` (or as root).

The script detects this and produces a clear warning:
```
warn: running without root. OS-level firewall rules inside the netns
      require CAP_NET_ADMIN and will likely fail. Verity's Python
      netlock (verity/netlock.py) still enforces the allowlist at
      the Python level. For full Layer 3 enforcement, run as root
      or use sudo.
```

This is honest: Layer 3 (OS firewall) is conditional on root.
Layer 2 (Python netlock) is unconditional and runs regardless.
Layer 1 (source patches) is unconditional.

### What Phase 3 catches that Layers 1+2 don't

- **Subprocess-spawned tools** that bypass Python entirely (e.g. a
  Hermes plugin that shells out to `curl` or invokes a native
  HTTP library via ctypes).
- **Native extensions** that make socket calls directly.
- **Defense in depth:** even if netlock has a bug, the OS firewall
  holds. Even if both have bugs, the source patches hold.

### Tested but not yet deployable

The user-namespace iptables failure on this kernel is documented.
To get full Layer 3, run `sudo scripts/airgap.sh` or as root.
Layer 2 works in all conditions.
