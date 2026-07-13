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
└── scripts/
    ├── PINNED-REF       — git SHA verity is pinned to
    └── regen-vendor.sh  — creates tmp worktree for patch generation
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

## Guarantees (design goals)

1. Upstream Hermes updates can be merged cleanly. Patch series is
   auditable. Every conflict is a deliberate re-review.
2. Zero network egress without explicit permission. Three layers:
   source patches, Python-level netlock, OS-level network namespace.
3. Verity can develop itself. Its own system prompt and toolsets
   override Hermes' defaults. Hermes is the substrate; Verity is
   the authority.
