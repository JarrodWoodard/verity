# Verity

A privacy-hardened, self-developing fork of
[NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent).

See `docs/PLAN.md` for the full plan, `docs/AUDIT-FINDINGS.md` for
what we've found so far, and `audit/NETWORK-SINKS.md` for every
network egress site.

## Status

Phase 0 (audit) in progress. No source changes yet.

## Layout

```
verity/
├── README.md            — this file
├── docs/
│   ├── PLAN.md          — overall plan, phases, risk register
│   └── AUDIT-FINDINGS.md — code-level audit notes
├── audit/
│   └── NETWORK-SINKS.md — every network egress site, classified
├── patches/             — numbered .patch files applied against pinned Hermes ref
├── scripts/
│   ├── PINNED-REF       — git SHA verity is pinned to
│   └── regen-vendor.sh  — creates tmp worktree for patch generation
├── system_prompt.md     — Verity's identity block (prepended to agent prompt)
├── toolsets.yaml        — default-deny toolset list
├── providers.yaml       — provider + network allowlist
└── main.py              — entrypoint; validates config, then launches Hermes
```

## How patches are generated

We never store a persistent copy of Hermes in this repo. To generate
or update a patch:

```bash
./scripts/regen-vendor.sh           # creates /tmp/verity-hermes-<pid>/
cd /tmp/verity-hermes-<pid>          # work in tmp, not verity
# make your edit
git diff path/to/file.py > /path/to/verity/patches/NNNN-name.patch
cd /path/to/verity
./scripts/regen-vendor.sh --clean   # throw away the tmp worktree
```

The pinned Hermes at `~/.hermes/hermes-agent/` is **never modified**.
The tmp worktree is isolated and disposable.

## How to run

`verity/main.py` is the entrypoint. It validates the user's Hermes
config against Verity's allowlists and refuses to launch if there's
a violation.

```bash
# Check current config without launching
python3 verity/main.py --check

# Launch Hermes CLI through Verity (sets VERITY_SYSTEM_PROMPT,
# validates provider/base_url/toolsets)
python3 verity/main.py

# Launch with self-development harness (Phase 4)
python3 verity/main.py selfdev

# Inspect current provider/toolset configuration
python3 verity/main.py audit providers
python3 verity/main.py audit toolsets

# Add a domain to the network allowlist (explicit opt-in)
python3 verity/main.py allow api.example.com
```

The privacy guarantee is enforced at three independent layers:

1. **Source patches** (`verity/patches/`) strip C1/C2/C3/C4 sites.
2. **Override layer** (`verity/system_prompt.md` + `verity/main.py`)
   replaces the agent's identity and refuses to launch on
   misconfiguration.
3. **Network namespace** (Phase 3, `scripts/airgap.sh`) blocks any
   outbound connection not on `verity/providers.yaml` `network_allowlist`.

## Guarantees (design goals)

1. Upstream Hermes updates can be merged cleanly. Patch series is
   auditable. Every conflict is a deliberate re-review.
2. Zero network egress without explicit permission. Three layers:
   source patches, Python-level netlock, OS-level network namespace.
3. Verity can develop itself. Its own system prompt and toolsets
   override Hermes' defaults. Hermes is the substrate; Verity is
   the authority.
