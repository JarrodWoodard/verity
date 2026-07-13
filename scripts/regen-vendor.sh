#!/usr/bin/env bash
# verity regen-vendor — set up an isolated worktree of Hermes at the pinned ref.
#
# This creates /tmp/verity-hermes-<pid>/ as a temporary worktree of the
# Hermes source. You make your edit there, `git diff` it, write the
# patch into verity/patches/, then run `verity regen-vendor --clean`
# to throw away the tmp worktree. The pinned Hermes at
# ~/.hermes/hermes-agent/ is NEVER modified.
#
# Usage:
#   verity regen-vendor            # create tmp worktree, print its path
#   verity regen-vendor --clean    # remove the tmp worktree
#   verity regen-vendor --shell    # drop into a bash shell in the worktree
#
# Pin ref is read from scripts/PINNED-REF.

set -euo pipefail

VERITY_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PIN_FILE="$VERITY_ROOT/scripts/PINNED-REF"
HERMES_SRC="${HERMES_SRC:-$HOME/.hermes/hermes-agent}"
WORKTREE_PARENT="${TMPDIR:-/tmp}"

if [[ ! -f "$PIN_FILE" ]]; then
    echo "✗ Missing $PIN_FILE" >&2
    exit 1
fi

PINNED_REF="$(cat "$PIN_FILE" | tr -d '[:space:]')"

case "${1:-}" in
    --clean)
        # Find and remove any verity-hermes-* worktrees under TMPDIR
        find "$WORKTREE_PARENT" -maxdepth 1 -name "verity-hermes-*" -type d 2>/dev/null \
            | while read -r d; do
                echo "✗ Removing $d"
                rm -rf "$d"
            done
        echo "✓ Cleaned"
        exit 0
        ;;
    --shell)
        WT="$(find "$WORKTREE_PARENT" -maxdepth 1 -name "verity-hermes-*" -type d 2>/dev/null | head -1)"
        if [[ -z "$WT" ]]; then
            echo "✗ No active worktree. Run: verity regen-vendor" >&2
            exit 1
        fi
        cd "$WT"
        exec bash
        ;;
esac

# Default action: create or reuse a tmp worktree.

if [[ ! -d "$HERMES_SRC/.git" ]]; then
    echo "✗ Hermes source not found at $HERMES_SRC" >&2
    exit 1
fi

# Check for an existing worktree before creating a new one
EXISTING="$(find "$WORKTREE_PARENT" -maxdepth 1 -name "verity-hermes-*" -type d 2>/dev/null | head -1)"
if [[ -n "$EXISTING" ]]; then
    echo "→ Reusing existing worktree at $EXISTING"
    WT="$EXISTING"
else
    WT="$WORKTREE_PARENT/verity-hermes-$$"
    echo "→ Creating tmp worktree at $WT"
    echo "→ Pinned ref: $PINNED_REF"
    git -C "$HERMES_SRC" worktree add "$WT" "$PINNED_REF" 2>&1
fi
echo
echo "Workflow:"
echo "  cd $WT"
echo "  # edit files, then:"
echo "  git diff path/to/file.py > $VERITY_ROOT/patches/NNNN-name.patch"
echo "  cd $VERITY_ROOT"
echo "  verity regen-vendor --clean"
echo
echo "(export VERITY_WT=$WT)"
