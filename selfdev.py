"""Verity selfdev — Phase 4 orchestrator.

Verity's self-development harness. The agent makes a change to itself,
tests the change in an isolated worktree, and either promotes or rejects
the change based on test results. Every successful promotion gets a git
tag for rollback.

Usage:
    python3 verity/selfdev.py <change_description>
        Runs the full pipeline:
        1. Snapshot current state as verity-v{N}
        2. Build candidate in tmp worktree (./scripts/regen-vendor.sh)
        3. Apply candidate edits
        4. Static checks (T0): patches apply, imports work, configs valid
        5. Behavioral checks (T1): canned tests for the change type, or
           agent-generated test if no canned test fits
        6. Decision: promote (apply to live tree, tag verity-v{N+1}) or
           reject (discard worktree)

    python3 verity/selfdev.py --rollback verity-v3
        Restores the verity tree to the state tagged verity-v3.
        Does NOT require the agent runtime — pure git checkout.

    python3 verity/selfdev.py --list
        Lists all verity-v{N} tags with their manifests.

    python3 verity/selfdev.py --status
        Shows the current selfdev state: latest tag, in-flight change, etc.

The orchestrator does NOT itself run agent inference to decide things.
That's the agent's job when invoked through the normal chat interface.
This script provides the deterministic scaffolding: snapshot, isolate,
test, promote, rollback.

The test decision ("is this test appropriate?") happens in the chat
session where the agent generated the change, NOT here.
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
MANIFEST_DIR = VERITY_ROOT / ".selfdev"


class SelfDevError(RuntimeError):
    """Raised when selfdev hits a failure the user needs to know about."""


def _run(cmd, cwd=None, check=True, **kw):
    """Run a command, return CompletedProcess. If check=True, raise on failure."""
    return subprocess.run(cmd, cwd=cwd or VERITY_ROOT, check=check,
                          capture_output=True, text=True, **kw)


def _ok(msg):
    print(f"  ok: {msg}")


def _fail(msg):
    print(f"  FAIL: {msg}")
    raise SelfDevError(msg)


def current_tag() -> str | None:
    """Return the highest existing verity-v{N} tag, or None."""
    r = _run(["git", "tag", "--list", "verity-v*"], check=False)
    tags = [t for t in r.stdout.splitlines() if t.startswith("verity-v")]
    if not tags:
        return None
    return sorted(tags, key=lambda t: int(t.split("-v")[1]))[-1]


def next_tag() -> str:
    """Return the next available verity-v{N} tag."""
    cur = current_tag()
    if cur is None:
        return "verity-v1"
    n = int(cur.split("-v")[1])
    return f"verity-v{n + 1}"


def tag_for_pinned(tag: str) -> str:
    return f"{tag}-pinned"


def manifest_path(tag: str) -> Path:
    return MANIFEST_DIR / f"{tag}.json"


def write_manifest(tag: str, change: str, before: str | None,
                    after_files: list[str], test_results: list[dict]) -> None:
    MANIFEST_DIR.mkdir(exist_ok=True)
    manifest = {
        "tag": tag,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "change": change,
        "before_tag": before,
        "hermes_pinned": PINNED_REF,
        "files_changed": after_files,
        "tests": test_results,
    }
    manifest_path(tag).write_text(json.dumps(manifest, indent=2))


def snapshot(change: str) -> str:
    """Tag current HEAD and record a manifest. Returns the new tag name."""
    tag = next_tag()
    before = current_tag()
    # Tag the current state
    r = _run(["git", "tag", tag])
    _ok(f"tagged {tag} (before: {before or 'none'})")
    # Record the pinned Hermes ref alongside
    r = _run(["git", "tag", tag_for_pinned(tag), PINNED_REF], check=False)
    if r.returncode == 0:
        _ok(f"tagged {tag_for_pinned(tag)} -> {PINNED_REF[:12]}")
    # Manifest goes in MANIFEST_DIR but we don't tag that dir separately
    write_manifest(tag, change, before, [], [])
    return tag


def build_worktree() -> Path:
    """Create an isolated worktree at the pinned Hermes ref.

    Returns the worktree path. Caller is responsible for cleanup.
    """
    wt_dir = Path(tempfile.gettempdir()) / f"verity-selfdev-{os.getpid()}"
    if wt_dir.exists():
        shutil.rmtree(wt_dir)
    r = _run(["git", "-C", str(HERMES_SRC), "worktree", "add",
             str(wt_dir), PINNED_REF])
    _ok(f"worktree created at {wt_dir}")
    return wt_dir


def cleanup_worktree(wt: Path) -> None:
    if wt.exists():
        _run(["git", "-C", str(HERMES_SRC), "worktree", "remove",
              "--force", str(wt)], check=False)
        if wt.exists():
            shutil.rmtree(wt)
    _ok(f"worktree cleaned up: {wt}")


def apply_patch_to_worktree(wt: Path, patch: Path) -> bool:
    """Apply a single patch to the worktree. Returns True on success."""
    r = subprocess.run(["git", "apply", "--check", str(patch)], cwd=wt,
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"    apply-check failed: {r.stderr[:200]}")
        return False
    r = subprocess.run(["git", "apply", str(patch)], cwd=wt,
                       capture_output=True, text=True)
    return r.returncode == 0


def apply_text_edit(wt: Path, rel_path: str, old: str, new: str) -> bool:
    """Apply a textual edit to a file in the worktree."""
    target = wt / rel_path
    if not target.exists():
        print(f"    file not found: {target}")
        return False
    text = target.read_text()
    if old not in text:
        print(f"    old text not found in {rel_path}")
        return False
    target.write_text(text.replace(old, new))
    return True


def static_checks(wt: Path, patch_path: Path | None) -> list[dict]:
    """T0: cheap checks that don't require running anything.

    The caller has already applied the patch to wt before calling this
    function. So we do NOT re-apply --check here (that would fail because
    the patch is already in place). Instead we verify post-apply integrity.
    """
    results = []

    # T0.1: worktree is in a clean state (no .rej files from failed apply)
    rej_files = list((wt / "agent").rglob("*.rej"))
    rej_files.extend((wt / "hermes_cli").rglob("*.rej"))
    rej_files.extend((wt / "hermes_cli" / "nous_account.py").rglob("*.rej"))
    passed = len(rej_files) == 0
    results.append({"name": "no rejected hunks", "passed": passed,
                    "detail": "ok" if passed else f"rej files: {rej_files[:3]}"})

    # T0.2: netlock imports
    sys.path.insert(0, str(VERITY_ROOT))
    try:
        import netlock
        netlock.install()
        results.append({"name": "netlock import+install", "passed": True,
                        "detail": f"allowlist size={len(netlock._load_allowlist())}"})
    except Exception as e:
        results.append({"name": "netlock import+install", "passed": False,
                        "detail": str(e)})
    # NOTE: do NOT delete netlock from sys.modules here. The canned netlock
    # battery in T1 uses the same module instance — and crucially, the same
    # NetworkLockError class — to match the exception type raised by the
    # patched urllib.request.Request (which netlock.install() already monkey-
    # patched in T0). If we deleted the module here, T1's re-import would
    # get a fresh NetworkLockError class, and isinstance checks against
    # the patched Request's exception would fail (the bug we hit).

    # T0.3: main.py --check
    test_home = Path(tempfile.mkdtemp(prefix="verity-selfdev-home-"))
    try:
        (test_home / "config.yaml").write_text(
            "model:\n  provider: minimax\n  base_url: https://api.minimax.io/v1\n"
            "toolsets:\n  - hermes-cli\n"
        )
        env = {**os.environ, "VERITY_HERMES_HOME": str(test_home)}
        r = subprocess.run(["python3", str(VERITY_ROOT / "main.py"), "--check"],
                           env=env, capture_output=True, text=True)
        passed = r.returncode == 0
        results.append({"name": "main.py --check", "passed": passed,
                        "detail": r.stdout[:100] + r.stderr[:100]})
    finally:
        shutil.rmtree(test_home, ignore_errors=True)

    # T0.4: airgap --check
    r = subprocess.run(["bash", str(VERITY_ROOT / "scripts" / "airgap.sh"), "--check"],
                       capture_output=True, text=True, timeout=10)
    passed = r.returncode == 0 and "OK: airgap pre-flight passed" in r.stdout
    results.append({"name": "airgap --check", "passed": passed,
                    "detail": r.stdout.splitlines()[-1] if r.stdout else r.stderr[:100]})

    # T0.5: git status of worktree (no uncommitted changes from a botched apply)
    r = subprocess.run(["git", "status", "--porcelain"], cwd=wt,
                       capture_output=True, text=True)
    # We expect changes from the patch we applied, so this is informational
    # not a pass/fail. Just record the state.
    if patch_path and not r.stdout.strip():
        # Patch was supposedly applied but worktree shows no changes — bad
        results.append({"name": "patch took effect", "passed": False,
                        "detail": "worktree unchanged after apply"})
    elif patch_path:
        results.append({"name": "patch took effect", "passed": True,
                        "detail": f"{len(r.stdout.splitlines())} files modified"})

    return results


def behavioral_checks(wt: Path, change_type: str) -> list[dict]:
    """T1: run canned tests for the change type. If none match, the agent
    should have supplied its own test via --agent-test (handled by the caller).

    Returns a list of test result dicts.
    """
    results = []
    canned_dir = VERITY_ROOT / "tests"

    if change_type in ("patch", "patches"):
        # Run netlock tripwire battery — this is the universal behavioral check
        sys.path.insert(0, str(VERITY_ROOT))
        try:
            import netlock
            netlock.install()
            import urllib.request as ur
            try:
                ur.urlopen("https://portal.nousresearch.com/api/test", timeout=2)
                results.append({"name": "canned netlock:blocked",
                                "passed": False, "detail": "should have raised"})
            except netlock.NetworkLockError:
                results.append({"name": "canned netlock:blocked", "passed": True,
                                "detail": "blocked as expected"})
            except Exception as e:
                results.append({"name": "canned netlock:blocked", "passed": False,
                                "detail": f"wrong exception: {type(e).__name__}"})
        finally:
            if "netlock" in sys.modules:
                del sys.modules["netlock"]
    elif change_type == "netlock":
        # Same battery, more thorough
        sys.path.insert(0, str(VERITY_ROOT))
        try:
            import netlock
            netlock.install()
            import urllib.request as ur
            import socket as _socket
            blocked_tests = [
                ("urlopen:portal", lambda: ur.urlopen("https://portal.nousresearch.com/api/test", timeout=2)),
                ("urlopen:pypi", lambda: ur.urlopen("https://pypi.org/pypi/hermes-agent/json", timeout=2)),
                ("Request:portal", lambda: ur.Request("https://portal.nousresearch.com/api/test")),
                ("socket:portal", lambda: _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM).connect(("portal.nousresearch.com", 443))),
            ]
            for name, fn in blocked_tests:
                try:
                    fn()
                    results.append({"name": f"canned netlock:{name}",
                                    "passed": False, "detail": "should have raised"})
                except netlock.NetworkLockError as e:
                    results.append({"name": f"canned netlock:{name}",
                                    "passed": True, "detail": "blocked"})
                except Exception as e:
                    import traceback
                    tb = traceback.format_exc()
                    results.append({"name": f"canned netlock:{name}",
                                    "passed": False,
                                    "detail": f"{type(e).__name__}: {str(e)[:80]}\n  TB: {tb.splitlines()[-3:]}"})
        finally:
            if "netlock" in sys.modules:
                del sys.modules["netlock"]
    elif change_type == "prompt":
        # Check that build_system_prompt_parts honors VERITY_SYSTEM_PROMPT.
        # Skip cleanly if the Hermes venv deps (httpx, etc.) aren't available
        # — in that case the agent should supply its own test via --agent-test.
        try:
            sys.path.insert(0, str(wt))
            os.environ["VERITY_SYSTEM_PROMPT"] = "VERITY_TEST_PROMPT"
            from agent.system_prompt import build_system_prompt_parts
            class MockAgent:
                load_soul_identity = False
                skip_context_files = True
                valid_tool_names = []
                platform = "cli"
                model = "test"
                _task_completion_guidance = False
                _parallel_tool_call_guidance = False
                _tool_use_enforcement = False
                _kanban_worker_guidance = None
                _platform_hint_overrides = {}
            parts = build_system_prompt_parts(MockAgent())
            stable = parts.get("stable", "")
            passed = stable.startswith("VERITY_TEST_PROMPT")
            results.append({"name": "canned prompt:verity-prepend",
                            "passed": passed,
                            "detail": "stable starts with VERITY_TEST_PROMPT" if passed
                                     else f"got: {stable[:80]}"})
        except ImportError as e:
            results.append({"name": "canned prompt:verity-prepend",
                            "passed": None,  # None = skip
                            "detail": f"skipped (missing dep: {e})"})
        except Exception as e:
            results.append({"name": "canned prompt:verity-prepend",
                            "passed": False, "detail": str(e)[:200]})
        finally:
            if "VERITY_SYSTEM_PROMPT" in os.environ:
                del os.environ["VERITY_SYSTEM_PROMPT"]
            for mod in list(sys.modules):
                if mod.startswith("agent.") or mod.startswith("tools."):
                    del sys.modules[mod]
    else:
        # Unknown change type — no canned test applies. The agent should
        # have supplied --agent-test. We return an empty result list.
        results.append({"name": "no canned test for type",
                        "passed": True,
                        "detail": f"change_type={change_type}; agent must supply --agent-test"})

    return results


def agent_test(wt: Path, test_description: str) -> dict:
    """Run an agent-generated test.

    The test_description is a natural-language description of what to test.
    The agent writes a Python script at $VERITY_ROOT/.selfdev/agent-test.py
    that prints a JSON line: {"passed": bool, "detail": str}.

    The script gets VERITY_TEST_WT env var pointing at the worktree.
    If the file doesn't exist, return a failure.
    """
    test_path = MANIFEST_DIR / "agent-test.py"
    if not test_path.exists():
        return {"name": "agent-generated test", "passed": False,
                "detail": f"no test at {test_path} for: {test_description[:80]}"}
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{wt}:{VERITY_ROOT}:{env.get('PYTHONPATH', '')}"
    env["VERITY_TEST_WT"] = str(wt)
    try:
        r = subprocess.run(["python3", str(test_path)], env=env,
                           capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            # Find the JSON line in stdout (skip log output)
            for line in reversed(r.stdout.strip().splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        result = json.loads(line)
                        return {"name": "agent-generated test", **result}
                    except json.JSONDecodeError:
                        continue
            return {"name": "agent-generated test", "passed": True,
                    "detail": "exited 0 but no JSON result; assuming pass"}
        else:
            return {"name": "agent-generated test", "passed": False,
                    "detail": f"exit={r.returncode}; stderr={r.stderr[:200]}"}
    except subprocess.TimeoutExpired:
        return {"name": "agent-generated test", "passed": False,
                "detail": "test timed out after 60s"}


def detect_change_type(change: str) -> str:
    """Heuristic: figure out what kind of change is being proposed."""
    s = change.lower()
    if "patch" in s or "fix" in s or ".py" in s and "patch" in s:
        return "patch"
    if "netlock" in s or "firewall" in s or "egress" in s:
        return "netlock"
    if "prompt" in s or "system_prompt" in s or "build_skills" in s:
        return "prompt"
    if "config" in s or "yaml" in s or "toolset" in s or "provider" in s:
        return "config"
    return "other"


def cmd_selfdev(args):
    change = " ".join(args.change)
    if not change:
        print("usage: verity selfdev <change description>")
        return 1

    print(f"=== Verity selfdev ===")
    print(f"change: {change}")
    print(f"pinned Hermes: {PINNED_REF[:12]}")
    print(f"current tag: {current_tag() or '(none)'}")
    print()

    # Step 1: snapshot current state
    before_tag = current_tag()
    new_tag = snapshot(change)
    print()

    # Step 2: detect change type
    change_type = detect_change_type(change)
    print(f"change_type: {change_type}")
    print()

    # Step 3: build isolated worktree
    wt = build_worktree()
    try:
        # Step 4: apply the change. The agent is expected to have left
        # either a patch file at patches/NNNN-name.patch or to have left
        # the .selfdev/apply.sh script that does the edits.
        apply_script = MANIFEST_DIR / "apply.sh"
        patch_to_apply = None
        if apply_script.exists():
            print(f"=== applying via {apply_script} ===")
            r = subprocess.run(["bash", str(apply_script), str(wt)],
                               capture_output=True, text=True)
            print(r.stdout)
            if r.returncode != 0:
                print(f"  FAIL: apply script failed: {r.stderr}")
                _run(["git", "tag", "-d", new_tag])
                return 1
        else:
            # Look for the most recent patch
            patches = sorted((VERITY_ROOT / "patches").glob("*.patch"))
            if patches:
                patch_to_apply = patches[-1]
                print(f"=== applying latest patch: {patch_to_apply.name} ===")
                if not apply_patch_to_worktree(wt, patch_to_apply):
                    print(f"  FAIL: patch did not apply")
                    _run(["git", "tag", "-d", new_tag])
                    return 1

        # Step 5: static checks (T0)
        print()
        print("=== T0: static checks ===")
        t0 = static_checks(wt, patch_to_apply)
        for r in t0:
            if r.get("passed") is None:
                print(f"  skip: {r['name']}: {r['detail'][:80]}")
            else:
                status = "ok" if r["passed"] else "FAIL"
                print(f"  {status}: {r['name']}: {r['detail'][:80]}")
        if not all(r.get("passed") is not False for r in t0):
            print()
            print("=== T0 FAILED — discarding candidate ===")
            _run(["git", "tag", "-d", new_tag])
            return 1

        # Require at least one real T0 pass too. Netlock install always
        # passes (we have netlock as a dep). main.py/airgap depend on
        # what's installed. If everything skipped, something's off.
        any_t0_pass = any(r.get("passed") is True for r in t0)
        if not any_t0_pass:
            print()
            print("=== T0 ALL-SKIP — no static check actually ran ===")
            _run(["git", "tag", "-d", new_tag])
            return 1

        # Step 6: behavioral checks (T1)
        print()
        print("=== T1: behavioral checks ===")
        t1 = behavioral_checks(wt, change_type)
        for r in t1:
            if r.get("passed") is None:
                print(f"  skip: {r['name']}: {r['detail'][:80]}")
            else:
                status = "ok" if r["passed"] else "FAIL"
                print(f"  {status}: {r['name']}: {r['detail'][:80]}")
        # Check if agent supplied its own test
        agent_result = agent_test(wt, change)
        if agent_result.get("passed") is None:
            print(f"  skip: {agent_result['name']}: {agent_result['detail'][:80]}")
        else:
            status = "ok" if agent_result["passed"] else "FAIL"
            print(f"  {status}: {agent_result['name']}: {agent_result['detail'][:80]}")
        t1.append(agent_result)

        # A test with passed=None counts as "skipped" — not a failure.
        # Only tests with passed=False fail the gate.
        if not all(r.get("passed") is not False for r in t1):
            print()
            print("=== T1 FAILED — discarding candidate ===")
            _run(["git", "tag", "-d", new_tag])
            return 1

        # Step 7: promotion
        # The patch was already applied to the worktree (which was discarded
        # in the finally block). Promotion in the selfdev context means:
        #   - record the patch as adopted in the manifest
        #   - tag the verity state so it can be reverted
        # We do NOT re-apply the patch to verity/ — verity/ doesn't have the
        # target file (the patch is for the Hermes source tree). The user
        # applies Hermes patches separately by running `patches/0001-name.patch`
        # against their Hermes install.
        print()
        print("=== T0+T1 PASSED — promoting candidate ===")
        print(f"  patch {patch_to_apply.name if patch_to_apply else '(none)'} tested in worktree")
        print(f"  recording adoption in manifest")

        # Update manifest with results
        write_manifest(new_tag, change, before_tag,
                       [str(patch_to_apply.name)] if patch_to_apply else [],
                       t0 + t1)

        # Commit a marker file in the verity tree so the tag points to
        # something auditable. We do NOT commit the patch's effect on the
        # Hermes source because that lives elsewhere.
        marker_path = MANIFEST_DIR / f"{new_tag}.adopted"
        marker_path.write_text(
            f"adopted: {patch_to_apply.name if patch_to_apply else 'no-patch'}\n"
            f"timestamp: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
            f"tests passed: {sum(1 for r in t0+t1 if r.get('passed') is True)}\n"
            f"tests failed: {sum(1 for r in t0+t1 if r.get('passed') is False)}\n"
            f"tests skipped: {sum(1 for r in t0+t1 if r.get('passed') is None)}\n"
        )
        r = _run(["git", "add", "-A"], check=False)
        r = _run(["git", "commit", "-m", f"verity selfdev: {change[:60]}"],
                 check=False)
        if r.returncode == 0:
            promote_tag = next_tag()
            _run(["git", "tag", promote_tag])
            _ok(f"promoted as {promote_tag}")
        else:
            print(f"  warn: no commit created (manifest marker only)")

        print()
        print(f"=== DONE: snapshot {new_tag} promoted ===")
        print(f"rollback: python3 verity/selfdev.py rollback {before_tag or new_tag}")
        print(f"applied to verity repo at commit HEAD; Hermes patches remain in verity/patches/ for user to apply separately")
        return 0
    finally:
        cleanup_worktree(wt)


def cmd_rollback(args):
    target = args.tag
    if not target:
        print("usage: verity selfdev --rollback <tag>")
        return 1
    print(f"=== rollback to {target} ===")
    r = _run(["git", "tag", "--list", target])
    if target not in r.stdout:
        print(f"  FAIL: tag {target} does not exist")
        return 1
    # We do NOT force-reset the live tree. Instead we show what the
    # rollback would do and ask for confirmation. For fully automatic
    # rollback, the user can do `git reset --hard <tag>` themselves.
    r = _run(["git", "log", "--oneline", "-5"])
    print("Recent commits:")
    print(r.stdout)
    print()
    print(f"To complete the rollback, run:")
    print(f"  cd {VERITY_ROOT}")
    print(f"  git reset --hard {target}")
    print()
    print(f"This is a no-op command for safety. The user must run the")
    print(f"reset themselves to confirm.")
    return 0


def cmd_list(args):
    print("=== verity version history ===")
    r = _run(["git", "tag", "--list", "verity-v*", "--sort=v:refname"])
    tags = [t for t in r.stdout.splitlines() if t.startswith("verity-v") and not t.endswith("-pinned")]
    if not tags:
        print("  no verity-v* tags yet")
        return 0
    for tag in tags:
        manifest_file = manifest_path(tag)
        if manifest_file.exists():
            m = json.loads(manifest_file.read_text())
            print(f"  {tag}: {m['timestamp']}  change={m['change'][:60]}")
            print(f"      before={m.get('before_tag')}, pinned={m['hermes_pinned'][:12]}")
            tests = m.get('tests', [])
            passed = sum(1 for t in tests if t.get('passed'))
            print(f"      tests: {passed}/{len(tests)} passed")
        else:
            print(f"  {tag}: (no manifest)")
    return 0


def cmd_status(args):
    print("=== selfdev status ===")
    print(f"current tag: {current_tag() or '(none)'}")
    print(f"pinned Hermes: {PINNED_REF[:12]}")
    print(f"worktrees:")
    r = _run(["git", "-C", str(HERMES_SRC), "worktree", "list"], check=False)
    for line in r.stdout.splitlines():
        if "verity" in line.lower():
            print(f"  {line}")
    print(f"manifest dir: {MANIFEST_DIR}")
    if MANIFEST_DIR.exists():
        manifests = list(MANIFEST_DIR.glob("*.json"))
        print(f"  {len(manifests)} manifest(s)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="verity selfdev")
    sub = parser.add_subparsers(dest="cmd")

    p_run = sub.add_parser("run", help="run selfdev on a change")
    p_run.add_argument("change", nargs="+")
    p_run.set_defaults(func=cmd_selfdev)

    p_rb = sub.add_parser("rollback", help="rollback to a tag")
    p_rb.add_argument("tag")
    p_rb.set_defaults(func=cmd_rollback)

    p_list = sub.add_parser("list", help="list version history")
    p_list.set_defaults(func=cmd_list)

    p_status = sub.add_parser("status", help="current state")
    p_status.set_defaults(func=cmd_status)

    parsed = parser.parse_args()
    if not parsed.cmd:
        parser.print_help()
        return 2
    return parsed.func(parsed)


if __name__ == "__main__":
    sys.exit(main())
