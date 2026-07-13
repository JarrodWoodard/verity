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
├── patches/             — numbered .diff files applied against pinned Hermes ref
├── scripts/             — airgap.sh, audit-network.sh, audit-shell.sh (Phase 3+)
└── vendor/              — pinned Hermes ref (added in Phase 1)
```

## Guarantees (design goals)

1. Upstream Hermes updates can be merged cleanly. Patch series is
   auditable. Every conflict is a deliberate re-review.
2. Zero network egress without explicit permission. Three layers:
   source patches, Python-level netlock, OS-level network namespace.
3. Verity can develop itself. Its own system prompt and toolsets
   override Hermes' defaults. Hermes is the substrate; Verity is
   the authority.
