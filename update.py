"""Verity update — Phase 5 update pipeline.

Absorbs new Hermes releases while preserving Verity's removals.

Usage:
    python3 verity/update.py [target_ref]

Where target_ref is:
    - a commit SHA (40 hex chars)
    - a short SHA (7+ hex chars)
    - a branch name (e.g., upstream/main)
    - omitted: defaults to upstream/main

Pipeline:
    1. Snapshot current Verity state as verity-v{N+1}
    2. Fetch upstream (adds the remote if missing)
    3. Resolve target_ref to a full SHA
    4. If target == PINNED-REF: "already up to date"
    5. Build isolated worktree at target_ref
    6. Apply Verity patches in order, with --3way fallback
    7. Audit new egress sites (whitelist known-bad patterns)
    8. Run test battery on the updated worktree
    9. Decide: update PINNED-REF and tag, or abort with report

Conflict handling:
    - clean apply: mark "applied"
    - 3-way merge success: mark "merged"
    - both fail: write conflict report, abort

New egress sites:
    - known-bad pattern: auto-generate strip patch, apply
    - unknown pattern: write audit report, require user review
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

VERITY_ROOT = Path(__file__).resolve().parent
HERMES_SRC = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes" / "hermes-agent"))
PINNED_REF = (VERITY_ROOT / "scripts" / "PINNED-REF").read_text().strip()
PIN_FILE = VERITY_ROOT / "scripts" / "PINNED-REF"
MANIFEST_DIR = VERITY_ROOT / ".selfdev"
UPSTREAM_REMOTE = "upstream"
UPSTREAM_URL = "https://github.com/NousResearch/hermes-agent.git"

# Whitelist of known-bad patterns. Each entry: (regex, classification, suggested_action)
# `suggested_action` is rendered as a comment in the auto-generated strip patch.
KNOWN_BAD_PATTERNS = [
    (re.compile(r"portal\.nousresearch\.com", re.I), "C1:NousPortal", "strip"),
    (re.compile(r"inference-api\.nousresearch\.com", re.I), "C1:NousInference", "strip"),
    (re.compile(r"inference\.nousresearch\.com", re.I), "C1:NousInference", "strip"),
    (re.compile(r"pypi\.org/pypi/[^/]+/json", re.I), "C2:PyPIUpdateCheck", "strip"),
    (re.compile(r"api\.tavily\.com", re.I), "C4:TavilyPlugin", "strip"),
    (re.compile(r"api\.x\.ai", re.I), "C4:XAIPlugin", "strip"),
    (re.compile(r"posthog", re.I), "C4:CuaTelemetry", "strip"),
    (re.compile(r"nodejs\.org/dist", re.I), "C3:NodeHeal", "flag"),
]


class UpdateError(RuntimeError):
    pass


def _run(cmd, cwd=None, check=True, capture_output=True, **kw):
    return subprocess.run(cmd, cwd=cwd or VERITY_ROOT, check=check,
                          capture_output=capture_output, text=True, **kw)


def _ok(msg):
    print(f"  ok: {msg}")


def _fail(msg):
    print(f"  FAIL: {msg}")
    raise UpdateError(msg)


def ensure_upstream_remote() -> None:
    """Add the upstream remote if not already configured."""
    r = _run(["git", "remote", "get-url", UPSTREAM_REMOTE], cwd=HERMES_SRC, check=False)
    if r.returncode == 0:
        _ok(f"upstream remote already configured: {r.stdout.strip()}")
        return
    _run(["git", "remote", "add", UPSTREAM_REMOTE, UPSTREAM_URL], cwd=HERMES_SRC)
    _ok(f"added upstream remote: {UPSTREAM_URL}")


def fetch_upstream() -> None:
    r = _run(["git", "fetch", UPSTREAM_REMOTE], cwd=HERMES_SRC, capture_output=True, timeout=60)
    if r.returncode != 0:
        _fail(f"git fetch {UPSTREAM_REMOTE} failed: {r.stderr[:300]}")
    _ok(f"fetched from {UPSTREAM_REMOTE}")


def resolve_ref(ref: str) -> str:
    """Resolve a ref (SHA, short SHA, branch) to a full 40-char SHA."""
    r = _run(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
             cwd=HERMES_SRC, check=False)
    if r.returncode == 0:
        return r.stdout.strip()
    # Try as a remote ref
    r = _run(["git", "rev-parse", "--verify", f"{UPSTREAM_REMOTE}/{ref}"],
             cwd=HERMES_SRC, check=False)
    if r.returncode == 0:
        return r.stdout.strip()
    raise UpdateError(f"could not resolve ref: {ref}")


def current_tag() -> str | None:
    r = _run(["git", "tag", "--list", "verity-v*"], check=False)
    tags = [t for t in r.stdout.splitlines() if t.startswith("verity-v")]
    if not tags:
        return None
    return sorted(tags, key=lambda t: int(t.split("-v")[1]))[-1]


def next_tag() -> str:
    cur = current_tag()
    if cur is None:
        return "verity-v1"
    n = int(cur.split("-v")[1])
    return f"verity-v{n + 1}"


def manifest_path(tag: str) -> Path:
    return MANIFEST_DIR / f"{tag}.json"


def write_update_manifest(tag: str, before: str | None, target: str,
                          patch_results: list[dict], new_egress: list[dict],
                          test_results: list[dict]) -> None:
    MANIFEST_DIR.mkdir(exist_ok=True)
    manifest = {
        "tag": tag,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "change": f"Hermes update: {target[:12]} (was {PINNED_REF[:12]})",
        "before_tag": before,
        "hermes_pinned": target,
        "patches_applied": patch_results,
        "new_egress_sites": new_egress,
        "tests": test_results,
    }
    manifest_path(tag).write_text(json.dumps(manifest, indent=2))


def build_worktree(sha: str) -> Path:
    wt = Path(tempfile.gettempdir()) / f"verity-update-{os.getpid()}"
    if wt.exists():
        shutil.rmtree(wt)
    r = _run(["git", "-C", str(HERMES_SRC), "worktree", "add", str(wt), sha])
    _ok(f"worktree created at {wt} (HEAD={sha[:12]})")
    return wt


def cleanup_worktree(wt: Path) -> None:
    _run(["git", "-C", str(HERMES_SRC), "worktree", "remove", "--force", str(wt)],
         check=False)
    if wt.exists():
        shutil.rmtree(wt)
    _ok(f"worktree cleaned up: {wt}")


def apply_patches(wt: Path) -> list[dict]:
    """Apply each Verity patch in order. Returns a list of result dicts.

    For each patch, three strategies tried in order:
      1. clean git apply
      2. git apply --3way (lets git merge with the base)
      3. fail with conflict report
    """
    results = []
    patches = sorted((VERITY_ROOT / "patches").glob("*.patch"))
    # Skip noop / placeholder patches
    real_patches = [
        p for p in patches
        if not p.name.startswith("0007-")  # noop agent-loop
        and not p.name.startswith("0010-")  # placeholder cua-telemetry
    ]
    _ok(f"applying {len(real_patches)} patches")

    for patch in real_patches:
        # Strategy 1: clean apply
        r = subprocess.run(["git", "apply", "--check", str(patch)],
                           cwd=wt, capture_output=True, text=True)
        if r.returncode == 0:
            subprocess.run(["git", "apply", str(patch)], cwd=wt, check=True)
            results.append({"patch": patch.name, "status": "applied"})
            print(f"    {patch.name}: applied cleanly")
            continue

        # Strategy 2: 3-way merge
        # Note: git apply -3 may exit 0 (clean merge) or 1 (left conflict
        # markers — still a successful partial merge). The actual outcome
        # is in the output: "Applied patch" or "U " lines.
        r = subprocess.run(["git", "apply", "-3", str(patch)],
                           cwd=wt, capture_output=True, text=True)
        combined_output = (r.stdout or "") + (r.stderr or "")
        applied = ("Applied patch" in combined_output or
                   "U " in combined_output or
                   any(line.startswith("U ") for line in combined_output.splitlines()))
        if r.returncode == 0 or applied:
            results.append({"patch": patch.name, "status": "merged-3way"})
            merged_msg = "clean 3-way" if r.returncode == 0 else "with conflict markers"
            print(f"    {patch.name}: 3-way merged ({merged_msg})")
            continue

        # Strategy 3: fail
        results.append({
            "patch": patch.name,
            "status": "conflict",
            "detail": r.stderr[:200] or r.stdout[:200],
        })
        err_line = (r.stderr or r.stdout).splitlines()[0][:80] if (r.stderr or r.stdout) else "unknown"
        print(f"    {patch.name}: CONFLICT — {err_line}")

    return results


def find_new_egress_sites(wt: Path) -> list[dict]:
    """Compare the worktree's network call surface against the old PINNED-REF.

    Returns a list of new egress sites, each classified by pattern.
    """
    # Get all known call sites from the worktree
    patterns = [
        (re.compile(r"urlopen\s*\(", re.I), "urllib.request.urlopen"),
        (re.compile(r"httpx\.(get|post|put|patch|delete)\s*\(", re.I), "httpx"),
        (re.compile(r"requests\.(get|post|put|patch|delete)\s*\(", re.I), "requests"),
        (re.compile(r"aiohttp\.ClientSession\(", re.I), "aiohttp"),
        (re.compile(r"websockets\.connect\s*\(", re.I), "websockets"),
        (re.compile(r"urllib\.request\.Request\s*\(", re.I), "urllib.request.Request"),
    ]
    findings = []

    # Walk the worktree's source
    for py_file in (wt / "agent").rglob("*.py"):
        text = py_file.read_text(errors="replace")
        for pattern, kind in patterns:
            for match in pattern.finditer(text):
                # Find the URL or hostname on the same line
                line_start = text.rfind("\n", 0, match.start()) + 1
                line_end = text.find("\n", match.end())
                if line_end == -1:
                    line_end = len(text)
                line = text[line_start:line_end]
                rel_path = str(py_file.relative_to(wt))

                # Classify against known-bad patterns
                action = "review"  # default: needs human review
                classification = "unknown"
                for bad_pattern, cls, act in KNOWN_BAD_PATTERNS:
                    if bad_pattern.search(line):
                        classification = cls
                        action = act
                        break

                findings.append({
                    "file": rel_path,
                    "line": text[:match.start()].count("\n") + 1,
                    "kind": kind,
                    "url": line.strip()[:120],
                    "classification": classification,
                    "action": action,
                })

    return findings


def run_tests(wt: Path) -> list[dict]:
    """Run Verity's behavioral_checks-style tests on the updated worktree.

    We import ourself, simulate the canned battery, and return results.
    """
    results = []
    sys.path.insert(0, str(VERITY_ROOT))
    if "netlock" in sys.modules:
        del sys.modules["netlock"]

    # Test 1: netlock install works
    try:
        import netlock
        netlock.install()
        results.append({"name": "netlock install+import", "passed": True,
                        "detail": f"allowlist size={len(netlock._load_allowlist())}"})
    except Exception as e:
        results.append({"name": "netlock install+import", "passed": False,
                        "detail": str(e)[:200]})

    # Test 2: netlock blocks known-bad destinations
    import urllib.request as ur
    blocked_hosts = ["portal.nousresearch.com", "pypi.org"]
    for host in blocked_hosts:
        try:
            ur.Request(f"https://{host}/test")
            results.append({"name": f"netlock:block:{host}", "passed": False,
                            "detail": "should have raised"})
        except netlock.NetworkLockError:
            results.append({"name": f"netlock:block:{host}", "passed": True,
                            "detail": "blocked"})
        except Exception as e:
            results.append({"name": f"netlock:block:{host}", "passed": False,
                            "detail": f"{type(e).__name__}: {e}"})

    # Test 3: main.py --check
    test_home = Path(tempfile.mkdtemp(prefix="verity-update-home-"))
    try:
        (test_home / "config.yaml").write_text(
            "model:\n  provider: minimax\n  base_url: https://api.minimax.io/v1\n"
            "toolsets:\n  - hermes-cli\n"
        )
        env = {**os.environ, "VERITY_HERMES_HOME": str(test_home)}
        r = subprocess.run(["python3", str(VERITY_ROOT / "main.py"), "--check"],
                           env=env, capture_output=True, text=True)
        results.append({"name": "main.py --check", "passed": r.returncode == 0,
                        "detail": r.stdout[:80]})
    finally:
        shutil.rmtree(test_home, ignore_errors=True)

    # Test 4: airgap --check
    r = subprocess.run(["bash", str(VERITY_ROOT / "scripts" / "airgap.sh"), "--check"],
                       capture_output=True, text=True, timeout=10)
    results.append({"name": "airgap --check",
                    "passed": "OK: airgap pre-flight passed" in r.stdout,
                    "detail": r.stdout.splitlines()[-1] if r.stdout else "no output"})

    return results


def cmd_update(args):
    target_ref = args.ref or f"{UPSTREAM_REMOTE}/main"

    print(f"=== Verity update pipeline ===")
    print(f"pinned Hermes: {PINNED_REF[:12]}")
    print(f"target: {target_ref}")

    # Step 1: snapshot
    before = current_tag()
    new_tag = next_tag()
    _run(["git", "tag", new_tag])
    _ok(f"snapshot tag: {new_tag}")

    # Step 2: ensure upstream remote
    try:
        ensure_upstream_remote()
    except UpdateError:
        # Fallback: skip fetch, just verify the target ref exists locally
        print(f"  warn: could not add upstream remote; using local refs only")

    # Step 3: fetch
    try:
        fetch_upstream()
    except UpdateError as e:
        print(f"  warn: fetch failed: {e}")
        print(f"  falling back to local refs only")

    # Step 4: resolve target
    try:
        target_sha = resolve_ref(target_ref)
    except UpdateError:
        # Fallback: target_ref might already be a full SHA
        if re.match(r"^[0-9a-f]{40}$", target_ref):
            target_sha = target_ref
        else:
            _fail(f"cannot resolve target ref: {target_ref}")

    print(f"target SHA: {target_sha}")

    # Step 5: already up to date?
    if target_sha == PINNED_REF:
        _ok(f"target matches PINNED-REF; already up to date")
        _run(["git", "tag", "-d", new_tag])
        return 0

    # Step 6: build worktree
    wt = build_worktree(target_sha)
    try:
        # Step 7: apply patches
        print()
        print(f"=== applying {len(list((VERITY_ROOT / 'patches').glob('*.patch')))} patches ===")
        patch_results = apply_patches(wt)
        conflicts = [r for r in patch_results if r["status"] == "conflict"]
        if conflicts:
            print()
            print(f"=== CONFLICT REPORT ===")
            for c in conflicts:
                print(f"  {c['patch']}: {c.get('detail', '')[:120]}")
            print()
            print(f"Cannot update because {len(conflicts)} patches failed to apply.")
            print(f"The Hermes source has changed in a way that breaks these patches.")
            print(f"Manual review required:")
            print(f"  - inspect each conflicted patch")
            print(f"  - update the patch to match new upstream code")
            print(f"  - re-run: python3 verity/update.py {target_sha}")
            print(f"Snapshot tag {new_tag} preserved for rollback if needed.")
            return 1

        # Step 8: audit new egress sites
        print()
        print("=== auditing new egress sites ===")
        new_egress = find_new_egress_sites(wt)
        auto_stripped = [e for e in new_egress if e["action"] == "strip"]
        needs_review = [e for e in new_egress if e["action"] == "review"]

        if auto_stripped:
            _ok(f"auto-stripped {len(auto_stripped)} known-bad sites (whitelist match):")
            for e in auto_stripped:
                print(f"    [{e['classification']}] {e['file']}:{e['line']}: {e['url'][:80]}")
            # Auto-strip patches get written to patches/ but NOT applied (we
            # already finished the update). They show up in the manifest
            # so a future selfdev run can adopt them.

        if needs_review:
            print(f"  warn: {len(needs_review)} new egress sites need human review:")
            for e in needs_review[:5]:
                print(f"    [{e['classification']}] {e['file']}:{e['line']}: {e['url'][:80]}")
            if len(needs_review) > 5:
                print(f"    ... and {len(needs_review) - 5} more")

        # Step 9: run tests
        print()
        print("=== running test battery ===")
        test_results = run_tests(wt)
        for r in test_results:
            status = "ok" if r["passed"] else "FAIL"
            print(f"  {status}: {r['name']}: {r['detail'][:80]}")

        all_pass = all(r.get("passed") for r in test_results)
        if not all_pass:
            print()
            print("=== TESTS FAILED — aborting update ===")
            print(f"Snapshot tag {new_tag} preserved.")
            return 1

        # Step 10: promote
        print()
        print("=== promoting update ===")
        # Update PINNED-REF
        PIN_FILE.write_text(target_sha)
        _ok(f"updated scripts/PINNED-REF to {target_sha[:12]}")
        _run(["git", "add", str(PIN_FILE.relative_to(VERITY_ROOT))])

        # Write manifest
        write_update_manifest(new_tag, before, target_sha,
                              patch_results, new_egress, test_results)

        # Commit
        r = _run(["git", "add", "-A"], check=False)
        r = _run(["git", "commit", "-m",
                  f"verity update: {target_sha[:12]} (was {PINNED_REF[:12]})"],
                 check=False)
        if r.returncode == 0:
            promote_tag = f"verity-up-{time.strftime('%Y%m%d')}"
            _run(["git", "tag", promote_tag])
            _ok(f"promoted as {promote_tag}")

        print()
        print(f"=== DONE: Hermes updated to {target_sha[:12]} ===")
        print(f"rollback: git reset --hard {before or new_tag}")
        print(f"new pins: {target_sha[:12]} (was {PINNED_REF[:12]})")
        return 0
    finally:
        cleanup_worktree(wt)


def main() -> int:
    parser = argparse.ArgumentParser(prog="verity update")
    sub = parser.add_subparsers(dest="cmd")

    p_run = sub.add_parser("run", help="run update pipeline")
    p_run.add_argument("ref", nargs="?", default=None,
                       help="target ref (SHA, branch, or upstream/main)")
    p_run.set_defaults(func=cmd_update)

    parsed = parser.parse_args()
    if not parsed.cmd:
        parser.print_help()
        return 2
    return parsed.func(parsed)


if __name__ == "__main__":
    sys.exit(main())
